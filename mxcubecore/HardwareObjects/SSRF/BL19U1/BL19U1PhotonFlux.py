# encoding: utf-8
#
#  Project: MXCuBE
#  https://github.com/mxcube.
#
#  This file is part of MXCuBE software.
#
#  MXCuBE is free software: you can redistribute it and/or modify
#  it under the terms of the GNU Lesser General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  MXCuBE is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU Lesser General Public License for more details.
#
#  You should have received a copy of the GNU General Lesser Public License
#  along with MXCuBE.  If not, see <http://www.gnu.org/licenses/>.

# encoding: utf-8
"""SSRF BL19U1 Photon Flux Hardware Object (Ion Chamber based)."""

import json
import logging
import math
from scipy.interpolate import interp1d

from mxcubecore import HardwareRepository as HWR
from mxcubecore.HardwareObjects.abstract.AbstractFlux import AbstractFlux

E_CHARGE = 1.602176634e-19  # 元电荷 (C)

# NIST SRD 126 干空气 (Air, Dry near sea level) 质量能量吸收系数 mu_en/rho (cm^2/g)，覆盖 5~20 keV
# 采用双对数线性插值，在无吸收边的 5~20 keV 区间精度优于 0.1%
_AIR_LOG_E_KEV = [math.log(e) for e in (5.0, 8.0, 10.0, 15.0, 20.0)]
_AIR_LOG_MU_EN_RHO = [math.log(m) for m in (39.31, 9.446, 4.742, 1.334, 0.5389)]
_AIR_LOG_INTERP = interp1d(
    _AIR_LOG_E_KEV, _AIR_LOG_MU_EN_RHO, kind="linear", fill_value="extrapolate"
)


class BL19U1PhotonFlux(AbstractFlux):
    """基于 I0 空气电离室 (ADC IC-500-50) 实时读数、当前能量与下游 MD2 光阑计算样品位光通量 (ph/s)"""

    def __init__(self, name):
        super().__init__(name)
        self.beam_flux_chan = None
        self._aperture = None
        self._last_voltage = None

        self.dark_offset = 0.030
        self.deadband = 0.015
        self.amplifier_gain = 1.0e6
        self.chamber_length_cm = 5.0
        self.w_gas_ev = 33.97
        self.gas_density = 0.001205
        self.calibration_scale = 1.0
        self.aperture_factors = {
            5: 0.002,
            20: 0.03,
            50: 0.17,
            100: 0.52,
            150: 0.80,
        }

    def init(self):
        super().init()

        # 1. 读取 XML 配置参数
        self.dark_offset = float(self.get_property("dark_offset") or 0.030)
        self.deadband = float(self.get_property("deadband") or 0.015)
        self.amplifier_gain = float(self.get_property("amplifier_gain") or 1.0e6)
        self.chamber_length_cm = float(self.get_property("chamber_length_cm") or 5.0)
        self.w_gas_ev = float(self.get_property("w_gas_ev") or 33.97)
        self.gas_density = float(self.get_property("gas_density_g_cm3") or 0.001205)
        self.calibration_scale = float(self.get_property("calibration_scale") or 1.0)

        ap_cfg = self.get_property("aperture_factors")
        if ap_cfg:
            try:
                parsed = json.loads(ap_cfg) if isinstance(ap_cfg, str) else ap_cfg
                self.aperture_factors = {int(k): float(v) for k, v in parsed.items()}
            except Exception as ex:
                logging.getLogger("HWR").warning(
                    f"[BL19U1PhotonFlux] 解析 aperture_factors 失败，使用默认值: {ex}"
                )

        # 2. 连接 EPICS 电离室通道 (19U:CARD1:I0:CURRENT.B)
        self.beam_flux_chan = self.get_channel_object("beamFlux")
        if self.beam_flux_chan is not None:
            self.beam_flux_chan.connectSignal("update", self._on_voltage_update)

        # 3. 关联光阑与能量变化信号，切换光阑或能量时立即刷新 Flux
        self._resolve_aperture()
        if self._aperture is not None:
            for sig in ("diameterIndexChanged", "valueChanged", "positionReached"):
                try:
                    self._aperture.connect(sig, self._on_beamline_param_changed)
                except Exception:
                    pass

        energy_ho = getattr(HWR.beamline, "energy", None)
        if energy_ho is not None:
            for sig in ("valueChanged", "energyChanged"):
                try:
                    energy_ho.connect(sig, self._on_beamline_param_changed)
                except Exception:
                    pass

        self.update_state(self.STATES.READY)
        self._refresh_flux()

    def _resolve_aperture(self):
        if self._aperture is None:
            self._aperture = (
                self.get_object_by_role("aperture")
                or getattr(getattr(HWR.beamline, "beam", None), "aperture", None)
                or getattr(
                    getattr(HWR.beamline, "diffractometer", None), "aperture", None
                )
            )
        return self._aperture

    def _get_energy_kev(self) -> float:
        try:
            egy = float(HWR.beamline.energy.get_value())
            if egy > 1000.0:  # 防御保护：若底层返回 eV 则转为 keV
                egy /= 1000.0
            if 3.0 <= egy <= 35.0:
                return egy
        except Exception:
            pass
        return 12.67  # 默认回退能量 (keV)

    def _get_aperture_factor(self) -> float:
        ap = self._resolve_aperture()
        if ap is None:
            return 1.0
        try:
            # 若光阑移出光路 (OFF / PARK)，无遮挡，透过系数为 1.0
            if hasattr(ap, "is_out") and ap.is_out():
                return 1.0

            idx = getattr(ap, "_current_diameter_index", None)
            sizes = getattr(ap, "_diameter_size_list", None)
            if idx is not None and sizes:
                d_um = int(sizes[int(idx)])
                return float(self.aperture_factors.get(d_um, 1.0))
        except Exception as ex:
            logging.getLogger("HWR").debug(f"[BL19U1PhotonFlux] 读取光阑系数异常: {ex}")
        return 1.0

    @staticmethod
    def _calc_air_mu_en_rho(energy_kev: float) -> float:
        log_val = float(_AIR_LOG_INTERP(math.log(energy_kev)))
        return math.exp(log_val)

    def calculate_flux(self, raw_voltage=None) -> float:
        if raw_voltage is None:
            raw_voltage = self._last_voltage
        if raw_voltage is None and self.beam_flux_chan is not None:
            try:
                raw_voltage = self.beam_flux_chan.get_value()
            except Exception:
                raw_voltage = None

        if raw_voltage is None:
            return 0.0

        net_voltage = float(raw_voltage) - self.dark_offset
        if net_voltage <= self.deadband:
            return 0.0

        # 1. 读数换算为电离电流 (A)
        i_ion = net_voltage / self.amplifier_gain

        # 2. 计算当前能量下干空气电离室吸收比例与光子通量
        energy_kev = self._get_energy_kev()
        mu_en = self._calc_air_mu_en_rho(energy_kev) * self.gas_density
        absorbed_fraction = 1.0 - math.exp(-mu_en * self.chamber_length_cm)
        if absorbed_fraction <= 0.0:
            return 0.0

        flux_ic = (i_ion * self.w_gas_ev) / (
            E_CHARGE * (energy_kev * 1000.0) * absorbed_fraction
        )

        # 3. 乘下游光阑透过系数与标定比例，务必返回原生 float 供 FluxAdapter Decimal() 转换
        flux_sample = (
            flux_ic * self._get_aperture_factor() * self.calibration_scale
        )
        return float(flux_sample)

    def _on_voltage_update(self, value=None):
        if value is not None:
            try:
                self._last_voltage = float(value)
            except (TypeError, ValueError):
                return
        self._refresh_flux()

    def _on_beamline_param_changed(self, *args, **kwargs):
        self._refresh_flux()

    def _refresh_flux(self):
        new_flux = self.calculate_flux(self._last_voltage)
        old_flux = self._nominal_value

        # 变化超过 0.2% 或归零/从零恢复时推送给前端，避免 ADC 微小底噪刷屏
        should_emit = (
            old_flux is None
            or (new_flux == 0.0 and old_flux != 0.0)
            or (new_flux != 0.0 and old_flux == 0.0)
            or (
                old_flux
                and abs(new_flux - old_flux) / max(abs(old_flux), 1.0) > 0.002
            )
        )
        if should_emit:
            self.update_value(new_flux)

    def get_value(self) -> float:
        """返回原生 Python float 类型的样品位光通量 (ph/s)"""
        flux = self.calculate_flux(self._last_voltage)
        self._nominal_value = flux
        return float(flux)