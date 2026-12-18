# Copyright University of Bologna - ETH Zurich 2026
# Licensed under Apache v2.0 see LICENSE for details.
#
# SPDX-License-Identifier: Apache-2.0

"""
Data source worker arguments that depend on the interface module.
"""

from __future__ import annotations

from .. import data_sources
from ..utils import InterfaceModule


def configure_transport(
    interface_module: InterfaceModule,
    data_source_type: data_sources.DataSourceType,
    worker_args: dict,
) -> None:
    """
    Set packet size, start/stop sequences and framing in the worker arguments.

    The optional InterfaceModule fields are passed only when an interface declares
    them, so every other interface gets the same arguments as before.
    """
    worker_args["packetSize"] = interface_module.packetSize
    worker_args["startSeq"] = interface_module.startSeq
    worker_args["stopSeq"] = interface_module.stopSeq

    if data_source_type == data_sources.DataSourceType.TCPCLIENT:
        if interface_module.tcpPacketSize is not None:
            worker_args["packetSize"] = interface_module.tcpPacketSize
        if interface_module.tcpStartSeqEnd is not None:
            # New list: the interface module's own startSeq stays unchanged
            worker_args["startSeq"] = [*interface_module.startSeq, interface_module.tcpStartSeqEnd]
        framing_in_stream = True
    elif data_source_type == data_sources.DataSourceType.SERIAL:
        if interface_module.startReply is not None:
            worker_args["startReply"] = interface_module.startReply
        # With its own TCP packet size, headerByte/tailerByte describe the TCP
        # framing: those bytes are not in the serial stream.
        framing_in_stream = interface_module.tcpPacketSize in (None, interface_module.packetSize)
    else:
        return

    if framing_in_stream:
        if interface_module.headerByte is not None:
            worker_args["headerByte"] = interface_module.headerByte
        if interface_module.tailerByte is not None:
            worker_args["tailerByte"] = interface_module.tailerByte
