#!/usr/bin/env python3
"""
N-Pulse EMG-only session QC (Arduino EMG bracelet, no EEG) - run right after a recording.

Checks that the recording is technically sound (channels without signal, saturation, noise, markers...)
so that the session can be redone while the participant is still there.
For sessions with the EEG cap (CHUV amplifiers), use qc_session.py instead.

Usage:
    python qc_emg.py                 -> takes the most recent .xdf (Documents/CurrentStudy, ...)
    python qc_emg.py file.xdf        -> this specific file

Install (once): pip install pyxdf numpy scipy
Outputs: on screen + folder <file>_QC/ next to the .xdf (qc_summary.txt, qc_channels.csv)
"""
import argparse, csv, glob, os, sys, time
import importlib
try:
    np = importlib.import_module("numpy")
except ModuleNotFoundError as exc:
    if exc.name == "numpy":
        raise SystemExit("NumPy is required. Install it with: python -m pip install numpy") from exc
    raise

try:
    signal = importlib.import_module("scipy.signal")
except ModuleNotFoundError as exc:
    if exc.name == "scipy":
        raise SystemExit("SciPy is required. Install it with: python -m pip install scipy") from exc
    raise

np.seterr(divide="ignore", invalid="ignore")

# =============================== CONFIGURATION ===============================
SEARCH_DIRS = ["~/Documents/CurrentStudy", "~/Documents", "~/Downloads"]   # where to look for the latest .xdf
MAX_AGE_H = 3                 # warn if the latest .xdf is older than 3 h
EMG_STREAMS = ("EMG_Stream",) # LSL stream names of the bracelet (a stream of type 'EMG' is also accepted)
MARKER_STREAM = "stimulus_stream"   # LSL markers sent by the protocol script (the only source of events)

# File
FS_INFO = 0.05                # actual rate within 1-5 % of the nominal rate -> INFO (Arduino clock), > 5 % -> FAIL
# Channels without signal
FLAT_STD = 0.5                # (filtered) signal almost zero -> flat channel
CLIP_FRAC = 0.01              # > 1 % of samples at the channel's min / max value -> saturated
EMG_DETECT = 1.10             # channel with signal: activates (x1.10) in at least 2 trials
# EMG noise
EMG_MEDFREQ = (40, 200)       # plausible EMG median frequency (Hz)
EMG_LINE_INFO = 10.0          # 50 Hz peak > x10 -> notch filter recommended (INFO)
EMG_LINE_MAX = 50.0           # 50 Hz peak > x50 -> bad contact / charging (WARN)
EMG_LF_REL = 5.0              # 2-20 Hz energy > 5 x the other channels -> heartbeat / moving cable (INFO)
EMG_SHORT_R = 0.95            # two channels correlated > 0.95 -> electrodes touching each other
# Stability
DRIFT_X = 2.0                 # rest noise x2 between start and end of session -> degraded channel
# =============================================================================

PASS, INFO, SKIP, WARN, FAIL = "PASS", "INFO", "SKIP", "WARN", "FAIL"
ORDER = [PASS, SKIP, INFO, WARN, FAIL]
# LSL marker = phase*10000 + arm*1000 + baseline*100 + movement ; resting state: 9701 / 9702
PHASES = {1: "cue / rest eyes open", 2: "rest eyes closed", 3: "prep", 5: "move", 7: "return", 9: "iti"}
_log_lines = []


def log(msg=""):
    print(msg, flush=True)
    _log_lines.append(msg)


def worst(*s):
    return max(s, key=ORDER.index)


# =============================== LOADING =====================================
class _Corruption(__import__("logging").Handler):
    """Collects pyxdf warnings about a corrupted / truncated file."""
    def __init__(self):
        super().__init__()
        self.msgs = []

    def emit(self, record):
        if "corrupt" in record.getMessage().lower():
            self.msgs.append(record.getMessage())


def load_xdf(path):
    import logging, pyxdf
    h = _Corruption()
    logging.getLogger("pyxdf").addHandler(h)
    try:
        streams, _ = pyxdf.load_xdf(path)
    finally:
        logging.getLogger("pyxdf").removeHandler(h)
    emg = [s for s in streams if float(s["info"]["nominal_srate"][0]) > 0
           and (s["info"]["name"][0] in EMG_STREAMS or (s["info"].get("type") or [""])[0].upper() == "EMG")]
    if not emg:
        names = [s["info"]["name"][0] for s in streams]
        raise RuntimeError(f"no EMG bracelet stream {EMG_STREAMS} in the file (streams: {names}) "
                           f"-> EMG_Stream not selected in LabRecorder? EEG session -> use qc_session.py")
    s = max(emg, key=lambda s: len(s["time_stamps"]))
    try:
        chans = s["info"]["desc"][0]["channels"][0]["channel"]
    except (TypeError, KeyError, IndexError):
        chans = []
    labels = [((c.get("label") or [None])[0] or "").strip() for c in chans]
    ts = np.asarray(s["time_stamps"])
    fs = float(s["info"]["nominal_srate"][0])
    X = np.asarray(s["time_series"], dtype=np.float32)
    dt = np.diff(ts)
    gaps = dt > max(2 / fs, 0.1)          # serial / USB chunks give small timestamp jitter: only real breaks
    mk = [st for st in streams if st["info"]["name"][0] == MARKER_STREAM]
    markers, marker_out = None, 0
    if mk and len(mk[0]["time_stamps"]):
        mts = np.asarray(mk[0]["time_stamps"])
        idx = np.searchsorted(ts, mts)
        val = np.array([int(float(v[0])) for v in mk[0]["time_series"]])
        ok = (idx > 0) & (idx < len(ts))
        markers = (idx[ok], val[ok])
        marker_out = int(((mts < ts[0]) | (mts > ts[-1])).sum())
    marker_streams = [(st["info"]["name"][0], len(st["time_stamps"])) for st in streams
                      if float(st["info"]["nominal_srate"][0]) == 0]
    meta = dict(name=s["info"]["name"][0], n_declared=int(s["info"]["channel_count"][0]),
                marker_streams=marker_streams, marker_out=marker_out,
                dur=float(ts[-1] - ts[0]), fs_eff=(len(ts) - 1) / float(ts[-1] - ts[0]),
                n_gaps=int(gaps.sum()), lost_s=float((dt[gaps] - 1 / fs).sum()), markers=markers,
                corrupt=len(h.msgs))
    return X, fs, labels, meta


def find_latest_xdf():
    files = []
    for d in SEARCH_DIRS:
        files += glob.glob(os.path.join(os.path.expanduser(d), "**", "*.xdf"), recursive=True)
    files = [f for f in files if not any(x in f for x in (".download", ".crdownload", ".part"))]
    if not files:
        sys.exit(f"No .xdf file found in {SEARCH_DIRS} -> give the file path as an argument")
    return max(files, key=os.path.getmtime)


# =============================== TESTS =======================================
class QC:
    def __init__(self, X, fs, labels, meta):
        self.X, self.fs, self.labels, self.meta = X, fs, labels, meta
        self.ch = list(range(X.shape[1]))
        self.emg = []                      # channels carrying a signal (filled in test 5)
        self.issues = {c: [] for c in self.ch}
        self.results, self.c = {}, {}

    # ------------------------------------------------------------ helpers
    def nm(self, c):
        return f"{c + 1} ({self.labels[c]})" if len(self.labels) == self.X.shape[1] and self.labels[c] else str(c + 1)

    def chs(self, lst, n=15):
        out = ", ".join(self.nm(c) for c in lst[:n])
        return out + (f" ... (+{len(lst) - n})" if len(lst) > n else "")

    def flag(self, c, level, reason):
        self.issues[c].append((level, reason))

    def segs(self, p):
        """[start, end) segments of phase p (end = next event)."""
        on, ph = self.c["events"]
        return [(on[i], on[i + 1]) for i in np.where(ph[:-1] == p)[0]]

    def rest_segs(self):
        """Rest segments: the ITIs, or the cue screens when the protocol has no ITI."""
        return self.segs(9) or self.segs(1)

    def run(self, num, total, title, fn):
        log(f"\n[{num}/{total}] {title} ...")
        t = time.time()
        try:
            st, info, reasons = fn()
        except Exception as e:  # a crashing test must not block the others
            st, info, reasons = FAIL, [], [f"the test crashed: {e!r}"]
        for l in info:
            log(f"      {l}")
        log(f"   -> {st}  ({time.time() - t:.1f} s)")
        for r in reasons:
            log(f"      reason: {r}")
        self.results[title] = (st, reasons)

    # ------------------------------------------------------------ 1. file
    def t_file(self):
        m, n = self.meta, self.X.shape[1]
        info = [f"stream: {m['name']} | {n} channels | {self.fs:.0f} Hz | duration {m['dur'] / 60:.1f} min",
                f"actual sampling rate: {m['fs_eff']:.2f} Hz"]
        st, reasons = PASS, []
        dev = abs(m["fs_eff"] - self.fs) / self.fs
        if dev > FS_INFO:
            st = FAIL
            reasons.append(f"actual sampling rate {m['fs_eff']:.1f} Hz very different from {self.fs:.0f} Hz "
                           f"-> samples lost (USB / Bluetooth / serial link)")
        elif dev > 0.01:
            st = INFO
            reasons.append(f"[info] actual sampling rate {m['fs_eff']:.1f} Hz instead of {self.fs:.0f} Hz "
                           f"-> use the LSL timestamps (not sample index / {self.fs:.0f}) in the analysis")
        if m["n_gaps"]:
            st = worst(st, FAIL if m["lost_s"] > 0.01 * m["dur"] else WARN)
            reasons.append(f"{m['n_gaps']} gaps ({m['lost_s']:.1f} s lost) -> unstable link to the bracelet")
        if m.get("corrupt"):
            st = worst(st, WARN)
            reasons.append("corrupted or truncated file (pyxdf) -> copy not finished? LabRecorder stopped abruptly?")
        if m["dur"] < 60:
            st = FAIL
            reasons.append(f"only {m['dur']:.0f} s recorded -> LabRecorder stopped too early?")
        return st, info, reasons

    # ------------------------------------------------------------ 2. channel names
    def t_channels(self):
        n_data, n_decl, labels = self.X.shape[1], self.meta["n_declared"], self.labels
        info = [f"channel_count in header: {n_decl} | data columns: {n_data} | channel names: {len(labels)}"]
        st, reasons = PASS, []
        if n_data != n_decl:
            return FAIL, info, [f"{n_data} data columns but channel_count = {n_decl} -> corrupted stream header"]
        if not labels:
            return INFO, info, [f"[info] no channel names in the stream -> channels numbered 1-{n_data}"]
        if len(labels) != n_decl:
            st = WARN
            reasons.append(f"{len(labels)} channel names for {n_decl} channels -> some channels unnamed")
        dup = sorted({l for l in labels if l and labels.count(l) > 1})
        if dup or any(not l for l in labels):
            st = worst(st, WARN)
            reasons.append("empty or duplicated channel names" + (f": {dup[:10]}" if dup else ""))
        return st, info, reasons

    # ------------------------------------------------------------ 3. events
    def t_events(self):
        mk = self.meta.get("markers")
        on, vals = (np.zeros(0, int), np.zeros(0, int)) if mk is None else mk
        sel = ((vals >= 10000) & (vals < 100000)) | np.isin(vals, [9701, 9702])
        on, vals = on[sel], vals[sel]
        ph = np.where(vals == 9701, 1, np.where(vals == 9702, 2, vals // 10000))
        self.c["events"] = (on, ph)
        n = {p: int((ph == p).sum()) for p in PHASES}
        info = [f"source: LSL markers ({MARKER_STREAM})"] + [f"{PHASES[p]:<22}: {n[p]}" for p in PHASES]
        if n[5] == 0:
            return FAIL, info, [f"no 'move' marker in '{MARKER_STREAM}' -> stream not selected in LabRecorder, "
                                f"or the protocol script did not send markers"]
        seq = "".join(str(p) for p in ph)
        n_ok = seq.count("357")
        info.append(f"complete trials (prep -> move -> return): {n_ok}/{n[5]}")
        dur = {}
        for p in (3, 5, 7, 9):
            idx = np.where(ph[:-1] == p)[0]
            if p in (7, 9):   # the last return / ITI of a block is followed by the (longer) block transition
                idx = idx[np.isin(ph[idx + 1], [3, 9] if p == 7 else [3])]
            if len(idx):
                dur[p] = (on[idx + 1] - on[idx]) / self.fs
        info.append("median durations (s): " + "  ".join(f"{PHASES[p]} {np.median(d):.1f}" for p, d in dur.items()))
        reasons = []
        if not (n[3] == n[5] == n[7]):
            reasons.append("different numbers of prep / move / return -> markers are missing")
        if n_ok < n[5]:
            reasons.append(f"{n[5] - n_ok} trials out of order or incomplete -> markers lost or duplicated")
        for p, d in dur.items():
            irr = np.abs(d - np.median(d)) > max(1.0, 0.5 * np.median(d))
            if p != 5 and irr.sum() > 0.1 * len(d):
                reasons.append(f"'{PHASES[p]}' duration irregular in {irr.sum()} trials -> markers lost "
                               f"or script slowed down")
        return (WARN if reasons else PASS), info, reasons

    # ------------------------------------------------------------ 4. marker stream
    def t_markers(self):
        streams = self.meta.get("marker_streams", [])
        info = ["LSL marker streams: " + (", ".join(f"{nm} ({k} markers)" for nm, k in streams) or "none")]
        n_lsl = [k for nm, k in streams if nm == MARKER_STREAM]
        if not n_lsl:
            return FAIL, info, [f"LSL stream '{MARKER_STREAM}' not recorded -> select it in LabRecorder before Start "
                                f"(no events at all without it)"]
        if n_lsl[0] == 0:
            return FAIL, info, [f"LSL stream '{MARKER_STREAM}' recorded but empty -> markers not sent by the script"]
        if self.meta.get("marker_out"):
            return WARN, info, [f"{self.meta['marker_out']} markers outside the EMG recording -> LabRecorder started "
                                f"late / stopped early, or clock synchronisation problem"]
        return PASS, info, []

    # ------------------------------------------------------------ precomputation (filters, spectra)
    def _precompute(self):
        fs, X = self.fs, self.X
        sos = signal.butter(4, [20, min(450, fs / 2 - 1)], "bandpass", fs=fs, output="sos")
        st = {k: {} for k in ["clip", "line", "std", "medfreq", "lf"]}
        x = X.astype(np.float64).T
        x -= np.median(x[:, ::256], axis=1)[:, None]
        f, p = signal.welch(x, fs=fs, nperseg=2048, axis=-1)
        band = lambda a, b: p[:, (f >= a) & (f < b)].mean(1)
        M = signal.sosfiltfilt(sos, x, axis=-1).astype(np.float32)
        sel = (f >= 20) & (f <= 450) & ~((f > 45) & (f < 55))
        b = (f >= 20) & (f <= 450)
        for c in self.ch:
            r = X[:, c]
            st["clip"][c] = np.mean((r <= r.min()) | (r >= r.max()))   # time spent at the rails (also: flat)
            st["std"][c] = M[c].std()
            st["line"][c] = band(49, 51)[c] / p[c, sel].mean()
            cum = np.cumsum(p[c, b])
            st["medfreq"][c] = f[b][np.searchsorted(cum, cum[-1] / 2)]
            st["lf"][c] = p[c, (f >= 2) & (f < 20)].sum() / p[c, b].sum()
        self.c.update(M=M, st=st)

    # ------------------------------------------------------------ 5. channels without signal
    def t_inactive(self):
        self._precompute()
        s, M = self.c["st"], self.c["M"]
        move, rest = self.segs(5), self.rest_segs()
        act = None
        if len(move) >= 2 and rest:
            rms = lambda segs: np.array([np.sqrt((M[:, a:b] ** 2).mean(1)) for a, b in segs])
            act = np.sort(rms(move) / np.median(rms(rest), 0), 0)[-2]   # 2nd most active trial
        conn, empty, sat = [], [], []
        for c in self.ch:
            if s["clip"][c] > CLIP_FRAC and s["std"][c] >= FLAT_STD:
                sat.append(c)
                self.flag(c, FAIL, f"saturated ({100 * s['clip'][c]:.0f} % of the time at the min / max value)")
            dead = (s["std"][c] < FLAT_STD or c in sat
                    or (48 <= s["medfreq"][c] <= 52 and s["line"][c] > EMG_LINE_MAX))     # only 50 Hz
            if s["std"][c] < FLAT_STD:
                self.flag(c, FAIL, "flat signal (records nothing)")
            ok = act[c] >= EMG_DETECT if act is not None else EMG_MEDFREQ[0] <= s["medfreq"][c] <= EMG_MEDFREQ[1]
            if not dead and not ok:
                self.flag(c, FAIL, "no muscle activity during the movements")
            (conn if ok and not dead else empty).append(c)
        self.emg, self.c["empty"] = conn, empty
        self.c["M"] = M[conn]
        how = "active during movements" if act is not None else "with an EMG-like spectrum (no events)"
        info = [f"channels with signal: {len(conn)}/{len(self.ch)} ({how})"
                + (f"  -> {self.chs(conn, 20)}" if conn else ""),
                f"channels without signal: {len(empty)}" + (f"  -> {self.chs(empty)}" if empty else "")]
        reasons = []
        if not conn:
            reasons.append("no channel with signal -> bracelet not on the arm, electrodes without skin contact, "
                           "or bracelet not streaming")
        elif empty:
            reasons.append(f"channels without signal: {self.chs(empty)} -> electrode contact "
                           f"(tighten the strap, clean / moisten the skin)"
                           + (f"; saturated: {self.chs(sat)} (electrode lifting / moving)" if sat else ""))
        reasons += [f"channel {self.nm(c)}: " + "; ".join(r for _, r in self.issues[c]) for c in empty]
        return (FAIL if not conn else WARN if empty else PASS), info, reasons

    # ------------------------------------------------------------ 6. EMG noise
    def t_emg_noise(self):
        if not self.emg:
            return SKIP, [], ["no channel with signal (see 'Channels without signal')"]
        s = self.c["st"]
        info = ["median freq. (Hz): " + "  ".join(f"{c + 1}:{s['medfreq'][c]:.0f}" for c in self.emg),
                "50 Hz peak (x level): " + "  ".join(f"{c + 1}:{s['line'][c]:.1f}" for c in self.emg)]
        reasons = []
        for c in self.emg:
            mf, ln = s["medfreq"][c], s["line"][c]
            if mf < EMG_MEDFREQ[0]:
                self.flag(c, WARN, f"low median frequency ({mf:.0f} Hz)")
                reasons.append(f"channel {self.nm(c)}: median frequency {mf:.0f} Hz -> movement / cable artefacts")
            elif mf > EMG_MEDFREQ[1]:
                self.flag(c, WARN, f"high median frequency ({mf:.0f} Hz)")
                reasons.append(f"channel {self.nm(c)}: median frequency {mf:.0f} Hz -> mostly noise")
            if ln > EMG_LINE_MAX:
                self.flag(c, WARN, f"very strong 50 Hz noise (x{ln:.0f})")
                reasons.append(f"channel {self.nm(c)}: 50 Hz x{ln:.0f} -> bad contact, or laptop charging")
        lf_info = []
        if len(self.emg) >= 3:
            lf_med = np.median([s["lf"][c] for c in self.emg])
            lf_info = [c for c in self.emg if s["lf"][c] > EMG_LF_REL * lf_med and s["lf"][c] > 0.5]
        R = np.corrcoef(self.c["M"][:, ::2]) if len(self.emg) > 1 else np.zeros((1, 1))
        for a in range(len(self.emg)):
            for b in range(a + 1, len(self.emg)):
                if R[a, b] > EMG_SHORT_R:
                    reasons.append(f"channels {self.nm(self.emg[a])} and {self.nm(self.emg[b])} almost identical "
                                   f"(r={R[a, b]:.2f}) -> electrodes touching each other / short circuit")
                    self.flag(self.emg[b], WARN, f"almost identical to channel {self.emg[a] + 1}")
        st = WARN if reasons else PASS
        if lf_info:
            st = worst(st, INFO)
            reasons.append(f"[info] a lot of energy below 20 Hz on {self.chs(lf_info)} (heartbeat / moving cable) "
                           f"-> no consequence after 20 Hz high-pass filtering")
        notch = [c for c in self.emg if EMG_LINE_INFO < s["line"][c] <= EMG_LINE_MAX]
        if notch:
            st = worst(st, INFO)
            reasons.append(f"[info] marked 50 Hz on {self.chs(notch)} -> 50 Hz notch filter recommended")
        return st, info, reasons

    # ------------------------------------------------------------ 7. stability
    def t_stability(self):
        """Noise during the rest periods of the first third vs the last third of the session."""
        rest = self.rest_segs()
        if len(rest) < 6:
            return SKIP, [], ["fewer than 6 rest periods (missing events): cannot compare start and end"]
        if not self.emg:
            return SKIP, [], ["no channel with signal"]
        k = len(rest) // 3
        A = self.c["M"]
        rms = lambda segs: np.median([np.sqrt((A[:, a:b] ** 2).mean(1)) for a, b in segs], 0)
        r = rms(rest[-k:]) / rms(rest[:k])
        worse = [c for c, x in zip(self.emg, r) if x > DRIFT_X]
        info = [f"rest noise end / start x{np.median(r):.2f} (median); {len(worse)} degraded channels "
                f"(> x{DRIFT_X:.0f})"]
        if len(worse) >= 2:
            return WARN, info, [f"quality drops during the session: {self.chs(worse)} -> check the strap / "
                                f"electrode contact between blocks"]
        return (INFO if worse else PASS), info, ([f"degraded during the session: {self.chs(worse)}"] if worse else [])


# =============================== VERDICT & OUTPUTS ===========================
def verdict(statuses):
    if FAIL in statuses:
        return "RED - redo / fix"
    if WARN in statuses:
        return "ORANGE - usable with caution"
    return "GREEN - OK" + (" (with info)" if INFO in statuses else "")


def main():
    ap = argparse.ArgumentParser(description="EMG-only (bracelet) session QC")
    ap.add_argument("xdf", nargs="?", help=".xdf file (default: the most recent one)")
    a = ap.parse_args()
    if a.xdf is None:
        a.xdf = find_latest_xdf()
        age_h = (time.time() - os.path.getmtime(a.xdf)) / 3600
        log(f"Most recent file: {a.xdf}  (modified {age_h * 60:.0f} min ago)")
        if age_h > MAX_AGE_H:
            log(f"   WARNING: older than {MAX_AGE_H} h, is this really the session that just ended?")
    t0 = time.time()
    log(f"EMG QC of {os.path.basename(a.xdf)}")
    log("Loading the file ...")
    try:
        X, fs, labels, meta = load_xdf(a.xdf)
    except RuntimeError as e:
        log(f"\nVERDICT EMG: RED - {e}")
        return
    log(f"   loaded in {time.time() - t0:.0f} s")

    qc = QC(X, fs, labels, meta)
    tests = [("File complete", qc.t_file),
             ("Channel names (metadata)", qc.t_channels),
             ("Events (markers)", qc.t_events),
             ("Marker stream", qc.t_markers),
             ("Channels without signal", qc.t_inactive),
             ("EMG: noise", qc.t_emg_noise),
             ("Stability during the session", qc.t_stability)]
    for i, (title, fn) in enumerate(tests, 1):
        qc.run(i, len(tests), title, fn)

    log("\n" + "=" * 64)
    log(f"VERDICT EMG: {verdict([s for s, _ in qc.results.values()])}")
    log(f"channels with signal: {len(qc.emg)}/{len(qc.ch)}")
    for title, (st, reasons) in qc.results.items():
        main_r = next((r for r in reasons if not r.startswith("[info]")), reasons[0] if reasons else "")
        log(f"   {st:<4}  {title}" + (f"  ({main_r})" if main_r and st != PASS else ""))
    log(f"Total time: {time.time() - t0:.0f} s")
    log("=" * 64)

    out = os.path.splitext(a.xdf)[0] + "_QC"
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "qc_summary.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(_log_lines))
    s = qc.c.get("st", {})
    with open(os.path.join(out, "qc_channels.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["channel", "name", "status", "reasons", "saturated_pct", "noise_50Hz", "median_freq_Hz"])
        for c in qc.ch:
            iss = qc.issues[c]
            stat = FAIL if any(l == FAIL for l, _ in iss) else WARN if iss else PASS
            w.writerow([c + 1, labels[c] if len(labels) == X.shape[1] else "", stat, "; ".join(r for _, r in iss),
                        round(100 * s["clip"][c], 1) if s else "", round(s["line"][c], 2) if s else "",
                        round(float(s["medfreq"][c])) if s else ""])
    log(f"Report saved in {out}")


if __name__ == "__main__":
    main()
