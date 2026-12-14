#!/usr/bin/env python3
"""
cnt2xdf.py - convert an ANT Neuro (eego) or Neuroscan .cnt recording to .xdf
so it can go through the normal XDF -> TrialData pipeline.

Output XDF contains:
  1. an EEG stream (type "EEG") with ALL amplifier channels in their original
     order (so the 0-127 EEG / 134-141 EMG index layout is preserved)
  2. a marker stream (type "Markers") built from the hardware triggers stored
     in the .cnt

Requirements:  pip install mne numpy        (MNE >= 1.9 for ANT files)
               pip install antio            (only for ANT/eego .cnt)

Usage:
  python cnt2xdf.py session.cnt                       # -> session.xdf
  python cnt2xdf.py session.cnt -o out.xdf --marker-name stimulus_stream
  python cnt2xdf.py session.cnt --unit V              # keep volts
"""
import argparse
import struct
from pathlib import Path
from xml.sax.saxutils import escape

import numpy as np


# --------------------------------------------------------------------------
# Reading the .cnt
# --------------------------------------------------------------------------
def read_cnt(path, fmt="auto"):
    import mne

    if fmt in ("auto", "ant"):
        try:
            return mne.io.read_raw_ant(path, preload=True, verbose="error"), "ant"
        except Exception as e:  # not ANT, or antio missing
            if fmt == "ant":
                raise
            ant_err = e
    try:
        return mne.io.read_raw_cnt(path, preload=True, verbose="error"), "neuroscan"
    except Exception as e:
        raise RuntimeError(
            f"Could not read {path} as ANT ({ant_err!r}) or Neuroscan ({e!r})"
        )


# --------------------------------------------------------------------------
# Minimal XDF writer (spec: https://github.com/sccn/xdf/wiki/Specifications)
# --------------------------------------------------------------------------
def _varlen(n):
    if n < 256:
        return struct.pack("<BB", 1, n)
    if n < 2**32:
        return struct.pack("<BI", 4, n)
    return struct.pack("<BQ", 8, n)


def _chunk(tag, content):
    return _varlen(len(content) + 2) + struct.pack("<H", tag) + content


def _stream_header(sid, name, stype, labels, units, ch_types, srate, fmt, source_id):
    chans = "".join(
        f"<channel><label>{escape(l)}</label><unit>{escape(u)}</unit>"
        f"<type>{escape(t)}</type></channel>"
        for l, u, t in zip(labels, units, ch_types)
    )
    xml = (
        '<?xml version="1.0"?><info>'
        f"<name>{escape(name)}</name><type>{stype}</type>"
        f"<channel_count>{len(labels)}</channel_count>"
        f"<nominal_srate>{srate}</nominal_srate>"
        f"<channel_format>{fmt}</channel_format>"
        f"<source_id>{escape(source_id)}</source_id>"
        "<version>1.1</version><created_at>0</created_at>"
        f"<desc><channels>{chans}</channels>"
        "<acquisition><origin>converted from .cnt by cnt2xdf.py</origin></acquisition>"
        "</desc></info>"
    )
    return _chunk(2, struct.pack("<I", sid) + xml.encode())


def _footer(sid, ts):
    first, last = (float(ts[0]), float(ts[-1])) if len(ts) else (0.0, 0.0)
    xml = (
        '<?xml version="1.0"?><info>'
        f"<first_timestamp>{first!r}</first_timestamp>"
        f"<last_timestamp>{last!r}</last_timestamp>"
        f"<sample_count>{len(ts)}</sample_count>"
        "<clock_offsets><offset><time>0</time><value>0</value></offset></clock_offsets>"
        "</info>"
    )
    return _chunk(6, struct.pack("<I", sid) + xml.encode())


def _clock_offset(sid):
    return _chunk(4, struct.pack("<Idd", sid, 0.0, 0.0))


def _numeric_samples(sid, ts, data, block=5000):
    """data: (n_samples, n_channels) float32."""
    n_ch = data.shape[1]
    dt = np.dtype([("tsb", "u1"), ("ts", "<f8"), ("v", "<f4", (n_ch,))])
    for i in range(0, len(ts), block):
        rec = np.empty(min(block, len(ts) - i), dtype=dt)
        rec["tsb"] = 8
        rec["ts"] = ts[i : i + block]
        rec["v"] = data[i : i + block]
        body = struct.pack("<I", sid) + _varlen(len(rec)) + rec.tobytes()
        yield _chunk(3, body)


def _string_samples(sid, ts, values):
    if not len(ts):
        return
    body = bytearray(struct.pack("<I", sid) + _varlen(len(ts)))
    for t, v in zip(ts, values):
        b = str(v).encode()
        body += struct.pack("<Bd", 8, float(t)) + _varlen(len(b)) + b
    yield _chunk(3, bytes(body))


# --------------------------------------------------------------------------
# Conversion
# --------------------------------------------------------------------------
def convert(src, dst, unit="uV", marker_name="cnt_triggers", fmt="auto",
            markers=None, raw=None):
    """markers: optional (onsets_s_from_start, values) replacing the .cnt events."""
    if raw is None:
        raw, kind = read_cnt(src, fmt)
    else:
        kind = "preloaded"
    sf = float(raw.info["sfreq"])
    data = raw.get_data().T  # (n_samples, n_ch), volts for EEG/EMG
    scale = {"V": 1.0, "mV": 1e3, "uV": 1e6}[unit]
    data = (data * scale).astype("<f4")
    labels = raw.ch_names
    ch_types = [t.upper() for t in raw.get_channel_types()]
    units = [unit] * len(labels)

    # LSL-like timestamps: seconds from recording start
    ts = np.arange(data.shape[0]) / sf

    # Hardware triggers -> annotations -> marker stream
    # (eego impedance checks are logged as events too: they are not triggers)
    if markers is not None:
        m_ts = np.asarray(markers[0], dtype=float)
        m_val = [str(v) for v in markers[1]]
    else:
        ann = raw.annotations
        keep = [i for i, d in enumerate(ann.description) if d != "impedance"]
        m_ts = np.asarray(ann.onset, dtype=float)[keep]
        m_val = [str(ann.description[i]) for i in keep]

    src_name = Path(src).stem
    with open(dst, "wb") as f:
        f.write(b"XDF:")
        f.write(_chunk(1, b'<?xml version="1.0"?><info><version>1.0</version></info>'))
        f.write(_stream_header(1, src_name, "EEG", labels, units, ch_types,
                               sf, "float32", f"cnt:{src_name}"))
        f.write(_stream_header(2, marker_name, "Markers", ["marker"], [""],
                               ["Marker"], 0, "string", f"cnt-markers:{src_name}"))
        f.write(_clock_offset(1))
        f.write(_clock_offset(2))
        for c in _numeric_samples(1, ts, data):
            f.write(c)
        for c in _string_samples(2, m_ts, m_val):
            f.write(c)
        f.write(_footer(1, ts))
        f.write(_footer(2, m_ts))

    print(f"{src} ({kind}) -> {dst}")
    print(f"  EEG stream: {len(labels)} ch @ {sf:g} Hz, {data.shape[0]} samples, unit {unit}")
    print(f"  Marker stream '{marker_name}': {len(m_ts)} events, "
          f"codes {sorted(set(m_val))[:15]}")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cnt", nargs="+", help=".cnt file(s)")
    p.add_argument("-o", "--out", help="output .xdf (single input only)")
    p.add_argument("--unit", choices=["V", "mV", "uV"], default="uV",
                   help="unit to write EEG/EMG in (match your LSL recordings)")
    p.add_argument("--marker-name", default="cnt_triggers",
                   help="name of the marker stream in the XDF")
    p.add_argument("--format", choices=["auto", "ant", "neuroscan"], default="auto")
    a = p.parse_args()
    if a.out and len(a.cnt) > 1:
        p.error("-o only works with a single input file")
    for c in a.cnt:
        convert(c, a.out or str(Path(c).with_suffix(".xdf")),
                a.unit, a.marker_name, a.format)
