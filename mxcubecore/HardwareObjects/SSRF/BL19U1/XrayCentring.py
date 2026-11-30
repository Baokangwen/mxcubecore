import logging
from mxcubecore import HardwareRepository as HWR
from mxcubecore.BaseHardwareObjects import HardwareObject


class BL19U1XrayCentring(HardwareObject):
    def __init__(self, name):
        super().__init__(name)
        self.queue_entry = None

    def pre_execute(self, queue_entry):
        self.queue_entry = queue_entry
        logging.getLogger("user_level_log").info("BL19U1 X-ray centring: pre_execute")

    def execute(self):
        diff = HWR.beamline.diffractometer
        online_proc = HWR.beamline.online_processing
        log = logging.getLogger("user_level_log")

        # --- 1. 执行 2D Mesh 扫描 ---
        log.info("Step 1: Running 2D Mesh scan...")
        self._run_mesh_scan(is_line=False)

        # 等待 Dozor 分析结束
        if not online_proc.wait_processing_done(timeout=120):
            raise RuntimeError("Dozor 2D mesh processing timed out")

        best_2d = online_proc.get_best_cell(min_score=0.0)
        if not best_2d:
            raise RuntimeError("No diffraction found in 2D mesh scan")

        # --- 2. 移动到 2D 最高分点 ---
        log.info(f"Step 2: Best 2D cell #{best_2d['index']} (score={best_2d['score']:.2f}), moving to beam...")
        diff.move_to_beam(best_2d["x"], best_2d["y"])
        diff.wait_device_ready()

        # --- 3. 测角仪旋转 90 度 ---
        log.info("Step 3: Rotating omega by +90 deg...")
        current_omega = diff.omegaMotor.get_value()
        diff.omegaMotor.set_value(current_omega + 90.0)
        diff.wait_device_ready()

        # --- 4. 执行 1D Line 扫描 ---
        log.info("Step 4: Running 1D Line scan...")
        self._run_mesh_scan(is_line=True)

        if not online_proc.wait_processing_done(timeout=60):
            raise RuntimeError("Dozor 1D line processing timed out")

        best_1d = online_proc.get_best_cell(min_score=0.0)
        if not best_1d:
            raise RuntimeError("No diffraction found in 1D line scan")

        # --- 5. 移动到 1D 最高分点（完成三维对中） ---
        log.info(f"Step 5: Best 1D cell #{best_1d['index']} (score={best_1d['score']:.2f}), moving to final centre...")
        diff.move_to_beam(best_1d["x"], best_1d["y"])
        diff.wait_device_ready()

    def post_execute(self):
        logging.getLogger("user_level_log").info("BL19U1 X-ray centring finished.")

    def _run_mesh_scan(self, is_line=False):
        """
        调用你们线站的 HWR.beamline.collect 执行网格/线扫描
        具体参数字典格式需与 bl19u/mxcollect.xml 对应的 Collect 类保持一致
        """
        # TODO: 组装 mesh_params 并调用 HWR.beamline.collect.collect(...)
        raise NotImplementedError("需对接 BL19U1 的 Collect 网格采集接口")