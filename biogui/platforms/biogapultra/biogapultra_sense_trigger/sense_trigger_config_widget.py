# Copyright University of Bologna - ETH Zurich 2026
# Licensed under Apache v2.0 see LICENSE for details.
#
# SPDX-License-Identifier: Apache-2.0

"""
Settings dialog for the BioGAP-Ultra Sense-Trigger (external sync I/O).

Exposes:
- SENSE edge: which edges of the external sync signal are timestamped
  (rising / falling / both).
- Trigger-based recording: when enabled, START drives the TRIGGER output to
  the active level and STOP drives it back, so the external system (e.g.
  OptiTrack eSync2) records exactly while BioGAP streams.
- Trigger active level: level that means "recording" for the external input.

Built in code rather than from a .ui file, same reasoning as
radar_config_widget.py.
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtWidgets import QCheckBox, QComboBox, QFormLayout, QLabel, QWidget

from biogui.platforms.biogapultra.shared_config_dialog import openDialogShell

# Wire values, must match sense_trigger_appl.h (sense_edge_t). 1-based on
# purpose: a 0x00 payload byte makes the BLE command vanish.
EDGE_RISING: int = 1
EDGE_FALLING: int = 2
EDGE_BOTH: int = 3

# Wire values, must match sense_trigger_appl.h (sense_trigger_level_t).
TRIGGER_LOW: int = 1
TRIGGER_HIGH: int = 2

_EDGE_ITEMS: list[tuple[str, int]] = [
    ("Rising", EDGE_RISING),
    ("Falling", EDGE_FALLING),
    ("Both", EDGE_BOTH),
]

_LEVEL_ITEMS: list[tuple[str, int]] = [
    ("High (low when idle)", TRIGGER_HIGH),
    ("Low (high when idle)", TRIGGER_LOW),
]


@dataclass(frozen=True)
class SenseTriggerConfig:
    """Sense-Trigger settings baked into startSeq/stopSeq."""

    edge: int = EDGE_RISING
    """SENSE edge wire value (EDGE_*)."""
    triggerEnabled: bool = False
    """Drive TRIGGER on start/stop (trigger-based recording)."""
    triggerActiveLevel: int = TRIGGER_HIGH
    """TRIGGER level during recording (TRIGGER_*); the other level on stop."""

    @property
    def triggerIdleLevel(self) -> int:
        """TRIGGER level outside recording."""
        return TRIGGER_LOW if self.triggerActiveLevel == TRIGGER_HIGH else TRIGGER_HIGH

    def toExtras(self) -> dict:
        """Serialize for sigInfo extras (recovered by makeConfigureFn)."""
        return {
            "edge": self.edge,
            "triggerEnabled": self.triggerEnabled,
            "triggerActiveLevel": self.triggerActiveLevel,
        }

    @classmethod
    def fromExtras(cls, extras: dict) -> SenseTriggerConfig:
        """Inverse of toExtras(); missing keys fall back to the defaults."""
        default = cls()
        return cls(
            edge=extras.get("edge", default.edge),
            triggerEnabled=extras.get("triggerEnabled", default.triggerEnabled),
            triggerActiveLevel=extras.get("triggerActiveLevel", default.triggerActiveLevel),
        )


DEFAULT_CONFIG = SenseTriggerConfig()


class SenseTriggerConfigWidget(QWidget):
    """Editor for SENSE edge and trigger-based recording."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        form = QFormLayout(self)

        self.edgeComboBox = QComboBox(self)
        for label, value in _EDGE_ITEMS:
            self.edgeComboBox.addItem(label, value)
        form.addRow("SENSE edge:", self.edgeComboBox)

        self.triggerCheckBox = QCheckBox("Trigger-based recording", self)
        self.triggerCheckBox.setToolTip(
            "Drive the TRIGGER output to the active level on start and back on stop."
        )
        form.addRow(self.triggerCheckBox)

        self.levelComboBox = QComboBox(self)
        for label, value in _LEVEL_ITEMS:
            self.levelComboBox.addItem(label, value)
        form.addRow("TRIGGER active level:", self.levelComboBox)
        self.triggerCheckBox.toggled.connect(self.levelComboBox.setEnabled)

        hint = QLabel(
            "Every selected SENSE edge is timestamped on the board with the "
            "same microsecond clock as the EMG/US/IMU packets. With "
            "trigger-based recording, the external system (e.g. OptiTrack "
            "eSync2) is started after SENSE is armed and stopped before the "
            "last events are flushed.",
            self,
        )
        hint.setWordWrap(True)
        form.addRow(hint)

        self.loadConfig(DEFAULT_CONFIG)

    def loadConfig(self, config: SenseTriggerConfig) -> None:
        """Prefill the fields from ``config``."""
        self.edgeComboBox.setCurrentIndex(max(self.edgeComboBox.findData(config.edge), 0))
        self.levelComboBox.setCurrentIndex(
            max(self.levelComboBox.findData(config.triggerActiveLevel), 0)
        )
        self.triggerCheckBox.setChecked(config.triggerEnabled)
        self.levelComboBox.setEnabled(config.triggerEnabled)

    def currentConfig(self) -> SenseTriggerConfig:
        """Read the fields back."""
        return SenseTriggerConfig(
            edge=self.edgeComboBox.currentData(),
            triggerEnabled=self.triggerCheckBox.isChecked(),
            triggerActiveLevel=self.levelComboBox.currentData(),
        )


def openConfigDialog(
    parent: QWidget,
    config: SenseTriggerConfig,
    title: str = "Sense-Trigger Configuration",
) -> SenseTriggerConfig | None:
    """
    Show the Sense-Trigger settings dialog.

    Parameters
    ----------
    parent : QWidget
        Dialog parent.
    config : SenseTriggerConfig
        Values to prefill.
    title : str
        Window title.

    Returns
    -------
    SenseTriggerConfig or None
        The edited settings, or None if the dialog was cancelled.
    """
    widget = SenseTriggerConfigWidget(parent)
    widget.loadConfig(config)

    if not openDialogShell(parent, [widget], title):
        return None
    return widget.currentConfig()


def makeConfigureFn(title: str, buildModule, sigName: str = "sense_ts"):
    """
    Build a ``PlatformConfig.configureInterfaceModule`` callable.

    The settings currently in effect are recovered from the ``sigName``
    signal's ``extras``, so the dialog opens showing what is actually
    configured. On accept, ``buildModule`` returns a fresh InterfaceModule
    with the new settings baked into startSeq/stopSeq -- mirrors
    sd_fill_config_widget.py's makeConfigureFn.

    Parameters
    ----------
    title : str
        Dialog window title.
    buildModule : callable
        ``(SenseTriggerConfig) -> InterfaceModule``.
    sigName : str
        Signal whose extras store the settings.

    Returns
    -------
    callable
        ``(QWidget, InterfaceModule) -> InterfaceModule | None``
    """

    def _configure(parent, interfaceModule):
        extras = interfaceModule.sigInfo.get(sigName, {}).get("extras", {})
        newConfig = openConfigDialog(parent, SenseTriggerConfig.fromExtras(extras), title)
        if newConfig is None:
            return None
        return buildModule(newConfig)

    return _configure
