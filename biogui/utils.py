# Copyright University of Bologna - ETH Zurich 2026
# Licensed under Apache v2.0 see LICENSE for details.
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

"""
Utility functions.
"""

import importlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TypeAlias

import numpy as np
from PySide6.QtCore import Signal
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication, QWidget

from biogui import paths

DecodeFn: TypeAlias = Callable[[bytes], dict[str, np.ndarray]]
"""Type representing the decode function that translates the binary data received from the device into signals."""

ConfigureInterfaceModuleFn: TypeAlias = Callable[
    [QWidget, "InterfaceModule"], "InterfaceModule | None"
]


@dataclass(frozen=True)
class PlatformConfig:
    """Optional curated-platform metadata attached to an interface module."""

    id: str
    configureInterfaceModule: ConfigureInterfaceModuleFn
    configWidgetClass: type[QWidget] | None = None
    hasInlineConfigAction: bool = True
    inlineActionIconName: str = "preferences-system"
    inlineActionToolTip: str = "Configure platform"


@dataclass(frozen=True)
class InterfaceModule:
    """Interface module used to communicate with the data source."""

    packetSize: int
    startSeq: list[bytes | float]
    stopSeq: list[bytes | float]
    sigInfo: dict[str, dict[str, Any]]
    decodeFn: DecodeFn
    platformConfig: PlatformConfig | None = None

    # Optional fields: their defaults leave every data source as it was.
    headerByte: int | None = None
    """Expected first byte of each packet; the serial and TCP client data sources
    drop bytes until it matches, to recover from a misaligned stream."""
    tailerByte: int | None = None
    """Expected last byte of each packet, checked the same way (see headerByte)."""
    tcpPacketSize: int | list[tuple[int, int]] | None = None
    """Packet size used instead of packetSize with the TCP client data source,
    for devices that add framing on that link. headerByte/tailerByte then
    describe that framing and are not checked on the serial data source."""
    tcpStartSeqEnd: bytes | None = None
    """Sent as its own command after startSeq, with the TCP client data source only
    (e.g. the end-of-configuration marker of a Wi-Fi relay)."""
    startReply: tuple[int, int] | None = None
    """(header, length) of a command reply the device sends at the start of a serial
    stream; the serial data source drops it before packet framing."""


class DataSourceSection(QWidget):
    """
    Platform part of the data source dialog, shown while an interface of its
    platform is selected (see DataSourceExtension). The defaults change nothing.
    """

    changed = Signal()
    """Emitted when forcedDataSourceType() or fileSavingAllowed() may have changed."""

    def setInterfacePath(self, interfacePath: Path) -> None:
        """Called when an interface of the platform is selected."""

    def forcedDataSourceType(self) -> str | None:
        """DataSourceType value the dialog must use, or None to let the user choose."""
        return None

    def fileSavingAllowed(self) -> bool:
        return True

    def prefill(self, dataSourceConfig: dict) -> None:
        """Pre-fill from an existing data source configuration."""

    def validate(self, dataSourceConfig: dict, outFilePath: Path) -> str:
        """
        Called on OK after the common checks. May add "platformOptions" (and change
        "filePath") in dataSourceConfig. outFilePath is the dialog's output folder and
        file name, also when file saving is off. Returns an error message, or "" to accept.
        """
        return ""


class DataSourceExtension:
    """
    Opt-in hooks of a platform: a platform package defines a module-level
    ``dataSourceExtension`` to use them. The defaults change nothing.
    """

    sectionClass: type[DataSourceSection] | None = None
    """Section added to the data source dialog for the platform's interfaces."""

    def configureInterfaceModule(
        self, interfaceModule: InterfaceModule, dataSourceConfig: dict
    ) -> InterfaceModule:
        """Adapt the interface module to the data source configuration (after platformConfig)."""
        return interfaceModule

    def displayTag(self, dataSourceConfig: dict) -> str:
        """Short tag appended to the data source name in the list, or ""."""
        return ""

    def streamingStarted(self, dataSourceId: str, dataSourceConfig: dict) -> str:
        """Called after the data source started. Returns a status bar message, or ""."""
        return ""

    def streamingStopped(self, dataSourceId: str, dataSourceConfig: dict) -> str:
        """Called after the data source stopped. Returns a status bar message, or ""."""
        return ""


def getDataSourceExtension(interfacePath: Path | str | None) -> DataSourceExtension | None:
    """DataSourceExtension of the bundled platform an interface belongs to, if it has one."""
    if not interfacePath:
        return None
    try:
        relPath = Path(interfacePath).resolve().relative_to(paths.PLATFORMS_DIR.resolve())
    except ValueError:
        return None
    if len(relPath.parts) < 2:
        return None
    platformPackage = importlib.import_module(f"biogui.platforms.{relPath.parts[0]}")
    extension = getattr(platformPackage, "dataSourceExtension", None)
    return extension if isinstance(extension, DataSourceExtension) else None


@dataclass
class SigData:
    """
    Dataclass describing a signal.

    Attributes
    ----------
    sigName : str
        Signal name.
    data : ndarray
        Data with shape (nSamp, nCh).
    ts : float
        Timestamp denoting the time of acquisition.
    trigger : tuple[int, str] | None
        Optional trigger value for the data packet (integer id and string label).
    """

    sigName: str
    data: np.ndarray
    ts: float
    trigger: tuple[int, str] | None = None


def detectTheme():
    """Determine whether the system theme is light or dark."""
    # Get palette of QApplication
    palette = QApplication.palette()

    # Compare the color of the background and text to infer theme
    textColor = palette.color(QPalette.Text)  # type: ignore
    backgroundColor = palette.color(QPalette.Window)  # type: ignore

    # Simple heuristic to determine if the theme is light or dark
    isDark = backgroundColor.lightness() < textColor.lightness()
    return "dark" if isDark else "light"
