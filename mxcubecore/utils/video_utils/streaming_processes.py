#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Utileties for starting video encoding and streaming."""

import os
import fcntl
import signal
import subprocess
import sys
import time
import uuid
import logging
import struct
import ast
import statistics

from multiprocessing import Process

_STOP_REQUESTED = False
_CHILD_PROCESSES = []


def _handle_stop_signal(signum, frame):
    global _STOP_REQUESTED
    _STOP_REQUESTED = True
    for proc in list(_CHILD_PROCESSES):
        try:
            if proc is not None and proc.poll() is None:
                proc.terminate()
        except Exception:
            pass


signal.signal(signal.SIGTERM, _handle_stop_signal)
signal.signal(signal.SIGINT, _handle_stop_signal)


def initialize_loopback_device(
    loopback_device, width, height, channels, pixel_format=None
):
    import v4l2

    if os.path.exists(loopback_device):
        device = open(loopback_device, "wb", 0)
    else:
        msg = "Cannot open video device %s, path do not exist. " % loopback_device
        msg += "Make sure that the v4l2loopback kernel module is loaded (modprobe v4l2loopback). "
        msg += "Falling back to MJPEG."
        raise RuntimeError(msg)

    f = v4l2.v4l2_format()
    f.type = v4l2.V4L2_BUF_TYPE_VIDEO_OUTPUT
    f.fmt.pix.pixelformat = v4l2.V4L2_PIX_FMT_RGB24
    f.fmt.pix.width = width
    f.fmt.pix.height = height
    f.fmt.pix.field = v4l2.V4L2_FIELD_NONE
    f.fmt.pix.bytesperline = width * channels
    f.fmt.pix.sizeimage = width * height * channels
    f.fmt.pix.colorspace = v4l2.V4L2_COLORSPACE_SRGB

    res = fcntl.ioctl(device, v4l2.VIDIOC_S_FMT, f)

    if res != 0:
        raise RuntimeError("Could not initialize video device: %d" % res)

    return device


def get_image(lima_tango_device):
    global LAST_FRAME

    img_data = lima_tango_device.video_last_image

    hfmt = ">IHHqiiHHHH"
    hsize = struct.calcsize(hfmt)
    _, _, img_mode, frame_number, width, height, _, _, _, _ = struct.unpack(
        hfmt, img_data[1][:hsize]
    )

    raw_data = img_data[1][hsize:]

    return raw_data, width, height, frame_number


def _connect_tango_device(device_uri):
    from PyTango import DeviceProxy

    while not _STOP_REQUESTED:
        try:
            logging.getLogger("HWR").info("Connecting to %s", device_uri)
            dev = DeviceProxy(device_uri)
            dev.ping()
            return dev
        except Exception:
            logging.getLogger("HWR").warning(
                "Could not connect to %s, retrying in 1.0s ...", device_uri
            )
            time.sleep(1.0)
    return None


def _probe_raw_frame_format(device_uri, default_size, default_mode):
    """Read one frame from Tango to detect actual (width, height) and pixel format."""
    dev = _connect_tango_device(device_uri)
    if dev is None:
        return dev, default_size, default_mode

    for _ in range(10):
        if _STOP_REQUESTED:
            break
        try:
            data, width, height, _ = get_image(dev)
            if width > 0 and height > 0 and data:
                bpp = len(data) // (width * height)
                if bpp == 3:
                    pix_fmt = "rgb24"
                elif bpp == 4:
                    pix_fmt = "rgba"
                elif bpp == 1:
                    pix_fmt = "gray"
                else:
                    pix_fmt = default_mode
                return dev, (str(width), str(height)), pix_fmt
        except Exception as ex:
            logging.getLogger("HWR").warning("Probe frame failed: %s", ex)
        time.sleep(0.2)

    return dev, default_size, default_mode


def poll_image(
    encoder_input,
    device_uri,
    debug,
    sleep_time,
    lima_tango_device=None,
    expected_size=None,
    ffmpeg_proc=None,
):
    if lima_tango_device is None:
        lima_tango_device = _connect_tango_device(device_uri)
        if lima_tango_device is None:
            return

    if isinstance(encoder_input, str):
        encoder_input = open(encoder_input, "wb", 0)

    last_frame_number = -1
    dtlist = []
    mean_poll_t = 0.0
    consecutive_errors = 0

    while not _STOP_REQUESTED:
        if ffmpeg_proc is not None and ffmpeg_proc.poll() is not None:
            logging.getLogger("HWR").warning("FFmpeg exited unexpectedly, will restart.")
            break

        try:
            t0 = time.perf_counter()
            data, width, height, frame_number = get_image(lima_tango_device)
            consecutive_errors = 0

            if expected_size and (str(width), str(height)) != (
                str(expected_size[0]),
                str(expected_size[1]),
            ):
                logging.getLogger("HWR").info(
                    "Camera frame size changed %s -> (%s, %s), restarting encoder.",
                    expected_size,
                    width,
                    height,
                )
                break

            if last_frame_number != frame_number and data:
                encoder_input.write(data)
                encoder_input.flush()
                last_frame_number = frame_number

            dt = time.perf_counter() - t0
            dtlist.append(dt)

            if len(dtlist) > 25:
                mean_poll_t = statistics.mean(dtlist)
                if debug:
                    print("Poll took, %s(s) \n" % mean_poll_t)

                dtlist = []

        except BrokenPipeError:
            logging.getLogger("HWR").warning("FFmpeg pipe closed, will restart encoder.")
            break
        except Exception as ex:
            consecutive_errors += 1
            if consecutive_errors == 1 or consecutive_errors % 10 == 0:
                logging.getLogger("HWR").error(
                    "Error polling %s (count=%d): %s", device_uri, consecutive_errors, ex
                )
            time.sleep(1.0)
            if consecutive_errors >= 3:
                lima_tango_device = _connect_tango_device(device_uri)
                if lima_tango_device is None:
                    break
                consecutive_errors = 0
                last_frame_number = -1
            continue
        finally:
            _sleep_time = sleep_time - mean_poll_t

            if _sleep_time < 0.005:
                _sleep_time = 0.005

            time.sleep(_sleep_time)


def start_video_stream(
    size, scale, _hash, video_mode, loopback_device=None, debug=False, quality=4, hflip=False
):
    """
    Start encoding with ffmpeg and stream the video with the node
    websocket relay.

    :param str scale: Video width and height
    :param str _hash: Hash to use for relay
    :returns: Tuple with the two processes performing streaming and encoding
    :rtype: tuple
    """
    websocket_relay_js = os.path.join(os.path.dirname(__file__), "websocket-relay.js")

    if debug:
        STDOUT = subprocess.STDOUT
    else:
        STDOUT = open(os.devnull, "w")

    relay = subprocess.Popen(
        ["node", websocket_relay_js, _hash, "4041", "4042"], close_fds=True
    )
    _CHILD_PROCESSES.append(relay)

    # Make sure that the relay is running (socket is open)
    time.sleep(1.5)

    size_str = "%sx%s" % (str(size[0]).strip(), str(size[1]).strip())
    w, h = str(scale[0]).strip(), str(scale[1]).strip()

    vf_parts = []
    if hflip:
        vf_parts.append("hflip")
    vf_parts.append("scale=w=%s:h=%s:flags=lanczos" % (w, h))
    vf_expr = ",".join(vf_parts)

    pix_fmt = (video_mode or "rgb24").strip()

    if not loopback_device:
        ffmpeg_args = [
            "ffmpeg",
            "-fflags",
            "nobuffer+discardcorrupt",
            "-flags",
            "low_delay",
            "-f",
            "rawvideo",
            "-pixel_format",
            pix_fmt,
            "-s",
            size_str,
            "-i",
            "-",
            "-vf",
            vf_expr,
            "-f",
            "mpegts",
            "-b:v", "2000000",
            "-q:v", "%s" % quality,
            "-bf", "0",
            "-an",
            "-vcodec",
            "mpeg1video",
            "http://127.0.0.1:4041/" + _hash,
        ]
    else:
        ffmpeg_args = [
            "ffmpeg",
            "-fflags",
            "nobuffer+discardcorrupt",
            "-flags",
            "low_delay",
            "-f",
            "v4l2",
            "-framerate",
            "25",
            "-i",
            loopback_device,
            "-vf",
            vf_expr,
            "-f",
            "mpegts",
            "-b:v", "2000000",
            "-q:v", "%s" % quality,
            "-bf", "0",
            "-an",
            "-vcodec",
            "mpeg1video",
            "http://127.0.0.1:4041/" + _hash,
        ]

    ffmpeg = subprocess.Popen(
        ffmpeg_args, stderr=STDOUT, stdin=subprocess.PIPE, shell=False, close_fds=True
    )
    _CHILD_PROCESSES.append(ffmpeg)

    with open("/tmp/mxcube.pid", "a") as f:
        f.write("%s %s " % (relay.pid, ffmpeg.pid))

    return relay, ffmpeg


if __name__ == "__main__":
    try:
        video_device_uri = sys.argv[1].strip()
    except IndexError:
        video_device_uri = ""

    try:
        size = sys.argv[2].strip()
    except IndexError:
        size = "-1,-1"
    finally:
        size = tuple(x.strip() for x in size.split(","))

    try:
        scale = sys.argv[3].strip()
    except IndexError:
        scale = "-1,-1"
    finally:
        scale = tuple(x.strip() for x in scale.split(","))

    try:
        _hash = sys.argv[4].strip()
    except IndexError:
        _hash = "-1,-1"

    try:
        video_mode = sys.argv[5].strip()
    except IndexError:
        video_mode = "rgb24"

    try:
        loopback_device = sys.argv[6].strip()
    except IndexError:
        loopback_device = None

    try:
        debug = ast.literal_eval(sys.argv[7].strip())
    except IndexError:
        debug = False

    try:
        sleep_time = float(sys.argv[8].strip())
    except IndexError:
        sleep_time = 0.05

    try:
        quality = int(sys.argv[9].strip())
    except IndexError:
        quality = 4

    try:
        hflip = ast.literal_eval(sys.argv[10].strip())
    except (IndexError, ValueError, SyntaxError):
        hflip = False

    # Keep relay alive and auto-restart ffmpeg if pipe breaks or camera resolution changes
    relay = None
    ffmpeg = None
    try:
        while not _STOP_REQUESTED:
            tango_dev, detected_size, detected_mode = _probe_raw_frame_format(
                video_device_uri, size, video_mode
            )
            if _STOP_REQUESTED:
                break
            cur_size = detected_size
            cur_mode = detected_mode

            if loopback_device:
                encoder_input = initialize_loopback_device(
                    loopback_device, int(cur_size[0]), int(cur_size[1]), 3
                )
                p = Process(
                    target=poll_image,
                    args=(encoder_input, video_device_uri, debug, sleep_time),
                )
                p.start()

            relay, ffmpeg = start_video_stream(
                cur_size,
                scale,
                _hash,
                cur_mode,
                loopback_device,
                debug,
                quality,
                hflip=hflip,
            )

            if not loopback_device:
                poll_image(
                    ffmpeg.stdin,
                    video_device_uri,
                    debug,
                    sleep_time,
                    lima_tango_device=tango_dev,
                    expected_size=cur_size,
                    ffmpeg_proc=ffmpeg,
                )
            else:
                while not _STOP_REQUESTED and ffmpeg.poll() is None:
                    time.sleep(1.0)

            for proc in (ffmpeg, relay):
                try:
                    if proc is not None and proc.poll() is None:
                        proc.terminate()
                        proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            ffmpeg = None
            relay = None

            if not _STOP_REQUESTED:
                logging.getLogger("HWR").info("Restarting video streamer pipeline in 1.0s...")
                time.sleep(1.0)
    finally:
        for proc in (ffmpeg, relay):
            try:
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
