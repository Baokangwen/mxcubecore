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
                "doc": "Selected Grid -> 3D X-ray Centring -> 360° OSC Collect",
            },
            {
                "name": "Auto X-ray Centring & Collect",
                "path": "AutoMeshAndCollect",
                "requires": ["samplegrid"],
                "doc": "Unattended: Optical Centring -> Auto 2D/1D X-ray Centring -> 360° OSC",
            },
            {
                "name": "X-ray Centring",
                "path": "XrayCentring",
                "requires": ["samplegrid"],
                "doc": "Auto Optical + 2D/1D X-ray Centring (reuses grid if selected)",
            },
        ]

    def set_values_map(self, params):
        pass

    def _parse_list_arguments(self, list_arguments):
        """解析 GenericWorkflowQueueEntry 传入的键值列表 ['modelpath', wfpath, 'directory', ..., 'prefix', ...]"""
        parsed = {}
        args = list(list_arguments or [])
        for i in range(0, len(args) - 1, 2):
            parsed[str(args[i])] = str(args[i + 1])

        wf_fileinfo = {}
        if parsed.get("directory") and parsed["directory"] != "None":
            wf_fileinfo["directory"] = parsed["directory"]
            if "RAW_DATA" in parsed["directory"]:
                wf_fileinfo["process_directory"] = parsed["directory"].replace(
                    "RAW_DATA", "PROCESSED_DATA", 1
                )
        if parsed.get("prefix") and parsed["prefix"] != "None":
            wf_fileinfo["prefix"] = parsed["prefix"]
        if parsed.get("run_number") and parsed["run_number"] != "None":
            try:
                wf_fileinfo["run_number"] = int(parsed["run_number"])
            except ValueError:
                pass

        sample_lims_id = None
        raw_sid = parsed.get("sample_lims_id")
        if raw_sid and raw_sid != "None":
            try:
                sample_lims_id = int(raw_sid)
            except ValueError:
                pass

        return parsed, (wf_fileinfo or None), sample_lims_id

    def start(self, list_arguments):
        """队列执行 GenericWorkflowQueueEntry 时调用的入口"""
        self._abort_flag = False
        self._set_state(WFState.RUNNING)
        parsed, _, _ = self._parse_list_arguments(list_arguments)
        wf_path = parsed.get("modelpath", "")
        args_str = " ".join(str(a) for a in (list_arguments or []))

        if wf_path == "AutoMeshAndCollect" or "AutoMeshAndCollect" in args_str:
            self._task = gevent.spawn(
                self._run_mesh_and_collect, list_arguments, True
            )
        elif (
            wf_path == "XrayCentring"
            or "XrayCentring" in args_str
            or "X-ray Centring" in args_str
        ):
            self._task = gevent.spawn(self._run_xray_centring, list_arguments)
        else:
            self._task = gevent.spawn(
                self._run_mesh_and_collect, list_arguments, False
            )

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

    def _run_mesh_and_collect(self, list_arguments, auto_mode=False):
        tag = "AutoMeshAndCollect" if auto_mode else "MeshAndCollect"
        try:
            _, wf_fileinfo, sample_lims_id = self._parse_list_arguments(list_arguments)
            diff = HWR.beamline.diffractometer

            if auto_mode:
                grid = None
                run_optical = None  # 遵循 xray_centring2.yml 中的 use_optical_centring
                init_phi = None
                self.user_log.info(
                    f"[{tag}] 1/2 启动全自动流程（光学定心 -> 自动 2D 网格 -> 90° 1D 线扫）..."
                )
            else:
                grid = self._get_target_grid(fallback_to_last=True)
                if grid is None:
                    raise RuntimeError("未找到可用的网格，请先画网格并保存。")
                run_optical = False
                init_phi = (grid.as_dict().get("motor_positions") or {}).get("phi")
                if init_phi is None:
                    init_phi = diff.get_positions().get("phi")
                self.user_log.info(
                    f"[{tag}] 1/2 执行 3D X-ray 定心（0° 2D + 90° 1D）..."
                )

            motor_pos = HWR.beamline.xray_centring.run(
                grid_2d=grid,
                run_optical=run_optical,
                wf_fileinfo=wf_fileinfo,
                sample_lims_id=sample_lims_id,
                clear_old_shapes=auto_mode,
            )
            if self._abort_flag:
                return
            if not motor_pos:
                self.user_log.warning(
                    f"[{tag}] 未检测到有效衍射信号，跳过该样品 OSC 收集（继续下一个样品）。"
                )
                return

            # 自动模式下，从最新生成的 2D 网格读取其初始正视角度 init_phi
            if init_phi is None:
                grids = HWR.beamline.sample_view.get_grids()
                for g in reversed(grids):
                    gd = g.as_dict()
                    if (
                        gd.get("label") == "XrayCentring_2D"
                        or gd.get("name") == "XrayCentring_2D"
                    ):
                        init_phi = (gd.get("motor_positions") or {}).get("phi")
                        break

            motor_pos = dict(motor_pos)
            if init_phi is not None:
                motor_pos["phi"] = init_phi
            if hasattr(HWR.beamline.xray_centring, "_move_motors_and_confirm"):
                HWR.beamline.xray_centring._move_motors_and_confirm(motor_pos)
            elif init_phi is not None:
                diff.move_sync_motors({"phi": init_phi}, wait=True)
            if hasattr(HWR.beamline.xray_centring, "_save_centring_positions"):
                HWR.beamline.xray_centring._save_centring_positions()

            self.user_log.info(
                f"[{tag}] 2/2 三维定心完成，开始 360° OSC 数据收集: {motor_pos}"
            )

            # 2. 构造干净的 OSC 采集参数（彻底清掉 Mesh 残留字段）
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
                "mesh_range",
                "step_h",
                "step_v",
                "grid_step_x",
                "grid_step_y",
                "xds_dir",
                "auto_dir",
            ):
                dc_params.pop(key, None)

            if hasattr(HWR.beamline.xray_centring, "_ensure_base_dc_params"):
                HWR.beamline.xray_centring._ensure_base_dc_params(dc_params)

            # 明确设置或复位 blSampleId，防止跨针串 ISPyB 样品记录
            sample_ref = dict(
                dc_params.get("sample_reference")
                or {"spacegroup": 0, "cell": "0,0,0,0,0,0", "blSampleId": -1}
            )
            if sample_lims_id is not None and sample_lims_id > 0:
                sample_ref["blSampleId"] = sample_lims_id
            else:
                sample_ref["blSampleId"] = -1
            dc_params["sample_reference"] = sample_ref

            res = dc_params.get("resolution")
            if isinstance(res, (int, float)):
                dc_params["resolution"] = {"upper": round(float(res), 2)}

            # 复用 _ensure_fileinfo 将 OSC 隔离到独立 osc/ 子目录并自动避让 /ramdisk 已有文件
            if hasattr(HWR.beamline.xray_centring, "_ensure_fileinfo"):
                dc_params["fileinfo"] = HWR.beamline.xray_centring._ensure_fileinfo(
                    dc_params.get("fileinfo"),
                    increment_run=False,
                    override_fileinfo=wf_fileinfo,
                    subdir="osc",
                    prefix_suffix="",
                )
            else:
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
                    "number_of_images": 360,
                    "start_image_number": 1,
                    "overlap": 0,
                    "number_of_passes": 1,
                    "number_of_lines": 1,
                    "num_triggers": 0,
                    "num_images_per_trigger": 0,
                }
            ]

            collect_hwobj.current_dc_parameters = dc_params
            collect_hwobj.do_collect(tag)

            if not self._abort_flag and init_phi is not None:
                try:
                    if hasattr(HWR.beamline.xray_centring, "_move_motors_and_confirm"):
                        HWR.beamline.xray_centring._move_motors_and_confirm(
                            {"phi": init_phi}
                        )
                    else:
                        diff.move_sync_motors({"phi": init_phi}, wait=True)
                    if hasattr(HWR.beamline.xray_centring, "_save_centring_positions"):
                        HWR.beamline.xray_centring._save_centring_positions()
                except Exception as ex:
                    self.log.warning(f"[{tag}] 结束后复位 phi 失败: {ex}")

            self.user_log.info(f"[{tag}] 自动收集完成！")
        except Exception as ex:
            self.log.error(f"[{tag}] 执行失败: {ex}", exc_info=True)
            self.user_log.error(f"[{tag}] 执行失败: {ex}")
        finally:
            self._set_state(WFState.ON)

    def _run_xray_centring(self, list_arguments):
        try:
            _, wf_fileinfo, sample_lims_id = self._parse_list_arguments(list_arguments)
            self.user_log.info("[XrayCentring] 启动 X-ray Centring...")
            # 若明确选中了网格则复用；未选中则自动清旧图 + 光学定心 + lucid3 自动建网
            grid = self._get_target_grid(fallback_to_last=False)
            HWR.beamline.xray_centring.run(
                grid_2d=grid,
                wf_fileinfo=wf_fileinfo,
                sample_lims_id=sample_lims_id,
                clear_old_shapes=(grid is None),
            )
        except Exception as ex:
            self.log.error(f"[XrayCentring] 执行失败: {ex}", exc_info=True)
            self.user_log.error(f"[XrayCentring] 执行失败: {ex}")
        finally:
            self._set_state(WFState.ON)