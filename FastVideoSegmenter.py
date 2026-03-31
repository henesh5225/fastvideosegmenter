# FastVideoSegmenter.py
# Requirements: Python 3.9+, ffmpeg & ffprobe in PATH
# pip install customtkinter

"""
FastVideoSegmenter — A fast, reliable, modern desktop tool for splitting
video files into equal-length segments using ffmpeg stream copy or
precise re-encoding.

Architecture:
  - CustomTkinter for dark-mode, modern GUI
  - Background threading for ffmpeg operations (GUI stays 100% responsive)
  - queue.Queue for thread-safe progress reporting
  - JSON config file for persistent user preferences
  - Full input validation and graceful error handling
"""

import contextlib
import concurrent.futures
import json
import logging
import os
import platform
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
import tkinter.filedialog as filedialog
import tkinter.messagebox as messagebox
from math import ceil
from pathlib import Path
from typing import Optional

# ── Third-party ──────────────────────────────────────────────────────────────
try:
    import customtkinter as ctk
except ImportError:
    print(
        "customtkinter is required.\n"
        "Install it with:  pip install customtkinter\n"
        "Then re-run this script."
    )
    sys.exit(1)

# ── Constants ─────────────────────────────────────────────────────────────────
APP_NAME = "Fast Video Segmenter"
APP_VERSION = "1.0.0"
CONFIG_PATH = Path.home() / ".fastvideosegmenter.json"

SUPPORTED_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm"}

DEFAULT_SEGMENT_DURATION = 15   # seconds
MIN_SEGMENT_DURATION = 1
MAX_SEGMENT_DURATION = 300
DEFAULT_PREFIX = "segment"

# Parallel worker limits
DEFAULT_WORKERS = 4          # stream-copy default
MAX_WORKERS = 16
MIN_WORKERS = 1
REENCODE_MAX_WORKERS = 2     # cap for re-encode to avoid CPU thrashing

# Colour tokens (dark theme)
CLR_BG = "#0f0f0f"           # deepest background
CLR_SURFACE = "#1a1a1a"      # card / panel background
CLR_SURFACE2 = "#242424"     # slightly elevated surface
CLR_BORDER = "#2e2e2e"       # subtle border
CLR_ACCENT = "#22c55e"       # primary green
CLR_ACCENT_HOVER = "#16a34a"
CLR_ACCENT_DISABLED = "#166534"
CLR_DANGER = "#ef4444"
CLR_WARNING = "#f59e0b"
CLR_TEXT = "#f1f5f9"
CLR_TEXT_DIM = "#64748b"
CLR_TEXT_MUTED = "#334155"

FONT_FAMILY = "SF Pro Display" if platform.system() == "Darwin" else (
    "Segoe UI" if platform.system() == "Windows" else "Ubuntu"
)

FFMPEG_INSTALL_INSTRUCTIONS = """ffmpeg is not installed or not found in PATH.

▸ macOS (Homebrew):
    brew install ffmpeg

▸ Windows (winget):
    winget install Gyan.FFmpeg
  — or download from https://ffmpeg.org/download.html
    and add the bin/ folder to your PATH.

▸ Linux (apt):
    sudo apt update && sudo apt install ffmpeg

After installing, restart this application."""

# ── Logging setup ─────────────────────────────────────────────────────────────
logger = logging.getLogger("FastVideoSegmenter")
logger.setLevel(logging.DEBUG)
_log_fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s",
                              datefmt="%H:%M:%S")


# ─────────────────────────────────────────────────────────────────────────────
# Config persistence
# ─────────────────────────────────────────────────────────────────────────────

class Config:
    """Lightweight JSON-backed configuration store."""

    _DEFAULTS: dict = {
        "last_video_dir": "",
        "last_output_dir": "",
        "segment_duration": DEFAULT_SEGMENT_DURATION,
        "prefix": DEFAULT_PREFIX,
        "precise_cuts": True,
        "workers": DEFAULT_WORKERS,
        "show_log": False,
    }

    def __init__(self, path: Path = CONFIG_PATH) -> None:
        self._path = path
        self._data: dict = dict(self._DEFAULTS)
        self._load()

    def _load(self) -> None:
        if self._path.exists():
            with contextlib.suppress(Exception):
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                for k, default in self._DEFAULTS.items():
                    self._data[k] = raw.get(k, default)

    def save(self) -> None:
        with contextlib.suppress(Exception):
            self._path.write_text(
                json.dumps(self._data, indent=2), encoding="utf-8"
            )

    def __getitem__(self, key: str):
        return self._data[key]

    def __setitem__(self, key: str, value) -> None:
        self._data[key] = value


# ─────────────────────────────────────────────────────────────────────────────
# FFmpeg helpers (blocking — call from worker thread only)
# ─────────────────────────────────────────────────────────────────────────────

def check_ffmpeg() -> bool:
    """Return True if both ffmpeg and ffprobe are on PATH."""
    for cmd in ("ffmpeg", "ffprobe"):
        try:
            subprocess.run(
                [cmd, "-version"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
            )
        except (FileNotFoundError, subprocess.CalledProcessError):
            return False
    return True


def get_video_duration(video_path: str) -> float:
    """
    Use ffprobe to extract video duration in seconds (float).
    Raises ValueError if duration cannot be determined.
    """
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        video_path,
    ]
    logger.debug("ffprobe cmd: %s", " ".join(cmd))
    result = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    raw = result.stdout.strip()
    if not raw:
        raise ValueError(
            f"ffprobe returned no duration.\nstderr: {result.stderr.strip()}"
        )
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"Cannot parse duration '{raw}'.") from exc


def has_audio_stream(video_path: str) -> bool:
    """
    Return True if the file contains at least one audio stream.
    Uses ffprobe — safe to call from the worker thread.
    """
    cmd = [
        "ffprobe",
        "-v", "error",
        "-select_streams", "a:0",          # first audio stream only
        "-show_entries", "stream=codec_type",
        "-of", "default=noprint_wrappers=1:nokey=1",
        video_path,
    ]
    logger.debug("ffprobe audio-check cmd: %s", " ".join(cmd))
    result = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return result.stdout.strip() == "audio"


def build_ffmpeg_cmd(
    input_path: str,
    output_path: str,
    start_sec: float,
    duration_sec: float,
    precise: bool,
    has_audio: bool = True,
) -> list[str]:
    """
    Build the ffmpeg command list for a single segment.

    has_audio=False → audio flags are omitted entirely so ffmpeg never
    tries to map or encode a non-existent audio stream.

    Fast-precise mode (default, precise=True):
        -ss BEFORE -i  → fast demuxer seek to nearest keyframe.
        -c copy         → stream copy (no re-encode, lossless, very fast).
        -avoid_negative_ts make_zero → resets all timestamps to start at 0,
        which is what makes the output file play correctly as a standalone
        clip. Do NOT use -copyts here — that would preserve the original
        wall-clock timestamps (e.g. 00:45:00) which breaks most players.

    Re-encode mode (precise=False):
        -ss AFTER -i   → decoder-level seek, frame-accurate input position.
        Re-encodes with libx264 ultrafast + aac.
        5-30× slower but produces clean keyframes at every cut point,
        useful when segments will be further edited or re-encoded downstream.
    """
    if precise:
        # ── Fast-precise: keyframe seek + stream copy ─────────────────────
        cmd = [
            "ffmpeg",
            "-ss", f"{start_sec:.6f}",
            "-i", input_path,
            "-t", f"{duration_sec:.6f}",
            "-c", "copy",
            "-avoid_negative_ts", "make_zero",
            "-map", "0:v",
        ]
        if has_audio:
            cmd += ["-map", "0:a"]
        else:
            cmd += ["-an"]
        cmd += ["-y", output_path]
    else:
        # ── Re-encode: frame-accurate seek + full transcode ───────────────
        cmd = [
            "ffmpeg",
            "-i", input_path,
            "-ss", f"{start_sec:.6f}",
            "-t", f"{duration_sec:.6f}",
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-crf", "23",
        ]
        if has_audio:
            cmd += ["-c:a", "aac", "-b:a", "128k"]
        else:
            cmd += ["-an"]
        cmd += [
            "-avoid_negative_ts", "make_zero",
            "-map", "0:v",
        ]
        if has_audio:
            cmd += ["-map", "0:a"]
        cmd += ["-y", output_path]
    return cmd


# ─────────────────────────────────────────────────────────────────────────────
# Worker — runs entirely in a background thread
# ─────────────────────────────────────────────────────────────────────────────

class SplitWorker(threading.Thread):
    """
    Performs the full split operation in a dedicated daemon thread.
    Segments are dispatched in parallel using a ThreadPoolExecutor —
    each worker slot runs one ffmpeg subprocess concurrently.

    All status updates are pushed through self.progress_queue so the GUI
    can safely consume them via after()-polling.

    Queue message format — (msg_type: str, payload):
        ("status",   str)              → update status label
        ("progress", (current, total)) → update progress bar
        ("log",      str)              → append to log box
        ("done",     int)              → success; n segments created
        ("error",    str)              → something went wrong
        ("cancelled", None)            → user cancelled
    """

    def __init__(
        self,
        input_path: str,
        output_dir: str,
        segment_duration: int,
        prefix: str,
        precise: bool,
        max_workers: int,
        progress_queue: queue.Queue,
    ) -> None:
        super().__init__(daemon=True)
        self.input_path = input_path
        self.output_dir = output_dir
        self.segment_duration = segment_duration
        self.prefix = prefix
        self.precise = precise
        self.max_workers = max_workers
        self.q = progress_queue
        self._cancel_event = threading.Event()
        # Track all live ffmpeg processes for cancellation
        self._procs: dict[int, subprocess.Popen] = {}   # idx → proc
        self._procs_lock = threading.Lock()
        # Atomic completed-segment counter (incremented from worker threads)
        self._completed = 0
        self._completed_lock = threading.Lock()

    def cancel(self) -> None:
        """Signal cancellation and kill every running ffmpeg process."""
        self._cancel_event.set()
        with self._procs_lock:
            for proc in self._procs.values():
                with contextlib.suppress(Exception):
                    if proc.poll() is None:
                        proc.kill()

    # ── helpers ──────────────────────────────────────────────────────────────

    def _put(self, msg_type: str, payload) -> None:
        self.q.put_nowait((msg_type, payload))

    def _status(self, text: str) -> None:
        self._put("status", text)

    def _log(self, text: str) -> None:
        logger.debug(text)
        self._put("log", text)

    # ── main ─────────────────────────────────────────────────────────────────

    def run(self) -> None:
        try:
            self._do_split()
        except Exception as exc:  # noqa: BLE001
            logger.exception("Unexpected error in worker")
            self._put("error", str(exc))

    def _do_split(self) -> None:
        # ── 1. Get duration ───────────────────────────────────────────────
        self._status("Extracting duration…")
        self._log(f"Input: {self.input_path}")

        try:
            total_duration = get_video_duration(self.input_path)
        except ValueError as exc:
            self._put("error", str(exc))
            return

        self._log(f"Duration: {total_duration:.3f}s")

        if total_duration <= 0:
            self._put("error", "Video has zero or invalid duration.")
            return

        if total_duration < self.segment_duration:
            self._put(
                "error",
                f"Video is shorter ({total_duration:.1f}s) than the requested "
                f"segment length ({self.segment_duration}s)."
            )
            return

        # ── 2. Detect audio ───────────────────────────────────────────────
        self._status("Checking streams…")
        audio = has_audio_stream(self.input_path)
        self._log(f"Audio stream present: {audio}")

        # ── 3. Compute segments ───────────────────────────────────────────
        n_segments = ceil(total_duration / self.segment_duration)
        pad_width = 4 if n_segments >= 1000 else 3
        self._log(f"Segments to create: {n_segments}")

        # ── 4. Clamp workers ──────────────────────────────────────────────
        # Never spin up more workers than there are segments.
        # Re-encode mode is CPU-bound: cap at REENCODE_MAX_WORKERS.
        effective_workers = min(self.max_workers, n_segments)
        if not self.precise:
            effective_workers = min(effective_workers, REENCODE_MAX_WORKERS)
        self._log(
            f"Parallel workers: {effective_workers}  "
            f"(mode: {'stream-copy' if self.precise else 're-encode'})"
        )

        # ── 5. Output folder ──────────────────────────────────────────────
        out_dir = Path(self.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        # ── 6. Build segment job list ─────────────────────────────────────
        mode_label = "stream copy (fast-precise)" if self.precise else "re-encode"
        self._log(f"Mode: {mode_label}")
        self._put("progress", (0, n_segments))
        self._status(f"Splitting {n_segments} segments × {effective_workers} workers…")

        jobs: list[tuple[int, float, float, str]] = []
        for idx in range(n_segments):
            start = idx * self.segment_duration
            seg_dur = min(self.segment_duration, total_duration - start)
            output_name = f"{self.prefix}_{str(idx + 1).zfill(pad_width)}.mp4"
            output_path = str(out_dir / output_name)
            jobs.append((idx, start, seg_dur, output_path))

        # ── 7. Parallel execution ─────────────────────────────────────────
        error_occurred: list[str] = []   # written by worker threads

        def run_segment(job: tuple[int, float, float, str]) -> None:
            """Run a single ffmpeg segment. Called from the thread pool."""
            idx, start, seg_dur, output_path = job

            if self._cancel_event.is_set():
                return

            cmd = build_ffmpeg_cmd(
                self.input_path,
                output_path,
                start,
                seg_dur,
                self.precise,
                has_audio=audio,
            )
            self._log("$ " + " ".join(cmd))

            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                with self._procs_lock:
                    self._procs[idx] = proc

                _, stderr_output = proc.communicate()

                with self._procs_lock:
                    self._procs.pop(idx, None)

                if self._cancel_event.is_set():
                    return

                if proc.returncode != 0:
                    err = (stderr_output or "").strip().splitlines()
                    brief = "\n".join(err[-5:]) if err else "Unknown error"
                    error_occurred.append(
                        f"ffmpeg failed on segment {idx + 1}:\n{brief}"
                    )
                    self._cancel_event.set()   # abort remaining jobs
                    return

                if stderr_output:
                    for line in reversed(stderr_output.splitlines()):
                        line = line.strip()
                        if line:
                            self._log(f"  [{idx + 1}] ↳ {line}")
                            break

            except FileNotFoundError:
                error_occurred.append("ffmpeg executable not found. Is it in PATH?")
                self._cancel_event.set()
                return

            # Update shared completed counter and push progress to GUI
            with self._completed_lock:
                self._completed += 1
                done_so_far = self._completed

            self._put("progress", (done_so_far, n_segments))
            self._status(
                f"Splitting… {done_so_far}/{n_segments} done  "
                f"({effective_workers} parallel)"
            )

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=effective_workers,
            thread_name_prefix="ffmpeg_seg",
        ) as pool:
            futures = [pool.submit(run_segment, job) for job in jobs]
            # Wait for all — cancel_event will short-circuit individual jobs
            concurrent.futures.wait(futures)

        # ── 8. Result ─────────────────────────────────────────────────────
        if self._cancel_event.is_set() and not error_occurred:
            self._put("cancelled", None)
            return

        if error_occurred:
            self._put("error", error_occurred[0])
            return

        self._put("progress", (n_segments, n_segments))
        self._put("done", n_segments)


# ─────────────────────────────────────────────────────────────────────────────
# Drag-and-drop shim (best-effort; no hard dependency on tkdnd)
# ─────────────────────────────────────────────────────────────────────────────

def _try_enable_dnd(widget, callback):
    """
    Attempt to enable drag-and-drop using tkinterdnd2 (optional dep).
    Falls back silently — the file-chooser button always works.
    """
    try:
        from tkinterdnd2 import DND_FILES  # type: ignore[import]
        widget.drop_target_register(DND_FILES)
        widget.dnd_bind("<<Drop>>", lambda e: callback(_clean_dnd_path(e.data)))
        return True
    except Exception:  # noqa: BLE001
        return False


def _clean_dnd_path(raw: str) -> str:
    """Normalise the path string returned by tkdnd (handles braces, etc.)."""
    raw = raw.strip()
    if raw.startswith("{") and raw.endswith("}"):
        raw = raw[1:-1]
    return raw


# ─────────────────────────────────────────────────────────────────────────────
# Utility: format duration nicely
# ─────────────────────────────────────────────────────────────────────────────

def format_duration(seconds: float) -> str:
    """Return a human-readable duration string, e.g. '1h 23m 45s'."""
    s = int(seconds)
    h, remainder = divmod(s, 3600)
    m, sec = divmod(remainder, 60)
    if h:
        return f"{h}h {m:02d}m {sec:02d}s"
    if m:
        return f"{m}m {sec:02d}s"
    return f"{sec}s"


# ─────────────────────────────────────────────────────────────────────────────
# Main Application Window
# ─────────────────────────────────────────────────────────────────────────────

class FastVideoSegmenterApp(ctk.CTk):
    """
    Main application window.

    Layout (top→bottom):
        ┌─────────────────────────────────────┐
        │  Title bar                          │
        ├─────────────────────────────────────┤
        │  Drop zone / video selector         │
        │  Output folder selector             │
        │  Segment settings (duration, prefix)│
        │  Precise cuts checkbox              │
        ├─────────────────────────────────────┤
        │  [Split Video]  [Cancel]            │
        │  Progress bar + status              │
        │  Done summary + [Open Folder]       │
        ├─────────────────────────────────────┤
        │  [Toggle Log]                       │
        │  Log text box (collapsible)         │
        └─────────────────────────────────────┘
    """

    def __init__(self) -> None:
        super().__init__()

        # ── State ─────────────────────────────────────────────────────────
        self._config = Config()
        self._video_path: str = ""
        self._video_duration: float = 0.0
        self._output_dir: str = self._config["last_output_dir"]
        self._worker: Optional[SplitWorker] = None
        self._progress_queue: queue.Queue = queue.Queue()
        self._is_running: bool = False
        self._log_visible: bool = bool(self._config["show_log"])

        # Tkinter variables
        self._var_segment_dur = tk.StringVar(
            value=str(self._config["segment_duration"])
        )
        self._var_prefix = tk.StringVar(value=self._config["prefix"])
        self._var_precise = tk.BooleanVar(value=self._config["precise_cuts"])
        self._var_workers = tk.StringVar(value=str(self._config["workers"]))
        self._var_status = tk.StringVar(value="Select a video to get started.")

        # ── CTk appearance ────────────────────────────────────────────────
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("green")

        # ── Window ────────────────────────────────────────────────────────
        self.title(APP_NAME)
        self.resizable(True, True)
        self.minsize(600, 680)
        self._configure_window_size()

        # ── In-memory log handler → also feeds the log text widget ───────
        self._log_records: list[str] = []
        self._gui_log_handler = _GuiLogHandler(self._log_records)
        self._gui_log_handler.setFormatter(_log_fmt)
        logger.addHandler(self._gui_log_handler)

        # ── Build UI ──────────────────────────────────────────────────────
        self._build_ui()

        # ── Keyboard shortcut: Enter → split ──────────────────────────────
        self.bind("<Return>", lambda _e: self._on_split_click())

        # ── Start polling queue ───────────────────────────────────────────
        self._poll_queue()

        # ── Restore last output dir label ─────────────────────────────────
        if self._output_dir:
            self._lbl_output_path.configure(text=self._output_dir)

        # ── Check ffmpeg at startup ───────────────────────────────────────
        self.after(200, self._check_ffmpeg_startup)

    # ── Window helpers ────────────────────────────────────────────────────────

    def _configure_window_size(self) -> None:
        """Centre window on screen at a sensible size."""
        w, h = 660, 760
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        x = (sw - w) // 2
        y = (sh - h) // 2
        self.geometry(f"{w}x{h}+{x}+{y}")

    # ── UI construction ───────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        """Assemble all widgets."""
        self.configure(fg_color=CLR_BG)
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=0)
        self.grid_rowconfigure(1, weight=1)  # log area expands

        # ── Main scroll-free content frame ────────────────────────────────
        main = ctk.CTkFrame(self, fg_color="transparent")
        main.grid(row=0, column=0, sticky="ew", padx=24, pady=(20, 0))
        main.grid_columnconfigure(0, weight=1)

        row = 0

        # ── App header ────────────────────────────────────────────────────
        hdr = ctk.CTkFrame(main, fg_color="transparent")
        hdr.grid(row=row, column=0, sticky="ew", pady=(0, 18))
        hdr.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            hdr,
            text=APP_NAME,
            font=ctk.CTkFont(family=FONT_FAMILY, size=22, weight="bold"),
            text_color=CLR_TEXT,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            hdr,
            text=f"v{APP_VERSION}  ·  Fast stream-copy splitting via ffmpeg",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color=CLR_TEXT_DIM,
        ).grid(row=1, column=0, sticky="w")
        row += 1

        # ── Divider ───────────────────────────────────────────────────────
        ctk.CTkFrame(main, height=1, fg_color=CLR_BORDER).grid(
            row=row, column=0, sticky="ew", pady=(0, 16)
        )
        row += 1

        # ── Drop zone ─────────────────────────────────────────────────────
        self._drop_frame = ctk.CTkFrame(
            main,
            fg_color=CLR_SURFACE,
            border_width=2,
            border_color=CLR_BORDER,
            corner_radius=12,
        )
        self._drop_frame.grid(row=row, column=0, sticky="ew", pady=(0, 8))
        self._drop_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            self._drop_frame,
            text="🎬",
            font=ctk.CTkFont(size=30),
        ).grid(row=0, column=0, pady=(18, 4))

        self._lbl_drop_hint = ctk.CTkLabel(
            self._drop_frame,
            text="Drag & drop a video here  or",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            text_color=CLR_TEXT_DIM,
        )
        self._lbl_drop_hint.grid(row=1, column=0)

        ctk.CTkButton(
            self._drop_frame,
            text="Select Video",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
            fg_color=CLR_SURFACE2,
            hover_color=CLR_BORDER,
            text_color=CLR_TEXT,
            border_width=1,
            border_color=CLR_BORDER,
            corner_radius=8,
            width=140,
            command=self._on_select_video,
        ).grid(row=2, column=0, pady=(6, 6))

        ctk.CTkLabel(
            self._drop_frame,
            text="Supports: .mp4  .mov  .mkv  .avi  .webm",
            font=ctk.CTkFont(family=FONT_FAMILY, size=10),
            text_color=CLR_TEXT_MUTED,
        ).grid(row=3, column=0, pady=(0, 12))

        # Video info label (hidden until a video is loaded)
        self._lbl_video_info = ctk.CTkLabel(
            self._drop_frame,
            text="",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=CLR_ACCENT,
            wraplength=540,
        )
        self._lbl_video_info.grid(row=4, column=0, padx=16, pady=(0, 12))

        # Try to enable DnD — fails gracefully on missing tkinterdnd2
        _try_enable_dnd(self._drop_frame, self._load_video)

        row += 1

        # ── Output folder ─────────────────────────────────────────────────
        out_frame = ctk.CTkFrame(main, fg_color=CLR_SURFACE,
                                 corner_radius=10, border_width=1,
                                 border_color=CLR_BORDER)
        out_frame.grid(row=row, column=0, sticky="ew", pady=(0, 8))
        out_frame.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            out_frame,
            text="Output Folder",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            text_color=CLR_TEXT_DIM,
            width=110,
            anchor="w",
        ).grid(row=0, column=0, padx=(14, 8), pady=12, sticky="w")

        self._lbl_output_path = ctk.CTkLabel(
            out_frame,
            text="(same folder as video)",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=CLR_TEXT_DIM,
            anchor="w",
            wraplength=370,
        )
        self._lbl_output_path.grid(row=0, column=1, sticky="ew", padx=(0, 8))

        ctk.CTkButton(
            out_frame,
            text="Browse…",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            fg_color=CLR_SURFACE2,
            hover_color=CLR_BORDER,
            text_color=CLR_TEXT,
            border_width=1,
            border_color=CLR_BORDER,
            corner_radius=7,
            width=90,
            command=self._on_select_output,
        ).grid(row=0, column=2, padx=(0, 12), pady=10)

        row += 1

        # ── Settings panel ────────────────────────────────────────────────
        settings = ctk.CTkFrame(main, fg_color=CLR_SURFACE,
                                corner_radius=10, border_width=1,
                                border_color=CLR_BORDER)
        settings.grid(row=row, column=0, sticky="ew", pady=(0, 8))
        settings.grid_columnconfigure(1, weight=1)

        # Row 0: segment duration
        ctk.CTkLabel(
            settings,
            text="Segment Length (s)",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            text_color=CLR_TEXT_DIM,
            width=160,
            anchor="w",
        ).grid(row=0, column=0, padx=(14, 8), pady=(14, 6), sticky="w")

        dur_inner = ctk.CTkFrame(settings, fg_color="transparent")
        dur_inner.grid(row=0, column=1, sticky="w", pady=(14, 6))

        self._entry_duration = ctk.CTkEntry(
            dur_inner,
            textvariable=self._var_segment_dur,
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            width=80,
            justify="center",
            fg_color=CLR_SURFACE2,
            border_color=CLR_BORDER,
        )
        self._entry_duration.grid(row=0, column=0, padx=(0, 6))
        self._entry_duration.bind("<FocusOut>", self._validate_duration_and_refresh)
        self._entry_duration.bind("<KeyRelease>", self._validate_duration_and_refresh)

        for delta, label in ((-10, "−10"), (-1, "−1"), (+1, "+1"), (+10, "+10")):
            ctk.CTkButton(
                dur_inner,
                text=label,
                font=ctk.CTkFont(family=FONT_FAMILY, size=11),
                fg_color=CLR_SURFACE2,
                hover_color=CLR_BORDER,
                text_color=CLR_TEXT,
                border_width=1,
                border_color=CLR_BORDER,
                corner_radius=6,
                width=42,
                height=28,
                command=lambda d=delta: self._adjust_duration(d),
            ).grid(row=0, column=dur_inner.grid_size()[0])

        ctk.CTkLabel(
            dur_inner,
            text=f"  [{MIN_SEGMENT_DURATION}–{MAX_SEGMENT_DURATION}]",
            font=ctk.CTkFont(family=FONT_FAMILY, size=10),
            text_color=CLR_TEXT_MUTED,
        ).grid(row=0, column=dur_inner.grid_size()[0])

        # Row 1: prefix
        ctk.CTkLabel(
            settings,
            text="File Name Prefix",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            text_color=CLR_TEXT_DIM,
            width=160,
            anchor="w",
        ).grid(row=1, column=0, padx=(14, 8), pady=(0, 14), sticky="w")

        self._entry_prefix = ctk.CTkEntry(
            settings,
            textvariable=self._var_prefix,
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            width=200,
            fg_color=CLR_SURFACE2,
            border_color=CLR_BORDER,
            placeholder_text=DEFAULT_PREFIX,
        )
        self._entry_prefix.grid(row=1, column=1, sticky="w", pady=(0, 14))

        # Row 2: parallel workers
        ctk.CTkLabel(
            settings,
            text="Parallel Workers",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            text_color=CLR_TEXT_DIM,
            width=160,
            anchor="w",
        ).grid(row=2, column=0, padx=(14, 8), pady=(0, 14), sticky="w")

        workers_inner = ctk.CTkFrame(settings, fg_color="transparent")
        workers_inner.grid(row=2, column=1, sticky="w", pady=(0, 14))

        self._entry_workers = ctk.CTkEntry(
            workers_inner,
            textvariable=self._var_workers,
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            width=60,
            justify="center",
            fg_color=CLR_SURFACE2,
            border_color=CLR_BORDER,
        )
        self._entry_workers.grid(row=0, column=0, padx=(0, 6))
        self._entry_workers.bind("<FocusOut>", self._validate_workers_and_refresh)
        self._entry_workers.bind("<KeyRelease>", self._validate_workers_and_refresh)

        for delta, label in ((-1, "−1"), (+1, "+1")):
            ctk.CTkButton(
                workers_inner,
                text=label,
                font=ctk.CTkFont(family=FONT_FAMILY, size=11),
                fg_color=CLR_SURFACE2,
                hover_color=CLR_BORDER,
                text_color=CLR_TEXT,
                border_width=1,
                border_color=CLR_BORDER,
                corner_radius=6,
                width=42,
                height=28,
                command=lambda d=delta: self._adjust_workers(d),
            ).grid(row=0, column=workers_inner.grid_size()[0])

        self._lbl_workers_hint = ctk.CTkLabel(
            workers_inner,
            text=f"  [{MIN_WORKERS}–{MAX_WORKERS}]  ·  re-encode capped at {REENCODE_MAX_WORKERS}",
            font=ctk.CTkFont(family=FONT_FAMILY, size=10),
            text_color=CLR_TEXT_MUTED,
        )
        self._lbl_workers_hint.grid(row=0, column=workers_inner.grid_size()[0])

        row += 1

        # ── Precise cuts checkbox ─────────────────────────────────────────
        precise_frame = ctk.CTkFrame(main, fg_color=CLR_SURFACE,
                                     corner_radius=10, border_width=1,
                                     border_color=CLR_BORDER)
        precise_frame.grid(row=row, column=0, sticky="ew", pady=(0, 16))
        precise_frame.grid_columnconfigure(1, weight=1)

        self._chk_precise = ctk.CTkCheckBox(
            precise_frame,
            text="Fast precise cuts (stream copy, recommended)",
            variable=self._var_precise,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=CLR_TEXT,
            fg_color=CLR_ACCENT,
            hover_color=CLR_ACCENT_HOVER,
            border_color=CLR_BORDER,
            command=self._on_precise_toggle,
        )
        self._chk_precise.grid(row=0, column=0, padx=14, pady=10, sticky="w")

        self._lbl_precise_warn = ctk.CTkLabel(
            precise_frame,
            text="✓  Fast stream copy — no re-encode, cuts at nearest keyframe.",
            font=ctk.CTkFont(family=FONT_FAMILY, size=10),
            text_color=CLR_ACCENT,
            anchor="w",
        )
        self._lbl_precise_warn.grid(row=1, column=0, columnspan=2,
                                    padx=14, pady=(0, 8), sticky="w")

        row += 1

        # ── Action buttons ────────────────────────────────────────────────
        btn_row = ctk.CTkFrame(main, fg_color="transparent")
        btn_row.grid(row=row, column=0, sticky="ew", pady=(0, 10))
        btn_row.grid_columnconfigure(0, weight=1)

        self._btn_split = ctk.CTkButton(
            btn_row,
            text="⚡  Split Video",
            font=ctk.CTkFont(family=FONT_FAMILY, size=16, weight="bold"),
            fg_color=CLR_ACCENT,
            hover_color=CLR_ACCENT_HOVER,
            text_color="#ffffff",
            corner_radius=10,
            height=52,
            state="disabled",
            command=self._on_split_click,
        )
        self._btn_split.grid(row=0, column=0, sticky="ew", padx=(0, 8))

        self._btn_cancel = ctk.CTkButton(
            btn_row,
            text="✕  Cancel",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            fg_color=CLR_SURFACE2,
            hover_color=CLR_DANGER,
            text_color=CLR_TEXT,
            border_width=1,
            border_color=CLR_BORDER,
            corner_radius=10,
            height=52,
            width=110,
            state="disabled",
            command=self._on_cancel_click,
        )
        self._btn_cancel.grid(row=0, column=1)

        row += 1

        # ── Progress bar ──────────────────────────────────────────────────
        self._progress = ctk.CTkProgressBar(
            main,
            height=8,
            corner_radius=4,
            progress_color=CLR_ACCENT,
            fg_color=CLR_SURFACE,
        )
        self._progress.set(0)
        self._progress.grid(row=row, column=0, sticky="ew", pady=(0, 6))
        row += 1

        # ── Status label ──────────────────────────────────────────────────
        self._lbl_status = ctk.CTkLabel(
            main,
            textvariable=self._var_status,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=CLR_TEXT_DIM,
            anchor="w",
            wraplength=600,
        )
        self._lbl_status.grid(row=row, column=0, sticky="ew", pady=(0, 6))
        row += 1

        # ── Done summary + Open Folder ────────────────────────────────────
        done_row = ctk.CTkFrame(main, fg_color="transparent")
        done_row.grid(row=row, column=0, sticky="ew", pady=(0, 4))
        done_row.grid_columnconfigure(0, weight=1)

        self._lbl_done = ctk.CTkLabel(
            done_row,
            text="",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
            text_color=CLR_ACCENT,
            anchor="w",
        )
        self._lbl_done.grid(row=0, column=0, sticky="w")

        self._btn_open_folder = ctk.CTkButton(
            done_row,
            text="📂  Open Folder",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            fg_color=CLR_SURFACE2,
            hover_color=CLR_BORDER,
            text_color=CLR_TEXT,
            border_width=1,
            border_color=CLR_BORDER,
            corner_radius=8,
            width=130,
            height=32,
            state="disabled",
            command=self._on_open_folder,
        )
        self._btn_open_folder.grid(row=0, column=1)

        row += 1

        # ── Log toggle ────────────────────────────────────────────────────
        ctk.CTkFrame(main, height=1, fg_color=CLR_BORDER).grid(
            row=row, column=0, sticky="ew", pady=(8, 4)
        )
        row += 1

        self._btn_toggle_log = ctk.CTkButton(
            main,
            text="▶  Show Log",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            fg_color="transparent",
            hover_color=CLR_SURFACE,
            text_color=CLR_TEXT_DIM,
            anchor="w",
            height=24,
            command=self._toggle_log,
        )
        self._btn_toggle_log.grid(row=row, column=0, sticky="w", pady=(0, 4))
        row += 1

        # ── Log frame (collapsible) ───────────────────────────────────────
        self._log_frame = ctk.CTkFrame(self, fg_color=CLR_SURFACE,
                                       corner_radius=8, border_width=1,
                                       border_color=CLR_BORDER)
        self._log_frame.grid(row=1, column=0, sticky="nsew",
                             padx=24, pady=(0, 16))
        self._log_frame.grid_rowconfigure(0, weight=1)
        self._log_frame.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1 if self._log_visible else 0)

        self._log_text = ctk.CTkTextbox(
            self._log_frame,
            font=ctk.CTkFont(family="Menlo" if platform.system() == "Darwin"
                             else "Consolas", size=11),
            fg_color=CLR_SURFACE,
            text_color=CLR_TEXT_DIM,
            state="disabled",
            wrap="word",
        )
        self._log_text.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)

        if not self._log_visible:
            self._log_frame.grid_remove()
        else:
            self._btn_toggle_log.configure(text="▼  Hide Log")

    # ── Event handlers ────────────────────────────────────────────────────────

    def _on_select_video(self) -> None:
        initial = (
            self._config["last_video_dir"]
            or str(Path.home())
        )
        path = filedialog.askopenfilename(
            title="Select Video File",
            initialdir=initial,
            filetypes=[
                ("Video files", "*.mp4 *.mov *.mkv *.avi *.webm"),
                ("All files", "*.*"),
            ],
        )
        if path:
            self._load_video(path)

    def _on_select_output(self) -> None:
        initial = self._output_dir or self._config["last_output_dir"] or str(Path.home())
        path = filedialog.askdirectory(
            title="Select Output Folder",
            initialdir=initial,
        )
        if path:
            self._output_dir = path
            self._lbl_output_path.configure(text=path, text_color=CLR_TEXT)
            self._config["last_output_dir"] = path
            self._config.save()
            self._update_split_button()

    def _on_precise_toggle(self) -> None:
        if self._var_precise.get():
            self._lbl_precise_warn.configure(
                text="✓  Fast stream copy — no re-encode, cuts at nearest keyframe.",
                text_color=CLR_ACCENT,
            )
        else:
            self._lbl_precise_warn.configure(
                text="⚠  Re-encode mode: frame-accurate but 5–30× slower.",
                text_color=CLR_WARNING,
            )

    def _on_split_click(self) -> None:
        if self._is_running:
            return
        if self._btn_split.cget("state") == "disabled":
            return
        if not self._validate_all_inputs():
            return
        self._start_split()

    def _on_cancel_click(self) -> None:
        if self._worker and self._is_running:
            self._worker.cancel()
            self._var_status.set("Cancelling…")

    def _on_open_folder(self) -> None:
        folder = self._output_dir or (
            str(Path(self._video_path).parent) if self._video_path else ""
        )
        if not folder or not Path(folder).exists():
            messagebox.showerror("Error", "Output folder not found.")
            return
        self._open_in_explorer(folder)

    # ── Video loading ─────────────────────────────────────────────────────────

    def _load_video(self, path: str) -> None:
        """Validate the given path and probe duration."""
        p = Path(path)
        if not p.exists():
            messagebox.showerror("File Not Found", f"Cannot find:\n{path}")
            return
        if p.suffix.lower() not in SUPPORTED_EXTENSIONS:
            messagebox.showerror(
                "Unsupported Format",
                f"'{p.suffix}' is not supported.\n"
                f"Supported: {', '.join(sorted(SUPPORTED_EXTENSIONS))}",
            )
            return
        if not os.access(path, os.R_OK):
            messagebox.showerror("Permission Denied",
                                 f"Cannot read file:\n{path}")
            return

        self._video_path = str(p)
        self._lbl_video_info.configure(
            text=f"⏳  Probing: {p.name}…", text_color=CLR_TEXT_DIM
        )
        self._config["last_video_dir"] = str(p.parent)
        self._config.save()

        # Probe in background so the GUI doesn't freeze on large files
        threading.Thread(
            target=self._probe_video_thread,
            args=(str(p),),
            daemon=True,
        ).start()

    def _probe_video_thread(self, path: str) -> None:
        """Background thread: probe duration, then schedule GUI update."""
        try:
            duration = get_video_duration(path)
            self.after(0, self._on_probe_done, path, duration, None)
        except Exception as exc:  # noqa: BLE001
            self.after(0, self._on_probe_done, path, 0.0, str(exc))

    def _on_probe_done(self, path: str, duration: float, error: Optional[str]) -> None:
        if error:
            messagebox.showerror("Duration Error",
                                 f"Could not read video duration:\n{error}")
            self._video_path = ""
            self._lbl_video_info.configure(text="", text_color=CLR_TEXT_DIM)
            self._update_split_button()
            return

        self._video_duration = duration
        p = Path(path)
        size_mb = p.stat().st_size / (1024 * 1024)
        self._lbl_video_info.configure(
            text=(
                f"✓  {p.name}  ·  {format_duration(duration)}"
                f"  ·  {size_mb:.1f} MB"
            ),
            text_color=CLR_ACCENT,
        )
        # Auto-set output folder to same dir as video (if not already set)
        if not self._output_dir:
            self._lbl_output_path.configure(
                text=str(p.parent), text_color=CLR_TEXT_DIM
            )
        self._update_split_button()

    # ── Validation ────────────────────────────────────────────────────────────

    def _validate_duration(self, _event=None) -> bool:
        """
        Pure validator — checks the current duration value and updates the
        entry border colour. Does NOT call _update_split_button to avoid
        mutual recursion; callers that need the button state refreshed must
        call _update_split_button() themselves after this returns.
        """
        raw = self._var_segment_dur.get().strip()
        try:
            val = int(raw)
            if MIN_SEGMENT_DURATION <= val <= MAX_SEGMENT_DURATION:
                self._entry_duration.configure(border_color=CLR_BORDER)
                return True
        except ValueError:
            pass
        self._entry_duration.configure(border_color=CLR_DANGER)
        return False

    def _validate_duration_and_refresh(self, _event=None) -> bool:
        """Validate duration then refresh the Split button state. Safe to bind
        to widget events because it does not recurse."""
        ok = self._validate_duration()
        self._update_split_button()
        return ok

    def _adjust_duration(self, delta: int) -> None:
        try:
            val = int(self._var_segment_dur.get()) + delta
            val = max(MIN_SEGMENT_DURATION, min(MAX_SEGMENT_DURATION, val))
            self._var_segment_dur.set(str(val))
            self._entry_duration.configure(border_color=CLR_BORDER)
        except ValueError:
            self._var_segment_dur.set(str(DEFAULT_SEGMENT_DURATION))
        # Only call _update_split_button here — no call to _validate_duration
        # which would recurse back through _update_split_button.
        self._update_split_button()

    def _validate_workers(self, _event=None) -> bool:
        """Pure validator for the workers entry — no recursion into _update_split_button."""
        raw = self._var_workers.get().strip()
        try:
            val = int(raw)
            if MIN_WORKERS <= val <= MAX_WORKERS:
                self._entry_workers.configure(border_color=CLR_BORDER)
                return True
        except ValueError:
            pass
        self._entry_workers.configure(border_color=CLR_DANGER)
        return False

    def _validate_workers_and_refresh(self, _event=None) -> bool:
        ok = self._validate_workers()
        self._update_split_button()
        return ok

    def _adjust_workers(self, delta: int) -> None:
        try:
            val = int(self._var_workers.get()) + delta
            val = max(MIN_WORKERS, min(MAX_WORKERS, val))
            self._var_workers.set(str(val))
            self._entry_workers.configure(border_color=CLR_BORDER)
        except ValueError:
            self._var_workers.set(str(DEFAULT_WORKERS))
        self._update_split_button()

    def _validate_all_inputs(self) -> bool:
        """Run all checks before starting the split. Show errors in GUI."""
        # Video
        if not self._video_path or not Path(self._video_path).exists():
            messagebox.showerror("No Video", "Please select a valid video file.")
            return False

        # Duration
        try:
            seg_dur = int(self._var_segment_dur.get())
            assert MIN_SEGMENT_DURATION <= seg_dur <= MAX_SEGMENT_DURATION
        except (ValueError, AssertionError):
            messagebox.showerror(
                "Invalid Duration",
                f"Segment length must be an integer between "
                f"{MIN_SEGMENT_DURATION} and {MAX_SEGMENT_DURATION}.",
            )
            return False

        # Video vs segment duration
        if self._video_duration > 0 and self._video_duration < seg_dur:
            messagebox.showerror(
                "Segment Too Long",
                f"The video is only {format_duration(self._video_duration)} long,\n"
                f"which is shorter than the requested {seg_dur}s segment.",
            )
            return False

        # Output dir
        out = self._output_dir or str(Path(self._video_path).parent)
        out_path = Path(out)
        if not out_path.exists():
            try:
                out_path.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                messagebox.showerror("Output Folder Error",
                                     f"Cannot create output folder:\n{exc}")
                return False
        if not os.access(out, os.W_OK):
            messagebox.showerror("Permission Denied",
                                 f"Output folder is not writable:\n{out}")
            return False

        # Prefix
        prefix = self._var_prefix.get().strip() or DEFAULT_PREFIX
        if not re.match(r"^[\w\-. ]+$", prefix):
            messagebox.showerror(
                "Invalid Prefix",
                "File name prefix may only contain letters, digits, "
                "spaces, hyphens, and underscores.",
            )
            return False

        # Check for existing segment files (warn once)
        if self._video_duration > 0:
            n_segs = ceil(self._video_duration / seg_dur)
            pad = 4 if n_segs >= 1000 else 3
            existing = [
                Path(out) / f"{prefix}_{str(i+1).zfill(pad)}.mp4"
                for i in range(min(n_segs, 5))
                if (Path(out) / f"{prefix}_{str(i+1).zfill(pad)}.mp4").exists()
            ]
            if existing:
                answer = messagebox.askyesno(
                    "Files Already Exist",
                    f"Some segment files already exist in:\n{out}\n\n"
                    "They will be overwritten. Continue?",
                )
                if not answer:
                    return False

        return True

    def _update_split_button(self) -> None:
        """Enable/disable the Split button based on current state.
        Calls pure validators — no recursion."""
        if self._is_running:
            return
        ready = (
            bool(self._video_path)
            and Path(self._video_path).exists()
            and self._validate_duration()
            and self._validate_workers()
        )
        if ready:
            self._btn_split.configure(
                state="normal",
                fg_color=CLR_ACCENT,
                hover_color=CLR_ACCENT_HOVER,
            )
        else:
            self._btn_split.configure(
                state="disabled",
                fg_color=CLR_ACCENT_DISABLED,
            )

    # ── Split lifecycle ───────────────────────────────────────────────────────

    def _start_split(self) -> None:
        """Kick off the background worker and lock the UI."""
        seg_dur = int(self._var_segment_dur.get())
        prefix = self._var_prefix.get().strip() or DEFAULT_PREFIX
        out_dir = self._output_dir or str(Path(self._video_path).parent)
        precise = self._var_precise.get()
        workers = max(MIN_WORKERS, min(MAX_WORKERS, int(self._var_workers.get())))

        # Persist settings
        self._config["segment_duration"] = seg_dur
        self._config["prefix"] = prefix
        self._config["precise_cuts"] = precise
        self._config["workers"] = workers
        self._config.save()

        # Reset UI
        self._progress.set(0)
        self._lbl_done.configure(text="")
        self._btn_open_folder.configure(state="disabled")
        self._var_status.set("Preparing…")
        self._set_ui_running(True)

        # Clear old log entries
        self._log_text.configure(state="normal")
        self._log_text.delete("0.0", "end")
        self._log_text.configure(state="disabled")

        # Launch worker
        self._progress_queue = queue.Queue()
        self._worker = SplitWorker(
            input_path=self._video_path,
            output_dir=out_dir,
            segment_duration=seg_dur,
            prefix=prefix,
            precise=precise,
            max_workers=workers,
            progress_queue=self._progress_queue,
        )
        self._is_running = True
        self._worker.start()

    def _set_ui_running(self, running: bool) -> None:
        self._is_running = running
        state_locked = "disabled" if running else "normal"
        self._btn_split.configure(
            state="disabled" if running else "normal",
            fg_color=CLR_ACCENT_DISABLED if running else CLR_ACCENT,
        )
        self._btn_cancel.configure(state="normal" if running else "disabled")
        self._entry_duration.configure(state=state_locked)
        self._entry_prefix.configure(state=state_locked)
        self._entry_workers.configure(state=state_locked)
        self._chk_precise.configure(state=state_locked)

    # ── Queue polling ─────────────────────────────────────────────────────────

    def _poll_queue(self) -> None:
        """
        Called every 50ms via after(). Drains the progress queue and updates
        the GUI safely on the main thread.
        """
        try:
            while True:
                msg_type, payload = self._progress_queue.get_nowait()
                self._handle_queue_msg(msg_type, payload)
        except queue.Empty:
            pass
        self.after(50, self._poll_queue)

    def _handle_queue_msg(self, msg_type: str, payload) -> None:
        if msg_type == "status":
            self._var_status.set(payload)

        elif msg_type == "progress":
            current, total = payload
            frac = current / total if total else 0
            self._progress.set(frac)

        elif msg_type == "log":
            self._append_log(payload)

        elif msg_type == "done":
            n = payload
            out = self._output_dir or str(Path(self._video_path).parent)
            self._progress.set(1.0)
            self._var_status.set(f"Done — {n} segment{'s' if n != 1 else ''} created")
            self._lbl_done.configure(
                text=f"✓  {n} segment{'s' if n != 1 else ''} saved to: {out}"
            )
            self._btn_open_folder.configure(state="normal")
            self._set_ui_running(False)
            self._is_running = False
            self._update_split_button()

        elif msg_type == "error":
            self._progress.set(0)
            self._var_status.set("Error — see message")
            self._lbl_done.configure(text="")
            self._set_ui_running(False)
            self._is_running = False
            self._update_split_button()
            messagebox.showerror("ffmpeg Error", payload)

        elif msg_type == "cancelled":
            self._progress.set(0)
            self._var_status.set("Cancelled.")
            self._lbl_done.configure(text="")
            self._set_ui_running(False)
            self._is_running = False
            self._update_split_button()

    # ── Log panel ─────────────────────────────────────────────────────────────

    def _append_log(self, text: str) -> None:
        self._log_text.configure(state="normal")
        self._log_text.insert("end", text + "\n")
        self._log_text.see("end")
        self._log_text.configure(state="disabled")

    def _toggle_log(self) -> None:
        self._log_visible = not self._log_visible
        self._config["show_log"] = self._log_visible
        self._config.save()
        if self._log_visible:
            self._log_frame.grid()
            self.grid_rowconfigure(1, weight=1)
            self._btn_toggle_log.configure(text="▼  Hide Log")
        else:
            self._log_frame.grid_remove()
            self.grid_rowconfigure(1, weight=0)
            self._btn_toggle_log.configure(text="▶  Show Log")

    # ── Filesystem helpers ────────────────────────────────────────────────────

    @staticmethod
    def _open_in_explorer(path: str) -> None:
        """Open a folder in the OS native file manager."""
        system = platform.system()
        with contextlib.suppress(Exception):
            if system == "Darwin":
                subprocess.Popen(["open", path])
            elif system == "Windows":
                os.startfile(path)  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", path])

    # ── ffmpeg startup check ──────────────────────────────────────────────────

    def _check_ffmpeg_startup(self) -> None:
        if not check_ffmpeg():
            messagebox.showerror(
                "ffmpeg Not Found",
                FFMPEG_INSTALL_INSTRUCTIONS,
            )
            self._var_status.set(
                "⚠  ffmpeg is not installed — see the error popup."
            )
            self._btn_split.configure(state="disabled")


# ─────────────────────────────────────────────────────────────────────────────
# Internal logging handler (feeds log widget)
# ─────────────────────────────────────────────────────────────────────────────

class _GuiLogHandler(logging.Handler):
    """Stores formatted log records in a list (for deferred GUI insertion)."""

    def __init__(self, records: list[str]) -> None:
        super().__init__()
        self._records = records

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self._records.append(msg)
        except Exception:  # noqa: BLE001
            self.handleError(record)


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    # On Windows, prevent the console from flashing if launched via pythonw.exe
    if platform.system() == "Windows":
        with contextlib.suppress(Exception):
            import ctypes
            ctypes.windll.kernel32.SetConsoleCP(65001)

    app = FastVideoSegmenterApp()
    app.mainloop()


if __name__ == "__main__":
    main()
