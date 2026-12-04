# Copyright University of Bologna - ETH Zurich 2026
# Licensed under Apache v2.0 see LICENSE for details.
#
# SPDX-License-Identifier: Apache-2.0

# Copyright ETH Zurich - University of Bologna 2026
# Licensed under Apache v2.0 see LICENSE for details.
#
# SPDX-License-Identifier: Apache-2.0

"""
Dialog to add a new data source.
"""

from __future__ import annotations

import importlib.util
import traceback
from pathlib import Path
from sys import platform

from PySide6.QtCore import Qt
from PySide6.QtSerialPort import QSerialPortInfo
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QWidget,
)

from biogui import data_sources, paths
from biogui.platforms.biogapultra import board_config
from biogui.platforms.wulpus.runtime import isolate_wulpus_interface_module
from biogui.platforms.wulpus_pro.runtime import (
    isolate_wulpus_interface_module as isolate_wulpus_pro_interface_module,
)
from biogui.ui.ui_data_source_config_dialog import Ui_DataSourceConfigDialog
from biogui.utils import InterfaceModule, PlatformConfig


def _is_bundled_interface_path(interface_path: Path) -> bool:
    """Return True if the path is a bundled interface_*.py under paths.PLATFORMS_DIR."""
    if not (
        interface_path.is_file()
        and interface_path.name.startswith("interface_")
        and interface_path.suffix == ".py"
    ):
        return False
    try:
        interface_path.resolve().relative_to(paths.PLATFORMS_DIR.resolve())
    except ValueError:
        return False
    return True


def _platform_and_variant_for(filePath: Path) -> tuple[str, str]:
    """
    Derive the (platform, variant) display names for a bundled interface file.

    The platform is the top-level folder under ``paths.INTERFACES_DIR``; the
    variant is the filename stem with ``interface_`` and, when present, the
    redundant ``<platform>_`` prefix stripped (e.g.
    ``interface_biogapultra_eeg_mic.py`` under platform ``biogapultra`` ->
    variant ``eeg_mic``). Falls back to the full stem when the file doesn't
    happen to start with ``<platform>_``.
    """
    platformName = filePath.relative_to(paths.INTERFACES_DIR).parts[0]
    stem = filePath.stem[10:]  # remove 'interface_'
    prefix = platformName + "_"
    variantName = stem[len(prefix):] if stem.startswith(prefix) else stem
    return platformName, variantName


def _loadInterfacesFromDirectory() -> dict[str, dict[str, Path]]:
    """
    Load all interface modules from the platforms tree (interface_*.py in
    subfolders), grouped by their top-level platform folder.

    Returns
    -------
    dict of {str: dict of {str: Path}}
        Platform display name -> {variant display name -> file path}. A
        platform with exactly one interface has exactly one entry in its
        inner dict.
    """
    platforms: dict[str, dict[str, Path]] = {}
    for filePath in sorted(paths.INTERFACES_DIR.rglob("interface_*.py")):
        platformName, variantName = _platform_and_variant_for(filePath)
        platforms.setdefault(platformName, {})[variantName] = filePath

    return platforms


def _loadInterfaceFromFile(filePath: Path) -> tuple[InterfaceModule | None, str]:
    """
    Load an interface from a Python file.

    Parameters
    ----------
    filePath : Path
        Path to Python file.

    Returns
    -------
    InterfaceModule or None
        InterfaceModule object, or None if the module is not valid.
    str
        Error message.
    """
    # Remove ".py" extension and get file name
    moduleName = filePath.stem

    # Load module
    spec = importlib.util.spec_from_file_location(moduleName, filePath)
    if spec is None or spec.loader is None:
        return None, "The selected file is not a valid Python module."

    module = importlib.util.module_from_spec(spec)

    try:
        spec.loader.exec_module(module)
    except Exception as e:
        # Print detailed traceback to terminal for debugging
        traceback.print_exc()
        return None, f"Failed to import module: {type(e).__name__}: {e}"

    if not hasattr(module, "packetSize"):
        return (
            None,
            'The selected Python module does not contain a "packetSize" constant.',
        )
    if not hasattr(module, "startSeq"):
        return (
            None,
            'The selected Python module does not contain a "startSeq" variable.',
        )
    if not hasattr(module, "stopSeq"):
        return (
            None,
            'The selected Python module does not contain a "stopSeq" variable.',
        )
    if not hasattr(module, "sigInfo"):
        return (
            None,
            'The selected Python module does not contain a "sigInfo" variable.',
        )
    if not hasattr(module, "decodeFn"):
        return (
            None,
            'The selected Python module does not contain a "decodeFn" function.',
        )
    packet_size = module.packetSize
    if not isinstance(packet_size, (int, list)):
        return None, "The packet size must be a positive integer or a list of (header, size) tuples with positive sizes."
    if isinstance(packet_size, int):
        if packet_size <= 0:
            return None, "The packet size must be a positive integer or a list of (header, size) tuples with positive sizes."
    elif isinstance(packet_size, list):
        for header, size in packet_size:
            if not isinstance(header, int) or not isinstance(size, int) or size <= 0:
                return None, "The packet size must be a positive integer or a list of (header, size) tuples with positive sizes."

    platformConfig = getattr(module, "platformConfig", None)
    if platformConfig is not None and not isinstance(platformConfig, PlatformConfig):
        return None, '"platformConfig" must be a PlatformConfig object when provided.'

    for sigName, sigData in module.sigInfo.items():
        if sigName in ("acq_ts", "trigger"):
            return None, '"acq_ts" and "trigger" are reserved signal names.'

        # Validate extra arguments
        if "extras" not in sigData:  # default to time series
            sigData["extras"] = {"type": "time-series"}
            continue

        if not isinstance(sigData["extras"], dict):
            return None, f'Signal "{sigName}": "extras" must be a dictionary.'

        if "type" not in sigData["extras"]:
            return (
                None,
                f'Signal "{sigName}": "extras" dictionary must contain a "type" key.',
            )

        validTypes = ("ultrasound", "time-series", "radar")
        if sigData["extras"]["type"] not in validTypes:
            return (
                None,
                f'Signal "{sigName}": signal type must be one of {validTypes}, got "{sigData["extras"]["type"]}".',
            )

    interface_module = InterfaceModule(
        packetSize=module.packetSize,
        startSeq=module.startSeq,
        stopSeq=module.stopSeq,
        sigInfo=module.sigInfo,
        decodeFn=module.decodeFn,
        platformConfig=platformConfig,
        headerByte=getattr(module, "headerByte", None),
        tailerByte=getattr(module, "tailerByte", None),
        wifiPacketSize=getattr(module, "wifiPacketSize", None),
        stripTransportFraming=getattr(module, "stripTransportFraming", False),
    )
    interface_module = _isolate_platform_interface_module(interface_module)

    return (interface_module, "")


def _isolate_platform_interface_module(interface_module: InterfaceModule) -> InterfaceModule:
    """Apply platform-specific decoder isolation for bundled mutable interfaces."""
    interface_module = isolate_wulpus_interface_module(interface_module)
    interface_module = isolate_wulpus_pro_interface_module(interface_module)
    return interface_module


class DataSourceConfigDialog(QDialog, Ui_DataSourceConfigDialog):
    """
    Dialog for adding a new data source.

    Parameters
    ----------
    dataSourceType : DataSourceType, default=None
        Data source type.
    parent : QWidget or None, default=None
        Parent widget.
    kwargs : dict
        Optional keyword arguments for pre-filling the form, namely:
        - "dataSourceType": the data source type;
        - "interfacePath": the interface module;
        - "interfaceModule": the interface module;
        - the data source type-specific configuration parameters;
        - "filePath": the file path (optional).

    Attributes
    ----------
    _configWidget : DataSourceConfigWidget
        Widget for data source configuration.
    _outDirPath : Path or None
        Path to the output directory.
    """

    # Placeholder text for browsing interfaces
    _BROWSE_INTERFACE = "Browse..."

    def __init__(
        self,
        dataSourceType: data_sources.DataSourceType | None = None,
        parent: QWidget | None = None,
        **kwargs: dict,
    ) -> None:
        super().__init__(parent)

        self.setupUi(self)

        # Populate combo box with platforms; the "Shield:" row appears only
        # when the selected platform has more than one interface variant.
        self._interfacesByPlatform = _loadInterfacesFromDirectory()
        self.interfaceModuleComboBox.addItems(sorted(self._interfacesByPlatform.keys()))
        self.interfaceModuleComboBox.setCurrentIndex(0)
        # Add browse option as last item
        self.interfaceModuleComboBox.addItem(self._BROWSE_INTERFACE)
        self.formLayout.setRowVisible(self.interfaceVariantComboBox, False)

        # Populate combo box with data sources and create configuration widget
        dataSources = list(map(lambda sourceType: sourceType.value, data_sources.DataSourceType))
        if dataSourceType is None:
            dataSourceType = data_sources.DataSourceType(dataSources[0])
        self.dataSourceComboBox.addItems(dataSources)
        self.dataSourceComboBox.setCurrentText(dataSourceType.value)
        self._configWidget = data_sources.getConfigWidget(dataSourceType, self)
        self.dataSourceConfigContainer.addWidget(self._configWidget)
        self._updateTabOrder()

        # Disable Unix socket option on Windows
        if platform == "win32":
            index = self.dataSourceComboBox.findText("Unix socket")
            self.dataSourceComboBox.model().item(index).setEnabled(False)  # type: ignore

        self.buttonBox.accepted.connect(self._validateDialog)
        self.buttonBox.rejected.connect(self.reject)
        self.interfaceModuleComboBox.activated.connect(self._onPlatformSelected)
        self.interfaceVariantComboBox.activated.connect(self._onVariantSelected)
        self.dataSourceComboBox.currentTextChanged.connect(self._onDataSourceChange)
        self.browseOutDirButton.clicked.connect(self._browseOutDir)

        self._dataSourceConfig = {}
        # Set default output directory to the runtime data folder.
        self._outDirPath = paths.DATARUNTIME_DIR
        self.outDirPathLabel.setText(str(self._outDirPath))
        self.fileSavingGroupBox.setChecked(True)
        self.fileNameTextField.setText("run")
        self.plotAfterRunCheckBox = QCheckBox("Enable post-run plotting", self.fileSavingGroupBox)
        self.formLayout_2.addRow(self.plotAfterRunCheckBox)

        # BioGAP-Ultra: medium + sensing-modality ticks (shown only for it)
        self._biogapCatalog = board_config.load_catalog()
        self._biogapSuppress = False
        self._buildBiogapBox()

        # Pre-fill with provided configuration
        if kwargs:
            self._prefill(kwargs)  # sets the BioGAP box too
        else:
            self._updateBiogapVisibility()

    @property
    def dataSourceConfig(self) -> dict:
        """
        dict: Property for getting the data source configuration, namely:
        - "dataSourceType": the data source type;
        - "interfacePath": the interface module;
        - "interfaceModule": the interface module;
        - the data source type-specific configuration parameters;
        - "filePath": the file path (optional).
        """
        return self._dataSourceConfig

    def _updateTabOrder(self) -> None:
        """Update the tab order when the data source widget changes."""
        self.setTabOrder(self.interfaceModuleComboBox, self.dataSourceComboBox)

        tabOrderedFields = self._configWidget.getFieldsInTabOrder()
        if not tabOrderedFields:
            self.setTabOrder(self.dataSourceComboBox, self.fileSavingGroupBox)
            return

        self.setTabOrder(self.dataSourceComboBox, tabOrderedFields[0])
        for i in range(1, len(tabOrderedFields)):
            self.setTabOrder(tabOrderedFields[i - 1], tabOrderedFields[i])
        self.setTabOrder(tabOrderedFields[-1], self.fileSavingGroupBox)

    # ── BioGAP-Ultra medium / modality section ─────────────────────────────

    _BIOGAP_MEDIA = (
        ("Serial port (BLE dongle)", "ble"),
        ("Wi-Fi", "wifi"),
        ("SD card", "sd"),
    )

    def _buildBiogapBox(self) -> None:
        """Build the BioGAP group box (inserted above the data source widget)."""
        box = QGroupBox("BioGAP-Ultra", self)
        form = QFormLayout(box)

        self.biogapMediumComboBox = QComboBox(box)
        for label, choice in self._BIOGAP_MEDIA:
            self.biogapMediumComboBox.addItem(label, choice)
        form.addRow("Data source:", self.biogapMediumComboBox)

        self.biogapPreviewCheckBox = QCheckBox(
            "BLE preview (SD gets everything, BLE a thinned preview)", box
        )
        form.addRow(self.biogapPreviewCheckBox)

        self.biogapSdNoteCheckBox = QCheckBox(
            "Save JSON note (start/stop time + configuration)", box
        )
        form.addRow(self.biogapSdNoteCheckBox)

        self.biogapDonglePortComboBox = QComboBox(box)
        form.addRow("BLE dongle port:", self.biogapDonglePortComboBox)

        # Ticks: only modalities some interface declares
        declared = set().union(*(e.modalities for e in self._biogapCatalog)) if self._biogapCatalog else set()
        ticksLayout = QHBoxLayout()
        self.biogapModalityCheckBoxes: dict[str, QCheckBox] = {}
        for mod, label in board_config.MODALITY_LABELS.items():
            if mod not in declared:
                continue
            cb = QCheckBox(label, box)
            cb.toggled.connect(lambda checked, m=mod: self._onBiogapTickToggled(m, checked))
            ticksLayout.addWidget(cb)
            self.biogapModalityCheckBoxes[mod] = cb
        ticksLayout.addStretch()
        form.addRow("Sensing:", ticksLayout)

        self.biogapStatusLabel = QLabel(box)
        self.biogapStatusLabel.setWordWrap(True)
        form.addRow(self.biogapStatusLabel)

        self._biogapForm = form
        self.biogapGroupBox = box
        # verticalLayout: 0 formLayout, 1 dataSourceConfigContainer, ...
        self.verticalLayout.insertWidget(1, box)

        self.biogapMediumComboBox.currentIndexChanged.connect(self._onBiogapMediumChanged)
        self.biogapPreviewCheckBox.toggled.connect(lambda _: self._biogapUpdateOptions())

    def _isBiogapSelected(self) -> bool:
        return self.interfaceModuleComboBox.currentText() == board_config.PLATFORM_NAME

    def _biogapChoice(self) -> str:
        return self.biogapMediumComboBox.currentData() or "ble"

    def _biogapMedium(self) -> int:
        return board_config.medium_for(self._biogapChoice(), self.biogapPreviewCheckBox.isChecked())

    def _biogapModalities(self) -> set[str]:
        return {m for m, cb in self.biogapModalityCheckBoxes.items() if cb.isChecked()}

    def _updateBiogapVisibility(self) -> None:
        """Show the BioGAP box only for biogapultra; data source follows the medium."""
        visible = self._isBiogapSelected()
        self.biogapGroupBox.setVisible(visible)
        self.dataSourceComboBox.setEnabled(not visible)
        if visible:
            self.formLayout.setRowVisible(self.interfaceVariantComboBox, False)
            self._biogapSyncDataSource()
            self._biogapUpdateOptions()
        else:
            self.fileSavingGroupBox.setEnabled(True)

    def _biogapSyncDataSource(self) -> None:
        """BLE / SD -> Serial port (dongle); Wi-Fi -> TCP client (ESP SoftAP)."""
        target = (
            data_sources.DataSourceType.TCPCLIENT
            if self._biogapChoice() == "wifi"
            else data_sources.DataSourceType.SERIAL
        ).value
        if self.dataSourceComboBox.currentText() != target:
            self.dataSourceComboBox.setCurrentText(target)

    def _biogapUpdateOptions(self) -> None:
        """Option rows, file saving and status text for the current medium."""
        choice = self._biogapChoice()
        sd = choice == "sd"
        sdOnly = sd and not self.biogapPreviewCheckBox.isChecked()
        self._biogapForm.setRowVisible(self.biogapPreviewCheckBox, sd)
        self._biogapForm.setRowVisible(self.biogapSdNoteCheckBox, sdOnly)
        self._biogapForm.setRowVisible(self.biogapDonglePortComboBox, choice == "wifi")
        if choice == "wifi" and self.biogapDonglePortComboBox.count() == 0:
            self.biogapDonglePortComboBox.addItems(
                [p.portName() for p in QSerialPortInfo.availablePorts()]
            )

        # SD only: no stream data -> no .bio
        if sdOnly:
            self.fileSavingGroupBox.setChecked(False)
        self.fileSavingGroupBox.setEnabled(not sdOnly)
        self._biogapUpdateStatus()

    def _biogapUpdateStatus(self, error: str = "") -> None:
        choice = self._biogapChoice()
        if choice == "wifi":
            mode = "Wi-Fi: SET_BOARD_CONFIG goes once over the BLE dongle at OK; start/stop over TCP."
        elif choice == "sd" and self.biogapPreviewCheckBox.isChecked():
            mode = "SD + BLE preview: full data on SD; a saved .bio holds the preview only."
        elif choice == "sd":
            mode = "SD only: recording to SD. No stream data, no .bio file."
        else:
            mode = "BLE: stream over the dongle."
        if not error:
            interfacePath = self._dataSourceConfig.get("interfacePath")
            if board_config.is_biogapultra_path(interfacePath):
                error = f"Interface: {Path(interfacePath).stem.replace('interface_', '')}"
        self.biogapStatusLabel.setText(f"{mode}\n{error}" if error else mode)

    def _onBiogapMediumChanged(self, _index: int) -> None:
        self._biogapSyncDataSource()
        self._biogapUpdateOptions()
        self._biogapSelectInterface()

    def _onBiogapTickToggled(self, modality: str, checked: bool) -> None:
        # EMG and EEG never together: ticking one clears the other
        other = {"emg": "eeg", "eeg": "emg"}.get(modality)
        if checked and other in self.biogapModalityCheckBoxes:
            cb = self.biogapModalityCheckBoxes[other]
            cb.blockSignals(True)
            cb.setChecked(False)
            cb.blockSignals(False)
        self._biogapSelectInterface()

    def _biogapSelectInterface(self) -> str:
        """Auto-select the interface from ticks + medium. Returns the error, if any."""
        if self._biogapSuppress:
            return ""
        entry, err = board_config.select_interface(
            self._biogapCatalog, self._biogapModalities(), self._biogapMedium()
        )
        if entry is None:
            self._dataSourceConfig.pop("interfaceModule", None)
            self._dataSourceConfig.pop("interfacePath", None)
            self._biogapUpdateStatus(err)
            return err
        current = self._dataSourceConfig.get("interfacePath")
        if current is None or Path(current).resolve() != entry.path.resolve():
            self._loadAndStoreInterface(entry.path, fromBrowsing=False)
        self._biogapUpdateStatus()
        return ""

    def _makeDonglePort(self, portName: str, baudRate: int) -> board_config.DonglePort:
        """Dongle port for the 52 handshake (overridable in checks)."""
        return board_config.QtDonglePort(portName, baudRate)

    def _biogapValidate(self, dataSourceConfig: dict) -> tuple[dict | None, str]:
        """Board config for the current choice, or (None, error)."""
        err = self._biogapSelectInterface()
        if err:
            return None, err
        modalities = self._biogapModalities()
        medium = self._biogapMedium()
        if medium == board_config.MEDIUM_WIFI:
            portName = self.biogapDonglePortComboBox.currentText()
            baudRate = 115200
        else:
            portName = dataSourceConfig.get("serialPortName", "")
            baudRate = dataSourceConfig.get("baudRate", 115200)
        if not portName:
            return None, "Select the BLE dongle serial port."
        return {
            "medium": medium,
            "exg": board_config.exg_for(modalities),
            "preview": medium == board_config.MEDIUM_SD_BLE_PREVIEW,
            "sdNote": board_config.is_sd_only(medium) and self.biogapSdNoteCheckBox.isChecked(),
            "donglePort": portName,
            "dongleBaud": baudRate,
        }, ""

    def _biogapHandshake(self, boardCfg: dict) -> board_config.HandshakeResult:
        """Open the dongle briefly, send [52, medium, exg], read the 0x34 reply."""
        port = self._makeDonglePort(boardCfg["donglePort"], boardCfg["dongleBaud"])
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            return board_config.run_handshake(port, boardCfg["medium"], boardCfg["exg"])
        finally:
            QApplication.restoreOverrideCursor()

    # ───────────────────────────────────────────────────────────────────────

    def _onPlatformSelected(self, index: int) -> None:
        """Handle platform selection from the Interface ComboBox."""
        itemSelected = self.interfaceModuleComboBox.itemText(index)
        self._updateBiogapVisibility()
        if itemSelected == board_config.PLATFORM_NAME:
            # Interface follows the modality ticks + medium (no Shield row)
            self._biogapSelectInterface()
            return
        if itemSelected == self._BROWSE_INTERFACE:
            self.formLayout.setRowVisible(self.interfaceVariantComboBox, False)
            interfacePath = self._browseInterfaceModule()
            if interfacePath is None:
                return
            self._loadAndStoreInterface(interfacePath, fromBrowsing=True)
            return

        variants = self._interfacesByPlatform.get(itemSelected, {})
        if len(variants) <= 1:
            # Single-shield platform: load it directly, same as before this
            # platform grouping existed.
            self.formLayout.setRowVisible(self.interfaceVariantComboBox, False)
            interfacePath = next(iter(variants.values()), None)
            if interfacePath is None:
                return
            self._loadAndStoreInterface(interfacePath, fromBrowsing=False)
            return

        # Multiple shields under this platform: show the Shield row and
        # default to its first entry.
        self.interfaceVariantComboBox.clear()
        self.interfaceVariantComboBox.addItems(sorted(variants.keys()))
        self.interfaceVariantComboBox.setCurrentIndex(0)
        self.formLayout.setRowVisible(self.interfaceVariantComboBox, True)
        self._loadAndStoreInterface(
            variants[self.interfaceVariantComboBox.currentText()], fromBrowsing=False
        )

    def _onVariantSelected(self, index: int) -> None:
        """Handle shield selection from the Shield ComboBox."""
        platformSelected = self.interfaceModuleComboBox.currentText()
        variantSelected = self.interfaceVariantComboBox.itemText(index)
        interfacePath = self._interfacesByPlatform.get(platformSelected, {}).get(
            variantSelected
        )
        if interfacePath is None:
            return
        self._loadAndStoreInterface(interfacePath, fromBrowsing=False)

    def _loadAndStoreInterface(self, interfacePath: Path, fromBrowsing: bool) -> None:
        """Load an interface module from `interfacePath` and store it in the
        pending data source config, or show an error and reset on failure."""
        interfaceModule, errMessage = _loadInterfaceFromFile(interfacePath)
        if interfaceModule is None:
            QMessageBox.critical(
                self,
                "Invalid Python file",
                errMessage,
                buttons=QMessageBox.Retry,  # type: ignore
                defaultButton=QMessageBox.Retry,  # type: ignore
            )
            # Reset to placeholder on error
            self.interfaceModuleComboBox.setCurrentIndex(0)
            self.formLayout.setRowVisible(self.interfaceVariantComboBox, False)
            self.interfaceModulePathLabel.setText("")
            return

        self._dataSourceConfig["interfacePath"] = interfacePath
        self._dataSourceConfig["interfaceModule"] = interfaceModule
        if fromBrowsing:
            self.interfaceModulePathLabel.setText(str(interfacePath))

    def _browseInterfaceModule(self) -> Path | None:
        """Browse files to select the module containing the decode function."""
        interfacePath, _ = QFileDialog.getOpenFileName(
            self,
            "Load Python module containing the decode function",
            filter="*.py",
        )
        return Path(interfacePath) if interfacePath else None

    def _browseOutDir(self) -> None:
        """Browse directory where the data will be saved."""
        outDirPath = QFileDialog.getExistingDirectory(
            self,
            "Select destination directory",
            str(Path.cwd()),
            QFileDialog.ShowDirsOnly,  # type: ignore
        )
        if outDirPath != "":
            self._outDirPath = Path(outDirPath)

            self.outDirPathLabel.setText(outDirPath)

    def _onDataSourceChange(self, dataSourceType: str) -> None:
        """Detect if data source type has changed."""
        # Clear container
        self.dataSourceConfigContainer.removeWidget(self._configWidget)
        self._configWidget.deleteLater()

        # Add new widget
        self._configWidget = data_sources.getConfigWidget(
            data_sources.DataSourceType(dataSourceType), parent=self
        )
        self.dataSourceConfigContainer.addWidget(self._configWidget)

        # Update tab order
        self._updateTabOrder()

    def _validateDialog(self) -> None:
        """Validate user input in the form."""
        biogap = self._isBiogapSelected()
        if biogap:
            # Re-run the auto-selection: "not possible" beats "no interface"
            err = self._biogapSelectInterface()
            if err:
                QMessageBox.critical(
                    self,
                    "Invalid signal configuration",
                    err,
                    buttons=QMessageBox.Retry,  # type: ignore
                    defaultButton=QMessageBox.Retry,  # type: ignore
                )
                return
        else:
            self._dataSourceConfig.pop("boardConfig", None)
            self._dataSourceConfig.pop("sdNotePath", None)

        # 1. Interface module
        if "interfaceModule" not in self._dataSourceConfig:
            QMessageBox.critical(
                self,
                "Invalid signal configuration",
                "No interface was provided.",
                buttons=QMessageBox.Retry,  # type: ignore
                defaultButton=QMessageBox.Retry,  # type: ignore
            )
            return

        # 2. Data source-specific config
        if self.dataSourceComboBox.currentText() == "":
            QMessageBox.critical(
                self,
                "Invalid signal configuration",
                'The "source" field is invalid.',
                buttons=QMessageBox.Retry,  # type: ignore
                defaultButton=QMessageBox.Retry,  # type: ignore
            )
            return
        configResult = self._configWidget.validateConfig()
        if not configResult.isValid:
            QMessageBox.critical(
                self,
                "Invalid signal configuration",
                configResult.errMessage,
                buttons=QMessageBox.Retry,  # type: ignore
                defaultButton=QMessageBox.Retry,  # type: ignore
            )
            return
        self._dataSourceConfig["dataSourceType"] = configResult.dataSourceType
        self._dataSourceConfig |= configResult.dataSourceConfig

        # 3. File saving
        if self.fileSavingGroupBox.isChecked():
            if self._outDirPath is None:
                QMessageBox.critical(
                    self,
                    "Invalid signal configuration",
                    "Select an output directory.",
                    buttons=QMessageBox.Retry,  # type: ignore
                    defaultButton=QMessageBox.Retry,  # type: ignore
                )
                return
            outFileName = self.fileNameTextField.text()
            if outFileName == "":
                QMessageBox.critical(
                    self,
                    "Invalid signal configuration",
                    "Insert a file name.",
                    buttons=QMessageBox.Retry,  # type: ignore
                    defaultButton=QMessageBox.Retry,  # type: ignore
                )
                return
            self._dataSourceConfig["filePath"] = self._outDirPath / outFileName
        else:
            self._dataSourceConfig.pop("filePath", None)

        self._dataSourceConfig["plotAfterRun"] = self.plotAfterRunCheckBox.isChecked()

        # 4. BioGAP: medium handshake over the dongle; error -> dialog stays open
        if biogap and not self._biogapAccept():
            return

        self.accept()

    def _biogapAccept(self) -> bool:
        """
        BioGAP part of OK:
        - board config from the dialog, [52, medium, exg] handshake (SD / WiFi only)
        - SD only: no .bio, optional JSON note path
        - SD + preview with file saving: .bio name marked "_preview"
        """
        boardCfg, err = self._biogapValidate(self._dataSourceConfig)
        if boardCfg is None:
            QMessageBox.critical(
                self,
                "Invalid signal configuration",
                err,
                buttons=QMessageBox.Retry,  # type: ignore
                defaultButton=QMessageBox.Retry,  # type: ignore
            )
            return False

        medium = boardCfg["medium"]
        self._dataSourceConfig.pop("sdNotePath", None)
        if board_config.is_sd_only(medium):
            self._dataSourceConfig.pop("filePath", None)
            if boardCfg["sdNote"]:
                noteName = self.fileNameTextField.text() or "run"
                self._dataSourceConfig["sdNotePath"] = (
                    self._outDirPath or paths.DATARUNTIME_DIR
                ) / noteName
        elif medium == board_config.MEDIUM_SD_BLE_PREVIEW and "filePath" in self._dataSourceConfig:
            filePath = self._dataSourceConfig["filePath"]
            if not filePath.name.endswith("_preview"):
                self._dataSourceConfig["filePath"] = filePath.with_name(filePath.name + "_preview")

        # BLE: no 52, no port opened at OK (same as before; safe with old fw),
        # unless this session moved the board off BLE: then [52, BLE] switches it back
        if not board_config.sends_board_config(medium) and not board_config.needs_ble_restore(
            boardCfg["donglePort"], medium
        ):
            self._dataSourceConfig["boardConfig"] = boardCfg
            return True

        result = self._biogapHandshake(boardCfg)
        if not result.ok:
            QMessageBox.critical(
                self,
                "BioGAP board configuration",
                result.message,
                buttons=QMessageBox.Retry,  # type: ignore
                defaultButton=QMessageBox.Retry,  # type: ignore
            )
            return False

        board_config.note_medium_set(boardCfg["donglePort"], medium)
        self._dataSourceConfig["boardConfig"] = boardCfg
        return True

    def _prefill(self, dataSourceConfig: dict):
        """Pre-fill the form with the provided configuration."""
        # 1. Interface module
        interfacePath = dataSourceConfig["interfacePath"]
        self._dataSourceConfig["interfacePath"] = interfacePath
        self._dataSourceConfig["interfaceModule"] = dataSourceConfig["interfaceModule"]

        if _is_bundled_interface_path(interfacePath):
            # Find and select the platform + shield in the ComboBoxes
            platformName, variantName = _platform_and_variant_for(interfacePath)
            platformIndex = self.interfaceModuleComboBox.findText(platformName)
            if platformIndex >= 0:
                self.interfaceModuleComboBox.setCurrentIndex(platformIndex)
                variants = self._interfacesByPlatform.get(platformName, {})
                if len(variants) > 1:
                    self.interfaceVariantComboBox.clear()
                    self.interfaceVariantComboBox.addItems(sorted(variants.keys()))
                    self.formLayout.setRowVisible(self.interfaceVariantComboBox, True)
                    variantIndex = self.interfaceVariantComboBox.findText(variantName)
                    if variantIndex >= 0:
                        self.interfaceVariantComboBox.setCurrentIndex(variantIndex)
                else:
                    self.formLayout.setRowVisible(self.interfaceVariantComboBox, False)
        else:
            displayName = self._BROWSE_INTERFACE
            index = self.interfaceModuleComboBox.findText(displayName)
            if index >= 0:
                self.interfaceModuleComboBox.setCurrentIndex(index)
            self.formLayout.setRowVisible(self.interfaceVariantComboBox, False)
            self.interfaceModulePathLabel.setText(str(interfacePath))

        # 2. Data source-specific config
        self._configWidget.prefill(dataSourceConfig)

        # 3. File saving
        if "filePath" in dataSourceConfig:
            self.fileSavingGroupBox.setChecked(True)
            self._outDirPath = dataSourceConfig["filePath"].parent
            outDirPath = str(self._outDirPath)
            fileName = dataSourceConfig["filePath"].name

            self.outDirPathLabel.setText(outDirPath)
            self.outDirPathLabel.setToolTip(outDirPath)
            self.fileNameTextField.setText(fileName)
        else:
            self.fileSavingGroupBox.setChecked(False)

        if "plotAfterRun" in dataSourceConfig:
            self.plotAfterRunCheckBox.setChecked(bool(dataSourceConfig["plotAfterRun"]))

        # 4. BioGAP: medium/options/ticks, without reloading the configured module
        if self._isBiogapSelected():
            self._biogapPrefill(dataSourceConfig)
        else:
            self._updateBiogapVisibility()

    def _biogapPrefill(self, dataSourceConfig: dict) -> None:
        entry = board_config.find_entry(self._biogapCatalog, dataSourceConfig["interfacePath"])
        boardCfg = dataSourceConfig.get("boardConfig") or board_config.default_board_config()
        medium = boardCfg["medium"]
        choice = (
            "wifi" if medium == board_config.MEDIUM_WIFI
            else "sd" if medium in (
                board_config.MEDIUM_SD, board_config.MEDIUM_SD_BLE, board_config.MEDIUM_SD_BLE_PREVIEW
            )
            else "ble"
        )
        self._biogapSuppress = True
        try:
            self.biogapMediumComboBox.setCurrentIndex(self.biogapMediumComboBox.findData(choice))
            self.biogapPreviewCheckBox.setChecked(medium == board_config.MEDIUM_SD_BLE_PREVIEW)
            self.biogapSdNoteCheckBox.setChecked(bool(boardCfg.get("sdNote", False)))
            if choice == "wifi" and boardCfg.get("donglePort"):
                self._biogapUpdateOptions()  # fills the port list
                self.biogapDonglePortComboBox.setCurrentText(boardCfg["donglePort"])
            for mod, cb in self.biogapModalityCheckBoxes.items():
                cb.setChecked(entry is not None and mod in entry.modalities)
        finally:
            self._biogapSuppress = False
        self._updateBiogapVisibility()
        # Medium sync may have rebuilt the data source widget
        self._configWidget.prefill(dataSourceConfig)
