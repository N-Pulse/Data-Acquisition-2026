"""Show what's inside a TrialData .npz written by xdf_to_trialdata.py.

    python inspect_trialdata.py run_emg.npz            # summary + timeline (first 40 segments)
    python inspect_trialdata.py run_emg.npz --all      # full timeline
    python inspect_trialdata.py run_emg.npz --plot                 # block 1, first channel
    python inspect_trialdata.py run_emg.npz --plot --block 5 --channel emg3
    python inspect_trialdata.py run_emg.npz --plot --window 128 175  # any time window (s)
    python inspect_trialdata.py run_emg.npz --plot --save block1.png # save instead of showing

The plot shows ONE movement block: the channel high-passed for display only
(the file is never changed), move phases shaded, markers underneath. If the
markers are right, the EMG bursts sit inside the shaded move phases.

Needs numpy (and matplotlib, optionally scipy, for --plot). Read-only.
"""

import sys
import json
import argparse

import numpy as np


def load(path: str) -> tuple[np.ndarray, np.ndarray, list[str], float, dict]:
    with np.load(path, allow_pickle=False) as f:
        meta = json.loads(str(f["metadata"]))
        return (f["signal_ch"], f["markers"], [str(c) for c in f["channel_names"]],
                float(f["sfreq"]), meta)


def describe(code: int, legend: dict) -> str:
    e = legend.get(str(int(code)), {})
    if not e:
        return "(not in legend)"
    if "arm" not in e:  # special codes: rest, start, end, ...
        return e.get("phase", "")
    move = e.get("movement") or f"movement code {e.get('movement_code')}"
    amb = "  [AMBIGUOUS]" if e.get("ambiguous") else ""
    return f"{e.get('phase', '?'):<7} {e.get('arm', '?'):<6} {e.get('baseline', '?'):<24} {move}{amb}"


def segments(markers: np.ndarray) -> list[tuple[int, int, int]]:
    """(start sample, end sample, code) for every run of a constant marker value, in time order."""
    m = markers[0]
    starts = np.r_[0, np.flatnonzero(np.diff(m)) + 1]
    ends = np.r_[starts[1:], m.size]
    return [(int(s), int(e), int(m[s])) for s, e in zip(starts, ends)]


def _phase(code: int) -> int:
    """Phase digit of a movement marker (1 cue, 3 prep, 5 move, 7 return, 9 iti), else 0."""
    return code // 10000 if code >= 10000 else 0


def _display_filter(x: np.ndarray, sfreq: float, hz: float) -> np.ndarray:
    """High-pass for viewing only. scipy if available, else subtract a moving average."""
    x = x.astype(np.float64) - np.median(x)
    if hz <= 0:
        return x
    try:
        from scipy.signal import butter, sosfiltfilt
        return sosfiltfilt(butter(4, hz, "highpass", fs=sfreq, output="sos"), x)
    except ImportError:
        w = max(3, int(sfreq / hz))
        return x - np.convolve(x, np.ones(w) / w, mode="same")


def plot_block(sig, mk, names, sfreq, legend, signal_type, args) -> None:
    import matplotlib
    if args.save:
        matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    segs = segments(mk)
    cues = [s for s, _, c in segs if _phase(c) == 1]

    if args.window:
        t0, t1 = args.window
        title = f"{t0:.0f}-{t1:.0f} s"
    else:
        if not cues:
            raise SystemExit("no cue markers found: use --window START END")
        if not 1 <= args.block <= len(cues):
            raise SystemExit(f"--block must be 1..{len(cues)} (this file has {len(cues)} blocks)")
        start = cues[args.block - 1]
        stop = cues[args.block] if args.block < len(cues) else mk.shape[1]
        t0, t1 = start / sfreq - 1.0, stop / sfreq  # 1 s before the cue
        code = int(mk[0, start])
        move = legend.get(str(code), {}).get("movement") or f"code {code}"
        title = f"block {args.block}/{len(cues)}: {move}"

    i0, i1 = max(0, int(t0 * sfreq)), min(mk.shape[1], int(t1 * sfreq))
    k = names.index(args.channel) if args.channel else 0
    hz = args.highpass if args.highpass is not None else (20.0 if signal_type == "emg" else 1.0)
    # filter a little wider than the window so the edges are clean
    pad = int(2 * sfreq)
    a, b = max(0, i0 - pad), min(mk.shape[1], i1 + pad)
    y = _display_filter(sig[k, a:b], sfreq, hz)[i0 - a: i0 - a + (i1 - i0)]
    t = np.arange(i0, i1) / sfreq
    m = mk[0, i0:i1]

    fig, (a1, a2) = plt.subplots(2, 1, sharex=True, figsize=(13, 5),
                                 gridspec_kw={"height_ratios": [3, 1]})
    # shade the move phases
    for s, e, c in segs:
        if _phase(c) == 5 and e / sfreq > t0 and s / sfreq < t1:
            for ax in (a1, a2):
                ax.axvspan(max(s / sfreq, t0), min(e / sfreq, t1), color="tab:orange",
                           alpha=0.18, lw=0)
    a1.plot(t, y, lw=0.4, color="tab:blue")
    a1.set_ylabel(f"{names[k]}\n({hz:g} Hz high-pass, display only)" if hz > 0 else names[k])
    a1.set_title(title + "   (shaded = move phase)")

    # markers as phase names rather than raw codes
    phase_level = {1: 1, 3: 2, 5: 3, 7: 4, 9: 5}
    level = np.array([phase_level.get(_phase(int(c)), 0) for c in m])
    a2.step(t, level, where="post", color="k", lw=1)
    a2.set_yticks([0, 1, 2, 3, 4, 5], ["other", "cue", "prep", "move", "return", "iti"],
                  fontsize=8)
    a2.set_ylim(-0.5, 5.5)
    a2.set_xlabel("time in recording (s)")
    plt.tight_layout()
    if args.save:
        plt.savefig(args.save, dpi=120)
        print(f"\nplot saved to {args.save}")
    else:
        plt.show()


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("npz")
    p.add_argument("--all", action="store_true", help="print every marker segment")
    p.add_argument("--plot", action="store_true")
    p.add_argument("--channel", default=None, help="channel name to plot (default: first)")
    p.add_argument("--block", type=int, default=1,
                   help="movement block to plot, 1 = first (from its cue to the next cue)")
    p.add_argument("--window", type=float, nargs=2, metavar=("START", "END"), default=None,
                   help="plot this time window in seconds instead of a block")
    p.add_argument("--highpass", type=float, default=None,
                   help="display high-pass in Hz (default: 20 for EMG, 1 for EEG; 0 = off)")
    p.add_argument("--save", default=None, help="save the plot to this file instead of showing it")
    args = p.parse_args()

    sig, mk, names, sfreq, meta = load(args.npz)
    hdr = meta["file_header"]
    conv = hdr.get("conversion", {})
    legend = hdr.get("marker_legend", {})
    montage = hdr.get("montage")
    scheme = hdr.get("marker_scheme", {})
    n_ch, n_t = sig.shape

    # ---------------------------------------------------------------- TrialData fields
    print("=" * 78)
    print(f"TrialData  {meta['file_name']}   ({meta['signal_type']})")
    print("=" * 78)
    print(f"signal_ch      {n_ch} ch × {n_t} samples, {sig.dtype}, {n_t / sfreq:.1f} s @ {sfreq:g} Hz")
    print(f"channel_names  {names[:4]} … {names[-2:]}")
    print(f"markers        shape {mk.shape}, {len(np.unique(mk))} distinct codes")
    print(f"subject_id={meta['subject_id']}  protocol_version={meta['protocol_version']}  "
          f"directory_structure={meta['directory_structure']}")

    # ---------------------------------------------------------------- provenance
    print("\n-- source " + "-" * 68)
    print(f"xdf: {conv.get('source_file')}   sha256 {str(conv.get('source_sha256'))[:16]}…")
    print(f"converted {conv.get('converted_at_utc')} with {conv.get('converter')} "
          f"v{conv.get('converter_version')}; preprocessing: {conv.get('preprocessing')}")
    sel = conv.get("markers", {}).get("selection", {})
    mkinfo = conv.get("markers", {})
    print(f"markers from: {mkinfo.get('stream_name')} "
          f"({mkinfo.get('n_events')} events, {mkinfo.get('n_outside_signal')} outside the signal)")
    if "REBUILT" in str(sel.get("how", "")):
        print(f"  rebuilt from event log {sel.get('event_log')}: offset "
              f"{sel.get('event_log_offset_s')} s, drift {sel.get('event_log_drift_ppm', 0)} ppm, "
              f"{sel.get('n_iti_rebuilt')} ITI rebuilt")
        print(f"  not recoverable from the log: {sel.get('not_recoverable')}")
    elif sel.get("how"):
        print(f"  {sel['how']}")
    gaps = conv.get("signal", {}).get("gaps", {})
    print(f"timestamp gaps in the signal: {gaps.get('n_gaps', '?')}")

    # ---------------------------------------------------------------- montage
    print("\n-- montage " + "-" * 67)
    if montage:
        print(f"stream '{montage['xdf_stream']}', {montage['xdf_columns_total']} columns; "
              f"this file = columns {montage['this_file_columns']}")
        if montage.get("stream_layout"):
            print("layout: " + ", ".join(f"{k} {v}" for k, v in montage["stream_layout"].items()))
        ch = montage["channels"]
        shown = ch if len(ch) <= 10 else ch[:4] + [None] + ch[-3:]
        print("channels: " + ", ".join("…" if c is None else f"{c['name']}=col{c['xdf_column']}"
                                       for c in shown))
        print(f"source: {montage['source']}")
    else:
        print("(no montage in this file: converted with an older version)")

    # ---------------------------------------------------------------- legend
    print("\n-- marker legend " + "-" * 61)
    if legend:
        print(f"formula: {scheme.get('formula')}   movements version: {scheme.get('movements_version')}")
        first_seen = {}
        for s, _, c in segments(mk):
            first_seen.setdefault(c, s)
        held = {int(c): int(n) for c, n in zip(*np.unique(mk[0], return_counts=True))}
        print(f"{'code':>6}  {'first at':>9}  {'total held':>10}  phase   arm    baseline                 movement")
        for c in sorted(first_seen, key=first_seen.get):  # order of first appearance
            print(f"{c:>6}  {first_seen[c] / sfreq:8.1f}s  {held[c] / sfreq:9.1f}s  {describe(c, legend)}")
    else:
        print("(no legend: convert with --movements/--baselines, or an older converter was used)")

    # ---------------------------------------------------------------- timeline
    segs = segments(mk)
    limit = None if args.all else 40
    print(f"\n-- timeline ({len(segs)} segments, chronological"
          + ("" if args.all else f"; first {limit}, use --all for everything") + ") " + "-" * 10)
    print(f"{'start':>9} {'dur':>7}  {'code':>6}  description")
    for s, e, c in segs[:limit]:
        print(f"{s / sfreq:8.3f}s {(e - s) / sfreq:6.2f}s  {c:>6}  {describe(c, legend)}")

    # ---------------------------------------------------------------- plot
    if args.plot:
        plot_block(sig, mk, names, sfreq, legend, meta["signal_type"], args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
