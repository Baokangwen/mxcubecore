import logging
import os
import gevent
import cv2
import lucid3
from mxcubecore import HardwareRepository as HWR
from mxcubecore.HardwareObjects.abstract.AbstractXrayCentring import (
    AbstractXrayCentring,
)
from mxcubecore.model import queue_model_objects as qmo


class BL19U1XrayCentring(AbstractXrayCentring):
    def __init__(self, name):
        super().__init__(name)
        self.queue_entry = None
        self.log = logging.getLogger("HWR")
        self.user_log = logging.getLogger("user_level_log")

        # 预声明 YAML 配置属性，确保 HardwareRepository.load_from_yaml 正确注入
        self.use_optical_centring = True
        self.use_lucid3 = True
        self.default_cell_width = 50.0
        self.default_cell_height = 50.0
        self.default_2d_cols = 5
        self.default_2d_rows = 5
        self.default_1d_rows = 5
        self.exposure_time = 0.1
        self.mesh_transmission = 10.0

    def init(self):
        super().init()
        self.use_optical_centring = bool(self.use_optical_centring)
        self.use_lucid3 = bool(self.use_lucid3)
        self.default_cell_width = float(self.default_cell_width)
        self.default_cell_height = float(self.default_cell_height)
        self.default_2d_cols = int(self.default_2d_cols)
        self.default_2d_rows = int(self.default_2d_rows)
        self.default_1d_rows = int(self.default_1d_rows)
        self.exposure_time = float(self.exposure_time)
        self.mesh_transmission = (
            float(self.mesh_transmission)
            if self.mesh_transmission is not None
            else None
        )

    # ==================== 队列生命周期接口 ====================

    def pre_execute(self, queue_entry):
        self.queue_entry = queue_entry
        self.user_log.info("[XrayCentring] pre_execute")

    def execute(self):
        return self.run()

    def post_execute(self):
        self.user_log.info("[XrayCentring] post_execute")

    # ==================== 核心无人化入口 ====================

    def run(
        self,
        grid_2d=None,
        run_optical=None,
        wf_fileinfo=None,
        sample_lims_id=None,
        clear_old_shapes=False,
    ):
        """
        完整 3D X-ray 定心流程：
        0. 清理旧形状（无人化模式）+ MD2 切 Centring 并执行自动光学粗定心
        1. 自动创建 2D 网格（结合 lucid3 识别 Loop 中心）并执行 0° 2D Mesh 扫描 + SimpleDozor 打分
        2. 移动到 2D 最高分点
        3. Phi 旋转 +90°
        4. 创建 1D 竖直网格并执行 90° 1D Line 扫描 + SimpleDozor 打分
        5. 移动到最终 3D 中心、保存定心点并返回电机位置字典
        """
        diff = HWR.beamline.diffractometer
        sv = HWR.beamline.sample_view
        do_optical = self.use_optical_centring if run_optical is None else run_optical

        # 记录定心前的原始透过率，供 2D/1D 结束后恢复（避免影响后续 OSC 收集）
        orig_transmission = None
        if self.mesh_transmission is not None:
            try:
                if getattr(HWR.beamline, "transmission", None) is not None:
                    orig_transmission = round(
                        float(HWR.beamline.transmission.get_value()), 2
                    )
            except Exception as ex:
                self.log.warning(f"[XrayCentring] 读取原始透过率失败: {ex}")

        try:
            # 无人化模式不复用旧网格时，先清掉上个样品残留的 Grid/Point
            if clear_old_shapes and grid_2d is None:
                try:
                    if hasattr(sv, "clear_all"):
                        sv.clear_all()
                    elif hasattr(sv, "delete_all_shapes"):
                        sv.delete_all_shapes()
                except Exception as ex:
                    self.log.warning(f"[XrayCentring] 清理旧形状异常（忽略继续）: {ex}")

            # --- Step 0: MD2 光学粗定心 ---
            if do_optical and grid_2d is None:
                self.user_log.info(
                    "[XrayCentring] 0/5 切换 Centring 并启动 MD2 自动光学定心..."
                )
                try:
                    if diff.get_current_phase() != "Centring":
                        diff.set_phase("Centring")
                        if hasattr(diff, "_wait_ready"):
                            diff._wait_ready(30000)
                        else:
                            diff.wait_ready()
                    try:
                        diff.start_auto_sample_centring("LOOP_CENTRING_ONLY")
                    except TypeError:
                        diff.start_auto_sample_centring()
                    if hasattr(diff, "_wait_ready"):
                        diff._wait_ready(30000)
                    else:
                        diff.wait_ready()
                    gevent.sleep(0.5)
                except Exception as ex:
                    self.log.warning(
                        f"[XrayCentring] MD2 光学定心异常，继续尝试 lucid3 定位: {ex}"
                    )

            # --- Step 1: 准备 2D 网格并执行 0° 2D Mesh 扫描 ---
            if grid_2d is None:
                center_x, center_y = self._detect_loop_center()
                self.user_log.info(
                    f"[XrayCentring] 1/5 自动创建 2D 网格 (中心像素: {center_x:.1f}, {center_y:.1f})..."
                )
                grid_2d = self._create_grid(
                    center_x=center_x,
                    center_y=center_y,
                    num_cols=self.default_2d_cols,
                    num_rows=self.default_2d_rows,
                    cell_w=self.default_cell_width,
                    cell_h=self.default_cell_height,
                    label="XrayCentring_2D",
                )
            else:
                self.user_log.info("[XrayCentring] 1/5 使用已有 2D 网格启动 0° Mesh 扫描...")

            self._trigger_mesh_scan(
                grid_2d,
                increment_run=False,
                tag="XrayCentring_2D",
                wf_fileinfo=wf_fileinfo,
                sample_lims_id=sample_lims_id,
            )
            self._wait_online_processing(timeout=120)

            best_2d, score_2d = self._find_best_cell(grid_2d)
            if best_2d is None or score_2d <= 0:
                self.user_log.warning(
                    "[XrayCentring] 2D 扫描未检测到有效衍射信号 (score=0)。"
                )
                return None

            # --- Step 2: 移动到 2D 最高分点 ---
            cx_2d, cy_2d = self._cell_index_to_screen_coord(grid_2d, best_2d)
            pos_2d = diff.get_centred_point_from_coord(cx_2d, cy_2d, return_by_names=True)
            self.user_log.info(
                f"[XrayCentring] 2/5 锁定 2D 最佳点 Cell={best_2d} (Score={score_2d:.1f})，移动到位..."
            )
            diff.move_sync_motors(pos_2d, wait=True)

            # --- Step 3: Phi 旋转 +90° ---
            curr_phi = diff.phiMotor.get_value()
            target_phi = curr_phi + 90.0
            self.user_log.info(
                f"[XrayCentring] 3/5 旋转 phi: {curr_phi:.2f}° -> {target_phi:.2f}°"
            )
            diff.phiMotor.set_value(target_phi)
            diff.wait_ready()

            # --- Step 4: 创建 1D 竖直网格并执行 90° 线扫描 ---
            gd_2d = grid_2d.as_dict()
            cell_w = float(
                gd_2d.get("cell_width", self.default_cell_width) or self.default_cell_width
            )
            cell_h = float(
                gd_2d.get("cell_height", self.default_cell_height)
                or self.default_cell_height
            )
            num_rows_1d = int(
                gd_2d.get("num_rows", self.default_1d_rows) or self.default_1d_rows
            )

            beam_x, beam_y = HWR.beamline.beam.get_beam_position_on_screen()
            self.user_log.info(
                f"[XrayCentring] 4/5 创建 1D 竖直网格 (1x{num_rows_1d}) 并启动线扫描..."
            )
            grid_1d = self._create_grid(
                center_x=beam_x,
                center_y=beam_y,
                num_cols=1,
                num_rows=num_rows_1d,
                cell_w=cell_w,
                cell_h=cell_h,
                label="XrayCentring_1D",
            )
            self._trigger_mesh_scan(
                grid_1d,
                increment_run=True,
                tag="XrayCentring_1D",
                sample_lims_id=sample_lims_id,
            )
            self._wait_online_processing(timeout=60)

            best_1d, score_1d = self._find_best_cell(grid_1d)
            if best_1d is None or score_1d <= 0:
                self.user_log.warning(
                    "[XrayCentring] 1D 线扫未检测到有效衍射，移回 2D 中心位置。"
                )
                diff.move_sync_motors(pos_2d, wait=True)
                return pos_2d

            # --- Step 5: 移动到最终 3D 中心并保存 ---
            cx_1d, cy_1d = self._cell_index_to_screen_coord(grid_1d, best_1d)
            pos_3d = diff.get_centred_point_from_coord(cx_1d, cy_1d, return_by_names=True)
            self.user_log.info(
                f"[XrayCentring] 5/5 锁定 1D 最佳点 Cell={best_1d} (Score={score_1d:.1f})，移动到最终 3D 中心..."
            )
            diff.move_sync_motors(pos_3d, wait=True)

            if hasattr(HWR.beamline.sample_view, "add_shape_from_mpos"):
                HWR.beamline.sample_view.add_shape_from_mpos([pos_3d], (cx_1d, cy_1d), "P")

            self.user_log.info(f"[XrayCentring] 三维 X-ray 定心完成！最终位置: {pos_3d}")
            return pos_3d
        finally:
            if orig_transmission is not None:
                collect_hwobj = getattr(HWR.beamline, "collect", None)
                if collect_hwobj and isinstance(
                    getattr(collect_hwobj, "current_dc_parameters", None), dict
                ):
                    collect_hwobj.current_dc_parameters["transmission"] = (
                        orig_transmission
                    )
                try:
                    HWR.beamline.transmission.set_value(orig_transmission)
                    gevent.sleep(2.0)  # 等待 4 片滤片物理到位及 force_update 完成
                    self.user_log.info(
                        f"[XrayCentring] 已恢复透过率至 {orig_transmission:.2f}%"
                    )
                except Exception as ex:
                    self.log.warning(f"[XrayCentring] 恢复原始透过率失败: {ex}")

    # ==================== lucid3 与网格辅助方法 ====================

    def _grab_camera_image(self):
        """复用 BL19U1Collect 验证过的 _camera.takeSnapshot 接口获取 OpenCV 图像"""
        tmp_path = "/tmp/xray_centring_lucid3.jpg"
        cam = getattr(HWR.beamline.sample_view, "_camera", None) or getattr(
            HWR.beamline.sample_view, "camera", None
        )
        if cam is not None and hasattr(cam, "takeSnapshot"):
            cam.takeSnapshot(tmp_path)
            gevent.sleep(0.2)
            img = cv2.imread(tmp_path, cv2.IMREAD_COLOR)
            if img is not None:
                return img

        # 兜底读取 oav-camera.xml 配置的缓存图
        aux_path = getattr(cam, "image_aux", "/tmp/md2imageaux.jpg")
        return cv2.imread(aux_path, cv2.IMREAD_COLOR)

    def _detect_loop_center(self):
        """用 lucid3 识别 Loop 中心并换算到 MD2 坐标系；失败或越界时回退到光束中心"""
        beam_x, beam_y = HWR.beamline.beam.get_beam_position_on_screen()
        if not self.use_lucid3:
            return beam_x, beam_y

        try:
            img = self._grab_camera_image()
            if img is None:
                self.log.warning("[XrayCentring] 无法获取相机图像，回退到光束中心。")
                return beam_x, beam_y

            img_h, img_w = img.shape[:2]
            img_rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
            info, x, y = lucid3.find_loop(img_rgb)
            if x is not None and y is not None and x > 0 and y > 0:
                cam = getattr(HWR.beamline.sample_view, "_camera", None) or getattr(
                    HWR.beamline.sample_view, "camera", None
                )
                view_w = cam.get_width() if (cam and hasattr(cam, "get_width")) else 0
                view_h = cam.get_height() if (cam and hasattr(cam, "get_height")) else 0

                # 若 camera 返回的也是原图尺寸，则用 2*beam_pos 估算显示坐标系尺寸
                if (
                    view_w <= 0
                    or view_h <= 0
                    or (view_w == img_w and beam_x < img_w * 0.35)
                ):
                    view_w = beam_x * 2.0
                    view_h = beam_y * 2.0

                sx = float(x) * (float(view_w) / float(img_w))
                sy = float(y) * (float(view_h) / float(img_h))

                if 0 < sx < view_w and 0 < sy < view_h:
                    self.log.info(
                        f"[XrayCentring] lucid3 识别成功 ({info}): "
                        f"raw=({x:.1f}, {y:.1f}) [{img_w}x{img_h}] -> "
                        f"view=({sx:.1f}, {sy:.1f}) [{view_w:.0f}x{view_h:.0f}]"
                    )
                    return sx, sy

                self.log.warning(
                    f"[XrayCentring] lucid3 换算坐标越界 ({sx:.1f}, {sy:.1f})，回退到光束中心。"
                )
            else:
                self.log.warning(
                    f"[XrayCentring] lucid3 未识别到 Loop ({info})，回退到光束中心。"
                )
        except Exception as ex:
            self.log.warning(f"[XrayCentring] lucid3 识别异常，回退到光束中心: {ex}")

        return beam_x, beam_y

    def _create_grid(
        self, center_x, center_y, num_cols, num_rows, cell_w, cell_h, label
    ):
        """
        在 sample_view 中按中心像素坐标创建 Grid 并唯一选中：
        - 按 BL19U1Collect 约定，cp_list[0] 存左上角点 (left, top) 的电机坐标
        - 使用 sv.add_shape_from_mpos 正确实例化 Grid，避免 Grid() 缺参报错
        """
        diff = HWR.beamline.diffractometer
        sv = HWR.beamline.sample_view

        px_per_mm_x, px_per_mm_y = diff.get_pixels_per_mm()
        w_px = (num_cols * cell_w / 1000.0) * px_per_mm_x
        h_px = (num_rows * cell_h / 1000.0) * px_per_mm_y

        left = center_x - w_px / 2.0
        top = center_y - h_px / 2.0

        # 计算左上角点 (left, top) 及中心点电机坐标，与前端 update_shapes 保持一致
        mpos_top_left = diff.get_centred_point_from_coord(
            left, top, return_by_names=True
        )
        mpos_center = diff.get_centred_point_from_coord(
            center_x, center_y, return_by_names=True
        )
        beam_x, beam_y = HWR.beamline.beam.get_beam_position_on_screen()

        grid = sv.add_shape_from_mpos([mpos_top_left, mpos_center], (left, top), "G")
        grid.update_from_dict(
            {
                "screen_coord": [left, top],
                "num_cols": int(num_cols),
                "num_rows": int(num_rows),
                "cell_width": float(cell_w),
                "cell_height": float(cell_h),
                "cell_h_space": 0.0,
                "cell_v_space": 0.0,
                "width": float(w_px),
                "height": float(h_px),
                "pixels_per_mm": [px_per_mm_x, px_per_mm_y],
                "beam_pos": [beam_x, beam_y],
                "label": label,
            }
        )

        # 取消旧形状选中，确保当前网格成为 selected_shapes[0]
        if hasattr(sv, "de_select_all"):
            sv.de_select_all()
        if hasattr(sv, "select_shape") and getattr(grid, "id", None):
            sv.select_shape(grid.id)
        if hasattr(sv, "emit"):
            sv.emit("shapesChanged")
        return grid

    # ==================== 扫描与打分辅助方法 ====================

    def _ensure_base_dc_params(self, params):
        """冷启动 current_dc_parameters 为空时，补齐 LIMS 入库与采集所需的默认字段"""
        session = getattr(HWR.beamline, "session", None)
        session_id = getattr(session, "session_id", None)

        defaults = {
            "comments": "",
            "in_interleave": None,
            "in_queue": False,
            "take_video": False,
            "take_snapshots": 1,
            "shutterless": True,
            "sessionId": str(session_id) if session_id else "",
            "sample_reference": {
                "spacegroup": 0,
                "cell": "0,0,0,0,0,0",
                "blSampleId": -1,
            },
            "processing": "True",
            "processing_offline": True,
            "residues": 200,
            "dark": 1,
            "anomalous": False,
            "skip_images": False,
            "detector_binning_mode": None,
            "detector_roi_mode": 0,
            "do_inducedraddam": False,
        }
        for k, v in defaults.items():
            params.setdefault(k, v)

        # 冷启动未带入能量/透过率/分辨率时，从当前硬件实时读取兜底
        if "energy" not in params and getattr(HWR.beamline, "energy", None):
            params["energy"] = round(float(HWR.beamline.energy.get_value()), 4)
        if "transmission" not in params and getattr(HWR.beamline, "transmission", None):
            params["transmission"] = round(
                float(HWR.beamline.transmission.get_value()), 2
            )
        if "resolution" not in params and getattr(HWR.beamline, "resolution", None):
            params["resolution"] = {
                "upper": round(float(HWR.beamline.resolution.get_value()), 2)
            }

    def _ensure_fileinfo(
        self, existing_fileinfo, increment_run=False, override_fileinfo=None
    ):
        """按队列传入样品路径初始化 fileinfo，并在目标目录/ramdisk 已有同名首帧时自动顺延 run_number"""
        session = HWR.beamline.session
        fileinfo = dict(existing_fileinfo or {})
        if override_fileinfo:
            for k in (
                "directory",
                "process_directory",
                "archive_directory",
                "prefix",
                "run_number",
                "suffix",
            ):
                if override_fileinfo.get(k):
                    fileinfo[k] = override_fileinfo[k]

        if not fileinfo.get("directory"):
            fileinfo["directory"] = session.get_image_directory()
        if not fileinfo.get("process_directory"):
            orig_dir = fileinfo["directory"]
            if "RAW_DATA" in orig_dir:
                fileinfo["process_directory"] = orig_dir.replace(
                    "RAW_DATA", "PROCESSED_DATA", 1
                )
            else:
                fileinfo["process_directory"] = session.get_process_directory()
        if not fileinfo.get("archive_directory"):
            try:
                pt = qmo.PathTemplate()
                pt.directory = fileinfo["directory"]
                fileinfo["archive_directory"] = pt.get_archive_directory()
            except Exception:
                fileinfo["archive_directory"] = fileinfo["directory"]
        if not fileinfo.get("suffix"):
            fileinfo["suffix"] = getattr(session, "file_suffix", "cbf") or "cbf"

        run_num = int(fileinfo.get("run_number", 1) or 1)
        if increment_run:
            run_num += 1
        prefix = fileinfo.get("prefix") or "xray_centring"
        suffix = fileinfo["suffix"]

        # 避免同一样品重复跑或跨任务撞上旧 CBF（防止 SimpleDozor 误读残留文件）
        check_dirs = [fileinfo["directory"]]
        if "RAW_DATA" in fileinfo["directory"]:
            proposal_user = f"{session.proposal_code}{session.proposal_number}"
            sub_dir = (
                fileinfo["directory"].split("RAW_DATA")[1].replace("//", "/").lstrip("/")
            )
            ram_dir = (
                os.path.normpath(os.path.join("/ramdisk", sub_dir))
                if sub_dir.startswith(proposal_user)
                else os.path.normpath(os.path.join("/ramdisk", proposal_user, sub_dir))
            )
            check_dirs.append(ram_dir)

        while any(
            os.path.exists(os.path.join(d, f"{prefix}_{run_num}_10001.{suffix}"))
            or os.path.exists(os.path.join(d, f"{prefix}_{run_num}_0001.{suffix}"))
            for d in check_dirs
        ):
            run_num += 1

        fileinfo["prefix"] = prefix
        fileinfo["run_number"] = run_num
        fileinfo["template"] = f"{prefix}_{run_num}_%004d.{suffix}"
        fileinfo.pop("filename", None)
        return fileinfo

    def _build_dozor_params(
        self, fileinfo, num_cols, num_rows, horiz_range, vert_range, start_phi
    ):
        """按 SimpleDozor 约定构造字典入参（优先复用 BL19U1Collect 生成的 dozorAllFile 目录）"""
        collect_params = (
            getattr(HWR.beamline.collect, "current_dc_parameters", None) or {}
        )
        dozor_all_file = collect_params.get("dozorAllFile")

        if dozor_all_file:
            real_dir = os.path.dirname(dozor_all_file)
        else:
            orig_dir = fileinfo["directory"]
            if "RAW_DATA" in orig_dir:
                session = HWR.beamline.session
                proposal_user = f"{session.proposal_code}{session.proposal_number}"
                sub_dir = orig_dir.split("RAW_DATA")[1].replace("//", "/").lstrip("/")
                if sub_dir.startswith(proposal_user):
                    real_dir = os.path.normpath(os.path.join("/ramdisk", sub_dir))
                else:
                    real_dir = os.path.normpath(
                        os.path.join("/ramdisk", proposal_user, sub_dir)
                    )
            else:
                real_dir = orig_dir

        prefix = fileinfo["prefix"]
        run_num = fileinfo["run_number"]
        suffix = fileinfo.get("suffix") or "cbf"
        template = os.path.join(real_dir, f"{prefix}_{run_num}_?????.{suffix}")

        return {
            "process_directory": fileinfo["process_directory"],
            "template": template,
            "first_image_num": 10001,
            "images_num": num_cols * num_rows,
            "steps_x": num_cols,
            "steps_y": num_rows,
            "dx_mm": horiz_range / 1000.0,
            "dy_mm": vert_range / 1000.0,
            "exp_time": self.exposure_time,
            "osc_range": 0.0,
            "osc_start": start_phi,
        }

    def _trigger_mesh_scan(
        self,
        grid,
        increment_run=False,
        tag="XrayCentring_Mesh",
        wf_fileinfo=None,
        sample_lims_id=None,
    ):
        """刷新 BL19U1Collect 网格参数、执行采集并触发 SimpleDozor 在线打分"""
        collect_hwobj = HWR.beamline.collect
        diff = HWR.beamline.diffractometer
        sv = HWR.beamline.sample_view
        gd = grid.as_dict() if hasattr(grid, "as_dict") else {}

        num_cols = int(gd.get("num_cols", 1) or 1)
        num_rows = int(gd.get("num_rows", 1) or 1)
        cell_w = float(
            gd.get("cell_width", self.default_cell_width) or self.default_cell_width
        )
        cell_h = float(
            gd.get("cell_height", self.default_cell_height) or self.default_cell_height
        )
        horiz_range = num_cols * cell_w
        vert_range = num_rows * cell_h
        total_images = num_cols * num_rows

        # Grid.as_dict() 输出字段名为 motor_positions（左上角点），兼容 motors 与实时读取
        motors = gd.get("motor_positions") or gd.get("motors") or diff.get_positions()

        # 唯一选中当前网格，确保 BL19U1Collect._get_mesh_shape() 与 SimpleDozor 读到同一网格
        if hasattr(sv, "de_select_all"):
            sv.de_select_all()
        if hasattr(sv, "select_shape") and getattr(grid, "id", None):
            sv.select_shape(grid.id)

        # 刷新 BL19U1Collect 内部的 mesh_* 实例属性，且 mesh_center 需为 CentredPosition 对象
        mesh_center_obj = qmo.CentredPosition(motors)
        collect_hwobj.set_mesh_scan_parameters(
            num_cols,
            total_images,
            mesh_center_obj,
            {"horizontal_range": horiz_range, "vertical_range": vert_range},
        )

        mesh_params = dict(collect_hwobj.current_dc_parameters or {})
        self._ensure_base_dc_params(mesh_params)
        for key in (
            "wavelength",
            "collection_id",
            "group_id",
            "dozorAllFile",
            "actualCenteringPosition",
            "xtalSnapshotFullPath1",
            "flux",
            "flux_end",
            "status",
        ):
            mesh_params.pop(key, None)

        if sample_lims_id is not None:
            try:
                sid = int(sample_lims_id)
                if sid > 0:
                    mesh_params.setdefault("sample_reference", {})["blSampleId"] = sid
            except (TypeError, ValueError):
                pass

        res = mesh_params.get("resolution")
        if isinstance(res, (int, float)):
            mesh_params["resolution"] = {"upper": round(float(res), 2)}

        fileinfo = self._ensure_fileinfo(
            mesh_params.get("fileinfo"),
            increment_run=increment_run,
            override_fileinfo=wf_fileinfo,
        )
        mesh_params["fileinfo"] = fileinfo

        start_phi = float(motors.get("phi", 0.0) or 0.0)
        if self.mesh_transmission is not None:
            mesh_params["transmission"] = round(float(self.mesh_transmission), 2)
        mesh_params["experiment_type"] = "Mesh"
        mesh_params["processing_online"] = "Mesh"
        mesh_params["motors"] = motors
        mesh_params["take_snapshots"] = 0 if tag == "XrayCentring_1D" else 1
        mesh_params["mesh_range"] = {
            "horizontal_range": horiz_range,
            "vertical_range": vert_range,
        }
        mesh_params["oscillation_sequence"] = [
            {
                "exposure_time": self.exposure_time,
                "kappaStart": 0,
                "phiStart": 0,
                "start": start_phi,
                "range": 0.0,
                "number_of_images": num_cols,
                "start_image_number": 1,
                "overlap": 0,
                "number_of_passes": 1,
                "number_of_lines": num_rows,
                "mesh_range": (horiz_range, vert_range),
                "num_triggers": 0,
                "num_images_per_trigger": 0,
            }
        ]

        collect_hwobj.current_dc_parameters = mesh_params

        # 提前异步挂起 SimpleDozor（先等 _mesh_files_ready=True，不提前碰 NFS）
        # 探测器拍完图瞬间即与 LIMS / 切 Phase / MySQL 并行开算
        online_proc = getattr(HWR.beamline, "online_processing", None)
        if online_proc is not None:
            collect_hwobj._mesh_files_ready = False
            if hasattr(online_proc, "processing_done_event"):
                online_proc.processing_done_event.clear()
            dozor_params = self._build_dozor_params(
                fileinfo=fileinfo,
                num_cols=num_cols,
                num_rows=num_rows,
                horiz_range=horiz_range,
                vert_range=vert_range,
                start_phi=start_phi,
            )
            gevent.spawn(online_proc.run_processing, dozor_params)

        try:
            collect_hwobj.do_collect(tag)
        finally:
            # 防止 do_collect 异常退出导致 SimpleDozor 一直等待
            collect_hwobj._mesh_files_ready = True

    def _wait_online_processing(self, timeout=120):
        online_proc = getattr(HWR.beamline, "online_processing", None)
        if online_proc is None:
            return
        if hasattr(online_proc, "wait_processing_done"):
            online_proc.wait_processing_done(timeout=timeout)
        elif hasattr(online_proc, "processing_done_event"):
            online_proc.processing_done_event.wait(timeout=timeout)
        gevent.sleep(0.5)

    def _find_best_cell(self, grid):
        result = getattr(grid, "result", None) or {}
        heatmap = result.get("heatmap", result) if isinstance(result, dict) else {}
        best_cell, best_score = None, 0.0
        for cell_key, val in heatmap.items():
            try:
                score = float(val[0]) if isinstance(val, (list, tuple)) else float(val)
                if score > best_score:
                    best_score = score
                    best_cell = int(cell_key)
            except Exception:
                continue
        return best_cell, best_score

    def _cell_index_to_screen_coord(self, grid, cell_idx):
        gd = grid.as_dict()
        num_cols = int(gd.get("num_cols", 1))
        cell_w = float(gd.get("cell_width", 0)) + float(gd.get("cell_h_space", 0))
        cell_h = float(gd.get("cell_height", 0)) + float(gd.get("cell_v_space", 0))
        left, top = gd.get("screen_coord", [0, 0])[:2]

        idx0 = cell_idx - 1
        row = idx0 // num_cols
        col_in_row = idx0 % num_cols
        col = (num_cols - 1 - col_in_row) if (row % 2 == 1) else col_in_row

        px_per_mm_x, px_per_mm_y = HWR.beamline.diffractometer.get_pixels_per_mm()
        cx = left + (col + 0.5) * (cell_w / 1000.0) * px_per_mm_x
        cy = top + (row + 0.5) * (cell_h / 1000.0) * px_per_mm_y
        return cx, cy