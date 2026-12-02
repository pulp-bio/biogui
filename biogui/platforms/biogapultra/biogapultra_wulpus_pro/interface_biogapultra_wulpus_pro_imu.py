# Copyright University of Bologna - ETH Zurich 2026
# Licensed under Apache v2.0 see LICENSE for details.
#
# SPDX-License-Identifier: Apache-2.0

"""
Combined WULPUS PRO + IMU interface for BioGAP (nRF5340), no EMG.

- WULPUS: same decoding as
  biogapultra_exg_wulpus_pro/interface_biogapultra_emg_wulpus_pro_imu.py
- IMU (LSM6DSV16BX, 480 Hz nominal): signals acc [mg] / gyro [dps] /
  imu_counter / imu_timestamp, same decoding as
  biogapultra_imu/interface_biogapultra_imu.py

Packets, framed by header byte (packetSize = list of (header, size)):
- 0x10..0x13    211 B  WULPUS chunks (4 per frame)
- 0x56          236 B  IMU (19 samples)

Command order:
- start: WULPUS sequence -> START_IMU_STREAMING [33]
- stop:  WULPUS stop -> STOP_IMU_STREAMING [34]
- no sync barrier between US and IMU (53/54 always start EMG too); align
  offline on wulpus_timestamp / imu_timestamp (same board µs clock)

The gear-icon dialog shows the WULPUS PRO settings.
"""

import copy
import logging
import types

import numpy as np
from PySide6.QtWidgets import QWidget

from biogui.platforms.biogapultra.connectivity_commands import (
    START_IMU_STREAMING,
    START_WULPUS_STREAMING,
    STOP_IMU_STREAMING,
    STOP_WULPUS_STREAMING,
)
from biogui.platforms.biogapultra.shared_config_dialog import openDialogShell
from biogui.platforms.wulpus_pro.defaults import create_default_biceps_wulpus_uss_config
from biogui.platforms.wulpus_pro.protocol import (
    NUM_IMU_SAMPLES,
    WulpusUssConfig,
    get_num_us_samples_from_config,
    is_accelerometer_enabled_from_config,
)
from biogui.platforms.wulpus_pro.runtime import (
    get_rx_channel_for_config,
    get_standard_signal_definitions_for_mode,
)
from biogui.platforms.wulpus_pro.wulpus_pro_config_widget import WulpusConfigWidget
from biogui.utils import InterfaceModule, PlatformConfig

logger = logging.getLogger(__name__)

# ── WULPUS configuration ───────────────────────────────────────────────────
wulpus_config = create_default_biceps_wulpus_uss_config()

# ── BLE framing constants ──────────────────────────────────────────────────
_BLE_PACKET_SIZE    = 211
_BLE_WULPUS_HEADERS = (0x10, 0x11, 0x12, 0x13)
_WULPUS_SPI_BYTES   = 201  # SPI payload bytes per chunk; starts at byte 7
_WULPUS_SPI_OFF      = 7    # SPI payload starts here in each chunk
_WULPUS_META_CNT_OFF = 1    # frame counter (uint16 LE)
_WULPUS_META_TS_OFF  = 3    # microsecond timestamp (uint32 LE)

# ── IMU (LSM6DSV16BX), same as biogapultra_imu/interface_biogapultra_imu.py ─
_IMU_HEADER      = 0x56
_IMU_PACKET_SIZE = 236
_IMU_FS          = 480.0    # Hz, nominal ODR (actual per chip: see FREQ_FINE in fw log)
_IMU_N_SAMPLES   = 19       # samples per packet
_IMU_DATA_OFF    = 7
_IMU_ACC_SCALE   = 0.244    # mg/LSB at ±8 g
_IMU_GYRO_SCALE  = 0.070    # dps/LSB at ±2000 dps

packetSize: list[tuple[int, int]] = [
    *[(h, _BLE_PACKET_SIZE) for h in _BLE_WULPUS_HEADERS],
    (_IMU_HEADER, _IMU_PACKET_SIZE),
]
"""Packet size per header byte: the serial source frames and resyncs on this
table (IMU packets are 236 B, WULPUS chunks 211 B)."""


def _build_sig_info(wulpus_cfg: WulpusUssConfig) -> tuple[dict, dict[int, str]]:
    """Build sigInfo + config_to_signal_name for the given WULPUS config.
    Shared by the module-level defaults and the reconfiguration dialog."""
    meas_period_s       = wulpus_cfg.meas_period / 1e6
    period_per_config_s = meas_period_s * wulpus_cfg.num_txrx_configs
    accel_enabled        = is_accelerometer_enabled_from_config(wulpus_cfg)
    num_us_samples       = get_num_us_samples_from_config(wulpus_cfg)
    us_fs                = num_us_samples / period_per_config_s
    adc_start_delay      = (wulpus_cfg.start_adcsampl - wulpus_cfg.start_ppg) * 1e-6

    sig_info: dict = {}
    config_to_signal_name: dict[int, str] = {}
    for cfg_id in range(wulpus_cfg.num_txrx_configs):
        rx_ch = get_rx_channel_for_config(wulpus_cfg, cfg_id)
        if rx_ch is None:
            continue
        sig_name = (
            "ultrasound" if wulpus_cfg.num_txrx_configs == 1
            else f"ultrasound_cfg{cfg_id}_rx{rx_ch}"
        )
        config_to_signal_name[cfg_id] = sig_name
        sig_info[sig_name] = {
            "fs": us_fs,
            "nCh": 1,
            "extras": {
                "type": "ultrasound",
                "config_id": cfg_id,
                "rx_channel": rx_ch,
                "num_samples": num_us_samples,
                "meas_period": wulpus_cfg.meas_period,
                "adc_sampling_freq": wulpus_cfg.sampling_freq,
                "adc_start_delay": adc_start_delay,
            },
        }

    if not sig_info:
        raise ValueError("No active RX configurations in WULPUS setup.")

    sig_info.update(get_standard_signal_definitions_for_mode(meas_period_s, accel_enabled))

    # Board IMU ("imu" is already taken by the WULPUS accelerometer signal)
    imu_packet_rate = _IMU_FS / _IMU_N_SAMPLES
    sig_info["acc"]           = {"fs": _IMU_FS, "nCh": 3, "extras": {"type": "time-series"}}
    sig_info["gyro"]          = {"fs": _IMU_FS, "nCh": 3, "extras": {"type": "time-series"}}
    sig_info["imu_counter"]   = {"fs": imu_packet_rate, "nCh": 1, "extras": {"type": "time-series", "plotByDefault": False}}
    sig_info["imu_timestamp"] = {"fs": imu_packet_rate, "nCh": 1, "extras": {"type": "time-series", "plotByDefault": False}}

    return sig_info, config_to_signal_name


def _build_start_seq(wulpus_cfg: WulpusUssConfig) -> list[bytes | float]:
    return [
        # WULPUS's own start sequence first, unmodified and uninterrupted
        bytes([START_WULPUS_STREAMING]),
        wulpus_cfg.get_restart_package(),    # MSP430 reset
        wulpus_cfg.get_conf_package(),       # MSP430 config + start
        bytes([START_IMU_STREAMING]),
    ]


def _build_stop_seq(wulpus_cfg: WulpusUssConfig) -> list[bytes | float]:
    return [
        bytes([STOP_WULPUS_STREAMING]),
        wulpus_cfg.get_restart_package(),
        bytes([STOP_IMU_STREAMING]),
    ]


sigInfo, config_to_signal_name = _build_sig_info(wulpus_config)
startSeq: list[bytes | float] = _build_start_seq(wulpus_config)
stopSeq: list[bytes | float] = _build_stop_seq(wulpus_config)

_wulpus_buf: list[bytes] = []


def decodeFn(data: bytes) -> dict[str, np.ndarray]:
    """Decode one packet (WULPUS chunk / IMU) from the combined stream."""
    global _wulpus_buf

    header = data[0]

    # Build empty result from current sigInfo so it stays correct after reconfiguration.
    result: dict[str, np.ndarray] = {}
    for _n in sigInfo:
        # Empty placeholders MUST share the dtype of the filled arrays below —
        # the file writer captures each signal's dtype from the first array it
        # sees (often an empty one), so a mismatch corrupts recordings.
        if _n in ("acquisition_number", "wulpus_counter", "imu_counter"):
            result[_n] = np.empty((0, 1), dtype=np.uint16)
        elif _n in ("wulpus_timestamp", "imu_timestamp"):
            result[_n] = np.empty((0, 1), dtype=np.uint32)
        elif _n == "tx_rx_id":
            result[_n] = np.empty((0, 1), dtype=np.uint8)
        elif _n == "imu":
            result[_n] = np.empty((0, 3), dtype=np.int16)
        elif _n in ("acc", "gyro"):
            result[_n] = np.empty((0, 3), dtype=np.float32)
        else:
            result[_n] = np.empty((0, 1), dtype=np.int16)

    if header == _IMU_HEADER:
        # 19 samples x [ax, ay, az, gx, gy, gz], int16 big-endian
        raw = (
            np.frombuffer(data, dtype=">i2", count=_IMU_N_SAMPLES * 6, offset=_IMU_DATA_OFF)
            .reshape(_IMU_N_SAMPLES, 6)
            .astype(np.float32)
        )
        result["acc"]           = raw[:, :3] * _IMU_ACC_SCALE
        result["gyro"]          = raw[:, 3:] * _IMU_GYRO_SCALE
        result["imu_counter"]   = np.array([[int.from_bytes(data[1:3], "little")]], dtype=np.uint16)
        result["imu_timestamp"] = np.array([[int.from_bytes(data[3:7], "little")]], dtype=np.uint32)
        return result

    if header == 0x10:
        if _wulpus_buf:
            logger.warning("WULPUS+IMU: 0x10 before previous frame completed — resyncing")
        _wulpus_buf = [bytes(data[_WULPUS_SPI_OFF:_WULPUS_SPI_OFF + _WULPUS_SPI_BYTES])]
        return result

    if _wulpus_buf and header == _BLE_WULPUS_HEADERS[len(_wulpus_buf)]:
        _wulpus_buf.append(bytes(data[_WULPUS_SPI_OFF:_WULPUS_SPI_OFF + _WULPUS_SPI_BYTES]))
    else:
        logger.warning("WULPUS+IMU: unexpected header 0x%02X — resyncing", header)
        _wulpus_buf = []
        return result

    if len(_wulpus_buf) < 4:
        return result

    payload = b"".join(_wulpus_buf)
    _wulpus_buf = []

    tx_rx_id = payload[1]
    acq_nr   = int.from_bytes(payload[2:4], "little")
    rf_arr   = np.frombuffer(payload[4:], dtype="<i2")
    # Per-frame metadata from the 4th chunk (`data`).
    wulpus_counter   = int.from_bytes(data[_WULPUS_META_CNT_OFF:_WULPUS_META_CNT_OFF + 2], "little")
    wulpus_timestamp = int.from_bytes(data[_WULPUS_META_TS_OFF:_WULPUS_META_TS_OFF + 4], "little")

    # Compute these from wulpus_config so they reflect any reconfiguration.
    _n_us = get_num_us_samples_from_config(wulpus_config)
    _acc  = is_accelerometer_enabled_from_config(wulpus_config)
    us_data  = rf_arr[:_n_us]
    imu_data = None
    if _acc:
        imu_data = rf_arr[_n_us: _n_us + NUM_IMU_SAMPLES]

    result["acquisition_number"] = np.array([[acq_nr]], dtype=np.uint16)
    result["tx_rx_id"]           = np.array([[tx_rx_id]], dtype=np.uint8)
    result["wulpus_counter"]     = np.array([[wulpus_counter]], dtype=np.uint16)
    result["wulpus_timestamp"]   = np.array([[wulpus_timestamp]], dtype=np.uint32)
    if _acc and imu_data is not None:
        result["imu"] = imu_data.reshape(1, 3)
    sig_name = config_to_signal_name.get(tx_rx_id)
    if sig_name is not None:
        result[sig_name] = us_data.reshape(-1, 1)

    return result


# ── WULPUS reconfiguration support ─────────────────────────────────────────

def _configure_module(
    parent: QWidget,
    interface_module: InterfaceModule,
) -> InterfaceModule | None:
    """Open the WULPUS PRO dialog and return an updated module."""
    decode_globals = getattr(interface_module.decodeFn, "__globals__", {})
    current_wulpus_config = decode_globals.get("wulpus_config")

    wulpus_widget = WulpusConfigWidget(parent)
    if isinstance(current_wulpus_config, WulpusUssConfig):
        wulpus_widget.load_config(copy.deepcopy(current_wulpus_config))
    # The shell's own Ok button drives acceptance.
    wulpus_widget.applyConfigButton.setVisible(False)

    configured: list[InterfaceModule | None] = [None]

    def _apply() -> None:
        new_cfg = wulpus_widget.get_current_config()
        new_sig, new_c2s = _build_sig_info(new_cfg)

        g = dict(interface_module.decodeFn.__globals__)
        g["wulpus_config"]         = new_cfg
        g["sigInfo"]               = new_sig
        g["config_to_signal_name"] = new_c2s
        new_decode = types.FunctionType(
            interface_module.decodeFn.__code__,
            g,
            interface_module.decodeFn.__name__,
            interface_module.decodeFn.__defaults__,
            interface_module.decodeFn.__closure__,
        )
        configured[0] = InterfaceModule(
            packetSize=interface_module.packetSize,
            startSeq=_build_start_seq(new_cfg),
            stopSeq=_build_stop_seq(new_cfg),
            sigInfo=new_sig,
            decodeFn=new_decode,
            platformConfig=interface_module.platformConfig,
        )

    if not openDialogShell(
        parent,
        [wulpus_widget],
        "WULPUS PRO + IMU Configuration",
        onAccept=_apply,
    ):
        return None
    return configured[0]


platformConfig = PlatformConfig(
    id="wulpus_imu",
    configureInterfaceModule=_configure_module,
    configWidgetClass=WulpusConfigWidget,
    hasInlineConfigAction=True,
    inlineActionIconName="preferences-system",
    inlineActionToolTip="Configure WULPUS PRO",
)

# Data-source dialog: interface auto-selected from these (no file-name parsing).
# - modalities: sensing ticks this interface streams
# - medium: "ble" (BLE dongle / SD) or "wifi" (TCP, `_full` framing)
modalities: set[str] = {"us", "imu"}
medium: str = "ble"
