# Copyright University of Bologna - ETH Zurich 2026
# Licensed under Apache v2.0 see LICENSE for details.
#
# SPDX-License-Identifier: Apache-2.0

"""
BioGAP-Ultra part of the data source dialog and session: communication medium.

- Dialog section: BLE (dongle), Wi-Fi or SD card (+ BLE preview), SD-only JSON note
- On OK: SET_BOARD_CONFIG (52) handshake over the dongle (SD / Wi-Fi only, see board_config)
- Interface module: [52, medium, exg] in startSeq, Wi-Fi end-of-config marker
- SD only: status message, optional JSON note with start/stop time and configuration

Options dict (``dataSourceConfig["platformOptions"]``): see board_config, plus
``"sdNotePath"`` (Path, SD only with the note ticked).
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import logging
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtSerialPort import QSerialPortInfo
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from biogui import data_sources
from biogui.platforms.biogapultra import board_config
from biogui.utils import DataSourceExtension, DataSourceSection, InterfaceModule

# End-of-configuration marker of the ESP Wi-Fi relay (GUI_CONFIG_END_MARKER in the
# firmware): sent alone after the start sequence, the relay then forwards everything
# it collected to the nRF as one control frame. Over BLE each command goes on its own.
_WIFI_CONFIG_END_MARKER = bytes([0xEE])

_MEDIA = (
    ("Serial port (BLE dongle)", "ble"),
    ("Wi-Fi", "wifi"),
    ("SD card", "sd"),
)


class BiogapDataSourceSection(DataSourceSection):
    """Medium choice for BioGAP-Ultra interfaces."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._catalog = board_config.load_catalog()
        self._entry: board_config.InterfaceEntry | None = None

        box = QGroupBox("BioGAP-Ultra", self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(box)
        form = QFormLayout(box)

        self.mediumComboBox = QComboBox(box)
        form.addRow("Medium:", self.mediumComboBox)
        self.previewCheckBox = QCheckBox(
            "BLE preview (SD gets everything, BLE a thinned preview)", box
        )
        form.addRow(self.previewCheckBox)
        self.sdNoteCheckBox = QCheckBox("Save JSON note (start/stop time + configuration)", box)
        form.addRow(self.sdNoteCheckBox)
        self.donglePortComboBox = QComboBox(box)
        form.addRow("BLE dongle port:", self.donglePortComboBox)
        self.statusLabel = QLabel(box)
        self.statusLabel.setWordWrap(True)
        form.addRow(self.statusLabel)
        self._form = form

        self.mediumComboBox.currentIndexChanged.connect(lambda _: self._update())
        self.previewCheckBox.toggled.connect(lambda _: self._update())

    def _choice(self) -> str:
        return self.mediumComboBox.currentData() or "ble"

    def _medium(self) -> int:
        return board_config.medium_for(self._choice(), self.previewCheckBox.isChecked())

    def setInterfacePath(self, interfacePath: Path) -> None:
        self._entry = board_config.find_entry(self._catalog, interfacePath)
        # Wi-Fi interfaces run over Wi-Fi only, the others over BLE or to the SD card.
        # Interfaces without declarations (older firmware) stay on BLE.
        if self._entry is None:
            choices: tuple[str, ...] = ("ble",)
        elif self._entry.medium == "wifi":
            choices = ("wifi",)
        else:
            choices = ("ble", "sd")
        current = self._choice()
        self.mediumComboBox.blockSignals(True)
        self.mediumComboBox.clear()
        for label, choice in _MEDIA:
            if choice in choices:
                self.mediumComboBox.addItem(label, choice)
        index = self.mediumComboBox.findData(current)
        self.mediumComboBox.setCurrentIndex(max(index, 0))
        self.mediumComboBox.blockSignals(False)
        self._update()

    def _update(self) -> None:
        """Option rows and status text for the current medium."""
        choice = self._choice()
        sdOnly = board_config.is_sd_only(self._medium())
        self._form.setRowVisible(self.previewCheckBox, choice == "sd")
        self._form.setRowVisible(self.sdNoteCheckBox, sdOnly)
        self._form.setRowVisible(self.donglePortComboBox, choice == "wifi")
        if choice == "wifi" and self.donglePortComboBox.count() == 0:
            self.donglePortComboBox.addItems(
                [p.portName() for p in QSerialPortInfo.availablePorts()]
            )

        if choice == "wifi":
            status = "Wi-Fi: SET_BOARD_CONFIG goes once over the BLE dongle at OK; start/stop over TCP."
        elif choice == "sd" and not sdOnly:
            status = "SD + BLE preview: full data on SD; a saved .bio holds the preview only."
        elif choice == "sd":
            status = "SD only: recording to SD. No stream data, no .bio file."
        else:
            status = "BLE: stream over the dongle."
        self.statusLabel.setText(status)
        self.changed.emit()

    def forcedDataSourceType(self) -> str | None:
        """BLE / SD -> Serial port (dongle); Wi-Fi -> TCP client (ESP SoftAP)."""
        if self._choice() == "wifi":
            return data_sources.DataSourceType.TCPCLIENT.value
        return data_sources.DataSourceType.SERIAL.value

    def fileSavingAllowed(self) -> bool:
        # SD only: no stream data, so no .bio file
        return not board_config.is_sd_only(self._medium())

    def prefill(self, dataSourceConfig: dict) -> None:
        options = dataSourceConfig.get("platformOptions") or board_config.default_board_config()
        medium = options["medium"]
        if medium == board_config.MEDIUM_WIFI:
            choice = "wifi"
        elif medium in (
            board_config.MEDIUM_SD,
            board_config.MEDIUM_SD_BLE,
            board_config.MEDIUM_SD_BLE_PREVIEW,
        ):
            choice = "sd"
        else:
            choice = "ble"
        self.mediumComboBox.setCurrentIndex(max(self.mediumComboBox.findData(choice), 0))
        self.previewCheckBox.setChecked(medium == board_config.MEDIUM_SD_BLE_PREVIEW)
        self.sdNoteCheckBox.setChecked(bool(options.get("sdNote", False)))
        if choice == "wifi" and options.get("donglePort"):
            self.donglePortComboBox.setCurrentText(options["donglePort"])

    def validate(self, dataSourceConfig: dict, outFilePath: Path) -> str:
        """
        - board config for the current choice
        - SD only: no .bio, optional JSON note path; SD + preview: .bio name marked "_preview"
        - [52, medium, exg] handshake over the dongle (SD / Wi-Fi, or back to BLE)
        """
        medium = self._medium()
        if medium == board_config.MEDIUM_WIFI:
            portName = self.donglePortComboBox.currentText()
            baudRate = 115200
        else:
            portName = dataSourceConfig.get("serialPortName", "")
            baudRate = dataSourceConfig.get("baudRate", 115200)
        if not portName:
            return "Select the BLE dongle serial port."

        modalities = self._entry.modalities if self._entry is not None else frozenset()
        options = {
            "medium": medium,
            "exg": board_config.exg_for(modalities),
            "preview": medium == board_config.MEDIUM_SD_BLE_PREVIEW,
            "sdNote": board_config.is_sd_only(medium) and self.sdNoteCheckBox.isChecked(),
            "donglePort": portName,
            "dongleBaud": baudRate,
        }

        if board_config.is_sd_only(medium):
            dataSourceConfig.pop("filePath", None)
            if options["sdNote"]:
                options["sdNotePath"] = outFilePath
        elif medium == board_config.MEDIUM_SD_BLE_PREVIEW and "filePath" in dataSourceConfig:
            filePath = dataSourceConfig["filePath"]
            if not filePath.name.endswith("_preview"):
                dataSourceConfig["filePath"] = filePath.with_name(filePath.name + "_preview")

        # BLE: no 52 and no port opened (safe with old firmware), unless this session
        # moved the board off BLE: then [52, BLE] switches it back
        if board_config.sends_board_config(medium) or board_config.needs_ble_restore(
            portName, medium
        ):
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                result = board_config.run_handshake(
                    board_config.QtDonglePort(portName, baudRate), medium, options["exg"]
                )
            finally:
                QApplication.restoreOverrideCursor()
            if not result.ok:
                return result.message
            board_config.note_medium_set(portName, medium)

        dataSourceConfig["platformOptions"] = options
        return ""


class BiogapDataSourceExtension(DataSourceExtension):
    """BioGAP-Ultra medium handling (see module docstring)."""

    sectionClass = BiogapDataSourceSection

    def __init__(self) -> None:
        # SD-only sessions: data source id -> start time (for the JSON note)
        self._sdSessionStart: dict[str, datetime.datetime] = {}

    def configureInterfaceModule(
        self, interfaceModule: InterfaceModule, dataSourceConfig: dict
    ) -> InterfaceModule:
        module = board_config.apply_board_config(
            interfaceModule, dataSourceConfig.get("platformOptions")
        )
        if module.startSeq and module.startSeq[-1] == _WIFI_CONFIG_END_MARKER:
            return module  # the interface sends the marker itself
        return dataclasses.replace(module, tcpStartSeqEnd=_WIFI_CONFIG_END_MARKER)

    def displayTag(self, dataSourceConfig: dict) -> str:
        options = dataSourceConfig.get("platformOptions")
        if options is None:
            return ""
        return board_config.MEDIUM_NAMES.get(options["medium"], "?")

    def streamingStarted(self, dataSourceId: str, dataSourceConfig: dict) -> str:
        options = dataSourceConfig.get("platformOptions")
        if options is None or not board_config.is_sd_only(options["medium"]):
            return ""
        self._sdSessionStart[dataSourceId] = datetime.datetime.now()
        return "BioGAP: recording to SD card (no stream data)"

    def streamingStopped(self, dataSourceId: str, dataSourceConfig: dict) -> str:
        start = self._sdSessionStart.pop(dataSourceId, None)
        if start is None:
            return ""
        notePath = dataSourceConfig["platformOptions"].get("sdNotePath")
        if notePath is not None:
            _writeSdNote(Path(notePath), dataSourceConfig, start, datetime.datetime.now())
        return "BioGAP: SD recording stopped"


def _writeSdNote(
    notePath: Path, dataSourceConfig: dict, start: datetime.datetime, stop: datetime.datetime
) -> None:
    """<dir>/<name>_<start>_sd_note.json with start/stop time and configuration."""
    stamp = start.replace(microsecond=0).isoformat().replace(":", "-").replace("T", "_")
    outPath = notePath.parent / f"{notePath.name}_{stamp}_sd_note.json"
    options = {k: v for k, v in dataSourceConfig["platformOptions"].items() if k != "sdNotePath"}
    note = {
        "start": start.isoformat(),
        "stop": stop.isoformat(),
        "durationS": (stop - start).total_seconds(),
        "interface": Path(str(dataSourceConfig.get("interfacePath", ""))).stem,
        "boardConfig": {
            **options,
            "mediumName": board_config.MEDIUM_NAMES.get(options.get("medium"), "?"),
        },
        "signals": {
            name: {k: v for k, v in sigConfig.items() if k in ("fs", "nCh", "extras")}
            for name, sigConfig in dataSourceConfig.get("sigsConfigs", {}).items()
        },
    }
    try:
        outPath.parent.mkdir(parents=True, exist_ok=True)
        with open(outPath, "w", encoding="utf-8") as f:
            json.dump(note, f, indent=2, default=str)
        logging.info("BioGAP SD note written: %s", outPath)
    except OSError as e:
        logging.error("BioGAP SD note not written (%s): %s", outPath, e)
