# EMG-only (NPulse bracelet) protocol - adapted from eeg_emg_v3.py
# Same task, movements, baselines and LSL marker scheme as v3; no EEG, no Arduino.

# -*- coding: utf-8 -*-
from psychopy import core, visual, event, gui, prefs
import psychopy  # for psychopy.__version__
from pylsl import StreamInfo, StreamOutlet, local_clock
import os, random, re, gc
from collections import OrderedDict
import csv, time
import json

# Prefer stable movie backends (harmless if missing)
prefs.general['moviesLib'] = ['ffpyplayer', 'moviepy', 'avbin']

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# Directory with video instructions (same as v3)
MEDIA_DIR = os.path.join(SCRIPT_DIR, "..", "stimuli", "videos_reencoded")

# Output location: <BIDS_ROOT>/<sub>/<ses>/<DEVICE_FOLDER>/
BIDS_ROOT = os.path.join(os.getcwd(), "Data", "raw")
DEVICE_FOLDER = "emg_kraken"

# ----------------------------- Codes -----------------------------
PHASE = {"cue": 1, "prep": 3, "move": 5, "return": 7, "iti": 9}
ARM_CODES = {"Left": 1, "Right": 2}

# ----------------------------- MOVEMENTS (imported) -----------------------------
try:
    from MOVEMENTS_shared_fall2026 import MOVEMENTS, MOVEMENTS_VERSION
    from baselines import BASELINE_NAMES, baseline_of
except ImportError as e:
    raise RuntimeError(
        "Could not import MOVEMENTS. Ensure MOVEMENTS_shared_fall2026.py "
        "and baselines.py are in the same directory."
    ) from e


# --- helpers for labels/keys ---
_strip_bl = re.compile(r"\s*\((?:up|side|down)\)\s*$", re.IGNORECASE)


def strip_baseline_suffix(lbl: str) -> str:
    return _strip_bl.sub("", lbl)


def movement_root(key_or_file: str) -> str:
    return re.sub(r"^(?:1_up_|2_side_|3_down_)", "", key_or_file)


# ----------------------------- Markers -----------------------------
# LSL marker encoding: phase, arm, baseline, movement (identical to v3,
# so EEG/EMG and EMG-only sessions can be analysed with the same code)
def make_marker(phase_code: int, arm_code: int, base_code: int, move_code: int) -> int:
    """
    LSL marker code:
      marker = phase*10000 + arm*1000 + base*100 + move

    - phase_code: PHASE[...] (1, 3, 5, 7, 9)
    - arm_code:   ARM_CODES[...] (1/2)
    - base_code:  baseline code (1-6)
    - move_code:  MOVEMENTS[mkey]["code"]
    """
    return phase_code * 10000 + arm_code * 1000 + base_code * 100 + move_code


def push_event_codes(outlet, arm: str, phase: str, base_code: int, move_code: int) -> int:
    """Send an LSL marker on `outlet` and return it (no hardware trigger in this setup)."""
    lsl_marker = make_marker(PHASE[phase], ARM_CODES[arm], base_code, move_code)
    outlet.push_sample([lsl_marker], timestamp=local_clock())
    return lsl_marker


# ----------------------------- GUI  -----------------------------
def setup_gui():
    # -1) Subject & acquisition params
    dS = gui.Dlg(title="Participant / Acquisition (EMG NPulse)")
    dS.addField("Subject ID (e.g. sub-001)", "sub-001")
    dS.addField("EMG sampling rate (Hz)", 500)
    dS.addField("Session label (e.g. ses-001)", "ses-001")
    okS = dS.show()
    if not dS.OK:
        core.quit()
    subj_id = str(okS[0]).strip()
    emg_fs = float(okS[1])
    session_label = str(okS[2]).strip()
    eeg_fs = None  # no EEG in this setup

    # 0) Baseline
    d0 = gui.Dlg(title="Experiment Setup — Start Options")
    d0.addText("Choose the baseline orientation:")
    d0.addField("Baseline position",
                choices=[BASELINE_NAMES[i] for i in range(1, 7)],
                initial=BASELINE_NAMES[2])
    ok0 = d0.show()
    if not d0.OK:
        core.quit()

    base_choice = ok0[0]
    rev_map = {v: k for k, v in BASELINE_NAMES.items()}
    chosen_baseline = rev_map[base_choice]  # 1-6

    # 1) Movements (filtered) in two checkbox pages
    avail = [(k, v) for k, v in MOVEMENTS.items()
             if baseline_of(v) == int(chosen_baseline)]
    if not avail:
        d = gui.Dlg(title="No videos")
        d.addText(f"No movement videos for {BASELINE_NAMES[chosen_baseline]} (code={chosen_baseline}).")
        d.show()
        core.quit()

    avail.sort(key=lambda kv: strip_baseline_suffix(kv[1]["label"]).lower())
    n = len(avail)
    mid = n // 2 if n > 1 else n

    def movement_page(page_items, title):
        fields = OrderedDict()
        label_to_key = {}
        for k, v in page_items:
            label = strip_baseline_suffix(v["label"])
            label_to_key[label] = k
            fields[label] = True  # all movements ticked by default
        dlg = gui.DlgFromDict(dictionary=fields, title=title, order=list(fields.keys()))
        if not dlg.OK:
            core.quit()
        return {label_to_key[label]: bool(val) for label, val in fields.items()}

    selections = {}
    if mid > 0:
        selections.update(
            movement_page(avail[:mid], f"Movements (page 1/2) — {BASELINE_NAMES[chosen_baseline]}")
        )
    if mid < n:
        selections.update(
            movement_page(avail[mid:], f"Movements (page 2/2) — {BASELINE_NAMES[chosen_baseline]}")
        )

    if not any(selections.values()):
        d = gui.Dlg(title="Nothing selected")
        d.addText("No movements were selected.")
        d.show()
        core.quit()

    # Arms (checkboxes)
    arms_dict = OrderedDict([("Left arm", True), ("Right arm", True)])
    d_arms = gui.DlgFromDict(dictionary=arms_dict, title="Experiment Setup — Arms",
                             order=list(arms_dict.keys()))
    if not d_arms.OK:
        core.quit()
    arms = []
    if arms_dict["Left arm"]:
        arms.append("Left")
    if arms_dict["Right arm"]:
        arms.append("Right")
    if not arms:
        d = gui.Dlg(title="No arms")
        d.addText("No arms selected.")
        d.show()
        core.quit()

    # 2) Timing + design
    d2 = gui.Dlg(title="Experiment Setup — Timing and Design")
    d2.addText("Timing (seconds)")
    d2.addField("Cue dur", 3.0)
    d2.addField("Prep countdown", 3.0)
    d2.addField("Return dur", 2.0)
    d2.addField("ITI", 2.0)
    d2.addField("Fix before cue", 1.0)
    d2.addField("Countdown before first cue", 0)

    d2.addText("Design")
    d2.addField("# reps per movement", 6)
    d2.addField("Order", choices=["Random", "Ordered"], initial="Random")
    d2.addField("Inter-block fix", 5.0)
    d2.addField("Test LSL pings?", choices=["Yes", "No"], initial="Yes")
    d2.addField("Fullscreen?", choices=["Yes", "No"], initial="Yes")
    ok2 = d2.show()
    if not d2.OK:
        core.quit()

    i = 0
    cue = float(ok2[i])
    prep = float(ok2[i + 1])
    ret = float(ok2[i + 2])
    iti = float(ok2[i + 3])
    fix = float(ok2[i + 4])
    cdown = float(ok2[i + 5])
    i += 6
    reps = int(ok2[i])
    i += 1
    order = ok2[i]
    i += 1
    ibfix = float(ok2[i])
    i += 1
    test = (ok2[i] == "Yes" or ok2[i] == 0)
    i += 1
    fs = (ok2[i] == "Yes" or ok2[i] == 0)

    return dict(
        subject_id=subj_id, eeg_fs=eeg_fs, emg_fs=emg_fs, session_label=session_label,
        baseline_code=chosen_baseline,
        incl=selections, arms=arms,
        cue=cue, prep=prep, ret=ret, iti=iti, fix=fix, cdown=cdown,
        reps=reps, order=order, ibfix=ibfix,
        test=test, fs=fs,
    )


# ----------------------------- Media resolution -----------------------------
def arm_candidates(basefile, arm):
    s, e = os.path.splitext(basefile)
    a = arm.lower()
    # try arm-suffixed then generic; try common extensions if needed
    bases = [f"{s}_{a}", s]
    exts = [e] if e else []
    for ext in [".mp4", ".mov", ".MP4", ".MOV"]:
        if ext not in exts:
            exts.append(ext)
    return [b + ext for b in bases for ext in exts]


def resolve_media_path(move_key, arm):
    basefile = MOVEMENTS[move_key]["file"]
    for fname in arm_candidates(basefile, arm):
        p = os.path.join(MEDIA_DIR, fname)
        if os.path.exists(p):
            return p
    # If not found, return None (the block is skipped)
    print("video not found:", basefile, "in", MEDIA_DIR)
    return None


def load_movie(win, path):
    """Precharge a MovieStim (returns None if absent or invalid file)."""
    if not path or not os.path.exists(path):
        return None
    try:
        return visual.MovieStim(win, path, loop=False)
    except Exception:
        return None


# ----------------------------- Playback (robust, legacy MovieStim) -----------------------------
def play_movie_robust(win, path, overlay_text="", dur=None, stim=None, on_first_flip=None):
    """
    Create a MovieStim (legacy), play it from start, and stop when:
      - movie finishes (status), OR
      - last frame reached / frames stall, OR
      - elapsed time >= dur (if dur specified), else duration + margin.
    """
    # If no path (missing media), show text for requested duration
    if not path or not os.path.exists(path):
        msg = visual.TextStim(win, text=overlay_text or "Missing video", color="white", height=0.05, pos=(0, -0.45))
        clk = core.Clock()
        while dur is None or clk.getTime() < float(dur):
            if 'escape' in event.getKeys(['escape']):
                core.quit()
            msg.draw()
            win.flip()
        return

    # Create MovieStim (except if it was already precharged)
    try:
        if stim is None:
            stim = visual.MovieStim(win, path, loop=False)
    except Exception:
        msg = visual.TextStim(win, text=f"Video error:\n{os.path.basename(path)}", color="white", height=0.05)
        clk = core.Clock()
        while dur is None or clk.getTime() < float(dur):
            if 'escape' in event.getKeys(['escape']):
                core.quit()
            msg.draw()
            win.flip()
        return

    # Optional overlay label (movement/arm)
    overlay = visual.TextStim(win, text=overlay_text, color="white", height=0.04, pos=(0, -0.45)) if overlay_text else None

    # Try to read metadata (may not exist in legacy builds)
    fps = n_frames = duration = None
    try:
        fps = stim.getMovieFrameRate()
    except Exception:
        pass
    try:
        n_frames = stim.nFrames
    except Exception:
        pass
    try:
        duration = stim.duration
    except Exception:
        pass
    if duration is None and fps and n_frames:
        duration = float(n_frames) / float(fps)

    # Start playback (marker is sent right after the first frame is displayed)
    if on_first_flip is not None:
        win.callOnFlip(on_first_flip)
    try:
        stim.play()
    except Exception:
        pass

    clk = core.Clock()
    margin = 0.3  # extra time past duration if we rely on duration

    # If user passed a fixed dur, cap by dur; otherwise play full clip (auto-detect)
    cap = float(dur) if dur is not None else (None if duration is None else duration + margin)

    while True:
        if 'escape' in event.getKeys(['escape']):
            core.quit()

        try:
            stim.draw()
        except RuntimeError as e:
            print(f"[VIDEO] end of clip or missing frame ({e})")
            break

        if overlay:
            overlay.draw()
        win.flip()

        # A) declared finished
        try:
            if stim.status == visual.FINISHED:
                break
        except Exception:
            pass

        # B) last frame / frames stall
        try:
            fi = stim.frameIndex
            if n_frames is not None and fi >= (n_frames - 1):
                break
        except Exception:
            pass

        # C) cap by time
        if cap is not None and clk.getTime() >= cap:
            break

        # safety
        if clk.getTime() > 300:
            break

    try:
        stim.stop()
    except Exception:
        pass
    stim = None
    gc.collect()
    core.wait(0.05)  # brief settle


# ----------------------------- Countdown -----------------------------
def show_countdown(win, secs, txt_stim):
    if secs < 1:
        return
    for t in range(int(secs), 0, -1):
        if 'escape' in event.getKeys(['escape']):
            core.quit()
        txt_stim.text = str(t)
        txt_stim.draw()
        win.flip()
        core.wait(1.0)


# -------------------------- Error messages (vids + movements) ------------------------
def show_message(win, text, seconds=3.0):
    msg = visual.TextStim(win, text=text, color="white", height=0.04, wrapWidth=1.5)
    clk = core.Clock()
    while clk.getTime() < seconds:
        if 'escape' in event.getKeys(['escape']):
            core.quit()
        msg.draw()
        win.flip()


def validate_movements(M, media_dir):
    problems = []
    groups = {}
    for k, v in M.items():
        toks = frozenset(t for t in movement_root(k).split("_")
                         if not re.fullmatch(r"\d+se[cx]", t))
        groups.setdefault(toks, set()).add(v["code"])
    for toks, codes in groups.items():
        if len(codes) > 1:
            problems.append(f"different codes for the same movement {sorted(toks)}: {sorted(codes)}")
    for k, v in M.items():
        cands = arm_candidates(v["file"], "Left") + arm_candidates(v["file"], "Right")
        if not any(os.path.exists(os.path.join(media_dir, c)) for c in cands):
            problems.append(f"video file not found: {v['file']}")
    return problems


# ----------------------------- Event log helper -----------------------------
def log_event(event_log, phase, t_start, t_end, lsl_marker, subject_id, block, rep,
              arm, base_code, move_code, mkey, media_path, psycho_ver, eeg_fs, emg_fs):
    event_log.append({
        "phase": phase,
        "lsl_t_start": t_start,
        "lsl_t_end": t_end,
        "duration_s": t_end - t_start,
        "lsl_marker": lsl_marker,
        "arduino_trigger": None,   # legacy column kept so events.tsv matches v3
        "subject_id": subject_id,
        "block": block,
        "rep": rep,
        "arm": arm,
        "base_code": base_code,
        "move_code": move_code,
        "movement_key": mkey,
        "file": os.path.basename(media_path) if media_path else None,
        "psychopy_version": psycho_ver,
        "eeg_fs": eeg_fs,
        "emg_fs": emg_fs,
    })


# ----------------------------- Main -----------------------------
def main():

    print(f"[MOVEMENTS] {MOVEMENTS_VERSION}, {len(MOVEMENTS)} movements")
    for p in validate_movements(MOVEMENTS, MEDIA_DIR):
        print("[CHECK]", p)

    # LSL outlet once
    info = StreamInfo(name='stimulus_stream', type='Markers', channel_count=1,
                      channel_format='int32', source_id='stimulus_stream_001')
    exp = info.desc().append_child("experiment")
    exp.append_child_value("task", "Upper-limb both arms")
    exp.append_child_value("version", "EMG-only NPulse (adapted from v3), LSL-only")
    outlet = StreamOutlet(info)

    # Config
    cfg = setup_gui()

    # Single window for the whole run; skip frame-rate measurement
    win = visual.Window(fullscr=cfg["fs"], units='height', color="black", checkTiming=False)

    # UI stims
    fix = visual.TextStim(win, text="+", color="white", height=0.05)
    ready = visual.TextStim(win, text="Start your LabRecorder now.\n\nRecording will begin shortly.", color="white", height=0.035)
    endt = visual.TextStim(win, text="Finished! Thank you.", color="white", height=0.035)
    countdown = visual.TextStim(win, text="", height=0.08, color="white")
    label = visual.TextStim(win, text="", height=0.04, color="white", pos=(0, -0.45))
    retxt = visual.TextStim(win, text="Return to Baseline", height=0.04, color="white", pos=(0, -0.45))
    instruction_prep = visual.TextStim(win, text="Movement instruction video (do not perform the movement)", color="white", height=0.05)
    instruction_move = visual.TextStim(win, text="Perform the movement synchronized with the video", color="white", height=0.05)

    # --- event log (per-event rows) ---
    event_log = []
    psycho_ver = psychopy.__version__
    subject_id = cfg["subject_id"]
    session_label = cfg["session_label"]
    eeg_fs = cfg["eeg_fs"]
    emg_fs = cfg["emg_fs"]

    # Build blocks list
    moves = [k for k, v in cfg["incl"].items() if v]
    if not moves or not cfg["arms"]:
        visual.TextStim(win, text="No arms/movements selected", color="white").draw()
        win.flip()
        core.wait(2)
        win.close()
        core.quit()

    blocks = [(a, m) for a in cfg["arms"] for m in moves]
    if cfg["order"].lower().startswith("rand"):
        random.shuffle(blocks)

    # Optional LSL test pings
    if cfg["test"]:
        for _ in range(5):
            outlet.push_sample([9999])
            core.wait(0.5)

    # Ready screen
    ready.draw()
    win.flip()
    outlet.push_sample([8888])
    core.wait(1.5)

    # Pre-run global countdown
    if cfg["cdown"] > 0:
        show_countdown(win, cfg["cdown"], countdown)

    # Run blocks
    for bi, (arm, mkey) in enumerate(blocks):
        move_code = MOVEMENTS[mkey]["code"]
        base_code = baseline_of(MOVEMENTS[mkey])

        # Resolve best file for this arm (tries *_left/_right then generic)
        media_path = resolve_media_path(mkey, arm)
        if media_path is None:
            print(f"[SKIP] video not found: {mkey} ({arm})")
            outlet.push_sample([9801])  # "block skipped" marker
            show_message(win, f"VIDEO NOT FOUND\n{arm} — {mkey}\nSkipping to next block", 4.0)
            continue
        print(media_path)
        nice_label = f"{arm.upper()} — {strip_baseline_suffix(MOVEMENTS[mkey]['label'])}"

        block_name = mkey[2:].replace("_", " ")
        new_block_instruction = visual.TextStim(win, text=f"New movement block : \n {block_name}", color="white", height=0.05)
        new_block_instruction.draw()
        win.flip()
        core.wait(4.0)

        # CUE INSTRUCTION
        instruction_prep.draw()
        win.flip()
        core.wait(2.0)

        # Fixation before cue
        if cfg["fix"] > 0:
            label.text = nice_label
            fix.draw()
            label.draw()
            win.flip()
            core.wait(cfg["fix"])

        # CUE
        t_start = local_clock()
        lsl_marker = push_event_codes(outlet, arm, "cue", base_code, move_code)
        play_movie_robust(win, media_path, overlay_text=nice_label, dur=cfg["cue"])
        t_end = local_clock()
        log_event(event_log, "cue", t_start, t_end, lsl_marker, subject_id, bi + 1, 0,
                  arm, base_code, move_code, mkey, media_path, psycho_ver, eeg_fs, emg_fs)

        for r in range(cfg["reps"]):
            event.clearEvents()

            # INSTRUCTION BEFORE MOVE (movie is precharged during this screen)
            instruction_move.draw()
            win.flip()
            _t0 = core.getTime()
            movie_stim = load_movie(win, media_path)
            core.wait(max(0.0, 1.5 - (core.getTime() - _t0)))

            # PREP
            t_start = local_clock()
            lsl_marker = push_event_codes(outlet, arm, "prep", base_code, move_code)
            show_countdown(win, cfg["prep"], countdown)
            t_end = local_clock()
            log_event(event_log, "prep", t_start, t_end, lsl_marker, subject_id, bi + 1, r + 1,
                      arm, base_code, move_code, mkey, media_path, psycho_ver, eeg_fs, emg_fs)

            # MOVE: marker is sent right after the first video frame is displayed
            t_holder = {}

            def _send_move_marker():
                t_holder["t"] = local_clock()
                t_holder["marker"] = push_event_codes(outlet, arm, "move", base_code, move_code)

            play_movie_robust(win, media_path, overlay_text=nice_label, dur=None,
                              stim=movie_stim, on_first_flip=_send_move_marker)
            if "t" not in t_holder:      # safety (video error: the marker is still sent)
                _send_move_marker()
            movie_stim = None
            t_start = t_holder["t"]
            lsl_marker = t_holder["marker"]
            t_end = local_clock()
            log_event(event_log, "move", t_start, t_end, lsl_marker, subject_id, bi + 1, r + 1,
                      arm, base_code, move_code, mkey, media_path, psycho_ver, eeg_fs, emg_fs)

            # RETURN (text only)
            if cfg["ret"] > 0:
                t_start = local_clock()
                lsl_marker = push_event_codes(outlet, arm, "return", base_code, move_code)
                fix.draw()
                retxt.draw()
                win.flip()
                core.wait(cfg["ret"])
                t_end = local_clock()
                log_event(event_log, "return", t_start, t_end, lsl_marker, subject_id, bi + 1, r + 1,
                          arm, base_code, move_code, mkey, media_path, psycho_ver, eeg_fs, emg_fs)

            # ITI (marker sent, not logged in the CSV / events.tsv, as in v3)
            if cfg["iti"] > 0:
                push_event_codes(outlet, arm, "iti", base_code, move_code)
                fix.draw()
                win.flip()
                core.wait(cfg["iti"])

        # Inter-block fixation
        if bi < len(blocks) - 1 and cfg["ibfix"] > 0:
            fix.draw()
            win.flip()
            core.wait(cfg["ibfix"])

    # --- automatic end screen ---
    endt.draw()
    win.flip()
    outlet.push_sample([8899])

    # --- save original event log to CSV (legacy) ---
    log_dir = os.path.join(os.getcwd(), "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_name = f"stim_log_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    log_path = os.path.join(log_dir, log_name)

    fieldnames = [
        "phase", "lsl_t_start", "lsl_t_end", "duration_s",
        "lsl_marker", "arduino_trigger",
        "subject_id", "block", "rep", "arm", "base_code", "move_code",
        "movement_key", "file", "psychopy_version", "eeg_fs", "emg_fs"
    ]

    with open(log_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(event_log)

    # --- BIDS-style exports (EMG-only) ---
    sub_dir = os.path.join(BIDS_ROOT, subject_id, session_label, DEVICE_FOLDER)
    os.makedirs(sub_dir, exist_ok=True)

    recording_base = f"{subject_id}_{session_label}_task_movement"
    emg_json_path = os.path.join(sub_dir, recording_base + "_emg.json")

    events_base = f"{subject_id}_{session_label}_task_events"
    events_path = os.path.join(sub_dir, events_base + ".tsv")
    events_json_path = os.path.join(sub_dir, events_base + ".json")

    # Compute onset relative to first event
    t0 = event_log[0]["lsl_t_start"] if event_log else 0.0

    # Write events.tsv (same columns as v3)
    with open(events_path, "w", newline="", encoding="utf-8") as f_ev:
        w_ev = csv.writer(f_ev, delimiter="\t")
        w_ev.writerow([
            "onset", "duration", "trial_type",
            "arm", "base_code", "move_code", "movement_key",
            "block", "rep",
            "lsl_marker", "arduino_trigger"
        ])
        for ev in event_log:
            onset = float(ev["lsl_t_start"] - t0) if ev["lsl_t_start"] is not None else ""
            duration = float(ev["duration_s"]) if ev["duration_s"] is not None else ""
            w_ev.writerow([
                onset,
                duration,
                ev["phase"],
                ev["arm"],
                ev["base_code"],
                ev["move_code"],
                ev["movement_key"],
                ev["block"],
                ev["rep"],
                ev["lsl_marker"],
                ev["arduino_trigger"],
            ])

    # Write events.json (column metadata)
    events_meta = {
        "onset": {
            "Description": "Event onset in seconds, relative to first logged event.",
            "Units": "s"
        },
        "duration": {
            "Description": "Event duration.",
            "Units": "s"
        },
        "trial_type": {
            "Description": "Phase type (cue, prep, move, return)."
        },
        "arm": {
            "Description": "Which arm was used (Left or Right)."
        },
        "base_code": {
            "Description": "Baseline position 1-6. orientation = ((code-1) % 3) + 1 (1: up, 2: side, 3: down); hand state = open if code <= 3, closed if code >= 4."
        },
        "move_code": {
            "Description": "Canonical movement code, independent of baseline position."
        },
        "movement_key": {
            "Description": "Key from MOVEMENTS dict describing the movement."
        },
        "block": {
            "Description": "Block index (1-based)."
        },
        "rep": {
            "Description": "Repetition index within a block (0 for cue, 1..N for trials)."
        },
        "lsl_marker": {
            "Description": "Integer marker sent over LSL: phase*10000 + arm*1000 + base*100 + move. Same encoding as the EEG/EMG protocol (v3)."
        },
        "arduino_trigger": {
            "Description": "Legacy column; always empty in this EMG-only setup."
        }
    }
    with open(events_json_path, "w", encoding="utf-8") as f_ej:
        json.dump(events_meta, f_ej, indent=4)

    # Minimal sidecar JSON for the EMG recording
    emg_meta = {
        "TaskName": "movement",
        "Device": "NPulse EMG bracelet",
        "SamplingFrequency": emg_fs,
        "RecordingType": "continuous",
        "RecordingDuration": float(event_log[-1]["lsl_t_end"] - event_log[0]["lsl_t_start"]) if event_log else None,
        "MovementsVersion": MOVEMENTS_VERSION,
        "HardwareTriggers": "None (LSL markers only).",
        "LSLMarkers": "stimulus_stream, integer channel named 'Markers'."
    }
    with open(emg_json_path, "w", encoding="utf-8") as f_emgj:
        json.dump(emg_meta, f_emgj, indent=4)

    # brief on-screen confirmation
    print(
        f"\nRun summary saved: {log_path}\n"
        f"BIDS events saved in: {sub_dir}\n"
        f"Remember to save the LabRecorder file as: {recording_base}\n"
    )

    core.wait(3.0)  # end message showing for 3 seconds
    win.close()
    core.quit()


if __name__ == "__main__":
    main()