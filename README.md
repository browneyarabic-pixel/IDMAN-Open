# IDMAN Open

An open-source download manager for Windows that takes over downloads
automatically from Chrome/Edge, in the spirit of classic download managers:
parallel parts, resume, progress — without being a fork or copy of any
proprietary product.

## How it works

```
Chrome/Edge extension (Manifest V3)          Native host (Python, stdlib only)
  downloads.onCreated              ──►  host/idman_host.py over Native Messaging
  sends URL + filename + cookies        downloads to %USERPROFILE%\Downloads\IDMAN-Open
  cancels & erases the browser copy     multipart Range download (up to 4 parts,
                                        plain-stream fallback, retries)
```

- Communication: Chrome Native Messaging (`com.yassine.idman.open`),
  length-prefixed JSON over stdio. The extension opens a long-lived port per
  download and waits for the host's `done`/`error` message before cancelling
  the browser download.
- The extension popup has an on/off toggle (`Intercept downloads`).
- Diagnostics: `%LOCALAPPDATA%\IDMAN\idman-host.log`.
- Override the download folder with the `IDMAN_DOWNLOAD_DIR` environment variable.

## Install (development)

Requires Python 3.12+ on PATH. The registration script prefers console
`python.exe` over `pythonw.exe`: through a `.cmd` launcher, cmd.exe does not
wait for GUI-subsystem children, exits immediately, and the browser kills the
session ("Error when communicating with the native messaging host"). A
console window may flash briefly per download in this POC.

Notes from testing:
- The script copies `host/idman_host.py` into `%LOCALAPPDATA%\IDMAN` (ASCII
  path; the project path contains non-ASCII characters that cmd.exe mangles).
  **Re-run the script after editing the host.**
- Unpacked-extension IDs are derived from the extension folder path, so
  loading this exact `extension\` folder in Chrome or Edge gives the same ID
  (`gdbmpofjjlcoinbelaffkjbloemohied` on the original dev machine).
- The service worker keeps a long-lived native port (keep-alive) and scans
  in-progress downloads on startup, because `downloads.onCreated` alone can
  miss events while the worker is asleep (observed in Edge).

1. Load the extension:
   - Open `chrome://extensions` (or `edge://extensions`), enable
     **Developer mode**, choose **Load unpacked**, select the `extension\` folder.
   - Copy the 32-letter ID shown for "IDMAN Open".
2. Register the native host for the current user:
   ```powershell
   .\scripts\register-native-host.ps1 -ExtensionId <paste-id-here>
   ```
   This writes a launcher + manifest under `%LOCALAPPDATA%\IDMAN` and the
   `HKCU` NativeMessagingHosts keys for Chrome and Edge.
3. Restart the browser, then download any file: it should appear under
   `%USERPROFILE%\Downloads\IDMAN-Open` and vanish from the browser's
   download list.

## Layout

```
extension/   manifest.json, background.js, popup.html/js
host/        idman_host.py  (native messaging host + download engine)
scripts/     register-native-host.ps1
```

## Status / roadmap

- [x] Phase 1 (POC): extension intercepts a download, host downloads it
      (multipart when the server supports Range, single stream otherwise)
- [ ] Persistent queue with pause/resume across restarts (SQLite state)
- [ ] Desktop GUI (task list, speeds, settings)
- [ ] Packaging: single-file host/service, installer, published extension
- [ ] Firefox support

## License

MIT — see `LICENSE`. Personal/open-source project; no warranty.
Only download content you have the right to download.
