# Copyright University of Bologna - ETH Zurich 2026
# Licensed under Apache v2.0 see LICENSE for details.
#
# SPDX-License-Identifier: Apache-2.0

# This file mirrors the connectivity_commands.h file in the nrf5340 firmware.
# It deines the command bytes used to control the different shields 

GET_DEVICE_SETTINGS = 13
REQUEST_HARDWARE_VERSION = 14
GET_BOARD_STATE = 15
REQUEST_BATTERY_STATE = 17
START_EEG_STREAMING = 18
STOP_EEG_STREAMING = 19
SET_BOARD_STATE = 20
RESET_BOARD = 21
ENTER_BOOTLOADERT_MODE = 22
SET_TRIGGER_STATE = 23
GO_TO_SLEEP = 24
RESET_GAP9 = 25
START_MIC_STREAMING = 26
STOP_MIC_STREAMING = 27
REQUEST_AVAILABLE_SENSORS = 28
REQUEST_FIRMWARE_VERSION = 29
REQUEST_CONNECTING_STRING = 30
START_STREAMING_ALL = 31
STOP_STREAMING_ALL = 32
START_IMU_STREAMING = 33
STOP_IMU_STREAMING = 34
START_EEG_MIC_STREAMING = 35
STOP_EEG_MIC_STREAMING = 36
SET_DEVICE_SETTINGS = 12
START_EMG_STREAMING = 37
STOP_EMG_STREAMING = 38
START_PPG_STREAMING = 39
STOP_PPG_STREAMING = 40
START_WULPUS_STREAMING = 41
STOP_WULPUS_STREAMING = 42
# Extended battery/system status (v2).
# Response header 43 = 0x2B is chosen to avoid collisions with streaming
# packet headers:
#   0x55 ExG
#   0x56 IMU
#   0xAA MIC
#   0x10-0x13 WULPUS
#   0x70 PPG
#
# This avoids the ambiguity of the legacy REQUEST_BATTERY_STATE echo
# (17 = 0x11), which overlaps with WULPUS chunk 2 during ultrasound streaming.
REQUEST_SYSTEM_STATUS = 43

# mmWave radar (Infineon BGT60TR13C on the SENSEI mmWave shield).
# Ordering the host must respect: TURN_ON before CONFIGURE, CONFIGURE before
# START. The three CHANGE_* take one value byte and are only read at the next
# CONFIGURE, so they belong before it.
START_MMWAVE_STREAMING = 44
STOP_MMWAVE_STREAMING = 45
CONFIGURE_MMWAVE = 46
TURN_OFF_MMWAVE = 47
TURN_ON_MMWAVE = 48
CHANGE_IFGAIN_MMWAVE = 49
CHANGE_TXPOWER_MMWAVE = 50
CHANGE_FPS_MMWAVE = 51

# Runtime communication medium (board boots in BLE; not persisted).
#   CMD:   [52, medium, exg], exactly 3 bytes, all values 1-based
#          (a 0x00 byte vanishes in the BLE dongle)
#   REPLY: [0x34, result, active_medium], raw over the dongle serial
#   - accepted only while idle (no stream running)
#   - SD bring-up can take ~3-4 s before the reply
#   - WiFi: sent over the BLE dongle; start/stop then go over TCP
SET_BOARD_CONFIG = 52
SET_BOARD_CONFIG_REPLY = 0x34

MEDIUM_BLE = 1
MEDIUM_WIFI = 2
MEDIUM_SD = 3
MEDIUM_SD_BLE = 4           # SD + full BLE stream
MEDIUM_SD_BLE_PREVIEW = 5   # SD gets everything, BLE a thinned preview

EXG_EMG = 1                 # exg: WiFi power sequencing only
EXG_EEG = 2
EXG_NONE = 3

BOARD_CONFIG_OK = 1
BOARD_CONFIG_BUSY = 2       # a stream is running, medium unchanged
BOARD_CONFIG_HW_MISSING = 3 # no SD card / bring-up failed / WiFi<->SD pin conflict
BOARD_CONFIG_NOT_COMPILED = 4

# Combined EMG + IMU start/stop, one sync barrier on the board.
# EMG + US + IMU: send the WULPUS sequence first, then this.
#   START: [53, ads_config(5)]   STOP: [54]
START_EMG_IMU_STREAMING = 53
STOP_EMG_IMU_STREAMING = 54

# Sense-Trigger (sensors/sense_trigger/, external sync I/O e.g. OptiTrack
# eSync2). 44-51 are taken by mmWave, 52 by SET_BOARD_CONFIG, 53/54 by EMG + IMU.
# Payload bytes are 1-based, never 0x00 (see
# interface_biogapultra_sense_trigger.py):
#   START: [57, edge, (trigger)]   STOP: [58, (trigger)]
# Sense packets use header 0x58 / trailer 0x59.
START_SENSE_STREAMING = 57
STOP_SENSE_STREAMING = 58

# Deliberately NOT 250/251 (0xFA/0xFB):
# sensors/wulpus/wulpus_appl.c treats those values as protocol-internal
# "new config" / "restart" markers embedded in raw MSP430 config bytes
# forwarded through the same dispatcher.
#
# A WULPUS config fragment legitimately starting with 250 or 251 could
# otherwise be intercepted as one of these commands instead of reaching
# wulpus_set_msp_config().
START_DUMMY_STREAMING = 243
STOP_DUMMY_STREAMING = 244
ESP_STOP_COMMAND = 245

# SD write-path isolation test (sd_card_appl.c's "SD write-path isolation
# test" section): pushes fixed-size dummy chunks straight into the SD write
# pipeline, independent of any real or dummy sensor. START_SD_FILL_TEST
# optionally takes a 2-byte NUL-free-encoded period (ms) as data[1:3] (see
# interface_biogapultra_sdfilltest.py's _encodePeriod() -- NOT plain
# little-endian, a payload byte of 0x00 was found to make the whole BLE
# command vanish before reaching the nRF); if omitted, the firmware
# defaults to SD_FILL_TEST_DEFAULT_PERIOD_MS.
START_SD_FILL_TEST = 246
STOP_SD_FILL_TEST = 247
SET_SD_FILL_PERIOD_MS = 248