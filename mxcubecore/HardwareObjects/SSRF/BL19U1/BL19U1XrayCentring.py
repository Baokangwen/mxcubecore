import logging
import math
import os
import gevent
import cv2
import numpy as np
import lucid3
from lucid3 import lucid_core as lc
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
        self.target_phiz = None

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
        self.target_phiz = (
            float(self.target_phiz)
            if self.target_phiz is not None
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
1. 实时读取当前光斑尺寸作为步长，并用 lucid3 圈出 Loop 外接框动态创建 2D 网格，执行 0° 2D Mesh 扫描 + SimpleDozor 打分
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
                        diff.set_phase("Centring", wait=True, timeout=60)
                    try:
                        diff.start_auto_sample_centring("LOOP_CENTRING_ONLY")
                    except TypeError:
                        diff.start_auto_sample_centring()
                    gevent.sleep(0.3)
                    if hasattr(diff, "_wait_ready"):
                        diff._wait_ready(60)
                    else:
                        diff.wait_ready()
                    gevent.sleep(0.5)
                except Exception as ex:
                    self.log.warning(
                        f"[XrayCentring] MD2 光学定心异常，继续尝试 lucid3 定位: {ex}"
                    )

            # --- Step 0.5: 显式对齐 phiz 旋转主轴基准并写入 MD2 定心寄存器 ---
            if self.target_phiz is not None:
                try:
                    live_pos = self._read_live_motor_positions()
                    curr_phiz = live_pos.get("phiz")
                    if grid_2d is None:
                        if (
                            curr_phiz is None
                            or abs(float(curr_phiz) - self.target_phiz) > 0.0015
                        ):
                            self.user_log.info(
                                f"[XrayCentring] 对齐 phiz 基准: {curr_phiz} -> {self.target_phiz:.4f} mm"
                            )
                            self._move_motors_and_confirm({"phiz": self.target_phiz})
                            after_phiz = self._read_live_motor_positions().get("phiz")
                            self.user_log.info(
                                f"[XrayCentring] phiz 基准对齐完成，当前回读: {after_phiz}"
                            )
                        self._save_centring_positions()
                    else:
                        # 手动/已有网格模式：将网格记录点与当前电机同步对齐到 target_phiz，
                        # 并用 sampx/sampy 反向补偿 -d_phiz，使画面中网格对应的样品物理区域保持不变，
                        # 彻底消除 2D(旧 phiz) 与 1D(target_phiz) 跨步跳变及偏轴甩尾
                        cp_list = getattr(grid_2d, "cp_list", None) or []
                        for cp in cp_list:
                            cp_phiz = getattr(cp, "phiz", None)
                            if (
                                cp_phiz is not None
                                and abs(float(cp_phiz) - self.target_phiz) > 0.0015
                            ):
                                d_phiz_cp = self.target_phiz - float(cp_phiz)
                                phi_cp = float(
                                    getattr(cp, "phi", None)
                                    if getattr(cp, "phi", None) is not None
                                    else (live_pos.get("phi") or 0.0)
                                )
                                phi_cp_rad = math.radians(phi_cp)
                                cp.phiz = round(self.target_phiz, 4)
                                if getattr(cp, "sampx", None) is not None:
                                    cp.sampx = round(
                                        float(cp.sampx)
                                        - d_phiz_cp * math.sin(phi_cp_rad),
                                        4,
                                    )
                                if getattr(cp, "sampy", None) is not None:
                                    cp.sampy = round(
                                        float(cp.sampy)
                                        - d_phiz_cp * math.cos(phi_cp_rad),
                                        4,
                                    )

                        if (
                            curr_phiz is not None
                            and abs(float(curr_phiz) - self.target_phiz) > 0.0015
                        ):
                            d_phiz_live = self.target_phiz - float(curr_phiz)
                            curr_phi_rad = math.radians(
                                float(live_pos.get("phi") or 0.0)
                            )
                            align_targets = {"phiz": self.target_phiz}
                            if live_pos.get("sampx") is not None:
                                align_targets["sampx"] = round(
                                    float(live_pos["sampx"])
                                    - d_phiz_live * math.sin(curr_phi_rad),
                                    4,
                                )
                            if live_pos.get("sampy") is not None:
                                align_targets["sampy"] = round(
                                    float(live_pos["sampy"])
                                    - d_phiz_live * math.cos(curr_phi_rad),
                                    4,
                                )
                            self.user_log.info(
                                f"[XrayCentring] 手动网格同步对齐 phiz 基准并补偿 sampx/sampy: "
                                f"{curr_phiz:.4f} -> {self.target_phiz:.4f} mm"
                            )
                            self._move_motors_and_confirm(align_targets)
                        self._save_centring_positions()
                except Exception as ex:
                    self.log.warning(
                        f"[XrayCentring] 对齐/校验 phiz 基准异常（继续执行）: {ex}"
                    )

            pre_2d_live = self._read_live_motor_positions()
            pre_2d_pos = {
                k: pre_2d_live[k]
                for k in ("phi", "phiy", "phiz", "sampx", "sampy")
                if pre_2d_live.get(k) is not None
            }

            # --- Step 1: 准备 2D 网格并执行 0° 2D Mesh 扫描 ---
            if grid_2d is None:
                cell_w, cell_h = self._get_beam_cell_size_um()
                center_x, center_y, num_cols, num_rows = self._detect_loop_bbox(
                    cell_w=cell_w, cell_h=cell_h
                )
                self.user_log.info(
                    f"[XrayCentring] 1/5 自动创建 2D 网格 ({num_cols}x{num_rows}, "
                    f"步长 {cell_w:.1f}x{cell_h:.1f}um, 中心像素: {center_x:.1f}, {center_y:.1f})..."
                )
                grid_2d = self._create_grid(
                    center_x=center_x,
                    center_y=center_y,
                    num_cols=num_cols,
                    num_rows=num_rows,
                    cell_w=cell_w,
                    cell_h=cell_h,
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
                    "[XrayCentring] 2D 扫描未检测到有效衍射信号 (score=0)，恢复扫描前中心位置。"
                )
                if pre_2d_pos:
                    self._move_motors_and_confirm(pre_2d_pos)
                    self._save_centring_positions()
                return None

            # --- Step 2: 移动到 2D 最高分点并确认物理到位 ---
            cx_2d, cy_2d = self._cell_index_to_screen_coord(grid_2d, best_2d)
            pos_2d = self._calc_2d_weighted_motor_pos(grid_2d, best_2d)
            self.user_log.info(
                f"[XrayCentring] 2/5 锁定 2D 最佳点 Cell={best_2d} (Score={score_2d:.1f})，移动到位: {pos_2d}"
            )
            self._move_motors_and_confirm(pos_2d)
            self._save_centring_positions()

            # --- Step 3: Phi 旋转 +90° 并确认物理到位 ---
            curr_phi = float(
                pos_2d.get("phi", self._read_live_motor_positions().get("phi", 0.0))
                or 0.0
            )
            target_phi = self._compute_orthogonal_phi(curr_phi)
            self.user_log.info(
                f"[XrayCentring] 3/5 旋转 phi: {curr_phi:.2f}° -> {target_phi:.2f}°"
            )
            self._move_motors_and_confirm({"phi": target_phi})

            # --- Step 4: 创建 1D 竖直网格并执行 90° 线扫描 ---
            gd_2d = grid_2d.as_dict()
            cell_w = float(
                gd_2d.get("cell_width", self.default_cell_width) or self.default_cell_width
            )
            cell_h = float(
                gd_2d.get("cell_height", self.default_cell_height)
                or self.default_cell_height
            )
            num_cols_2d = int(
                gd_2d.get("num_cols", self.default_2d_cols) or self.default_2d_cols
            )
            num_rows_2d = int(
                gd_2d.get("num_rows", self.default_1d_rows) or self.default_1d_rows
            )
            # 旋转 90° 后景深偏心会翻转到竖直方向，至少覆盖 2D 最大跨度以防甩出 1D 窗口
            num_rows_1d = max(self.default_1d_rows, num_rows_2d, num_cols_2d)

            beam_x, beam_y = HWR.beamline.beam.get_beam_position_on_screen()
            base_mpos_1d = dict(pos_2d)
            base_mpos_1d["phi"] = round(target_phi, 2)
            self.user_log.info(
                f"[XrayCentring] 4/5 创建 1D 竖直网格 (1x{num_rows_1d}, 步长 {cell_w:.1f}x{cell_h:.1f}um) 并启动线扫描..."
            )
            grid_1d = self._create_grid(
                center_x=beam_x,
                center_y=beam_y,
                num_cols=1,
                num_rows=num_rows_1d,
                cell_w=cell_w,
                cell_h=cell_h,
                label="XrayCentring_1D",
                base_mpos=base_mpos_1d,
            )
            self._trigger_mesh_scan(
                grid_1d,
                increment_run=False,
                tag="XrayCentring_1D",
                wf_fileinfo=wf_fileinfo,
                sample_lims_id=sample_lims_id,
            )
            self._wait_online_processing(timeout=60)

            best_1d, score_1d = self._find_best_cell(grid_1d)
            if best_1d is None or score_1d <= 0:
                self.user_log.warning(
                    "[XrayCentring] 1D 线扫未检测到有效衍射，移回 2D 中心位置。"
                )
                self._move_motors_and_confirm(pos_2d)
                self._save_centring_positions()
                return pos_2d

            # --- Step 5: 移动到最终 3D 中心并保存 ---
            pos_3d = self._calc_1d_weighted_motor_pos(grid_1d, best_1d, pos_2d=pos_2d)
            self.user_log.info(
                f"[XrayCentring] 5/5 锁定 1D 最佳点 Cell={best_1d} (Score={score_1d:.1f})，移动到最终 3D 中心..."
            )
            self._move_motors_and_confirm(pos_3d)
            self._save_centring_positions()

            if hasattr(HWR.beamline.sample_view, "add_shape_from_mpos"):
                bx, by = HWR.beamline.beam.get_beam_position_on_screen()
                HWR.beamline.sample_view.add_shape_from_mpos([pos_3d], (bx, by), "P")
                if hasattr(sv, "emit"):
                    sv.emit("shapesChanged")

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

    # ==================== 电机同步、光斑、lucid3 与网格辅助方法 ====================

    def _read_live_motor_positions(self):
        """直读 MD2 各底层电机当前回读值，规避缓存延迟"""
        diff = HWR.beamline.diffractometer
        pos = dict(diff.get_positions() or {})
        motor_map = {
            "phi": getattr(diff, "phiMotor", None),
            "phiz": getattr(diff, "phizMotor", None),
            "phiy": getattr(diff, "phiyMotor", None),
            "sampx": getattr(diff, "sampleXMotor", None),
            "sampy": getattr(diff, "sampleYMotor", None),
        }
        for name, motor in motor_map.items():
            if motor is not None and hasattr(motor, "get_value"):
                try:
                    val = motor.get_value()
                    if val is not None:
                        pos[name] = float(val)
                except Exception:
                    pass
        return pos

    def _compute_orthogonal_phi(self, base_phi):
        """计算 +90° 正交角度；若超出 phiMotor 软限位则自动回绕或反向 -90°"""
        diff = HWR.beamline.diffractometer
        target_phi = float(base_phi) + 90.0
        phi_motor = getattr(diff, "phiMotor", None)
        if phi_motor is not None and hasattr(phi_motor, "get_limits"):
            try:
                lims = phi_motor.get_limits()
                if (
                    lims
                    and len(lims) >= 2
                    and lims[0] is not None
                    and lims[1] is not None
                ):
                    low_lim, high_lim = float(lims[0]), float(lims[1])
                    if low_lim < high_lim and target_phi > high_lim:
                        if target_phi - 360.0 >= low_lim:
                            target_phi -= 360.0
                        elif float(base_phi) - 90.0 >= low_lim:
                            target_phi = float(base_phi) - 90.0
            except Exception:
                pass
        return target_phi

    def _save_centring_positions(self):
        """将当前定心电机坐标写入 MD2 控制器内部寄存器，防止切换 Phase 或开扫时跳回旧保存点"""
        diff = HWR.beamline.diffractometer
        if not hasattr(diff, "save_centring_positions"):
            return
        try:
            if hasattr(diff, "_wait_ready"):
                diff._wait_ready(30)
            elif hasattr(diff, "wait_ready"):
                diff.wait_ready()
            diff.save_centring_positions()
            self.log.info(
                f"[XrayCentring] save_centring_positions 已同步至 MD2: {self._read_live_motor_positions()}"
            )
        except Exception as ex:
            self.log.warning(f"[XrayCentring] save_centring_positions 异常: {ex}")

    def _move_motors_and_confirm(
        self, target_dict, tol_mm=0.0015, tol_deg=0.05, timeout=30.0
    ):
        """
        驱动电机并轮询编码器实际到位：
        解决 MD2 Exporter 异步下发指令后 State 尚未刷成 Moving 时 wait_ready() 提前放行的问题。
        """
        import time

        diff = HWR.beamline.diffractometer
        clean_targets = {
            k: float(v) for k, v in (target_dict or {}).items() if v is not None
        }
        if not clean_targets:
            return

        if (
            set(clean_targets.keys()) == {"phi"}
            and getattr(diff, "phiMotor", None) is not None
        ):
            diff.phiMotor.set_value(clean_targets["phi"])
        else:
            diff.move_sync_motors(clean_targets, wait=True)

        gevent.sleep(0.25)
        if hasattr(diff, "_wait_ready"):
            diff._wait_ready(int(timeout))
        elif hasattr(diff, "wait_ready"):
            diff.wait_ready()

        deadline = time.time() + float(timeout)
        retried_sync = False
        ready_unsettled_ticks = 0
        while True:
            live_pos = self._read_live_motor_positions()
            unsettled = {}
            for k, target_val in clean_targets.items():
                curr_val = live_pos.get(k)
                if curr_val is None:
                    continue
                if k == "phi":
                    err = abs((float(curr_val) - target_val + 180.0) % 360.0 - 180.0)
                    if err > tol_deg:
                        unsettled[k] = target_val
                else:
                    if abs(float(curr_val) - target_val) > tol_mm:
                        unsettled[k] = target_val

            state_ok = (not hasattr(diff, "get_state")) or (
                diff.get_state() == "Ready"
            )
            if not unsettled and state_ok:
                break

            if state_ok and unsettled:
                ready_unsettled_ticks += 1
                if not retried_sync and ready_unsettled_ticks >= 2:
                    retried_sync = True
                    self.log.info(
                        f"[XrayCentring] 电机已 Ready 但未进容差，补发一次精修定位: {unsettled}, live={live_pos}"
                    )
                    if (
                        set(unsettled.keys()) == {"phi"}
                        and getattr(diff, "phiMotor", None) is not None
                    ):
                        diff.phiMotor.set_value(unsettled["phi"])
                    else:
                        diff.move_sync_motors(unsettled, wait=True)
            else:
                ready_unsettled_ticks = 0

            if time.time() >= deadline:
                self.log.warning(
                    f"[XrayCentring] 电机到位确认超时: target={clean_targets}, live={live_pos}"
                )
                break
            gevent.sleep(0.15)

    def _get_screen_pixels_per_mm(self):
        """统一读取 MD2.getCalibrationData 屏幕比例尺，避免与 get_pixels_per_mm 产生 2 倍偏差"""
        diff = HWR.beamline.diffractometer
        if hasattr(diff, "getCalibrationData"):
            try:
                zoom_val = (
                    diff.zoomMotor.get_value()
                    if getattr(diff, "zoomMotor", None) is not None
                    else None
                )
                ppm_x, ppm_y = diff.getCalibrationData(zoom_val)
                if ppm_x and ppm_y:
                    return float(ppm_x), float(ppm_y)
            except Exception as ex:
                self.log.warning(
                    f"[XrayCentring] getCalibrationData 失败，回退 get_pixels_per_mm: {ex}"
                )
        ppm_x, ppm_y = diff.get_pixels_per_mm()
        return float(ppm_x), float(ppm_y)

    def _get_beam_cell_size_um(self):
        """实时读取 SSRFBeam.get_beam_size() (mm -> um) 作为网格步长；失败时回退默认值"""
        cell_w, cell_h = self.default_cell_width, self.default_cell_height
        beam = getattr(HWR.beamline, "beam", None)
        if beam is None:
            return cell_w, cell_h

        try:
            bx, by = None, None
            if hasattr(beam, "get_beam_size"):
                res = beam.get_beam_size()
                if res and len(res) >= 2:
                    bx, by = res[0], res[1]
            if (bx is None or by is None) and hasattr(beam, "get_beam_info"):
                info = beam.get_beam_info() or {}
                bx = info.get("size_x")
                by = info.get("size_y")

            if bx is not None and by is not None:
                bx, by = float(bx), float(by)
                if bx > 0 and by > 0:
                    # SSRFBeam 返回 mm (如 0.05 -> 50.0 um)；若已大于 5 则视作 um 防止误放大
                    cell_w = round(bx * 1000.0 if bx < 5.0 else bx, 2)
                    cell_h = round(by * 1000.0 if by < 5.0 else by, 2)
                    self.log.info(
                        f"[XrayCentring] 实时读取光斑尺寸作为网格步长: "
                        f"raw=({bx}, {by}) -> {cell_w:.1f} x {cell_h:.1f} um"
                    )
        except Exception as ex:
            self.log.warning(
                f"[XrayCentring] 读取光斑尺寸失败，回退默认步长 ({cell_w}x{cell_h} um): {ex}"
            )

        return cell_w, cell_h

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

    def _detect_loop_bbox(self, cell_w=None, cell_h=None):
        """
        用 lucid3 (OpenCV) 提取 Loop 轮廓并计算 Loop 头部外接框，
        按实时光斑步长动态返回 (center_x, center_y, num_cols, num_rows)。
        识别失败或越界时回退到光束中心 + 默认网格大小。
        """
        cell_w = float(cell_w or self.default_cell_width)
        cell_h = float(cell_h or self.default_cell_height)
        beam_x, beam_y = HWR.beamline.beam.get_beam_position_on_screen()
        fallback = (beam_x, beam_y, self.default_2d_cols, self.default_2d_rows)
        if not self.use_lucid3:
            return fallback

        try:
            img = self._grab_camera_image()
            if img is None:
                self.log.warning("[XrayCentring] 无法获取相机图像，回退默认网格。")
                return fallback

            img_h, img_w = img.shape[:2]
            img_rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)

            # 1. 复用 lucid3.lucid_core 的预处理与轮廓提取
            gray = (
                img_rgb[:, :, 0] * 0.299
                + img_rgb[:, :, 1] * 0.587
                + img_rgb[:, :, 2] * 0.114
            )
            rows, cols = gray.shape
            min_loop_area = rows * cols * lc.MIN_REL_LOOP_AREA

            s0, s1 = lc.SHRINK_OFFSET
            w0, w1 = lc.WHITE_BORDER

            truncated = gray[s0 : rows - 2 * s0, s1 : cols - 2 * s1]
            blurred = cv2.GaussianBlur(truncated, ksize=(11, 9), sigmaX=0)
            enhanced = lc.enhanceContrast(blurred)
            lap = cv2.Laplacian(enhanced, cv2.CV_64F, ksize=5)
            lap_trunc = lap[s0 : rows - 2 * s0, s1 : cols - 2 * s1]
            smooth_lap = cv2.GaussianBlur(lap_trunc, ksize=(21, 11), sigmaX=0)

            kernel_m = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 3), (3, 1))
            morph = cv2.morphologyEx(
                smooth_lap, cv2.MORPH_CLOSE, kernel_m, iterations=lc.CLOSING_ITERATIONS
            )
            morph[morph < 0] = 0
            morph[morph >= 255] = 0
            morph = np.uint8(morph)

            white_border = lc.addWhiteBorder(morph[:], w0, w1)
            thresh = lc.computeThreshold(white_border)
            _, thresh_img = cv2.threshold(white_border, thresh, 255, 0)
            right_border = lc.addWhiteBorderRight(thresh_img[:], w0, w1)
            smooth_th = cv2.GaussianBlur(right_border, ksize=(11, 11), sigmaX=0)
            _, bin_img = cv2.threshold(smooth_th, thresh, 255, cv2.THRESH_BINARY_INV)
            edges = cv2.Canny(bin_img, 0, 2)
            edges_dilated = cv2.dilate(edges, np.ones((3, 3), np.uint8), iterations=1)

            res = cv2.findContours(edges_dilated, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
            contours = res[1] if lc.OPENCV3 else res[0]
            contour = lc.findMaxAreaContour(contours, min_loop_area, debug=False)
            if contour is None:
                self.log.warning("[XrayCentring] lucid3 未检测到 Loop 轮廓，回退默认网格。")
                return fallback

            # 2. 获取 Loop 中心点并把轮廓还原到原图坐标系
            indices = lc.mapContour(contour, bin_img.shape[1])
            status, px, py = lc.findLoopPoint(indices, contour)
            if status != "Coord":
                self.log.warning(f"[XrayCentring] lucid3 定位失败 ({status})，回退默认网格。")
                return fallback

            dx = 2 * s1 - w1
            dy = 2 * s0
            loop_x = float(px + dx)
            loop_y = float(py + dy)

            pts = contour.reshape(-1, 2).astype(float)
            pts[:, 0] += dx
            pts[:, 1] += dy

            # 3. 截掉尖端冰丝与左侧斜杆，只取 Loop 头部主体算外接框
            mask = np.zeros((img_h, img_w), dtype=np.uint8)
            shifted_cnt = pts.astype(np.int32).reshape(-1, 1, 2)
            cv2.drawContours(mask, [shifted_cnt], -1, 255, thickness=cv2.FILLED)

            # 开运算滤除尖端细冰丝和毛刺，不明显缩小 Loop 主体
            open_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
            clean_mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, open_k)
            if cv2.countNonZero(clean_mask) > 50:
                mask = clean_mask

            fg_xs = np.where(np.any(mask > 0, axis=0))[0]
            if len(fg_xs) == 0:
                return fallback

            x_right_raw = int(fg_xs[-1])
            x_min_all = int(fg_xs[0])
            x_stop = max(x_min_all, x_right_raw - int(img_w * 0.38))

            # 先统计每列高度和中轴 y，找到 Loop 最宽截面 (peak_x, peak_h, peak_cy)
            col_stats = {}
            peak_h = 0
            peak_x = x_right_raw
            peak_cy = loop_y
            for x in range(x_right_raw, x_stop - 1, -1):
                ys = np.where(mask[:, x] > 0)[0]
                if len(ys) > 0:
                    y0, y1 = int(ys[0]), int(ys[-1])
                    h = y1 - y0
                    cy_col = 0.5 * (y0 + y1)
                    col_stats[x] = (y0, y1, h, cy_col)
                    if h > peak_h:
                        peak_h = h
                        peak_x = x
                        peak_cy = cy_col

            # 裁掉右端细尖（高度低于峰值 20% 的列）
            x_right = peak_x
            for x in range(x_right_raw, peak_x - 1, -1):
                st = col_stats.get(x)
                if st and st[2] >= max(6, peak_h * 0.20):
                    x_right = x
                    break

            # 从 peak_x 往左找颈部截断点：遇到收窄 (<=65%) 或斜杆导致中轴爬升 (>35% peak_h) 即截断
            max_left_span = int(max(peak_h * 0.85, (x_right - peak_x) * 1.4))
            x_left_limit = max(x_stop, peak_x - max_left_span)
            x_left = x_left_limit
            for x in range(peak_x - 5, x_left_limit - 1, -1):
                st = col_stats.get(x)
                if not st:
                    x_left = x + 1
                    break
                _, _, h, cy_col = st
                if peak_h > 10 and (
                    h <= peak_h * 0.65 or abs(cy_col - peak_cy) > peak_h * 0.35
                ):
                    x_left = x
                    break

            head_ys_min = [
                col_stats[x][0]
                for x in range(x_left, x_right + 1)
                if x in col_stats and col_stats[x][2] >= max(4, peak_h * 0.15)
            ]
            head_ys_max = [
                col_stats[x][1]
                for x in range(x_left, x_right + 1)
                if x in col_stats and col_stats[x][2] >= max(4, peak_h * 0.15)
            ]
            if not head_ys_min:
                bx_min, bx_max = float(np.min(pts[:, 0])), float(np.max(pts[:, 0]))
                by_min, by_max = float(np.min(pts[:, 1])), float(np.max(pts[:, 1]))
            else:
                bx_min = float(x_left)
                bx_max = float(x_right)
                by_min = float(min(head_ys_min))
                by_max = float(max(head_ys_max))

            raw_cx = (bx_min + bx_max) / 2.0
            raw_cy = (by_min + by_max) / 2.0
            raw_bw = bx_max - bx_min
            raw_bh = by_max - by_min

            # 保存诊断叠加图（绿=完整轮廓，红=Loop 头部外接框，蓝十字=lucid3中心点）
            try:
                vis = img.copy()
                shifted_cnt = pts.astype(np.int32).reshape(-1, 1, 2)
                cv2.drawContours(vis, [shifted_cnt], -1, (0, 255, 0), 1)
                cv2.rectangle(
                    vis,
                    (int(bx_min), int(by_min)),
                    (int(bx_max), int(by_max)),
                    (0, 0, 255),
                    2,
                )
                cv2.drawMarker(
                    vis,
                    (int(loop_x), int(loop_y)),
                    (255, 0, 0),
                    cv2.MARKER_CROSS,
                    16,
                    2,
                )
                cv2.imwrite("/tmp/xray_centring_lucid3_bbox.jpg", vis)
            except Exception:
                pass

            # 4. 换算到 Sample View 坐标系
            cam = getattr(HWR.beamline.sample_view, "_camera", None) or getattr(
                HWR.beamline.sample_view, "camera", None
            )
            view_w = cam.get_width() if (cam and hasattr(cam, "get_width")) else 0
            view_h = cam.get_height() if (cam and hasattr(cam, "get_height")) else 0
            if view_w <= 0 or view_h <= 0 or (view_w == img_w and beam_x < img_w * 0.35):
                view_w = beam_x * 2.0
                view_h = beam_y * 2.0

            scale_x = float(view_w) / float(img_w)
            scale_y = float(view_h) / float(img_h)
            cx = raw_cx * scale_x
            cy = raw_cy * scale_y
            bw_px = raw_bw * scale_x
            bh_px = raw_bh * scale_y

            if not (0 < cx < view_w and 0 < cy < view_h):
                self.log.warning(
                    f"[XrayCentring] lucid3 外接框中心越界 ({cx:.1f}, {cy:.1f})，回退默认网格。"
                )
                return fallback

            # 5. 按与 SampleView 一致的屏幕比例尺和实时步长（um）动态计算行列数（加安全上下限）
            ppm_x, ppm_y = self._get_screen_pixels_per_mm()
            bw_um = (bw_px / float(ppm_x)) * 1000.0
            bh_um = (bh_px / float(ppm_y)) * 1000.0

            num_cols = max(3, min(15, int(bw_um / cell_w + 0.35)))
            num_rows = max(3, min(15, int(bh_um / cell_h + 0.35)))

            self.log.info(
                f"[XrayCentring] lucid3 圈框成功: "
                f"raw=({raw_cx:.1f}, {raw_cy:.1f}) [{img_w}x{img_h}] -> "
                f"view=({cx:.1f}, {cy:.1f}) [{view_w:.0f}x{view_h:.0f}] (beam={beam_x:.1f},{beam_y:.1f}), "
                f"box={bw_um:.0f}x{bh_um:.0f}um, step={cell_w:.1f}x{cell_h:.1f}um -> grid={num_cols}x{num_rows}"
            )
            return cx, cy, num_cols, num_rows

        except Exception as ex:
            self.log.warning(f"[XrayCentring] lucid3 圈框异常，回退默认网格: {ex}")
            return fallback

    def _create_grid(
        self,
        center_x,
        center_y,
        num_cols,
        num_rows,
        cell_w,
        cell_h,
        label,
        base_mpos=None,
    ):
        """
        在 sample_view 中按中心像素坐标创建 Grid 并唯一选中：
- 统一使用 _get_screen_pixels_per_mm()，与 MD2.get_centred_point_from_coord 比例尺严格一致
- 支持显式传入 base_mpos（光束中心基准电机坐标），避免电机异步延迟导致 1D 网格角度/起点跑偏
- 按 BL19U1Collect 约定，cp_list[0] 存左上角点 (left, top) 的电机坐标
        """
        diff = HWR.beamline.diffractometer
        sv = HWR.beamline.sample_view

        px_per_mm_x, px_per_mm_y = self._get_screen_pixels_per_mm()
        w_mm = num_cols * cell_w / 1000.0
        h_mm = num_rows * cell_h / 1000.0
        w_px = w_mm * px_per_mm_x
        h_px = h_mm * px_per_mm_y

        left = center_x - w_px / 2.0
        top = center_y - h_px / 2.0
        beam_x, beam_y = HWR.beamline.beam.get_beam_position_on_screen()

        if base_mpos is not None:
            dx_center = (center_x - beam_x) / px_per_mm_x
            dy_center = (center_y - beam_y) / px_per_mm_y
            dx_tl = dx_center - 0.5 * w_mm
            dy_tl = dy_center - 0.5 * h_mm

            phi_deg = float(base_mpos.get("phi", diff.phiMotor.get_value()) or 0.0)
            phi_rad = math.radians(phi_deg)
            dir_y = getattr(getattr(diff, "centringPhiy", None), "direction", -1) or -1
            base_phiz = float(base_mpos["phiz"])
            base_phiy = float(base_mpos["phiy"])
            base_sampx = float(base_mpos["sampx"])
            base_sampy = float(base_mpos["sampy"])

            mpos_center = {
                "phi": round(phi_deg, 2),
                "phiz": round(base_phiz, 4),
                "phiy": round(base_phiy + dir_y * dx_center, 4),
                "sampx": round(base_sampx + dy_center * math.sin(phi_rad), 4),
                "sampy": round(base_sampy + dy_center * math.cos(phi_rad), 4),
            }
            mpos_top_left = {
                "phi": round(phi_deg, 2),
                "phiz": round(base_phiz, 4),
                "phiy": round(base_phiy + dir_y * dx_tl, 4),
                "sampx": round(base_sampx + dy_tl * math.sin(phi_rad), 4),
                "sampy": round(base_sampy + dy_tl * math.cos(phi_rad), 4),
            }
        else:
            # 计算左上角点 (left, top) 及中心点电机坐标，与前端 update_shapes 保持一致
            mpos_top_left = diff.get_centred_point_from_coord(
                left, top, return_by_names=True
            )
            mpos_center = diff.get_centred_point_from_coord(
                center_x, center_y, return_by_names=True
            )
        if self.target_phiz is not None:
            for mpos in (mpos_top_left, mpos_center):
                raw_phiz = mpos.get("phiz")
                if raw_phiz is not None and abs(float(raw_phiz) - self.target_phiz) > 0.0005:
                    d_phiz = self.target_phiz - float(raw_phiz)
                    phi_rad = math.radians(float(mpos.get("phi", 0.0) or 0.0))
                    if mpos.get("sampx") is not None:
                        mpos["sampx"] = round(float(mpos["sampx"]) - d_phiz * math.sin(phi_rad), 4)
                    if mpos.get("sampy") is not None:
                        mpos["sampy"] = round(float(mpos["sampy"]) - d_phiz * math.cos(phi_rad), 4)
                mpos["phiz"] = round(self.target_phiz, 4)

        beam_info = HWR.beamline.beam.get_beam_info() or {}
        grid = sv.add_shape_from_mpos([mpos_top_left, mpos_center], (left, top), "G")
        grid_props = {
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
            "beam_width": float(beam_info.get("size_x", 0.05) or 0.05),
            "beam_height": float(beam_info.get("size_y", 0.05) or 0.05),
            "cell_count_fun": "zig-zag",
            "state": "SAVED",
            "selected": True,
            "label": label,
        }
        if getattr(grid, "id", None) is not None:
            grid_props["name"] = label
        grid.update_from_dict(grid_props)

        # 取消旧形状选中，确保当前网格成为 selected_shapes[0]
        if hasattr(sv, "de_select_all"):
            sv.de_select_all()
        if hasattr(sv, "select_shape") and getattr(grid, "id", None):
            sv.select_shape(grid.id)
        if hasattr(sv, "emit"):
            sv.emit("shapesChanged")
        logging.getLogger("HWR").info(f"[XrayCentring] Grid as_dict: {grid.as_dict()}")
        if hasattr(sv, "emit"):
            sv.emit("shapesChanged")
        gevent.sleep(1.5)
        return grid

    # ==================== 扫描与打分辅助方法 ====================
    def _ensure_base_dc_params(self, params):
        """补齐 LIMS 入库与采集所需的默认字段，并同步当前实时硬件参数"""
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

        # 深拷贝 sample_reference，防止多针连跑时浅拷贝串改 blSampleId
        sample_ref = dict(
            params.get("sample_reference")
            or {"spacegroup": 0, "cell": "0,0,0,0,0,0", "blSampleId": -1}
        )
        params["sample_reference"] = sample_ref

        # 每次实时同步当前线站硬件的能量/透过率/分辨率，避免沿用上一针的旧缓存
        try:
            if getattr(HWR.beamline, "energy", None) is not None:
                val = HWR.beamline.energy.get_value()
                if val is not None:
                    params["energy"] = round(float(val), 4)
        except Exception as ex:
            self.log.warning(f"[XrayCentring] 读取实时能量失败: {ex}")

        try:
            if getattr(HWR.beamline, "transmission", None) is not None:
                val = HWR.beamline.transmission.get_value()
                if val is not None:
                    params["transmission"] = round(float(val), 2)
        except Exception as ex:
            self.log.warning(f"[XrayCentring] 读取实时透过率失败: {ex}")

        try:
            if getattr(HWR.beamline, "resolution", None) is not None:
                val = HWR.beamline.resolution.get_value()
                if val is not None:
                    params["resolution"] = {"upper": round(float(val), 2)}
        except Exception as ex:
            self.log.warning(f"[XrayCentring] 读取实时分辨率失败: {ex}")

    _AUTO_SUBDIRS = ("mesh_2d", "mesh_1d", "osc", "mesh")
    _AUTO_PREFIX_SUFFIXES = ("_2d", "_1d", "_mesh")

    @classmethod
    def _strip_auto_subdir(cls, path_str):
        if not path_str:
            return path_str
        norm = os.path.normpath(path_str)
        if os.path.basename(norm) in cls._AUTO_SUBDIRS:
            return os.path.dirname(norm)
        return norm

    @classmethod
    def _strip_auto_prefix_suffix(cls, prefix):
        if not prefix:
            return prefix
        for sfx in cls._AUTO_PREFIX_SUFFIXES:
            if prefix.endswith(sfx) and len(prefix) > len(sfx):
                return prefix[: -len(sfx)]
        return prefix

    @staticmethod
    def _sanitize_pilatus_path(path_str):
        """Pilatus camserver 禁止路径/文件名含冒号或空格，统一清洗避免 illegal file name"""
        if not path_str:
            return path_str
        return str(path_str).replace(":", "-").replace(" ", "_")

    def _ensure_fileinfo(
        self,
        existing_fileinfo,
        increment_run=False,
        override_fileinfo=None,
        subdir=None,
        prefix_suffix="",
    ):
        """按队列传入样品路径初始化 fileinfo，支持按 subdir 平级隔离 2D/1D/OSC，并自动避让已有文件"""
        session = HWR.beamline.session
        orig_dir = (existing_fileinfo or {}).get("directory")
        orig_prefix = (existing_fileinfo or {}).get("prefix")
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

        # 清洗目录中的非法字符（如 Sample-23:01 -> Sample-23-01），避免 Pilatus 报 illegal file name
        for path_key in ("directory", "process_directory", "archive_directory"):
            if fileinfo.get(path_key):
                fileinfo[path_key] = self._sanitize_pilatus_path(fileinfo[path_key])

        # 始终从样品根目录平级拆分 subdir，防止 mesh_2d/mesh_1d/osc 嵌套
        if subdir:
            base_dir = self._strip_auto_subdir(fileinfo["directory"])
            fileinfo["directory"] = os.path.join(base_dir, subdir)
            fileinfo.pop("archive_directory", None)
            if "RAW_DATA" in fileinfo["directory"]:
                fileinfo.pop("process_directory", None)
            elif fileinfo.get("process_directory"):
                fileinfo["process_directory"] = os.path.join(
                    self._strip_auto_subdir(fileinfo["process_directory"]), subdir
                )

        dir_changed = bool(fileinfo.get("directory") != orig_dir)
        if dir_changed and not subdir:
            if not (override_fileinfo and override_fileinfo.get("archive_directory")):
                fileinfo.pop("archive_directory", None)
            if not (override_fileinfo and override_fileinfo.get("process_directory")):
                fileinfo.pop("process_directory", None)

        raw_prefix = self._sanitize_pilatus_path(fileinfo.get("prefix") or "xray_centring")
        base_prefix = self._strip_auto_prefix_suffix(raw_prefix)
        prefix = f"{base_prefix}{prefix_suffix}" if prefix_suffix else base_prefix
        prefix_changed = bool(prefix != orig_prefix)

        if (dir_changed or prefix_changed) and not (
            override_fileinfo and override_fileinfo.get("run_number")
        ):
            fileinfo["run_number"] = 1

        if not fileinfo.get("process_directory"):
            orig_d = fileinfo["directory"]
            if "RAW_DATA" in orig_d:
                fileinfo["process_directory"] = orig_d.replace(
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
        suffix = fileinfo["suffix"]

        # 避免开扫前 stat 不存在的 /ramdisk 路径触发 NFS 30s 负缓存：
        # 仅通过内存计数与已存在的 process_directory 记录步进 run_number，绝不提前碰 Pilatus 写盘目录
        used_runs = getattr(self, "_used_run_numbers", None)
        if used_runs is None:
            used_runs = {}
            self._used_run_numbers = used_runs
        run_key = (fileinfo["directory"], prefix)
        if run_key in used_runs and run_num <= used_runs[run_key]:
            run_num = used_runs[run_key] + 1

        proc_dir = fileinfo.get("process_directory")
        if proc_dir and os.path.isdir(proc_dir):
            try:
                existing_proc = set(os.listdir(proc_dir))
            except OSError:
                existing_proc = set()
            while any(
                (name.startswith("offline_input_") and f"_{prefix}_{run_num}_" in name)
                or name.startswith(f"xds_{prefix}_{run_num}_")
                for name in existing_proc
            ):
                run_num += 1

        used_runs[run_key] = run_num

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
            "osc_range": 0.2,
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
            num_rows,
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

        sample_ref = dict(
            mesh_params.get("sample_reference")
            or {"spacegroup": 0, "cell": "0,0,0,0,0,0", "blSampleId": -1}
        )
        sid = -1
        if sample_lims_id is not None:
            try:
                parsed_sid = int(sample_lims_id)
                if parsed_sid > 0:
                    sid = parsed_sid
            except (TypeError, ValueError):
                pass
        sample_ref["blSampleId"] = sid
        mesh_params["sample_reference"] = sample_ref

        res = mesh_params.get("resolution")
        if isinstance(res, (int, float)):
            mesh_params["resolution"] = {"upper": round(float(res), 2)}

        if tag == "XrayCentring_2D":
            scan_subdir, prefix_suffix = "mesh_2d", "_2d"
        elif tag == "XrayCentring_1D":
            scan_subdir, prefix_suffix = "mesh_1d", "_1d"
        else:
            scan_subdir, prefix_suffix = "mesh", "_mesh"

        fileinfo = self._ensure_fileinfo(
            mesh_params.get("fileinfo"),
            increment_run=increment_run,
            override_fileinfo=wf_fileinfo,
            subdir=scan_subdir,
            prefix_suffix=prefix_suffix,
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
                "range": 0.2,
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
            dozor_params["grid"] = grid
            gevent.spawn(online_proc.run_processing, dozor_params)

        try:
            # 开扫前隐藏前端网格（仅影响前端推送，不改动后端选中状态和扫描参数）
            if grid is not None:
                grid._force_hidden = True
                if hasattr(sv, "emit"):
                    sv.emit("shapesChanged")
                gevent.sleep(0.1)

            collect_hwobj.do_collect(tag)
        finally:
            # 扫描结束切回 Centring 后恢复显示，接着叠加 Dozor 热力图
            if grid is not None:
                grid._force_hidden = False
                if hasattr(sv, "emit"):
                    sv.emit("shapesChanged")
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
        is_zigzag = (gd.get("cell_count_fun") or "zig-zag") == "zig-zag"
        col = (num_cols - 1 - col_in_row) if (is_zigzag and row % 2 == 1) else col_in_row

        px_per_mm_x, px_per_mm_y = self._get_screen_pixels_per_mm()
        cx = left + (col + 0.5) * (cell_w / 1000.0) * px_per_mm_x
        cy = top + (row + 0.5) * (cell_h / 1000.0) * px_per_mm_y
        return cx, cy
    
    def _cell_index_to_motor_pos(self, grid, cell_idx):
        """
        直接由网格创建时记录的左上角电机坐标 (motor_positions) 正向推算目标格中心的 3D 电机坐标，
        避免扫描后电机漂移或 screen_coord 未同步导致 get_centred_point_from_coord 跳偏。
        """
        diff = HWR.beamline.diffractometer
        gd = grid.as_dict()
        mpos = gd.get("motor_positions") or gd.get("motors")
        if not mpos:
            cx, cy = self._cell_index_to_screen_coord(grid, cell_idx)
            return diff.get_centred_point_from_coord(cx, cy, return_by_names=True)

        num_cols = int(gd.get("num_cols", 1) or 1)
        cell_w = float(gd.get("cell_width", 0)) + float(gd.get("cell_h_space", 0))
        cell_h = float(gd.get("cell_height", 0)) + float(gd.get("cell_v_space", 0))

        idx0 = int(cell_idx) - 1
        row = idx0 // num_cols
        col_in_row = idx0 % num_cols
        is_zigzag = (gd.get("cell_count_fun") or "zig-zag") == "zig-zag"
        col = (num_cols - 1 - col_in_row) if (is_zigzag and row % 2 == 1) else col_in_row

        dx_mm = (col + 0.5) * (cell_w / 1000.0)
        dy_mm = (row + 0.5) * (cell_h / 1000.0)

        phi_deg = float(mpos.get("phi", diff.phiMotor.get_value()) or 0.0)
        phi_rad = math.radians(phi_deg)
        dir_y = getattr(getattr(diff, "centringPhiy", None), "direction", -1) or -1

        phiy = float(mpos["phiy"]) + dir_y * dx_mm
        phiz = float(mpos["phiz"])
        sampx = float(mpos["sampx"]) + dy_mm * math.sin(phi_rad)
        sampy = float(mpos["sampy"]) + dy_mm * math.cos(phi_rad)

        return {
            "phi": round(phi_deg, 2),
            "phiz": round(phiz, 4),
            "phiy": round(phiy, 4),
            "sampx": round(sampx, 4),
            "sampy": round(sampy, 4),
        }
    
    def _calc_1d_weighted_motor_pos(self, grid_1d, best_cell, pos_2d=None):
        """以 1D 最高分格为中心取上下相邻 3 格做得分加权质心，并保留 2D 已定准的 phiy"""
        diff = HWR.beamline.diffractometer
        gd = grid_1d.as_dict()
        mpos = gd.get("motor_positions") or gd.get("motors")
        if not mpos:
            res = self._cell_index_to_motor_pos(grid_1d, best_cell)
            if pos_2d and pos_2d.get("phiy") is not None:
                res["phiy"] = round(float(pos_2d["phiy"]), 4)
            return res

        best_r = int(best_cell) - 1
        result = getattr(grid_1d, "result", None) or {}
        heatmap = result.get("heatmap", result) if isinstance(result, dict) else {}
        w_sum, r_sum = 0.0, 0.0
        for cell_key, val in heatmap.items():
            try:
                score = float(val[0]) if isinstance(val, (list, tuple)) else float(val)
                if score <= 0:
                    continue
                r = int(cell_key) - 1
                if abs(r - best_r) <= 1:
                    w_sum += score
                    r_sum += score * r
            except Exception:
                continue

        if w_sum <= 0:
            res = self._cell_index_to_motor_pos(grid_1d, best_cell)
            if pos_2d and pos_2d.get("phiy") is not None:
                res["phiy"] = round(float(pos_2d["phiy"]), 4)
            return res

        row_f = r_sum / w_sum
        cell_w = float(gd.get("cell_width", 0)) + float(gd.get("cell_h_space", 0))
        cell_h = float(gd.get("cell_height", 0)) + float(gd.get("cell_v_space", 0))
        dx_mm = 0.5 * (cell_w / 1000.0)
        dy_mm = (row_f + 0.5) * (cell_h / 1000.0)

        phi_deg = float(mpos.get("phi", diff.phiMotor.get_value()) or 0.0)
        phi_rad = math.radians(phi_deg)
        dir_y = getattr(getattr(diff, "centringPhiy", None), "direction", -1) or -1

        if pos_2d and pos_2d.get("phiy") is not None:
            final_phiy = round(float(pos_2d["phiy"]), 4)
        else:
            final_phiy = round(float(mpos["phiy"]) + dir_y * dx_mm, 4)

        return {
            "phi": round(phi_deg, 2),
            "phiz": round(float(mpos["phiz"]), 4),
            "phiy": final_phiy,
            "sampx": round(float(mpos["sampx"]) + dy_mm * math.sin(phi_rad), 4),
            "sampy": round(float(mpos["sampy"]) + dy_mm * math.cos(phi_rad), 4),
        }
    
    def _calc_2d_weighted_motor_pos(self, grid_2d, best_cell):
      """以 2D 最高分格为中心，取 3x3 邻域做得分加权质心，消除 50um 网格离散误差"""
      diff = HWR.beamline.diffractometer
      gd = grid_2d.as_dict()
      mpos = gd.get("motor_positions") or gd.get("motors")
      if not mpos:
          return self._cell_index_to_motor_pos(grid_2d, best_cell)

      num_cols = int(gd.get("num_cols", 1) or 1)
      is_zigzag = (gd.get("cell_count_fun") or "zig-zag") == "zig-zag"

      best_idx0 = int(best_cell) - 1
      best_r = best_idx0 // num_cols
      best_c = best_idx0 % num_cols
      if is_zigzag and (best_r % 2 == 1):
          best_c = (num_cols - 1) - best_c

      result = getattr(grid_2d, "result", None) or {}
      heatmap = result.get("heatmap", result) if isinstance(result, dict) else {}
      w_sum, r_sum, c_sum = 0.0, 0.0, 0.0
      for cell_key, val in heatmap.items():
          try:
              score = float(val[0]) if isinstance(val, (list, tuple)) else float(val)
              if score <= 0:
                  continue
              idx0 = int(cell_key) - 1
              r = idx0 // num_cols
              c = idx0 % num_cols
              if is_zigzag and (r % 2 == 1):
                  c = (num_cols - 1) - c
              if abs(r - best_r) <= 1 and abs(c - best_c) <= 1:
                  w_sum += score
                  r_sum += score * r
                  c_sum += score * c
          except Exception:
              continue
      if w_sum <= 0:
          return self._cell_index_to_motor_pos(grid_2d, best_cell)

      row_f = r_sum / w_sum
      col_f = c_sum / w_sum
      cell_w = float(gd.get("cell_width", 0)) + float(gd.get("cell_h_space", 0))
      cell_h = float(gd.get("cell_height", 0)) + float(gd.get("cell_v_space", 0))
      dx_mm = (col_f + 0.5) * (cell_w / 1000.0)
      dy_mm = (row_f + 0.5) * (cell_h / 1000.0)

      phi_deg = float(mpos.get("phi", diff.phiMotor.get_value()) or 0.0)
      phi_rad = math.radians(phi_deg)
      dir_y = getattr(getattr(diff, "centringPhiy", None), "direction", -1) or -1

      return {
          "phi": round(phi_deg, 2),
          "phiz": round(float(mpos["phiz"]), 4),
          "phiy": round(float(mpos["phiy"]) + dir_y * dx_mm, 4),
          "sampx": round(float(mpos["sampx"]) + dy_mm * math.sin(phi_rad), 4),
          "sampy": round(float(mpos["sampy"]) + dy_mm * math.cos(phi_rad), 4),
      }