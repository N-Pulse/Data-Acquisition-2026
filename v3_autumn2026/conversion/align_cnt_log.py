#!/usr/bin/env python3
"""
align_cnt_log.py - label a trigger-less eego .cnt recording with the PsychoPy
event log, by aligning the log's MOVE phases to the EMG bursts.

Use it when the .cnt has no trigger events (only "impedance") but the event
log of the same run exists. The log is on the stimulus PC's clock, so the
mapping  cnt_time = log_time + offset + drift * (log_time - t_ref)  is found
from the data itself:

  1. EMG channels: the BIP inputs that carry EMG (given with --emg, or
     detected: 20-450 Hz RMS well above the other BIP inputs).
  2. EMG envelope (rectified, 100 ms smoothing, 200 Hz, z-scored, mean over
     channels) vs. a 0/1 "move phase" signal built from the log
     (phase digit 5 = move, held until the next event).
  3. Coarse offset: cross-correlation over the whole recording.
  4. Fine fit: EMG onset is detected after every move cue; a robust line
     lag = offset + drift * t is fitted. The offset then contains the mean
     reaction time: subtract it with --emg-delay (calibrate on a session
     that has triggers). Onset jitter = reaction-time variability; the
     offset itself is determined to roughly jitter / sqrt(n_moves).

Outputs (next to the .cnt unless -o is given):
  <stem>_aligned_events.tsv   onset (s from recording start), sample, code,
                              per-block lag, and all original log columns
  <stem>.xdf                  EEG stream (all 88 channels, original order) +
                              marker stream (--marker-name, default
                              "stimulus_stream") with the log codes on the
                              .cnt time base
  <stem>_alignment.png        envelope vs. aligned move phases (with --plot)

Usage:
  python align_cnt_log.py rec.cnt event_log.csv --plot
  python align_cnt_log.py rec.cnt event_log.csv --emg BIP7-BIP14 \
         --time-col lsl_time --code-col code

Needs: mne, antio, numpy, scipy, pandas (matplotlib for --plot).
"""
import argparse
import json
import re
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.ndimage import uniform_filter1d
from scipy.signal import butter, sosfiltfilt, fftconvolve

import cnt2xdf

ENV_FS = 200.0          # envelope rate (Hz)
MOVE_PHASE = 5
CUE_PHASE = 1
TIME_CANDIDATES = ["lsl_time", "lsl_timestamp", "timestamp", "time", "t", "onset"]
CODE_CANDIDATES = ["code", "lsl_code", "marker", "marker_code", "value", "trial_type"]


# ----------------------------------------------------------------- log
def load_log(path, time_col=None, code_col=None):
    sep = "\t" if str(path).lower().endswith(".tsv") else None
    df = pd.read_csv(path, sep=sep, engine="python")
    cols = {c.lower(): c for c in df.columns}

    def pick(given, cands, what):
        if given:
            if given not in df.columns:
                raise SystemExit(f"--{what}-col '{given}' not in log columns {list(df.columns)}")
            return given
        for c in cands:
            if c in cols:
                return cols[c]
        raise SystemExit(f"Could not guess the {what} column; pass --{what}-col. "
                         f"Columns: {list(df.columns)}")

    tc = pick(time_col, TIME_CANDIDATES, "time")
    cc = pick(code_col, CODE_CANDIDATES, "code")
    df = df[pd.to_numeric(df[tc], errors="coerce").notna()
            & pd.to_numeric(df[cc], errors="coerce").notna()].copy()
    df["_t"] = df[tc].astype(float)
    df["_code"] = df[cc].astype(float).astype(int)
    df = df.sort_values("_t").reset_index(drop=True)
    # phase digit for task codes (phase*10000 + arm*1000 + baseline*100 + move)
    df["_phase"] = np.where((df["_code"] >= 10000) & (df["_code"] < 100000),
                            df["_code"] // 10000, -1)
    print(f"log: {len(df)} events, time column '{tc}', code column '{cc}', "
          f"span {df['_t'].iloc[-1] - df['_t'].iloc[0]:.1f} s, "
          f"{(df['_phase'] == MOVE_PHASE).sum()} move events")
    return df, tc, cc


# ----------------------------------------------------------------- EMG
def parse_emg(spec, names):
    if not spec:
        return None
    out = []
    for part in spec.split(","):
        m = re.fullmatch(r"([A-Za-z]+)(\d+)-(?:[A-Za-z]+)?(\d+)", part.strip())
        if m:
            out += [f"{m[1]}{i}" for i in range(int(m[2]), int(m[3]) + 1)]
        else:
            out.append(part.strip())
    missing = [c for c in out if c not in names]
    if missing:
        raise SystemExit(f"EMG channels not in file: {missing}")
    return out


def emg_channels(raw, spec):
    names = raw.ch_names
    chosen = parse_emg(spec, names)
    bip = [n for n in names if n.upper().startswith("BIP")]
    sf = raw.info["sfreq"]
    sos = butter(4, [20, min(450, 0.45 * sf)], btype="band", fs=sf, output="sos")
    data = raw.get_data(picks=bip)
    filt = sosfiltfilt(sos, data, axis=1)
    rms = np.sqrt((filt ** 2).mean(axis=1)) * 1e6
    print("BIP 20-450 Hz RMS (uV): " +
          ", ".join(f"{n}={r:.1f}" for n, r in zip(bip, rms)))
    if chosen is None:
        floor = np.median(rms)
        chosen = [n for n, r in zip(bip, rms) if r > 3 * floor]
        if not chosen:
            raise SystemExit("No BIP channel stands out; pass --emg explicitly.")
        print(f"auto-detected EMG: {chosen} (RMS > 3x median {floor:.1f} uV)")
    idx = [bip.index(c) for c in chosen if c in bip]
    return chosen, filt[idx]


def envelope(filt, sf):
    env = np.abs(filt)
    env = uniform_filter1d(env, int(0.1 * sf), axis=1)
    # exact ENV_FS grid (sf / ENV_FS is not an integer at 1024 Hz)
    idx = np.round(np.arange(0, env.shape[1] / sf, 1 / ENV_FS) * sf).astype(int)
    env = env[:, idx[idx < env.shape[1]]]
    env = np.log1p(env / np.median(env, axis=1, keepdims=True))   # tame outliers
    env = (env - env.mean(1, keepdims=True)) / (env.std(1, keepdims=True) + 1e-12)
    return env.mean(0)


def move_signal(df, t0, t1):
    """0/1 signal on a 1/ENV_FS grid from t0 to t1 (log clock)."""
    n = int((t1 - t0) * ENV_FS) + 1
    s = np.zeros(n)
    t = df["_t"].to_numpy()
    ph = df["_phase"].to_numpy()
    for i in np.where(ph == MOVE_PHASE)[0]:
        end = t[i + 1] if i + 1 < len(t) else t[i] + 5.0
        a, b = int((t[i] - t0) * ENV_FS), int((end - t0) * ENV_FS)
        s[max(a, 0):min(b, n)] = 1
    return s


def xcorr_lag(env, mov, min_lag, max_lag):
    """best k (samples) with env[k + j] ~ mov[j], k in [min_lag, max_lag]."""
    e = env - env.mean()
    m = mov - mov.mean()
    c = fftconvolve(e, m[::-1], mode="full")          # index k + len(m) - 1
    ks = np.arange(-(len(m) - 1), len(e))
    ok = (ks >= min_lag) & (ks <= max_lag)
    # raw (unnormalised) correlation: favours the log lying fully inside the
    # recording; partial overlaps of a quasi-periodic protocol would win otherwise
    ov = np.minimum(len(e), ks + len(m)) - np.maximum(0, ks)
    score = np.where(ok & (ov > 0.5 * len(m)), c / len(m), -np.inf)
    k = int(np.argmax(score))
    srt = np.sort(score[np.isfinite(score)])
    return ks[k], score[k], srt


# ----------------------------------------------------------------- main
def align(cnt_path, log_path, emg=None, time_col=None, code_col=None,
          marker_name="stimulus_stream", unit="uV", out_dir=None, plot=False,
          raw=None, emg_delay=0.0):
    if raw is None:
        raw, _ = cnt2xdf.read_cnt(cnt_path)
    sf = float(raw.info["sfreq"])
    rec_dur = raw.n_times / sf
    df, tc, cc = load_log(log_path, time_col, code_col)

    chans, filt = emg_channels(raw, emg)
    env = envelope(filt, sf)

    lt = df["_t"].to_numpy()
    g0, g1 = lt[0] - 2.0, lt[-1] + 8.0
    mov = move_signal(df, g0, g1)

    # 1) coarse: whole log against whole recording
    lo = -len(mov) + int(0.3 * len(mov))
    k, best, srt = xcorr_lag(env, mov, lo, len(env))
    coarse = k / ENV_FS - g0                       # cnt_t ~ log_t + coarse
    second = srt[-int(2 * ENV_FS)] if len(srt) > 2 * ENV_FS else np.nan
    print(f"coarse offset {coarse:.3f} s (score {best:.3f}, "
          f"~2 s-away runner-up {second:.3f})")
    if (lt[0] + coarse) < -5 or (lt[-1] + coarse) > rec_dur + 5:
        print("WARNING: aligned log runs outside the recording "
              f"(log {lt[0]+coarse:.1f}..{lt[-1]+coarse:.1f} s, rec 0..{rec_dur:.1f} s). "
              "Wrong log/run, or recording was cut.")

    # 2) fine: EMG onset after each move cue (box correlation has a plateau
    #    when the burst is shorter than the phase, so use onsets instead)
    te = np.arange(len(env)) / ENV_FS
    ph = df["_phase"].to_numpy()
    pts = []
    for i in np.where(ph == MOVE_PHASE)[0]:
        c = lt[i] + coarse
        end = (lt[i + 1] if i + 1 < len(lt) else lt[i] + 5.0) + coarse
        pre = (te >= c - 1.5) & (te < c - 0.5)
        post = (te >= c + 0.8) & (te < min(end, c + 3.0))
        if pre.sum() < 20 or post.sum() < 20:
            continue
        base, level = np.median(env[pre]), np.median(env[post])
        spread = np.std(env[pre]) + 1e-9
        if level - base < 3 * spread:              # no clear burst
            continue
        thr = (base + level) / 2
        win = np.where((te >= c - 1.0) & (te < c + 2.0))[0]
        above = env[win] > thr
        hold = int(0.1 * ENV_FS)
        run = np.convolve(above, np.ones(hold, int), "valid") == hold
        if not run.any():
            continue
        onset = te[win[np.argmax(run)]]
        pts.append((lt[i], onset - lt[i]))
    t_ref = float(np.median(lt))
    if len(pts) >= 5:
        x, lag = map(np.array, zip(*pts))
        keep = np.ones(len(x), bool)
        for _ in range(5):                         # robust refit
            A = np.c_[np.ones(keep.sum()), x[keep] - t_ref]
            coef, *_ = np.linalg.lstsq(A, lag[keep], rcond=None)
            res = lag - (coef[0] + coef[1] * (x - t_ref))
            mad = 1.4826 * np.median(np.abs(res[keep] - np.median(res[keep])))
            new_keep = np.abs(res) < max(3 * mad, 0.03)
            if (new_keep == keep).all():
                break
            keep = new_keep
        offset, drift = coef
        res_ms = 1e3 * np.std(res[keep])
        print(f"fine fit on {keep.sum()}/{len(pts)} EMG onsets "
              f"({(ph == MOVE_PHASE).sum()} move cues): offset {offset:.4f} s "
              f"(at log t={t_ref:.2f}), drift {drift*1e6:+.1f} ppm, "
              f"onset jitter SD {res_ms:.0f} ms")
        if abs(drift) > 100e-6:
            print("WARNING: drift > 100 ppm is implausible for two PC clocks; "
                  "check the plot")
    else:
        offset, drift, res_ms = coarse, 0.0, np.nan
        print(f"only {len(pts)} clear EMG onsets; using the coarse offset only")

    # EMG lags the cue by the reaction time, which the fit absorbs: remove it
    offset -= emg_delay
    on = lt + offset + drift * (lt - t_ref)
    df["onset_s"] = on
    df["sample"] = np.round(on * sf).astype(int)
    inside = (on >= 0) & (on < rec_dur)
    if (~inside).any():
        print(f"{(~inside).sum()} events fall outside the recording and are dropped")

    out_dir = Path(out_dir or Path(cnt_path).parent)
    stem = Path(cnt_path).stem
    tsv = out_dir / f"{stem}_aligned_events.tsv"
    cols = ["onset_s", "sample", "_code"] + [c for c in df.columns
                                            if not c.startswith("_") and c not in ("onset_s", "sample")]
    df.loc[inside, cols].rename(columns={"_code": "code"}).to_csv(tsv, sep="\t", index=False)

    info = dict(source_cnt=str(cnt_path), event_log=str(log_path), emg_channels=chans,
                method="EMG envelope vs log move phases (no triggers in .cnt)",
                offset_s=float(offset), drift=float(drift), t_ref_log=t_ref,
                residual_sd_ms=float(res_ms), coarse_offset_s=float(coarse),
                emg_delay_s=float(emg_delay), n_events=int(inside.sum()))
    (out_dir / f"{stem}_alignment.json").write_text(json.dumps(info, indent=2))

    xdf = out_dir / f"{stem}.xdf"
    cnt2xdf.convert(cnt_path, str(xdf), unit=unit, marker_name=marker_name, raw=raw,
                    markers=(on[inside], df.loc[inside, "_code"].to_numpy()))
    print(f"wrote {tsv.name}, {stem}_alignment.json, {xdf.name}")

    if plot:
        import matplotlib; matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        te = np.arange(len(env)) / ENV_FS
        fig, axs = plt.subplots(2, 1, figsize=(14, 6))
        mid = on[len(on) // 2]
        for ax, (a, b) in zip(axs, [(0, rec_dur), (mid - 60, mid + 60)]):
            s = (te >= a) & (te <= b)
            ax.plot(te[s], env[s], lw=0.5, color="k")
            for i in np.where(df["_phase"].to_numpy() == MOVE_PHASE)[0]:
                e = on[i + 1] if i + 1 < len(on) else on[i] + 5
                if e > a and on[i] < b:
                    ax.axvspan(on[i], e, color="tab:orange", alpha=0.3, lw=0)
            ax.set_xlim(a, b)
        axs[0].set_title(f"EMG envelope ({', '.join(chans)}) with aligned move phases")
        axs[1].set_xlabel("time from recording start (s)")
        fig.tight_layout()
        fig.savefig(out_dir / f"{stem}_alignment.png", dpi=110)
        print(f"wrote {stem}_alignment.png")
    return info


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cnt")
    p.add_argument("log", help="PsychoPy event log (.csv) or events.tsv")
    p.add_argument("--emg", help="EMG channels, e.g. BIP7-BIP14 or BIP1,BIP2 (default: detect)")
    p.add_argument("--time-col"); p.add_argument("--code-col")
    p.add_argument("--marker-name", default="stimulus_stream")
    p.add_argument("--unit", choices=["V", "mV", "uV"], default="uV")
    p.add_argument("-o", "--out-dir")
    p.add_argument("--emg-delay", type=float, default=0.0,
                   help="mean EMG-onset delay after the move cue (s), subtracted from "
                        "the offset; calibrate on a session that has triggers")
    p.add_argument("--plot", action="store_true")
    a = p.parse_args()
    align(a.cnt, a.log, a.emg, a.time_col, a.code_col, a.marker_name, a.unit,
          a.out_dir, a.plot, emg_delay=a.emg_delay)