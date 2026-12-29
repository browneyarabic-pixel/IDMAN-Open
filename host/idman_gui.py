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


def apply_look(root):
    """Light theme and icon. Cosmetic only: the window must open without them."""
    here = Path(__file__).resolve().parent
    try:
        root.iconbitmap(default=str(here / "idman.ico"))  # also used by dialogs
    except tk.TclError:
        pass  # .ico is Windows-only
    try:
        sys.path.insert(0, str(here))
        import sv_ttk
        sv_ttk.set_theme("light", root)
        root.configure(bg=str(ttk.Style(root).lookup(".", "background")) or root.cget("bg"))
    except (ImportError, tk.TclError):
        pass


class Window:
    """Card list drawn on a canvas: a dark header, one card per download."""

    NAVY, BLUE, INK, MUTED, PAGE, LINE = "#10233f", "#1677ff", "#182333", "#728096", "#eef2f7", "#dde4ee"
    STATE_COLORS = {"downloading": "#1677ff", "starting": "#1677ff", "merging": "#7b61ff", "paused": "#e8920c",
                    "done": "#1f9d61", "error": "#d9443f", "cancelled": "#8a95a5", "stopped": "#8a95a5"}
    KINDS = (("#7b61ff", "iso img"), ("#e8920c", "zip rar 7z gz xz"), ("#d9443f", "pdf"),
             ("#1f9d61", "mp4 mkv avi mov mp3 flac"), ("#1677ff", "exe msi apk"))

    def __init__(self, root):
        self.root = root
        self.tasks, self.samples, self.checked, self.hits = {}, {}, set(), []
        root.title("IDMAN Open")
        apply_look(root)
        root.geometry("860x640")
        root.minsize(720, 420)
        root.configure(bg=self.PAGE)
        self.head = tk.Canvas(root, height=136, bg=self.PAGE, highlightthickness=0)
        self.head.pack(fill="x")
        bar = ttk.Scrollbar(root, orient="vertical")
        bar.pack(side="right", fill="y")
        self.body = tk.Canvas(root, bg=self.PAGE, highlightthickness=0, yscrollcommand=bar.set,
                              yscrollincrement=20)
        self.body.pack(side="left", fill="both", expand=True)
        bar.configure(command=self.body.yview)
        for canvas in (self.head, self.body):
            canvas.bind("<Button-1>", self.on_click)
            canvas.bind("<Motion>", self.on_move)
        self.body.bind("<Configure>", lambda _e: self.draw())
        root.bind("<MouseWheel>", lambda e: self.scroll(-e.delta // 40))
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.refresh()

    # ---- input ----
    def scroll(self, units):
        if self.body.bbox("all") and self.body.bbox("all")[3] > self.body.winfo_height():
            self.body.yview_scroll(units, "units")

    def hit(self, event):
        x, y = event.widget.canvasx(event.x), event.widget.canvasy(event.y)
        for canvas, x0, y0, x1, y1, action in reversed(self.hits):
            if canvas is event.widget and x0 <= x <= x1 and y0 <= y <= y1:
                return action
        return None

    def on_click(self, event):
        action = self.hit(event)
        if action:
            action()
            self.draw()

    def on_move(self, event):
        event.widget.configure(cursor="hand2" if self.hit(event) else "")

    def toggle(self, key):
        self.checked ^= {key}

    def check_all(self):
        self.checked = set() if set(self.tasks) <= self.checked else set(self.tasks)

    # ---- drawing ----
    def box(self, c, x0, y0, x1, y1, r, fill, outline=""):
        r = min(r, (x1 - x0) / 2, (y1 - y0) / 2)
        points = (x0 + r, y0, x0 + r, y0, x1 - r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y0 + r,
                  x1, y1 - r, x1, y1 - r, x1, y1, x1 - r, y1, x1 - r, y1, x0 + r, y1, x0 + r, y1,
                  x0, y1, x0, y1 - r, x0, y1 - r, x0, y0 + r, x0, y0 + r, x0, y0)
        c.create_polygon(points, smooth=True, fill=fill, outline=outline)

    def text(self, c, x, y, value, size=13, color=None, bold=False, anchor="w"):
        font = ("Segoe UI", -size, "bold") if bold else ("Segoe UI", -size)
        return c.create_text(x, y, text=value, fill=color or self.INK, font=font, anchor=anchor)

    def button(self, c, x, y, width, label, action, fill="#ffffff", color=None, height=30):
        self.box(c, x, y, x + width, y + height, 9, fill, "" if fill != "#ffffff" else self.LINE)
        self.text(c, x + width / 2, y + height / 2, label, 13, color or self.INK, True, "center")
        if action:
            self.hits.append((c, x, y, x + width, y + height, action))

    def checkbox(self, c, x, y, on, action):
        self.box(c, x, y, x + 20, y + 20, 5, self.BLUE if on else "#ffffff", self.BLUE if on else "#b7c2d0")
        if on:
            c.create_line(x + 5, y + 10, x + 9, y + 14, x + 15, y + 6, fill="#ffffff", width=2)
        self.hits.append((c, x - 6, y - 6, x + 26, y + 26, action))

    def draw_header(self, width):
        c = self.head
        c.create_rectangle(0, 0, width, 84, fill=self.NAVY, width=0)
        self.box(c, 20, 18, 68, 66, 12, self.BLUE)  # the logo: an arrow over four parts
        c.create_rectangle(41, 27, 47, 42, fill="#ffffff", width=0)
        c.create_polygon(34, 40, 54, 40, 44, 51, fill="#ffffff")
        for i in range(4):
            c.create_rectangle(29 + i * 8, 55, 35 + i * 8, 59, fill="#6ccb5f", width=0)
        running = [d for d in self.tasks.values() if d["shown"] in ACTIVE]
        total = sum(d["rate"] for d in running)
        self.text(c, 82, 33, "IDMAN Open", 21, "#ffffff", True)
        self.text(c, 82, 56, f"{len(running)} active  \u2022  {size_text(total)}/s", 13, "#a9bddb")
        self.button(c, width - 140, 25, 120, "+  Add URL", self.add_url, self.BLUE, "#ffffff", 36)

        self.checkbox(c, 34, 100, bool(self.tasks) and set(self.tasks) <= self.checked, self.check_all)
        self.text(c, 64, 110, f"{len(self.checked)} selected" if self.checked else "Select all", 13, self.MUTED)
        self.hits.append((c, 56, 96, 160, 124, self.check_all))
        if self.checked:
            self.button(c, 170, 95, 86, "Delete", self.delete_checked, "#fdecec", "#c2332e")
        self.button(c, width - 140, 95, 120, "Open folder", self.open_folder)

    def draw_card(self, key, data, y, width):
        c, state = self.body, data["shown"]
        color, live = self.STATE_COLORS.get(state, self.MUTED), state in ACTIVE
        parts = data.get("parts", [])
        height = 132 if live and parts else 108
        self.box(c, 20, y, width - 20, y + height, 14, "#ffffff", self.BLUE if key in self.checked else self.LINE)
        self.checkbox(c, 34, y + 22, key in self.checked, lambda: self.toggle(key))
        ext = Path(data["name"]).suffix[1:].lower()
        badge = next((col for col, names in self.KINDS if ext in names.split()), "#8a95a5")
        self.box(c, 68, y + 14, 112, y + 58, 10, badge)
        self.text(c, 90, y + 36, ext[:4].upper() or "FILE", 11, "#ffffff", True, "center")

        right = width - 36
        if state in ("downloading", "paused"):
            self.button(c, right - 76, y + 14, 76, "Cancel", lambda: self.cancel(key))
            self.button(c, right - 164, y + 14, 80, "Resume" if state == "paused" else "Pause",
                        lambda: self.toggle_pause(key))
            right -= 176
        elif state == "starting":
            self.button(c, right - 76, y + 14, 76, "Cancel", lambda: self.cancel(key))
            right -= 88
        name = self.text(c, 126, y + 24, data["name"], 15, bold=True)
        value = data["name"]
        while c.bbox(name)[2] > right - 8 and len(value) > 8:  # shorten long names
            value = value[:-4]
            c.itemconfigure(name, text=value + "\u2026")
        status = LABELS.get(state, state)
        self.box(c, 126, y + 40, 138 + len(status) * 7, y + 60, 10, color)
        self.text(c, (264 + len(status) * 7) / 2, y + 50, status, 11, "#ffffff", True, "center")

        info = f"{size_text(data['received'])} of {size_text(data['total'])}" if data["total"] else size_text(data["received"])
        if data["rate"]:
            info += f"   \u2022   {size_text(data['rate'])}/s"
            if data["total"]:
                info += f"   \u2022   {time_text((data['total'] - data['received']) / data['rate'])} left"
        if state == "error":
            info = str(data.get("error") or "")[:70]
        self.text(c, 148 + len(status) * 7, y + 50, info, 12, self.MUTED)
        self.text(c, width - 36, y + 80, f"{data['pct']:.0f}%", 17, color, True, "e")

        # One segment per connection, each filling on its own.
        x0, x1 = 34, width - 96
        segments = [(done, size) for done, size in parts] or [(data["pct"], 100)]
        if state == "done":
            segments = [(1, 1)]
        whole, x = sum(size for _, size in segments), x0
        for i, (done, size) in enumerate(segments):
            span = (x1 - x0) * size / whole
            end = x + span - (4 if i < len(segments) - 1 else 0)
            ratio = min(1, done / size) if size else 0
            self.box(c, x, y + 74, end, y + 86, 6, "#e6ebf2")
            if ratio > 0:
                self.box(c, x, y + 74, x + max(8, (end - x) * ratio), y + 86, 6, color)
            if live and parts:
                self.text(c, (x + end) / 2, y + 102, f"Part {i + 1}  \u2022  {ratio * 100:.0f}%", 11,
                          self.MUTED, anchor="center")
            x += span
        return height

    def draw(self):
        width = max(self.body.winfo_width(), 700)
        full = max(self.head.winfo_width(), width)
        self.head.delete("all")
        self.body.delete("all")
        self.hits = []
        self.draw_header(full)
        y = 4
        for key in sorted(self.tasks, key=lambda k: self.tasks[k]["first"], reverse=True):
            y += self.draw_card(key, self.tasks[key], y, width) + 12
        if not self.tasks:
            self.text(self.body, width / 2, 110, "No downloads yet", 19, self.MUTED, True, "center")
            self.text(self.body, width / 2, 142, "Press \u201c+ Add URL\u201d or download a file in your browser.",
                      13, self.MUTED, anchor="center")
        self.body.configure(scrollregion=(0, 0, width, max(y, self.body.winfo_height())))

    # ---- data ----
    def refresh(self):
        for path in STATUS_DIR.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue  # being replaced right now: try again next tick
            old = self.tasks.get(path.stem)
            data["first"] = old["first"] if old else data["updated"]
            self.tasks[path.stem] = data
        for key, data in self.tasks.items():
            state, got, total = data["state"], data["received"], data["total"]
            if state in ACTIVE and time.time() - data["updated"] > STALE_AFTER:
                state = "stopped"
            data["shown"] = state
            if state != "downloading":
                self.samples.pop(key, None)  # no stale average after a pause
            data["rate"] = self.speed(key, data) if state == "downloading" else 0
            data["pct"] = 100 if state == "done" else (100 * got / total if total else 0)
        self.draw()
        self.root.after(500, self.refresh)

    def toggle_pause(self, key):
        self.send(key, "resume" if self.tasks[key]["shown"] == "paused" else "pause")

    def cancel(self, key):
        if messagebox.askyesno("IDMAN Open", f"Cancel {self.tasks[key]['name']}?", parent=self.root):
            self.send(key, "cancel")

    def open_folder(self):
        if hasattr(os, "startfile"):
            os.startfile(DOWNLOAD_DIR)

    def speed(self, key, data):
        history = self.samples.setdefault(key, [])
        if not history or history[-1][0] != data["updated"]:
            history.append((data["updated"], data["received"]))
        del history[:-8]  # about 4 seconds
        span = history[-1][0] - history[0][0]
        return (history[-1][1] - history[0][1]) / span if span > 0 else 0

    def send(self, key, command):
        try:
            tmp = STATUS_DIR / f"{key}.ctmp"
            tmp.write_text(command, encoding="utf-8")
            os.replace(tmp, STATUS_DIR / f"{key}.control")
        except OSError:
            pass  # the button stays as it was; the user can click again

    def close(self):
        # Without the window there is no way to resume, so do not leave tasks paused.
        for key, data in self.tasks.items():
            if data["shown"] == "paused":
                self.send(key, "resume")
        self.root.destroy()

    def add_url(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Add URL")
        dialog.configure(bg=self.root.cget("bg"))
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
        self.draw()
        if failed:
            messagebox.showwarning("IDMAN Open", "Could not delete:\n" + "\n".join(failed[:10]), parent=self.root)


def main():
    if os.name == "nt":  # own taskbar icon instead of Python's
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("IDMANOpen.Window")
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
