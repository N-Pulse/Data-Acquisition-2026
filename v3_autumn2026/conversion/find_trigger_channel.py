"""Find which channel of an XDF recording carries the Arduino triggers, and the
clock offset between the stimulus PC (event log) and the recording.

Works without shared clocks: for every channel it detects step/pulse onsets and
looks for the time shift at which those onsets line up with the logged events.
The right channel matches most logged events at one single shift.

    python find_trigger_channel.py session.xdf logs/stim_log_YYYYMMDD_HHMMSS.csv

Needs numpy + pyxdf. Read-only: nothing is written.
"""

import sys
import csv
import argparse

import numpy as np

TOL_S = 0.015  # an onset within +-15 ms of a shifted log event counts as a match
MERGE_S = 0.030  # edges closer than this belong to the same pulse
MAX_ONSETS = 20000  # channels with more "onsets" than this are noise, skip them


def log_times(path: str) -> np.ndarray:
    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    t = [float(r["lsl_t_start"]) for r in rows if r.get("lsl_t_start") not in ("", None)]
    return np.sort(np.asarray(t))


def _step_stat(x: np.ndarray, w: int) -> np.ndarray:
    """|mean of the w samples after i - mean of the w samples before i|, for every i."""
    c = np.concatenate([[0.0], np.cumsum(x)])
    n = x.size
    i = np.arange(w, n - w + 1)
    after = (c[i + w] - c[i]) / w
    before = (c[i] - c[i - w]) / w
    out = np.zeros(n)
    out[i] = np.abs(after - before)
    return out


def onsets(col: np.ndarray, ts: np.ndarray, w: int) -> np.ndarray:
    """Pulse/step onsets. w=1: sharp edges; larger w: small steps hidden in noise."""
    x = col.astype(np.float64)
    x = x - np.median(x)
    stat = _step_stat(x, w)
    core = stat[w:-w] if stat.size > 2 * w else stat
    med = np.median(core)
    mad = np.median(np.abs(core - med)) + 1e-12
    above = np.flatnonzero(stat > med + 20 * mad)
    if above.size == 0 or above.size > 50 * MAX_ONSETS:
        return np.empty(0)
    # one onset per cluster: its FIRST edge (rising edge of a pulse, not the falling one)
    breaks = np.flatnonzero(np.diff(ts[above]) > MERGE_S) + 1
    peaks = []
    for seg in np.split(above, breaks):
        strong = seg[stat[seg] >= 0.5 * stat[seg].max()]
        j = int(strong[0])
        while j + 1 < stat.size and stat[j + 1] >= stat[j]:  # climb to that edge's peak
            j += 1
        peaks.append(j)
    return ts[np.asarray(peaks)]


def best_shift(on: np.ndarray, log_t: np.ndarray) -> tuple[float, int]:
    # vote: every (onset, log event) pair proposes a shift; take the densest one
    shifts = (on[:, None] - log_t[None, :]).ravel()
    lo, hi = shifts.min(), shifts.max()
    bins = np.arange(lo, hi + 2 * TOL_S, TOL_S)
    if bins.size < 2:
        return float(shifts[0]), 0
    hist, edges = np.histogram(shifts, bins=bins)
    k = int(np.argmax(hist[:-1] + hist[1:]))  # two adjacent bins = +-15 ms window
    centre = shifts[(shifts >= edges[k]) & (shifts < edges[k + 2])]
    shift = float(np.median(centre))
    # count log events with an onset within TOL of the shifted event
    shifted = log_t + shift
    idx = np.clip(np.searchsorted(on, shifted), 1, on.size - 1)
    nearest = np.minimum(np.abs(on[idx] - shifted), np.abs(on[idx - 1] - shifted))
    return shift, int(np.sum(nearest <= TOL_S))


def onsets_best(col, ts, windows, log_t, shift):
    """Onsets from the detector window that matches best at this shift."""
    best, best_n = np.empty(0), -1
    for w in windows:
        on = onsets(col, ts, w)
        if on.size == 0:
            continue
        shifted = log_t + shift
        idx = np.clip(np.searchsorted(on, shifted), 1, on.size - 1)
        near = np.minimum(np.abs(on[idx] - shifted), np.abs(on[idx - 1] - shifted))
        n = int(np.sum(near <= TOL_S))
        if n > best_n:
            best, best_n = on, n
    return best


def fit_drift(on, log_t, shift):
    """Fit recording = log + offset + ppm*1e-6*(log - log[0]) on matched events.

    Returns (offset, ppm, residual sd, n used, n rejected as outliers)."""
    shifted = log_t + shift
    idx = np.clip(np.searchsorted(on, shifted), 1, on.size - 1)
    cand = np.where(np.abs(on[idx] - shifted) < np.abs(on[idx - 1] - shifted), on[idx], on[idx - 1])
    res = cand - shifted
    x = log_t - log_t[0]
    use = np.abs(res) <= 0.05
    for _ in range(3):  # fit, drop >4 sd (min 3 ms) outliers, refit
        slope, icpt = np.polyfit(x[use], res[use], 1)
        r = res - (slope * x + icpt)
        sd = r[use].std()
        use = np.abs(r) <= max(4 * sd, 0.003)
    slope, icpt = np.polyfit(x[use], res[use], 1)
    sd = (res - (slope * x + icpt))[use].std()
    return shift + icpt, slope * 1e6, sd, int(use.sum()), int((~use).sum())


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("xdf")
    p.add_argument("event_log")
    p.add_argument("--stream", default=None, help="signal stream name (default: biggest)")
    args = p.parse_args()

    import pyxdf
    streams, _ = pyxdf.load_xdf(args.xdf)
    signal = [s for s in streams if float(s["info"]["nominal_srate"][0]) > 0]
    if args.stream:
        signal = [s for s in signal if s["info"]["name"][0] == args.stream]
    s = max(signal, key=lambda s: np.asarray(s["time_series"]).size)
    data, ts = np.asarray(s["time_series"]), np.asarray(s["time_stamps"])
    try:
        chans = s["info"]["desc"][0]["channels"][0]["channel"]
        labels = [c["label"][0] for c in chans]
        types = [(c.get("type") or ["?"])[0] for c in chans]
    except (TypeError, KeyError, IndexError):
        labels, types = [], []
    n_ch = data.shape[1]
    if labels and len(labels) != n_ch:
        print(f"⚠ header names {len(labels)} channels but the data has {n_ch} columns: "
              "names below may not match the columns; trust the column index.")
    labels = labels + ["(no name)"] * (n_ch - len(labels))
    types = types + ["?"] * (n_ch - len(types))

    log_t = log_times(args.event_log)
    print(f"stream '{s['info']['name'][0]}': {data.shape[1]} ch, {ts.size} samples, "
          f"{ts[-1] - ts[0]:.0f} s | event log: {log_t.size} events over "
          f"{log_t[-1] - log_t[0]:.0f} s")
    if log_t[-1] - log_t[0] > ts[-1] - ts[0] + 1:
        print("⚠ the log spans longer than the recording: part of the task wasn't recorded")

    srate = float(s["info"]["nominal_srate"][0])
    windows = [1, max(2, int(round(0.010 * srate)))]  # sharp edges, ~10 ms averaged steps
    results = []
    for i in range(data.shape[1]):
        best = (i, 0, None, 0)
        for w in windows:
            on = onsets(data[:, i], ts, w)
            if on.size < 0.3 * log_t.size or on.size > MAX_ONSETS:
                best = max(best, (i, on.size, None, 0), key=lambda r: r[3])
                continue
            shift, n = best_shift(on, log_t)
            best = max(best, (i, on.size, shift, n), key=lambda r: r[3])
        results.append(best)

    ranked = sorted(results, key=lambda r: -r[3])
    print(f"\nTop channels (a match = pulse within ±{TOL_S * 1000:.0f} ms of a shifted log event):")
    print(f"{'idx':>4} {'label':<12} {'type':<8} {'onsets':>7} {'matched':>12} {'shift (s)':>14}")
    for i, n_on, shift, n in ranked[:10]:
        sh = f"{shift:14.4f}" if shift is not None else f"{'-':>14}"
        print(f"{i:>4} {labels[i]:<12} {types[i]:<8} {n_on:>7} "
              f"{n:>5}/{log_t.size:<6} {sh}")

    i, n_on, shift, n = ranked[0]
    frac = n / log_t.size
    print()
    if shift is not None and frac >= 0.8:
        offset, ppm, sd, n_fit, n_out = fit_drift(onsets_best(data[:, i], ts, windows, log_t, shift),
                                                  log_t, shift)
        print(f"✔ Channel [{i}] '{labels[i]}' carries the triggers: {frac:.0%} of logged "
              f"events match at shift {shift:+.4f} s (log clock -> recording clock).")
        print(f"  Clock fit on {n_fit} events: drift {ppm:+.2f} ppm "
              f"({ppm * 1e-6 * (log_t[-1] - log_t[0]) * 1e3:+.1f} ms over the session), "
              f"residual sd {sd * 1e3:.2f} ms, {n_out} outlier pulse(s) ignored.")
        print("  Convert with:")
        print(f"    python xdf_to_trialdata.py {args.xdf} --event-log {args.event_log} "
              f"--event-log-offset {offset:.6f} --event-log-drift-ppm {ppm:.3f} <channel options>")
    elif shift is not None and frac >= 0.4:
        print(f"? Channel [{i}] '{labels[i]}' partly matches ({frac:.0%}). Could be the "
              "trigger with missed pulses, or the wrong log. Send me this output.")
    else:
        print("✘ No channel lines up with the event log. The triggers were most likely "
              "not recorded by the amplifier (check the Arduino -> amplifier cable).")
    return 0


if __name__ == "__main__":
    sys.exit(main())