# IDMAN Open

A free, open-source download manager for Windows. It takes over downloads from
Chrome/Edge and fetches them in parallel parts. It is written from scratch and
is not a fork or copy of any proprietary download manager.

![IDMAN Open window, shown with sample data](docs/screenshot.png)

## Features

- Takes over browser downloads, or downloads a direct link with **Add URL**
- Up to 4 parallel connections per file, with retries
- Pause, resume and cancel, with progress for each part
- Download list with multi-select delete (files can go to the Recycle Bin)
- If IDMAN fails, the browser copy of the download is resumed
- Python standard library only; no `pip install`

## Requirements

- Windows 10 or later
- Python 3.12 or later, including Tcl/Tk (tkinter)
- Chrome or Edge. Development was done with Chrome; Edge is less tested.

## Install

1. Download or clone this project into a folder you will keep.
2. Open `chrome://extensions`, turn on **Developer mode**, choose
   **Load unpacked** and select the `extension` folder.
3. Copy the 32-letter ID shown for **IDMAN Open**.
4. In PowerShell, from the project folder:

   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\register-native-host.ps1 -ExtensionId YOUR_ID
   ```

5. Restart the browser.

Files are saved to `Downloads\IDMAN-Open`. The window opens when a download
starts, or from **IDMAN Open** in the Start menu.

Run the script again after updating or editing anything in `host`.

## Known limitations

- Downloads cannot be resumed after a computer restart.
- A paused download is cancelled in IDMAN if the browser closes.
- **Add URL** needs a direct file link and has no browser cookies, so links that
  require signing in will fail.
- At most 2 browser downloads are handed to IDMAN at once.
- A console window may appear briefly when a download starts.

## Privacy

The extension asks for access to all sites so it can pass the cookies of a
download to the program on your computer. The program uses them to request that
file. Its log, `%LOCALAPPDATA%\IDMAN\idman-host.log`, contains file names and
folder paths, so check it before sharing it.

## Uninstall

Remove the extension, then delete:

- `%LOCALAPPDATA%\IDMAN`
- the `com.yassine.idman.open` keys under
  `HKCU\Software\Google\Chrome\NativeMessagingHosts` and
  `HKCU\Software\Microsoft\Edge\NativeMessagingHosts`
- the **IDMAN Open** Start menu shortcut

## How it works

The extension sends the link, file name and cookies to `host/idman_host.py`
through Native Messaging. The host writes progress to small status files, which
the window (`host/idman_gui.py`) reads. The browser copy is paused while IDMAN
works, removed when IDMAN finishes, and resumed if it fails.

## Roadmap

- Resume after restart
- One-step installer
- Firefox support

## License

MIT, see `LICENSE`. The bundled Sun Valley theme has its own MIT license, see
`THIRD_PARTY_NOTICES.md`. No warranty. Only download content you have the right
to download.
