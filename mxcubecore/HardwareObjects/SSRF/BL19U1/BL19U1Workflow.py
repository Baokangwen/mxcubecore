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
        was_running = (
            self._state == WFState.RUNNING
            and self._task is not None
            and not self._task.ready()
        )
        self._abort_flag = True
        if self._task and not self._task.ready():
            self._task.kill()

        # 仅在工作流实际运行中被强行中断时，才急停采集与测角仪
        if was_running:
            try:
                collect = getattr(HWR.beamline, "collect", None)
                if collect is not None and hasattr(collect, "stop_collect"):
                    collect.stop_collect()
            except Exception as ex:
                self.log.warning(f"[BL19U1Workflow] abort stop_collect 异常: {ex}")
            try:
                diff = getattr(HWR.beamline, "diffractometer", None)
                if diff is not None and hasattr(diff, "abort"):
                    diff.abort()
            except Exception as ex:
                self.log.warning(f"[BL19U1Workflow] abort diffractometer 异常: {ex}")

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

    def _get_target_grid(self, fallback_to_last=True):
        """
        获取当前选中的网格（仅筛选 t == 'G' 的网格形状）。
        fallback_to_last=False 时，未选中网格则返回 None，避免误复用历史样品残留旧网格。
        """
        selected = [
            s
            for s in HWR.beamline.sample_view.get_selected_shapes()
            if getattr(s, "t", None) == "G"
        ]
        if selected:
            return selected[0]
        if fallback_to_last:
            grids = HWR.beamline.sample_view.get_grids()
            return grids[-1] if grids else None
        return None

    def _run_mesh_and_collect(self, list_arguments):
        try:
            grid = self._get_target_grid(fallback_to_last=True)
            if grid is None:
                raise RuntimeError("未找到可用的网格，请先画网格并保存。")

            # 1. 调用 3D X-ray 定心（0° 2D Mesh -> +90° 1D 线扫 -> 移到三维旋转轴中心）
            self.user_log.info(
                "[MeshAndCollect] 1/2 执行 3D X-ray 定心（0° 2D + 90° 1D）..."
            )
            motor_pos = HWR.beamline.xray_centring.run(grid_2d=grid, run_optical=False)
            if self._abort_flag:
                return
            if not motor_pos:
                self.user_log.warning(
                    "[MeshAndCollect] 未检测到有效衍射信号，取消后续 OSC 收集。"
                )
                return

            self.user_log.info(
                f"[MeshAndCollect] 2/2 三维定心完成，开始 OSC 数据收集: {motor_pos}"
            )

            # 2. 构造干净的 OSC 采集参数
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

            if hasattr(HWR.beamline.xray_centring, "_ensure_base_dc_params"):
                HWR.beamline.xray_centring._ensure_base_dc_params(dc_params)

            res = dc_params.get("resolution")
            if isinstance(res, (int, float)):
                dc_params["resolution"] = {"upper": round(float(res), 2)}

            # xray_centring 内部已做过 run_number 递增，这里继续 +1 不会覆盖 1D 线扫文件
            fileinfo = dict(dc_params.get("fileinfo") or {})
            new_run = int(fileinfo.get("run_number", 1)) + 1
            prefix = fileinfo.get("prefix", "mesh_osc")
            suffix = fileinfo.get("suffix") or "cbf"
            fileinfo["suffix"] = suffix
            fileinfo["run_number"] = new_run
            fileinfo["template"] = f"{prefix}_{new_run}_%004d.{suffix}"
            fileinfo.pop("filename", None)
            dc_params["fileinfo"] = fileinfo
            dc_params["take_snapshots"] = 1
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
            # 仅在用户明确选中网格时复用；未选中则返回 None，执行自动光学定心 + lucid3 建网格
            grid = self._get_target_grid(fallback_to_last=False)
            HWR.beamline.xray_centring.run(grid_2d=grid)
        except Exception as ex:
            self.log.error(f"[XrayCentring] 执行失败: {ex}", exc_info=True)
            self.user_log.error(f"[XrayCentring] 执行失败: {ex}")
        finally:
            self._set_state(WFState.ON)
