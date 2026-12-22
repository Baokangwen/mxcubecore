import io
import sys

from mxcubecore.BaseHardwareObjects import Device
import math
import logging
import time
import gevent
from threading import Event, Thread
import base64
import array
import datetime
#import Image
import uuid
import numpy as np
from PIL import  Image as im
import psutil
import subprocess
from mxcubecore.utils.video_utils import streaming_processes
# import ArinaxCameraZoom
from mxcubecore import HardwareRepository as HWR
from PIL import ImageOps

class MD2TimeoutError(Exception):
    pass


class BL19U1MD2Camera(Device):
    (NOTINITIALIZED, UNUSABLE, READY, MOVESTARTED, MOVING, ONLIMIT) = (0, 1, 2, 3, 4, 5)
    EXPORTER_TO_MOTOR_STATE = {
        "Invalid": NOTINITIALIZED,
        "Fault": UNUSABLE,
        "Ready": READY,
        "Moving": MOVING,
        "Created": NOTINITIALIZED,
        "Initializing": NOTINITIALIZED,
        "Unknown": UNUSABLE,
        "LowLim": ONLIMIT,
        "HighLim": ONLIMIT,
    }


    def __init__(self, name):
        Device.__init__(self, name)
        self.set_is_ready(True)
        self.stream_hash = str(uuid.uuid1())
        self._video_stream_process = None
        self._poll_thread = None
        print("stream hash:", self.stream_hash)
        self.bzoom_device = HWR.beamline.bzoom

    def init(self):
        logging.getLogger("HWR").info("initializing camera object")
        self.specName = self.motor_name
        self.pollInterval = 60  # ms (~16.7 FPS)
        self._mpeg_scale = 1
        self._debug = False
        self._quality = 2
        self._current_stream_size = "-1, -1"

        self.image_attr = self.add_channel(
            {"type": "exporter", "name": "image"}, "ImageJPG"
        )

        if self.getProperty("interval"):
            self.pollInterval = max(40, int(self.getProperty("interval")))
        self.stopper = False

    def connect_notify(self, signal):
        """Lazily start in-process MJPEG polling only when HttpStreamer subscribes."""
        if signal == "imageReceived":
            if self._video_stream_process and self._video_stream_process.poll() is None:
                return
            self._ensure_poll_thread()

    def _ensure_poll_thread(self):
        if self._poll_thread is None or not self._poll_thread.is_alive():
            self.stopper = False
            self._poll_thread = Thread(target=self.poll, daemon=True)
            self._poll_thread.start()

    def _stop_poll_thread(self):
        self.stopper = True


    def getImage(self):
        return self.image_attr.getValue()

    def poll(self):
        interval_sec = max(0.05, float(self.pollInterval) / 1000.0)
        logging.getLogger("HWR").info(
            "going to poll images (MJPEG fallback), interval=%.3fs", interval_sec
        )
        consecutive_errors = 0
        while not self.stopper:
            t0 = time.perf_counter()
            try:
                img, width, height = self.bzoom_device.get_jpg_image()
                consecutive_errors = 0
                img_bytes = img if isinstance(img, bytes) else array.array("b", img).tobytes()
                self.emit("imageReceived", img_bytes, width, height)
            except KeyboardInterrupt:
                self.connected = False
                self.stopper = True
                logging.getLogger("HWR").info("poll images stopped")
                return
            except Exception as ex:
                consecutive_errors += 1
                if consecutive_errors == 1 or consecutive_errors % 10 == 0:
                    logging.getLogger("HWR").error(
                        "Could not read image from bzoom (count=%d): %s",
                        consecutive_errors,
                        ex,
                    )
                time.sleep(1.0)
                continue

            elapsed = time.perf_counter() - t0
            sleep_for = max(0.005, interval_sec - elapsed)
            time.sleep(sleep_for)

    def get_available_stream_sizes(self):
        try:
            w, h = self._encoder_friendly_size(self.get_width(), self.get_height())
            if self._video_stream_process and self._video_stream_process.poll() is None:
                video_sizes = [(w, h), (w // 2, h // 2)]
            else:
                video_sizes = [(w, h)]
        except (ValueError, AttributeError):
            video_sizes = []
        return video_sizes

    def get_stream_size(self):
        if self._current_stream_size == "-1, -1":
            w, h = self._encoder_friendly_size(self.get_width(), self.get_height())
            self._current_stream_size = "%s,%s" % (int(w), int(h))
        parts = [int(float(x.strip())) for x in self._current_stream_size.split(",")]
        scale = float(parts[0]) / float(self.get_width())
        return [parts[0], parts[1], scale]

    def imageUpdated(self, value):
        print("<HW> got new image")
        print(value)

    def gammaExists(self):
        return False

    def contrastExists(self):
        return False

    def brightnessExists(self):
        return False

    def gainExists(self):
        return False

    def getWidth(self):
        #return 768  # JN ,20140807,adapt the MD2 screen to mxCuBE2
        return 659

    def getHeight(self):
        #return 576  # JN ,20140807,adapt the MD2 screen to mxCuBE2
        return 493

    def setLive(self, state):
        self.liveState = state
        return True

    def imageType(self):
        return None

    def takeSnapshot(self, snapshot_filename, bw=True):
        img = self.image_attr.get_value()
        imgArray = array.array("b", img)
        imgStr = imgArray.tobytes()
        f = open(snapshot_filename, "wb")
        f.write(imgStr)
        f.close()
        return True

    def get_snapshot_img_str(self):
        img = self.image_attr.get_value()
        imgArray = array.array("b", img)
        return imgArray.tobytes()

    def _get_bzoom_tango_uri(self):
        tango_uri = None
        if self.bzoom_device is not None:
            tango_uri = self.bzoom_device.get_property("tangoname")
        if not tango_uri:
            tango_uri = self.getProperty("tangoname")
        return tango_uri

    def start_video_stream_process(self):
        # Stop in-process MJPEG polling thread when external MPEG1 streamer is used
        self._stop_poll_thread()

        if (
            not self._video_stream_process
            or self._video_stream_process.poll() is not None
        ):
            python_executable = sys.executable
            tango_uri = self._get_bzoom_tango_uri()
            if not tango_uri:
                logging.getLogger("HWR").error(
                    "Cannot start external video streamer: bzoom tangoname is not configured"
                )
                return

            try:
                raw_w, raw_h = self.bzoom_device.get_width(), self.bzoom_device.get_height()
            except Exception:
                raw_w, raw_h = self.get_width(), self.get_height()

            sleep_sec = max(0.04, float(self.pollInterval) / 1000.0)

            try:
                logging.getLogger("HWR").info(
                    "Starting external video streamer: uri=%s raw=%sx%s out=%s interval=%.3fs",
                    tango_uri,
                    raw_w,
                    raw_h,
                    self._current_stream_size,
                    sleep_sec,
                )
                self._video_stream_process = subprocess.Popen(
                    [
                        python_executable,
                        streaming_processes.__file__,
                        tango_uri,
                        "%s,%s" % (int(raw_w), int(raw_h)),
                        self._current_stream_size,
                        self.stream_hash,
                        "rgb24",
                        "",
                        str(self._debug),
                        str(sleep_sec),
                        str(self._quality),
                        "True",
                    ],
                    close_fds=True,
                )
                with open("/tmp/mxcube.pid", "a") as f:
                    f.write("%s " % self._video_stream_process.pid)
            except Exception as ex:
                logging.getLogger("HWR").error(str(ex))

    def stop_streaming(self):
        if self._video_stream_process:
            try:
                parent = psutil.Process(self._video_stream_process.pid)
                procs = parent.children(recursive=True) + [parent]
                for p in procs:
                    try:
                        p.terminate()
                    except psutil.NoSuchProcess:
                        pass
                _, alive = psutil.wait_procs(procs, timeout=2)
                for p in alive:
                    try:
                        p.kill()
                    except psutil.NoSuchProcess:
                        pass
            except psutil.NoSuchProcess:
                pass
            except Exception as ex:
                logging.getLogger("HWR").warning("Error stopping video streamer: %s", ex)
            finally:
                self._video_stream_process = None

    def start_streaming(self, size=()):
        if not size:
            w, h = self.get_width(), self.get_height()
        else:
            w, h = size

        self.set_stream_size(w * self._mpeg_scale, h * self._mpeg_scale)
        self.start_video_stream_process()

        # return self.video_device

    def restart_streaming(self, size=()):
        self.stop_streaming()
        self.start_streaming(size)

    def _encoder_friendly_size(self, w, h):
        # Some video decoders have difficulties to decode videos with odd image dimensions
        # (JSMPEG beeing one of them) so we make sure that the size is even
        w = w if w % 2 == 0 else w + 1
        h = h if h % 2 == 0 else h + 1

        return w, h

    def set_stream_size(self, w, h):
        w, h = self._encoder_friendly_size(w, h)
        self._current_stream_size = "%s,%s" % (int(w), int(h))

    def get_width(self):
        return self.getWidth()

    def get_height(self):
        return self.getHeight()