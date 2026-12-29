#!/usr/bin/env python3
"""IDMAN Open progress window (stdlib tkinter only).

A separate process that only READS the status files written by the host, so
closing or crashing this window never affects a download.
"""
import json
import os
import socket
import subprocess
import sys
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


def recycle(path):
    """Move a file to the Windows Recycle Bin. True on success."""
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    class Op(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", ctypes.c_void_p),
                    ("pTo", ctypes.c_void_p), ("fFlags", wintypes.WORD), ("aborted", wintypes.BOOL),
                    ("mappings", ctypes.c_void_p), ("title", ctypes.c_void_p)]

    source = ctypes.create_unicode_buffer(str(path) + "\0")  # needs a double NUL
    # delete | allow undo, no confirmation, silent, but warn if it cannot be recycled
    op = Op(None, 3, ctypes.addressof(source), None, 0x40 | 0x10 | 0x4 | 0x4000, False, None, None)
    return ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op)) == 0 and not op.aborted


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
    COLUMNS = (("check", "\u2610", 36), ("file", "File", 280), ("state", "Status", 100), ("pct", "%", 60),
               ("got", "Downloaded", 150), ("speed", "Speed", 90), ("left", "Time left", 90))

    def __init__(self, root):
        self.root = root
        self.tasks = {}    # id -> status dict
        self.checked = set()
        self.samples = {}  # id -> [(updated, received)] for the speed average
        root.title("IDMAN Open")
        root.geometry("820x480")
        self.tree = ttk.Treeview(root, columns=[c[0] for c in self.COLUMNS], show="headings", height=6)
        for key, title, width in self.COLUMNS:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, stretch=(key == "file"))
        self.tree.heading("check", command=self.check_all)
        self.tree.column("check", anchor="center")
        self.tree.bind("<Button-1>", self.on_click)
        self.tree.pack(fill="both", expand=True, padx=8, pady=8)
        row = ttk.Frame(root)
        row.pack(fill="x", padx=8, pady=(0, 6))
        ttk.Button(row, text="Add URL", command=self.add_url).pack(side="right")
        ttk.Button(row, text="Select all / none", command=self.check_all).pack(side="left")
        self.delete_button = ttk.Button(row, text="Delete selected", command=self.delete_checked, state="disabled")
        self.delete_button.pack(side="left", padx=8)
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

    def add_url(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Add URL")
        dialog.transient(self.root)
        ttk.Label(dialog, text="Download link (http or https):").pack(anchor="w", padx=10, pady=(10, 4))
        entry = ttk.Entry(dialog, width=80)
        entry.pack(fill="x", padx=10)
        try:
            clip = self.root.clipboard_get().strip()
            if clip.lower().startswith(("http://", "https://")):
                entry.insert(0, clip)
                entry.select_range(0, "end")
        except tk.TclError:
            pass  # empty clipboard

        def submit(_event=None):
            url = entry.get().strip()
            if not url.lower().startswith(("http://", "https://")):
                messagebox.showerror("IDMAN Open", "The link must start with http:// or https://", parent=dialog)
                return
            dialog.destroy()
            self.start_url(url)

        buttons = ttk.Frame(dialog)
        buttons.pack(anchor="e", padx=10, pady=10)
        ttk.Button(buttons, text="Download", command=submit).pack(side="left", padx=(0, 8))
        ttk.Button(buttons, text="Close", command=dialog.destroy).pack(side="left")
        entry.bind("<Return>", submit)
        entry.focus_set()

    def start_url(self, url):
        host = Path(__file__).with_name("idman_host.py")
        try:
            subprocess.Popen([sys.executable, str(host), "--url", url], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
        except OSError as e:
            messagebox.showerror("IDMAN Open", f"Could not start the download: {e}", parent=self.root)

    def on_click(self, event):
        if self.tree.identify_region(event.x, event.y) != "cell" or self.tree.identify_column(event.x) != "#1":
            return None
        key = self.tree.identify_row(event.y)
        if key:
            self.checked ^= {key}
            self.draw_checks()
        return "break"

    def check_all(self):
        keys = set(self.tree.get_children())
        self.checked = set() if keys <= self.checked else keys
        self.draw_checks()

    def draw_checks(self):
        keys = self.tree.get_children()
        for key in keys:
            self.tree.set(key, "check", "\u2611" if key in self.checked else "\u2610")
        self.tree.heading("check", text="\u2611" if keys and set(keys) <= self.checked else "\u2610")
        count = len(self.checked)
        self.delete_button.configure(text=f"Delete selected ({count})" if count else "Delete selected",
                                     state="normal" if count else "disabled")

    def delete_checked(self):
        finished = [k for k in self.checked if self.tasks[k]["shown"] not in ACTIVE]
        busy = len(self.checked) - len(finished)
        note = f"\n\n{busy} still downloading: cancel first. They will stay in the list." if busy else ""
        if not finished:
            messagebox.showinfo("IDMAN Open", "Cancel a download before deleting it.", parent=self.root)
            return
        answer = messagebox.askyesnocancel(
            "IDMAN Open", f"Remove {len(finished)} item(s) from the list.\n\n"
            "Also move the downloaded files to the Recycle Bin?\n"
            "Yes: list and files.  No: list only." + note, parent=self.root)
        if answer is not None:
            self.remove(finished, answer)

    def remove(self, keys, with_files):
        # Never touch a file that an item staying in the list also points to.
        kept = {d.get("path") for k, d in self.tasks.items() if k not in keys}
        failed = []
        for key in keys:
            data = self.tasks[key]
            path = Path(data["path"]) if data.get("path") else None
            if with_files and data["state"] == "done" and path and data["path"] not in kept and path.is_file():
                if path.resolve().parent != DOWNLOAD_DIR.resolve() or not recycle(path):
                    failed.append(data["name"])
                    continue  # keep the entry so the file is not forgotten
            try:
                for suffix in (".json", ".control", ".tmp", ".ctmp"):
                    (STATUS_DIR / f"{key}{suffix}").unlink(missing_ok=True)
            except OSError:
                failed.append(data["name"])
                continue
            del self.tasks[key]
            self.samples.pop(key, None)
            self.checked.discard(key)
            self.tree.delete(key)
        self.draw_checks()
        if failed:
            messagebox.showwarning("IDMAN Open", "Could not delete:\n" + "\n".join(failed[:10]), parent=self.root)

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
            row = ("\u2611" if key in self.checked else "\u2610", data["name"], LABELS.get(state, state), f"{pct:.0f}%" if total or state == "done" else "",
                   f"{size_text(got)} / {size_text(total)}" if total else size_text(got),
                   f"{size_text(speed)}/s" if speed else "",
                   time_text((total - got) / speed) if speed and total else "")
            if self.tree.exists(key):
                self.tree.item(key, values=row)
            else:
                self.tree.insert("", 0, iid=key, values=row)
                self.tree.selection_set(key)
        self.draw_checks()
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
    root = tk.Tk()
    Window(root)
    root.mainloop()


if __name__ == "__main__":
    main()
