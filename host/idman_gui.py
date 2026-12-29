#!/usr/bin/env python3
"""IDMAN Open progress window (stdlib tkinter only).

A separate process that only READS the status files written by the host, so
closing or crashing this window never affects a download.
"""
import json
import os
import socket
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

STATUS_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "IDMAN" / "status"
DOWNLOAD_DIR = Path(os.environ.get("IDMAN_DOWNLOAD_DIR", Path.home() / "Downloads" / "IDMAN-Open"))
LOCK_PORT = 48733  # localhost only: allows a single window at a time
STALE_AFTER = 10   # seconds without an update before a task counts as stopped
ACTIVE = ("starting", "downloading", "paused", "merging")
LABELS = {"starting": "Connecting", "downloading": "Downloading", "merging": "Joining parts",
          "paused": "Paused", "cancelled": "Cancelled", "done": "Completed", "error": "Failed", "stopped": "Stopped"}


def size_text(n):
    for unit in ("B", "KB", "MB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.2f} GB"


def time_text(seconds):
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h} h {m} min" if h else f"{m} min {s} s" if m else f"{s} s"


class Window:
    COLUMNS = (("file", "File", 300), ("state", "Status", 100), ("pct", "%", 60),
               ("got", "Downloaded", 150), ("speed", "Speed", 90), ("left", "Time left", 90))

    def __init__(self, root):
        self.root = root
        self.tasks = {}    # id -> status dict
        self.samples = {}  # id -> [(updated, received)] for the speed average
        root.title("IDMAN Open")
        root.geometry("820x480")
        self.tree = ttk.Treeview(root, columns=[c[0] for c in self.COLUMNS], show="headings", height=6)
        for key, title, width in self.COLUMNS:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, stretch=(key == "file"))
        self.tree.pack(fill="both", expand=True, padx=8, pady=8)
        self.info = ttk.Label(root, text="No downloads yet", anchor="w")
        self.info.pack(fill="x", padx=8)
        self.bar = ttk.Progressbar(root, maximum=100)
        self.bar.pack(fill="x", padx=8, pady=4)
        ttk.Label(root, text="Connections").pack(anchor="w", padx=8)
        self.parts = tk.Canvas(root, height=112, highlightthickness=0)
        self.parts.pack(fill="x", padx=8)
        buttons = ttk.Frame(root)
        buttons.pack(fill="x", padx=8, pady=8)
        self.pause_button = ttk.Button(buttons, text="Pause", command=self.toggle_pause)
        self.pause_button.pack(side="left")
        self.cancel_button = ttk.Button(buttons, text="Cancel", command=self.cancel)
        self.cancel_button.pack(side="left", padx=8)
        ttk.Button(buttons, text="Open download folder", command=self.open_folder).pack(side="right")
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.refresh()

    def open_folder(self):
        if hasattr(os, "startfile"):
            os.startfile(DOWNLOAD_DIR)

    def send(self, key, command):
        try:
            tmp = STATUS_DIR / f"{key}.ctmp"
            tmp.write_text(command, encoding="utf-8")
            os.replace(tmp, STATUS_DIR / f"{key}.control")
        except OSError:
            pass  # the button stays as it was; the user can click again

    def selected(self):
        keys = self.tree.selection()
        return (keys[0], self.tasks[keys[0]]) if keys and keys[0] in self.tasks else (None, None)

    def toggle_pause(self):
        key, data = self.selected()
        if key:
            self.send(key, "resume" if data["shown"] == "paused" else "pause")

    def cancel(self):
        key, data = self.selected()
        if key and messagebox.askyesno("IDMAN Open", f"Cancel {data['name']}?", parent=self.root):
            self.send(key, "cancel")

    def close(self):
        # Without the window there is no way to resume, so do not leave tasks paused.
        for key, data in self.tasks.items():
            if data.get("shown") == "paused":
                self.send(key, "resume")
        self.root.destroy()

    def speed(self, key, data):
        history = self.samples.setdefault(key, [])
        if not history or history[-1][0] != data["updated"]:
            history.append((data["updated"], data["received"]))
        del history[:-8]  # about 4 seconds
        span = history[-1][0] - history[0][0]
        return (history[-1][1] - history[0][1]) / span if span > 0 else 0

    def refresh(self):
        for path in sorted(STATUS_DIR.glob("*.json")):
            try:
                self.tasks[path.stem] = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass  # being replaced right now: try again next tick
        for key, data in self.tasks.items():
            state, got, total = data["state"], data["received"], data["total"]
            if state in ACTIVE and time.time() - data["updated"] > STALE_AFTER:
                state = "stopped"
            data["shown"] = state
            if state != "downloading":
                self.samples.pop(key, None)  # no stale average after a pause
            speed = self.speed(key, data) if state == "downloading" else 0
            pct = 100 if state == "done" else (100 * got / total if total else 0)
            data["pct"] = pct
            row = (data["name"], LABELS.get(state, state), f"{pct:.0f}%" if total or state == "done" else "",
                   f"{size_text(got)} / {size_text(total)}" if total else size_text(got),
                   f"{size_text(speed)}/s" if speed else "",
                   time_text((total - got) / speed) if speed and total else "")
            if self.tree.exists(key):
                self.tree.item(key, values=row)
            else:
                self.tree.insert("", 0, iid=key, values=row)
                self.tree.selection_set(key)
        self.show_selected()
        self.root.after(500, self.refresh)

    def show_selected(self):
        self.parts.delete("all")
        key, data = self.selected()
        state = data["shown"] if data else ""
        self.pause_button.configure(text="Resume" if state == "paused" else "Pause",
                                    state="normal" if state in ("downloading", "paused") else "disabled")
        self.cancel_button.configure(state="normal" if state in ("starting", "downloading", "paused") else "disabled")
        if not data:
            return
        detail = data.get("error") or data.get("path") or data["name"]
        self.info.configure(text=f"{LABELS.get(state, '')}: {detail}"[:140])
        self.bar["value"] = data["pct"]
        width = self.parts.winfo_width()
        left, right = 60, width - 220
        for i, (done, size) in enumerate(data.get("parts", [])):
            y = 4 + i * 27
            ratio = min(1, done / size)
            self.parts.create_text(0, y + 9, anchor="w", text=f"Part {i + 1}")
            self.parts.create_rectangle(left, y, right, y + 18, fill="#d9d9d9", width=0)
            self.parts.create_rectangle(left, y, left + (right - left) * ratio, y + 18, fill="#2e8b57", width=0)
            self.parts.create_text(width - 2, y + 9, anchor="e",
                                   text=f"{ratio * 100:.0f}%   {size_text(done)} / {size_text(size)}")


def main():
    lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        lock.bind(("127.0.0.1", LOCK_PORT))
    except OSError:
        return  # a window is already open
    for old in STATUS_DIR.glob("*.json"):
        try:
            if time.time() - old.stat().st_mtime > 3600:
                old.unlink()
        except OSError:
            pass
    root = tk.Tk()
    Window(root)
    root.mainloop()


if __name__ == "__main__":
    main()
