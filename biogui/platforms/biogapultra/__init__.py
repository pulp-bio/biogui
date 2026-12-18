# Copyright University of Bologna - ETH Zurich 2026
# Licensed under Apache v2.0 see LICENSE for details.
#
# SPDX-License-Identifier: Apache-2.0

"""BioGAP-Ultra platform."""

from .data_source_extension import BiogapDataSourceExtension

dataSourceExtension = BiogapDataSourceExtension()
"""Medium choice (BLE, Wi-Fi, SD card) in the data source dialog, see data_source_extension."""
