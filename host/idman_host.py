#!/usr/bin/env python3
"""IDMAN Open native messaging host (Chrome/Edge).

Protocol: Chrome Native Messaging over stdio — 4-byte little-endian
length prefix followed by a UTF-8 JSON payload, in both directions.

One connected port (one process) handles one download task in this POC,
then exits after reporting "done"/"error". stdout is reserved for the
protocol; all diagnostics go to a log file and stderr.
"""
import json
import os
import re
import shutil
import struct
import sys
import threading
import time
import traceback
import urllib.request
import urllib.error
from pathlib import Path

HOST_NAME = "com.yassine.idman.open"
MAX_PARTS = 4
CHUNK = 256 * 1024

LOG_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "IDMAN"
LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = LOG_DIR / "idman-host.log"
DOWNLOAD_DIR = Path(os.environ.get("IDMAN_DOWNLOAD_DIR", Path.home() / "Downloads" / "IDMAN-Open"))
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n"
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass
    try:
        print(line, end="", file=sys.stderr, flush=True)
    except Exception:
        # pythonw (no console) under Chrome may have an unusable stderr;
        # logging must never crash the host before it can reply.
        pass


_write_lock = threading.Lock()
_stdout_closed = False


def write_message(obj: dict) -> bool:
    """Send a length-prefixed JSON message to Chrome. Never raises on broken pipe."""
    global _stdout_closed
    data = json.dumps(obj).encode("utf-8")
    with _write_lock:
        if _stdout_closed:
            return False
        try:
            sys.stdout.buffer.write(struct.pack("<I", len(data)))
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
            return True
        except (OSError, ValueError) as e:
            _stdout_closed = True
            log(f"stdout closed ({type(e).__name__}: {e}); suppressing further IPC messages")
            return False


def read_exact(n: int) -> bytes | None:
    buf = b""
    while len(buf) < n:
        chunk = sys.stdin.buffer.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def read_message() -> dict | None:
    header = read_exact(4)
    if header is None:
        return None
    (length,) = struct.unpack("<I", header)
    payload = read_exact(length)
    if payload is None:
        return None
    return json.loads(payload.decode("utf-8"))


def sanitize_filename(name: str, fallback: str = "download") -> str:
    name = Path(str(name or "")).name
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return name or fallback


def unique_path(dest_dir: Path, filename: str) -> Path:
    candidate = dest_dir / filename
    if not candidate.exists():
        return candidate
    stem, suffix = Path(filename).stem, Path(filename).suffix
    for i in range(1, 1000):
        candidate = dest_dir / f"{stem} ({i}){suffix}"
        if not candidate.exists():
            return candidate
    return dest_dir / f"{filename}.{int(time.time())}"


def filename_from_headers(headers, url: str) -> str | None:
    cd = headers.get("Content-Disposition", "")
    m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)\"?", cd, re.I)
    if m:
        from urllib.parse import unquote
        return unquote(m.group(1).strip())
    m = re.search(r"/([^/?#]+)(?:\?|#|$)", url)
    if m:
        from urllib.parse import unquote
        return unquote(m.group(1))
    return None


def make_request(url: str, headers: dict, range_header: str | None = None):
    h = {"User-Agent": headers.get("userAgent") or "Mozilla/5.0 IDMAN-Open/0.1"}
    if headers.get("cookie"):
        h["Cookie"] = headers["cookie"]
    if headers.get("referer"):
        h["Referer"] = headers["referer"]
    if range_header:
        h["Range"] = range_header
    return urllib.request.Request(url, headers=h, method="GET")


def stream_range(url, headers, start, end, sink_path: Path, task_id, counter, total):
    """Download byte range [start, end] into sink; resume in-place on drops."""
    offset = start
    attempts = 0
    max_attempts = 6
    last_report = time.monotonic()
    with open(sink_path, "wb") as out:
        while offset <= end and attempts < max_attempts:
            attempts += 1
            try:
                req = make_request(url, headers, f"bytes={offset}-{end}")
                with urllib.request.urlopen(req, timeout=60) as resp:
                    if resp.status != 206:
                        raise RuntimeError(f"expected 206 for a part, got {resp.status}")
                    while True:
                        chunk = resp.read(CHUNK)
                        if not chunk:
                            break
                        out.write(chunk)
                        offset += len(chunk)
                        attempts = 0  # progress made: refill the retry budget
                        with counter["lock"]:
                            counter["received"] += len(chunk)
                            received = counter["received"]
                        now = time.monotonic()
                        if now - last_report >= 0.5:
                            last_report = now
                            write_message({"type": "progress", "taskId": task_id,
                                           "received": received, "total": total})
                if offset <= end:
                    raise ConnectionError("connection closed before end of range")
                break
            except Exception as e:
                log(
                    f"[{task_id}] range {offset}-{end} attempt {attempts} failed: "
                    f"{type(e).__name__}: {e}\n{traceback.format_exc()}"
                )
                time.sleep(min(8.0, 0.5 * (2 ** max(0, attempts - 1))))
    if offset <= end:
        raise RuntimeError(f"incomplete range {start}-{end}: stopped at {offset}")
    return sink_path


def download_task(payload: dict) -> None:
    task_id = payload.get("taskId", "task")
    url = payload.get("url", "")
    headers = {
        "cookie": payload.get("cookie", ""),
        "referer": payload.get("referer", ""),
        "userAgent": payload.get("userAgent", ""),
    }
    work = None
    tmp_final = None
    # Acknowledge immediately: the caller cancels the browser's own copy on
    # "accepted", so it must not wait for the network probe.
    write_message({"type": "accepted", "taskId": task_id})
    try:
        # --- Probe: can the server do Range, and how big is the file?
        probe_t0 = time.monotonic()
        total = None
        probe_resp = None
        try:
            req = make_request(url, headers, "bytes=0-0")
            probe_resp = urllib.request.urlopen(req, timeout=60)
            if probe_resp.status == 206:
                cr = probe_resp.headers.get("Content-Range", "")
                m = re.search(r"/(\d+)\s*$", cr)
                if m:
                    total = int(m.group(1))
            elif probe_resp.status == 200:
                cl = probe_resp.headers.get("Content-Length")
                total = int(cl) if cl and cl.isdigit() else None
        except urllib.error.HTTPError as e:
            # 4xx (dead/expired link, 403, 412...) will not get better by retrying.
            if 400 <= e.code < 500:
                raise RuntimeError(f"HTTP {e.code} {e.reason} (link expired, removed or refused)")
            log(f"[{task_id}] probe failed ({type(e).__name__}: {e}); will try plain download")
        except Exception as e:
            log(f"[{task_id}] probe failed ({type(e).__name__}: {e}); will try plain download")

        filename = sanitize_filename(payload.get("filename") or "")
        if filename in ("", "download") and probe_resp is not None:
            filename = sanitize_filename(filename_from_headers(probe_resp.headers, url) or "", filename)
        if probe_resp is not None:
            probe_resp.close()

        dest = unique_path(DOWNLOAD_DIR, filename)
        safe_task = re.sub(r"[^A-Za-z0-9_.-]", "_", str(task_id))
        tmp_final = dest.with_name(f"{dest.name}.{safe_task}.part")
        counter = {"received": 0, "lock": threading.Lock()}
        log(f"[{task_id}] probe done in {time.monotonic() - probe_t0:.2f}s, total={total}")

        if total and total > 1024 * 1024:
            # --- Multipart
            n = MAX_PARTS
            part_size = -(-total // n)
            work = DOWNLOAD_DIR / ".idman" / f"{safe_task}-{int(time.time())}"
            work.mkdir(parents=True, exist_ok=True)
            threads, errors = [], []

            def worker(i, s, e):
                try:
                    stream_range(url, headers, s, e, work / f"part{i}", task_id, counter, total)
                except Exception as ex:
                    errors.append(str(ex))

            for i in range(n):
                s, e = i * part_size, min(total - 1, (i + 1) * part_size - 1)
                if s > e:
                    break
                t = threading.Thread(target=worker, args=(i, s, e), daemon=True)
                threads.append(t); t.start()
            for t in threads:
                t.join()
            if errors:
                raise RuntimeError("; ".join(errors))
            with open(tmp_final, "wb") as out:
                for i in range(len(threads)):
                    with open(work / f"part{i}", "rb") as pf:
                        while (b := pf.read(CHUNK)):
                            out.write(b)
        else:
            # --- Single stream (server without Range, or tiny file)
            req = make_request(url, headers)
            with urllib.request.urlopen(req, timeout=60) as resp:
                if total is None:
                    cl = resp.headers.get("Content-Length")
                    total = int(cl) if cl and cl.isdigit() else 0
                last_report = time.monotonic()
                with open(tmp_final, "wb") as out:
                    while (chunk := resp.read(CHUNK)):
                        out.write(chunk)
                        with counter["lock"]:
                            counter["received"] += len(chunk)
                            received = counter["received"]
                        now = time.monotonic()
                        if now - last_report >= 0.5:
                            last_report = now
                            write_message({"type": "progress", "taskId": task_id,
                                           "received": received, "total": total or 0})

        dest_final = unique_path(DOWNLOAD_DIR, dest.name)
        os.replace(tmp_final, dest_final)
        tmp_final = None  # moved: nothing to clean up
        log(f"[{task_id}] done -> {dest_final}")
        write_message({"type": "done", "taskId": task_id, "path": str(dest_final),
                       "received": counter["received"], "total": total or 0})
    except Exception as e:
        msg = f"{type(e).__name__}: {e}" if not isinstance(e, RuntimeError) else str(e)
        log(f"[{task_id}] FAILED: {msg}\n{traceback.format_exc()}")
        write_message({"type": "error", "taskId": task_id, "error": msg})
    finally:
        # Parts are not resumable across tasks yet: drop the scratch data.
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)
        if tmp_final is not None and tmp_final.exists():
            try:
                tmp_final.unlink()
            except OSError:
                pass


def main() -> int:
    workers: list[threading.Thread] = []
    log(f"host started (pid={os.getpid()})")
    while True:
        try:
            msg = read_message()
        except Exception as e:
            log(f"read error: {e}")
            break
        if msg is None:
            break
        log(f"message: {msg.get('type')} task={msg.get('taskId')}")
        if msg.get("type") == "download" and msg.get("url"):
            t = threading.Thread(target=download_task, args=(msg,), daemon=True)
            t.start()
            workers.append(t)
        elif msg.get("type") == "ping":
            write_message({"type": "pong"})
    for t in workers:
        t.join()
    log("host exiting")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
