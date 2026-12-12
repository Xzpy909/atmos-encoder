#!/usr/bin/env python3
"""
main.py - CustomTkinter front end for the Atmos Encoder.

All the real work is done by engine.py; this file only collects the settings,
runs the Encoder in a worker thread and shows progress / log output.

    pip install customtkinter ruamel.yaml
    python main.py
"""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import traceback
from tkinter import filedialog, messagebox
from typing import Optional

import customtkinter as ctk

import engine

LOG_COLORS = {"ok": "#4cd964", "warn": "#ffcc00", "error": "#ff6b6b"}

# DTS:X output choice: label -> engine.OUTPUT_CODECS value
DTS_CODECS = {"Atmos (DEE)": "atmos", "Opus 7.1.4 (experimental)": "opus"}


class App(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title("Atmos Encoder")
        self.geometry("840x960")
        self.minsize(740, 680)

        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.encoder: Optional[engine.Encoder] = None
        self.worker: Optional[threading.Thread] = None
        self.running = False
        self.bar_indeterminate = False

        # settings variables
        self.input_var = ctk.StringVar()
        self.mode_var = ctk.StringVar(value="both")
        self.br51_var = ctk.StringVar(value="1024")
        self.br71_var = ctk.StringVar(value="1536")
        self.drc_var = ctk.StringVar(value="none")
        self.di_var = ctk.StringVar(value="true")
        self.downmix_var = ctk.StringVar(value="not_indicated")
        self.warp_var = ctk.StringVar(value="normal")
        self.nodbfs_var = ctk.BooleanVar(value=False)
        self.keep_var = ctk.BooleanVar(value=True)
        settings = engine.load_settings()
        self.ffmpeg_var = ctk.StringVar(value=settings["ffmpeg_path"])
        self.mkvtoolnix_var = ctk.StringVar(value=settings["mkvtoolnix_path"])
        self.dts_codec_var = ctk.StringVar(value="Atmos (DEE)")
        self.mkv_track: Optional[engine.MkvTrack] = None   # chosen track of the MKV in input_var
        self._mkv_track_path = ""                           # the MKV that choice belongs to

        self._setting_widgets: list = []

        self._build_ui()
        self._on_mode_change()
        self.input_var.trace_add("write", lambda *_: self._on_input_change())
        self.ffmpeg_var.trace_add("write", lambda *_: self._refresh_tools_status())

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(50, self._poll)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(4, weight=1)  # log expands

        # header
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 6))
        header.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(header, text="Atmos Encoder",
                     font=ctk.CTkFont(size=22, weight="bold")).grid(row=0, column=0, sticky="w")
        self.tools_label = ctk.CTkLabel(header, text="", anchor="e")
        self.tools_label.grid(row=0, column=1, sticky="e")

        # input
        card = ctk.CTkFrame(self)
        card.grid(row=1, column=0, sticky="ew", padx=16, pady=6)
        card.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(card, text="Input (.thd / .mlp / .dts)").grid(row=0, column=0, padx=12, pady=(12, 6), sticky="w")
        self.input_entry = ctk.CTkEntry(card, textvariable=self.input_var,
                                        placeholder_text="Select a TrueHD Atmos or DTS:X file...")
        self.input_entry.grid(row=0, column=1, padx=6, pady=(12, 6), sticky="ew")
        self.browse_btn = ctk.CTkButton(card, text="Browse", width=90, command=self._browse)
        self.browse_btn.grid(row=0, column=2, padx=(6, 12), pady=(12, 6))
        ctk.CTkLabel(card, text="FFmpeg (for DTS:X)").grid(row=1, column=0, padx=12, pady=(6, 12), sticky="w")
        self.ffmpeg_entry = ctk.CTkEntry(card, textvariable=self.ffmpeg_var,
                                         placeholder_text="ffmpeg.exe (empty = ffmpeg on PATH)")
        self.ffmpeg_entry.grid(row=1, column=1, padx=6, pady=(6, 12), sticky="ew")
        self.ffmpeg_btn = ctk.CTkButton(card, text="Browse", width=90, command=self._browse_ffmpeg)
        self.ffmpeg_btn.grid(row=1, column=2, padx=(6, 12), pady=(6, 12))
        ctk.CTkLabel(card, text="MKVToolNix (optional)").grid(row=2, column=0, padx=12, pady=(0, 6), sticky="w")
        self.mkvtoolnix_entry = ctk.CTkEntry(card, textvariable=self.mkvtoolnix_var,
                                             placeholder_text="mkvextract.exe for MKV input (empty = ffmpeg extracts)")
        self.mkvtoolnix_entry.grid(row=2, column=1, padx=6, pady=(0, 6), sticky="ew")
        self.mkvtoolnix_btn = ctk.CTkButton(card, text="Browse", width=90, command=self._browse_mkvtoolnix)
        self.mkvtoolnix_btn.grid(row=2, column=2, padx=(6, 12), pady=(0, 6))
        ctk.CTkLabel(card, text="MKV track").grid(row=3, column=0, padx=12, pady=(0, 12), sticky="w")
        self.track_label = ctk.CTkLabel(card, text="-", anchor="w", text_color="gray70")
        self.track_label.grid(row=3, column=1, padx=6, pady=(0, 12), sticky="ew")
        self.track_btn = ctk.CTkButton(card, text="Select", width=90, command=self._select_track)
        self.track_btn.grid(row=3, column=2, padx=(6, 12), pady=(0, 12))
        self._setting_widgets += [self.input_entry, self.browse_btn, self.ffmpeg_entry, self.ffmpeg_btn,
                                  self.mkvtoolnix_entry, self.mkvtoolnix_btn, self.track_btn]

        # settings
        sett = ctk.CTkFrame(self)
        sett.grid(row=2, column=0, sticky="ew", padx=16, pady=6)
        for c in (1, 3):
            sett.grid_columnconfigure(c, weight=1)

        ctk.CTkLabel(sett, text="Output").grid(row=0, column=0, padx=12, pady=(12, 6), sticky="w")
        self.mode_btn = ctk.CTkSegmentedButton(sett, values=list(engine.ATMOS_MODES),
                                               variable=self.mode_var, command=self._on_mode_change)
        self.mode_btn.grid(row=0, column=1, columnspan=3, padx=6, pady=(12, 6), sticky="w")
        self._setting_widgets.append(self.mode_btn)

        self.br51_menu = self._menu(sett, 1, 0, "Atmos 5.1 bitrate (kbps)", self.br51_var,
                                    [str(b) for b in engine.BITRATES_5_1])
        self.br71_menu = self._menu(sett, 1, 2, "Atmos 7.1 bitrate (kbps)", self.br71_var,
                                    [str(b) for b in engine.BITRATES_7_1])
        self._menu(sett, 2, 0, "DRC", self.drc_var, list(engine.DRC_PROFILES))
        self._menu(sett, 2, 2, "Dialogue intelligence", self.di_var, ["true", "false"])
        self._menu(sett, 3, 0, "Preferred downmix", self.downmix_var, list(engine.DOWNMIX_MODES))
        self._menu(sett, 3, 2, "Warp mode", self.warp_var, list(engine.WARP_MODES))

        ctk.CTkLabel(sett, text="DTS:X output").grid(row=4, column=0, padx=12, pady=6, sticky="w")
        self.codec_btn = ctk.CTkSegmentedButton(sett, values=list(DTS_CODECS),
                                                variable=self.dts_codec_var, command=self._on_mode_change)
        self.codec_btn.grid(row=4, column=1, columnspan=3, padx=6, pady=6, sticky="w")
        self._setting_widgets.append(self.codec_btn)

        cb1 = ctk.CTkCheckBox(sett, text="Disable DBFS (dialogue level 0)", variable=self.nodbfs_var)
        cb1.grid(row=5, column=0, columnspan=2, padx=12, pady=(6, 12), sticky="w")
        cb2 = ctk.CTkCheckBox(sett, text="Keep intermediate Atmos files", variable=self.keep_var)
        cb2.grid(row=5, column=2, columnspan=2, padx=12, pady=(6, 12), sticky="w")
        self._setting_widgets += [cb1, cb2]

        # run card
        run = ctk.CTkFrame(self)
        run.grid(row=3, column=0, sticky="ew", padx=16, pady=6)
        run.grid_columnconfigure(0, weight=1)

        btns = ctk.CTkFrame(run, fg_color="transparent")
        btns.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 6))
        self.start_btn = ctk.CTkButton(btns, text="Start encoding", width=150,
                                       font=ctk.CTkFont(weight="bold"), command=self._start)
        self.start_btn.pack(side="left")
        self.cancel_btn = ctk.CTkButton(btns, text="Cancel", width=90, state="disabled",
                                        fg_color="#8b2c2c", hover_color="#a33636", command=self._cancel)
        self.cancel_btn.pack(side="left", padx=8)
        ctk.CTkButton(btns, text="Open output folder", width=150, fg_color="gray30",
                      hover_color="gray40", command=self._open_output).pack(side="right")

        self.stage_label = ctk.CTkLabel(run, text="Idle", anchor="w")
        self.stage_label.grid(row=1, column=0, sticky="ew", padx=14, pady=(6, 0))
        self.bar = ctk.CTkProgressBar(run)
        self.bar.set(0)
        self.bar.grid(row=2, column=0, sticky="ew", padx=14, pady=6)
        self.detail_label = ctk.CTkLabel(run, text="", anchor="w", text_color="gray70")
        self.detail_label.grid(row=3, column=0, sticky="ew", padx=14, pady=(0, 12))

        # log
        self.log_box = ctk.CTkTextbox(self, wrap="word", state="disabled")
        self.log_box.grid(row=4, column=0, sticky="nsew", padx=16, pady=6)
        for level, color in LOG_COLORS.items():
            self.log_box.tag_config(level, foreground=color)

        # footer
        ctk.CTkLabel(
            self, text=f"Binaries folder: {engine.BIN_DIR}   |   Output folder: {engine.OUTPUT_DIR}",
            text_color="gray50", font=ctk.CTkFont(size=11), anchor="w",
        ).grid(row=5, column=0, sticky="ew", padx=16, pady=(0, 10))

    def _menu(self, parent, row: int, col: int, label: str, var, values) -> ctk.CTkOptionMenu:
        title = ctk.CTkLabel(parent, text=label)
        title.grid(row=row, column=col, padx=12, pady=6, sticky="w")
        menu = ctk.CTkOptionMenu(parent, variable=var, values=values, width=170)
        menu.title_label = title
        menu.grid(row=row, column=col + 1, padx=6, pady=6, sticky="w")
        self._setting_widgets.append(menu)
        return menu

    # ------------------------------------------------------------------
    # UI helpers
    # ------------------------------------------------------------------

    def _log(self, level: str, msg: str) -> None:
        self.log_box.configure(state="normal")
        prefix = f"[{level.upper()}] " if level in LOG_COLORS else ""
        self.log_box.insert("end", prefix + msg + "\n", level if level in LOG_COLORS else ())
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _input_path(self) -> str:
        return self.input_var.get().strip().strip('"')

    def _input_kind(self) -> str:
        """'truehd' / 'dts' / 'mkv'; for an MKV, the kind of the chosen track once there is one."""
        kind = engine.input_kind(self._input_path()) or "truehd"
        if kind == "mkv" and self.mkv_track is not None:
            return self.mkv_track.kind
        return kind

    def _output_codec(self) -> str:
        """'opus' only when the input is DTS:X and Opus is picked; TrueHD is always Atmos."""
        if self._input_kind() != "dts":
            return "atmos"
        return DTS_CODECS.get(self.dts_codec_var.get(), "atmos")

    def _refresh_tools_status(self) -> list:
        kind = self._input_kind()
        missing = engine.missing_tools(self.mode_var.get(), kind, self._output_codec())
        is_mkv = engine.input_kind(self._input_path()) == "mkv"
        if (kind == "dts" or is_mkv) and not engine.resolve_ffmpeg(self.ffmpeg_var.get()):
            missing = missing + ["ffmpeg"]
        if missing:
            self.tools_label.configure(text=f"Missing: {', '.join(missing)}",
                                       text_color="#ff6b6b")
        else:
            self.tools_label.configure(text="Binaries OK", text_color="#4cd964")
        return missing

    def _on_mode_change(self, _value: Optional[str] = None) -> None:
        if self.running:
            return
        self.track_btn.configure(state="normal" if engine.input_kind(self._input_path()) == "mkv"
                                 else "disabled")
        mode = self.mode_var.get()
        is_dts = self._input_kind() == "dts"
        opus = self._output_codec() == "opus"
        self.codec_btn.configure(state="normal" if is_dts else "disabled")
        self.mode_btn.configure(state="disabled" if opus else "normal")
        self.br51_menu.configure(state="normal" if opus or mode in ("5.1", "both") else "disabled")
        self.br71_menu.configure(state="normal" if not opus and mode in ("7.1", "both") else "disabled")
        self.br51_menu.title_label.configure(
            text="Opus 7.1.4 bitrate (kbps)" if opus else "Atmos 5.1 bitrate (kbps)")
        self._refresh_tools_status()

    def _set_running(self, running: bool) -> None:
        self.running = running
        self.start_btn.configure(state="disabled" if running else "normal")
        self.cancel_btn.configure(state="normal" if running else "disabled")
        state = "disabled" if running else "normal"
        for w in self._setting_widgets:
            w.configure(state=state)
        if not running:
            self._on_mode_change()  # re-apply bitrate menu states

    def _on_input_change(self) -> None:
        path = self._input_path()
        if path != self._mkv_track_path:
            self.mkv_track = None
            self._mkv_track_path = ""
        is_mkv = engine.input_kind(path) == "mkv"
        self.track_label.configure(text=self.mkv_track.label if self.mkv_track else
                                   ("not selected" if is_mkv else "-"))
        self._on_mode_change()

    def _set_bar(self, percent: Optional[float]) -> None:
        if percent is None:
            if not self.bar_indeterminate:
                self.bar.configure(mode="indeterminate")
                self.bar.start()
                self.bar_indeterminate = True
        else:
            if self.bar_indeterminate:
                self.bar.stop()
                self.bar.configure(mode="determinate")
                self.bar_indeterminate = False
            self.bar.set(max(0.0, min(1.0, percent / 100.0)))

    def _reset_bar(self, value: float = 0.0) -> None:
        if self.bar_indeterminate:
            self.bar.stop()
            self.bar.configure(mode="determinate")
            self.bar_indeterminate = False
        self.bar.set(value)

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def _browse(self) -> None:
        path = filedialog.askopenfilename(
            title="Select TrueHD Atmos, DTS:X or MKV file",
            filetypes=[("TrueHD / MLP / DTS:X / MKV", "*.thd *.mlp *.dts *.dtshd *.mkv *.mka *.mk3d"),
                       ("TrueHD / MLP", "*.thd *.mlp"), ("DTS:X", "*.dts *.dtshd"),
                       ("Matroska", "*.mkv *.mka *.mk3d"), ("All files", "*.*")],
        )
        if path:
            self.input_var.set(os.path.normpath(path))
            if engine.input_kind(path) == "mkv":
                self._select_track()

    def _select_track(self) -> bool:
        """Lists the MKV's TrueHD/DTS tracks and lets the user pick one. True when one was picked."""
        path = self._input_path()
        if engine.input_kind(path) != "mkv" or not os.path.isfile(path):
            return False
        try:
            self.configure(cursor="watch")
            self.update_idletasks()
            tracks = engine.list_mkv_tracks(self.ffmpeg_var.get(), path)
        except engine.EncodeError as e:
            messagebox.showerror("Cannot read MKV", str(e))
            return False
        finally:
            self.configure(cursor="")
        if not tracks:
            messagebox.showerror("No usable track", "This MKV has no TrueHD or DTS audio track.")
            return False

        chosen = TrackDialog(self, os.path.basename(path), tracks, self.mkv_track).result
        if chosen is None:
            return False
        self.mkv_track = chosen
        self._mkv_track_path = path
        self._on_input_change()
        return True

    def _browse_mkvtoolnix(self) -> None:
        exe = [("mkvextract", "mkvextract.exe"), ("All files", "*.*")] if sys.platform.startswith("win") \
            else [("All files", "*")]
        path = filedialog.askopenfilename(title="Select mkvextract (MKVToolNix folder)", filetypes=exe)
        if path:
            self.mkvtoolnix_var.set(os.path.normpath(path))
            self._save_settings()

    def _browse_ffmpeg(self) -> None:
        exe = [("ffmpeg", "ffmpeg.exe"), ("All files", "*.*")] if sys.platform.startswith("win") \
            else [("All files", "*")]
        path = filedialog.askopenfilename(title="Select ffmpeg executable", filetypes=exe)
        if path:
            self.ffmpeg_var.set(os.path.normpath(path))
            self._save_settings()

    def _save_settings(self) -> None:
        try:
            engine.save_settings(self.ffmpeg_var.get().strip().strip('"'),
                                 self.mkvtoolnix_var.get().strip().strip('"'))
        except OSError as e:
            self._log("warn", f"Could not save {engine.SETTINGS_PATH}: {e}")

    def _open_output(self) -> None:
        os.makedirs(engine.OUTPUT_DIR, exist_ok=True)
        if sys.platform.startswith("win"):
            os.startfile(engine.OUTPUT_DIR)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", engine.OUTPUT_DIR])
        else:
            subprocess.Popen(["xdg-open", engine.OUTPUT_DIR])

    def _start(self) -> None:
        if self.running:
            return
        path = self.input_var.get().strip().strip('"')
        if not path:
            messagebox.showerror("Input missing", "Please select an input file.")
            return
        if not os.path.isfile(path):
            messagebox.showerror("Input not found", f"File does not exist:\n{path}")
            return
        kind = engine.input_kind(path)
        if kind is None:
            messagebox.showerror("Unsupported file", "Please select a .thd, .mlp, .dts or .mkv file.")
            return
        self._save_settings()
        missing = self._refresh_tools_status()
        if "ffmpeg" in missing:
            messagebox.showerror("FFmpeg missing",
                                 "DTS:X and MKV input need ffmpeg. Set the path to ffmpeg.exe "
                                 "(a build with DTS:X height decoding).")
            return
        if kind == "mkv" and self.mkv_track is None:
            if not self._select_track():
                return
            missing = self._refresh_tools_status()
        if missing:
            messagebox.showerror("Missing binaries",
                                 f"Put these files in:\n{engine.BIN_DIR}\n\n" + "\n".join(missing))
            return

        opts = engine.EncodeOptions(
            input_path=path,
            atmos_mode=self.mode_var.get(),
            bitrate_5_1=int(self.br51_var.get()),
            bitrate_7_1=int(self.br71_var.get()),
            drc=self.drc_var.get(),
            dialogue_intelligence=self.di_var.get(),
            disable_dbfs=self.nodbfs_var.get(),
            preferred_downmix=self.downmix_var.get(),
            warp_mode=self.warp_var.get(),
            keep_intermediate=self.keep_var.get(),
            ffmpeg_path=self.ffmpeg_var.get().strip().strip('"'),
            output_codec=self._output_codec(),
            mkv_track=self.mkv_track.index if kind == "mkv" and self.mkv_track else None,
            mkvtoolnix_path=self.mkvtoolnix_var.get().strip().strip('"'),
        )
        enc = engine.Encoder(
            opts,
            log=lambda level, msg: self.events.put(("log", level, msg)),
            progress=lambda stage, pct, detail: self.events.put(("progress", stage, pct, detail)),
        )
        self.encoder = enc

        self._set_running(True)
        self._reset_bar()
        self.stage_label.configure(text="Starting...")
        self.detail_label.configure(text="")
        self._log("info", f"--- {os.path.basename(path)} ---")

        def work() -> None:
            try:
                files = enc.run()
                self.events.put(("done", files))
            except engine.EncodeCancelled:
                self.events.put(("cancelled",))
            except engine.EncodeError as e:
                self.events.put(("error", str(e)))
            except Exception:
                self.events.put(("error", traceback.format_exc()))

        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def _cancel(self) -> None:
        if self.encoder and self.running:
            self._log("warn", "Cancelling...")
            self.cancel_btn.configure(state="disabled")
            self.encoder.cancel()

    def _on_close(self) -> None:
        if self.running:
            if not messagebox.askyesno("Encoding in progress", "Cancel the running encode and exit?"):
                return
            if self.encoder:
                self.encoder.cancel()
            if self.worker:
                self.worker.join(timeout=3)
        self.destroy()

    # ------------------------------------------------------------------
    # Event pump (worker thread -> GUI thread)
    # ------------------------------------------------------------------

    def _poll(self) -> None:
        try:
            while True:
                self._handle(self.events.get_nowait())
        except queue.Empty:
            pass
        self.after(50, self._poll)

    def _handle(self, ev: tuple) -> None:
        kind = ev[0]
        if kind == "log":
            self._log(ev[1], ev[2])
        elif kind == "progress":
            _, stage, pct, detail = ev
            self.stage_label.configure(text=stage)
            self._set_bar(pct)
            self.detail_label.configure(text=(f"{pct:.1f}%  |  {detail}" if pct is not None else detail))
        elif kind == "done":
            files = ev[1]
            self._set_running(False)
            self._reset_bar(1.0)
            self.stage_label.configure(text="Done")
            self.detail_label.configure(text="")
            self._log("ok", "Encoding completed.")
            messagebox.showinfo("Success", "Encoding completed:\n\n"
                                + "\n".join(os.path.basename(f) for f in files))
        elif kind == "cancelled":
            self._set_running(False)
            self._reset_bar()
            self.stage_label.configure(text="Cancelled")
            self.detail_label.configure(text="")
            self._log("warn", "Encoding cancelled.")
        elif kind == "error":
            msg = ev[1]
            self._set_running(False)
            self._reset_bar()
            self.stage_label.configure(text="Failed")
            self.detail_label.configure(text="")
            self._log("error", msg)
            messagebox.showerror("Encoding failed", msg if len(msg) < 700 else msg[-700:])


class TrackDialog(ctk.CTkToplevel):
    """Modal list of an MKV's TrueHD / DTS tracks; .result is the chosen MkvTrack or None."""

    def __init__(self, master, title: str, tracks: list, current=None) -> None:
        super().__init__(master)
        self.title(f"Select audio track - {title}")
        # No fixed height: the window sizes itself to the list + buttons (a fixed size got
        # clipped by Windows display scaling and hid the buttons).
        self.minsize(560, 0)
        self.result = None
        self._tracks = tracks
        self.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(self, text="TrueHD and DTS tracks in this MKV:",
                     font=ctk.CTkFont(weight="bold")).grid(row=0, column=0, padx=16, pady=(14, 6), sticky="w")
        start = 0
        if current is not None:
            start = next((i for i, t in enumerate(tracks) if t.index == current.index), 0)
        self._choice = ctk.IntVar(value=start)
        box = ctk.CTkScrollableFrame(self, height=min(240, 40 * len(tracks)))
        box.grid(row=1, column=0, sticky="nsew", padx=16, pady=6)
        for i, t in enumerate(tracks):
            ctk.CTkRadioButton(box, text=t.label, variable=self._choice, value=i).pack(anchor="w", pady=4)

        ctk.CTkLabel(self, text="Pick a track, then click 'Use track' (or press Enter).",
                     text_color="gray70").grid(row=2, column=0, padx=16, pady=(4, 0), sticky="w")
        btns = ctk.CTkFrame(self, fg_color="transparent")
        btns.grid(row=3, column=0, sticky="e", padx=16, pady=(6, 14))
        ctk.CTkButton(btns, text="Cancel", width=90, fg_color="gray30", hover_color="gray40",
                      command=self.destroy).pack(side="right", padx=(8, 0))
        ctk.CTkButton(btns, text="Use track", width=110, command=self._ok).pack(side="right")

        self.bind("<Return>", lambda _e: self._ok())
        self.bind("<Escape>", lambda _e: self.destroy())
        self.transient(master)
        self.after(50, self._grab)
        master.wait_window(self)

    def _grab(self) -> None:
        try:
            self.grab_set()
            self.focus_force()
        except Exception:
            pass

    def _ok(self) -> None:
        self.result = self._tracks[self._choice.get()]
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
