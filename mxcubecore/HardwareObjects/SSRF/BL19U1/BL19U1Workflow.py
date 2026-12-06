import logging
import gevent
from enum import Enum
from mxcubecore import HardwareRepository as HWR
from mxcubecore.BaseHardwareObjects import HardwareObject


class WFState(Enum):
    ON = "ON"
    RUNNING = "RUNNING"


class BL19U1Workflow(HardwareObject):
    def __init__(self, name):
        super().__init__(name)
        self._state = WFState.ON
        self._task = None
        self._abort_flag = False
        self.log = logging.getLogger("HWR")
        self.user_log = logging.getLogger("user_level_log")

    @property
    def state(self):
        return self._state

    def _set_state(self, new_state):
        self._state = new_state
        self.emit("stateChanged", (new_state.value,))

    def command_failure(self):
        return False

    def abort(self):
        self._abort_flag = True
        if self._task and not self._task.ready():
            self._task.kill()
        self._set_state(WFState.ON)

    def get_available_workflows(self):
        # 每次返回新字典，防止 mxcube3/workflow.py 中 pop("name") 破坏原数据
        return [
            {
                "name": "Mesh and collect",
                "path": "MeshAndCollect",
                "requires": ["grid"],
                "doc": "Auto Mesh Scan -> SimpleDozor Best Cell -> OSC Collect",
            },
            {
            "name": "X-ray Centring",
            "path": "XrayCentring",
            "requires": ["grid"],
            "doc": "Auto X-ray Centring on grid",
        },
        ]

    def set_values_map(self, params):
        pass

    def start(self, list_arguments):
        """队列执行 GenericWorkflowQueueEntry 时调用的入口"""
        self._abort_flag = False
        self._set_state(WFState.RUNNING)
        # list_arguments 中通常包含 path/name，按关键字路由
        args_str = " ".join(str(a) for a in (list_arguments or []))
        if "XrayCentring" in args_str or "X-ray Centring" in args_str:
            self._task = gevent.spawn(self._run_xray_centring, list_arguments)
        else:
            self._task = gevent.spawn(self._run_mesh_and_collect, list_arguments)
    def _get_target_grid(self):
        selected = HWR.beamline.sample_view.get_selected_shapes()
        if selected:
            return selected[0]
        grids = HWR.beamline.sample_view.get_grids()
        return grids[-1] if grids else None

    def _find_best_cell(self, grid):
        """从 SimpleDozor 写入的 heatmap 中找出得分最高的格子编号 (1-based)"""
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
        """将 1-based 格子编号换算为网格中该格中心的屏幕坐标 (x, y)"""
        gd = grid.as_dict()
        num_cols = int(gd.get("num_cols", 1))
        num_rows = int(gd.get("num_rows", 1))
        cell_w = float(gd.get("cell_width", 0)) + float(gd.get("cell_h_space", 0))
        cell_h = float(gd.get("cell_height", 0)) + float(gd.get("cell_v_space", 0))
        left, top = gd.get("screen_coord", [0, 0])[:2]

        # 按 zig-zag 编号反推 (row, col)
        idx0 = cell_idx - 1
        row = idx0 // num_cols
        col_in_row = idx0 % num_cols
        col = (num_cols - 1 - col_in_row) if (row % 2 == 1) else col_in_row

        # 换算为像素坐标（如果 screen_coord 已是像素单位）
        px_per_mm_x, px_per_mm_y = HWR.beamline.diffractometer.get_pixels_per_mm()
        cx = left + (col + 0.5) * (cell_w / 1000.0) * px_per_mm_x
        cy = top + (row + 0.5) * (cell_h / 1000.0) * px_per_mm_y
        return cx, cy

    def _trigger_mesh_scan(self, grid):
        """第 1 步：用当前网格参数触发一次 Mesh 扫描"""
        collect_hwobj = HWR.beamline.collect
        gd = grid.as_dict() if hasattr(grid, "as_dict") else {}

        num_cols = int(gd.get("num_cols", 1) or 1)
        num_rows = int(gd.get("num_rows", 1) or 1)
        cell_w = float(gd.get("cell_width", 50.0) or 50.0)
        cell_h = float(gd.get("cell_height", 50.0) or 50.0)
        horiz_range = num_cols * cell_w
        vert_range = num_rows * cell_h
        total_images = num_cols * num_rows

        diff = HWR.beamline.diffractometer
        motors = gd.get("motors") or {}
        if not motors and hasattr(diff, "get_positions"):
            motors = diff.get_positions()

        mesh_params = dict(collect_hwobj.current_dc_parameters or {})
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

        res = mesh_params.get("resolution")
        if isinstance(res, (int, float)):
            mesh_params["resolution"] = {"upper": round(float(res), 2)}

        fileinfo = dict(mesh_params.get("fileinfo") or {})
        run_num = int(fileinfo.get("run_number", 1) or 1)
        prefix = fileinfo.get("prefix", "mesh_scan")
        fileinfo["run_number"] = run_num
        fileinfo["template"] = f"{prefix}_{run_num}_%004d.cbf"
        fileinfo.pop("filename", None)
        mesh_params["fileinfo"] = fileinfo

        start_phi = float(motors.get("phi", 0.0) or 0.0)
        mesh_params["experiment_type"] = "Mesh"
        mesh_params["processing_online"] = "Mesh"
        mesh_params["motors"] = motors
        mesh_params["mesh_range"] = {
            "horizontal_range": horiz_range,
            "vertical_range": vert_range,
        }
        mesh_params["oscillation_sequence"] = [
            {
                "exposure_time": 0.1,
                "kappaStart": 0,
                "phiStart": 0,
                "start": start_phi,
                "range": 1.0,
                "number_of_images": total_images,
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
        collect_hwobj.do_collect("MeshAndCollect_Mesh")

    def _run_mesh_and_collect(self, list_arguments):
        try:
            grid = self._get_target_grid()
            if grid is None:
                raise RuntimeError("未找到可用的网格，请先画网格并保存。")

            # 1. 调用 3D X-ray 定心（0° 2D Mesh -> +90° 1D 线扫 -> 移到三维旋转轴中心）
            self.user_log.info("[MeshAndCollect] 1/2 执行 3D X-ray 定心（0° 2D + 90° 1D）...")
            motor_pos = HWR.beamline.xray_centring.run(grid_2d=grid, run_optical=False)
            if not motor_pos:
                self.user_log.warning(
                    "[MeshAndCollect] 未检测到有效衍射信号，取消后续 OSC 收集。"
                )
                return

            self.user_log.info(
                f"[MeshAndCollect] 2/2 三维定心完成，开始 OSC 数据收集: {motor_pos}"
            )

            # 2. 构造干净的 OSC 采集参数（以下与你原代码完全一致）
            collect_hwobj = HWR.beamline.collect
            old_params = collect_hwobj.current_dc_parameters or {}
            dc_params = dict(old_params)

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
                dc_params.pop(key, None)

            res = dc_params.get("resolution")
            if isinstance(res, (int, float)):
                dc_params["resolution"] = {"upper": round(float(res), 2)}

            # xray_centring 内部已做过 run_number 递增，这里继续 +1 不会覆盖 1D 线扫文件
            fileinfo = dict(dc_params.get("fileinfo") or {})
            new_run = int(fileinfo.get("run_number", 1)) + 1
            prefix = fileinfo.get("prefix", "mesh_osc")
            fileinfo["run_number"] = new_run
            fileinfo["template"] = f"{prefix}_{new_run}_%004d.cbf"
            fileinfo.pop("filename", None)
            dc_params["fileinfo"] = fileinfo

            dc_params["experiment_type"] = "OSC"
            dc_params["processing_online"] = None
            dc_params["motors"] = motor_pos
            dc_params["oscillation_sequence"] = [
                {
                    "exposure_time": 0.1,
                    "start": motor_pos.get("phi", 0.0),
                    "range": 1.0,
                    "number_of_images": 180,
                    "start_image_number": 1,
                    "overlap": 0,
                    "number_of_passes": 1,
                    "number_of_lines": 1,
                    "num_triggers": 0,
                    "num_images_per_trigger": 0,
                }
            ]

            collect_hwobj.current_dc_parameters = dc_params
            collect_hwobj.do_collect("MeshAndCollect")

            self.user_log.info("[MeshAndCollect] 自动收集完成！")
        except Exception as ex:
            self.log.error(f"[MeshAndCollect] 执行失败: {ex}", exc_info=True)
            self.user_log.error(f"[MeshAndCollect] 执行失败: {ex}")
        finally:
            self._set_state(WFState.ON)
    
    def _run_xray_centring(self, list_arguments):
        try:
            self.user_log.info("[XrayCentring] 启动 X-ray Centring...")
            # 如果前端已手动选中网格则直接用，否则自动光学定心 + lucid3 建网格
            grid = self._get_target_grid()
            HWR.beamline.xray_centring.run(grid_2d=grid)
        except Exception as ex:
            self.log.error(f"[XrayCentring] 执行失败: {ex}", exc_info=True)
            self.user_log.error(f"[XrayCentring] 执行失败: {ex}")
        finally:
            self._set_state(WFState.ON)