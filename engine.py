#!/usr/bin/env python3
"""
engine.py - TrueHD Atmos / DTS:X -> DDP Atmos (DEE workflow)

Everything that is not GUI lives here:
  * Atmos YAML editing   (was atmos_editor.py)
  * DEE XML generation   (was ddp_config.py)
  * decode / encode flow (was main.py)
  * DTS:X input          (ffmpeg decodes 7.1.4 -> Atmos master file set -> DEE,
                          or experimental 7.1.4 Opus)
  * settings.ini         (ffmpeg path)

The GUI (main.py) drives it through the Encoder class. It can also be used
directly from a terminal:  python engine.py -i movie.thd
                           python engine.py -i movie.dts --ffmpeg C:\\ffmpeg\\bin\\ffmpeg.exe
"""
from __future__ import annotations

import argparse
import codecs
import configparser
import dataclasses
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from collections import deque
from dataclasses import dataclass
from typing import Callable, Iterator, List, Optional, Tuple
from xml.dom import minidom

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedSeq

# ---------------------------------------------------------------------
# Paths / constants
# ---------------------------------------------------------------------

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BIN_DIR = os.path.join(SCRIPT_DIR, "binaries")
OUTPUT_DIR = os.path.join(SCRIPT_DIR, "ddp_encode")

ATMOS_MODES = ("5.1", "7.1", "both")
BITRATES_5_1 = (384, 448, 576, 640, 768, 1024)
BITRATES_7_1 = (1152, 1280, 1536, 1664)
DRC_PROFILES = ("none", "film_standard", "film_light", "music_standard", "music_light", "speech")
DOWNMIX_MODES = ("not_indicated", "loro", "ltrt", "ltrt-pl2")
WARP_MODES = ("normal", "warping", "prologiciix", "loro")

REQUIRED_TOOLS = ("truehdd", "dee", "eac3_7.1_atmos_fix")

TRUEHD_EXTS = (".thd", ".mlp")
DTS_EXTS = (".dts", ".dtshd")
MKV_EXTS = (".mkv", ".mka", ".mk3d")
MKV_AUDIO_CODECS = {"truehd": "truehd", "mlp": "truehd", "dts": "dts"}   # ffprobe codec -> source kind
OUTPUT_CODECS = ("atmos", "opus")          # opus = experimental, DTS:X input only
SETTINGS_PATH = os.path.join(SCRIPT_DIR, "settings.ini")

# ffmpeg's names for the DTS:X 7.1.4 channels (decoded order FL FR FC LFE BL BR SL SR TFL TFR TBL TBR).
DTSX_CHANNELS = ("FL", "FR", "FC", "LFE", "BL", "BR", "SL", "SR", "TFL", "TFR", "TBL", "TBR")

RE_FF_DURATION = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
RE_FF_AUDIO = re.compile(r"Stream #\d+:\d+.*?: Audio: (.+)")
RE_FF_RATE_LAYOUT = re.compile(r"(\d+) Hz,\s*([^,]+)")
RE_FF_OUT_TIME = re.compile(r"out_time_(?:us|ms)=(\d+)")

RE_DEE_PROGRESS = re.compile(r"Overall progress: (\d+\.\d+)")
RE_DEE_VERSION = re.compile(r"Version\s+([\d\.]+)")
RE_PERCENT = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
RE_ATMOS_FLAG = re.compile(r"Dolby Atmos[\s:=]*(true|false)", re.IGNORECASE)
RE_PRESENTATION_HEADER = re.compile(r"^\s*Presentation\s+(\d+)\s*:?\s*$")
RE_DIALOGUE_LEVEL = re.compile(r"Dialogue Level[\s:=]*(-?\d+)")

# Hide console windows of child processes when running from the GUI on Windows.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

LogFn = Callable[[str, str], None]                          # (level, message)
ProgressFn = Callable[[str, Optional[float], str], None]    # (stage, percent|None, detail)


class EncodeError(Exception):
    """A recoverable, user-presentable failure."""


class EncodeCancelled(Exception):
    """Raised when the run was cancelled by the user."""


# ---------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------

@dataclass
class EncodeOptions:
    input_path: str
    atmos_mode: str = "both"
    bitrate_5_1: int = 1024
    bitrate_7_1: int = 1536
    drc: str = "none"
    dialogue_intelligence: str = "true"
    disable_dbfs: bool = False
    preferred_downmix: str = "not_indicated"
    warp_mode: str = "normal"
    keep_intermediate: bool = True   # keep .atmos/.atmos.audio/.atmos.metadata after encoding
    ffmpeg_path: str = ""            # DTS:X input only (empty = ffmpeg on PATH)
    output_codec: str = "atmos"      # "atmos" or "opus" (experimental, DTS:X input only)
    mkv_track: Optional[int] = None  # MKV input: ffprobe stream index (None = first TrueHD/DTS track)
    mkvtoolnix_path: str = ""        # MKV input: mkvextract.exe or its folder (empty = extract with ffmpeg)


# ---------------------------------------------------------------------
# Settings (settings.ini next to the scripts)
# ---------------------------------------------------------------------

def load_settings() -> dict:
    cfg = configparser.ConfigParser()
    try:
        cfg.read(SETTINGS_PATH, encoding="utf-8")
    except configparser.Error:
        pass
    return {"ffmpeg_path": cfg.get("paths", "ffmpeg", fallback=""),
            "mkvtoolnix_path": cfg.get("paths", "mkvtoolnix", fallback="")}


def save_settings(ffmpeg_path: str, mkvtoolnix_path: Optional[str] = None) -> None:
    cfg = configparser.ConfigParser()
    try:
        cfg.read(SETTINGS_PATH, encoding="utf-8")   # keep anything else already in the file
    except configparser.Error:
        cfg = configparser.ConfigParser()
    if not cfg.has_section("paths"):
        cfg.add_section("paths")
    cfg.set("paths", "ffmpeg", ffmpeg_path)
    if mkvtoolnix_path is not None:
        cfg.set("paths", "mkvtoolnix", mkvtoolnix_path)
    with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
        cfg.write(f)


def input_kind(path: str) -> Optional[str]:
    """'truehd', 'dts', 'mkv' or None, from the file extension."""
    low = path.lower()
    if low.endswith(MKV_EXTS):
        return "mkv"
    if low.endswith(TRUEHD_EXTS):
        return "truehd"
    if low.endswith(DTS_EXTS):
        return "dts"
    return None


def resolve_ffmpeg(path: str) -> Optional[str]:
    """The ffmpeg executable for a setting (file or folder); empty falls back to PATH."""
    path = (path or "").strip().strip('"')
    if path:
        if os.path.isdir(path):
            exe = "ffmpeg.exe" if platform.system().lower() == "windows" else "ffmpeg"
            path = os.path.join(path, exe)
        return path if os.path.isfile(path) else None
    return shutil.which("ffmpeg")


def _exe_in(path: str, name: str) -> Optional[str]:
    """A tool given as its file or its folder; empty falls back to PATH."""
    path = (path or "").strip().strip('"')
    exe = f"{name}.exe" if platform.system().lower() == "windows" else name
    if path:
        if os.path.isdir(path):
            path = os.path.join(path, exe)
        elif os.path.basename(path).lower() != exe.lower():
            path = os.path.join(os.path.dirname(path), exe)   # e.g. mkvmerge.exe picked -> its mkvextract
        return path if os.path.isfile(path) else None
    return shutil.which(name)


def resolve_ffprobe(ffmpeg_setting: str) -> Optional[str]:
    """ffprobe next to the configured ffmpeg (or on PATH)."""
    ffmpeg = resolve_ffmpeg(ffmpeg_setting)
    if ffmpeg:
        found = _exe_in(os.path.dirname(ffmpeg), "ffprobe")
        if found:
            return found
    return shutil.which("ffprobe")


def resolve_mkvextract(path: str) -> Optional[str]:
    """mkvextract from the MKVToolNix setting; None when not set (ffmpeg extracts instead)."""
    if not (path or "").strip():
        return None
    return _exe_in(path, "mkvextract")


@dataclass
class MkvTrack:
    index: int          # ffprobe stream index (= MKVToolNix track ID for Matroska)
    kind: str           # "truehd" / "dts"
    label: str          # for the selector, e.g. "#1  TrueHD  7.1  eng  'Atmos'"


def list_mkv_tracks(ffmpeg_setting: str, mkv_path: str) -> List[MkvTrack]:
    """TrueHD and DTS audio tracks of an MKV, via ffprobe."""
    ffprobe = resolve_ffprobe(ffmpeg_setting)
    if not ffprobe:
        raise EncodeError("ffprobe not found. MKV input needs ffprobe.exe next to ffmpeg.exe.")
    res = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "a", "-show_streams", "-of", "json", mkv_path],
        capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=_NO_WINDOW,
    )
    if res.returncode != 0:
        tail = (res.stderr or "").strip().splitlines()
        raise EncodeError("ffprobe could not read the MKV" + (f": {tail[-1]}" if tail else ""))
    try:
        streams = json.loads(res.stdout or "{}").get("streams", [])
    except ValueError:
        raise EncodeError("ffprobe returned unreadable output for the MKV")

    tracks: List[MkvTrack] = []
    for st in streams:
        kind = MKV_AUDIO_CODECS.get(st.get("codec_name", ""))
        if not kind:
            continue
        tags = {k.lower(): v for k, v in (st.get("tags") or {}).items()}
        codec = "TrueHD" if kind == "truehd" else "DTS"
        profile = st.get("profile") or ""
        if kind == "dts" and profile:
            codec = profile                                  # e.g. "DTS-HD MA + DTS:X"
        layout = st.get("channel_layout") or f"{st.get('channels', '?')} ch"
        parts = [f"#{st.get('index')}", codec, layout]
        if tags.get("language"):
            parts.append(tags["language"])
        if tags.get("title"):
            parts.append(f"'{tags['title']}'")
        if (st.get("disposition") or {}).get("default"):
            parts.append("(default)")
        tracks.append(MkvTrack(int(st.get("index", 0)), kind, "  ".join(parts)))
    return tracks


# ---------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------

def format_time(seconds: float) -> str:
    s = int(max(0, seconds))
    return f"{s // 3600:02}:{(s % 3600) // 60:02}:{s % 60:02}"


def estimate_remaining(elapsed: float, percent: float) -> float:
    if percent <= 0:
        return 0.0
    return max(0.0, elapsed / (percent / 100.0) - elapsed)


def safe_rename(src: str, dst: str) -> None:
    if os.path.exists(dst):
        os.remove(dst)
    os.rename(src, dst)


def safe_copy_or_move(src: str, dst: str) -> None:
    """Move if possible; fall back to copy+remove across devices."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.exists(dst):
        os.remove(dst)
    try:
        os.rename(src, dst)
    except OSError:
        shutil.copy2(src, dst)
        try:
            os.remove(src)
        except FileNotFoundError:
            pass


def _remove_quiet(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _iter_lines(stream) -> Iterator[str]:
    """
    Yield text pieces from a binary pipe, splitting on \\r and \\n so that
    progress bars (which redraw with \\r) arrive as separate updates.
    """
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pending = ""
    while True:
        chunk = stream.read(4096)
        if not chunk:
            break
        pending += decoder.decode(chunk)
        parts = re.split(r"[\r\n]+", pending)
        pending = parts.pop()
        for part in parts:
            part = part.strip()
            if part:
                yield part
    pending = (pending + decoder.decode(b"", final=True)).strip()
    if pending:
        yield pending


# ---------------------------------------------------------------------
# Tool validation
# ---------------------------------------------------------------------

def exe_path(name: str) -> str:
    exe = f"{name}.exe" if platform.system().lower() == "windows" else name
    return os.path.join(BIN_DIR, exe)


def missing_tools(atmos_mode: str = "both", source: str = "truehd",
                  output_codec: str = "atmos") -> List[str]:
    """
    File names missing from the binaries folder (the 7.1 fix tool is only needed for 7.1,
    truehdd only for TrueHD input, DEE not for the Opus route).
    """
    names = []
    if source == "truehd":
        names.append("truehdd")
    if source == "truehd" or output_codec == "atmos":
        names.append("dee")
        if atmos_mode in ("7.1", "both"):
            names.append("eac3_7.1_atmos_fix")
    return [os.path.basename(exe_path(n)) for n in names if not os.path.isfile(exe_path(n))]


@dataclass(frozen=True)
class Tools:
    truehdd: str
    dee: str
    eac3_fix: str

    @staticmethod
    def load(atmos_mode: str, log: LogFn, source: str = "truehd") -> "Tools":
        log("info", "Verifying required binaries...")
        missing = missing_tools(atmos_mode, source)
        if missing:
            raise EncodeError(f"Missing in '{BIN_DIR}': {', '.join(missing)}")
        tools = Tools(
            truehdd=exe_path("truehdd"),
            dee=exe_path("dee"),
            eac3_fix=exe_path("eac3_7.1_atmos_fix"),
        )
        try:
            res = subprocess.run([tools.dee], capture_output=True, text=True, timeout=30,
                                 encoding="utf-8", errors="replace", creationflags=_NO_WINDOW)
            m = RE_DEE_VERSION.search(res.stdout or "")
            if m:
                log("info", f"DEE Encoder version: {m.group(1)}")
            else:
                log("warn", "Could not determine DEE version.")
        except Exception:
            log("warn", "Could not run DEE to get its version.")
        log("ok", "All required binaries found.")
        return tools


# ---------------------------------------------------------------------
# Atmos YAML editing (was atmos_editor.py)
# ---------------------------------------------------------------------

def transform_atmos_file_inplace(file_path: str, warp_mode: str = "normal") -> bool:
    """
    Rewrites an Atmos YAML file in place, but only if scBedConfiguration is
    exactly [0, 1, 2, 3, 6, 7, 4, 5].

    Changes applied:
      - scBedConfiguration  -> [3]
      - creationTool        -> "DRX-Lab", creationToolVersion -> "0.4.0"
      - warpMode            -> given value
      - bedInstances[0]     -> LFE only
      - objects             -> IDs 10..20
    """
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)
    yaml.width = 4096

    with open(file_path, "r", encoding="utf-8") as f:
        data = yaml.load(f)

    presentations = data.get("presentations", [])
    if not presentations:
        return False

    presentation = presentations[0]
    if presentation.get("scBedConfiguration", []) != [0, 1, 2, 3, 6, 7, 4, 5]:
        return False

    seq = CommentedSeq([3])
    seq.fa.set_flow_style()
    presentation["scBedConfiguration"] = seq
    presentation["creationTool"] = "DRX-Lab"
    presentation["creationToolVersion"] = "0.4.0"
    presentation["warpMode"] = warp_mode
    if "bedInstances" in presentation and len(presentation["bedInstances"]) > 0:
        presentation["bedInstances"][0]["channels"] = [{"channel": "LFE", "ID": 3}]
    presentation["objects"] = [{"ID": i} for i in range(10, 21)]

    with open(file_path, "w", encoding="utf-8") as f:
        yaml.dump(data, f)
    return True


# ---------------------------------------------------------------------
# DEE XML generation (was ddp_config.py)
# ---------------------------------------------------------------------

def dee_safe_dir(path: str) -> str:
    """
    DEE cuts storage paths at the first space (a folder like 'Atmos-Encoder - Copy' makes it
    look in 'Atmos-Encoder'). On Windows use the 8.3 short name, which has no spaces.
    """
    if " " not in path or platform.system().lower() != "windows":
        return path
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(32768)
        n = ctypes.windll.kernel32.GetShortPathNameW(path, buf, len(buf))
        if 0 < n < len(buf) and " " not in buf.value:
            return buf.value
    except Exception:
        pass
    return path


def _sub(parent: ET.Element, tag: str, text=None, **attrs) -> ET.Element:
    el = ET.SubElement(parent, tag, **attrs)
    if text is not None:
        el.text = str(text)
    return el


def _prettify(elem: ET.Element) -> str:
    return minidom.parseString(ET.tostring(elem, "utf-8")).toprettyxml(indent="  ")


def write_dee_xml(
    output_dir: str,
    atmos_file: str,
    ec3_file: str,
    data_rate: int,
    xml_path: str,
    drc_profile: str,
    dialogue_intelligence: str,
    dialogue_level: int,
    preferred_downmix_mode: str,
    use_7_1: bool = False,
) -> str:
    root = ET.Element("job_config")

    # Input
    atmos = _sub(_sub(_sub(root, "input"), "audio"), "atmos_mezz", version="1")
    _sub(atmos, "file_name", atmos_file)
    _sub(atmos, "timecode_frame_rate", "23.976")
    _sub(atmos, "offset", "auto")
    _sub(atmos, "ffoa", "auto")
    _sub(_sub(_sub(atmos, "storage"), "local"), "path", output_dir)

    # Filter
    encode = _sub(_sub(_sub(root, "filter"), "audio"), "encode_to_atmos_ddp", version="1")
    measure = _sub(_sub(encode, "loudness"), "measure_only")
    _sub(measure, "metering_mode", "1770-4")
    _sub(measure, "dialogue_intelligence", dialogue_intelligence)
    _sub(measure, "speech_threshold", 15)
    _sub(encode, "data_rate", data_rate)
    _sub(encode, "timecode_frame_rate", "23.976")
    _sub(encode, "start", "first_frame_of_action")
    _sub(encode, "end", "end_of_file")
    _sub(encode, "time_base", "file_position")
    _sub(encode, "prepend_silence_duration", 0.0)
    _sub(encode, "append_silence_duration", 0.0)

    drc = _sub(encode, "drc")
    _sub(drc, "line_mode_drc_profile", drc_profile)
    _sub(drc, "rf_mode_drc_profile", drc_profile)

    downmix = _sub(encode, "downmix")
    _sub(downmix, "loro_center_mix_level", "-3")
    _sub(downmix, "loro_surround_mix_level", "-3")
    _sub(downmix, "ltrt_center_mix_level", "-3")
    _sub(downmix, "ltrt_surround_mix_level", "-3")
    _sub(downmix, "preferred_downmix_mode", preferred_downmix_mode)

    trims = _sub(encode, "custom_trims")
    _sub(trims, "surround_trim_5_1", 0)
    _sub(trims, "height_trim_5_1", -3)

    _sub(encode, "custom_dialnorm", dialogue_level)
    if use_7_1:
        _sub(encode, "encoding_backend", "atmosprocessor")
        _sub(encode, "encoder_mode", "bluray")

    # Output
    ec3 = _sub(_sub(root, "output"), "ec3", version="1")
    _sub(ec3, "file_name", ec3_file)
    _sub(_sub(_sub(ec3, "storage"), "local"), "path", output_dir)

    # Misc
    temp_dir = _sub(_sub(root, "misc"), "temp_dir")
    _sub(temp_dir, "clean_temp", "true")
    _sub(temp_dir, "path", output_dir)

    with open(xml_path, "w", encoding="utf-8") as f:
        f.write(_prettify(root))
    return xml_path


# ---------------------------------------------------------------------
# TrueHD stream analysis (Atmos required)
# ---------------------------------------------------------------------

@dataclass
class StreamInfo:
    atmos_flag: str                       # "true" / "false"
    last_presentation_num: Optional[int]
    last_dialogue_level: int              # capped to >= -31, or 0 if disabled


def analyze_stream(truehdd_exec: str, input_path: str, disable_dbfs: bool) -> StreamInfo:
    result = subprocess.run(
        [truehdd_exec, "info", input_path],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        check=True, creationflags=_NO_WINDOW,
    )
    lines = result.stdout.splitlines()

    atmos_flag = "false"
    for line in lines:
        m = RE_ATMOS_FLAG.search(line)
        if m:
            atmos_flag = m.group(1).lower()
            break

    # A presentation block looks like:
    #   Presentation 3
    #     Presentation type   Independent      <- must NOT reset the current presentation
    #     Dialogue Level      -31 dBFS
    # The last presentation that reports a dialogue level is the one we use.
    current_presentation: Optional[int] = None
    last_presentation: Optional[int] = None
    last_dialogue_level = -31

    for line in lines:
        m = RE_PRESENTATION_HEADER.match(line)
        if m:
            current_presentation = int(m.group(1))
            continue

        if current_presentation is not None and not disable_dbfs:
            d = RE_DIALOGUE_LEVEL.search(line)
            if d:
                last_presentation = current_presentation
                last_dialogue_level = max(int(d.group(1)), -31)

    if disable_dbfs:
        last_dialogue_level = 0

    return StreamInfo(atmos_flag, last_presentation, last_dialogue_level)


# ---------------------------------------------------------------------
# DTS:X input (ffmpeg)
# ---------------------------------------------------------------------

@dataclass
class DtsInfo:
    description: str                 # ffmpeg's audio stream line, e.g. "dts (DTS-HD MA + DTS:X), 48000 Hz, 7.1.4, s32p (24 bit)"
    sample_rate: int
    layout: str                      # e.g. "7.1.4"
    channel_names: List[str]         # empty when ffmpeg does not name the channels
    duration: float                  # seconds, 0 if unknown


# Named layouts ffmpeg may print for DTS streams -> channel names.
_FF_LAYOUTS = {
    "7.1.4": list(DTSX_CHANNELS),
    "7.1": ["FL", "FR", "FC", "LFE", "BL", "BR", "SL", "SR"],
    "7.1(wide)": ["FL", "FR", "FC", "LFE", "BL", "BR", "FLC", "FRC"],
    "7.1(wide-side)": ["FL", "FR", "FC", "LFE", "FLC", "FRC", "SL", "SR"],
    "5.1(side)": ["FL", "FR", "FC", "LFE", "SL", "SR"],
    "5.1": ["FL", "FR", "FC", "LFE", "BL", "BR"],
    "stereo": ["FL", "FR"],
}


def ffmpeg_version(ffmpeg: str) -> str:
    try:
        res = subprocess.run([ffmpeg, "-hide_banner", "-version"], capture_output=True, text=True,
                             timeout=30, encoding="utf-8", errors="replace", creationflags=_NO_WINDOW)
        first = (res.stdout or "").strip().splitlines()
        return first[0] if first else "unknown"
    except Exception:
        return "unknown"


def ffmpeg_has_encoder(ffmpeg: str, name: str) -> bool:
    try:
        res = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True,
                             timeout=30, encoding="utf-8", errors="replace", creationflags=_NO_WINDOW)
    except Exception:
        return False
    return any(line.split()[1:2] == [name] for line in (res.stdout or "").splitlines() if line.strip())


def analyze_dts(ffmpeg: str, input_path: str) -> DtsInfo:
    """Reads ffmpeg's stream summary (ffmpeg -i). ffmpeg exits non-zero here because no output is given."""
    res = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostdin", "-i", input_path],
        capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=_NO_WINDOW,
    )
    text = res.stderr or ""
    audio = RE_FF_AUDIO.search(text)
    if not audio:
        tail = text.strip().splitlines()
        raise EncodeError("ffmpeg found no audio stream in the input"
                          + (f": {tail[-1]}" if tail else ""))
    description = audio.group(1).strip()

    sample_rate, layout = 0, ""
    m = RE_FF_RATE_LAYOUT.search(description)
    if m:
        sample_rate, layout = int(m.group(1)), m.group(2).strip()

    if layout in _FF_LAYOUTS:
        names = _FF_LAYOUTS[layout]
    elif "+" in layout:
        names = [n.strip() for n in layout.split("+")]
    else:
        names = []          # "12 channels" etc.: ffmpeg did not name them

    duration = 0.0
    d = RE_FF_DURATION.search(text)
    if d:
        duration = int(d.group(1)) * 3600 + int(d.group(2)) * 60 + float(d.group(3))

    return DtsInfo(description, sample_rate, layout, names, duration)


def write_damf_714(output_dir: str, hex_id: str, warp_mode: str) -> Tuple[str, str]:
    """
    Writes <hex_id>.atmos and <hex_id>.atmos.metadata for a 14 channel
    <hex_id>.atmos.audio laid out like truehdd's --bed-conform output:

        ID 0..9   bed   L R C LFE Lss Rss Lrs Rrs Lts Rts   (7.1 floor as decoded,
                  Lts/Rts silent: DEE wants every audio channel in the presentation)
        ID 10..13 static objects at the 7.1.4 height speaker positions
                  TFL [-1, 1, 1]  TFR [1, 1, 1]  TBL [-1, -1, 1]  TBR [1, -1, 1]

    DAMF positions: x -1 left .. 1 right, y 1 front .. -1 back, z 0 floor .. 1 top.
    Optional event fields (binauralRenderMode, headTrackMode, dialog, music) are left out:
    DEE 5.2.1 rejects binauralRenderMode 'off'.
    """
    bed = [("L", 0), ("R", 1), ("C", 2), ("LFE", 3), ("Lss", 4), ("Rss", 5), ("Lrs", 6), ("Rrs", 7),
           ("Lts", 8), ("Rts", 9)]
    heights = [(10, "[-1, 1, 1]"), (11, "[1, 1, 1]"), (12, "[-1, -1, 1]"), (13, "[1, -1, 1]")]

    atmos_lines = [
        "version: 0.5.1",
        "presentations:",
        "  - type: home",
        "    simplified: false",
        f"    metadata: {hex_id}.atmos.metadata",
        f"    audio: {hex_id}.atmos.audio",
        "    offset: 0.0",
        "    fps: 24",
        "    creationTool: Atmos-Encoder-DTSX",
        "    creationToolVersion: 0.1.0",
        f"    warpMode: {warp_mode}",
        "    bedInstances:",
        "      - channels:",
    ]
    for name, ch_id in bed:
        atmos_lines += [f"          - channel: {name}", f"            ID: {ch_id}"]
    atmos_lines.append("    objects:")
    for obj_id, _ in heights:
        atmos_lines.append(f"      - ID: {obj_id}")

    meta_lines = ["sampleRate: 48000", "events:"]
    for _, ch_id in bed:
        meta_lines += [
            f"  - ID: {ch_id}",
            "    samplePos: 0",
            "    active: true",
            "    importance: 1",
            "    gain: 0",
            "    rampLength: 0",
            "    trimBypass: false",
        ]
    for obj_id, pos in heights:
        meta_lines += [
            f"  - ID: {obj_id}",
            "    samplePos: 0",
            "    active: true",
            f"    pos: {pos}",
            "    snap: false",
            "    elevation: true",
            "    zones: all",
            "    size: 0",
            "    importance: 1",
            "    gain: 0",
            "    rampLength: 0",
            "    trimBypass: false",
            "    screenFactor: 0",
            "    depthFactor: 0.25",
        ]

    atmos_abs = os.path.join(output_dir, f"{hex_id}.atmos")
    meta_abs = os.path.join(output_dir, f"{hex_id}.atmos.metadata")
    with open(atmos_abs, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(atmos_lines) + "\n")
    with open(meta_abs, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(meta_lines) + "\n")
    return atmos_abs, meta_abs


# ---------------------------------------------------------------------
# Run id / artifact handling
# ---------------------------------------------------------------------

def compute_run_ids(input_path: str) -> Tuple[str, str]:
    base_name = os.path.splitext(os.path.basename(input_path))[0]
    hex_id = hashlib.md5(base_name.encode("utf-8")).hexdigest()[:6]
    return base_name, hex_id


def _find_artifact(folder: str, ext: str, prefix: Optional[str] = None) -> Optional[str]:
    if not os.path.isdir(folder):
        return None
    for name in os.listdir(folder):
        low = name.lower()
        if low.endswith(ext) and (prefix is None or low.startswith(prefix.lower())):
            return os.path.join(folder, name)
    return None


def normalize_atmos_artifacts_to_hex(hex_id: str, work_dir: str) -> Tuple[str, str, str]:
    exts = (".atmos", ".atmos.audio", ".atmos.metadata")
    targets = {ext: os.path.join(OUTPUT_DIR, f"{hex_id}{ext}") for ext in exts}

    sources = {}
    for ext in exts:
        # work_dir belongs to this run only; OUTPUT_DIR is shared, so match on the run id there.
        sources[ext] = _find_artifact(work_dir, ext) or _find_artifact(OUTPUT_DIR, ext, prefix=hex_id)

    missing = [ext for ext, src in sources.items() if src is None]
    if missing:
        raise EncodeError(
            f"Missing Atmos artifacts: {', '.join(missing)} (searched in: {work_dir} and {OUTPUT_DIR})"
        )

    for ext, src in sources.items():
        if os.path.abspath(src) != os.path.abspath(targets[ext]):
            safe_copy_or_move(src, targets[ext])

    return targets[".atmos"], targets[".atmos.audio"], targets[".atmos.metadata"]


# ---------------------------------------------------------------------
# Encoder
# ---------------------------------------------------------------------

class Encoder:
    """
    One encode run. Call run() (blocking, intended for a worker thread);
    call cancel() from any thread to stop it.
    """

    def __init__(self, options: EncodeOptions, log: Optional[LogFn] = None,
                 progress: Optional[ProgressFn] = None):
        self.opts = options
        self._log = log or (lambda level, msg: None)
        self._progress = progress or (lambda stage, pct, detail: None)
        self._cancel = threading.Event()
        self._proc: Optional[subprocess.Popen] = None
        self._proc_lock = threading.Lock()
        self._step = 0
        self._steps_total = 0
        self._pre_steps = 0      # steps done before the decode (MKV extraction)
        self._last_emit = 0.0

    # ---- control ------------------------------------------------------

    def log(self, level: str, msg: str) -> None:
        self._log(level, msg)

    def cancel(self) -> None:
        self._cancel.set()
        with self._proc_lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def _check_cancel(self) -> None:
        if self._cancel.is_set():
            raise EncodeCancelled()

    # ---- progress -----------------------------------------------------

    def _emit(self, stage: str, percent: Optional[float], start: float,
              extra: str = "", force: bool = False) -> None:
        now = time.time()
        if not force and percent is not None and percent < 100 and now - self._last_emit < 0.1:
            return
        self._last_emit = now
        elapsed = now - start
        parts = [f"elapsed {format_time(elapsed)}"]
        if percent is not None:
            percent = max(0.0, min(100.0, percent))
            parts.append(f"remaining {format_time(estimate_remaining(elapsed, percent))}")
        if extra:
            parts.append(extra)
        label = f"[{self._step}/{self._steps_total}] {stage}" if self._step else stage
        self._progress(label, percent, ", ".join(parts))

    def _begin_step(self, stage: str, percent: Optional[float] = None) -> float:
        self._step += 1
        start = time.time()
        self._emit(stage, percent, start, force=True)
        return start

    # ---- subprocess runner -------------------------------------------

    def _run(self, cmd: List[str], on_line: Callable[[str], bool],
             cwd: Optional[str] = None) -> Tuple[int, List[str]]:
        """
        Runs cmd with stdout+stderr merged and streamed line by line.
        on_line returns True when it consumed the line as progress; every
        other line is kept in a short tail that is shown if the tool fails.
        """
        self._check_cancel()
        tail: deque = deque(maxlen=12)
        proc = subprocess.Popen(
            cmd, cwd=cwd, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            bufsize=0, creationflags=_NO_WINDOW,
        )
        with self._proc_lock:
            self._proc = proc
        try:
            for line in _iter_lines(proc.stdout):
                if not on_line(line):
                    tail.append(line)
            proc.wait()
        finally:
            with self._proc_lock:
                self._proc = None
            if proc.poll() is None:
                proc.kill()
            if proc.stdout:
                proc.stdout.close()
        self._check_cancel()
        return proc.returncode, list(tail)

    def _fail(self, what: str, returncode: int, tail: List[str]) -> None:
        for line in tail:
            self.log("error", f"  {line}")
        raise EncodeError(f"{what} failed with exit code {returncode}")

    # ---- workflow steps ----------------------------------------------

    def _log_settings(self, stream: StreamInfo, hex_id: str) -> None:
        o = self.opts
        self.log("info", f"Run ID: {hex_id}")
        if o.atmos_mode in ("5.1", "both"):
            self.log("info", f"Atmos 5.1 bitrate: {o.bitrate_5_1} kbps")
        if o.atmos_mode in ("7.1", "both"):
            self.log("info", f"Atmos 7.1 bitrate: {o.bitrate_7_1} kbps")
        self.log("info", f"Dialogue level: {stream.last_dialogue_level} dB | "
                         f"Dialogue intelligence: {o.dialogue_intelligence} | DRC: {o.drc}")
        self.log("info", f"Preferred downmix: {o.preferred_downmix} | Warp mode: {o.warp_mode}")
        if stream.last_presentation_num is not None:
            self.log("info", f"Last presentation: {stream.last_presentation_num}")

    def _decode(self, tools: Tools, input_abs: str, stream: StreamInfo,
                work_dir: str, hex_id: str) -> None:
        cmd = [
            tools.truehdd, "decode",
            "--loglevel", "off",
            "--progress", input_abs,
            "--output-path", hex_id,
            "--bed-conform",
        ]
        if self.opts.warp_mode:
            cmd += ["--warp-mode", self.opts.warp_mode]
        if stream.last_presentation_num is not None:
            cmd += ["--presentation", str(stream.last_presentation_num)]

        stage = "Decoding TrueHD Atmos (truehdd)"
        self.log("info", "Starting TrueHDD Atmos decode...")
        start = self._begin_step(stage)

        def on_line(line: str) -> bool:
            m = RE_PERCENT.search(line)
            if m:
                self._emit(stage, float(m.group(1)), start)
                return True
            return False

        rc, tail = self._run(cmd, on_line, cwd=OUTPUT_DIR)
        if rc != 0:
            self._fail("Decoding (truehdd)", rc, tail)
        self._emit(stage, 100.0, start, force=True)

        atmos_abs, _, _ = normalize_atmos_artifacts_to_hex(hex_id, work_dir)
        if transform_atmos_file_inplace(atmos_abs, self.opts.warp_mode):
            self.log("ok", "The Atmos file was successfully transformed.")
        else:
            self.log("info", "No changes were made to the Atmos file.")

    def _run_ffmpeg(self, cmd: List[str], stage: str, duration: float, what: str) -> None:
        """Runs ffmpeg with -progress pipe:1 and turns out_time into a percentage."""
        start = self._begin_step(stage, 0.0 if duration > 0 else None)

        def on_line(line: str) -> bool:
            m = RE_FF_OUT_TIME.match(line)
            if m:
                if duration > 0:
                    self._emit(stage, int(m.group(1)) / 1e6 / duration * 100.0, start)
                return True
            # the other -progress key=value lines are noise
            return bool(re.match(r"^[a-z_0-9]+=\S*$", line))

        rc, tail = self._run(cmd, on_line)
        if rc != 0:
            self._fail(what, rc, tail)
        self._emit(stage, 100.0, start, force=True)

    def _decode_dts(self, ffmpeg: str, input_abs: str, info: DtsInfo, hex_id: str) -> None:
        """
        DTS:X 7.1.4 -> Atmos master file set (<hex_id>.atmos / .atmos.audio / .atmos.metadata).
        The channels are picked by name, so ffmpeg never downmixes; anything other than the
        twelve 7.1.4 channels makes the pan filter fail instead of encoding something wrong.
        """
        audio_abs = os.path.join(OUTPUT_DIR, f"{hex_id}.atmos.audio")
        pan = ("pan=14 channels|c0=FL|c1=FR|c2=FC|c3=LFE|c4=SL|c5=SR|c6=BL|c7=BR|c8=0*FL|c9=0*FL"
               "|c10=TFL|c11=TFR|c12=TBL|c13=TBR")
        cmd = [
            ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-nostats",
            "-progress", "pipe:1", "-y",
            "-i", input_abs,
            "-map", "0:a:0", "-vn", "-sn", "-dn",
            "-af", pan,
            "-ar", "48000",
            "-c:a", "pcm_s24be", "-f", "caf", audio_abs,
        ]
        if info.sample_rate and info.sample_rate != 48000:
            self.log("warn", f"Source is {info.sample_rate} Hz; resampling to 48000 Hz for DEE.")
        self.log("info", "Starting DTS:X decode (ffmpeg, 7.1.4 -> 24-bit PCM)...")
        self._run_ffmpeg(cmd, "Decoding DTS:X 7.1.4 (ffmpeg)", info.duration, "Decoding (ffmpeg)")
        if not os.path.isfile(audio_abs) or os.path.getsize(audio_abs) < 1024:
            raise EncodeError("ffmpeg finished but the decoded audio is missing or empty")

        write_damf_714(OUTPUT_DIR, hex_id, self.opts.warp_mode)
        self.log("ok", "Atmos master file set written (7.1 bed + 4 static height objects).")

    def _encode_opus(self, ffmpeg: str, input_abs: str, info: DtsInfo, base_name: str) -> str:
        """Experimental: DTS:X 7.1.4 -> 12 channel Opus (mapping family 255, one mono stream per channel)."""
        o = self.opts
        final_name = f"{base_name}_opus_7_1_4.opus"
        final_abs = os.path.join(OUTPUT_DIR, final_name)
        cmd = [
            ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-nostats",
            "-progress", "pipe:1", "-y",
            "-i", input_abs,
            "-map", "0:a:0", "-vn", "-sn", "-dn",
            "-ar", "48000",
            "-c:a", "libopus", "-b:a", f"{o.bitrate_5_1}k", "-vbr", "on",
            "-application", "audio", "-mapping_family", "255",
            final_abs,
        ]
        self.log("info", f"Opus bitrate: {o.bitrate_5_1} kbps (12 channels, "
                         f"~{o.bitrate_5_1 // 12} kbps each)")
        self.log("info", "Opus channel order: " + " ".join(DTSX_CHANNELS)
                 + " (mapping family 255 stores no channel layout)")
        self.log("info", "Starting Opus 7.1.4 encoding (experimental)...")
        self._run_ffmpeg(cmd, "Encoding Opus 7.1.4 (ffmpeg/libopus)", info.duration, "Opus encode (ffmpeg)")
        if not os.path.isfile(final_abs):
            raise EncodeError(f"ffmpeg finished but did not write {final_name}")
        self.log("ok", f"Saved: {final_name}")
        return final_abs

    def _run_dee(self, tools: Tools, xml_abs: str, stage: str, dialnorm: int) -> None:
        start = self._begin_step(stage, 0.0)
        extra = f"dialnorm {dialnorm} dB"

        def on_line(line: str) -> bool:
            m = RE_DEE_PROGRESS.search(line)
            if m:
                self._emit(stage, float(m.group(1)), start, extra)
                return True
            return False

        rc, tail = self._run([tools.dee, "-x", xml_abs], on_line)
        if rc != 0:
            self._fail("DEE", rc, tail)
        self._emit(stage, 100.0, start, extra, force=True)

    def _run_fix(self, tools: Tools, src: str, dst: str) -> None:
        stage = "Fixing 7.1 channel layout"
        self.log("info", "Running eac3_7.1_atmos_fix...")
        self._begin_step(stage)
        rc, tail = self._run([tools.eac3_fix, "-i", src, "-o", dst], lambda line: False)
        if rc != 0:
            self._fail("eac3_7.1_atmos_fix", rc, tail)

    def _encode_variant(self, tools: Tools, stream: StreamInfo, hex_id: str, base_name: str,
                        label: str, bitrate: int, use_7_1: bool, cleanup_xml: List[str]) -> str:
        o = self.opts
        tag = label.replace(".", "_")
        out_name = f"{hex_id}_atmos_{tag}.eac3"
        xml_abs = os.path.join(OUTPUT_DIR, f"{hex_id}_encode_atmos_{tag}.xml")
        cleanup_xml.append(xml_abs)

        self.log("info", f"Creating Atmos {label} XML...")
        dee_dir = dee_safe_dir(OUTPUT_DIR)
        if " " in dee_dir:
            self.log("warn", f"The output folder has spaces and no short name; DEE may not find "
                             f"its files: {OUTPUT_DIR}")
        write_dee_xml(
            output_dir=dee_dir,
            atmos_file=f"{hex_id}.atmos",
            ec3_file=out_name,
            data_rate=bitrate,
            xml_path=xml_abs,
            drc_profile=o.drc,
            dialogue_intelligence=o.dialogue_intelligence,
            dialogue_level=stream.last_dialogue_level,
            preferred_downmix_mode=o.preferred_downmix,
            use_7_1=use_7_1,
        )
        if not os.path.isfile(xml_abs):
            raise EncodeError(f"XML was not created where expected: {xml_abs}")

        self.log("info", f"Starting Atmos {label} encoding...")
        self._run_dee(tools, xml_abs, f"Encoding Atmos {label} (DEE)", stream.last_dialogue_level)

        produced = os.path.join(OUTPUT_DIR, out_name)
        if not os.path.isfile(produced):
            raise EncodeError(f"DEE finished but did not write {out_name}")

        if use_7_1:
            fixed = os.path.join(OUTPUT_DIR, f"{hex_id}_atmos_7_1_fix.eac3")
            self._run_fix(tools, produced, fixed)
            if not os.path.isfile(fixed):
                raise EncodeError("eac3_7.1_atmos_fix finished but did not write its output")
            _remove_quiet(produced)
            produced = fixed

        final_name = f"{base_name}_atmos_{tag}.eac3"
        final_abs = os.path.join(OUTPUT_DIR, final_name)
        safe_rename(produced, final_abs)
        self.log("ok", f"Saved: {final_name}")
        return final_abs

    # ---- main entry ---------------------------------------------------

    def run(self) -> List[str]:
        """Runs the whole pipeline. Returns the list of finished .eac3 (or .opus) files."""
        o = self.opts
        if o.atmos_mode not in ATMOS_MODES:
            raise EncodeError(f"Invalid Atmos mode: {o.atmos_mode}")
        if o.output_codec not in OUTPUT_CODECS:
            raise EncodeError(f"Invalid output codec: {o.output_codec}")

        os.makedirs(OUTPUT_DIR, exist_ok=True)

        kind = input_kind(o.input_path)
        if kind != "mkv":
            return self._run_source(kind)

        # MKV: extract the chosen track to a raw .thd / .dts, then run the normal route on it.
        extracted, kind = self._extract_mkv_track()
        self.opts = dataclasses.replace(o, input_path=extracted)
        try:
            return self._run_source(kind)
        finally:
            self.opts = o
            if not o.keep_intermediate:
                _remove_quiet(extracted)

    def _run_source(self, kind: Optional[str]) -> List[str]:
        o = self.opts
        if kind == "dts":
            return self._run_dts()
        if o.output_codec != "atmos":
            raise EncodeError("Opus output is only available for DTS:X input.")

        tools = Tools.load(o.atmos_mode, self.log)

        input_abs = os.path.abspath(o.input_path)
        if not os.path.isfile(input_abs):
            raise EncodeError(f"Input must be a file: {input_abs}")
        if kind != "truehd":
            raise EncodeError("Unsupported file type. Provide .thd / .mlp (Atmos) or .dts (DTS:X).")

        base_name, hex_id = compute_run_ids(input_abs)
        work_dir = os.path.join(OUTPUT_DIR, hex_id)
        os.makedirs(work_dir, exist_ok=True)

        want_51 = o.atmos_mode in ("5.1", "both")
        want_71 = o.atmos_mode in ("7.1", "both")
        self._steps_total = self._pre_steps + 1 + (1 if want_51 else 0) + (2 if want_71 else 0)
        self._step = self._pre_steps

        self.log("info", "Analyzing TrueHD stream...")
        self._emit("Analyzing TrueHD stream", None, time.time(), force=True)
        self._check_cancel()
        try:
            stream = analyze_stream(tools.truehdd, input_abs, o.disable_dbfs)
        except subprocess.CalledProcessError as e:
            detail = (e.stderr or "").strip().splitlines()
            raise EncodeError(f"truehdd info failed (exit {e.returncode})"
                              + (f": {detail[-1]}" if detail else ""))
        if stream.atmos_flag != "true":
            raise EncodeError("Input is not Dolby Atmos. This tool only supports Atmos streams.")

        self._log_settings(stream, hex_id)
        self._decode(tools, input_abs, stream, work_dir, hex_id)
        return self._encode_outputs(tools, stream, hex_id, base_name, work_dir)

    def _extract_mkv_track(self) -> Tuple[str, str]:
        """Extracts the selected TrueHD/DTS track of an MKV (mkvextract if set, else ffmpeg)."""
        o = self.opts
        mkv_abs = os.path.abspath(o.input_path)
        if not os.path.isfile(mkv_abs):
            raise EncodeError(f"Input must be a file: {mkv_abs}")

        self.log("info", "Reading MKV audio tracks...")
        tracks = list_mkv_tracks(o.ffmpeg_path, mkv_abs)
        if not tracks:
            raise EncodeError("The MKV has no TrueHD or DTS audio track.")
        if o.mkv_track is None:
            track = tracks[0]
            self.log("info", "No track chosen; using the first TrueHD/DTS track.")
        else:
            match = [t for t in tracks if t.index == o.mkv_track]
            if not match:
                raise EncodeError(f"Track #{o.mkv_track} is not a TrueHD or DTS track of this MKV.")
            track = match[0]
        self.log("info", f"MKV track: {track.label}")

        if track.kind == "dts" and o.output_codec == "atmos":
            Tools.load(o.atmos_mode, self.log, source="dts")     # fail before a long extraction
        elif track.kind == "truehd":
            if o.output_codec != "atmos":
                raise EncodeError("Opus output is only available for DTS:X input.")
            Tools.load(o.atmos_mode, self.log)

        base = os.path.splitext(os.path.basename(mkv_abs))[0]
        ext = ".thd" if track.kind == "truehd" else ".dts"
        out_abs = os.path.join(OUTPUT_DIR, f"{base}_track{track.index}{ext}")

        self._pre_steps = 1
        self._steps_total = 1
        self._step = 0
        stage = f"Extracting MKV track #{track.index}"
        mkvextract = resolve_mkvextract(o.mkvtoolnix_path)
        if o.mkvtoolnix_path.strip() and not mkvextract:
            raise EncodeError(f"mkvextract not found in the MKVToolNix setting: {o.mkvtoolnix_path}")

        if mkvextract:
            self.log("info", f"Extracting with mkvextract: {mkvextract}")
            start = self._begin_step(stage, 0.0)

            def on_line(line: str) -> bool:
                m = RE_PERCENT.search(line)
                if m and "progress" in line.lower():
                    self._emit(stage, float(m.group(1)), start)
                    return True
                return False

            rc, tail = self._run([mkvextract, mkv_abs, "tracks", f"{track.index}:{out_abs}"], on_line)
            if rc not in (0, 1):            # 1 = finished with warnings
                self._fail("mkvextract", rc, tail)
            self._emit(stage, 100.0, start, force=True)
        else:
            ffmpeg = resolve_ffmpeg(o.ffmpeg_path)
            if not ffmpeg:
                raise EncodeError("ffmpeg not found. MKV input needs ffmpeg (or set MKVToolNix).")
            self.log("info", "Extracting with ffmpeg (stream copy)...")
            duration = 0.0
            probe = subprocess.run([ffmpeg, "-hide_banner", "-nostdin", "-i", mkv_abs], capture_output=True,
                                   text=True, encoding="utf-8", errors="replace", creationflags=_NO_WINDOW)
            d = RE_FF_DURATION.search(probe.stderr or "")
            if d:
                duration = int(d.group(1)) * 3600 + int(d.group(2)) * 60 + float(d.group(3))
            cmd = [
                ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-nostats",
                "-progress", "pipe:1", "-y",
                "-i", mkv_abs, "-map", f"0:{track.index}", "-c", "copy",
                "-f", "truehd" if track.kind == "truehd" else "dts", out_abs,
            ]
            self._run_ffmpeg(cmd, stage, duration, "Extracting (ffmpeg)")

        if not os.path.isfile(out_abs) or os.path.getsize(out_abs) == 0:
            raise EncodeError("Extraction finished but the track file is missing or empty")
        self.log("ok", f"Extracted: {os.path.basename(out_abs)}")
        return out_abs, track.kind

    def _run_dts(self) -> List[str]:
        """DTS:X (DTS-HD MA + DTS:X, decoded by ffmpeg to 7.1.4) -> DEE Atmos, or Opus 7.1.4."""
        o = self.opts
        input_abs = os.path.abspath(o.input_path)
        if not os.path.isfile(input_abs):
            raise EncodeError(f"Input must be a file: {input_abs}")

        ffmpeg = resolve_ffmpeg(o.ffmpeg_path)
        if not ffmpeg:
            raise EncodeError("ffmpeg not found. Set the ffmpeg path (ffmpeg.exe or its folder) "
                              "for DTS:X input." if o.ffmpeg_path else
                              "ffmpeg not found on PATH. Set the ffmpeg path for DTS:X input.")
        self.log("info", f"ffmpeg: {ffmpeg}")
        self.log("info", ffmpeg_version(ffmpeg))

        use_opus = o.output_codec == "opus"
        tools = None if use_opus else Tools.load(o.atmos_mode, self.log, source="dts")
        if use_opus and not ffmpeg_has_encoder(ffmpeg, "libopus"):
            raise EncodeError("This ffmpeg build has no libopus encoder.")

        self.log("info", "Analyzing DTS:X stream...")
        self._emit("Analyzing DTS:X stream", None, time.time(), force=True)
        self._check_cancel()
        info = analyze_dts(ffmpeg, input_abs)
        self.log("info", f"Stream: {info.description}")
        if "dts" not in info.description.lower():
            raise EncodeError("The first audio stream is not DTS.")
        if sorted(info.channel_names) != sorted(DTSX_CHANNELS):
            raise EncodeError(
                f"ffmpeg decodes this stream as '{info.layout or 'unknown'}', not 7.1.4. "
                "Either the file has no DTS:X height channels, or this ffmpeg is older than "
                "the DTS:X height decoding change (commit 1191609d387b, Oct 2026).")
        if "dts:x" not in info.description.lower():
            self.log("warn", "ffmpeg does not label the stream DTS:X, but it decodes to 7.1.4; continuing.")
        self.log("ok", "DTS:X 7.1.4 stream detected (FL FR FC LFE BL BR SL SR TFL TFR TBL TBR).")

        base_name, hex_id = compute_run_ids(input_abs)
        self._step = self._pre_steps

        if use_opus:
            self._steps_total = self._pre_steps + 1
            self.log("info", f"Run ID: {hex_id}")
            self.log("warn", "Opus 7.1.4 is experimental: 12 discrete channels, no standard layout.")
            return [self._encode_opus(ffmpeg, input_abs, info, base_name)]

        work_dir = os.path.join(OUTPUT_DIR, hex_id)
        os.makedirs(work_dir, exist_ok=True)
        want_51 = o.atmos_mode in ("5.1", "both")
        want_71 = o.atmos_mode in ("7.1", "both")
        self._steps_total = self._pre_steps + 1 + (1 if want_51 else 0) + (2 if want_71 else 0)

        # DTS carries no Dolby dialnorm: -31 leaves playback level untouched (0 if DBFS is disabled).
        stream = StreamInfo("true", None, 0 if o.disable_dbfs else -31)
        self._log_settings(stream, hex_id)
        self._decode_dts(ffmpeg, input_abs, info, hex_id)
        return self._encode_outputs(tools, stream, hex_id, base_name, work_dir)

    def _encode_outputs(self, tools: Tools, stream: StreamInfo, hex_id: str,
                        base_name: str, work_dir: str) -> List[str]:
        """DEE encode(s) from <hex_id>.atmos, then optional cleanup of the intermediate files."""
        o = self.opts
        want_51 = o.atmos_mode in ("5.1", "both")
        want_71 = o.atmos_mode in ("7.1", "both")

        outputs: List[str] = []
        cleanup_xml: List[str] = []
        try:
            if want_51:
                outputs.append(self._encode_variant(tools, stream, hex_id, base_name, "5.1",
                                                    o.bitrate_5_1, False, cleanup_xml))
            if want_71:
                outputs.append(self._encode_variant(tools, stream, hex_id, base_name, "7.1",
                                                    o.bitrate_7_1, True, cleanup_xml))
        finally:
            for xml_abs in cleanup_xml:
                _remove_quiet(xml_abs)

        if not o.keep_intermediate:
            for ext in (".atmos", ".atmos.audio", ".atmos.metadata"):
                _remove_quiet(os.path.join(OUTPUT_DIR, f"{hex_id}{ext}"))
            try:
                os.rmdir(work_dir)
            except OSError:
                pass
            self.log("info", "Intermediate Atmos files removed.")

        return outputs


# ---------------------------------------------------------------------
# Optional command line (same options as the old main.py)
# ---------------------------------------------------------------------

def main_cli(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="TrueHD Atmos / DTS:X -> DDP Atmos (DEE workflow)")
    p.add_argument("-i", "--input", required=True,
                   help="Input TrueHD/MLP file (.thd/.mlp, Atmos required), DTS:X file (.dts) or MKV")
    p.add_argument("-am", "--atmos-mode", choices=ATMOS_MODES, default="both")
    p.add_argument("-ba", "--bitrate-atmos-5-1", type=int, choices=BITRATES_5_1, default=1024)
    p.add_argument("-b7", "--bitrate-atmos-7-1", type=int, choices=BITRATES_7_1, default=1536)
    p.add_argument("-d", "--drc", choices=DRC_PROFILES, default="none")
    p.add_argument("-di", "--dialogue-intelligence", choices=("true", "false"), default="true")
    p.add_argument("-nd", "--disable-dbfs", action="store_true")
    p.add_argument("-pd", "--preferred-downmix-mode", choices=DOWNMIX_MODES, default="not_indicated")
    p.add_argument("-w", "--warp-mode", choices=WARP_MODES, default="normal")
    p.add_argument("--no-keep", action="store_true", help="Delete intermediate Atmos files when done")
    p.add_argument("--ffmpeg", default=None,
                   help="ffmpeg.exe (or its folder) for DTS:X input; default from settings.ini, then PATH")
    p.add_argument("-t", "--track", type=int, default=None,
                   help="MKV only: stream index of the TrueHD/DTS track (default: first one)")
    p.add_argument("--mkvtoolnix", default=None,
                   help="MKV only: mkvextract.exe or its folder; default from settings.ini, else ffmpeg extracts")
    p.add_argument("-c", "--codec", choices=OUTPUT_CODECS, default="atmos",
                   help="DTS:X only: 'opus' = experimental 7.1.4 Opus at the 5.1 bitrate")
    args = p.parse_args(argv)

    opts = EncodeOptions(
        input_path=args.input,
        atmos_mode=args.atmos_mode,
        bitrate_5_1=args.bitrate_atmos_5_1,
        bitrate_7_1=args.bitrate_atmos_7_1,
        drc=args.drc,
        dialogue_intelligence=args.dialogue_intelligence,
        disable_dbfs=args.disable_dbfs,
        preferred_downmix=args.preferred_downmix_mode,
        warp_mode=args.warp_mode,
        keep_intermediate=not args.no_keep,
        ffmpeg_path=args.ffmpeg if args.ffmpeg is not None else load_settings()["ffmpeg_path"],
        output_codec=args.codec,
        mkv_track=args.track,
        mkvtoolnix_path=args.mkvtoolnix if args.mkvtoolnix is not None else load_settings()["mkvtoolnix_path"],
    )

    inline = {"active": False}

    def log(level: str, msg: str) -> None:
        if inline["active"]:
            print()
            inline["active"] = False
        print(f"[{level.upper()}] {msg}")

    def progress(stage: str, pct: Optional[float], detail: str) -> None:
        shown = "  ...  " if pct is None else f"{pct:5.1f}%"
        sys.stdout.write(f"\r{stage}: {shown} ({detail})".ljust(110))
        sys.stdout.flush()
        inline["active"] = True

    enc = Encoder(opts, log, progress)
    try:
        enc.run()
    except EncodeCancelled:
        log("warn", "Cancelled.")
        return 1
    except KeyboardInterrupt:
        enc.cancel()
        log("warn", "Cancelled by user.")
        return 1
    except EncodeError as e:
        log("error", str(e))
        return 1
    log("ok", "Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main_cli())
