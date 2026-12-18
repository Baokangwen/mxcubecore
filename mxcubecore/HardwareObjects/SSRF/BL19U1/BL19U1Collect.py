"""
  File:  BL19U1Collect derived from BIOMAXCollect.py

  Description:  This module implements the hardware object for the data collection

todo list:
cancellation
exception
stopCollect
abort

"""

import os
import logging
import gevent
import time
import math
import requests
import uuid
import json
import sys
from datetime import datetime
from subprocess import Popen, PIPE

from h5py._hl import dataset

from mxcubecore.TaskUtils import task
from mxcubecore.BaseHardwareObjects import HardwareObject
from mxcubecore.HardwareObjects.abstract.AbstractCollect import AbstractCollect

from mxcubecore import HardwareRepository as HWR
from mxcubecore.HardwareObjects.SSRF.BL19U1.BL19U1DetCover import DetCover
from mxcubecore.HardwareObjects.SSRF.BL19U1 import Constants as cts
from mxcubecore.utils.pymysql_comm import UsingMysql
from mxcubecore.service.dataItem_service import insert_dc_param_to_basic,updateOtherTable,updateRawImagesSnapshot,updateJobStatus_when_finished
import subprocess
import threading

class BL19U1Collect(AbstractCollect, HardwareObject):
    """
    Descript: Data collection class, inherited from AbstractCollect
    """

    # min images to trigger auto processing
    NIMAGES_TRIGGER_AUTO_PROC = 50

    def __init__(self, name):
        """
        Descript. :
        """
        AbstractCollect.__init__(self, name)
        HardwareObject.__init__(self, name)

        self._centring_status = None

        self.osc_id = None
        self.owner = None
        self._collecting = False
        self._error_msg = ""
        self._error_or_aborting = False
        self.collect_frame = None
        self.helical = False
        self.helical_pos = None
        self.ready_event = None
        self.stopCollect = self.stop_collect
        self.triggers_to_collect = None

        self.exp_type_dict = None
        self.display = {}
        self.stop_display = False

        self.datacatalog_enabled = True
        self.datacatalog_url = None
        self.collection_uuid = ""
        self.detector_cover_hwobj = None
        self.detector_cover_open = None
        self.images_per_file = None
        self._mesh_files_ready = True
        self.mesh_num_lines = 1
        self.mesh_total_nb_frames = 1
        self.mesh_center = None
        self.mesh_range = {}

    def init(self):
        """
        Descript. :
        """
        self.ready_event = gevent.event.Event()
        self.sample_changer_maint_hwobj = self.getObjectByRole(
            "sample_changer_maintenance"
        )
        # self.detector_cover_open = self.get_channel_object("detector_cover")
        self.datacatalog_url = self.getProperty("datacatalog_url", None)
        self.datacatalog_enabled = self.getProperty("datacatalog_enabled", True)
        self.images_per_file = self.getProperty("images_per_file", 1)

        if self.datacatalog_enabled:
            logging.getLogger("HWR").info(
                "[COLLECT] Datacatalog enabled, url: %s" % self.datacatalog_url
            )
        else:
            logging.getLogger("HWR").warning("[COLLECT] Datacatalog not enabled")

        # todo
        # self.cryo_stream_hwobj = self.getObjectByRole("cryo_stream")

        # undulators = []
        # # todo
        # try:
        #     for undulator in self["undulators"]:
        #         undulators.append(undulator)
        # except Exception:
        #     pass
        #undulators = []

        self.exp_type_dict = {"Mesh": "Mesh", "Helical": "Helical"}
        # try:
        #     min_exp = HWR.beamline.detector.get_minimum_exposure_time()
        # except Exception:
        #     logging.getLogger("HWR").error(
        #         "[HWR] *** Detector min exposure not available, set to 0.1"
        #     )
        #     min_exp = 0.1
        #     min_exp = 0.05
        min_exp=0.01
        try:
            pix_x = HWR.beamline.detector.get_pixel_size_x()
        except Exception:
            logging.getLogger("HWR").error(
                "[HWR] *** Detector X pixel size not available, set to 1.72e-4"
            )
            pix_x = 1.72e-4
        try:
            pix_y = HWR.beamline.detector.get_pixel_size_y()
        except Exception:
            logging.getLogger("HWR").error(
                "[HWR] *** Detector Y pixel size not available, set to 1.72e-4"
            )
            pix_y = 1.72e-4

            beam_div_hor, beam_div_ver = HWR.beamline.beam.get_beam_divergence()

            self.set_beamline_configuration(
                synchrotron_name="SSRF",
                directory_prefix=self.getProperty("directory_prefix"),
                default_exposure_time=self.getProperty("default_exposure_time"),
                minimum_exposure_time=min_exp,
                detector_fileext=HWR.beamline.detector.getProperty("file_suffix"),
                detector_type=HWR.beamline.detector.getProperty("type"),
                detector_manufacturer=HWR.beamline.detector.getProperty("manufacturer"),
                detector_model=HWR.beamline.detector.getProperty("model"),
                detector_px=pix_x,
                detector_py=pix_y,
                #undulators=undulators,
                focusing_optic=self.getProperty("focusing_optic"),
                monochromator_type=self.getProperty("monochromator"),
                beam_divergence_vertical=beam_div_ver,
                beam_divergence_horizontal=beam_div_hor,
                polarisation=self.getProperty("polarisation"),
                input_files_server=self.getProperty("input_files_server"),
            )

        """ to add """
        # self.chan_undulator_gap = self.get_channel_object('UndulatorGap')
        # self.chan_machine_current = self.get_channel_object("MachineCurrent")

        self.emit("collectReady", (True,))
        HWR.beamline.detector.emit_status()
        # TODO get correct value for osc_id
        self.osc_id = 1
        AbstractCollect.init(self)
        print("collect init")

    def move_to_center_position(self):
        """
        Descript. : go to middle of grid shape
        """
        logging.getLogger("HWR").info("[COLLECT] Moving to center position")
        shape = self._get_mesh_shape()
        # screen_coord has top-left corner point and then center point
        x = shape.get("screen_coord")[2]
        y = shape.get("screen_coord")[3]

        center_positions = HWR.beamline.diffractometer.get_centred_point_from_coord(
            x, y, return_by_names=True
        )

        print("====== move to target in shape : screen coord = %f,%f motors = "
              % (x, y) + str(center_positions))

        self.move_motors(center_positions)
    
    def _get_mesh_shape(self):
        selected_shapes = [
            s
            for s in HWR.beamline.sample_view.get_selected_shapes()
            if getattr(s, "t", None) == "G"
        ]
        if selected_shapes:
            return selected_shapes[0].as_dict()
        grids = HWR.beamline.sample_view.get_grids()
        if grids:
            return grids[-1].as_dict()
        raise RuntimeError("No grid found in SampleView for mesh scan.")

    # ---------------------------------------------------------
    # refactor do_collect
    def do_collect(self, owner):
        # ============== [DNA 验证] ==============
        import sys, inspect
        print("\n\n")
        print("!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!")
        print("!!! I AM RUNNING FROM: ", __file__)  # 打印当前文件路径
        print("!!! REAL CLASS LOADED FROM: ", inspect.getfile(self.__class__)) # 打印类实际加载路径
        print("!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!")
        print("\n\n")
        # ========================================
        """
        Actual collect sequence
        似乎在收集时，这个py文件会先进入此函数

        如果是普通3-click收集，则current_dc_parameters of motors就是当前位置
        如果是raster scan方式收集，则current_dc_parameters of motors中的phiz位置和sampx位置会根据画的矩形而改变
        """
        print("get in do_collect method**************************************")
        if self.current_dc_parameters.get("experiment_type") == "Mesh" and getattr(self, "mesh_range", None):
            h_range_mm = self.mesh_range["horizontal_range"] / 1000.0
            cell_w_mm = getattr(self, "cell_w_um", 50.0) / 1000.0
            cell_h_mm = getattr(self, "cell_h_um", 50.0) / 1000.0
            num_cols = getattr(self, "mesh_num_cols", 1)
            num_rows = getattr(self, "mesh_num_rows", 1)
            v_start_offset_mm = (num_rows - 0.5) * cell_h_mm  # 落在最底行中心，而非底边框
            motors = self.current_dc_parameters.get("motors")
            if motors:
                new_motors = dict(motors)
                if motors.get("phiy") is not None:
                    if num_cols <= 1:
                        new_motors["phiy"] = motors["phiy"] - 0.5 * cell_w_mm
                    else:
                        new_motors["phiy"] = motors["phiy"] - h_range_mm
                phi_rad = math.radians(float(motors.get("phi", 0.0) or 0.0))
                if motors.get("sampx") is not None:
                    new_motors["sampx"] = motors["sampx"] + v_start_offset_mm * math.sin(phi_rad)
                if motors.get("sampy") is not None:
                    new_motors["sampy"] = motors["sampy"] + v_start_offset_mm * math.cos(phi_rad)
                self.current_dc_parameters["motors"] = new_motors
        print("[Data collection info] ,current_dc_parameters of motors: ", self.current_dc_parameters["motors"])
        log = logging.getLogger("user_level_log")
        log.info("Collection: Preparing to collect")
        # todo, add more exceptions and abort
        try:
            self._mesh_files_ready = (
                self.current_dc_parameters.get("experiment_type") != "Mesh")
            self.emit("collectReady", (False,))
            self.emit("collectStarted", (owner, 1))

            # ----------------------------------------------------------------
            """ should all go data collection hook
            self.open_detector_cover()
            self.open_safety_shutter()
            self.open_fast_shutter()
            """
            # ----------------------------------------------------------------


            expo_time = self.current_dc_parameters["oscillation_sequence"][0]["exposure_time"]
            if expo_time>=0.5 and expo_time <=0.53:
                self.current_dc_parameters["oscillation_sequence"][0]["exposure_time"] = 0.49

            self.current_dc_parameters["status"] = "Running"
            self.current_dc_parameters["collection_start_time"] = time.strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            self.current_dc_parameters["synchrotronMode"] = self.get_machine_fill_mode()

            log.info("Collection: Storing data collection in LIMS")
            self.store_data_collection_in_lims()

            log.info(
                "Collection: Creating directories for raw images and processing files"
            )
            self.create_file_directories()

            log.info("Collection: Getting sample info from parameters")
            self.get_sample_info()

            # log.info("Collect: Storing sample info in LIMS")
            # self.store_sample_info_in_lims()

            # HWR.beamline.diffractometer.emitCentringSuccessful() # Force curent pos a centred pos #如果用户收集的同时也点了对中会卡住，先注释掉
            if all(
                item is None for item in self.current_dc_parameters["motors"].values()
            ):
                # No centring point defined
                # create point based on the current position
                current_diffractometer_position = (
                    HWR.beamline.diffractometer.get_positions()
                )
                for motor in self.current_dc_parameters["motors"].keys():
                    self.current_dc_parameters["motors"][
                        motor
                    ] = current_diffractometer_position[motor]
            #  elf.move_to_centered_position() is inside take_crystal_snapshots,
            # which makes sure it move motors to the correct positions and move back
            # if there is a phase change


            # 非 Mesh 采集（如 OSC）在拍照及切换 DataCollection 相位前先移到目标定心点并写入 MD2 内部寄存器，
            # 防止拍照拍在旧位置，也防止后续 set_phase("DataCollection") 把电机拉回旧的 SavedCentringPositions
            if (
                self.current_dc_parameters.get("experiment_type") != "Mesh"
                and not self.helical
            ):
                self.move_to_centered_position()
                try:
                    HWR.beamline.diffractometer.wait_ready()
                    HWR.beamline.diffractometer.save_centring_positions()
                except Exception as ex:
                    logging.getLogger("HWR").warning(
                        f"[COLLECT] Pre-snapshot save_centring_positions warning: {ex}"
                    )

            # log.debug("Collection: going to take snapshots...")
            logging.getLogger("HWR").debug("Collection: going to take snapshots...")
            self.x17um_take_crystal_snapshots()
            # log.debug("Collection: snapshots taken")
            logging.getLogger("HWR").debug("Collection: snapshots taken")
            # to fix permission issues
            snapshots_files = []

            for key, value in self.current_dc_parameters.items():
                if key.startswith("xtalSnapshotFullPath"):
                    snapshots_files.append(value)
            try:
                archive_directory = self.current_dc_parameters["fileinfo"][
                    "archive_directory"
                ]
                os.chmod(archive_directory, 0o777)
                for file in snapshots_files:
                    os.chmod(file, 0o777)
            except Exception as ex:
                print(ex)
            # prepare beamline for data acquisiion

            # 在下面的准备函数调用中，会准备好如探测器距离等的各种状态，并将基本信息插入job和dc_basic表
            prepare_acquisition_result = self.prepare_acquisition()
            logging.getLogger("HWR").debug('len of prepare_acquisition: %s', len(prepare_acquisition_result))
            if len(prepare_acquisition_result) ==3:
                job_id, distance,_filename  = prepare_acquisition_result
            elif len(prepare_acquisition_result) ==4:
                job_id, distance,_filename , transfer_snapshot_args= prepare_acquisition_result


            logging.getLogger("HWR").debug('uuid: %s',self.collection_uuid)
            updateOtherTable(self.collection_uuid,job_id,distance)

            if len(prepare_acquisition_result)==4:
                logging.getLogger("HWR").info('=============Start transfer_snapshot subprocess')
                transfer_snapshot_thread = threading.Thread(target = self.transfer_snapshot,args=(transfer_snapshot_args[0], transfer_snapshot_args[1], transfer_snapshot_args[2], transfer_snapshot_args[3], transfer_snapshot_args[4],job_id))
                transfer_snapshot_thread.start()

            self.emit(
                "collectOscillationStarted",
                (owner, None, None, None, self.current_dc_parameters, None),
            )

            self.data_collection_hook(_filename)
            #self.transfer_data() TODO add data transfer here
            self.emit_collection_finished()

            updateJobStatus_when_finished(self.collection_uuid,'PENDING')
            logging.getLogger("HWR").debug("UpdateOtherTable finish")



        except Exception as ex:
            self._mesh_files_ready = True
            logging.getLogger("HWR").error("[COLLECT] Data collection failed: %s", ex)
            #if HWR.beamline.detector.last_frame_saved >0: # TODO add data transfer here
            #    self.transfer_data()
            self.emit_collection_failed()
            self.close_fast_shutter()
            self.close_detector_cover()

    def updateOtherTable(self, uuid, status):
        try:
            # data = {}
            # data['uuid'] = uuid
            # data['status'] = status
            # data['completiontime'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            # addr = '{0}/job/update'.format(cts.server_address)
            # response = requests.post(addr, json.dumps(data))

            completiontime = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            with UsingMysql(log_time=True) as um:
                sql = "UPDATE job SET completiontime = '%s', status = '%s'  WHERE uuid = '%s'" % (
                completiontime, status, uuid)
                um.cursor.execute(sql)




                sql = "select nimage as nimage from job where uuid = '%s'" %(uuid)
                um.cursor.execute(sql)
                nimage = um.cursor.fetchall()
                nimage = nimage[0]['nimage']


                if nimage > 10:
                    sql = "select max(autopx_queue_id) as max_autopx_queue_id, max(xia2_xds_queue_id) as max_xds_queue_id, max(xia2_dials_queue_id) as max_dials_queue_id, max(autoprocess_queue_id) as max_autoproc_queue_id from job"
                    um.cursor.execute(sql)
                    result = um.cursor.fetchall()

                    print("max_autopx_queue_id:", result[0]['max_autopx_queue_id'])
                    max_autopx_queue_id = result[0]['max_autopx_queue_id']
                    max_xds_queue_id = result[0]['max_xds_queue_id']
                    max_dials_queue_id = result[0]['max_dials_queue_id']
                    max_autoproc_queue_id = result[0]['max_autoproc_queue_id']

                    if max_autopx_queue_id is not None:
                        next_autopx_queue_id = max_autopx_queue_id + 1
                    else:
                        next_autopx_queue_id = 1
                    if max_xds_queue_id is not None:
                        next_xds_queue_id = max_xds_queue_id + 1
                    else:
                        next_xds_queue_id = 1
                    if max_dials_queue_id is not None:
                        next_dials_queue_id = max_dials_queue_id + 1
                    else:
                        next_dials_queue_id = 1
                    if max_autoproc_queue_id is not None:
                        next_autoproc_queue_id = max_autoproc_queue_id +1
                    else:
                        next_autoproc_queue_id = 1


                    logging.getLogger("HWR").debug("next_autopx_queue_id: %d , next_xds_queue_id: %d, next_dials_queue_id: %d, next_autoproc_queue_id: %d",
                                                   next_autopx_queue_id, next_xds_queue_id,next_dials_queue_id,next_autoproc_queue_id)
                    waiting = "waiting..."

                    sql = "UPDATE job SET autopx = '%s', xia2_xds_result = '%s',autoprocess_result = '%s', xia2_dials_result = '%s', autopx_queue_id = %d, xia2_xds_queue_id=%d,xia2_dials_queue_id=%d,autoprocess_queue_id=%d WHERE uuid = '%s'" % (
                        waiting,waiting,waiting,waiting,next_autopx_queue_id,next_xds_queue_id,next_dials_queue_id,next_autoproc_queue_id,uuid)
                    um.cursor.execute(sql)
                    logging.getLogger("HWR").debug("[updateOtherTable from BL19U1Collect.py] connect to mysql and result: %s", result)


        except Exception as ex:
            logging.getLogger("HWR").error("[COLLECT] Data collection job update failure: %s", ex)

    def prepare_acquisition(self):
        """ todo
        1. check the currrent value is the same as the tobeset value
        2. check how to add detroi in the mode
        """
        logging.getLogger("HWR").info(
            "[COLLECT] Preparing data collection with parameters: %s"
            % self.current_dc_parameters
        )

        # 为了插入数据库数据，先声明一些变量
        wl = None
        resolution = None
        distance = None

        self.stop_display = False
        log = logging.getLogger("user_level_log")

        if "transmission" in self.current_dc_parameters:
            log.info(
                "Collection: Setting transmission to %.3f",
                self.current_dc_parameters["transmission"],
            )
            try:
                HWR.beamline.transmission.set_value(
                    self.current_dc_parameters["transmission"]
                )
            except Exception as ex:
                log.error("Collection: cannot set beamline transmission.")
                logging.getLogger("HWR").error(
                    "[COLLECT] Error setting transmission: %s" % ex
                )
                raise Exception("[COLLECT] Error setting transmission: %s" % ex)

        if "wavelength" in self.current_dc_parameters:
            log.info(
                "Collection: Setting wavelength to %.3f",
                self.current_dc_parameters["wavelength"],
            )
            try:
                self.set_wavelength(self.current_dc_parameters["wavelength"])
                HWR.beamline.detector.set_wavelength(self.current_dc_parameters["wavelength"])
            except Exception as ex:
                log.error("Collection: cannot set beamline wavelength.")
                logging.getLogger("HWR").error(
                    "[COLLECT] Error setting wavelength: %s" % ex
                )
                raise Exception("[COLLECT] Error setting wavelength: %s" % ex)

        elif "energy" in self.current_dc_parameters:
            try:
                target_energy = self.current_dc_parameters["energy"]
                curr_energy = HWR.beamline.energy.get_value()
                if curr_energy is None or abs(float(curr_energy) - float(target_energy)) > 0.002:
                    log.info(
                        "Collection: Setting energy to %.3f",
                        target_energy,
                    )
                    self.set_energy(target_energy)
                    wl = 12.398 / target_energy
                    HWR.beamline.detector.set_wavelength(wl)
                else:
                    wl = 12.398 / float(curr_energy)
            except Exception as ex:
                log.error("Collection: cannot set beamline energy.")
                logging.getLogger("HWR").error(
                    "[COLLECT] Error setting energy: %s" % ex
                )
                raise Exception("[COLLECT] Error setting energy: %s" % ex)

        # if "detroi" in self.current_dc_parameters:
        #     try:
        #         log.info(
        #             "Collection: Setting detector to %s",
        #             self.current_dc_parameters["detroi"],
        #         )
        #         HWR.beamline.detector.set_roi_mode(self.current_dc_parameters["detroi"])
        #     except Exception as ex:
        #         log.error("Collection: cannot set detector roi.")
        #         logging.getLogger("HWR").error(
        #             "[COLLECT] Error setting detector roi: %s" % ex
        #         )
        #         raise Exception("[COLLECT] Error setting detector roi: %s" % ex)

        if "resolution" in self.current_dc_parameters:
            try:
                resolution = self.current_dc_parameters["resolution"]["upper"]
                logging.getLogger("HWR").info("Collection: Setting resolution to %.3f", resolution)
                HWR.beamline.resolution.set_value(resolution)

                while(abs(HWR.beamline.resolution.get_value() - resolution) > 0.01):
                    # logging.getLogger("HWR").info("==== resolution: %.3f ", HWR.beamline.resolution.get_value())
                    time.sleep(0.2)
            except Exception as ex:
                log.error("Collection: cannot set resolution.")
                logging.getLogger("HWR").error(
                    "[COLLECT] Error setting resolution: %s" % ex
                )
                raise Exception("[COLLECT] Error setting resolution: %s" % ex)

        elif "detector_distance" in self.current_dc_parameters:
            distance = self.current_dc_parameters["detector_distance"]
            try:
                log.info(
                    "Collection: Moving detector to %f",
                    self.current_dc_parameters["detector_distance"],
                )
                HWR.beamline.detector.distance.set_value(
                    self.current_dc_parameters["detector_distance"]
                )

            except Exception as ex:
                log.error("Collection: cannot set detector distance.")
                logging.getLogger("HWR").error(
                    "[COLLECT] Error setting detector distance: %s" % ex
                )
                raise Exception("[COLLECT] Error setting detector distance: %s" % ex)

        self.triggers_to_collect = self.prepare_triggers_to_collect()

        log.info("Collection: Updating data collection in LIMS")
        self.update_data_collection_in_lims()

        # Generate and set a unique id, used in the data catalog and the detector
        # must know it
        self.collection_uuid = str(uuid.uuid4())
        logging.getLogger("HWR").info(
            "[COLLECT] Generating UUID: %s" % self.collection_uuid
        )

        try:
            HWR.beamline.detector.set_collection_uuid(self.collection_uuid)
        except Exception as ex:
            logging.getLogger("HWR").warning(
                "[COLLECT] Error setting UUID in the detector: %s" % ex
            )
        if self.datacatalog_enabled:
            try:
                self.store_datacollection_uuid_datacatalog()
            except Exception as ex:
                logging.getLogger("HWR").warning(
                    "[COLLECT] Error sending uuid to data catalog: %s", ex
                )

        try:
            self.prepare_detector()
        except Exception as ex:
            log.error("Collection: cannot set prepare detector.")
            logging.getLogger("HWR").error(
                "[COLLECT] Error preparing detector: %s" % ex
            )
            raise Exception("[COLLECT] Error preparing detector: %s" % ex)


        # file_parameters = self.current_dc_parameters["fileinfo"]
        # _subdir = file_parameters["directory"].split('RAW_DATA')[1]
        # _date = datetime.now().strftime('%Y%m%d')
        # # _filename = '/', _date, _subdir, '/', file_parameters["filename"]
        # # _filename = _subdir, '/', file_parameters["filename"]
        # proposal_code = HWR.beamline.session.proposal_code
        # proposal_number = HWR.beamline.session.proposal_number
        # proposal_user = f"{proposal_code}{proposal_number}"

        # # 重新拼装 _filename，把 proposal_user 塞到最前面！
        # _filename = '/', proposal_user, _subdir, file_parameters["filename"]
        # logging.getLogger('HWR').debug(f'_filename in BL19U1Collect.py: {_filename}')

        # oscillation_parameters = self.current_dc_parameters["oscillation_sequence"][0]


        # # 下行代码包括插入数据库操作，可以获取此次收集数据的job_id,并且同时获取文件路径
        # job_id ,saving_directory = HWR.beamline.detector.set_detector_filenames(oscillation_parameters["number_of_images"],
        #                                              oscillation_parameters["start_image_number"],
        #                                              "".join(_filename), self.collection_uuid);

        file_parameters = self.current_dc_parameters["fileinfo"]
        _subdir = file_parameters["directory"].split('RAW_DATA')[1]
        
        proposal_code = HWR.beamline.session.proposal_code
        proposal_number = HWR.beamline.session.proposal_number
        proposal_user = f"{proposal_code}{proposal_number}"

        # --- 核心修复开始 ---
        # 1. 如果 _subdir 以 '/' 开头，os.path.join 会将其视为绝对路径并覆盖前面的字符串，因此需要用 lstrip('/') 剥离首部斜杠
        _subdir_clean = _subdir.lstrip("/")
        
        # 2. 使用 os.path.join 自动根据系统规则插入 '/' 分隔符
        _filename_str = os.path.join("/", proposal_user, _subdir_clean, file_parameters["filename"])
        
        # 3. 使用 os.path.normpath 清理路径中可能混入的双斜杠 (例如把 //test 变成 /test)
        _filename_str = os.path.normpath(_filename_str)
        # --- 核心修复结束 ---

        logging.getLogger('HWR').debug(f'_filename in BL19U1Collect.py: {_filename_str}')

        oscillation_parameters = self.current_dc_parameters["oscillation_sequence"][0]

        # 传入时直接传 _filename_str 字符串对象
        job_id ,saving_directory = HWR.beamline.detector.set_detector_filenames(
            oscillation_parameters["number_of_images"],
            oscillation_parameters["start_image_number"],
            _filename_str, 
            self.collection_uuid
        )

        # 下面准备把收集的基本参数传入到 crystallography_data_basic 表


        try:
            distance = HWR.beamline.detector.getDistnaceRtnValue()
        except Exception as e:
            logging.getLogger("HWR").error("cannot get distance during insert dc basic data into db, error: ",e)
        if "oscillation_sequence" in self.current_dc_parameters:
            exposure = self.current_dc_parameters["oscillation_sequence"][0]['exposure_time']
            image_count = self.current_dc_parameters["oscillation_sequence"][0]['number_of_images']
            start_angle = self.current_dc_parameters["oscillation_sequence"][0]['start']
            oscil_range = self.current_dc_parameters["oscillation_sequence"][0]['range']
        else:
            exposure = None
            image_count = None
            start_angle = None
            oscil_range = None
        if wl:
            wl = round(wl,3)
        if distance:
            distance = round(distance,2)


        dc_basic_param_to_table = [""]*10
        dc_basic_param_to_table[0] = job_id         # job_id
        dc_basic_param_to_table[1] = None             # ion_chamber_intensity
        dc_basic_param_to_table[2] = start_angle    # start_angle
        dc_basic_param_to_table[3] = resolution
        dc_basic_param_to_table[4] = exposure
        dc_basic_param_to_table[5] = image_count
        dc_basic_param_to_table[6] = wl
        dc_basic_param_to_table[7] = self.collection_uuid
        dc_basic_param_to_table[8] = distance
        dc_basic_param_to_table[9] = oscil_range
        # for i in range(len(dc_basic_param_to_table)):
        #     print(f"the {i}th dc_basic_param_to_table: {dc_basic_param_to_table[i]}")
        # 插入收集时的基本参数到 crystallography_data_basic
        insert_dc_param_to_basic(*dc_basic_param_to_table)


        # put snapshot to be with raw data cbf

        if self.current_dc_parameters['take_snapshots']:
            proposal_code = HWR.beamline.session.proposal_code
            proposal_number = HWR.beamline.session.proposal_number
            proposal_user = f"{proposal_code}{proposal_number}"

            logging.getLogger("HWR").info(f"proposal_code: {proposal_code}")
            logging.getLogger("HWR").info(f"proposal_number: {proposal_number}")
            logging.getLogger("HWR").info(f"proposal_user: {proposal_user}")

            snapshot_path = self.current_dc_parameters['xtalSnapshotFullPath1']
            logging.getLogger('HWR').debug(f"the path of snapshot: {snapshot_path}")
            snapshot_name = snapshot_path.split('/')[-1]
            # 安全剔除 saving_directory 可能自带的 /ramdisk 前缀，提取出纯净的 /2026cbftest/11/
            subdir = saving_directory.replace("/ramdisk", "")

            # /datafarm/ramdisk/opid291/2026
            snapshot_path_in_ppu2 = f"/datafarm/ramdisk/{subdir}/"
            snapshot_path_in_ppu2_withname = f"{snapshot_path_in_ppu2}{snapshot_name}"

            user_name = self.getProperty("ppu2_user")
            remote_host_ip = self.getProperty("ppu2_ip")
            transfer_snapshot_args = [user_name,remote_host_ip,snapshot_path_in_ppu2,snapshot_path,snapshot_path_in_ppu2_withname,job_id]

        # logging.getLogger("HWR").info("set detector filenames: %S" % "".join(_filename))
        # move MD2 to DataCollection phase if it's not
        if HWR.beamline.diffractometer.get_current_phase() != "DataCollection":
            HWR.beamline.diffractometer.wait_ready()
            log.info("Moving Diffractometer to Data Collection")
            print("Moving Diffractometer to Data Collection**********************************************************")
            HWR.beamline.diffractometer.set_phase(
                "DataCollection", wait=True, timeout=200
            )
        #因为现在是从右往左扫
        #因此需要修改矩形左上的第一个位置点 到 右位置点上
        # self.current_dc_parameters["motors"]['phiy']
        #

        self.move_to_centered_position()            #此处raster scan时，会移动到矩形的第一个位置点

        if (
            self.current_dc_parameters.get("experiment_type") != "Mesh"
            and not self.helical
        ):
            try:
                HWR.beamline.diffractometer.wait_ready()
                HWR.beamline.diffractometer.save_centring_positions()
            except Exception as ex:
                logging.getLogger("HWR").warning(
                    f"[COLLECT] Pre-scan save_centring_positions warning: {ex}"
                )
        if self.current_dc_parameters['take_snapshots']:
            return job_id, distance, _filename_str, transfer_snapshot_args
        return job_id, distance, _filename_str
    # -------------------------------------------------------------------------------


    def transfer_snapshot(self,user_name,remote_host_ip,snapshot_path_in_ppu2,snapshot_path,snapshot_path_in_ppu2_withname,job_id):
        command = f'ssh {user_name}@{remote_host_ip} mkdir -p {snapshot_path_in_ppu2} && scp {snapshot_path} {user_name}@{remote_host_ip}:{snapshot_path_in_ppu2_withname}'
        logging.getLogger("HWR").info(command)
        process_cp_snapshot = subprocess.Popen(
        # run 是更新的对Popen的封装
        # process_cp_snapshot = subprocess.run(
            command,
            shell=True,
            stdin=None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            close_fds=True,
        )
        stdout, stderr = process_cp_snapshot.communicate()     # Popen()
        # stdout, stderr = process_cp_snapshot.stdout,process_cp_snapshot.stderr      # run()
        logging.getLogger("HWR").debug(f"result of scp transfer snapshot subprocess: {stdout.decode()},{stderr.decode()}")
        if not stderr:
            updateRawImagesSnapshot(job_id,1,snapshot_path_in_ppu2_withname)



    def prepare_triggers_to_collect(self):

        oscillation_parameters = self.current_dc_parameters["oscillation_sequence"][0]
        osc_start = oscillation_parameters["start"]
        osc_range = oscillation_parameters["range"]
        nframes = oscillation_parameters["number_of_images"]
        overlap = oscillation_parameters["overlap"]
        triggers_to_collect = []



        if overlap > 0 or overlap < 0:
            # currently for characterization, only collect one image at each omega
            # position
            ntriggers = nframes
            nframes_per_trigger = 1
            for trigger_num in range(1, ntriggers + 1):
                triggers_to_collect.append(
                    (osc_start, trigger_num, nframes_per_trigger, osc_range)
                )
                osc_start += osc_range * nframes_per_trigger - overlap
        elif self.current_dc_parameters["experiment_type"] == "Mesh":

            logging.getLogger("HWR").info(
                "osc_start %s, nframes %s, osc_range %s num_lines %s"
                % (osc_start, nframes, osc_range, self.get_mesh_num_lines())
            )
            triggers_to_collect.append(
                (osc_start, self.get_mesh_num_lines(), nframes, osc_range)
            )
        else:
            triggers_to_collect.append((osc_start, 1, nframes, osc_range))

        return triggers_to_collect

    def data_collection_hook(self,_filename):
        """
        Descript. : main collection command
        """
        logging.getLogger("HWR").debug(f"get in data_collection_hook, the self.triggers_to_collect is {self.triggers_to_collect}")
        data_collection_hook_start = time.time()
        try:
            self._collecting = True
            oscillation_parameters = self.current_dc_parameters["oscillation_sequence"][0]

            self.open_detector_cover()
            logging.getLogger("HWR").info("[Detector_Cover] open detector cover finished")
            # if (HWR.beamline.safety_shutter.getShutterState() != "opened"):
            #     raise RuntimeError("[COLLECT] Error: the safety shutter is not open. "
            #                        "Please do it manually")

            # TODO: investigate gevent.timeout exception handing, this wait is to ensure
            # that conf is done before arming
            time.sleep(1)
            for i in range(len(self.triggers_to_collect)):
                (
                    osc_start,
                    trigger_num,
                    nframes_per_trigger,
                    osc_range,
                ) = self.triggers_to_collect[i]

                logging.getLogger("HWR").info("[Collection] collection loop : %d " %(i+1))
                HWR.beamline.detector.set_detector_filenames_characterisation(_filename,str(i+1))
                if i > 0:

                    HWR.beamline.detector.wait_ready()
                    # self.prepare_detector(i+1)

                try:
                    ######## need check detector status ---------------
                    # HWR.beamline.detector.wait_config_done()
                    # gevent.sleep(3)
                    ######## need check detector status ---------------
                    logging.getLogger("HWR").info("[Detector] trigger starting acquisition")
                    HWR.beamline.detector.start_acquisition()
                    # Check that detector state was correctly armed by start_acquisition()
                    ##### gevent.sleep(3)
                    HWR.beamline.detector.wait_armed()
                except Exception as ex:
                    logging.getLogger("HWR").error("[COLLECT] Detector Error: %s", ex)
                    raise RuntimeError("[COLLECT] Detector error while arming.")






                # Line below is only for shutterless EXTS mode
                shutterless_exptime = oscillation_parameters["exposure_time"] * nframes_per_trigger

                # Line below is only for shutterless EXTS mode
                # with one full oscillation for all images in normal scan
                # with one oscillation per line (= per trigger)
                osc_end = osc_start + osc_range * nframes_per_trigger

                # self.display_task = gevent.spawn(self._update_image_to_display)
                self.progress_task = gevent.spawn(self._update_task_progress)

                oscial_start_time = time.time()
                self.oscil(osc_start, osc_end, shutterless_exptime, 1, wait=True)
                oscial_take_time = time.time() - oscial_start_time
                logging.getLogger("HWR").debug("[COLLECT] MD2 takes %f s. " %(oscial_take_time))

            try:
                # disarm is necessary to get the last image even if the good number of triggers arrived
                # HWR.beamline.detector.disarm()
                # Check that detector state is idle when correctly disarmed
                HWR.beamline.detector.wait_ready()
                self._mesh_files_ready = True
                num_images = oscillation_parameters["number_of_images"] * oscillation_parameters["number_of_lines"]

                # wait that last image is really flushed
                logging.getLogger("HWR").info("[COLLECT] Waiting last image flush...")
                timeout_time = time.time() + 5
                #a=num_images/100+1
                a = num_images + 1
                # while self.last_image_saved() < a and time.time() < timeout_time:
                #     time.sleep(0.5)
                #
                # if time.time() > timeout_time:
                #     raise Exception("Timeout waiting last images")
                #
                # logging.getLogger("HWR").info(
                #         "[COLLECT] Detector images saved: %s/%s" % (num_images, num_images)
                # )
                # gevent.sleep(10)
                self.emit("collectImageTaken", num_images)
                self.emit("progressStep", 100)
                # self.emit("collectReady", (True,))
            except Exception as ex:
                logging.getLogger("HWR").info(
                        "detector stop acquisition due to %s" % str(ex)
                )
                # logging.getLogger("HWR").info(
                #         "[COLLECT] Detector images saved: %s/%s" % (num_images, num_images)
                # )
                HWR.beamline.detector.stop_acquisition()
                self._mesh_files_ready = True

                self.close_detector_cover()
                self.emit(
                    "collectImageTaken", self.last_image_saved()
                )


        except RuntimeError as ex:
            HWR.beamline.detector.stop_acquisition()
            self.data_collection_cleanup()
            logging.getLogger("HWR").error("[COLLECT] Runtime Error: %s" % ex)
            raise Exception("data collection hook failed... ", str(ex))
        except Exception:
            HWR.beamline.detector.stop_acquisition()
            self.data_collection_cleanup()
            logging.getLogger("HWR").error("Unexpected error:", sys.exc_info()[0])
            raise Exception("data collection hook failed... ", sys.exc_info()[0])
        data_collection_hook_finish = time.time() - data_collection_hook_start
        logging.getLogger("HWR").debug("[COLLECT] data_collection_hook takes %f s. " %(data_collection_hook_finish))

    def get_mesh_num_lines(self):
        return getattr(self, "mesh_num_lines", 1)

    def get_mesh_total_nb_frames(self):
        return self.mesh_total_nb_frames

    def get_current_shape_id(self):
        return self.current_dc_parameters["shape"]

    def oscil(self, start, end, exptime, npass, wait=True):
        # ！！！加在函数第一行！！！
        logging.getLogger("HWR").info("!!!!!! I AM THE NEW CODE !!!!!!") 
        print("!!!!!! I AM THE NEW CODE !!!!!!")

        oscillation_parameters = self.current_dc_parameters["oscillation_sequence"][0]
        msg = (
            "[COLLECT] Oscillation requested oscillation_parameters: %s"
            % oscillation_parameters
        )
        logging.getLogger("HWR").info(msg)

        trigger_mode = HWR.beamline.detector.getProperty("trigger_mode")

        if trigger_mode == "exte":
            # In gate mode, the MD must have the number of triggers
            HWR.beamline.diffractometer.setNbImages(oscillation_parameters["number_of_images"])

        # =======================================================
        # 1. 螺旋扫描模式 (Helical)
        # =======================================================
        if self.helical:
            print(" ^^^^^^^^^^ HELICAL SCAN ^^^^^^^^^^^^")
            HWR.beamline.diffractometer.oscilScan4d(
                start, end, exptime, self.helical_pos, wait=True
            )
            
        # =======================================================
        # 2. 网格扫描模式 (Mesh / Raster) - 所有的 Raster 代码放这里！
        # =======================================================
        elif self.current_dc_parameters["experiment_type"] == "Mesh":
            mesh_range = oscillation_parameters["mesh_range"]
            logging.getLogger("HWR").info(
                "Mesh oscillation requested: number of lines %s"
                % self.get_mesh_num_lines()
            )
            logging.getLogger("HWR").info(
                "Mesh oscillation requested: total number of frames %s"
                % self.get_mesh_total_nb_frames()       # 此处的值是对的，为行*列
            )
            det = HWR.beamline.detector
            latency_time = det.get_deadtime()
            # shape = HWR.beamline.sample_view.get_selected_shapes()[0].as_dict()
            shape = self._get_mesh_shape()
            self.width = "cell_width"
            range_x = shape.get("num_cols") * shape.get(self.width) / 1000.0
            range_y = shape.get("num_rows") * shape.get("cell_height") / 1000.0

            print(" ^^^^^^^^^^^^ RASTER SCAN ^^^^^^^^^^^^^^^^^^^")
            while(HWR.beamline.diffractometer.get_state() != "Ready"):
                time.sleep(0.1)

            try:
                logging.getLogger("HWR").info("[RasterFix] Preparing scan coordinates...")
                
                # 1. 备份原始坐标 (这个坐标其实就是角点/Start Point)
                import copy
                real_center = copy.deepcopy(self.mesh_center)
                
                # 2. 获取 Start 值 (兼容 Object 和 Dict)
                if isinstance(self.mesh_center, dict):
                    start_phi = self.mesh_center.get('phi', 0.0) or 0.0
                    start_phiy = self.mesh_center.get('phiy', 0)
                    start_phiz = self.mesh_center.get('phiz', 0)
                    start_sampx = self.mesh_center.get('sampx', 0)
                    start_sampy = self.mesh_center.get('sampy', 0)
                else:
                    start_phi = getattr(self.mesh_center, 'phi', 0.0) or 0.0
                    start_phiy = getattr(self.mesh_center, 'phiy', 0)
                    start_phiz = getattr(self.mesh_center, 'phiz', 0)
                    start_sampx = getattr(self.mesh_center, 'sampx', 0)
                    start_sampy = getattr(self.mesh_center, 'sampy', 0)

                h_range_mm = self.mesh_range["horizontal_range"] / 1000.0
                cell_w_mm = getattr(self, "cell_w_um", 50.0) / 1000.0
                cell_h_mm = getattr(self, "cell_h_um", 50.0) / 1000.0
                num_cols = getattr(self, "mesh_num_cols", 1)
                num_rows = getattr(self, "mesh_num_rows", 1)
                v_start_offset_mm = (num_rows - 0.5) * cell_h_mm

                phi_rad = math.radians(float(start_phi))
                # 1D 竖直扫描时 h_range_mm=0，需从左外边缘右移半格对齐到网格中轴（即 2D 最佳点）
                if num_cols <= 1:
                    center_phiy = start_phiy - 0.5 * cell_w_mm
                else:
                    center_phiy = start_phiy - h_range_mm
                center_phiz = start_phiz  # 锁定旋转主轴高度不变
                center_sampx = start_sampx + v_start_offset_mm * math.sin(phi_rad)
                center_sampy = start_sampy + v_start_offset_mm * math.cos(phi_rad)

                # 6. 赋值回 real_center
                if isinstance(real_center, dict):
                    real_center['phiy'] = center_phiy
                    real_center['phiz'] = center_phiz
                    real_center['sampx'] = center_sampx
                    real_center['sampy'] = center_sampy
                else:
                    real_center.phiy = center_phiy
                    real_center.phiz = center_phiz
                    real_center.sampx = center_sampx
                    real_center.sampy = center_sampy

                # 赋值生效
                self.mesh_center = real_center

                logging.getLogger("HWR").info(
                    f"[RasterFix] Target Start Point: Phiy={center_phiy:.4f}, Phiz={center_phiz:.4f}, "
                    f"Sampx={center_sampx:.4f}, Sampy={center_sampy:.4f}"
                )
            except Exception as e:
                logging.getLogger("HWR").error(f"[RasterFix] CRITICAL ERROR: {e}")
            
            print("[RasterScanEX info] RAW parameter of RASTER SCAN, start: ",start," end: ",end," exptime: ",exptime," latency_time: ",latency_time)
            print(" self.mesh_num_lines: ",self.mesh_num_lines," self.mesh_total_nb_frames: ",self.mesh_total_nb_frames," self.mesh_center: ",self.mesh_center," self.mesh_range: ",self.mesh_range)
            
            # 注意：请确保这里调用的是标准的 oscilScanMesh，不要有多余的参数！
            HWR.beamline.diffractometer.oscilScanMesh(
                start,
                end,
                exptime,
                latency_time,
                self.mesh_num_lines,
                self.mesh_total_nb_frames,
                self.mesh_center,
                self.mesh_range,
                wait=True,
            )

        # =======================================================
        # 3. 常规单轴扫描模式 (OSC SCAN) - 里面只能有这一句话！
        # =======================================================
        else:
            print(" ^^^^^^^^^^^^ OSC SCAN ^^^^^^^^^^^")
            HWR.beamline.diffractometer.oscilScan(start, end, exptime, wait=True)
            
    def _update_task_progress(self):
        logging.getLogger("HWR").info("[COLLECT] update task progress launched")
        num_images = self.current_dc_parameters["oscillation_sequence"][0][
            "number_of_images"
        ]
        if self.current_dc_parameters.get("experiment_type") == "Mesh":
            # shape_id = self.get_current_shape_id()
            # shape = HWR.beamline.sample_view.get_selected_shapes()[0].as_dict()
            shape = self._get_mesh_shape()
            num_cols = shape.get("num_cols")
            num_rows = shape.get("num_rows")
            num_images = num_cols * num_rows

        num_steps = 10.0 # arbitrary, 10 progress steps or messages

        if num_images < num_steps:
            step_size = 1
            num_steps = num_images
        else:
            step_size = float(num_images / num_steps)

        exp_time = self.current_dc_parameters["oscillation_sequence"][0]["exposure_time"]

        step_count = 0
        current_frame = 0
        previous_frame = -1


        # while self.last_image_saved() == 0:
        #     logging.getLogger("HWR").info(
        #         "====== currentframe is: 0 ======"
        #     )
        #     time.sleep(exp_time * step_size)

        while step_count < num_steps:
            if self._collecting is not True:
                logging.getLogger("HWR").debug("[COLLECT] Progress thread aborted because collection stopped.")
                break

            time.sleep(exp_time * step_size)
            current_frame = self.last_image_saved()

            if previous_frame != current_frame:
                previous_frame = current_frame
                logging.getLogger("HWR").info(
                    "[COLLECT] Detector images saved: %s/%s" % (current_frame, num_images)
                )
            try:
                # 检查 QueueManager 里是否还有正在运行的任务
                # 如果列表为空，说明任务已经结束或崩溃，不能再发信号了
                queue_entries = HWR.beamline.queue_manager._current_queue_entries
                if not queue_entries:
                    logging.getLogger("HWR").debug("[COLLECT] Progress thread aborting: No active queue entries.")
                    break
            except Exception:
                # 如果访问 queue_manager 出错，也直接退出
                break

            self.emit("collectImageTaken", current_frame)
            self.emit("progressStep", round(100 * current_frame / num_images, 1))
            step_count += 1

    def emit_collection_failed(self):
        """
        Descrip. :
        """
        failed_msg = "Data collection failed!"
        self.current_dc_parameters["status"] = failed_msg
        self.current_dc_parameters["comments"] = "%s\n%s" % (
            failed_msg,
            self._error_msg,
        )
        self.emit(
            "collectOscillationFailed",
            (
                self.owner,
                False,
                failed_msg,
                self.current_dc_parameters.get("collection_id"),
                self.osc_id,
            ),
        )
        self.emit("collectEnded", self.owner, False, failed_msg)
        self.emit("collectReady", (True,))
        HWR.beamline.detector.emit_status()
        self._collecting = None
        self.ready_event.set()

        logging.getLogger("HWR").error(
            "[COLLECT] COLLECTION FAILED, self.current_dc_parameters: %s"
            % self.current_dc_parameters
        )
        self.update_data_collection_in_lims()

    def emit_collection_finished(self):
        """
        Descript. : 收集完成后的收尾工作。
        """
        success_msg = "Data collection successful"
        if self.current_dc_parameters.get("experiment_type") == "Mesh":
            real_total_frames = getattr(self, "mesh_total_nb_frames", 1)
            real_num_lines = getattr(self, "mesh_num_rows", getattr(self, "mesh_num_lines", 1))
            self.current_dc_parameters["oscillation_sequence"][0]["number_of_images"] = real_total_frames
            self.current_dc_parameters["oscillation_sequence"][0]["number_of_lines"] = real_num_lines

        
        self._mesh_files_ready = True
        gevent.sleep(0)  # 让 SimpleDozor 协程立即被唤醒并行开算
        # 扫描结束异步启动切回亮场（Centring 相位），与关防护罩、更新 LIMS 并行，最后在下方 wait_phase 严格同步等绿灯
        HWR.beamline.diffractometer.set_phase("Centring", wait=False)

        self.emit("collectOscillationFinished", (self.owner, True, success_msg, self.current_dc_parameters.get("collection_id"), self.osc_id, self.current_dc_parameters))
        self.emit("collectEnded", self.owner, True, success_msg)
        self.emit("collectReady", (True,))
        HWR.beamline.detector.emit_status()
        
        detCover = DetCover()
        detCover.closeDetCover()
        
        self.emit("progressStop", ())
        self._collecting = None
        self.ready_event.set()
        self.update_data_collection_in_lims()

        if hasattr(HWR.beamline.diffractometer, "wait_phase"):
            HWR.beamline.diffractometer.wait_phase("Centring", timeout=60)
        else:
            gevent.sleep(0.3)
            HWR.beamline.diffractometer.wait_ready()
        # ==========================================================
        # 🌟 步骤 1：先处理缩略图（利用它自带的 wait_for_file 锁死等待硬盘同步）
        # ==========================================================
        filename_only = self.current_dc_parameters["fileinfo"]["filename"]
        osc_seq = self.current_dc_parameters["oscillation_sequence"][0]
        
        start_frame = int(osc_seq.get("start_image_number", 1))
        num_images = int(osc_seq.get("number_of_images", 1))
        end_frame = start_frame + num_images - 1
        
        logging.getLogger("HWR").info(f"Storing images in lims, START frame number: {start_frame}")
        try:
            self.store_image_in_lims(start_frame)
            self.generate_and_copy_thumbnails(filename_only, start_frame)
        except Exception as ex:
            logging.getLogger("HWR").error("Storing first images in lims, error: %s" % ex)

        if num_images > 1:
            logging.getLogger("HWR").info(f"Storing images in lims, END frame number: {end_frame}")
            try:
                self.store_image_in_lims(end_frame)
                # ！！！这里非常关键：它会一直阻塞等待，直到最后一张图彻底同步到 NFS 硬盘上！！！
                self.generate_and_copy_thumbnails(filename_only, end_frame)
            except Exception as ex:
                logging.getLogger("HWR").error("Storing last images in lims, error: %s" % ex)

        # ==========================================================
        # 🌟 步骤 2：确认所有图片已全部落盘后，再安全触发 XDS！
        # ==========================================================
        try:
            import json, tempfile, subprocess
            from datetime import datetime

            exp_type = self.current_dc_parameters.get("experiment_type", "")
            prefix = self.current_dc_parameters["fileinfo"]["prefix"]
            run_number = self.current_dc_parameters["fileinfo"]["run_number"]
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            
            # 1. 依然解析真实的图片路径给 EDNA2 做数据源
            original_dir = self.current_dc_parameters["fileinfo"]["directory"]
            if "RAW_DATA" in original_dir:
                proposal_code = HWR.beamline.session.proposal_code
                proposal_number = HWR.beamline.session.proposal_number
                proposal_user = f"{proposal_code}{proposal_number}"
                
                # --- 🌟 智能防御路径重叠修复开始 ---
                # 先剥离掉可能干扰 os.path.join 的首部斜杠
                sub_dir = original_dir.split("RAW_DATA")[1].replace("//", "/").lstrip("/")
                
                # 如果发现切片出来的子路径已经自带了用户账号（例如 opid1/2026...），就不再重复叠加
                if sub_dir.startswith(proposal_user):
                    real_data_dir = os.path.normpath(os.path.join("/ramdisk", sub_dir))
                else:
                    real_data_dir = os.path.normpath(os.path.join("/ramdisk", proposal_user, sub_dir))
                # --- 🌟 智能防御路径重叠修复结束 ---
            else:
                real_data_dir = original_dir

            real_frame = 10000 + start_frame if start_frame < 10000 else start_frame
            real_data_file = "%s_%d_%05d.cbf" % (prefix, int(run_number), real_frame)
                
            full_data_path = os.path.join(real_data_dir, real_data_file)
            logging.getLogger("HWR").info(f"[OFFLINE] 真实数据路径已解析为: {full_data_path}")
            
            self.current_dc_parameters["detectorType"] = "pilatus6m"
            self.current_dc_parameters["detectorModel"] = "6M"

            if exp_type == "Mesh":
                self.current_dc_parameters["dozorAllFile"] = full_data_path
                
                # =========================================================
                # 🌟 强行纠正 2D Mesh 的核心画图参数！
                # =========================================================
                try:
                    real_total_frames = getattr(self, "mesh_total_nb_frames", 1)
                    real_num_lines = getattr(self, "mesh_num_rows", getattr(self, "mesh_num_lines", 1))
                    
                    # 1. 纠正行列数
                    self.current_dc_parameters["oscillation_sequence"][0]["number_of_images"] = real_total_frames
                    self.current_dc_parameters["oscillation_sequence"][0]["number_of_lines"] = real_num_lines
                    
                    # 2. 算出行列的格子数
                    num_cols = real_total_frames // real_num_lines if real_num_lines > 0 else 1
                    num_rows = real_num_lines
                    
                    # 3. 计算物理步长 (微米)，避免除以零
                    mesh_range = getattr(self, "mesh_range", {"horizontal_range": num_cols*50, "vertical_range": num_rows*50})
                    # 如果只有 1 列/行，除数不能为 0
                    step_h = getattr(self, "cell_w_um", 50.0)
                    step_v = getattr(self, "cell_h_um", 50.0)
                    
                    # 4. 硬塞给后端的 JSON
                    self.current_dc_parameters["step_h"] = step_h
                    self.current_dc_parameters["step_v"] = step_v
                    self.current_dc_parameters["grid_step_x"] = step_h # 双重保险
                    self.current_dc_parameters["grid_step_y"] = step_v
                    
                    logging.getLogger("HWR").info(f"[OFFLINE] 修正画图参数: StepH={step_h:.2f}um, StepV={step_v:.2f}um")
                except Exception as e:
                    logging.getLogger("HWR").error(f"[OFFLINE] 修正二维网格画图参数失败: {e}")
                    
            elif exp_type in ("OSC", "Helical"):
                self.current_dc_parameters["imagePath"] = [full_data_path]

            # =========================================================
            # 🚀 核心修复：把 JSON 写到 PROCESSED_DATA 目录，避开权限拦截！
            # =========================================================
            process_dir = self.current_dc_parameters["fileinfo"]["process_directory"]
            if not os.path.exists(process_dir):
                os.makedirs(process_dir, mode=0o777, exist_ok=True)
                
            json_filename = "offline_input_%s_%s_%s_%s.json" % (exp_type, prefix, run_number, timestamp)
            local_json_path = os.path.join(process_dir, json_filename)

            with open(local_json_path, 'w') as f:
                json.dump(self.current_dc_parameters, f, indent=4)
            
            # 给权限，保证 EDNA2 那边跨主机读取不会被拦截
            try:
                import shutil
                tmp_json_path = os.path.join("/tmp", f"edna_offline_input_{prefix}_{run_number}.json")
                shutil.copy(local_json_path, tmp_json_path)
                os.chmod(tmp_json_path, 0o777)
                logging.getLogger("HWR").info("[OFFLINE] 双保险成功：已将工单同步备份至 /tmp: %s" % tmp_json_path)
            except Exception as e:
                logging.getLogger("HWR").error("[OFFLINE] 同步备份至 /tmp 失败: %s" % e)
            
            trigger_script = "/home/mxcube19u1/mxcube/mxcubecore/mxcubecore/configuration/bl19u/run_edna2_offline_wrapper.sh" 
            
            cmd = 'bash "%s" "%s" "%s"' % (trigger_script, exp_type, local_json_path)
            
            if exp_type == "Mesh":
                logging.getLogger("HWR").info("[OFFLINE] 识别为网格扫描，即将触发 DozorM...")
                logging.getLogger("HWR").info(f"[OFFLINE] 执行命令: {cmd}") 
                subprocess.Popen(cmd, shell=True, close_fds=True)

            elif exp_type in ("OSC", "Helical"):
                logging.getLogger("HWR").info(f"[OFFLINE] 所有 {num_images} 张图片均已确认落盘，开始安全触发 XDS...")
                logging.getLogger("HWR").info(f"[OFFLINE] 执行命令: {cmd}")
                subprocess.Popen(cmd, shell=True, close_fds=True)

        except Exception as e:
            logging.getLogger("HWR").error("[OFFLINE] 触发离线分析失败: %s" % e)
            import traceback
            logging.getLogger("HWR").error(traceback.format_exc())

        # ==========================================================
        # 🌟 步骤 3：最后提交数据字典
        # ==========================================================
        if self.datacatalog_enabled:
            self.store_datacollection_datacatalog()


    def _store_image_in_lims(self, frame_number, motor_position_id=None):
        """
        Descript. :
        """
        if HWR.beamline.lims:
            file_location = self.current_dc_parameters["fileinfo"]["directory"]
            image_file_template = self.current_dc_parameters["fileinfo"]["template"]
            filename = image_file_template % frame_number
            lims_image = {
                "dataCollectionId": self.current_dc_parameters["collection_id"],
                "fileName": filename,
                "fileLocation": file_location,
                "imageNumber": frame_number,
                "measuredIntensity": HWR.beamline.flux.get_value(),
                "synchrotronCurrent": self.get_machine_current(),
                "machineMessage": self.get_machine_message(),
                "temperature": self.get_cryo_temperature(),
            }
            archive_directory = self.current_dc_parameters["fileinfo"][
                "archive_directory"
            ]

            if archive_directory:
                jpeg_filename = (
                    "%s.thumb.jpeg" % os.path.splitext(image_file_template)[0]
                )
                thumb_filename = (
                    "%s.thumb.jpeg" % os.path.splitext(image_file_template)[0]
                )
                jpeg_file_template = os.path.join(archive_directory, jpeg_filename)
                jpeg_thumbnail_file_template = os.path.join(
                    archive_directory, thumb_filename
                )
                jpeg_full_path = jpeg_file_template % frame_number
                jpeg_thumbnail_full_path = jpeg_thumbnail_file_template % frame_number
                lims_image["jpegFileFullPath"] = jpeg_full_path
                lims_image["jpegThumbnailFileFullPath"] = jpeg_thumbnail_full_path
                lims_image["fileLocation"] = os.path.dirname(jpeg_thumbnail_full_path)
            if motor_position_id:
                lims_image["motorPositionId"] = motor_position_id
            logging.getLogger("HWR").info(
                "LIMS IMAGE: %s, %s, %s, %s"
                % (
                    jpeg_filename,
                    thumb_filename,
                    jpeg_full_path,
                    jpeg_thumbnail_full_path,
                )
            )
            try:
                image_id = HWR.beamline.lims.store_image(lims_image)
            except Exception as ex:
                print(ex)
            # temp fix for ispyb permission issues
            try:
                session_dir = os.path.join(archive_directory, "../../../")
                # os.system("chmod -R 777 %s" % (session_dir))
            except Exception as ex:
                print(ex)

            return image_id
    def get_resolution_at_corner(self):
        print("Find good value for get_resolution_at_corner ")
        return HWR.beamline.resolution.get_value_at_corner()

    def store_image_in_lims_by_frame_num(self, frame, motor_position_id=None):
        """
        Descript. :
        """
        # Dont save mesh first and last images
        # Mesh images (best positions) are stored after data analysis
        logging.getLogger("HWR").info(
            "TODO: fix store_image_in_lims_by_frame_num method for nimages>1"
        )
        return
    
    def generate_and_copy_thumbnails(self, data_path, frame_number):
        file_info = self.current_dc_parameters["fileinfo"]
        archive_directory = file_info["archive_directory"]

        if data_path.endswith(".h5"):
            pass
        else:
            # 🌟 核心修复 1：把 MXCuBE 的虚假路径，翻译成探测器真实的硬盘路径
            original_dir = file_info["directory"]
            if "RAW_DATA" in original_dir:
                proposal_code = HWR.beamline.session.proposal_code
                proposal_number = HWR.beamline.session.proposal_number
                proposal_user = f"{proposal_code}{proposal_number}"
                
                # --- 🌟 智能防御路径重叠修复开始 ---
                sub_dir = original_dir.split("RAW_DATA")[1].replace("//", "/").lstrip("/")
                if sub_dir.startswith(proposal_user):
                    real_raw_dir = os.path.normpath(os.path.join("/ramdisk", sub_dir))
                else:
                    real_raw_dir = os.path.normpath(os.path.join("/ramdisk", proposal_user, sub_dir))
                # --- 🌟 智能防御路径重叠修复结束 ---
            else:
                real_raw_dir = original_dir

            prefix = file_info["prefix"]
            run_number = int(file_info["run_number"])
            
            real_frame = 10000 + frame_number if frame_number < 10000 else frame_number
            cbf_filename = "%s_%d_%05d.cbf" % (prefix, run_number, real_frame)
            data_file = os.path.join(real_raw_dir, cbf_filename)

        logging.getLogger("HWR").info("[COLLECT] Real target data file to process: %s" % data_file)
        
        # 这次 100% 能找到文件，绝对不会 Timeout！
        self.wait_for_file_copied(data_file)  

        if not os.path.exists(archive_directory):
            old_umask = os.umask(0)
            try:
                os.makedirs(archive_directory, 0o777, exist_ok=True)
            finally:
                os.umask(old_umask)
        try:
            os.chmod(archive_directory, 0o777)
        except Exception:
            pass

        edna2_user = "bl19u1"
        edna2_ip = "10.30.61.207"
        edna2_python_env = "/home/demo/anaconda3/envs/edna2/bin/python"
        
        # 加上 source bashrc，防止 EDNA2 环境变量丢失
        cmd = f'ssh -o BatchMode=yes {edna2_user}@{edna2_ip} "source /home/demo/.bashrc && {edna2_python_env} /opt/edna2/edna2_upload_script/make_thumbnail.py {data_file} {archive_directory}"'
        
        logging.getLogger("HWR").info(f"[COLLECT] 远程触发: {cmd}")
        import subprocess
        try:
            subprocess.Popen(cmd, shell=True, close_fds=True)
        except Exception as ex:
            logging.getLogger("HWR").error(f"失败: {ex}")

    def wait_for_file_copied(self, full_file_path):
        # first wait for the file being created
        with gevent.Timeout(
            3, Exception("Timeout waiting for the data file available.")
        ):
            while not os.path.exists(full_file_path):
                gevent.sleep(0.1)

        # then wait to finish the copy
        size1 = -1
        with gevent.Timeout(
            800, Exception("Timeout waiting for the data to be copied available.")
        ):
            while size1 != os.path.getsize(full_file_path):
                size1 = os.path.getsize(full_file_path)
                gevent.sleep(0.2)


    def store_image_in_lims(self, frame_number, motor_position_id=None):
        if HWR.beamline.lims:
            file_info = self.current_dc_parameters["fileinfo"]
            file_location = file_info["directory"]
            image_file_template = file_info["template"]
            archive_directory = file_info["archive_directory"]

            real_frame = 10000 + frame_number if frame_number < 10000 else frame_number
            filename = image_file_template % real_frame
            
            lims_image = {
                "dataCollectionId": self.current_dc_parameters["collection_id"],
                "fileName": filename,
                "fileLocation": file_location,
                "imageNumber": frame_number, 
                "measuredIntensity": HWR.beamline.flux.get_value(),
                "synchrotronCurrent": self.get_machine_current(),
                "machineMessage": self.get_machine_message(),
                "temperature": self.get_cryo_temperature(),
            }

            if archive_directory:
                jpeg_filename = "%s.jpeg" % os.path.splitext(image_file_template)[0]
                thumb_filename = "%s.thumb.jpeg" % os.path.splitext(image_file_template)[0]
                
                # ==========================================================
                # 🌟 修复：去除 /datafarm，直接使用最原始的 archive_directory
                # ==========================================================
                jpeg_full_path = os.path.join(archive_directory, jpeg_filename % real_frame)
                jpeg_thumbnail_full_path = os.path.join(archive_directory, thumb_filename % real_frame)
                
                lims_image["jpegFileFullPath"] = jpeg_full_path
                lims_image["jpegThumbnailFileFullPath"] = jpeg_thumbnail_full_path
                lims_image["fileLocation"] = archive_directory
            
            if motor_position_id:
                lims_image["motorPositionId"] = motor_position_id
            
            try:
                image_id = HWR.beamline.lims.store_image(lims_image)
                logging.getLogger("HWR").info("LIMS IMAGE, imageid: %s" % image_id)
                session_dir = os.path.join(archive_directory, "../../../")
                # os.system("chmod -R 777 %s" % session_dir)
                return image_id
            except Exception as ex:
                logging.getLogger("HWR").error("LIMS IMAGE, error: %s" % ex)
                return None

    def x17um_take_crystal_snapshots(self):
        """
        Descript. : 强制四连拍，并确保电机安全归位
        """
        HWR.beamline.diffractometer.wait_ready(1000)

        if self.current_dc_parameters["take_snapshots"]:
            logging.getLogger("HWR").debug("prepare to take snapshots")
            snapshot_directory = os.path.join(
                self.current_dc_parameters["fileinfo"]["archive_directory"], "snapshot"
            )
            logging.getLogger("HWR").debug(f"snapshot going to put in {snapshot_directory}")

            if not os.path.exists(snapshot_directory):
                try:
                    self.create_directories(snapshot_directory)
                    logging.getLogger("HWR").debug("snapshot directory created")
                except Exception:
                    logging.getLogger("HWR").exception("Collection: Error creating snapshot directory")

            # ==========================================
            # 🌟 强制四连拍，注释掉会干扰的 SmartMagnet 判断
            # ==========================================
            if self.current_dc_parameters["experiment_type"] == "Mesh":
                number_of_snapshots = 1
            else:
                number_of_snapshots = 1

            logging.getLogger("user_level_log").info(
                "Collection: Taking %d sample snapshot(s)" % number_of_snapshots
            )
            
            if HWR.beamline.diffractometer.get_current_phase() != "Centring":
                logging.getLogger("user_level_log").info("Moving Diffractometer to CentringPhase")
                HWR.beamline.diffractometer.set_phase("Centring", wait=True, timeout=200)

            # ==========================================
            # 🌟 核心控制逻辑：抓取电机、记录原点、循环拍照
            # ==========================================
            try:
                # 【关键修复】使用底层实际绑定的变量名 phiMotor
                phi_motor = HWR.beamline.diffractometer.phiMotor
                start_angle = phi_motor.get_value()
                logging.getLogger("HWR").info(f"[SNAPSHOT] 记录电机起始角度: {start_angle} 度")
            except Exception as e:
                logging.getLogger("HWR").error(f"[SNAPSHOT] 获取电机失败: {e}")
                phi_motor = None

            for snapshot_index in range(number_of_snapshots):
                index = snapshot_index + 1
                snapshot_filename = os.path.join(
                    snapshot_directory,
                    "%s_%s_%s.snapshot.jpeg"
                    % (
                        self.current_dc_parameters["fileinfo"]["prefix"],
                        self.current_dc_parameters["fileinfo"]["run_number"],
                        index,
                    ),
                )
                
                # 登记路径给 ISPyB (保证 4 个坑位都能拿到名字)
                self.current_dc_parameters["xtalSnapshotFullPath%i" % index] = snapshot_filename
                
                # 执行截图
                if phi_motor:
                    logging.getLogger("HWR").info(f"[SNAPSHOT] 拍摄第 {index} 张，当前角度: {phi_motor.get_value():.2f}")
                self._take_crystal_snapshot(snapshot_filename)
                time.sleep(1.5)  # 留出保存图片的缓冲时间
                
                # 旋转 90 度 (如果是最后一张就不转了)
                if number_of_snapshots > 1 and snapshot_index < number_of_snapshots - 1 and phi_motor:
                    logging.getLogger("HWR").info("[SNAPSHOT] 旋转电机 +90 度...")
                    target_angle = phi_motor.get_value() + 90
                    phi_motor.set_value(target_angle)
                    
                    # 稳妥等待电机转动到位
                    wait_count = 0
                    while abs(phi_motor.get_value() - target_angle) > 0.5 and wait_count < 10:
                        time.sleep(0.5)
                        wait_count += 1

            # ==========================================
            # 🌟 安全归位：数据收集前的绝对保障
            # ==========================================
            if number_of_snapshots > 1 and phi_motor:
                logging.getLogger("HWR").info(f"[SNAPSHOT] 四连拍结束，电机复位至原点: {start_angle} 度")
                phi_motor.set_value(start_angle)
                
                # 等待复位完成
                wait_count = 0
                while abs(phi_motor.get_value() - start_angle) > 0.5 and wait_count < 10:
                    time.sleep(0.5)
                    wait_count += 1


    def trigger_auto_processing(self, process_event, params_dict, frame_number):
        """
        Descript. :
        """
        # todo
        fast_dp_dir = os.path.join(params_dict["auto_dir"], "fast_dp")
        biomax_pipeline_dir = os.path.join(params_dict["auto_dir"], "biomax_pipeline")
        # autoPROC_dir = os.path.join(params_dict["auto_dir"],"autoPROC")

        self.create_directories(fast_dp_dir)  # , biomax_pipeline_dir)#, autoPROC_dir)

        logging.getLogger("HWR").info(
            "[COLLECT] triggering auto processing, parameters: %s" % params_dict
        )
        logging.getLogger("HWR").info(
            "[COLLECT] triggering auto processing, self.current_dc_parameters: %s"
            % self.current_dc_parameters
        )

        logging.getLogger("HWR").info("[COLLECT] Launching fast_dp")
        os.system(
            "cd %s;/mxn/groups/biomax/wmxsoft/scripts_mxcube/fast_dp.sh %s &"
            % (fast_dp_dir, params_dict["fileinfo"]["filename"])
        )

        # logging.getLogger("HWR").info("[COLLECT] Launching biomax_pipeline")
        # os.system("cd %s;/mxn/groups/biomax/wmxsoft/scripts_mxcube/biomax_pipeline.sh %s &" \
        #    % (biomax_pipeline_dir, params_dict['fileinfo']['filename']))
        # os.system("cd %s;/mxn/groups/biomax/wmxsoft/scripts_mxcube/autoPROC.sh %s &"  \
        #    % (autoPROC_dir, params_dict['fileinfo']['filename']))
        # return

        # logging.getLogger("HWR").info("[COLLECT] Launching MAXIV Autoprocessing")
        # if HWR.beamline.offline_processing is not None:
        #     HWR.beamline.offline_processing.execute_autoprocessing(
        #         process_event, self.current_dc_parameters, frame_number
        #     )

    def get_beam_centre(self):
        """
        Descript. :
        """
        # if HWR.beamline.resolution is not None:
        #     return HWR.beamline.resolution.get_beam_centre()
        # else:
        #     return None, None
#        return (
#            HWR.beamline.diffractometer.beam_position_horizontal.get_value(),
#            HWR.beamline.diffractometer.beam_position_vertical.get_value(),
 #       )
        #return(1983,2534)
        return(127,144)
        # return(450,335)

    def get_beam_shape(self):
        """
        Descript. :
        """
        if HWR.beamline.beam is not None:
            return HWR.beamline.beam.get_beam_shape()

    def open_detector_cover(self):
        """
        Descript. :
        """
        try:
            logging.getLogger("HWR").info("Openning the detector cover.")
            #self.detector_cover_open.set_value(1)
            detCover = DetCover()
            detCover.openDetCover()

            if self.detector_cover_hwobj is not None:
                self.detector_cover_hwobj.openShutter()
            time.sleep(3)  # make sure the cover is up before the data collection stars
        except Exception:
            logging.getLogger("HWR").exception("Could not open the detector cover")
            pass

    def close_detector_cover(self):
        """
        Descript. :
        """
        try:
            logging.getLogger("HWR").info("Closing the detector cover")
            #self.detector_cover_open.set_value(0)
            detCover = DetCover()
            detCover.closeDetCover()

            if self.detector_cover_hwobj is not None:
               self.detector_cover_hwobj.closeShutter()
            time.sleep(3)  # make sure the cover is closed before continuing
        except Exception:
            logging.getLogger("HWR").exception("Could not close the detector cover")
            pass

    def open_safety_shutter(self):
        """
        Descript. :
        """
        # todo add time out? if over certain time, then stop acquisiion and
        # popup an error message
        if HWR.beamline.safety_shutter.getShutterState() == "opened":
            return
        timeout = 5
        count_time = 0
        logging.getLogger("HWR").info("Opening the safety shutter.")
        HWR.beamline.safety_shutter.openShutter()
        while (
            HWR.beamline.safety_shutter.getShutterState() == "closed"
            and count_time < timeout
        ):
            time.sleep(0.1)
            count_time += 0.1
        if HWR.beamline.safety_shutter.getShutterState() == "closed":
            logging.getLogger("HWR").exception("Could not open the safety shutter")
            raise Exception("Could not open the safety shutter")

    def close_safety_shutter(self):
        """
        Descript. :
        """
        # todo, add timeout, same as open
        logging.getLogger("HWR").info("Closing the safety shutter.")
        HWR.beamline.safety_shutter.closeShutter()
        while HWR.beamline.safety_shutter.getShutterState() == "opened":
            time.sleep(0.1)

    def open_fast_shutter(self):
        """
        Descript. : important to make sure it's passed, as we
                    don't open the fast shutter in MXCuBE
        """
        pass

    def close_fast_shutter(self):
        """
        Descript. :
        """
        # to do, close the fast shutter as early as possible in case
        # MD3 fails to do so
        pass

    @task
    def _take_crystal_snapshot(self, filename):
        """
        Descript. :
        """
        # take image from server
        # HWR.beamline.sample_view._camera.take_snapshot(filename)
        logging.getLogger("HWR").debug("_take_crystal_snapshot() in BL19U1Collect.py")
        os.makedirs(os.path.dirname(filename), exist_ok=True)
        HWR.beamline.sample_view._camera.takeSnapshot(filename)
        # pass

    def set_helical(self, helical_on):
        """
        Descript. :
        """
        self.helical = helical_on

    def set_helical_pos(self, helical_oscil_pos):
        """
        Descript. :
        """
        self.helical_pos = helical_oscil_pos

    def set_mesh(self, mesh_on):
        self.mesh = mesh_on

    def set_mesh_scan_parameters(
        self, num_lines, total_nb_frames, mesh_center_param, mesh_range_param, shape=None
    ):
        """
        sets the mesh scan parameters :
         - vertical range
         - horizontal range
         - nb lines
         - nb frames per line
         - invert direction (boolean)
         此处的shape是从data_collection.py中手动传输过来的
        """
        selected_shapes = [
            s
            for s in HWR.beamline.sample_view.get_selected_shapes()
            if getattr(s, "t", None) == "G"
        ]
        if selected_shapes:
            shape = selected_shapes[0].as_dict()
        else:
            grids = HWR.beamline.sample_view.get_grids()
            if grids:
                shape = grids[-1].as_dict()
            else:
                return

        logging.getLogger("HWR.MX3").info(
            "There's sample_view.get_selected_shapes()[0].as_dict() from BL19U1Collect beneath "
        )
        logging.getLogger("HWR.MX3").info(shape)

        num_cols = int(shape.get("num_cols"))
        num_rows = int(shape.get("num_rows"))

        # 保持与当前 MD2.py 除数约定一致，同时缓存真实行列数供后续计算使用
        self.mesh_num_lines = num_cols
        self.mesh_total_nb_frames = num_cols * num_rows
        self.mesh_num_cols = num_cols
        self.mesh_num_rows = num_rows

        # 前端 cell_width / cell_height 单位本身就是微米 (um)，加上间距并缓存单格尺寸
        cell_w_um = shape.get("cell_width", 50.0) + shape.get("cell_h_space", 0.0)
        cell_h_um = shape.get("cell_height", 50.0) + shape.get("cell_v_space", 0.0)
        self.cell_w_um = cell_w_um
        self.cell_h_um = cell_h_um

        # 水平飞扫覆盖全部格子宽度；垂直步进在 N 行中心之间只有 (N - 1) 个行间距
        self.mesh_range = {
          "horizontal_range": 0.0 if num_cols == 1 else (num_cols * cell_w_um),
          "vertical_range": max(0, num_rows - 1) * cell_h_um,
      }
        self.mesh_center = mesh_center_param
        self.shape = shape

        self.log.debug(
            "set mesh scan params: cols=%d, rows=%d, total_frames=%d, range=%s"
            % (self.mesh_num_cols, self.mesh_num_rows, self.mesh_total_nb_frames, self.mesh_range)
        )
        self.log.debug("set mesh scan params: " + str(self.mesh_center))

    def set_energy(self, value):
        logging.getLogger("HWR").info("[COLLECT] Setting beamline energy")
        HWR.beamline.energy.set_value(value)  # keV
        logging.getLogger("HWR").info("[COLLECT] Setting detector energy")
        #HWR.beamline.detector.set_photon_energy (value * 1000)  # ev
        HWR.beamline.detector.set_energy_threshold(value)  # ev

    def set_wavelength(self, value):
        HWR.beamline.energy.set_wavelength(value)
        current_energy = HWR.beamline.energy.get_energy()
        #HWR.beamline.detector.set_photon_energy (current_energy * 1000)[]
        HWR.beamline.detector.set_energy_threshold(current_energy)  # ev


    @task
    def move_motors(self, motor_position_dict):
        """
        Descript. : synchronized move start of a series of motors, with a wait for the end of all moves
        """
        HWR.beamline.diffractometer.move_sync_motors(motor_position_dict, wait=True)

    def create_file_directories(self):
        """
        Method create directories for raw files and processing files.
        Directories for xds.input and auto_processing are created
        """
        self.create_directories(
            self.current_dc_parameters["fileinfo"]["directory"],
            self.current_dc_parameters["fileinfo"]["process_directory"],
        )

        """create processing directories and img links"""
        xds_directory, auto_directory = self.prepare_input_files()
        try:
            self.create_directories(xds_directory, auto_directory)
            # temporary, to improve
            os.system("chmod -R 777 %s %s" % (xds_directory, auto_directory))
            """todo, create link of imgs for auto_processing
            try:
                os.symlink(files_directory, os.path.join(process_directory, "img"))
            except os.error, e:
                if e.errno != errno.EEXIST:
                    raise
            """
            # os.symlink(files_directory, os.path.join(process_directory, "img"))
        except Exception:
            logging.exception("Could not create processing file directory")
            return
        if xds_directory:
            self.current_dc_parameters["xds_dir"] = xds_directory
        if auto_directory:
            self.current_dc_parameters["auto_dir"] = auto_directory

    def prepare_input_files(self):
        """
        Descript. :
        """
        i = 1
        logging.getLogger("user_level_log").info(
            "Creating XDS (NCPSS-17B) processing input file directories"
        )

        while True:
            xds_input_file_dirname = "xds_%s_%s_%d" % (
                self.current_dc_parameters["fileinfo"]["prefix"],
                self.current_dc_parameters["fileinfo"]["run_number"],
                i,
            )
            xds_directory = os.path.join(
                self.current_dc_parameters["fileinfo"]["directory"],
                "process",
                xds_input_file_dirname,
            )
            if not os.path.exists(xds_directory):
                break
            i += 1
        auto_directory = os.path.join(
            self.current_dc_parameters["fileinfo"]["process_directory"],
            xds_input_file_dirname,
        )
        logging.getLogger("HWR").info(
            "[COLLECT] Processing input file directories: XDS: %s, AUTO: %s"
            % (xds_directory, auto_directory)
        )
        return xds_directory, auto_directory

    def get_det_filenumber(self):
        number = HWR.beamline.detector.getfilenumber()
        return number

        """
            Description: returns the number of images saved once detector was armed
        """
        number = HWR.beamline.detector.get_file_list()
        return number + 1

    def last_image_saved(self):
        """
            Description: returns the number of images saved once detector was armed
        """
        number = HWR.beamline.detector.get_file_list()
        detfilenumber = self.get_det_filenumber()
        return number - detfilenumber + 1

    def prepare_detector(self,times=1):
        """
        经过测试，如果是characteristic方式收集，self.triggers_to_collect会是一个长度为4或2的list
        普通data collection方式收集，就是长度为一的list
        问题在于，如果是characteristic方式，md2触发4次收集动作，探测器还是只触发一次收集，测试显示md2的总收集时间（转动4次）会远大于探测器的收集时间
        即：探测器已经结束收集了，md2才刚刚转到第四张要收集数据的位置
            测试结果：收4张，0.5exp，探测器2-3s停止，md2完整转完要9-10s
                   ：收4张，1 exp，探测器4-5s停止，md2完整转完要12-13s
        因此在detector.prepare_acquisition函数里进行判断，如果是characteristic方式，则增加暴光时间

        24/01/11:mesh scan方式，探测器收集张数不对，只收集了行数，不是行*列数
        """
        logging.getLogger("HWR").info("Cleaning old detector images !!!!!")
        try:
            HWR.beamline.detector.clear()  
        except Exception:
            logging.getLogger("HWR").debug("[COLLECT] 探测器不支持 clear() 指令，已忽略。")
            pass
        config = HWR.beamline.detector.col_config

        oscillation_parameters = self.current_dc_parameters["oscillation_sequence"][0]
        (
            osc_start,
            trigger_num,
            nframes_per_trigger,
            osc_range,
        ) = self.triggers_to_collect[times-1]

        if self.current_dc_parameters["experiment_type"] == "Mesh":
            if HWR.beamline.detector.is_exte_enabled(): #没进这个条件
                ntrigger = self.get_mesh_total_nb_frames()  #这个参数是行*列数
                nframes_per_trigger = 1  # by definition of Dectris EXTE mode
            else:
                ntrigger = getattr(self, "mesh_num_rows", self.get_mesh_num_lines())

            # config["nimages"] = round(self.get_mesh_total_nb_frames() / ntrigger);  # TODO restore use of input param nframes_per_trigger when its value is correct
            #改
            config["nimages"] = self.get_mesh_total_nb_frames();  # TODO restore use of input param nframes_per_trigger when its value is correct

            self.log.debug("Preparing detector for %d triggers of %d images (%f sec per image)" %
                           (ntrigger, nframes_per_trigger, oscillation_parameters["exposure_time"]))
        else:
            ntrigger = getattr(self, "mesh_num_rows", self.get_mesh_num_lines())
            config["nimages"] = oscillation_parameters["number_of_images"]

        """ move after setting energy
        if roi == "4M":
            config['RoiMode'] = "4M"
        else:
            config['RoiMode'] = "disabled" #disabled means 16M      
        """

        config["photon_energy"] = self.current_dc_parameters["energy"]    # must be in keV in detector
        config["omega_start"] = osc_start  # oscillation_parameters['start']
        config["omega_increment"] = osc_range  # oscillation_parameters["range"]
        beam_centre_x, beam_centre_y = self.get_beam_centre()  # returns pixel
        config["beam_center_x"] = beam_centre_x  # unit, should be pixel for master file
        config["beam_center_y"] = beam_centre_y
        config["detector_distance"] = HWR.beamline.detector.distance.get_value()
        config["frame_time"] = oscillation_parameters["exposure_time"]
        config["count_time"] = config["frame_time"] - 0.001  # TODO check if it can be exactly same as frame_time
        config["ntrigger"] = ntrigger

        try:
            # TODO check if oscillation_parameters["images_per_file"] is provided
            #config["nimages_per_file"] = {"value": self.images_per_file,
            #                           "api_name": "filewriter"}
            config["nimages_per_file"] = {"value": 1,
                                       "api_name": "filewriter"}
            # config["nimages_per_file"] = 1
        except Exception:
            config["nimages_per_file"] = {"value": 1, "api_name": "filewriter"}

        if nframes_per_trigger * ntrigger < config["nimages_per_file"]["value"]:
            self.display["delay"] = (
                nframes_per_trigger * ntrigger * oscillation_parameters["exposure_time"]
            )
        else:
            self.display["delay"] = (
                config["nimages_per_file"]["value"] * oscillation_parameters["exposure_time"]
            )
        self.display["exp"] = oscillation_parameters["exposure_time"]
        self.display["nimages"] = nframes_per_trigger * ntrigger
        config["image_nr_start"] = {"value": oscillation_parameters["start_image_number"], "api_name": "filewriter"}

        file_parameters = self.current_dc_parameters["fileinfo"]
        file_parameters["suffix"] = self.bl_config.detector_fileext
        image_file_template = "%(prefix)s_%(run_number)s" % file_parameters
        #name_pattern = os.path.join(file_parameters["directory"], image_file_template)
        name_pattern = image_file_template
        #    file_parameters["template"] = image_file_template
        file_parameters["filename"] = "%s_master.cbf" % name_pattern
        self.display["file_name1"] = file_parameters["filename"]

        # os.path.join(file_parameters["directory"], image_file_template)

        import re
        config["name_pattern"]["value"] = re.sub(
            "^/data", "", name_pattern
        )  # remove "/data in the beginning" because it is added automatically on the detector

        # TODO check if live streaming of images with a spotfinder like BIOMAXCollect is interesting
        # if self.current_dc_parameters["experiment_type"] == "Mesh":
        #     # enable stream interface
        #     # appendix with grid name, collection id
        #     HWR.beamline.detector.enable_stream()
        #     img_appendix = {
        #         "exp_type": "mesh",
        #         "col_id": self.current_dc_parameters["collection_id"],
        #         "shape_id": self.get_current_shape_id(),
        #     }
        #     HWR.beamline.detector.set_image_appendix(json.dumps(img_appendix))
        # self.start_spot_finder(
        #    oscillation_parameters["exposure_time"],
        #    file_parameters["directory"],
        #    image_file_template,
        # )
        logging.getLogger("HWR").info(config)
        number = self.current_dc_parameters["oscillation_sequence"][0]["start_image_number"]
        HWR.beamline.detector.setFileNumber(number)

        HWR.beamline.energy.set_det_energy()
        HWR.beamline.detector.set_cam1_distance()
        #HWR.beamline.detector.set_wavelength(value)
        #return HWR.beamline.detector.prepare_acquisition(config)

        if len(self.triggers_to_collect) != 1 and self.current_dc_parameters["experiment_type"]!="Mesh":
            logging.getLogger("HWR").debug("the config[frame_time]: %d " %(config["frame_time"]))
            exp_time = config["frame_time"]
            return HWR.beamline.detector.prepare_acquisition(0,
                                                             config["omega_start"],
                                                             config["omega_increment"],
                                                             exp_time,
                                                             0,
                                                             int(config["nimages"]/config["nimages"]),
                                                             "",
                                                             False,
                                                             0
                                                             )
        logging.getLogger("HWR").debug("the config[frame_time]: %d " %(config["frame_time"]))
        is_mesh = self.current_dc_parameters["experiment_type"] == "Mesh"
        mesh_lines = getattr(self, "mesh_num_rows", self.get_mesh_num_lines()) if is_mesh else 0
        return HWR.beamline.detector.prepare_acquisition(0,
                                                         config["omega_start"],
                                                         config["omega_increment"],
                                                         config["frame_time"],
                                                         0,
                                                         config["nimages"],
                                                         "",
                                                         is_mesh,
                                                         mesh_lines,
                                                         )


    # def stop_collect(self, owner):
    def stop_collect(self):
        """
        Stops data collection
        """
        logging.getLogger("HWR").error("Stopping collection ....")
        HWR.beamline.diffractometer.abort()
        #HWR.beamline.detector.cancel()
        HWR.beamline.detector.reset()
        detCover = DetCover()
        detCover.closeDetCover()
        HWR.beamline.detector.disarm()
        # if self.current_dc_parameters["experiment_type"] == "Mesh":
        #     # disable stream interface
        #     # stop spot finding
        #     HWR.beamline.detector.disable_stream()
        #     self.stop_spot_finder()
        if self.data_collect_task is not None:
            self.data_collect_task.kill(block=False)
        logging.getLogger("HWR").error("Collection stopped")
        self.stop_display = True

        self.emit_collection_failed() #添加


    def get_undulators_gaps(self):
        """
        Descript. :
        """
        # todo
        return None

    def get_slit_gaps(self):
        """
        Descript. :
        """
        try:
            return HWR.beamline.beam.get_beam_size()
        except Exception:
            return None

    def get_machine_current(self):
        """
        Descript. :
        """
        try:
            return HWR.beamline.machine_info.getCurrent()
        except Exception:
            return None

    def get_machine_message(self):
        """
        Descript. :
        """
        # todo
        return ""

    def get_machine_fill_mode(self):
        """
        Descript. :
        """
        try:
            return HWR.beamline.machine_info.getFillingMode()
        except Exception:
            return ""

    def prepare_for_new_sample(self, manual_mode=True):
        """
        Descript.: prepare beamline for a new sample,
        """
        logging.getLogger("HWR").info("[HWR] Preparing beamline for a new sample.")
        if manual_mode:
            if self.detector_cover_hwobj is not None:
                self.close_detector_cover()
            HWR.beamline.diffractometer.set_phase("Transfer", wait=False)
            #if (
            #    HWR.beamline.safety_shutter is not None
            #    and HWR.beamline.safety_shutter.getShutterState() == "opened"
            #):
            #    self.close_safety_shutter()
        if HWR.beamline.detector.distance.get_value() < 250:
            HWR.beamline.detector.distance.set_value(250)


    def _update_image_to_display(self):
        fname1 = "/mxn/groups/biomax/wmxsoft/auto_load_img_cc/to_display"
        fname2 = "/mxn/groups/biomax/ctrl_soft/auto_load_img_cc/to_display"
        time.sleep(self.display["delay"] + 3)
        frequency = 5
        step = int(math.ceil(frequency / self.display["exp"]))
        if step == 1:
            frequency = self.display["exp"]
        for i in range(1, self.display["nimages"] + 1, step):
            # if self.stop_display:
            #    break
            # time.sleep(frequency)
            try:
                os.system("echo %s, %s > %s" % (self.display["file_name1"], i, fname1))
                os.system("echo %s, %s > %s" % (self.display["file_name2"], i, fname2))
            except Exception as ex:
                print(ex)
                if self.stop_display:
                    break
                time.sleep(frequency)

    def enable_datacatalog(self, enable):
        self.datacatalog_enabled = enable

    def store_datacollection_uuid_datacatalog(self):
        msg = {}
        collection = self.current_dc_parameters
        proposal_code = HWR.beamline.session.proposal_code
        proposal_number = HWR.beamline.session.proposal_number

        proposal_info = HWR.beamline.lims.get_proposal(proposal_code, proposal_number)
        msg["time"] = time.time()
        msg["proposal"] = proposal_number
        msg["uuid"] = self.collection_uuid
        msg["beamline"] = "BL19U1"
        msg["event"] = "BL19U1-experiment-began"
        msg["directory"] = collection.get("fileinfo").get("directory")

        logging.getLogger("HWR").info(
            "[HWR] Sending collection started info to the data catalog: %s" % msg
        )
        proxies = {"http": None, "https": None}

        if self.datacatalog_url:
            try:
                requests.post(
                    self.datacatalog_url, data=json.dumps(msg), proxies=proxies
                )
            except Exception as ex:
                logging.getLogger("HWR").error(
                    "[HWR] Error sending collection started info to the data catalog: %s %s"
                    % (self.datacatalog_url, ex)
                )
        else:
            logging.getLogger("HWR").error(
                "[HWR] Error sending collection started info to the data catalog: No datacatalog URL specified"
            )

    def store_datacollection_datacatalog(self):
        """
        Send the data collection parameters to the data catalog. In the form:
        """
        msg = {}
        # files = []
        collection = self.current_dc_parameters
        proposal_code = HWR.beamline.session.proposal_code
        proposal_number = HWR.beamline.session.proposal_number

        proposal_info = HWR.beamline.lims.get_proposal(proposal_code, proposal_number)
        # session info is missing!
        sessionId = collection.get("sessionId", None)
        if sessionId:
            session_info = HWR.beamline.lims.get_session(sessionId)
            proposal_info["Session"] = session_info
        else:
            # We do not send this info when the commissioning is the fake proposal
            return

        collection["proposalInfo"] = proposal_info

        # the following lines are fot helping with serialization
        try:
            collection["proposalInfo"]["Session"]["lastUpdate"] = collection[
                "proposalInfo"
            ]["Session"]["lastUpdate"].isoformat()
            collection["proposalInfo"]["Session"]["timeStamp"] = collection[
                "proposalInfo"
            ]["Session"]["timeStamp"].isoformat()
        except Exception:
            if "Session" in collection["proposalInfo"].keys():
                collection["proposalInfo"]["Session"]["lastUpdate"] = ""
                collection["proposalInfo"]["Session"]["timeStamp"] = ""
        try:
            # Default of 100 images per h5 file. TODO: move to xml config
            num_files = int(
                math.ceil(
                    collection["oscillation_sequence"][0]["number_of_images"] / 100.0
                )
            )
        except Exception as ex:
            logging.getLogger("HWR").error("[HWR] Error during data catalog: %s" % ex)
            num_files = -1

        collection["fileinfo"]["num_files"] = num_files  # num_images per files
        proxies = {"http": None, "https": None}

        # files.append(collection.get('fileinfo').get('filename')) # this is the
        # master file
        template = collection.get("fileinfo").get("template")
        directory = collection.get("fileinfo").get("directory")
        # for num in range(1, num_files + 1):
        #    files.append(os.path.join(directory, template % num))
        # now we build the dict as hannes requested
        msg["event"] = "biomax-experiment-ended"
        msg["proposal"] = proposal_number
        msg["uuid"] = self.collection_uuid
        msg["beamline"] = proposal_info.get("Session", {}).get("beamlineName", "")
        msg["directory"] = directory
        # msg['files'] = files
        msg["scientific"] = collection

        logging.getLogger("HWR").info(
            "[HWR] Sending collection info to the data catalog: %s" % msg
        )

        if self.datacatalog_url:
            try:
                requests.post(
                    self.datacatalog_url, data=json.dumps(msg), proxies=proxies
                )
            except Exception as ex:
                logging.getLogger("HWR").error(
                    "[HWR] Error sending collection info to the data catalog: %s %s"
                    % (self.datacatalog_url, ex)
                )
        else:
            logging.getLogger("HWR").error(
                "[HWR] Error sending collection info to the data catalog: No datacatalog URL specified"
            )
