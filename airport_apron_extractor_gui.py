#!/usr/bin/env python3
"""Desktop GUI for airport_apron_extractor.py.

Search for an airport, pick the right match, set options, and generate the
annotated image. The result is previewed in the window. Uses tkinter (bundled
with Python), so it needs nothing beyond requirements.txt.

Run:  python airport_apron_extractor_gui.py
"""
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

import airport_apron_extractor as core

# Folder for output/ and _tile_cache/: next to the .exe when frozen by PyInstaller
# (a one-file .exe runs from a temporary folder that is deleted on exit),
# otherwise next to this script.
if getattr(sys, "frozen", False):
    HERE = os.path.dirname(os.path.abspath(sys.executable))
else:
    HERE = os.path.dirname(os.path.abspath(__file__))


def open_path(path):
    """Open a file or folder with the system's default application."""
    if sys.platform.startswith("win"):
        os.startfile(path)  # noqa: S606 - local file chosen by the user
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"Airport Apron Extractor {core.__version__}")
        # Size from screen DPI so the layout fits on scaled (e.g. 150 %) displays
        s = max(1.0, self.winfo_fpixels("1i") / 96.0)
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w, h = min(int(1200 * s), int(sw * 0.92)), min(int(800 * s), int(sh * 0.88))
        self.geometry(f"{w}x{h}+{(sw - w) // 2}+{max(0, (sh - h) // 3)}")
        self.minsize(int(860 * s), int(600 * s))

        self.q = queue.Queue()          # messages from the worker thread
        self.cands = []
        self.busy = False
        self.result = None              # (img, csv, json, counts)
        self._preview_src = None
        self._preview_tk = None

        core.LOG_SINK = lambda msg: self.q.put(("log", msg))
        core.OVERPASS_CACHE["dir"] = os.path.join(HERE, "_tile_cache", "overpass")
        self._build()
        self.after(100, self._poll)

    # ------------------------------------------------------------------ UI
    def _build(self):
        pad = {"padx": 6, "pady": 3}
        left = ttk.Frame(self, padding=8)
        left.pack(side="left", fill="y")
        right = ttk.Frame(self, padding=(0, 8, 8, 8))
        right.pack(side="left", fill="both", expand=True)

        # Search
        box = ttk.LabelFrame(left, text="1. Find the airport", padding=6)
        box.pack(fill="x")
        ttk.Label(box, text="Name, ICAO or IATA code:").pack(anchor="w")
        row = ttk.Frame(box)
        row.pack(fill="x", pady=(2, 4))
        self.airport_var = tk.StringVar()
        ent = ttk.Entry(row, textvariable=self.airport_var, width=30)
        ent.pack(side="left", fill="x", expand=True)
        ent.bind("<Return>", lambda e: self.search())
        ent.focus_set()
        self.search_btn = ttk.Button(row, text="Search", command=self.search)
        self.search_btn.pack(side="left", padx=(4, 0))
        self.cand_list = tk.Listbox(box, height=7, width=46, exportselection=False)
        self.cand_list.pack(fill="x")
        self.cand_list.bind("<Double-Button-1>", lambda e: self.generate())

        # Options
        opt = ttk.LabelFrame(left, text="2. Options", padding=6)
        opt.pack(fill="x", pady=(8, 0))
        self.basemap_var = tk.StringVar(value="satellite")
        self.format_var = tk.StringVar(value="png")
        self.size_var = tk.IntVar(value=2000)
        self.full_var = tk.BooleanVar(value=False)
        self.clip_var = tk.BooleanVar(value=True)
        self.panel_var = tk.BooleanVar(value=True)
        self.theme_var = tk.StringVar(value="dark")
        self.tower_var = tk.StringVar()
        self.out_var = tk.StringVar(value="output")  # relative paths are next to this script

        grid = ttk.Frame(opt)
        grid.pack(fill="x")
        ttk.Label(grid, text="Basemap").grid(row=0, column=0, sticky="w", **pad)
        ttk.Combobox(grid, textvariable=self.basemap_var, values=list(core.BASEMAPS),
                     state="readonly", width=12).grid(row=0, column=1, sticky="w", **pad)
        ttk.Label(grid, text="Format").grid(row=1, column=0, sticky="w", **pad)
        ttk.Combobox(grid, textvariable=self.format_var, values=["png", "jpg"],
                     state="readonly", width=12).grid(row=1, column=1, sticky="w", **pad)
        ttk.Label(grid, text="Map size (px)").grid(row=2, column=0, sticky="w", **pad)
        ttk.Spinbox(grid, textvariable=self.size_var, from_=800, to=4000, increment=200,
                    width=10).grid(row=2, column=1, sticky="w", **pad)
        ttk.Label(grid, text="Tower lat,lon").grid(row=3, column=0, sticky="w", **pad)
        ttk.Entry(grid, textvariable=self.tower_var, width=24).grid(row=3, column=1, sticky="w", **pad)
        ttk.Label(grid, text="(optional, e.g. -6.2640,106.8880)", foreground="#666").grid(
            row=4, column=1, sticky="w", padx=6)

        ttk.Checkbutton(opt, text="Detailed image (terminals, hangars, taxiways)",
                        variable=self.full_var).pack(anchor="w", pady=(4, 0))
        ttk.Checkbutton(opt, text="Clip features to the aerodrome boundary",
                        variable=self.clip_var).pack(anchor="w")
        ttk.Checkbutton(opt, text="Show information panel", variable=self.panel_var,
                        command=self._panel_toggled).pack(anchor="w")
        trow = ttk.Frame(opt)
        trow.pack(anchor="w", padx=(22, 0))
        ttk.Label(trow, text="Panel colour:").pack(side="left")
        self.theme_btns = [ttk.Radiobutton(trow, text=t, value=v, variable=self.theme_var)
                           for t, v in (("Black", "dark"), ("White", "light"))]
        for b in self.theme_btns:
            b.pack(side="left", padx=(6, 0))

        ttk.Label(opt, text="Output folder:").pack(anchor="w", pady=(6, 0))
        orow = ttk.Frame(opt)
        orow.pack(fill="x")
        ttk.Entry(orow, textvariable=self.out_var).pack(side="left", fill="x", expand=True)
        ttk.Button(orow, text="...", width=3, command=self.browse_out).pack(side="left", padx=(4, 0))

        # Generate
        gen = ttk.LabelFrame(left, text="3. Generate", padding=6)
        gen.pack(fill="x", pady=(8, 0))
        self.gen_btn = ttk.Button(gen, text="Generate image", command=self.generate)
        self.gen_btn.pack(fill="x")
        self.progress = ttk.Progressbar(gen, mode="determinate")
        self.progress.pack(fill="x", pady=(6, 0))
        brow = ttk.Frame(gen)
        brow.pack(fill="x", pady=(6, 0))
        self.open_img_btn = ttk.Button(brow, text="Open image", state="disabled",
                                       command=lambda: open_path(self.result[0]))
        self.open_img_btn.pack(side="left", fill="x", expand=True)
        self.open_dir_btn = ttk.Button(brow, text="Open folder",
                                       command=lambda: open_path(self._out_dir()))
        self.open_dir_btn.pack(side="left", fill="x", expand=True, padx=(4, 0))

        # Log
        logf = ttk.LabelFrame(left, text="Log", padding=4)
        logf.pack(fill="both", expand=True, pady=(8, 0))
        self.log_txt = tk.Text(logf, height=8, width=46, wrap="word", state="disabled",
                               font=("Consolas", 9))
        self.log_txt.pack(fill="both", expand=True)

        ttk.Label(left, text="Data: OpenStreetMap contributors (ODbL). Not surveyed data;\n"
                             "not for operational or certification use.",
                  foreground="#666", font=("Segoe UI", 8)).pack(anchor="w", pady=(6, 0))

        # Preview
        self.canvas = tk.Canvas(right, background="#20242a", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda e: self._draw_preview())
        self._placeholder("Search for an airport, pick a match, then press Generate.")

    # --------------------------------------------------------------- helpers
    def _out_dir(self):
        d = os.path.join(HERE, self.out_var.get().strip() or "output")  # absolute d is kept as is
        os.makedirs(d, exist_ok=True)
        return d

    def _panel_toggled(self):
        state = "normal" if self.panel_var.get() else "disabled"
        for b in self.theme_btns:
            b.configure(state=state)

    def browse_out(self):
        d = filedialog.askdirectory(initialdir=self._out_dir())
        if d:
            self.out_var.set(d)

    def _log(self, msg):
        self.log_txt.configure(state="normal")
        self.log_txt.insert("end", msg + "\n")
        self.log_txt.see("end")
        self.log_txt.configure(state="disabled")

    def _set_busy(self, busy):
        self.busy = busy
        state = "disabled" if busy else "normal"
        self.search_btn.configure(state=state)
        self.gen_btn.configure(state=state)
        if busy:
            self.progress.configure(mode="indeterminate")
            self.progress.start(12)
            self.config(cursor="watch")
        else:
            self.progress.stop()
            self.progress.configure(mode="determinate", value=0)
            self.config(cursor="")

    def _placeholder(self, text):
        self._preview_src = None
        self.canvas.delete("all")
        w, h = max(self.canvas.winfo_width(), 400), max(self.canvas.winfo_height(), 300)
        self.canvas.create_text(w // 2, h // 2, text=text, fill="#aab", font=("Segoe UI", 12))

    def _draw_preview(self):
        if self._preview_src is None:
            if not self.busy and self.result is None:
                self._placeholder("Search for an airport, pick a match, then press Generate.")
            return
        cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
        if cw < 10 or ch < 10:
            return
        img = self._preview_src.copy()
        img.thumbnail((cw, ch), Image.LANCZOS)
        self._preview_tk = ImageTk.PhotoImage(img)
        self.canvas.delete("all")
        self.canvas.create_image(cw // 2, ch // 2, image=self._preview_tk, anchor="center")

    def _run_bg(self, kind, fn):
        def work():
            try:
                self.q.put((kind, fn()))
            except Exception as e:  # report any failure in the window
                self.q.put(("error", f"{type(e).__name__}: {e}"))
        self._set_busy(True)
        threading.Thread(target=work, daemon=True).start()

    def _poll(self):
        try:
            while True:
                kind, data = self.q.get_nowait()
                if kind == "log":
                    self._log(data)
                elif kind == "cands":
                    self._set_busy(False)
                    self._show_cands(data)
                elif kind == "done":
                    self._set_busy(False)
                    self._show_result(data)
                elif kind == "error":
                    self._set_busy(False)
                    self._log("ERROR: " + data)
                    msg = data
                    if "Overpass" in data:
                        msg = ("The free OpenStreetMap (Overpass) servers are busy or down,\n"
                               "even after several retries. Try again later.\n\n"
                               "Tips while they are down:\n"
                               " - Airports you generated before still work (saved data is used).\n"
                               " - Search by name (e.g. 'Halim') instead of the ICAO code:\n"
                               "   name search uses another service.\n\n" + data)
                    self._placeholder("Failed - see the log on the left.")
                    messagebox.showerror("Error", msg)
        except queue.Empty:
            pass
        self.after(100, self._poll)

    # --------------------------------------------------------------- actions
    def search(self):
        if self.busy:
            return
        q = self.airport_var.get().strip()
        if not q:
            messagebox.showinfo("Search", "Type an airport name or ICAO/IATA code first.")
            return
        self.cand_list.delete(0, "end")
        self.cands = []
        self._log(f'Searching for "{q}" ...')
        self._run_bg("cands", lambda: core.find_candidates(q))

    def _show_cands(self, cands):
        self.cands = cands or []
        if not self.cands:
            self._log("No aerodrome found. Try the ICAO code, the official name, or add the city name.")
            return
        for i, c in enumerate(self.cands, 1):
            self.cand_list.insert("end", f"{i}. {c['label']}")
        self.cand_list.selection_set(0)
        self._log(f"{len(self.cands)} match(es). Select one and press Generate.")

    def generate(self):
        if self.busy:
            return
        if not self.cands:
            self.search()
            return
        sel = self.cand_list.curselection()
        idx = sel[0] if sel else 0
        cand = self.cands[idx]

        argv = [self.airport_var.get().strip() or "airport",
                "--pick", str(idx + 1),
                "--basemap", self.basemap_var.get(),
                "--format", self.format_var.get(),
                "--out", self._out_dir(),
                "--cache-dir", os.path.join(HERE, "_tile_cache")]
        try:
            argv += ["--size", str(int(self.size_var.get()))]
        except (tk.TclError, ValueError):
            messagebox.showerror("Options", "Map size must be a whole number of pixels.")
            return
        tower = self.tower_var.get().strip().replace(" ", "")
        if tower:
            try:
                lat, lon = [float(v) for v in tower.split(",")]
                assert -90 <= lat <= 90 and -180 <= lon <= 180
            except (ValueError, AssertionError):
                messagebox.showerror("Options", "Tower position must be 'lat,lon' in decimal degrees,\n"
                                                "for example -6.2640,106.8880")
                return
            argv.append(f"--tower={lat},{lon}")
        if self.full_var.get():
            argv.append("--full")
        if not self.clip_var.get():
            argv.append("--no-clip")
        if not self.panel_var.get():
            argv.append("--no-panel")
        argv += ["--theme", self.theme_var.get()]
        args = core.build_parser().parse_args(argv)

        self.result = None
        self.open_img_btn.configure(state="disabled")
        self._placeholder("Working ... (downloading OSM data and map tiles)")
        self._run_bg("done", lambda: core.run(args, cand))

    def _show_result(self, result):
        self.result = result
        img_path, csv_path, json_path, counts = result
        self._log(f"Saved to {self.out_var.get()}:\n  " +
                  "\n  ".join(os.path.basename(p) for p in (img_path, csv_path, json_path)))
        self.open_img_btn.configure(state="normal")
        with Image.open(img_path) as im:
            self._preview_src = im.convert("RGB")
        self._draw_preview()


def main():
    if sys.platform.startswith("win"):
        try:  # sharp text on scaled displays instead of a blurry bitmap stretch
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
    App().mainloop()


if __name__ == "__main__":
    main()
