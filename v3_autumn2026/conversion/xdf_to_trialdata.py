# ================================================================
# 0. Section: IMPORTS
# ================================================================
"""Standalone XDF -> TrialData (.npz) converter. Needs only numpy + pyxdf.

Restructure a raw acquisition .xdf into TrialData actors, and (de)serialise them.

Restructuring only: sample values are never filtered, resampled, re-referenced,
rescaled or cast. The one thing that touches time is pyxdf's own clock
synchronisation / dejittering of *timestamps* at load time, which is what lets
markers from another LSL outlet be placed on the right sample. Both options are
recorded in the output header.

One TrialData is produced per (signal stream, modality):
- a stream holding EEG + AUX/EMG channels (Biotech amp) gives one EEG and one EMG
  TrialData;
- separate EEG and EMG streams (CHUV / in-house rigs) give one TrialData each.
Each TrialData keeps its own stream's native sampling rate, and the markers are
projected onto that stream's own timestamps.
"""

import re
import sys
import copy
import argparse
import json
import hashlib
import datetime as dt

import numpy as np

from typing import Any, Literal
from pathlib import Path
from dataclasses import dataclass, field
from numpy.typing import NDArray


# ──────────────────────────────────────────────────────
# Local mirror of bmiemg.prune TrialData (no dependency on the prune repo).
# Field names/types must stay identical: the .npz written here is loaded
# into the real TrialData by bmiemg's TrialNpzLoader.
# ──────────────────────────────────────────────────────
Signal = Literal["emg", "eeg"]


@dataclass(kw_only=True)
class TrialData:
    signal_ch: NDArray  # shape (channels, time)
    markers: NDArray  # shape (1, time)
    channel_names: list[str]
    sfreq: float
    file_header: dict
    file_name: str
    file_path: Path
    directory_structure: str = "bids_local"
    protocol_version: int = 0
    signal_type: Signal | None = None
    subject_id: int | None = None

    # Same derivation as bmiemg MetadataActor: <date>/<subject>/<session>/<modality>/<file>
    @property
    def session_folder(self) -> Path | None:
        return self.file_path.parent.parent if self.directory_structure == "bids_local" else None

    @property
    def session_number(self) -> int | None:
        f = self.session_folder
        return int(f.name[-2:]) if f is not None else None

    @property
    def subject_number(self) -> int | None:
        if self.subject_id is not None:
            return self.subject_id
        f = self.session_folder
        return int(f.parent.name[-2:]) if f is not None else None

    @property
    def date(self) -> dt.date | None:
        f = self.session_folder
        return dt.date.fromisoformat(f.parent.parent.name) if f is not None else None

FORMAT_NAME = "bmiemg.trial_data"
FORMAT_VERSION = 1
CONVERTER_VERSION = "1.0.0"

MarkerMode = Literal["hold", "impulse"]

# Channel "type" (lower-cased) -> modality. Same convention as SignalSplitStep.
DEFAULT_CHANNEL_TYPE_MAP: dict[str, Signal] = {
    "eeg": "eeg",
    "emg": "emg",
    "aux": "emg",
}


# ================================================================
# 1. Section: Options
# ================================================================
@dataclass
class ConversionOptions:
    # Marker handling
    marker_stream: str | None = None  # name; required when several marker streams exist
    marker_stream_index: int | None = None  # pick among same-named copies (0-based)
    marker_mode: MarkerMode = "hold"  # "hold" matches SignalUnwarpStep
    background_marker: int = 0
    marker_code_map: dict[str, int] | None = None  # for non-numeric marker strings
    event_log: Path | None = None  # PsychoPy stim_log_*.csv, used if the XDF has no markers
    event_log_iti: str = "auto"  # "auto" | "yes" | "no": rebuild ITI markers from the log
    event_log_offset: float = 0.0  # seconds added to log times (stimulus PC -> recording clock)
    event_log_drift_ppm: float = 0.0  # clock rate difference, applied from the first log event

    # Marker legend (names for every code; markers themselves stay numeric)
    movements_file: Path | None = None  # e.g. MOVEMENTS_shared_fall2026.py
    baselines_file: Path | None = None  # e.g. baselines.py (for BASELINE_NAMES)

    # Channel -> modality assignment
    channel_type_map: dict[str, Signal] = field(
        default_factory=lambda: dict(DEFAULT_CHANNEL_TYPE_MAP)
    )
    channel_indices: dict[Signal, list[int]] | None = None  # 0-based, wins over everything
    trigger_index: int | None = None  # column holding hardware triggers (never exported)
    expected_channels: int | None = None  # refuse streams with another column count
    montage_source: str | None = None  # where the layout comes from (stored in the header)
    channel_map: dict[Signal, list[str]] | None = None  # explicit labels, wins over types
    signal_streams: list[str] | None = None  # restrict to these stream names

    # Metadata
    directory_structure: str = "bids_local"
    subject_id: int | None = None
    protocol_version: int = 0
    require_valid_layout: bool = True

    # pyxdf load options (timestamps only, never sample values)
    synchronize_clocks: bool = True
    dejitter_timestamps: bool = True


class ConversionError(ValueError):
    pass


# ──────────────────────────────────────────────────────
# Per-lab channel layouts. Edit here if a montage changes.
# Indices are 0-based positions in the XDF stream; channels not listed are
# left out of both outputs (and listed under "skipped" in the header).
# ──────────────────────────────────────────────────────
_BIOTECH_EEG = [
    "FP1", "FPZ", "FP2", "F7", "F3", "FZ", "F4", "F8", "FC5", "FC1", "FC2", "FC6",
    "M1", "T7", "C3", "CZ", "C4", "T8", "M2", "CP5", "CP1", "CP2", "CP6", "P7",
    "P3", "PZ", "P4", "P8", "POZ", "O1", "O2", "EOG", "AF7", "AF3", "AF4", "AF8",
    "F5", "F1", "F2", "F6", "FC3", "FCZ", "FC4", "C5", "C1", "C2", "C6", "CP3",
    "CP4", "P5", "P1", "P2", "P6", "PO5", "PO3", "PO4", "PO6", "FT7", "FT8", "TP7",
    "TP8", "PO7", "PO8", "OZ",
]  # same as BIOTECH_MAP in bmiemg/data/convert/spliter/ChannelMap.py

PRESETS: dict[str, dict[str, Any]] = {
    # CHUV: whole stream typed "EEG"; 0-127 EEG, 128-133 unused, 134-141 EMG
    "chuv": {
        "channel_indices": {"eeg": list(range(0, 128)), "emg": list(range(134, 142))},
        "trigger_index": 176,
        "expected_channels": 177,
        "montage_source": "assumed CHUV layout (not recorded in the XDF): EEG 0-127, "
                          "EMG 134-141, unused 128-133 and 142-175, trigger 176",
    },
    # Biotech: selected by label (EMG on AUX7-AUX12)
    "biotech": {"channel_map": {"eeg": _BIOTECH_EEG, "emg": [f"AUX{i}" for i in range(7, 13)]}},
}


def parse_index_ranges(text: str) -> list[int]:
    """'0-127,130,134-141' -> [0, ..., 127, 130, 134, ..., 141] (0-based, inclusive)."""
    out: list[int] = []
    for part in text.replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part:
            lo, hi = (int(x) for x in part.split("-", 1))
            if hi < lo:
                raise ValueError(f"bad range {part!r}")
            out.extend(range(lo, hi + 1))
        else:
            out.append(int(part))
    if len(set(out)) != len(out):
        raise ValueError(f"repeated channel index in {text!r}")
    return out


def _check_indices(indices: dict[Signal, list[int]]) -> None:
    seen: dict[int, str] = {}
    for mod, idx in indices.items():
        if mod not in ("eeg", "emg"):
            raise ConversionError(f"channel_indices key must be 'eeg' or 'emg', got {mod!r}")
        for i in idx:
            if i < 0:
                raise ConversionError(f"negative channel index {i}")
            if i in seen:
                raise ConversionError(f"channel {i} assigned to both {seen[i]} and {mod}")
            seen[i] = mod


# ================================================================
# 2. Section: Public API
# ================================================================
def load_xdf(path: Path, options: ConversionOptions) -> tuple[list[dict], dict]:
    import pyxdf  # local import: the rest of the module is testable without it

    streams, header = pyxdf.load_xdf(
        str(path),
        synchronize_clocks=options.synchronize_clocks,
        dejitter_timestamps=options.dejitter_timestamps,
    )
    return streams, header


def xdf_to_trials(
    path: Path, options: ConversionOptions | None = None
) -> list[TrialData]:
    options = options or ConversionOptions()
    path = Path(path)
    streams, header = load_xdf(path, options)
    return streams_to_trials(
        streams, header, path, options, source_sha256=_sha256(path)
    )


def streams_to_trials(
    streams: list[dict],
    xdf_header: dict,
    path: Path,
    options: ConversionOptions | None = None,
    source_sha256: str | None = None,
) -> list[TrialData]:
    """Pure restructuring of pyxdf output into TrialData (no file I/O)."""
    options = options or ConversionOptions()
    path = Path(path)
    if options.channel_indices is not None:
        _check_indices(options.channel_indices)

    marker_streams = [s for s in streams if _is_marker_stream(s)]
    signal_streams = [s for s in streams if not _is_marker_stream(s)]
    empty = [s for s in marker_streams if len(s.get("time_stamps", [])) == 0]
    marker_streams = [s for s in marker_streams if len(s.get("time_stamps", [])) > 0]
    marker_stream, marker_selection = _pick_marker_stream(
        marker_streams, options.marker_stream, options.marker_stream_index
    )
    if empty:
        marker_selection["empty_marker_streams_ignored"] = [_stream_name(s) for s in empty]

    if options.event_log is not None:
        if marker_stream is not None:
            marker_selection["event_log"] = "ignored: the XDF has a non-empty marker stream"
        else:
            marker_stream, log_note = _marker_stream_from_log(
                Path(options.event_log), signal_streams, options.event_log_iti,
                options.event_log_offset, options.event_log_drift_ppm,
            )
            marker_selection.update(log_note)

    if options.signal_streams is not None:
        wanted = set(options.signal_streams)
        missing = wanted - {_stream_name(s) for s in signal_streams}
        if missing:
            raise ConversionError(
                f"Requested signal streams not found: {sorted(missing)}. "
                f"Available: {[_stream_name(s) for s in signal_streams]}"
            )
        signal_streams = [s for s in signal_streams if _stream_name(s) in wanted]

    event_ts, event_raw, event_codes = _marker_events(marker_stream, options)

    # 1. Split every signal stream into its modalities
    pieces: list[tuple[dict, Signal, list[int], list[dict]]] = []
    skipped: list[dict] = []
    for stream in signal_streams:
        n_samples = len(stream.get("time_stamps", []))
        if n_samples == 0:
            skipped.append({"stream": _stream_name(stream), "reason": "no samples"})
            continue
        mismatch = _desc_mismatch(stream)
        if mismatch:
            skipped.append({"stream": _stream_name(stream), **mismatch})
        groups, excluded = _group_channels(stream, options)
        _add_trigger_stats(stream, excluded)
        if excluded:
            skipped.append({"stream": _stream_name(stream), "excluded_channels": excluded})
        for modality, idx in groups.items():
            pieces.append((stream, modality, idx, _channel_meta(stream)))

    if not pieces:
        raise ConversionError(
            f"{path.name}: no EEG/EMG channels found in streams "
            f"{[(_stream_name(s), _stream_type(s)) for s in signal_streams]}. "
            "Use --preset, --eeg-channels/--emg-channels or --channel-map. "
            f"Skipped: {skipped}"
        )

    # 2. Name the outputs; disambiguate if two streams give the same modality
    modality_counts: dict[str, int] = {}
    for _, modality, _, _ in pieces:
        modality_counts[modality] = modality_counts.get(modality, 0) + 1

    trials: list[TrialData] = []
    for stream, modality, idx, chan_meta in pieces:
        name = f"{path.stem}_{modality}"
        if modality_counts[modality] > 1:
            name += f"_{_slug(_stream_name(stream))}"

        trials.append(
            _build_trial(
                path=path,
                file_name=name,
                stream=stream,
                modality=modality,
                idx=idx,
                chan_meta=chan_meta,
                xdf_header=xdf_header,
                marker_stream=marker_stream,
                marker_selection=marker_selection,
                event_ts=event_ts,
                event_raw=event_raw,
                event_codes=event_codes,
                skipped=skipped,
                options=options,
                source_sha256=source_sha256,
            )
        )

    if options.directory_structure == "bids_local" and options.require_valid_layout:
        problem = layout_problem(trials[0])
        if problem:
            raise ConversionError(
                f"{path}: {problem}. Expected <date>/<subject>/<session>/<modality>/<file> "
                "(e.g. 2026-11-24/sub-01/ses-01/raw/file.xdf). Move the file, or pass "
                "--directory-structure none --subject-id N."
            )
    return trials


def layout_problem(actor: TrialData) -> str | None:
    """Return why the MetadataActor properties can't be derived, else None."""
    try:
        session, subject, date = actor.session_number, actor.subject_number, actor.date
    except (ValueError, TypeError) as err:
        return f"folder layout does not match {actor.directory_structure!r} ({err})"
    if actor.directory_structure == "bids_local" and None in (session, subject, date):
        return "could not derive session/subject/date from the folder layout"
    return None


# ================================================================
# 3. Section: Serialisation (.npz, no pickle)
# ================================================================
_METADATA_FIELDS = (
    "file_header",
    "file_name",
    "directory_structure",
    "protocol_version",
    "signal_type",
    "subject_id",
)


def save_trial(trial: TrialData, out_path: Path, overwrite: bool = False) -> Path:
    out_path = Path(out_path)
    if out_path.suffix != ".npz":
        raise ValueError(f"TrialData files must end in .npz, got {out_path.name}")
    if out_path.exists() and not overwrite:
        raise FileExistsError(f"{out_path} already exists (pass --overwrite / overwrite=True to replace it)")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    metadata = {f: getattr(trial, f) for f in _METADATA_FIELDS}
    metadata["format"] = FORMAT_NAME
    metadata["format_version"] = FORMAT_VERSION

    tmp = out_path.with_name(out_path.name + ".partial")
    with tmp.open("wb") as fh:  # file handle => numpy won't append another ".npz"
        np.savez_compressed(
            fh,
            signal_ch=trial.signal_ch,
            markers=trial.markers,
            channel_names=np.asarray(trial.channel_names, dtype=str),
            sfreq=np.float64(trial.sfreq),
            metadata=np.asarray(json.dumps(_jsonable(metadata))),
        )
    tmp.replace(out_path)  # atomic: no half-written files in the archive
    return out_path


def load_trial(path: Path) -> TrialData:
    path = Path(path)
    with np.load(path, allow_pickle=False) as data:
        if "metadata" not in data.files:
            raise ValueError(f"{path} is not a {FORMAT_NAME} file (no metadata)")
        metadata = json.loads(str(data["metadata"]))
        if metadata.get("format") != FORMAT_NAME:
            raise ValueError(f"{path} is not a {FORMAT_NAME} file")
        if metadata.get("format_version", 0) > FORMAT_VERSION:
            raise ValueError(
                f"{path} has format_version {metadata['format_version']}; "
                f"this code reads up to {FORMAT_VERSION}"
            )
        return TrialData(
            signal_ch=data["signal_ch"],
            markers=data["markers"],
            channel_names=[str(c) for c in data["channel_names"]],
            sfreq=float(data["sfreq"]),
            file_path=path,
            **{f: metadata[f] for f in _METADATA_FIELDS},
        )


def trials_equal(a: TrialData, b: TrialData) -> bool:
    return (
        a.signal_ch.dtype == b.signal_ch.dtype
        and np.array_equal(a.signal_ch, b.signal_ch, equal_nan=True)
        and np.array_equal(a.markers, b.markers)
        and list(a.channel_names) == list(b.channel_names)
        and float(a.sfreq) == float(b.sfreq)
        and a.signal_type == b.signal_type
        and a.file_name == b.file_name
    )


# ================================================================
# 4. Section: Builders
# ================================================================
def _build_trial(
    *,
    path: Path,
    file_name: str,
    stream: dict,
    modality: Signal,
    idx: list[int],
    chan_meta: list[dict],
    xdf_header: dict,
    marker_stream: dict | None,
    marker_selection: dict,
    event_ts: NDArray,
    event_raw: list[str],
    event_codes: NDArray,
    skipped: list[dict],
    options: ConversionOptions,
    source_sha256: str | None,
) -> TrialData:
    sfreq = _nominal_srate(stream)
    ts = np.asarray(stream["time_stamps"], dtype=np.float64)
    if ts.size > 1 and np.any(np.diff(ts) < 0):
        raise ConversionError(
            f"Stream {_stream_name(stream)!r} has non-monotonic timestamps; "
            "refusing to reorder samples."
        )

    data = np.asarray(stream["time_series"])
    signal = np.ascontiguousarray(data[:, idx].T)  # (time, ch) -> (ch, time), dtype kept

    labels = _channel_labels(stream, data.shape[1])
    if _channel_meta(stream):
        channel_names = [labels[i] for i in idx]  # names from the XDF
    else:
        channel_names = [f"{modality}{k + 1}" for k in range(len(idx))]  # eeg1.., emg1..
    if len(set(channel_names)) != len(channel_names):
        dupes = sorted({c for c in channel_names if channel_names.count(c) > 1})
        raise ConversionError(
            f"Duplicate channel names in {_stream_name(stream)!r}: {dupes}"
        )

    markers, sample_idx, kept, overwritten = project_markers(
        event_ts, event_codes, ts, sfreq, options.marker_mode, options.background_marker
    )

    events = [
        {
            "xdf_timestamp": float(event_ts[i]),
            "value": event_raw[i],
            "code": int(event_codes[i]),
            "sample": int(sample_idx[i]) if kept[i] else None,
        }
        for i in range(event_ts.size)
    ]

    stream_info = _jsonable(_strip_heavy(stream.get("info", {})))
    conversion = {
        "converter": "xdf_to_trialdata.py (standalone)",
        "converter_version": CONVERTER_VERSION,
        "converted_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "source_file": path.name,
        "source_sha256": source_sha256,
        "pyxdf_options": {
            "synchronize_clocks": options.synchronize_clocks,
            "dejitter_timestamps": options.dejitter_timestamps,
        },
        "preprocessing": "none (raw sample values, native dtype and sampling rate)",
        "signal": {
            "stream_name": _stream_name(stream),
            "stream_type": _stream_type(stream),
            "stream_info": stream_info,
            "channel_indices_in_stream": [int(i) for i in idx],
            "channels": [chan_meta[i] if i < len(chan_meta) else {} for i in idx],
            "dtype": str(signal.dtype),
            "first_timestamp": float(ts[0]),
            "last_timestamp": float(ts[-1]),
            "nominal_srate": sfreq,
            "effective_srate": _maybe_float(stream.get("info", {}).get("effective_srate")),
            "gaps": _gap_report(ts, sfreq),
        },
        "markers": {
            "stream_name": _stream_name(marker_stream) if marker_stream else None,
            "selection": marker_selection,
            "mode": options.marker_mode,
            "background": options.background_marker,
            "code_map": options.marker_code_map,
            "n_events": int(event_ts.size),
            "n_outside_signal": int((~kept).sum()),
            "n_overwritten_same_sample": int(overwritten),
            "events": events,
        },
        "skipped": skipped,
    }

    file_header = copy.deepcopy(_jsonable(xdf_header))
    file_header["conversion"] = conversion

    used = sorted(set(int(c) for c in np.unique(markers)) | set(int(c) for c in event_codes))
    table = load_movement_table(options.movements_file, options.baselines_file)
    log_keys = marker_selection.get("code_to_movement_keys", {})
    legend = {str(c): decode_marker(c, table, log_keys.get(str(c))) for c in used}
    file_header["marker_legend"] = legend
    file_header["montage"] = _montage(stream, modality, idx, channel_names, options)
    file_header["marker_scheme"] = {
        "formula": MARKER_SCHEME["formula"],
        "movements_version": table["version"] if table else None,
        "movements_file": table["file"] if table else None,
    }
    for ev in conversion["markers"]["events"]:
        info = legend.get(str(ev["code"]), {})
        ev["phase"] = info.get("phase")
        ev["movement"] = info.get("movement")

    return TrialData(
        signal_ch=signal,
        markers=markers,
        channel_names=channel_names,
        sfreq=sfreq,
        file_header=file_header,
        file_name=file_name,
        file_path=path,
        directory_structure=options.directory_structure,
        protocol_version=options.protocol_version,
        signal_type=modality,
        subject_id=options.subject_id,
    )


def _montage(stream: dict, modality: str, idx: list[int], names: list[str],
             options: ConversionOptions) -> dict:
    """Which XDF column each channel came from, and what the other columns are."""
    n_cols = int(np.asarray(stream["time_series"]).shape[1])
    layout: dict[str, Any] = {}
    if options.channel_indices is not None:
        used = set()
        for mod, cols in options.channel_indices.items():
            layout[mod] = _ranges(sorted(cols))
            used |= set(cols)
        if options.trigger_index is not None:
            layout["trigger"] = options.trigger_index
            used.add(options.trigger_index)
        layout["unused"] = _ranges([i for i in range(n_cols) if i not in used]) or "none"
        source = options.montage_source or "column ranges given on the command line"
    elif options.channel_map is not None:
        source = "channel labels (--channel-map / preset)"
    else:
        source = "XDF channel types"
    return {
        "signal_type": modality,
        "xdf_stream": _stream_name(stream),
        "xdf_columns_total": n_cols,
        "channels": [{"name": n, "xdf_column": int(c)} for n, c in zip(names, idx)],
        "this_file_columns": _ranges(sorted(int(c) for c in idx)),
        "stream_layout": layout or None,
        "names_from_xdf": bool(_channel_meta(stream)),
        "source": source,
    }


def project_markers(
    event_ts: NDArray,
    codes: NDArray,
    signal_ts: NDArray,
    sfreq: float,
    mode: MarkerMode = "hold",
    background: int = 0,
) -> tuple[NDArray, NDArray, NDArray, int]:
    """Place marker events on the nearest signal sample.

    Returns (markers (1, n_samples) int64, sample index per event,
    kept mask per event, number of events overwritten by a later one on the same sample).
    Events more than half a sample outside the signal span are dropped, not clamped.
    """
    n = signal_ts.size
    markers = np.full((1, n), background, dtype=np.int64)
    sample_idx = np.full(event_ts.size, -1, dtype=np.int64)
    kept = np.zeros(event_ts.size, dtype=bool)
    if event_ts.size == 0 or n == 0:
        return markers, sample_idx, kept, 0

    tol = 0.5 / sfreq
    kept = (event_ts >= signal_ts[0] - tol) & (event_ts <= signal_ts[-1] + tol)

    if n == 1:
        sample_idx[:] = 0
    else:
        right = np.clip(np.searchsorted(signal_ts, event_ts), 1, n - 1)
        left = right - 1
        use_left = (event_ts - signal_ts[left]) <= (signal_ts[right] - event_ts)
        sample_idx[:] = np.where(use_left, left, right)

    order = np.argsort(event_ts, kind="stable")
    order = order[kept[order]]
    onsets = sample_idx[order]
    values = codes[order]

    overwritten = int(onsets.size - np.unique(onsets).size)
    if mode == "hold":
        # Each code holds until the next event (as in SignalUnwarpStep).
        for pos, (start, value) in enumerate(zip(onsets, values)):
            end = onsets[pos + 1] if pos + 1 < onsets.size else n
            markers[0, start:end] = value
    elif mode == "impulse":
        markers[0, onsets] = values  # later events win on collisions
    else:
        raise ValueError(f"marker mode must be 'hold' or 'impulse', got {mode!r}")

    return markers, sample_idx, kept, overwritten


# ================================================================
# 5. Section: Stream helpers
# ================================================================
def _first(value: Any) -> Any:
    # pyxdf gives numeric marker streams as numpy rows, string streams as lists
    if isinstance(value, np.ndarray):
        value = value.ravel()
        return value[0].item() if value.size else None
    if isinstance(value, (list, tuple)) and value:
        return value[0]
    if isinstance(value, np.generic):
        return value.item()
    return value


def _stream_name(stream: dict | None) -> str:
    if stream is None:
        return ""
    return str(_first(stream.get("info", {}).get("name")) or "")


def _stream_type(stream: dict) -> str:
    return str(_first(stream.get("info", {}).get("type")) or "").lower()


def _nominal_srate(stream: dict) -> float:
    srate = float(_first(stream.get("info", {}).get("nominal_srate")) or 0.0)
    if srate <= 0:
        raise ConversionError(
            f"Stream {_stream_name(stream)!r} has irregular sampling (nominal_srate=0); "
            "TrialData needs a fixed sfreq."
        )
    return srate


def _is_marker_stream(stream: dict) -> bool:
    info = stream.get("info", {})
    fmt = str(_first(info.get("channel_format")) or "").lower()
    srate = float(_first(info.get("nominal_srate")) or 0.0)
    return _stream_type(stream) == "markers" or (fmt == "string" and srate == 0)


def _pick_marker_stream(
    candidates: list[dict], wanted: str | None, index: int | None = None
) -> tuple[dict | None, dict]:
    """Choose the marker stream. Identical duplicates (same outlet recorded twice)
    are collapsed automatically; differing ones need an explicit choice."""
    if wanted is not None:
        candidates = [s for s in candidates if _stream_name(s) == wanted]
        if not candidates:
            raise ConversionError(f"No marker stream named {wanted!r}")
    if not candidates:
        return None, {"n_candidates": 0}

    described = [_describe_marker_stream(i, s) for i, s in enumerate(candidates)]

    if index is not None:
        if not 0 <= index < len(candidates):
            raise ConversionError(
                f"--marker-stream-index {index} out of range; candidates:\n"
                + "\n".join(f"  {d['summary']}" for d in described)
            )
        return candidates[index], {
            "n_candidates": len(candidates), "chosen_index": index,
            "how": "user-selected index", "candidates": described,
        }

    if len(candidates) == 1:
        return candidates[0], {"n_candidates": 1, "chosen_index": 0, "how": "only one"}

    if all(_same_events(candidates[0], other) for other in candidates[1:]):
        return candidates[0], {
            "n_candidates": len(candidates), "chosen_index": 0,
            "how": "identical duplicates collapsed (same values, timestamps within 1 ms)",
            "candidates": described,
        }

    raise ConversionError(
        f"{len(candidates)} marker streams with different content; pick one with "
        "--marker-stream NAME and/or --marker-stream-index N (0-based, order below):\n"
        + "\n".join(f"  {d['summary']}" for d in described)
    )


def _marker_values(stream: dict) -> list[str]:
    return [str(_first(v)).strip() for v in stream.get("time_series", [])]


def _same_events(a: dict, b: dict, tol_s: float = 1e-3) -> bool:
    ta = np.asarray(a.get("time_stamps", []), dtype=float)
    tb = np.asarray(b.get("time_stamps", []), dtype=float)
    if ta.shape != tb.shape or _marker_values(a) != _marker_values(b):
        return False
    return ta.size == 0 or float(np.max(np.abs(ta - tb))) <= tol_s


def _describe_marker_stream(i: int, stream: dict) -> dict:
    info = stream.get("info", {})
    ts = np.asarray(stream.get("time_stamps", []), dtype=float)
    values = _marker_values(stream)
    d = {
        "index": i,
        "name": _stream_name(stream),
        "n_events": int(ts.size),
        "first_timestamp": float(ts[0]) if ts.size else None,
        "last_timestamp": float(ts[-1]) if ts.size else None,
        "first_values": values[:5],
        "source_id": _first(info.get("source_id")),
        "hostname": _first(info.get("hostname")),
        "uid": _first(info.get("uid")),
        "xdf_stream_id": _jsonable(info.get("stream_id")),
    }
    span = f"{d['first_timestamp']:.3f}-{d['last_timestamp']:.3f}s" if ts.size else "empty"
    d["summary"] = (
        f"[{i}] '{d['name']}' {d['n_events']} events, {span}, host={d['hostname']}, "
        f"source_id={d['source_id']}, first values={d['first_values']}"
    )
    return d


def _channel_meta(stream: dict) -> list[dict]:
    """Per-channel metadata, or [] if it doesn't describe every data column."""
    meta = _raw_channel_meta(stream)
    try:
        n = np.asarray(stream["time_series"]).shape[1]
    except (IndexError, KeyError):
        return meta
    return meta if len(meta) == n else []


def _desc_mismatch(stream: dict) -> dict | None:
    meta = _raw_channel_meta(stream)
    n = np.asarray(stream["time_series"]).shape[1]
    if meta and len(meta) != n:
        return {
            "reason": f"header names {len(meta)} channels but data has {n}: names and "
                      f"types ignored, channels called {_stream_type(stream) or 'ch'}1..{n}",
            "original_channel_desc": meta,
        }
    return None


def _raw_channel_meta(stream: dict) -> list[dict]:
    try:
        desc = stream["info"]["desc"][0]
        channels = desc["channels"][0]["channel"]
    except (KeyError, IndexError, TypeError):
        return []
    return [
        {k: _first(v) for k, v in ch.items()} if isinstance(ch, dict) else {}
        for ch in channels
    ]


def _channel_labels(stream: dict, n_channels: int) -> list[str]:
    meta = _channel_meta(stream)
    if meta and len(meta) != n_channels:
        # The channel names can't be trusted to match the columns: use ch1..chN.
        meta = []
    labels = [str(m.get("label") or "") for m in meta] if meta else []
    prefix = _stream_type(stream) or "ch"
    return [
        labels[i] if i < len(labels) and labels[i] else f"{prefix}{i + 1}"
        for i in range(n_channels)
    ]


def _group_channels(
    stream: dict, options: ConversionOptions
) -> tuple[dict[Signal, list[int]], list[dict]]:
    n_channels = np.asarray(stream["time_series"]).shape[1]
    labels = _channel_labels(stream, n_channels)
    meta = _channel_meta(stream)
    stream_modality = options.channel_type_map.get(_stream_type(stream))

    groups: dict[Signal, list[int]] = {}
    excluded: list[dict] = []

    if options.channel_indices is not None:
        needed = max((i for idx in options.channel_indices.values() for i in idx), default=-1)
        if needed >= n_channels:
            # e.g. a small aux/accelerometer stream next to the main amp stream
            return {}, [{
                "reason": f"stream has {n_channels} channels, channel_indices needs {needed + 1}",
            }]
        if options.expected_channels is not None and n_channels != options.expected_channels:
            raise ConversionError(
                f"Stream {_stream_name(stream)!r} has {n_channels} columns, the channel layout "
                f"expects {options.expected_channels}: the EEG/EMG positions may not apply. "
                "Check this session's layout and pass --eeg-channels/--emg-channels explicitly."
            )
        assigned = {i for idx in options.channel_indices.values() for i in idx}
        trig = options.trigger_index
        if trig is not None and trig in assigned:
            raise ConversionError(f"trigger column {trig} is also listed as EEG/EMG")
        for mod, idx in options.channel_indices.items():
            if idx:
                groups[mod] = list(idx)
        excluded = [
            {"index": i, "label": labels[i],
             "reason": "trigger channel" if i == trig else "not in channel_indices"}
            for i in range(n_channels) if i not in assigned
        ]
        return groups, excluded

    if options.channel_map is not None:
        label_to_mod = {
            lab.lower(): mod for mod, labs in options.channel_map.items() for lab in labs
        }
        for i, lab in enumerate(labels):
            mod = label_to_mod.get(lab.lower())
            if mod is None:
                excluded.append({"index": i, "label": lab, "reason": "not in channel_map"})
            else:
                groups.setdefault(mod, []).append(i)
        present = {lab.lower() for lab in labels}
        missing = [lab for labs in options.channel_map.values() for lab in labs
                   if lab.lower() not in present]
        if missing:
            excluded.append({"reason": f"{len(missing)} channel_map label(s) not in stream: {missing}"})
        return groups, excluded

    for i, lab in enumerate(labels):
        ch_type = str(meta[i].get("type") or "").lower() if meta else ""
        mod = options.channel_type_map.get(ch_type) if ch_type else stream_modality
        if mod is None:
            excluded.append({"index": i, "label": lab, "type": ch_type or None})
        else:
            groups.setdefault(mod, []).append(i)
    return groups, excluded


def _marker_events(
    stream: dict | None, options: ConversionOptions
) -> tuple[NDArray, list[str], NDArray]:
    if stream is None:
        return np.empty(0), [], np.empty(0, dtype=np.int64)

    ts = np.asarray(stream.get("time_stamps", []), dtype=np.float64)
    raw = [str(_first(v)).strip() for v in stream.get("time_series", [])]

    codes, unknown = [], set()
    for value in raw:
        code = _parse_code(value, options.marker_code_map)
        if code is None:
            unknown.add(value)
            code = options.background_marker
        codes.append(code)
    if unknown:
        raise ConversionError(
            f"Non-numeric marker values {sorted(unknown)[:20]} in "
            f"{_stream_name(stream)!r}; provide a marker_code_map for them."
        )
    return ts, raw, np.asarray(codes, dtype=np.int64)


def _parse_code(value: str, code_map: dict[str, int] | None) -> int | None:
    if code_map and value in code_map:
        return int(code_map[value])
    try:
        return int(value)
    except ValueError:
        pass
    try:
        as_float = float(value)
    except ValueError:
        return None
    return int(as_float) if as_float.is_integer() else None


def _gap_report(ts: NDArray, sfreq: float) -> dict:
    if ts.size < 2:
        return {"n_gaps": 0}
    diffs = np.diff(ts)
    gap_idx = np.flatnonzero(diffs > 1.5 / sfreq)
    return {
        "n_gaps": int(gap_idx.size),
        "largest_gap_s": float(diffs.max()) if gap_idx.size else 0.0,
        "approx_missing_samples": int(np.round((diffs[gap_idx] * sfreq - 1).sum())),
        "first_gap_samples": [int(i) for i in gap_idx[:20]],
    }


def _strip_heavy(info: dict) -> dict:
    # Clock-sync segments can be long; they're reproducible from the archived .xdf.
    return {k: v for k, v in info.items() if k not in ("clock_segments",)}


def _maybe_float(value: Any) -> float | None:
    try:
        return float(_first(value))
    except (TypeError, ValueError):
        return None


def _slug(text: str) -> str:
    out = "".join(c if c.isalnum() else "-" for c in text).strip("-")
    return out or "stream"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return _jsonable(obj.tolist())
    if isinstance(obj, np.generic):
        return obj.item()
    if isinstance(obj, (Path, dt.date)):
        return str(obj)
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    return str(obj)


USAGE = """Run right after an acquisition session. Restructuring only: no filtering,
resampling, re-referencing or scaling. The .xdf is never modified.

Examples
--------
# one file (expects <date>/<subject>/<session>/<modality>/<file>.xdf)
python xdf_to_trialdata.py data/raw/2026-11-24/sub-03/ses-01/raw/run-01.xdf

# a whole session folder, write elsewhere
python xdf_to_trialdata.py data/raw/2026-11-24 --out-dir /tmp/check

# a file outside the archive layout
python xdf_to_trialdata.py ~/Desktop/test.xdf --directory-structure none --subject-id 3

# CHUV session (0-127 EEG, 134-141 EMG) / Biotech session
python xdf_to_trialdata.py run.xdf --preset chuv
python xdf_to_trialdata.py run.xdf --preset biotech

# any other layout, by 0-based index
python xdf_to_trialdata.py run.xdf --eeg-channels 0-63 --emg-channels 64-71

# Biotech-style stream with mislabelled channel types: pick channels by label
python xdf_to_trialdata.py run.xdf --channel-map biotech_map.json
#   biotech_map.json = {"eeg": ["FP1", "FPZ", ...], "emg": ["AUX7", ..., "AUX12"]}
"""



# ================================================================
# 5b. Section: Markers rebuilt from the PsychoPy event log
# ================================================================
# eeg_emg_v3 protocol: marker = phase*10000 + arm*1000 + base*100 + move,
# phases cue=1 prep=3 move=5 return=7 iti=9. The CSV logs every phase except ITI,
# which is pushed right after the return (or move, if no return) ends.
_LOG_INSTRUCTION_S = 1.5  # "perform the movement" screen shown before each prep


def _marker_stream_from_log(
    log_path: Path, signal_streams: list[dict], iti_mode: str = "auto", offset: float = 0.0,
    drift_ppm: float = 0.0,
) -> tuple[dict, dict]:
    import csv

    with log_path.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    needed = {"phase", "lsl_t_start", "lsl_t_end", "lsl_marker", "block", "rep"}
    if not rows or not needed <= set(rows[0]):
        raise ConversionError(f"{log_path.name}: expected columns {sorted(needed)}")

    starts = [float(r["lsl_t_start"]) for r in rows if r["lsl_t_start"] not in ("", None)]
    t_ref = min(starts) if starts else 0.0

    def to_recording(t: float) -> float:
        # recording time = log time + offset + drift * (log time - first log event)
        return t + offset + drift_ppm * 1e-6 * (t - t_ref)

    code_keys: dict[str, set[str]] = {}  # code -> movement keys seen in the log

    def remember(code: int, r: dict) -> None:
        key = (r.get("movement_key") or "").strip()
        if key and key.lower() != "none":
            code_keys.setdefault(str(code), set()).add(key)

    events = []  # (timestamp, code, source)
    for r in rows:
        if r["lsl_t_start"] in ("", None) or r["lsl_marker"] in ("", None):
            continue
        r["_t0"] = to_recording(float(r["lsl_t_start"]))
        r["_t1"] = to_recording(float(r["lsl_t_end"] or "nan"))
        r["_code"] = int(float(r["lsl_marker"]))
        events.append((r["_t0"], r["_code"], "log"))
        remember(r["_code"], r)
    rows = sorted((r for r in rows if "_t0" in r), key=lambda r: r["_t0"])

    # ITI: last logged phase of each rep, followed (within the block) by the next prep
    trial_rows = [r for r in rows if r["phase"] in ("prep", "move", "return")]
    last_of_rep: dict[tuple[str, str], dict] = {}
    for r in trial_rows:
        last_of_rep[(r["block"], r["rep"])] = r
    gaps = []
    for (block, rep), r in last_of_rep.items():
        nxt = next((x for x in trial_rows if x["block"] == block and x["phase"] == "prep"
                    and x["_t0"] > r["_t1"]), None)
        if nxt is not None:
            gaps.append(nxt["_t0"] - r["_t1"] - _LOG_INSTRUCTION_S)
    iti_est = float(np.median(gaps)) if gaps else None
    add_iti = iti_mode == "yes" or (iti_mode == "auto" and iti_est is not None and iti_est > 0.25)
    n_iti = 0
    if add_iti:
        for r in last_of_rep.values():
            phase = r["_code"] // 10000
            iti_code = r["_code"] - phase * 10000 + 90000
            events.append((r["_t1"], iti_code, "iti_rebuilt"))
            remember(iti_code, r)
            n_iti += 1

    events.sort(key=lambda e: e[0])
    ts = np.array([e[0] for e in events], dtype=float)

    # Clock check: the log must sit inside the recording, or the clocks differ
    spans = [(float(s["time_stamps"][0]), float(s["time_stamps"][-1]))
             for s in signal_streams if len(s.get("time_stamps", []))]
    if not spans:
        raise ConversionError("no signal samples to align the event log to")
    lo, hi = min(a for a, _ in spans), max(b for _, b in spans)
    inside = float(np.mean((ts >= lo) & (ts <= hi))) if ts.size else 0.0
    if inside < 0.9:
        raise ConversionError(
            f"{log_path.name}: only {inside:.0%} of logged events fall inside the recording "
            f"(log {ts.min():.1f}-{ts.max():.1f}s, signal {lo:.1f}-{hi:.1f}s in LSL time). "
            "The stimulus PC clock is probably not the recording clock: measure the "
            "offset with find_trigger_channel.py and pass --event-log-offset."
        )

    stream = {
        "info": {"name": [f"event_log:{log_path.name}"], "type": ["Markers"],
                 "nominal_srate": ["0"], "channel_format": ["int32"], "desc": [None]},
        "time_series": [[str(e[1])] for e in events],
        "time_stamps": ts,
    }
    note = {
        "how": "REBUILT from PsychoPy event log (XDF had no usable marker stream)",
        "event_log": log_path.name,
        "event_log_offset_s": offset,
        "event_log_drift_ppm": drift_ppm,
        "event_log_reference_time": t_ref,
        "alignment": ("log times shifted by event_log_offset_s (measured with "
                      "find_trigger_channel.py)" if offset else "same clock assumed"),
        "n_logged_events": len(events) - n_iti,
        "n_iti_rebuilt": n_iti,
        "iti_estimated_s": iti_est,
        "fraction_inside_recording": inside,
        "not_recoverable": "9999 test pings, 8888 start, 9801 skipped block, 8899 end",
        "code_to_movement_keys": {c: sorted(k) for c, k in code_keys.items()},
    }
    return stream, note


def _add_trigger_stats(stream: dict, excluded: list[dict]) -> None:
    """For excluded marker/trigger-typed channels, record what they contain."""
    data = None
    meta = _channel_meta(stream)
    for ex in excluded:
        i = ex.get("index")
        if i is None or i >= len(meta):
            continue
        ch_type = str(meta[i].get("type") or "").lower()
        if ch_type not in ("markers", "trigger", "trg", "stim"):
            continue
        if data is None:
            data = np.asarray(stream["time_series"])
        col = data[:, i]
        values = np.unique(col[col != 0])
        ex["type"] = ch_type
        ex["n_nonzero_samples"] = int(np.count_nonzero(col))
        ex["nonzero_values"] = [v.item() for v in values[:30]]



# ================================================================
# 5c. Section: Marker legend (code -> phase / arm / baseline / movement)
# ================================================================
# eeg_emg_v3 protocol (Nov 2026). Edit for older protocols if their encoding differs.
MARKER_SCHEME: dict[str, Any] = {
    "formula": "phase*10000 + arm*1000 + baseline*100 + movement",
    "phases": {1: "cue", 3: "prep", 5: "move", 7: "return", 9: "iti"},
    "arms": {1: "Left", 2: "Right"},
    "special": {
        0: "no event yet (before first marker)",
        9701: "rest, eyes open",
        9702: "rest, eyes closed",
        9703: "rest, eyes-open cue",
        9801: "block skipped (video not found)",
        8888: "start (LabRecorder screen)",
        8899: "experiment finished",
        9999: "test ping",
    },
}
_DEFAULT_BASELINE_NAMES = {
    1: "Palm up (hand open)", 2: "Palm side (hand open)", 3: "Palm down (hand open)",
    4: "Fist up (hand closed)", 5: "Fist side (hand closed)", 6: "Fist down (hand closed)",
}
_VIEW_SUFFIX = re.compile(r"\s*\((?:up|side|down)\)\s*$", re.I)


def _load_module(path: Path, name: str):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ConversionError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_movement_table(movements_file: Path | None, baselines_file: Path | None) -> dict | None:
    """Read a MOVEMENTS_shared_*.py (any version) into {version, file, baseline_names, by_code}."""
    if movements_file is None:
        return None
    mod = _load_module(Path(movements_file), "movements_table")
    movements: dict = getattr(mod, "MOVEMENTS")
    version = str(getattr(mod, "MOVEMENTS_VERSION", Path(movements_file).stem))

    names = dict(_DEFAULT_BASELINE_NAMES)
    if baselines_file is not None:
        names = {int(k): v for k, v in getattr(_load_module(Path(baselines_file), "baselines_table"),
                                               "BASELINE_NAMES").items()}

    by_code: dict[tuple[int, int], list[dict]] = {}
    for key, v in movements.items():
        # fall2026 computes baseline_code; older versions: the key's 1_/2_/3_ prefix
        base = v.get("baseline_code")
        if base is None and key[:1].isdigit():
            base = int(key[0])
        entry = {
            "movement_key": key,
            "movement": _VIEW_SUFFIX.sub("", str(v.get("label", key))),
            "label": v.get("label"),
            "file": v.get("file"),
        }
        by_code.setdefault((int(v["code"]), int(base) if base is not None else -1), []).append(entry)
    return {"version": version, "file": Path(movements_file).name,
            "baseline_names": names, "by_code": by_code, "raw": movements}


def decode_marker(code: int, table: dict | None, log_keys: list[str] | None = None) -> dict:
    code = int(code)
    if code in MARKER_SCHEME["special"]:
        return {"phase": MARKER_SCHEME["special"][code]}
    phase_d, arm_d, base_d, move = code // 10000, (code // 1000) % 10, (code // 100) % 10, code % 100
    out: dict[str, Any] = {
        "phase": MARKER_SCHEME["phases"].get(phase_d, f"unknown phase digit {phase_d}"),
        "arm": MARKER_SCHEME["arms"].get(arm_d, f"unknown arm digit {arm_d}"),
        "baseline_code": base_d,
        "movement_code": move,
    }
    if table:
        out["baseline"] = table["baseline_names"].get(base_d, f"baseline {base_d}")
    else:
        out["baseline"] = _DEFAULT_BASELINE_NAMES.get(base_d, f"baseline {base_d}")

    if log_keys:  # exact: the event log says which movement was shown
        out["movement_key"] = log_keys[0] if len(log_keys) == 1 else log_keys
        out["source"] = "event log"
        if table and all(k in table["raw"] for k in log_keys):
            labels = sorted({_VIEW_SUFFIX.sub("", table["raw"][k].get("label", k)) for k in log_keys})
            out["movement"] = labels[0] if len(labels) == 1 else " / ".join(labels)
        else:
            out["movement"] = out["movement_key"]
        if len(log_keys) > 1:
            out["ambiguous"] = True
        return out

    if table:  # from the code + baseline in the movements table
        hits = table["by_code"].get((move, base_d), [])
        if not hits:
            out["movement"] = None
            out["note"] = f"code {move} with baseline {base_d} not in MOVEMENTS {table['version']}"
        elif len(hits) == 1:
            out.update(movement=hits[0]["movement"], movement_key=hits[0]["movement_key"],
                       source=f"MOVEMENTS {table['version']}")
        else:
            out.update(movement=" / ".join(h["movement"] for h in hits),
                       movement_key=[h["movement_key"] for h in hits],
                       ambiguous=True, source=f"MOVEMENTS {table['version']}")
    return out

# ================================================================
# 6. Section: CLI
# ================================================================
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Convert raw .xdf files into TrialData .npz files.", epilog=USAGE, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("inputs", nargs="+", type=Path, help=".xdf files or folders (searched recursively)")
    p.add_argument("--out-dir", type=Path, default=None,
                   help="write here instead of next to each .xdf (keeps nothing of the layout)")
    p.add_argument("--overwrite", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="convert and report, write nothing")

    m = p.add_argument_group("markers")
    m.add_argument("--marker-stream", default=None, help="marker stream name if there are several")
    m.add_argument("--marker-stream-index", type=int, default=None,
                   help="0-based choice among marker streams (after --marker-stream filtering); "
                        "only needed when duplicates differ")
    m.add_argument("--marker-mode", choices=["hold", "impulse"], default="hold",
                   help="hold: code persists until next marker (SignalUnwarpStep); impulse: one sample")
    m.add_argument("--background-marker", type=int, default=0)
    m.add_argument("--event-log", type=Path, default=None,
                   help="PsychoPy stim_log_*.csv: rebuild markers from it when the XDF "
                        "has no (non-empty) marker stream")
    m.add_argument("--event-log-offset", type=float, default=0.0,
                   help="seconds to add to the log times (from find_trigger_channel.py)")
    m.add_argument("--event-log-drift-ppm", type=float, default=0.0,
                   help="clock drift from find_trigger_channel.py (applied from the first log event)")
    m.add_argument("--event-log-iti", choices=["auto", "yes", "no"], default="auto",
                   help="rebuild ITI markers (not in the log) at the end of each rep")
    m.add_argument("--marker-code-map", type=Path, default=None,
                   help='JSON {"marker string": int} for non-numeric markers')

    lg = p.add_argument_group("marker legend (names stored in the header; markers stay numeric)")
    lg.add_argument("--movements", type=Path, default=None,
                    help="MOVEMENTS_shared_*.py of the protocol version used in the session")
    lg.add_argument("--baselines", type=Path, default=None, help="baselines.py (BASELINE_NAMES)")

    c = p.add_argument_group("channels (priority: indices > --channel-map > XDF channel types)")
    c.add_argument("--preset", choices=sorted(PRESETS), default=None,
                   help="lab channel layout, see PRESETS at the top of this file")
    c.add_argument("--eeg-channels", default=None,
                   help="0-based indices, e.g. '0-127' (overrides the preset)")
    c.add_argument("--emg-channels", default=None,
                   help="0-based indices, e.g. '134-141' (overrides the preset)")
    c.add_argument("--trigger-channel", type=int, default=None,
                   help="0-based column of the hardware trigger (recorded in the montage, never exported)")
    c.add_argument("--channel-map", type=Path, default=None,
                   help='JSON {"eeg": [labels], "emg": [labels]}; overrides channel types')
    c.add_argument("--aux-is-not-emg", action="store_true",
                   help="do not treat AUX-typed channels as EMG")
    c.add_argument("--signal-stream", action="append", default=None,
                   help="only convert this signal stream (repeatable)")

    md = p.add_argument_group("metadata")
    md.add_argument("--directory-structure", default="bids_local",
                    help="'bids_local' (archive layout) or anything else to skip layout parsing")
    md.add_argument("--subject-id", type=int, default=None)
    md.add_argument("--protocol-version", type=int, default=0)

    t = p.add_argument_group("pyxdf timestamp handling (never touches sample values)")
    t.add_argument("--no-clock-sync", action="store_true")
    t.add_argument("--no-dejitter", action="store_true")
    return p.parse_args(argv)


def build_options(args: argparse.Namespace) -> ConversionOptions:
    opts = ConversionOptions(
        marker_stream=args.marker_stream,
        marker_stream_index=args.marker_stream_index,
        marker_mode=args.marker_mode,
        background_marker=args.background_marker,
        marker_code_map=_read_json(args.marker_code_map),
        event_log=args.event_log,
        event_log_iti=args.event_log_iti,
        event_log_offset=args.event_log_offset,
        event_log_drift_ppm=args.event_log_drift_ppm,
        movements_file=args.movements,
        baselines_file=args.baselines,
        channel_map=_read_json(args.channel_map),
        signal_streams=args.signal_stream,
        directory_structure=args.directory_structure,
        subject_id=args.subject_id,
        protocol_version=args.protocol_version,
        synchronize_clocks=not args.no_clock_sync,
        dejitter_timestamps=not args.no_dejitter,
    )
    if args.preset:
        for key, value in PRESETS[args.preset].items():
            setattr(opts, key, copy.deepcopy(value))
    if args.trigger_channel is not None:
        opts.trigger_index = args.trigger_channel
    if args.channel_map:  # an explicit file beats the preset
        opts.channel_map = _read_json(args.channel_map)
        opts.channel_indices = None
    if args.eeg_channels or args.emg_channels:
        # only the modality given on the command line replaces the preset's
        opts.channel_map = None
        opts.channel_indices = dict(opts.channel_indices or {})
        opts.expected_channels = None  # explicit ranges: the user has checked the layout
        opts.montage_source = ("command-line ranges"
                               + (f" on top of preset {args.preset!r}" if args.preset else ""))
        if args.eeg_channels:
            opts.channel_indices["eeg"] = parse_index_ranges(args.eeg_channels)
        if args.emg_channels:
            opts.channel_indices["emg"] = parse_index_ranges(args.emg_channels)
    if args.aux_is_not_emg:
        opts.channel_type_map.pop("aux", None)
    return opts


# ================================================================
# 7. Section: MAIN
# ================================================================
def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    options = build_options(args)
    if options.channel_indices is None and options.channel_map is None:
        print("⚠ No --preset / --eeg-channels / --emg-channels / --channel-map given: "
              "channels are split by the XDF type labels. If the whole stream is typed "
              "EEG (e.g. CHUV), the EMG channels will end up in the EEG file.")
    files = _collect(args.inputs)
    if not files:
        print("No .xdf files found.", file=sys.stderr)
        return 2

    failures = 0
    for xdf in files:
        print(f"\n▶ {xdf}")
        try:
            trials = xdf_to_trials(xdf, options)
            for trial in trials:
                _report(trial)
                if args.dry_run:
                    continue
                out_dir = args.out_dir or xdf.parent
                out = save_trial(trial, out_dir / f"{trial.file_name}.npz", args.overwrite)
                if not trials_equal(trial, load_trial(out)):  # round-trip check
                    raise ConversionError(f"round-trip mismatch for {out}")
                print(f"    ✔ wrote {out}")
        except (ConversionError, FileExistsError, ValueError, OSError) as err:
            failures += 1
            print(f"    ✘ {err}", file=sys.stderr)

    print(f"\n{len(files) - failures}/{len(files)} file(s) converted.")
    return 1 if failures else 0


# ──────────────────────────────────────────────────────
# 7.1 Subsection: Helpers
# ──────────────────────────────────────────────────────
def _collect(inputs: list[Path]) -> list[Path]:
    files: list[Path] = []
    for item in inputs:
        if item.is_dir():
            files.extend(sorted(item.rglob("*.xdf")))
        elif item.suffix.lower() == ".xdf":
            files.append(item)
        else:
            print(f"skipping {item} (not .xdf)", file=sys.stderr)
    return files


def _read_json(path: Path | None) -> dict | None:
    if path is None:
        return None
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def _ranges(idx: list[int]) -> str:
    out, start = [], None
    for k, i in enumerate(idx):
        if start is None:
            start = i
        if k + 1 == len(idx) or idx[k + 1] != i + 1:
            out.append(f"{start}" if start == i else f"{start}-{i}")
            start = None
    return ",".join(out)


def _summarise_skip(s: dict) -> str:
    if "reason" in s:
        return "⚠ " + s["reason"] if "original_channel_desc" in s else s["reason"]
    chans = s.get("excluded_channels", [])
    with_index = [c["index"] for c in chans if "index" in c]
    parts = [f"{len(with_index)} channel(s) not used: [{_ranges(with_index)}]"] if with_index else []
    parts += [c["reason"] for c in chans if "index" not in c and "reason" in c]
    parts += [f"channel [{c['index']}] '{c['label']}' ({c['type']}): "
              f"{c['n_nonzero_samples']} non-zero samples, values {c['nonzero_values'][:10]}"
              for c in chans if "n_nonzero_samples" in c]
    return "; ".join(parts)


def _report(trial) -> None:
    conv = trial.file_header["conversion"]
    sig, mk = conv["signal"], conv["markers"]
    n_ch, n_t = trial.signal_ch.shape
    print(
        f"  {trial.signal_type.upper():3s} {trial.file_name}: {n_ch} ch × {n_t} samples "
        f"@ {trial.sfreq:g} Hz ({n_t / trial.sfreq:.1f} s, {sig['dtype']}), "
        f"stream '{sig['stream_name']}'"
    )
    idx = sig["channel_indices_in_stream"]
    names = trial.channel_names
    print(f"      channels: [{idx[0]}] {names[0]} … [{idx[-1]}] {names[-1]}"
          + ("" if idx == list(range(idx[0], idx[-1] + 1)) else " (non-contiguous)"))
    sel = mk.get("selection", {})
    if sel.get("empty_marker_streams_ignored"):
        print(f"      ⚠ empty marker stream(s) ignored: {sel['empty_marker_streams_ignored']}")
    if sel.get("event_log") and "how" in sel and "REBUILT" in sel["how"]:
        iti = sel["iti_estimated_s"]
        if sel.get("event_log_offset_s"):
            print(f"      log shifted by {sel['event_log_offset_s']:+.4f} s, "
                  f"drift {sel.get('event_log_drift_ppm', 0):+.2f} ppm")
        print(f"      markers REBUILT from {sel['event_log']}: {sel['n_logged_events']} logged + "
              f"{sel['n_iti_rebuilt']} ITI (ITI ≈ {iti:.2f}s)" if iti is not None else
              f"      markers REBUILT from {sel['event_log']}: {sel['n_logged_events']} logged")
    elif sel.get("event_log"):
        print(f"      note: --event-log {sel['event_log']}")
    if sel.get("n_candidates", 0) > 1:
        print(f"      markers: {sel['n_candidates']} candidate streams -> used [{sel['chosen_index']}] "
              f"({sel['how']})")
    print(
        f"      markers: {mk['n_events']} events from '{mk['stream_name']}', "
        f"{mk['n_outside_signal']} outside signal, "
        f"{mk['n_overwritten_same_sample']} on a shared sample"
    )
    legend = trial.file_header.get("marker_legend", {})
    named = [(c, v) for c, v in legend.items() if v.get("movement")]
    amb = [c for c, v in legend.items() if v.get("ambiguous")]
    print(f"      legend: {len(legend)} codes, {len(named)} with a movement name"
          + (f", {len(amb)} ambiguous {amb}" if amb else ""))
    if sig["gaps"]["n_gaps"]:
        print(f"      ⚠ {sig['gaps']['n_gaps']} timestamp gap(s), "
              f"~{sig['gaps']['approx_missing_samples']} samples missing")
    if mk["n_events"] == 0:
        print("      ⚠ no marker events: markers are all background")
    for s in conv["skipped"]:
        print(f"      note: stream '{s['stream']}': {_summarise_skip(s)}")


if __name__ == "__main__":
    sys.exit(main())