# Copyright University of Bologna - ETH Zurich 2026
# Licensed under Apache v2.0 see LICENSE for details.
#
# SPDX-License-Identifier: Apache-2.0

"""
Runtime communication medium for BioGAP-Ultra (SET_BOARD_CONFIG, opcode 52).

- Interface catalog: each interface_*.py declares module-level
  ``modalities`` / ``medium``; read here with ``ast`` (no import, no
  file-name parsing)
- Interface auto-selection from modality ticks + medium
- ``[52, medium, exg]`` command, prefixed to SD start sequences
- Dongle handshake (SD / WiFi only): send 52, wait for ``[0x34, result, active_medium]``
- BLE (default) sends no 52 at all: backward compatible with old fw (main),
  where 52 is not a command and reaches the WULPUS raw-config path.
  Exception: a board this BioGUI session moved off BLE gets ``[52, BLE]``
  when BLE is chosen again (see ``needs_ble_restore``)
- Medium / preview flag stored in sigInfo extras

Board config dict (``dataSourceConfig["boardConfig"]``):
  {"medium": int, "exg": int, "preview": bool, "sdNote": bool,
   "donglePort": str, "dongleBaud": int}
"""

from __future__ import annotations

import ast
import copy
import dataclasses
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from biogui.platforms.biogapultra.connectivity_commands import (
    BOARD_CONFIG_BUSY,
    BOARD_CONFIG_HW_MISSING,
    BOARD_CONFIG_NOT_COMPILED,
    BOARD_CONFIG_OK,
    EXG_EEG,
    EXG_EMG,
    EXG_NONE,
    MEDIUM_BLE,
    MEDIUM_SD,
    MEDIUM_SD_BLE,
    MEDIUM_SD_BLE_PREVIEW,
    MEDIUM_WIFI,
    SET_BOARD_CONFIG,
    SET_BOARD_CONFIG_REPLY,
)
from biogui.utils import InterfaceModule

PLATFORM_DIR = Path(__file__).resolve().parent
PLATFORM_NAME = "biogapultra"

# Ticks shown in the dialog, in this order (only those some interface declares)
MODALITY_LABELS: dict[str, str] = {
    "emg": "EMG",
    "eeg": "EEG",
    "us": "US",
    "imu": "IMU",
    "sense": "Sense",
    "mic": "Mic",
    "mmwave": "mmWave",
    "dummy": "Dummy",
}

MEDIUM_NAMES: dict[int, str] = {
    MEDIUM_BLE: "ble",
    MEDIUM_WIFI: "wifi",
    MEDIUM_SD: "sd",
    MEDIUM_SD_BLE: "sd_ble",
    MEDIUM_SD_BLE_PREVIEW: "sd_ble_preview",
}

# Delay after the 52 item in startSeq [s]
START_SEQ_DELAY_S = 0.1
# Reply wait: SD bring-up ~3-4 s
REPLY_TIMEOUT_S = 10.0
REPLY_LEN = 3


# ── Catalog / selection ────────────────────────────────────────────────────

@dataclass(frozen=True)
class InterfaceEntry:
    path: Path
    modalities: frozenset[str]
    medium: str  # "ble" | "wifi"


def _read_declarations(path: Path) -> tuple[set[str], str] | None:
    """Module-level ``modalities`` / ``medium`` literals, or None if missing."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None
    found: dict[str, object] = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            name, value = node.target.id, node.value
        elif (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            name, value = node.targets[0].id, node.value
        else:
            continue
        if name in ("modalities", "medium") and value is not None:
            try:
                found[name] = ast.literal_eval(value)
            except ValueError:
                pass
    mods, med = found.get("modalities"), found.get("medium")
    if not isinstance(mods, (set, frozenset)) or med not in ("ble", "wifi"):
        return None
    return {str(m) for m in mods}, str(med)


def load_catalog(root: Path = PLATFORM_DIR) -> list[InterfaceEntry]:
    """All biogapultra interfaces with valid declarations."""
    entries = []
    for path in sorted(root.rglob("interface_*.py")):
        decl = _read_declarations(path)
        if decl is not None:
            entries.append(InterfaceEntry(path, frozenset(decl[0]), decl[1]))
    return entries


def is_biogapultra_path(path: Path | str | None) -> bool:
    if not path:
        return False
    try:
        Path(path).resolve().relative_to(PLATFORM_DIR)
    except ValueError:
        return False
    return True


def interface_kind(medium: int) -> str:
    """Interface flavour per medium: BLE and SD -> "ble", WiFi -> "wifi"."""
    return "wifi" if medium == MEDIUM_WIFI else "ble"


def select_interface(
    catalog: list[InterfaceEntry], modalities: set[str], medium: int
) -> tuple[InterfaceEntry | None, str]:
    """Exact (modalities, medium kind) match. Returns (entry, error message)."""
    mods = set(modalities)
    if {"emg", "eeg"} <= mods:
        return None, "EMG and EEG cannot be used together."
    if not mods:
        return None, "Select at least one sensing modality."
    kind = interface_kind(medium)
    for entry in catalog:
        if entry.medium == kind and entry.modalities == mods:
            return entry, ""
    labels = " + ".join(MODALITY_LABELS.get(m, m) for m in MODALITY_LABELS if m in mods)
    via = "Wi-Fi" if kind == "wifi" else "BLE / SD"
    return None, f"Not possible: no interface for {labels} over {via}."


def find_entry(catalog: list[InterfaceEntry], path: Path | str | None) -> InterfaceEntry | None:
    if not path:
        return None
    p = Path(path).resolve()
    for entry in catalog:
        if entry.path.resolve() == p:
            return entry
    return None


def exg_for(modalities: set[str] | frozenset[str]) -> int:
    if "emg" in modalities:
        return EXG_EMG
    if "eeg" in modalities:
        return EXG_EEG
    return EXG_NONE


def medium_for(choice: str, preview: bool) -> int:
    """Dialog choice ("ble" | "wifi" | "sd") -> firmware medium value."""
    if choice == "wifi":
        return MEDIUM_WIFI
    if choice == "sd":
        return MEDIUM_SD_BLE_PREVIEW if preview else MEDIUM_SD
    return MEDIUM_BLE


def is_dongle_medium(medium: int) -> bool:
    """BLE-dongle data source (BLE, SD*), not WiFi/TCP."""
    return medium != MEDIUM_WIFI


def sends_board_config(medium: int) -> bool:
    """
    52 is sent only for non-BLE media (backward compatibility with old fw).

    - BLE: never sent (board boots on BLE). Old fw (main) has no 52: it falls
      into the WULPUS raw-config path (default:), and after any US session
      re-arms the MSP430 (HOST_LINK_RDY) -> must not see 52
    - SD / WiFi: need the new fw anyway -> handshake at OK
    - Switching back: see needs_ble_restore()
    """
    return medium != MEDIUM_BLE


# Dongle ports whose board this BioGUI session moved off BLE (52 answered OK).
# The firmware keeps the last medium until reboot, so BLE chosen afterwards
# needs [52, BLE]. Only these ports get it: a board that never left BLE, and
# old firmware (which never answers OK), still see no 52.
_ports_off_ble: set[str] = set()


def note_medium_set(port: str, medium: int) -> None:
    """Record a medium the board confirmed (0x34 OK) on this dongle port."""
    if medium == MEDIUM_BLE:
        _ports_off_ble.discard(port)
    else:
        _ports_off_ble.add(port)


def needs_ble_restore(port: str, medium: int) -> bool:
    """BLE chosen for a board this session moved to SD/WiFi: send [52, BLE] at OK."""
    return medium == MEDIUM_BLE and port in _ports_off_ble


def sends_board_config_in_start_seq(medium: int) -> bool:
    """52 as first startSeq item: SD media over the dongle (not BLE, not WiFi/TCP)."""
    return sends_board_config(medium) and is_dongle_medium(medium)


def is_sd_only(medium: int) -> bool:
    return medium == MEDIUM_SD


# ── Command / startSeq ─────────────────────────────────────────────────────

def board_config_cmd(medium: int, exg: int) -> bytes:
    return bytes([SET_BOARD_CONFIG, medium, exg])


def _is_board_config_cmd(item: object) -> bool:
    return (
        isinstance(item, (bytes, bytearray))
        and len(item) == 3
        and item[0] == SET_BOARD_CONFIG
    )


def strip_board_config(seq: list[bytes | float]) -> list[bytes | float]:
    """Drop a leading [52, m, e] item (+ its delay)."""
    seq = list(seq)
    if seq and _is_board_config_cmd(seq[0]):
        seq.pop(0)
        if seq and isinstance(seq[0], float):
            seq.pop(0)
    return seq


def with_board_config(seq: list[bytes | float], medium: int, exg: int) -> list[bytes | float]:
    """[52, medium, exg] + delay as first items (SD media only); stripped for BLE / WiFi."""
    seq = strip_board_config(seq)
    if not sends_board_config_in_start_seq(medium):
        return seq
    return [board_config_cmd(medium, exg), START_SEQ_DELAY_S, *seq]


def default_board_config(modalities: set[str] | frozenset[str] = frozenset()) -> dict:
    return {
        "medium": MEDIUM_BLE,
        "exg": exg_for(modalities),
        "preview": False,
        "sdNote": False,
        "donglePort": "",
        "dongleBaud": 115200,
    }


def apply_board_config(module: InterfaceModule, board_cfg: dict | None) -> InterfaceModule:
    """
    New InterfaceModule with:
    - startSeq: [52, medium, exg] + delay first (SD media only, never BLE)
    - startReply: (0x34, 3) so the serial worker drops the reply (only if 52 is sent)
    - sigInfo extras: biogap_medium / biogap_preview
    Idempotent. board_cfg None -> BLE default (old flows stay valid).
    """
    cfg = board_cfg or default_board_config()
    medium, exg = int(cfg["medium"]), int(cfg["exg"])
    sig_info = copy.deepcopy(module.sigInfo)
    for sig in sig_info.values():
        extras = sig.setdefault("extras", {"type": "time-series"})
        extras["biogap_medium"] = MEDIUM_NAMES.get(medium, str(medium))
        extras["biogap_preview"] = medium == MEDIUM_SD_BLE_PREVIEW
    return dataclasses.replace(
        module,
        startSeq=with_board_config(module.startSeq, medium, exg),
        sigInfo=sig_info,
        startReply=(SET_BOARD_CONFIG_REPLY, REPLY_LEN) if sends_board_config_in_start_seq(medium) else None,
    )


# ── Handshake ──────────────────────────────────────────────────────────────

class DonglePort(Protocol):
    def open(self) -> bool: ...
    def errorString(self) -> str: ...
    def write(self, data: bytes) -> None: ...
    def read(self, timeout_ms: int) -> bytes: ...
    def close(self) -> None: ...


@dataclass
class HandshakeResult:
    ok: bool
    result: int | None
    activeMedium: int | None
    message: str


def find_reply(buf: bytes) -> tuple[int, int] | None:
    """First plausible [0x34, result 1..4, medium 1..5] in buf."""
    for i in range(len(buf) - REPLY_LEN + 1):
        if (
            buf[i] == SET_BOARD_CONFIG_REPLY
            and 1 <= buf[i + 1] <= 4
            and buf[i + 2] in MEDIUM_NAMES
        ):
            return buf[i + 1], buf[i + 2]
    return None


def result_message(result: int, medium: int) -> str:
    if result == BOARD_CONFIG_BUSY:
        return "Board busy: a stream is running. Stop it and retry."
    if result == BOARD_CONFIG_HW_MISSING:
        if medium in (MEDIUM_SD, MEDIUM_SD_BLE, MEDIUM_SD_BLE_PREVIEW):
            return (
                "SD card missing or SD bring-up failed "
                "(or the Wi-Fi medium is active: SD and Wi-Fi share pins)."
            )
        if medium == MEDIUM_WIFI:
            return (
                "Wi-Fi shield missing or Wi-Fi bring-up failed "
                "(or an SD medium is active: SD and Wi-Fi share pins)."
            )
        return "Hardware missing or bring-up failed."
    if result == BOARD_CONFIG_NOT_COMPILED:
        return "This medium is not compiled into the board firmware."
    return f"Unknown SET_BOARD_CONFIG result {result}."


def run_handshake(
    port: DonglePort,
    medium: int,
    exg: int,
    timeout_s: float = REPLY_TIMEOUT_S,
    clock=time.monotonic,
) -> HandshakeResult:
    """Open, send [52, medium, exg], wait for the 0x34 reply, close."""
    if not port.open():
        return HandshakeResult(
            False, None, None, f"Cannot open the BLE dongle port:\n{port.errorString()}"
        )
    try:
        port.write(board_config_cmd(medium, exg))
        buf = b""
        deadline = clock() + timeout_s
        while True:
            remaining_ms = int((deadline - clock()) * 1000)
            if remaining_ms <= 0:
                break
            buf += port.read(min(remaining_ms, 200))
            reply = find_reply(buf)
            if reply is None:
                continue
            result, active = reply
            if result != BOARD_CONFIG_OK:
                return HandshakeResult(False, result, active, result_message(result, medium))
            if active != medium:
                return HandshakeResult(
                    False, result, active,
                    f"Board reports medium {MEDIUM_NAMES.get(active, active)}, "
                    f"requested {MEDIUM_NAMES.get(medium, medium)}.",
                )
            return HandshakeResult(True, result, active, "")
        return HandshakeResult(
            False, None, None,
            f"No reply from the board within {timeout_s:g} s "
            "(dongle not connected, board off, or firmware without SET_BOARD_CONFIG).",
        )
    finally:
        port.close()


class QtDonglePort:
    """DonglePort over QSerialPort (DTR/RTS on, input drained before the command)."""

    def __init__(self, portName: str, baudRate: int = 115200) -> None:
        from PySide6.QtSerialPort import QSerialPort

        self._port = QSerialPort()
        self._port.setPortName(portName)
        self._port.setBaudRate(baudRate)

    def open(self) -> bool:
        from sys import platform

        from PySide6.QtCore import QIODevice
        from PySide6.QtSerialPort import QSerialPort

        if not self._port.open(QIODevice.ReadWrite):  # type: ignore
            return False
        if platform == "win32":
            self._port.setDataTerminalReady(True)
            self._port.setRequestToSend(True)
        # Stale bytes (e.g. a late reply) must not be taken for the 0x34 reply
        self._port.clear(QSerialPort.Input)  # type: ignore
        self._port.readAll()
        return True

    def errorString(self) -> str:
        return self._port.errorString()

    def write(self, data: bytes) -> None:
        self._port.write(data)
        while self._port.bytesToWrite() > 0:
            if not self._port.waitForBytesWritten(500):
                break

    def read(self, timeout_ms: int) -> bytes:
        if self._port.bytesAvailable() == 0:
            self._port.waitForReadyRead(timeout_ms)
        return bytes(self._port.readAll().data())

    def close(self) -> None:
        if self._port.isOpen():
            self._port.close()
