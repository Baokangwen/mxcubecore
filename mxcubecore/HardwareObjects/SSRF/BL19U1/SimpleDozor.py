import os
import subprocess
import math
import gevent
from gevent.event import Event
import logging
import shlex
import time
from mxcubecore import HardwareRepository as HWR
from mxcubecore.HardwareObjects.abstract.AbstractOnlineProcessing import (
    AbstractOnlineProcessing,
)


class SimpleDozor(AbstractOnlineProcessing):
    def __init__(self, name):
        AbstractOnlineProcessing.__init__(self, name)
        self.dozor_exec = None
        self.lib_cbf = None   # CBF 库
        self.lib_hdf5 = None  # HDF5 库
        self.detector_hwobj = None

        # 数据容器初始化
        self.results_raw = {}
        self.results_aligned = {}
        self.results_clean = {}  # 【必加】防止 AttributeError

        # 用于 X-ray Centring 同步等待 Dozor 完成
        self.processing_done_event = Event()
        self.processing_done_event.set()
        self.done_event = self.processing_done_event

    def init(self):
        AbstractOnlineProcessing.init(self)

        # 1. 获取可执行文件
        self.dozor_exec = self.getProperty("executable")
        if self.dozor_exec is None:
            self.dozor_exec = "/usr/local/bin/dozor"

        # 2. 获取库文件路径 (支持配置两种库)
        self.lib_cbf = self.getProperty("library_cbf")
        self.lib_hdf5 = self.getProperty("library_hdf5")

        # 兜底默认值
        if self.lib_cbf is None:
            self.lib_cbf = "/home/dozor_test/dozor_example/xds-zcbf.so"

        self.detector_hwobj = self.getObjectByRole("detector")
        self.done_event = self.processing_done_event

    def _get_dozor_library(self, template):
        """
        根据文件类型返回对应的库
        """
        if template.endswith(".h5") and self.lib_hdf5:
            return self.lib_hdf5
        return self.lib_cbf

    def create_processing_input_file(self, processing_input_filename):
        """
        生成 Dozor 配置文件 (dozor_input.dat)
        """
        # --- 确保父目录存在 ---
        directory = os.path.dirname(processing_input_filename)
        if not os.path.exists(directory):
            try:
                os.makedirs(directory, exist_ok=True)
                logging.getLogger("HWR").info(
                    f"SimpleDozor: Created directory {directory}"
                )
            except OSError as e:
                logging.getLogger("HWR").error(
                    f"SimpleDozor: Failed to create directory {directory}: {e}"
                )
                raise e

        # 1. 获取探测器对象
        try:
            det = HWR.beamline.detector
        except Exception:
            det = self.getObjectByRole("detector")

        # 2. 获取参数 (增加单位自动修正逻辑)
        try:
            # --- 距离 (Distance) ---
            if hasattr(det, "get_detector_distance"):
                dist = det.get_detector_distance()
            else:
                dist = det.get_distance()

            if dist > 10000:
                dist = dist / 1000.0

            # --- 像素大小 (Pixel Size) ---
            pixel_x = det.get_pixel_size_x()
            pixel_y = det.get_pixel_size_y()

            # 如果小于 1，说明是米，乘以 1000 转成毫米
            if pixel_x < 1.0:
                pixel_x *= 1000.0
            if pixel_y < 1.0:
                pixel_y *= 1000.0

            # --- 光心 (Beam Center) ---
            beam_x, beam_y = det.get_beam_position()

            # --- 波长 (Wavelength) ---
            wave = HWR.beamline.energy.get_wavelength()

        except Exception as e:
            logging.getLogger("HWR").error(
                f"SimpleDozor: Error reading detector params: {e}"
            )
            # 兜底默认值
            dist = 345.11
            pixel_x = pixel_y = 0.172
            beam_x = 1229
            beam_y = 1270
            wave = 0.979

        # 3. 获取扫描参数
        first_image_num = self.params_dict.get("first_image_num", 1)
        images_num = self.params_dict.get("images_num", 1)
        template = self.params_dict.get("template", "unknown_template")

        exp_time = self.params_dict.get("exp_time", 1.0)
        osc_range = self.params_dict.get("osc_range", 0.0)
        start_angle = self.params_dict.get("osc_start", 0.0)

        # 4. 获取库文件
        library = self._get_dozor_library(template)

        # 5. 写入文件
        with open(processing_input_filename, "w") as f:
            f.write("!\n")
            if library:
                f.write(f"library {library}\n")

            # 探测器尺寸 (Pilatus 6M)
            f.write("nx 2463\n")
            f.write("ny 2527\n")

            f.write(f"pixel {pixel_x:.4f}\n")
            f.write(f"exposure {exp_time:.3f}\n")
            f.write("spot_size 3\n")
            f.write("spot_level 5\n")
            f.write(f"detector_distance {dist:.3f}\n")
            f.write(f"X-ray_wavelength {wave:.3f}\n")
            f.write("fraction_polarization 0.990\n")
            f.write("pixel_min 0\n")
            f.write("pixel_max 1000000\n")
            f.write("ix_min 1240\n")
            f.write("ix_max 1266\n")
            f.write("iy_min 1246\n")
            f.write("iy_max 2527\n")

            f.write(f"orgx {beam_x:.1f}\n")
            f.write(f"orgy {beam_y:.1f}\n")
            f.write(f"oscillation_range {osc_range:.3f}\n")
            f.write(f"starting_angle {start_angle:.3f}\n")

            f.write(f"first_image_number {first_image_num}\n")
            f.write(f"number_images {images_num}\n")
            f.write(f"name_template_image {template}\n")
            f.write("end\n")

        logging.getLogger("HWR").info(
            f"SimpleDozor: Input file created at {processing_input_filename}"
        )

    def run_processing(self, data_collection):
        """
        执行处理
        """
        logging.getLogger("HWR").info("SimpleDozor: run_processing called")

        # 每次运行前清空旧结果，并重置完成事件，防止 2D/1D 连续扫描数据串扰
        self.processing_done_event.clear()
        self.results_raw = {
            "score": {},
            "spots_num": {},
            "spots_resolution": {},
        }
        self.results_aligned = {}
        self.results_clean = {"heatmap": {}}
        self._raw_grid = None
        self._cached_screen_calib = None
        self._cached_is_zigzag = None

        # 1. 智能判断参数类型
        is_mesh = False

        if isinstance(data_collection, dict):
            logging.getLogger("HWR").info(
                "SimpleDozor: Input is DICTIONARY (Custom Scan)"
            )
            self.params_dict = dict(data_collection)
            self._raw_grid = self.params_dict.pop("grid", None)
            is_mesh = True
        else:
            logging.getLogger("HWR").info(
                "SimpleDozor: Input is OBJECT (Standard Scan)"
            )
            self.data_collection = data_collection
            try:
                # 1. 用临时代理包装 Grid，不污染原画布对象，同时补齐父类所需字段
                raw_grid = getattr(self.data_collection, "grid", None)
                if raw_grid is None:
                    selected = [
                        s
                        for s in HWR.beamline.sample_view.get_selected_shapes()
                        if getattr(s, "t", None) == "G"
                    ]
                    grids = HWR.beamline.sample_view.get_grids()
                    raw_grid = selected[0] if selected else (grids[-1] if grids else None)

                if raw_grid is not None:
                    self._raw_grid = raw_grid
                    class _GridProxy:
                        def __init__(self, grid):
                            self._grid = grid
                        def get_properties(self):
                            props = dict(self._grid.as_dict())
                            props.setdefault("xOffset", 0.0)
                            props.setdefault("yOffset", 0.0)
                            props.setdefault("reversing_rotation", props.get("cell_count_fun") == "zig-zag")
                            return props
                        def __getattr__(self, name):
                            return getattr(self._grid, name)

                    self.data_collection.grid = _GridProxy(raw_grid)

                acq = self.data_collection.acquisitions[0]
                orig_num_images = acq.acquisition_parameters.num_images
                try:
                    if raw_grid is not None:
                        grid_dict = raw_grid.as_dict()
                        total_frames = int(grid_dict.get("steps_x", 1)) * int(grid_dict.get("steps_y", 1))
                        if total_frames > 0:
                            acq.acquisition_parameters.num_images = total_frames
                    self.prepare_processing()
                finally:
                    acq.acquisition_parameters.num_images = orig_num_images
                self.results_raw = {
                    "score": {},
                    "spots_num": {},
                    "spots_resolution": {},
                }
                self.results_aligned = {}
                # 2. 修正 BL19U1 真实路径 (/ramdisk) 与 10001 偏移、总帧数
                path_template = acq.path_template
                orig_dir = path_template.directory
                if "RAW_DATA" in orig_dir:
                    proposal_user = f"{HWR.beamline.session.proposal_code}{HWR.beamline.session.proposal_number}"
                    sub_dir = orig_dir.split("RAW_DATA")[1].replace("//", "/").lstrip("/")
                    if sub_dir.startswith(proposal_user):
                        real_dir = os.path.normpath(os.path.join("/ramdisk", sub_dir))
                    else:
                        real_dir = os.path.normpath(os.path.join("/ramdisk", proposal_user, sub_dir))
                else:
                    real_dir = orig_dir

                prefix = path_template.base_prefix
                run_num = path_template.run_number
                start_num = acq.acquisition_parameters.first_image
                real_start = 10000 + start_num if start_num < 10000 else start_num

                self.params_dict["first_image_num"] = real_start
                self.params_dict["template"] = os.path.join(
                    real_dir, f"{prefix}_{run_num}_?????.cbf"
                )
                if "steps_x" in self.params_dict and "steps_y" in self.params_dict:
                    self.params_dict["images_num"] = (
                        int(self.params_dict["steps_x"]) * int(self.params_dict["steps_y"])
                    )

                logging.getLogger("HWR").info(
                    f"SimpleDozor: Fixed template={self.params_dict['template']}, "
                    f"first={self.params_dict['first_image_num']}, "
                    f"nimages={self.params_dict['images_num']}"
                )
            except Exception as e:
                import traceback
                logging.getLogger("HWR").error(
                    f"SimpleDozor: prepare_processing failed: {e}\n{traceback.format_exc()}"
                )
                try:
                    self.set_processing_status("Failed")
                except Exception:
                    pass
                self.started = False
                self.processing_done_event.set()
                if hasattr(self, "done_event") and self.done_event is not None:
                    self.done_event.set()
                return
            is_mesh = True

        # 2. 先等采集端拍完图（_mesh_files_ready 变 True），期间绝对不碰 NFS 路径
        first_img = int(self.params_dict.get("first_image_num", 1))
        total_imgs = int(self.params_dict.get("images_num", 1))
        last_img = first_img + max(total_imgs - 1, 0)
        template = str(self.params_dict.get("template", ""))

        # 改为盯最后一张图，确保整组图（特别是 1D 只有 5 张图时）全部落盘
        last_file = (
            template.replace("?????", f"{last_img:05d}")
            if "?????" in template
            else template
        )

        collect = HWR.beamline.collect
        if not isinstance(data_collection, dict):
            # run_processing 启动早于 do_collect，必须主动置 False，防止提前碰 NFS 触发 60 秒负缓存
            collect._mesh_files_ready = False

        wait_start = time.time()
        if not getattr(collect, "_mesh_files_ready", True):
            logging.getLogger("HWR").info(
                "SimpleDozor: Waiting for detector acquisition to finish before checking NFS..."
            )
            while not getattr(collect, "_mesh_files_ready", True):
                if time.time() - wait_start > 600:
                    break
                gevent.sleep(0.1)

        # 拍完后再第一次查询 NFS 文件，等最后一张图存在且文件大小稳定
        logging.getLogger("HWR").info(
            f"SimpleDozor: Waiting for last image: {last_file}"
        )
        file_wait_start = time.time()
        last_size = -1
        while True:
            if time.time() - file_wait_start > 90:
                logging.getLogger("HWR").error(
                    f"SimpleDozor: Timeout waiting for {last_file}"
                )
                self.set_processing_status("Failed")
                self.started = False
                self.processing_done_event.set()
                if hasattr(self, "done_event") and self.done_event is not None:
                    self.done_event.set()
                return
            if os.path.exists(last_file):
                curr_size = os.path.getsize(last_file)
                if curr_size > 0 and curr_size == last_size:
                    break
                last_size = curr_size
            gevent.sleep(0.2)

        # 3. 拍完图后再生成配置文件（此时探测器距离、波长等参数已就位）并构造命令
        try:
            process_dir = str(self.params_dict["process_directory"])
            dat_file = os.path.join(process_dir, "dozor_input.dat")
            self.create_processing_input_file(dat_file)
        except Exception as e:
            logging.getLogger("HWR").error(
                f"SimpleDozor: Failed to create input file: {e}"
            )
            self.set_processing_status("Failed")
            self.started = False
            self.processing_done_event.set()
            if hasattr(self, "done_event") and self.done_event is not None:
                self.done_event.set()
            return

        cmd = [self.dozor_exec, "-pall", dat_file]
        logging.getLogger("HWR").info(
            f"SimpleDozor: Executing CMD: {' '.join(cmd)}"
        )
        # 4. 启动进程
        process = None
        try:
            self.started = True
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=self.params_dict["process_directory"],
                universal_newlines=True,
                bufsize=1,
            )
            # 启动监听线程
            gevent.spawn(self._monitor_output, process)

        except Exception as e:
            logging.getLogger("HWR").error(
                f"SimpleDozor: Process start failed: {e}"
            )
            self.set_processing_status("Failed")
            self.started = False
            self.processing_done_event.set()
            if hasattr(self, "done_event") and self.done_event is not None:
                self.done_event.set()
            if process is not None:
                try:
                    process.kill()
                except Exception:
                    pass

    def wait_processing_done(self, timeout=120):
        """
        供 X-ray Centring 调用：阻塞等待 Dozor 分析完成
        返回 True 表示正常结束，False 表示超时
        """
        return self.processing_done_event.wait(timeout=timeout)

    def get_best_cell(self, min_score=0.0):
        """
        供 X-ray Centring 调用：获取最高分格子的索引、分数和屏幕坐标
        """
        scores = self.results_raw.get("score", {})
        if not scores:
            return None

        best_idx = max(scores, key=scores.get)
        best_score = scores[best_idx]
        if best_score <= min_score:
            return None

        screen_x, screen_y = self._calc_screen_coords(best_idx)
        return {
            "index": best_idx,
            "score": best_score,
            "x": screen_x,
            "y": screen_y,
        }

    def get_results(self):
        """
        前端拉取数据接口
        """
        if hasattr(self, "results_clean") and self.results_clean:
            return self.results_clean
        return {}

    def _get_rgb_from_score(self, score, max_score=None):
        """
        将分数转换为 RGB 颜色 [R, G, B]
        动态归一化：0 -> 蓝色，中 -> 绿色，接近本次扫描最高分 -> 红色
        """
        if score <= 0:
            return [0, 0, 255]

        if max_score is None or max_score <= 0:
            scores = self.results_raw.get("score", {}).values()
            max_score = max(scores) if scores else 50.0

        # 防止全图只有 1~2 分的极弱背景噪点时被拉伸成纯红，设最低上限 10.0
        max_score = max(float(max_score), 10.0)
        normalized = min(max(score, 0.0), max_score) / max_score

        # 蓝 -> 绿 -> 红
        if normalized < 0.5:
            r = 0
            g = int(255 * (normalized * 2))
            b = int(255 * (1 - normalized * 2))
        else:
            r = int(255 * ((normalized - 0.5) * 2))
            g = int(255 * (1 - (normalized - 0.5) * 2))
            b = 0

        return [r, g, b]

    def _is_zigzag(self):
      """
      从 beamline 配置读取网格扫描模式是否为 zig-zag（按次缓存，避免循环中重复查硬件）
      """
      cached = getattr(self, "_cached_is_zigzag", None)
      if cached is not None:
          return cached

      result = True
      try:
          mesh_cfg = HWR.beamline.get_default_acquisition_parameters("mesh")
          if isinstance(mesh_cfg, dict):
              result = mesh_cfg.get("cell_counting", "zig-zag") == "zig-zag"
      except Exception:
          pass
      self._cached_is_zigzag = result
      return result

    def _get_grid_dimensions(self):
        """获取前端网格的真实列数 (num_cols) 和行数 (num_rows)"""
        num_cols = int(self.params_dict.get("steps_x", 0) or 0)
        num_rows = int(self.params_dict.get("steps_y", 0) or 0)

        if (num_cols <= 0 or num_rows <= 0) and getattr(self, "_raw_grid", None) is not None:
            gd = self._raw_grid.as_dict()
            num_cols = int(gd.get("num_cols", 0) or 0)
            num_rows = int(gd.get("num_rows", 0) or 0)

        if num_cols <= 0:
            num_cols = 1
        if num_rows <= 0:
            total = int(self.params_dict.get("images_num", 1) or 1)
            num_rows = max(1, total // num_cols)

        return num_cols, num_rows

    def _map_frame_to_ui(self, frame_idx):
        """
        将物理扫描帧序号 (0-based，从右下角开始、右->左、下->上蛇形)
        180° 旋转映射为前端网格坐标 (ui_row, ui_col) 和 1-based web_key
        """
        num_cols, num_rows = self._get_grid_dimensions()

        phys_line = frame_idx // num_cols
        pos_in_line = frame_idx % num_cols

        # 垂直方向翻转：物理从下往上 -> UI 从上往下
        ui_row = (num_rows - 1) - phys_line

        # 水平方向：物理第 0 行 右->左，第 1 行 左->右（奇数行蛇形反向）
        if phys_line % 2 == 0:
            ui_col = (num_cols - 1) - pos_in_line
        else:
            ui_col = pos_in_line

        # 边界保护
        ui_row = max(0, min(num_rows - 1, ui_row))
        ui_col = max(0, min(num_cols - 1, ui_col))

        # 换算为前端 DrawGridPlugin.js (zig-zag) 的 1-based 键
        if self._is_zigzag() and (ui_row % 2 == 1):
            web_key = ui_row * num_cols + (num_cols - ui_col)
        else:
            web_key = ui_row * num_cols + (ui_col + 1)

        return ui_row, ui_col, web_key
    def _calc_screen_coords(self, relative_index):
        """
        计算屏幕坐标 (用于点击移动和 X-ray Centring 自动对中)
        已包含 180° 旋转对齐，并优先使用缓存的标定参数提速
        """
        try:
            diff = HWR.beamline.diffractometer
            beam = HWR.beamline.beam
            collect = HWR.beamline.collect

            osc_seq = collect.current_dc_parameters["oscillation_sequence"][0]
            mesh_range = osc_seq.get("mesh_range")
            if not mesh_range or not diff:
                return 0.0, 0.0

            # 优先读缓存，不再每帧远程请求 MD2 Exporter
            cached = getattr(self, "_cached_screen_calib", None)
            if cached is not None:
                px_per_mm_y, px_per_mm_z, beam_x, beam_y = cached
            else:
                px_per_mm_y, px_per_mm_z = diff.getCalibrationData(
                    diff.zoomMotor.get_value()
                )
                beam_x, beam_y = beam.get_beam_position_on_screen()
                self._cached_screen_calib = (px_per_mm_y, px_per_mm_z, beam_x, beam_y)

            num_cols, num_rows = self._get_grid_dimensions()
            row, col, _ = self._map_frame_to_ui(relative_index)

            width_mm = mesh_range[0] / 1000.0
            height_mm = mesh_range[1] / 1000.0

            step_w_mm = width_mm / num_cols
            step_h_mm = height_mm / num_rows

            start_offset_w = -width_mm / 2.0 + step_w_mm / 2.0
            start_offset_h = -height_mm / 2.0 + step_h_mm / 2.0

            delta_w_mm = start_offset_w + (col * step_w_mm)
            delta_h_mm = start_offset_h + (row * step_h_mm)

            final_x = beam_x + (delta_w_mm * px_per_mm_y)
            final_y = beam_y + (delta_h_mm * px_per_mm_z)

            return float(final_x), float(final_y)

        except Exception as e:
            logging.getLogger("HWR").error(f"Calc Coords Error: {e}")
            return 0.0, 0.0

    def align_processing_results(self, start_index, end_index):
        """
        【前端适配版】构造 DrawGridPlugin.js 数据格式
        { 'heatmap': { 1: [Score, [R,G,B]], ... } }
        支持 180° 旋转对齐与动态色阶归一化
        """
        if not isinstance(getattr(self, "results_clean", None), dict):
            self.results_clean = {}
        if not isinstance(getattr(self, "results_aligned", None), dict):
            self.results_aligned = {}

        heatmap = self.results_clean.setdefault("heatmap", {})
        if not heatmap:
            # 新一轮扫描开始时自动重置色阶上限
            self._last_max_score = 10.0

        scores_dict = (
            self.results_raw.get("score", {})
            if isinstance(self.results_raw, dict)
            else {}
        )
        current_max = max(scores_dict.values()) if scores_dict else 0.0
        effective_max = max(float(current_max), 10.0)

        # 当有效色阶上限抬高时，重算之前已出结果格子的颜色，保证整张热力图比例一致
        if effective_max > getattr(self, "_last_max_score", 10.0):
            self._last_max_score = effective_max
            indices = sorted(
                set(scores_dict.keys()) | set(range(start_index, end_index + 1))
            )
        else:
            indices = range(start_index, end_index + 1)

        score_aligned = self.results_aligned.setdefault("score", {})
        x_aligned = self.results_aligned.setdefault("x", {})
        y_aligned = self.results_aligned.setdefault("y", {})

        for i in indices:
            raw_score = float(scores_dict.get(i, 0.0))
            display_score = raw_score
            rgb_color = self._get_rgb_from_score(
                display_score, max_score=effective_max
            )

          # 180° 旋转映射后的 Web Key (1-based index)
            _, _, web_key = self._map_frame_to_ui(i)
            data_packet = [display_score, rgb_color]

            heatmap[web_key] = data_packet
            score_aligned[i] = display_score
            if i not in x_aligned:
                real_x, real_y = self._calc_screen_coords(i)
                x_aligned[i] = real_x
                y_aligned[i] = real_y

            if i == start_index:
                logging.getLogger("HWR").info(
                    f"WebPacket[frame={i+1} -> cell={web_key}]: {data_packet} (max={effective_max:.1f})"
                )
    def _push_grid_result(self):
        """将热力图结果写入真实的 Grid 对象并触发 newGridResult 推送到前端"""
        try:
            grid = getattr(self, "_raw_grid", None)
            if grid is None:
                selected = [
                    s
                    for s in HWR.beamline.sample_view.get_selected_shapes()
                    if getattr(s, "t", None) == "G"
                ]
                grids = HWR.beamline.sample_view.get_grids()
                grid = selected[0] if selected else (grids[-1] if grids else None)
            if grid is None:
                return

            # 键转为字符串，避免 mxcube3 的 to_camel() 处理 int 键时异常
            heatmap_str = {
                str(k): v for k, v in self.results_clean.get("heatmap", {}).items()
            }
            payload = {"heatmap": heatmap_str}

            if hasattr(grid, "set_result"):
                grid.set_result(payload)
            else:
                grid.result = payload

            HWR.beamline.sample_view.emit("newGridResult", grid)
        except Exception as e:
            logging.getLogger("HWR").error(f"SimpleDozor: Push grid result error: {e}")
    def _monitor_output(self, process):
        """
        【完整流程监控】
        1. 提取 Grid 参数 (含 runId 和 比例尺)
        2. 发送 newProcessingRun
        3. 实时解析并更新 heatmap
        4. 结束时发送 processingFinished 并释放同步事件
        """
        logging.getLogger("HWR").info("SimpleDozor: Monitoring output...")
        run_number = 1

        try:
            # 1. 初始信号构建
            try:
                dc_params = HWR.beamline.collect.current_dc_parameters or {}
                osc_seq = dc_params.get("oscillation_sequence", [{}])[0]
                run_number = dc_params.get("fileinfo", {}).get("run_number", 1)

                num_cols = int(
                    self.params_dict.get(
                        "steps_x", osc_seq.get("number_of_lines", 1)
                    )
                )
                num_rows = int(self.params_dict.get("steps_y", 0))
                if num_rows <= 0:
                    total_images = int(
                        self.params_dict.get(
                            "images_num", osc_seq.get("number_of_images", 0)
                        )
                    )
                    num_rows = int(total_images / num_cols) if num_cols > 0 else 1
                    if num_rows <= 0:
                        num_rows = 1

                mesh_range = osc_seq.get("mesh_range", (0, 0))
                width_mm = float(
                    self.params_dict.get("dx_mm", mesh_range[0] / 1000.0)
                )
                height_mm = float(
                    self.params_dict.get("dy_mm", mesh_range[1] / 1000.0)
                )

                # 获取 Pixels per MM
                try:
                    diff = HWR.beamline.diffractometer
                    px_per_mm_y, px_per_mm_z = diff.getCalibrationData(
                        diff.zoomMotor.get_value()
                    )
                except Exception:
                    px_per_mm_y, px_per_mm_z = 500.0, 500.0
                
                try:
                    beam_x, beam_y = HWR.beamline.beam.get_beam_position_on_screen()
                except Exception:
                    beam_x, beam_y = 0.0, 0.0
                self._cached_screen_calib = (px_per_mm_y, px_per_mm_z, beam_x, beam_y)

                start_payload = {
                    "id": run_number,
                    "runId": run_number,
                    "numCols": num_cols,
                    "numRows": num_rows,
                    "width": width_mm,
                    "height": height_mm,
                    "cellWidth": (width_mm / num_cols) * 1000,
                    "cellHeight": (height_mm / num_rows) * 1000,
                    "pixelsPerMMX": px_per_mm_y,
                    "pixelsPerMMY": px_per_mm_z,
                    "status": "started",
                    "resultType": "heatmap",
                    "algorithm": "dozor",
                }

                logging.getLogger("HWR").info(
                    f"SimpleDozor: Link Run {run_number}, Scale={px_per_mm_y:.1f}"
                )
                self.emit("newProcessingRun", start_payload)
                self.emit("processingStarted", start_payload)
                gevent.sleep(0.05)

            except Exception as e:
                logging.getLogger("HWR").error(f"SimpleDozor: Payload error: {e}")

            # 2. 容器准备
            if self.results_raw is None:
                self.results_raw = {}
            if "results_clean" not in self.__dict__ or self.results_clean is None:
                self.results_clean = {}
            self.results_clean.setdefault("heatmap", {})

            # 3. 循环解析
            last_push_time = 0.0
            pending_start = None
            pending_end = None
            try:
                for line in process.stdout:
                    stripped = line.strip()
                    if stripped:
                        logging.getLogger("HWR").debug(f"[DOZOR STDOUT] {stripped}")
                    if "|" in line and "image" not in line and "SPOTS" not in line:
                        try:
                            clean_line = line.replace("|", " ")
                            listLine = shlex.split(clean_line)
                            if len(listLine) >= 3 and listLine[0].isdigit():
                                img_num = int(listLine[0])
                                first_img = self.params_dict.get("first_image_num", 1)
                                relative_index = img_num - first_img
                                total_images = self.params_dict.get("images_num", 0)

                                if 0 <= relative_index < total_images:
                                    if "no results" in line:
                                        spots = int(listLine[1])
                                        score = 0.0
                                        resolution = 50.0
                                    elif len(listLine) >= 12:
                                        spots = int(listLine[1])
                                        int_aver = float(listLine[2])
                                        main_score = float(listLine[-3])
                                        spot_score = float(listLine[-2])
                                        score = round(spots * math.sqrt(max(int_aver, 0.0)) / 10.0, 2)
                                        resolution = float(listLine[-1])
                                    else:
                                        spots = int(listLine[1])
                                        score = (
                                            float(listLine[2])
                                            if len(listLine) > 2
                                            else 0.0
                                        )
                                        resolution = (
                                            float(listLine[3])
                                            if len(listLine) > 3
                                            else 0.0
                                        )

                                    self.results_raw.setdefault("score", {})[
                                        relative_index
                                    ] = score
                                    self.results_raw.setdefault("spots_num", {})[
                                        relative_index
                                    ] = spots
                                    self.results_raw.setdefault(
                                        "spots_resolution", {}
                                    )[relative_index] = resolution

                                    if pending_start is None or relative_index < pending_start:
                                        pending_start = relative_index
                                    if pending_end is None or relative_index > pending_end:
                                        pending_end = relative_index

                                    now = time.time()
                                    if now - last_push_time >= 0.3:
                                        self.align_processing_results(
                                            pending_start, pending_end
                                        )
                                        update_payload = self.results_clean.copy()
                                        update_payload["id"] = run_number
                                        self.emit(
                                            "processingResultsUpdate",
                                            (False, update_payload),
                                        )
                                        self._push_grid_result()
                                        last_push_time = now
                                        pending_start = None
                                        pending_end = None
                                        gevent.sleep(0)

                        except Exception as e:
                            logging.getLogger("HWR").warning(f"SimpleDozor parse error: {e}")
            except Exception as e:
                logging.getLogger("HWR").error(
                    f"SimpleDozor: Monitor loop error: {e}"
                )

            # 4. 结束处理
            total_images = self.params_dict.get("images_num", 0)
            if total_images > 0:
                self.align_processing_results(0, total_images - 1)

            logging.getLogger("HWR").info("SimpleDozor: Process finished.")

            final_payload = self.results_clean.copy()
            final_payload["id"] = run_number

            self.emit("processingResultsUpdate", (True, final_payload))
            self._push_grid_result()
            self.emit("processingFinished")
            self.set_processing_status("Success")
            

        finally:
            # 无论正常结束还是异常退出，都确保释放同步事件，避免 X-ray Centring 死锁
            self.started = False
            self.processing_done_event.set()
            if hasattr(self, "done_event") and self.done_event is not None:
                self.done_event.set()

    def set_processing_status(self, status):
        if self.data_collection is not None and hasattr(
            self.data_collection, "set_online_processing_results"
        ):
            try:
                AbstractOnlineProcessing.set_processing_status(self, status)
            except Exception as e:
                logging.getLogger("HWR").warning(
                    f"SimpleDozor: Ignored parent store_processing_results error: {e}"
                )
        else:
            logging.getLogger("HWR").info(
                f"SimpleDozor: Processing Status -> {status}"
            )