"""
BioGAP SD card session reader (session_XX.bin from the nRF SD shield).

- Modalities detected from the packets in the file: EMG (EXG), ultrasound
  (WULPUS), board IMU, Sense-Trigger
- Rates estimated from the nRF timestamps (EMG fs snapped to the ADS1298 rates),
  every one overridable on the command line
- Signal names as in the BioGUI biogapultra interfaces (emg_A/emg_B, acc/gyro,
  sense_ts, ...), see interface_biogapultra_emg_wulpus_pro_optitrack.py
- Plots: one shared nRF time axis across all windows, Sense edges strip on top,
  EMG A/B with raw / high-pass / high-pass + notch, US M-mode per tx_rx_id +
  A-scan (BioGUI post-run processing), board IMU

Usage
-----
    python utils/sd_loader.py D:\\session_05.bin          # report + plots
    python utils/sd_loader.py D:\\                        # latest session_*.bin
    python utils/sd_loader.py D:\\session_05.bin --no-plot --export out.npz
    python utils/sd_loader.py D:\\session_05.bin --bio run_preview_xxx.bio --no-plot
        # integrity: every .bio packet found on SD by timestamp, same counter/samples

    from utils.sd_loader import load_sd_session
    sd = load_sd_session("D:/session_05.bin")
    sd.modalities                     # e.g. ["emg", "us", "imu", "sense"]
    sd.signals["emg_A"]["data"]       # (n, 8) uV, sd.signals["emg_A"]["fs"]
    sd.signals["emg_A"]["t"]          # (n,) nRF time [s]

File format (firmware src_NRF, feature/sd-card-nrf)
---------------------------------------------------
- 512 B header "SESSION START\\n" + zero padding, then packets back to back:

| Stream | Header | Tailer | Size  | Layout                                                     |
|--------|--------|--------|-------|------------------------------------------------------------|
| EXG    | 0x55   | 0xAA   | 211   | [1:3] cnt u16, [3:7] ts u32 (1st sample), 4 x 50 B samples |
| WULPUS | 0xCC   | 0xDD   | 815   | [1:3] cnt u16, [3:7] ts u32, [7:811] 4 x 201 B SPI payload |
| IMU    | 0x56   | 0x57   | 236   | [1:3] cnt u16, [3:7] ts u32, 19 x 12 B samples (BE int16)  |
| SENSE  | 0x58   | 0x59   | 211   | [1:3] cnt u16, [3] N events, [4:204] 40 x (ts u32, lvl u8) |
|        |        |        | (205) | (pre-2026-11-25 firmware)                                  |

- Timestamps: nRF clock, us, uint32 (wraps every ~71.6 min)
- Sample i of a packet at ts + i / fs (EXG, IMU)
- WULPUS SPI payload: [0] SOF, [1] tx_rx_id, [2:4] acq_nr u16, [4:804] RF int16 LE
  (first n_us samples = US, then 3 accelerometer samples if --us-imu)
- Known fw bug: the 1st EXG packet may carry the previous session's ts ->
  excluded from the timing stats

Requirements: numpy, scipy, matplotlib
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

# ── File format ───────────────────────────────────────────────────────────────

SESSION_WELCOME = b"SESSION START\n"
SESSION_HEADER_SIZE = 512

EXG_SAMPLES_PER_PKT = 4
EXG_SAMPLE_BYTES = 50
EXG_N_CH = 8
EXG_DATA_OFF = 7
ADS_RATES = (250.0, 500.0, 1000.0, 2000.0, 4000.0)

WULPUS_SPI_OFF = 7
WULPUS_SPI_BYTES = 4 * 201
WULPUS_RF_OFF = 4
WULPUS_N_RF = (WULPUS_SPI_BYTES - WULPUS_RF_OFF) // 2   # 400 int16
WULPUS_N_IMU = 3

IMU_SAMPLES_PER_PKT = 19
IMU_ACC_SCALE = 0.244    # mg/LSB at +-8 g
IMU_GYRO_SCALE = 0.070   # dps/LSB at +-2000 dps

SENSE_EVTS_PER_PKT = 40
SENSE_EVT_SIZE = 5
SENSE_COUNT_OFF = 3
SENSE_EVT_OFF = 4

TS_WRAP = 1 << 32
CNT_WRAP = 1 << 16

# stream -> BioGUI modality tick
MODALITY = {"EXG": "emg", "WULPUS": "us", "IMU": "imu", "SENSE": "sense"}


@dataclass(frozen=True)
class PacketSpec:
    name: str
    header: int
    tailer: int
    size: int


SPECS = [
    PacketSpec("EXG", 0x55, 0xAA, 211),
    PacketSpec("WULPUS", 0xCC, 0xDD, 815),
    PacketSpec("IMU", 0x56, 0x57, 236),
    PacketSpec("SENSE", 0x58, 0x59, 211),
    PacketSpec("SENSE", 0x58, 0x59, 205),
]


# ── Reading / splitting ───────────────────────────────────────────────────────

def resolve_session_path(path: str | Path) -> Path:
    """File as-is; folder/drive -> highest-numbered session_*.bin in it."""
    path = Path(path)
    if path.is_file():
        return path
    files = sorted(path.glob("session_*.bin"), key=lambda p: int(re.findall(r"\d+", p.stem)[-1]))
    if not files:
        raise FileNotFoundError(f"No session_*.bin in {path}")
    return files[-1]


def split_packets(buf: bytes) -> tuple[dict[str, np.ndarray], int]:
    """Byte-scan for header+tailer pairs -> ({stream: (n, size) uint8}, unparsed bytes)."""
    by_header: dict[int, list[PacketSpec]] = {}
    for s in SPECS:
        by_header.setdefault(s.header, []).append(s)

    offsets: dict[tuple[str, int], list[int]] = {}
    n, i, unparsed = len(buf), 0, 0
    while i < n:
        for s in by_header.get(buf[i], ()):
            if i + s.size <= n and buf[i + s.size - 1] == s.tailer:
                offsets.setdefault((s.name, s.size), []).append(i)
                i += s.size
                break
        else:
            unparsed += 1
            i += 1

    arr = np.frombuffer(buf, dtype=np.uint8)
    parts: dict[str, list[tuple[np.ndarray, np.ndarray]]] = {}
    for (name, size), offs in offsets.items():
        o = np.asarray(offs)
        parts.setdefault(name, []).append((o, arr[o[:, None] + np.arange(size)]))

    out: dict[str, np.ndarray] = {}
    for name, p in parts.items():
        if len(p) == 1:
            out[name] = p[0][1]
        else:   # SENSE 211 + 205: merge in file order, common prefix
            min_size = min(x[1].shape[1] for x in p)
            offs = np.concatenate([x[0] for x in p])
            pk = np.concatenate([x[1][:, :min_size] for x in p])
            out[name] = pk[np.argsort(offs)]
    return out, unparsed


# ── Decoding ──────────────────────────────────────────────────────────────────

def u16(pk: np.ndarray, off: int) -> np.ndarray:
    return pk[:, off].astype(np.uint32) | (pk[:, off + 1].astype(np.uint32) << 8)


def u32(pk: np.ndarray, off: int) -> np.ndarray:
    return (pk[:, off].astype(np.uint64) | (pk[:, off + 1].astype(np.uint64) << 8)
            | (pk[:, off + 2].astype(np.uint64) << 16) | (pk[:, off + 3].astype(np.uint64) << 24))


def ads_scale_uv(gain: int, vref: float = 2.5, nbit: int = 24) -> float:
    return vref / (gain * (2 ** (nbit - 1) - 1)) * 1e6


def decode_exg(pk: np.ndarray, gain: int) -> dict[str, np.ndarray]:
    n = len(pk)
    raw = pk[:, EXG_DATA_OFF:EXG_DATA_OFF + EXG_SAMPLES_PER_PKT * EXG_SAMPLE_BYTES]
    raw = raw.reshape(n, EXG_SAMPLES_PER_PKT, EXG_SAMPLE_BYTES)[:, :, :2 * EXG_N_CH * 3]
    raw = raw.reshape(n, EXG_SAMPLES_PER_PKT, 2, EXG_N_CH, 3).astype(np.int32)
    val = (raw[..., 0] << 16) | (raw[..., 1] << 8) | raw[..., 2]      # 24-bit BE
    val = np.where(val >= 0x800000, val - 0x1000000, val).astype(np.float32) * ads_scale_uv(gain)
    return {"emg_A": val[:, :, 0, :].reshape(-1, EXG_N_CH), "emg_B": val[:, :, 1, :].reshape(-1, EXG_N_CH),
            "counter": u16(pk, 1), "ts": u32(pk, 3)}


def decode_wulpus(pk: np.ndarray, n_us: int | None, imu: bool) -> dict[str, np.ndarray]:
    spi = pk[:, WULPUS_SPI_OFF:WULPUS_SPI_OFF + WULPUS_SPI_BYTES]
    rf_all = np.ascontiguousarray(spi[:, WULPUS_RF_OFF:WULPUS_RF_OFF + 2 * WULPUS_N_RF]).view("<i2")
    n_us = n_us or (WULPUS_N_RF - (WULPUS_N_IMU if imu else 0))
    out = {"counter": u16(pk, 1), "ts": u32(pk, 3), "tx_rx_id": spi[:, 1].copy(),
           "acq_nr": u16(spi, 2), "rf": rf_all[:, :n_us]}
    if imu:
        out["imu"] = rf_all[:, n_us:n_us + WULPUS_N_IMU]
    return out


def decode_imu(pk: np.ndarray) -> dict[str, np.ndarray]:
    raw = np.ascontiguousarray(pk[:, 7:7 + IMU_SAMPLES_PER_PKT * 12]).view(">i2").reshape(-1, 6)
    return {"acc": raw[:, :3].astype(np.float32) * IMU_ACC_SCALE,
            "gyro": raw[:, 3:].astype(np.float32) * IMU_GYRO_SCALE,
            "counter": u16(pk, 1), "ts": u32(pk, 3)}


def decode_sense(pk: np.ndarray) -> dict[str, np.ndarray]:
    count = np.minimum(pk[:, SENSE_COUNT_OFF], SENSE_EVTS_PER_PKT)
    slots = pk[:, SENSE_EVT_OFF:SENSE_EVT_OFF + SENSE_EVTS_PER_PKT * SENSE_EVT_SIZE]
    slots = slots.reshape(len(pk), SENSE_EVTS_PER_PKT, SENSE_EVT_SIZE)
    ev = slots[np.arange(SENSE_EVTS_PER_PKT)[None, :] < count[:, None]]
    ts = (ev[:, 0].astype(np.uint64) | (ev[:, 1].astype(np.uint64) << 8)
          | (ev[:, 2].astype(np.uint64) << 16) | (ev[:, 3].astype(np.uint64) << 24))
    return {"ts": ts, "level": ev[:, 4].copy(), "pkt_counter": u16(pk, 1), "pkt_n_events": count}


# ── Time base / rate estimation ───────────────────────────────────────────────

def wrap_diff(x: np.ndarray, wrap: int) -> np.ndarray:
    return (np.diff(x.astype(np.int64)) % wrap).astype(np.int64)


def to_seconds(ts: np.ndarray) -> np.ndarray:
    """Unwrapped nRF time [s] (t0 = nRF clock 0, same for every stream)."""
    if len(ts) == 0:
        return np.empty(0)
    return (np.concatenate([[0], np.cumsum(wrap_diff(ts, TS_WRAP))]) + int(ts[0])) / 1e6


def median_dt_us(ts: np.ndarray, skip_first: bool = False) -> float | None:
    dt = wrap_diff(ts, TS_WRAP)
    if skip_first:
        dt = dt[1:]
    return float(np.median(dt)) if len(dt) else None


def estimate_exg_fs(ts: np.ndarray) -> float | None:
    """4 samples per packet; snapped to the nearest ADS1298 rate if within 10 %."""
    d = median_dt_us(ts, skip_first=True)
    if not d:
        return None
    fs = EXG_SAMPLES_PER_PKT * 1e6 / d
    near = min(ADS_RATES, key=lambda r: abs(r - fs))
    return near if abs(near - fs) / near < 0.10 else fs


# ── Session ───────────────────────────────────────────────────────────────────

@dataclass
class SdFile:
    """
    Parsed SD session.

    - signals: name -> {"data", "fs", "t"} (BioGUI interface names)
    - modalities: BioGUI ticks found in the file ("emg", "us", "imu", "sense")
    - streams: raw decoded packets per stream (counters, timestamps, ...)
    - params: estimated/overridden rates (exg_fs, us_prr, imu_odr, sense_rate)
    """
    path: Path
    signals: dict[str, dict] = field(default_factory=dict)
    modalities: list[str] = field(default_factory=list)
    streams: dict[str, dict] = field(default_factory=dict)
    params: dict[str, float | None] = field(default_factory=dict)
    unparsed: int = 0


def load_sd_session(path: str | Path, ads_gain: int = 6, exg_fs: float | None = None,
                    us_prr: float | None = None, us_samples: int | None = None, us_imu: bool = False,
                    imu_odr: float | None = None) -> SdFile:
    """Read a session_XX.bin (or the latest one in a folder); rates estimated unless given."""
    path = resolve_session_path(path)
    data = path.read_bytes()
    if not data.startswith(SESSION_WELCOME):
        print(f"WARNING: unexpected session header {data[:14]!r}")
    pk, unparsed = split_packets(data[SESSION_HEADER_SIZE:])
    sd = SdFile(path=path, unparsed=unparsed)

    if "EXG" in pk:
        e = decode_exg(pk["EXG"], ads_gain)
        fs = exg_fs or estimate_exg_fs(e["ts"])
        t_pkt = to_seconds(e["ts"])
        t = (t_pkt[:, None] + np.arange(EXG_SAMPLES_PER_PKT)[None, :] / fs).ravel() if fs else None
        for b in ("emg_A", "emg_B"):
            sd.signals[b] = {"data": e[b], "fs": fs, "t": t}
        sd.signals["emg_counter"] = {"data": e["counter"], "fs": None, "t": t_pkt}
        sd.signals["emg_timestamp"] = {"data": e["ts"], "fs": None, "t": t_pkt}
        sd.streams["EXG"] = e
        sd.params["exg_fs"] = fs

    if "WULPUS" in pk:
        w = decode_wulpus(pk["WULPUS"], us_samples, us_imu)
        d = median_dt_us(w["ts"])
        prr = us_prr or (1e6 / d if d else None)
        t = to_seconds(w["ts"])
        sd.signals["us"] = {"data": w["rf"], "fs": prr, "t": t}
        sd.signals["tx_rx_id"] = {"data": w["tx_rx_id"], "fs": prr, "t": t}
        sd.signals["acquisition_number"] = {"data": w["acq_nr"], "fs": prr, "t": t}
        if us_imu:
            sd.signals["imu"] = {"data": w["imu"], "fs": prr, "t": t}
        sd.streams["WULPUS"] = w
        sd.params["us_prr"] = prr

    if "IMU" in pk:
        im = decode_imu(pk["IMU"])
        d = median_dt_us(im["ts"])
        odr = imu_odr or (IMU_SAMPLES_PER_PKT * 1e6 / d if d else None)
        t_pkt = to_seconds(im["ts"])
        t = (t_pkt[:, None] + np.arange(IMU_SAMPLES_PER_PKT)[None, :] / odr).ravel() if odr else None
        sd.signals["acc"] = {"data": im["acc"], "fs": odr, "t": t}
        sd.signals["gyro"] = {"data": im["gyro"], "fs": odr, "t": t}
        sd.signals["imu_counter"] = {"data": im["counter"], "fs": None, "t": t_pkt}
        sd.signals["imu_timestamp"] = {"data": im["ts"], "fs": None, "t": t_pkt}
        sd.streams["IMU"] = im
        sd.params["imu_odr"] = odr

    if "SENSE" in pk:
        s = decode_sense(pk["SENSE"])
        d = median_dt_us(s["ts"])
        t = to_seconds(s["ts"])
        sd.signals["sense_ts"] = {"data": s["ts"], "fs": None, "t": t}
        sd.signals["sense_level"] = {"data": s["level"], "fs": None, "t": t}
        sd.streams["SENSE"] = s
        sd.params["sense_rate"] = 1e6 / d if d else None

    sd.modalities = [MODALITY[k] for k in ("EXG", "WULPUS", "IMU", "SENSE") if k in pk]
    return sd


# ── Report ────────────────────────────────────────────────────────────────────

def counter_check(cnt: np.ndarray) -> tuple[int, int]:
    """-> (lost packets from forward jumps, number of non-+1 steps)."""
    if len(cnt) < 2:
        return 0, 0
    d = wrap_diff(cnt, CNT_WRAP)
    gaps = d[d != 1]
    return int(np.sum(gaps[(gaps > 1) & (gaps < CNT_WRAP // 2)] - 1)), len(gaps)


def print_report(sd: SdFile) -> None:
    print(f"File: {sd.path}")
    print(f"Modalities: {', '.join(sd.modalities) or 'none'}; unparsed bytes: {sd.unparsed}")
    for name, st in sd.streams.items():
        cnt = st.get("counter", st.get("pkt_counter"))
        lost, gaps = counter_check(cnt)
        dt = wrap_diff(st["ts"], TS_WRAP)
        if name == "EXG":
            dt = dt[1:]   # stale 1st packet
        line = f"  {name:6s} packets {len(cnt):6d}, counter gaps {gaps} (lost ~{lost})"
        if len(dt):
            line += f", dt us median {np.median(dt):.0f} max {dt.max()}"
        print(line)
    p = sd.params
    rates = []
    if p.get("exg_fs"):
        rates.append(f"EMG {p['exg_fs']:g} Hz")
    if p.get("us_prr"):
        n_ids = len(np.unique(sd.streams["WULPUS"]["tx_rx_id"]))
        rates.append(f"US {p['us_prr']:.1f} frames/s ({n_ids} tx_rx_ids)")
    if p.get("imu_odr"):
        rates.append(f"IMU {p['imu_odr']:.1f} Hz")
    if p.get("sense_rate"):
        rates.append(f"Sense {p['sense_rate']:.1f} edges/s")
    print("Rates (from timestamps): " + ", ".join(rates))


# ── SD vs BLE .bio integrity ──────────────────────────────────────────────────

# stream -> (.bio timestamp, .bio counter, extra per-packet fields, .bio sample signals)
BIO_KEYS = {
    "EXG": ("emg_timestamp", "emg_counter", {}, ("emg_A", "emg_B")),
    "WULPUS": ("wulpus_timestamp", "wulpus_counter",
               {"acquisition_number": "acq_nr", "tx_rx_id": "tx_rx_id"}, ()),
    "IMU": ("imu_timestamp", "imu_counter", {}, ("acc", "gyro")),
}
SAMPLES_PER_PKT = {"EXG": EXG_SAMPLES_PER_PKT, "IMU": IMU_SAMPLES_PER_PKT}


def compare_with_bio(sd: SdFile, bio_path: str | Path) -> bool:
    """
    Check a BioGUI .bio (BLE or BLE preview) against the SD session by nRF timestamps.

    - Per stream: every .bio packet timestamp must exist on SD
      (the preview may be thinned -> SD can hold more, not less)
    - Matched packets: counter (+ acq_nr / tx_rx_id for US) must be equal
    - EMG / IMU: samples of matched packets must be equal (float tolerance)
    - Sense: event timestamps of the .bio found on SD
    -> True if everything in the .bio is found unchanged on SD
    """
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from bio_loader import load_bio_file

    bio = load_bio_file(bio_path).signals
    print(f"\nIntegrity: {Path(bio_path).name} (BLE) vs {sd.path.name} (SD), matched by nRF timestamp")
    ok_all, n_checked = True, 0

    for stream, (k_ts, k_cnt, extra, sample_keys) in BIO_KEYS.items():
        if k_ts not in bio:
            continue
        if stream not in sd.streams:
            print(f"  {stream:6s} in .bio but not on SD -> FAIL")
            ok_all = False
            continue
        n_checked += 1
        st = sd.streams[stream]
        b_ts = bio[k_ts]["data"].ravel().astype(np.int64)
        s_ts = st["ts"].astype(np.int64)
        # first index of each SD timestamp (stale 1st packet can repeat a ts)
        order = np.argsort(s_ts, kind="stable")
        pos = np.searchsorted(s_ts[order], b_ts)
        pos = np.minimum(pos, len(s_ts) - 1)
        found = s_ts[order][pos] == b_ts
        idx = order[pos]                       # SD packet index per .bio packet
        n_b, n_f = len(b_ts), int(found.sum())

        checks = []
        cnt_eq = bio[k_cnt]["data"].ravel().astype(np.int64)[found] == st["counter"].astype(np.int64)[idx[found]]
        checks.append(("counter", int(cnt_eq.sum())))
        for k_bio, k_sd in extra.items():
            eq = bio[k_bio]["data"].ravel().astype(np.int64)[found] == st[k_sd].astype(np.int64)[idx[found]]
            checks.append((k_bio, int(eq.sum())))
        spp = SAMPLES_PER_PKT.get(stream)
        for k in sample_keys:
            b = bio[k]["data"]
            s = sd.signals[k]["data"]
            n_pk = min(len(b) // spp, n_b)
            fb = np.flatnonzero(found[:n_pk])
            bi = (fb[:, None] * spp + np.arange(spp)).ravel()
            si = (idx[fb][:, None] * spp + np.arange(spp)).ravel()
            same = np.isclose(b[bi], s[si], rtol=1e-5, atol=1e-3).all(axis=1).reshape(-1, spp).all(axis=1)
            checks.append((f"{k} samples", int(same.sum())))

        good = n_f == n_b and all(c == n_f for _, c in checks)
        ok_all &= good
        detail = ", ".join(f"{name} {c}/{n_f}" for name, c in checks)
        print(f"  {stream:6s} {n_f}/{n_b} .bio timestamps matched on SD (SD has {len(s_ts)}); "
              f"{detail} -> {'OK' if good else 'FAIL'}")

    if "sense_ts" in bio and "SENSE" in sd.streams:
        n_checked += 1
        b_ts = bio["sense_ts"]["data"].ravel().astype(np.int64)
        n_f = int(np.isin(b_ts, sd.streams["SENSE"]["ts"].astype(np.int64)).sum())
        ok_all &= n_f == len(b_ts)
        print(f"  SENSE  {n_f}/{len(b_ts)} .bio event timestamps matched on SD "
              f"-> {'OK' if n_f == len(b_ts) else 'FAIL'}")

    if n_checked == 0:
        print("  no common stream found -> FAIL")
        return False
    print(f"Integrity: {'PASS' if ok_all else 'FAIL'}")
    return ok_all


# ── Plots ─────────────────────────────────────────────────────────────────────

TIME_LABEL = "nRF time [s]"
EMG_MODES = ("raw", "high-pass", "high-pass + notch")
US_MODES = ("raw", "filtered", "envelope", "log envelope")


class TimeLink:
    """Shared time axis across figures: zoom/pan anywhere re-draws every view."""

    def __init__(self):
        self.master = None
        self.views: list = []
        self.figs: set = set()
        self._busy = False

    def add_axes(self, ax) -> None:
        if self.master is None:
            self.master = ax
        else:
            ax.sharex(self.master)
        ax.callbacks.connect("xlim_changed", self._changed)
        self.figs.add(ax.figure)

    def add_view(self, view) -> None:
        self.views.append(view)

    def _changed(self, ax) -> None:
        if self._busy:
            return
        self._busy = True
        try:
            for v in self.views:
                v.update()
            for f in self.figs:
                f.canvas.draw_idle()
        finally:
            self._busy = False


class SenseStrip:
    """Sense edges as up-arrows; edge rate per bin when too many are in view."""

    def __init__(self, ax, t_ev: np.ndarray, max_arrows: int = 1500, n_bins: int = 400):
        from matplotlib.collections import LineCollection

        self.ax, self.t, self.max_arrows, self.n_bins = ax, np.asarray(t_ev), max_arrows, n_bins
        self.stems = LineCollection([], colors="C3", lw=0.7)
        ax.add_collection(self.stems)
        (self.heads,) = ax.plot([], [], "^", color="C3", ms=5)
        (self.rate,) = ax.plot([], [], "-", color="C3", lw=0.8)

    def update(self) -> None:
        x0, x1 = self.ax.get_xlim()
        tt = self.t[int(np.searchsorted(self.t, x0)):int(np.searchsorted(self.t, x1, side="right"))]
        if len(tt) <= self.max_arrows:
            self.stems.set_segments([[(x, 0.0), (x, 0.8)] for x in tt])
            self.heads.set_data(tt, np.full(len(tt), 0.8))
            self.rate.set_data([], [])
            self.ax.set_ylim(0, 1.05)
            self.ax.set_yticks([])
            self.ax.set_ylabel(f"sense\n({len(tt)})", rotation=0, ha="right", va="center")
        else:
            hist, edges = np.histogram(tt, bins=self.n_bins, range=(x0, x1))
            r = hist / (edges[1] - edges[0])
            self.stems.set_segments([])
            self.heads.set_data([], [])
            self.rate.set_data(np.repeat(edges, 2)[1:-1], np.repeat(r, 2))
            self.ax.set_ylim(0, max(float(r.max()) * 1.2, 1.0))
            self.ax.set_ylabel("sense\nedges/s", rotation=0, ha="right", va="center")


def column_figure(n_rows: int, title: str, sense_t, link: TimeLink, figsize: tuple, left: float = 0.1):
    """Single-column figure on the shared time axis, Sense strip on top if present."""
    import matplotlib.pyplot as plt

    has_sense = sense_t is not None and len(sense_t) > 0
    ratios = ([0.45] if has_sense else []) + [1.0] * n_rows
    fig, axs = plt.subplots(len(ratios), 1, figsize=figsize, squeeze=False,
                            gridspec_kw={"height_ratios": ratios, "hspace": 0.12})
    axs = list(axs[:, 0])
    for ax in axs:
        link.add_axes(ax)
    for ax in axs[:-1]:
        ax.tick_params(labelbottom=False)
    axs[-1].set_xlabel(TIME_LABEL)
    fig.subplots_adjust(left=left, right=0.98, top=0.94, bottom=0.06)
    if has_sense:
        link.add_view(SenseStrip(axs[0], sense_t))
        axs = axs[1:]
    fig.suptitle(title)
    return fig, axs


class DecimatedLines:
    """Visible range only; min/max per bin above max_points (spikes stay visible)."""

    def __init__(self, axes: list, x: np.ndarray, ys: list[np.ndarray], max_points: int):
        self.axes, self.x, self.ys, self.max_points = axes, x, ys, max_points
        self.lines = [ax.plot([], [], lw=0.6)[0] for ax in axes]

    def set_ys(self, ys: list[np.ndarray]) -> None:
        self.ys = ys
        self.update()

    def update(self) -> None:
        x0, x1 = self.axes[0].get_xlim()
        i0 = max(int(np.searchsorted(self.x, x0)) - 1, 0)
        i1 = min(int(np.searchsorted(self.x, x1)) + 1, len(self.x))
        n, nb = i1 - i0, self.max_points // 2
        for ax, line, y in zip(self.axes, self.lines, self.ys):
            if n <= self.max_points:
                line.set_data(self.x[i0:i1], y[i0:i1])
            else:
                step = n // nb
                seg = y[i0:i0 + nb * step].reshape(nb, step)
                yy = np.empty(2 * nb, dtype=y.dtype)
                yy[0::2], yy[1::2] = seg.min(axis=1), seg.max(axis=1)
                line.set_data(np.repeat(self.x[i0:i0 + nb * step:step], 2), yy)
            ax.relim()
            ax.autoscale_view(scalex=False)


class EmgView:
    """8-channel EMG, filter radio (raw / HP / HP + notch) + HP / notch text boxes; display only."""

    def __init__(self, title: str, x: np.ndarray, y: np.ndarray, fs: float, hp_hz: float,
                 notch_hz: float, max_points: int, sense_t, link: TimeLink):
        from matplotlib.widgets import RadioButtons, TextBox

        self.title, self.y, self.fs = title, y, fs
        self.hp_hz, self.notch_hz, self.mode = hp_hz, notch_hz, "high-pass"
        self.fig, axs = column_figure(EXG_N_CH, title, sense_t, link, (13, 9.5), left=0.17)
        self.lines = DecimatedLines(axs, x, self._filtered(), max_points)
        link.add_view(self.lines)
        for ch, ax in enumerate(axs):
            ax.set_ylabel(f"ch{ch + 1}")
        self.radio = RadioButtons(self.fig.add_axes([0.005, 0.62, 0.13, 0.14]), EMG_MODES,
                                  active=EMG_MODES.index(self.mode))
        self.radio.on_clicked(self._on_mode)
        self.tb_hp = TextBox(self.fig.add_axes([0.07, 0.55, 0.06, 0.04]), "HP [Hz] ", initial=f"{hp_hz:g}")
        self.tb_hp.on_submit(self._on_hp)
        self.tb_notch = TextBox(self.fig.add_axes([0.07, 0.49, 0.06, 0.04]), "notch [Hz] ",
                                initial=f"{notch_hz:g}")
        self.tb_notch.on_submit(self._on_notch)
        self._set_title()

    def _set_title(self) -> None:
        f = {"raw": "raw, mean removed", "high-pass": f"high-pass {self.hp_hz:g} Hz",
             "high-pass + notch": f"high-pass {self.hp_hz:g} Hz + notch {self.notch_hz:g} Hz"}[self.mode]
        self.fig.suptitle(f"{self.title} ({self.fs:g} Hz) [uV, {f}]")

    def _filtered(self) -> list[np.ndarray]:
        from scipy import signal as ss

        y = self.y.astype(np.float64)
        nyq = self.fs / 2
        if self.mode != "raw" and 0 < self.hp_hz < nyq:
            y = ss.sosfiltfilt(ss.butter(4, self.hp_hz, btype="highpass", fs=self.fs, output="sos"), y, axis=0)
        else:
            y = y - y.mean(axis=0)
        if self.mode == "high-pass + notch" and 0 < self.notch_hz < nyq:
            b, a = ss.iirnotch(self.notch_hz, 30.0, fs=self.fs)
            y = ss.filtfilt(b, a, y, axis=0)
        return [y[:, ch].astype(np.float32) for ch in range(EXG_N_CH)]

    def _refresh(self) -> None:
        self.lines.set_ys(self._filtered())
        self._set_title()
        self.fig.canvas.draw_idle()

    def _on_mode(self, label: str) -> None:
        self.mode = label
        self._refresh()

    def _on_hp(self, text: str) -> None:
        try:
            self.hp_hz = float(text)
        except ValueError:
            return
        if self.mode != "raw":
            self._refresh()

    def _on_notch(self, text: str) -> None:
        try:
            self.notch_hz = float(text)
        except ValueError:
            return
        if self.mode == "high-pass + notch":
            self._refresh()


class UsProcessor:
    """BioGUI post-run US processing: Remez band-pass (31 taps, f_tx +- 22.5 %), filtfilt, |hilbert|."""

    def __init__(self, f_tx: float, fs_adc: float, dyn_range_db: float,
                 bw_fraction: float = 0.45, n_taps: int = 31, trans_width: float = 0.2e6):
        from scipy import signal as ss

        self._ss, self.dyn_range_db, self.b = ss, dyn_range_db, None
        nyq = fs_adc / 2
        half = max(f_tx * bw_fraction / 2, 1.0)
        low, high = max(0.0, f_tx - half), min(nyq, f_tx + half)
        bands = [0.0, max(low - trans_width, 0.0), low, high, min(high + trans_width, nyq), nyq]
        if all(a < b for a, b in zip(bands, bands[1:])):
            self.b = ss.remez(n_taps, bands, [0, 1, 0], fs=fs_adc, maxiter=2500)
            self.band_txt = f"{low / 1e6:.2f}-{high / 1e6:.2f} MHz"
        else:
            self.band_txt = "band-pass disabled (invalid band)"

    def filtered(self, x: np.ndarray) -> np.ndarray:
        x = x.astype(np.float32)
        if self.b is None:
            return x
        return self._ss.filtfilt(self.b, 1, x, axis=-1, padlen=min(3 * len(self.b), x.shape[-1] - 1)).astype(np.float32)

    def process(self, x: np.ndarray, mode: str) -> np.ndarray:
        if mode == "raw":
            return x.astype(np.float32)
        f = self.filtered(x)
        if mode == "filtered":
            return f
        env = np.abs(self._ss.hilbert(f, axis=-1)).astype(np.float32)
        if mode == "envelope":
            return env
        peak = env.max(axis=-1, keepdims=True)
        peak[peak <= 0] = 1.0
        with np.errstate(divide="ignore"):
            return np.clip(20 * np.log10(env / peak), -self.dyn_range_db, 0.0)


def mode_display(mode: str, data: np.ndarray, dyn_range_db: float) -> tuple[str, float, float]:
    if mode == "log envelope":
        return "gray", -dyn_range_db, 0.0
    if mode == "envelope":
        return "gray", 0.0, float(np.percentile(data, 99.5)) or 1.0
    c = float(np.percentile(np.abs(data), 99.5)) or 1.0
    return "seismic", -c, c


class UltrasoundView:
    """M-mode per tx_rx_id (view-dependent processing) + A-scan on click."""

    def __init__(self, w: dict, t: np.ndarray, proc: UsProcessor, max_cols: int, sense_t, link: TimeLink):
        import matplotlib.pyplot as plt
        from matplotlib.widgets import RadioButtons

        self.proc, self.max_cols, self.mode = proc, max_cols, "envelope"
        self.rf, self.t, self.acq = w["rf"], t, w["acq_nr"]
        self.ids = np.unique(w["tx_rx_id"])
        self.sel = {i: np.flatnonzero(w["tx_rx_id"] == i) for i in self.ids}
        self.ns = self.rf.shape[1]

        ncol = min(len(self.ids), 4)
        nrow = int(np.ceil(len(self.ids) / ncol))
        off = 1 if sense_t is not None and len(sense_t) > 0 else 0
        self.fig = plt.figure(figsize=(4 * ncol + 3, 3 * nrow + 1.5 + 0.6 * off))
        gs = self.fig.add_gridspec(nrow + off, ncol, height_ratios=[0.25] * off + [1.0] * nrow,
                                   left=0.16, right=0.98, top=0.9, bottom=0.08, hspace=0.35)
        self.fig.suptitle(f"Ultrasound M-mode per tx_rx_id (click: A-scan) -- band-pass {proc.band_txt}")
        if off:
            sax = self.fig.add_subplot(gs[0, :])
            link.add_axes(sax)
            sax.tick_params(labelbottom=False)
            link.add_view(SenseStrip(sax, sense_t))
        self.ims, self.ax_to_id, first = {}, {}, None
        for k, tid in enumerate(self.ids):
            ax = self.fig.add_subplot(gs[off + k // ncol, k % ncol])
            link.add_axes(ax)
            if first is None:
                first = ax
            else:
                ax.sharey(first)
            ax.set_autoscale_on(False)
            self.ims[tid] = ax.imshow(np.zeros((self.ns, 2)), aspect="auto", origin="upper", interpolation="nearest")
            ax.set_title(f"tx_rx_id {tid} ({len(self.sel[tid])} frames)", fontsize=9)
            ax.set_ylabel("sample")
            ax.set_ylim(self.ns, 0)
            if k + ncol >= len(self.ids):
                ax.set_xlabel(TIME_LABEL)
            self.ax_to_id[ax] = tid
        self.ax0 = first

        self.radio = RadioButtons(self.fig.add_axes([0.01, 0.4, 0.11, 0.2]), US_MODES,
                                  active=US_MODES.index(self.mode))
        self.radio.on_clicked(self.set_mode)
        self.fig_a, self.ax_a = plt.subplots(figsize=(10, 4))
        self.ax_a.set_title("A-scan: click on an M-mode")
        self.cur_frame: int | None = None
        link.add_view(self)
        self.fig.canvas.mpl_connect("button_press_event", self.on_click)

    def set_mode(self, label: str) -> None:
        self.mode = label
        self.update()
        self.draw_ascan()
        self.fig.canvas.draw_idle()

    def update(self) -> None:
        x0, x1 = self.ax0.get_xlim()
        for tid, im in self.ims.items():
            idx = self.sel[tid]
            tt = self.t[idx]
            i0 = max(int(np.searchsorted(tt, x0)) - 1, 0)
            i1 = min(int(np.searchsorted(tt, x1)) + 1, len(tt))
            v = np.arange(i0, i1) if i1 - i0 <= self.max_cols else np.linspace(i0, i1 - 1, self.max_cols).astype(int)
            if len(v) == 0:
                im.set_data(np.zeros((self.ns, 2)))
                continue
            frames = idx[v]
            data = self.proc.process(self.rf[frames], self.mode)
            cmap, vmin, vmax = mode_display(self.mode, data, self.proc.dyn_range_db)
            im.set_data(data.T)
            im.set_cmap(cmap)
            im.set_clim(vmin, vmax)
            t0, t1 = self.t[frames[0]], self.t[frames[-1]]
            im.set_extent([t0, t1 if t1 > t0 else t0 + 1e-3, self.ns, 0])

    def on_click(self, ev) -> None:
        toolbar = getattr(self.fig.canvas, "toolbar", None)
        if ev.inaxes not in self.ax_to_id or (toolbar is not None and toolbar.mode):
            return
        idx = self.sel[self.ax_to_id[ev.inaxes]]
        self.cur_frame = int(idx[np.argmin(np.abs(self.t[idx] - ev.xdata))])
        self.draw_ascan()

    def draw_ascan(self) -> None:
        if self.cur_frame is None:
            return
        i, a = self.cur_frame, self.ax_a
        a.clear()
        a.plot(self.proc.process(self.rf[i:i + 1], self.mode)[0], lw=0.8, label=self.mode)
        if self.mode == "envelope":
            a.plot(self.proc.filtered(self.rf[i:i + 1])[0], lw=0.5, alpha=0.4, label="filtered")
        a.legend(loc="upper right")
        a.set_title(f"A-scan t={self.t[i]:.4f} s, acq_nr {self.acq[i]}")
        a.set_xlabel("sample")
        self.fig_a.canvas.draw_idle()


def plot_session(sd: SdFile, emg_hp: float = 20.0, emg_notch: float = 50.0, us_ftx: float = 2.25e6,
                 us_fs_adc: float = 8e6, us_dr: float = 40.0, max_cols: int = 2000,
                 max_points: int = 20000) -> None:
    """All detected modalities on one shared nRF time axis."""
    import matplotlib.pyplot as plt

    keep: list = []   # widgets must stay referenced while the windows are open
    link = TimeLink()
    sense_t = sd.signals["sense_ts"]["t"] if "sense" in sd.modalities else None

    if "emg" in sd.modalities and sd.params.get("exg_fs"):
        for b in ("emg_A", "emg_B"):
            s = sd.signals[b]
            keep.append(EmgView(b, s["t"], s["data"], s["fs"], emg_hp, emg_notch, max_points, sense_t, link))

    if "us" in sd.modalities:
        proc = UsProcessor(us_ftx, us_fs_adc, us_dr)
        keep.append(UltrasoundView(sd.streams["WULPUS"], sd.signals["us"]["t"], proc, max_cols, sense_t, link))

    if "imu" in sd.modalities and sd.params.get("imu_odr"):
        acc, gyro = sd.signals["acc"], sd.signals["gyro"]
        fig, axs = column_figure(6, f"Board IMU ({sd.params['imu_odr']:.1f} Hz)", sense_t, link, (12, 8.5))
        ys = [acc["data"][:, k] for k in range(3)] + [gyro["data"][:, k] for k in range(3)]
        link.add_view(DecimatedLines(axs, acc["t"], ys, max_points))
        for ax, lab in zip(axs, ("acc x", "acc y", "acc z", "gyro x", "gyro y", "gyro z")):
            ax.set_ylabel(f"{lab}\n[{'mg' if lab.startswith('acc') else 'dps'}]")

    if sense_t is not None and len(sd.modalities) == 1:   # Sense only
        fig, axs = column_figure(0, "Sense-Trigger edges", sense_t, link, (12, 2.5))

    if link.master is None:
        print("Nothing to plot")
        return
    spans = [(s["t"][0], s["t"][-1]) for s in sd.signals.values() if s["t"] is not None and len(s["t"])]
    link.master.set_xlim(min(a for a, _ in spans), max(b for _, b in spans))
    keep.append(link)
    plt.show()


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path", type=Path, help="session_XX.bin, or a folder/drive (-> latest session)")
    ap.add_argument("--exg-fs", type=float, help="EMG rate [Hz] (default: from timestamps)")
    ap.add_argument("--ads-gain", type=int, default=6, help="ADS1298 PGA gain, default 6")
    ap.add_argument("--emg-hp", type=float, default=20.0, help="EMG high-pass [Hz], default 20")
    ap.add_argument("--emg-notch", type=float, default=50.0, help="EMG notch [Hz], default 50")
    ap.add_argument("--us-prr", type=float, help="US frames/s (default: from timestamps)")
    ap.add_argument("--us-samples", type=int, help="US samples per frame (default: all, minus --us-imu)")
    ap.add_argument("--us-imu", action="store_true", help="WULPUS accelerometer on (3 extra samples)")
    ap.add_argument("--us-ftx", type=float, default=2.25e6, help="US transmit frequency [Hz], default 2.25e6")
    ap.add_argument("--us-fs-adc", type=float, default=8e6, help="US ADC rate [Hz], default 8e6")
    ap.add_argument("--us-dr", type=float, default=40.0, help="log-envelope dynamic range [dB], default 40")
    ap.add_argument("--imu-odr", type=float, help="board IMU ODR [Hz] (default: from timestamps)")
    ap.add_argument("--max-cols", type=int, default=2000, help="max US frames drawn per view")
    ap.add_argument("--max-points", type=int, default=20000, help="max points per line per view")
    ap.add_argument("--bio", type=Path, help="BioGUI .bio of the same recording (BLE / preview): "
                    "check that its packets are on SD, matched by timestamp")
    ap.add_argument("--no-plot", action="store_true", help="report only")
    ap.add_argument("--export", type=Path, help="save signals to this .npz")
    args = ap.parse_args()

    try:
        sd = load_sd_session(args.path, args.ads_gain, args.exg_fs, args.us_prr, args.us_samples,
                             args.us_imu, args.imu_odr)
    except FileNotFoundError as e:
        sys.exit(str(e))
    print_report(sd)
    if args.bio:
        compare_with_bio(sd, args.bio)

    if args.export:
        flat = {}
        for name, s in sd.signals.items():
            flat[name] = s["data"]
            if s["t"] is not None:
                flat[f"{name}_t"] = s["t"]
        np.savez_compressed(args.export, **flat)
        print(f"Exported: {args.export}")

    if not args.no_plot:
        plot_session(sd, args.emg_hp, args.emg_notch, args.us_ftx, args.us_fs_adc, args.us_dr,
                     args.max_cols, args.max_points)


if __name__ == "__main__":
    main()
