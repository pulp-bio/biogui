# Copyright University of Bologna - ETH Zurich 2026
# Licensed under Apache v2.0 see LICENSE for details.
#
# SPDX-License-Identifier: Apache-2.0

"""
Standalone Sense-Trigger interface for BioGAP-Ultra (nRF5340,
sensors/sense_trigger/sense_trigger_appl.c): external sync I/O, e.g. with an
OptiTrack eSync2.

- SENSE input (P0.17): each selected edge of the external sync signal is
  timestamped in the firmware ISR with the same µs clock as the EMG/US/IMU
  packet timestamps -> align the external recording offline.
- TRIGGER output (P0.18): optional trigger-based recording, driven by the
  trigger byte appended to START/STOP (see sense_trigger_config_widget.py).

Packet layout (211 bytes, SENSE_PCKT_SIZE -- same as ExG/WULPUS chunks):
  [0]       0x58  header
  [1:3]     packet counter (uint16 LE)
  [3]       number of valid events N (0..40)
  [4:204]   40 event slots x 5 bytes, first N valid:
              timestamp µs (uint32 LE), pin level after the edge (uint8)
  [204:210] reserved, zero
  [210]     0x59  trailer

A packet is sent when full, after 100 ms without filling, and on stop, so
each packet carries a variable number of events: decodeFn returns N rows.

Command payloads (1-based bytes, never 0x00):
  START_SENSE_STREAMING: [57, edge, (trigger)]
  STOP_SENSE_STREAMING:  [58, (trigger)]
"""

from __future__ import annotations

import numpy as np

from biogui.platforms.biogapultra.biogapultra_sense_trigger.sense_trigger_config_widget import (
    DEFAULT_CONFIG,
    SenseTriggerConfig,
    SenseTriggerConfigWidget,
    makeConfigureFn,
)
from biogui.platforms.biogapultra.connectivity_commands import (
    START_SENSE_STREAMING,
    STOP_SENSE_STREAMING,
)
from biogui.utils import InterfaceModule, PlatformConfig

SENSE_PKT_HEADER = 0x58
SENSE_PKT_TRAILER = 0x59

_EVT_SIZE = 5            # uint32 timestamp + uint8 level
_EVTS_PER_PKT = 40
_COUNT_OFF = 3
_EVT_OFF = 4
_RESERVED = 6            # zero padding before the trailer (SENSE_PCKT_RESERVED)

NOMINAL_FS = 120.0
"""Nominal event rate (Hz) for plotting only, e.g. OptiTrack at 120 FPS.
Events are irregular: use sense_ts for timing, never sample index / fs."""

packetSize: int = _EVT_OFF + _EVTS_PER_PKT * _EVT_SIZE + _RESERVED + 1
"""Number of bytes in each packet (SENSE_PCKT_SIZE = 211)."""

headerByte: int = SENSE_PKT_HEADER
"""Expected first byte of each packet -- used by the serial/TCP data sources
to detect and resync from a misaligned stream."""

tailerByte: int = SENSE_PKT_TRAILER
"""Expected last byte of each packet -- see headerByte."""

_EVT_DTYPE = np.dtype([("ts", "<u4"), ("level", "u1")])


def buildStartCmd(config: SenseTriggerConfig) -> bytes:
    """START_SENSE_STREAMING command for ``config`` (also used by combined interfaces)."""
    cmd = bytes([START_SENSE_STREAMING, config.edge])
    if config.triggerEnabled:
        cmd += bytes([config.triggerActiveLevel])
    return cmd


def buildStopCmd(config: SenseTriggerConfig) -> bytes:
    """STOP_SENSE_STREAMING command for ``config`` (also used by combined interfaces)."""
    cmd = bytes([STOP_SENSE_STREAMING])
    if config.triggerEnabled:
        cmd += bytes([config.triggerIdleLevel])
    return cmd


def _buildStartSeq(config: SenseTriggerConfig) -> list[bytes | float]:
    return [buildStartCmd(config)]


def _buildStopSeq(config: SenseTriggerConfig) -> list[bytes | float]:
    return [buildStopCmd(config)]


def buildSenseSigInfo(config: SenseTriggerConfig, counterName: str = "counter") -> dict:
    """
    Sense signal definitions (also used by combined interfaces).

    - sense_ts extras store ``config`` for makeConfigureFn()
    - ``counterName``: combined interfaces use "sense_counter" to avoid
      clashing with other sensors' counters
    """
    return {
        # Edge timestamps (µs, same clock as EMG/US/IMU packet timestamps).
        "sense_ts": {
            "fs": NOMINAL_FS,
            "nCh": 1,
            "extras": {"type": "time-series", "plotByDefault": False, **config.toExtras()},
        },
        # Pin level after each edge (constant 1/0 for rising/falling only).
        "sense_level": {"fs": NOMINAL_FS, "nCh": 1, "extras": {"type": "time-series"}},
        # Packet counter, one value per packet: gaps = lost packets.
        counterName: {
            "fs": NOMINAL_FS / _EVTS_PER_PKT,
            "nCh": 1,
            "extras": {"type": "time-series", "plotByDefault": False},
        },
    }


def _buildSigInfo(config: SenseTriggerConfig) -> dict:
    return buildSenseSigInfo(config)


def _buildModule(config: SenseTriggerConfig) -> InterfaceModule:
    return InterfaceModule(
        packetSize=packetSize,
        startSeq=_buildStartSeq(config),
        stopSeq=_buildStopSeq(config),
        sigInfo=_buildSigInfo(config),
        decodeFn=decodeFn,
        platformConfig=platformConfig,
        headerByte=headerByte,
        tailerByte=tailerByte,
    )


def decodeSensePacket(data: bytes, counterName: str = "counter") -> dict[str, np.ndarray]:
    """Decode one sense packet into its N valid events (also used by combined interfaces)."""
    nEvt = min(data[_COUNT_OFF], _EVTS_PER_PKT)
    evts = np.frombuffer(data, dtype=_EVT_DTYPE, count=nEvt, offset=_EVT_OFF)
    counter = int.from_bytes(data[1:3], "little")

    return {
        "sense_ts": evts["ts"].astype(np.uint32).reshape(-1, 1),
        "sense_level": evts["level"].astype(np.uint8).reshape(-1, 1),
        counterName: np.array([[counter]], dtype=np.uint16),
    }


def decodeFn(data: bytes) -> dict[str, np.ndarray]:
    """Decode one sense packet into its N valid events."""
    return decodeSensePacket(data)


platformConfig = PlatformConfig(
    id="sense_trigger",
    configureInterfaceModule=makeConfigureFn("Sense-Trigger Configuration", _buildModule),
    configWidgetClass=SenseTriggerConfigWidget,
)
"""Opens the Sense-Trigger settings dialog before acquisition, and from the
source's inline configure action."""

startSeq: list[bytes | float] = _buildStartSeq(DEFAULT_CONFIG)
"""Start sense streaming (default: rising edge, no trigger)."""

stopSeq: list[bytes | float] = _buildStopSeq(DEFAULT_CONFIG)
"""Stop sense streaming."""

sigInfo: dict = _buildSigInfo(DEFAULT_CONFIG)
"""Signal definitions: event timestamps, event levels and packet counter."""

# Data-source dialog: interface auto-selected from these (no file-name parsing).
# - modalities: sensing ticks this interface streams
# - medium: "ble" (BLE dongle / SD) or "wifi" (TCP, `_full` framing)
modalities: set[str] = {"sense"}
medium: str = "ble"
