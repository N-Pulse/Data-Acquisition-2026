# XDF → TrialData conversion

Converts a raw LabRecorder `.xdf` session into TrialData files (`.npz`) that the
Decoding team's prune pipeline loads directly. Run it right after each acquisition
session, then upload the `.npz` files together with the original `.xdf` and the
PsychoPy event log (`stim_log_*.csv`).

No preprocessing is done: the signal values are copied from the `.xdf` unchanged
(no filtering, resampling or re-referencing).

Requirements: Python with `numpy` and `pyxdf` (`matplotlib`, and optionally `scipy`, for the plots).

## Pipeline

The examples use sub-P014; replace the paths with your session.

### 1. Check the recording

```
python inspect_xdf.py ..\Data\raw\2026-11-18\sub-P014\ses-S001\eeg\sub-P014_ses-S001_task-Default_run-001_eeg.xdf
```

This lists the streams in the file and warns if the marker stream is missing, empty
or recorded twice. It tells you which route to take in step 2.

### 2a. Marker stream is fine: convert directly

```
python xdf_to_trialdata.py ..\Data\raw\2026-11-18\sub-P014\ses-S001\eeg\sub-P014_ses-S001_task-Default_run-001_eeg.xdf --preset chuv --movements ..\MOVEMENTS_shared_fall2026.py --baselines ..\baselines.py
```

### 2b. Marker stream is missing or empty: rebuild the markers from the event log

First find the trigger channel and the clock offset between the two laptops:

```
python find_trigger_channel.py ..\Data\raw\2026-11-18\sub-P014\ses-S001\eeg\sub-P014_ses-S001_task-Default_run-001_eeg.xdf ..\Data\raw\2026-11-18\sub-P014\ses-S001\eeg\stim_log_20261118_113119.csv
```

If it reports ✔, it prints a conversion command that already contains
`--event-log`, `--event-log-offset` and `--event-log-drift-ppm`. Run that command,
replacing `<channel options>` with:

```
--preset chuv --movements ..\MOVEMENTS_shared_fall2026.py --baselines ..\baselines.py
```

If it reports ✘ or ?, the markers can't be aligned reliably: don't convert that
session yet, and check the event log and the trigger cable.

### 3. Check the result

```
python check_trialdata.py ..\Data\raw\2026-11-18\sub-P014\ses-S001\eeg\sub-P014_ses-S001_task-Default_run-001_eeg_emg.npz --plot --channel emg1
```

or, for the EEG file (less useful than EMG for checking the timing):

```
python check_trialdata.py ..\Data\raw\2026-11-18\sub-P014\ses-S001\eeg\sub-P014_ses-S001_task-Default_run-001_eeg_eeg.npz --plot --channel eeg1
```

This prints what the file contains (source, channel layout, marker legend, marker
timeline in time order) and plots one movement block. In the plot, the move phases
are shaded: **the EMG bursts should fall inside the shaded areas.** A burst starting a
second or two into the shading is normal (the participant follows the video).

Useful options: `--block 5` (another block), `--window 128 175` (any time window, in
seconds), `--all` (print the full timeline), `--save block1.png` (save the plot).

## How it works

### Output files

Each session gives two files next to the `.xdf`: `…_eeg.npz` (EEG) and `…_emg.npz`
(EMG). The prune pipeline needs one TrialData per signal type, because each TrialData
has a single `signal_type` and sampling rate. Each file contains:

- `signal_ch`: the signal, shape (channels, time), raw values
- `markers`: one marker code per sample, shape (1, time)
- `channel_names`, `sfreq` (sampling rate), subject, protocol version
- a header with: the source `.xdf` and its checksum, how the markers were obtained,
  the channel layout (`montage`) and the marker legend (`marker_legend`)

The `.xdf` itself is never modified.

### Markers

Each marker code is held from its onset until the next marker, so every sample has the
code of the phase it belongs to (0 before the first marker). The codes follow the
protocol: `phase*10000 + arm*1000 + baseline*100 + movement`, with phases cue = 1,
prep = 3, move = 5, return = 7, ITI = 9. Rest periods are 9701 (eyes open) and 9702
(eyes closed).

The markers stay numeric, as the prune pipeline expects. The header's
`marker_legend` gives the name of every code (phase, arm, baseline, movement), taken
from the `MOVEMENTS_shared_fall2026.py` and `baselines.py` files passed with
`--movements` and `--baselines`. Use the files of the protocol version the session was
recorded with.

### Channel layout (`--preset chuv`)

The CHUV `.xdf` files don't say which columns are EEG and which are EMG (all columns
are labelled EEG, and only 65 of the 177 have a name). The `chuv` preset uses the
known layout:

| Columns | Content |
| --- | --- |
| 0–127 | EEG, saved as `eeg1`–`eeg128` |
| 128–133 | unused |
| 134–141 | EMG, saved as `emg1`–`emg8` |
| 142–175 | unused |
| 176 | Arduino trigger (used for alignment, not saved) |

The converter refuses streams that don't have exactly 177 columns. For another layout,
use `--eeg-channels`, `--emg-channels` and `--trigger-channel` instead of the preset.
Without any layout option, all channels go into the EEG file (the converter warns about
this).

### Rebuilding markers from the event log

When the LSL marker stream wasn't recorded, the markers come from the PsychoPy event
log, which has the start time and code of every phase. Its times use the stimulus PC's
clock, which differs from the recording laptop's clock, so the two have to be aligned:

1. The Arduino sends a pulse to the amplifier at every phase, recorded in column 176.
2. `find_trigger_channel.py` finds the time shift at which the logged events line up
   with those pulses, then fits the clock offset and drift between the two laptops.
3. The converter places every logged event on the recording's timeline with that
   offset and drift.

ITI markers aren't written to the log; they are rebuilt at the end of each return
phase. The test pings (9999), start (8888), skipped block (9801) and end (8899) markers
can't be recovered from the log.

### Checks

- `inspect_xdf.py`: missing, empty or duplicated marker streams; channel names not
  matching the number of columns.
- `find_trigger_channel.py`: how many logged events match a trigger pulse, the
  residual error and the clock drift.
- `xdf_to_trialdata.py`: refuses the conversion if fewer than 90% of the rebuilt
  events fall inside the recording, or if the column count doesn't match the preset.
  Every saved file is reloaded and compared with what was written.
- `check_trialdata.py`: the timeline and the EMG plot, checked by eye.

### Other options

- `--overwrite`: replace existing `.npz` files.
- `--dry-run`: convert and report without writing anything.
- `--directory-structure none --subject-id N`: for files that aren't in the
  `<date>\<subject>\<session>\<modality>\` folder layout.
- `--marker-stream-index N`: choose between two different copies of a marker stream
  (identical copies are merged automatically).
- `python xdf_to_trialdata.py --help` lists everything.
