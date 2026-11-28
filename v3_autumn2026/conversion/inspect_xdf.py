"""List the streams in an .xdf file, before converting it.

    python inspect_xdf.py session.xdf

Shows each stream's name, type, sampling rate, number of channels and samples,
and the channel types. Also warns when the header names fewer channels than the
data has, and when a marker stream is empty. Needs pyxdf. Read-only.
"""

import sys

import numpy as np
import pyxdf


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    streams, _ = pyxdf.load_xdf(sys.argv[1])
    for i, s in enumerate(streams):
        info = s["info"]
        data = np.asarray(s["time_series"]) if len(s["time_series"]) else np.empty((0, 0))
        n_cols = data.shape[1] if data.size else int(info["channel_count"][0])
        try:
            chans = info["desc"][0]["channels"][0]["channel"]
            types = sorted({(c.get("type") or ["<none>"])[0] for c in chans})
            n_named = len(chans)
        except (TypeError, KeyError, IndexError):
            types, n_named = ["<no channel info>"], 0
        print(f"[{i}] name={info['name'][0]!r} type={info['type'][0]!r} "
              f"srate={float(info['nominal_srate'][0]):g} format={info['channel_format'][0]} "
              f"n_ch={n_cols} samples={len(s['time_stamps'])} channel types={types}")
        if n_named and n_named != n_cols:
            print(f"    ⚠ header names {n_named} channels but the data has {n_cols} columns")
        if info["type"][0].lower() == "markers" and len(s["time_stamps"]) == 0:
            print("    ⚠ marker stream is EMPTY: markers must be rebuilt from the event log")
    names = [s["info"]["name"][0] for s in streams if s["info"]["type"][0].lower() == "markers"]
    if len(names) != len(set(names)):
        print("⚠ a marker stream appears more than once")
    if not names:
        print("⚠ no marker stream: markers must be rebuilt from the event log")
    return 0


if __name__ == "__main__":
    sys.exit(main())