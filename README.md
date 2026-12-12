# Medeia-Macina-Extension

Browser extension (Manifest V3, Edge and Chrome) that drives **mpv through Medeia-Macina**:

- Search your Hydrus library by tags (audio-only toggle), see title/artist/album and thumbnails, and **play or queue** results (one, or all) in mpv.
- Control mpv from the popup: play/pause, previous/next, ±10 s, seek bar, volume, now playing and the playlist (click an entry to jump to it).
- Right-click menu: **Play this page in mpv** (YouTube etc., mpv uses yt-dlp), **Play / Queue link in mpv**, **Send page/link to Hydrus** (runs Medeia's `file -download -url … | file -add -plugin hydrusnetwork -instance rpi` one-shot; the result shows up as an mpv OSD and in `Medeia-Macina\Log\medeia-oneshot-*.log`).

It replaces the playback side of [hydrusnetwork-player](https://github.com/Noirdua/hydrusnetwork-player) and its open-in-mpv userscript: no web server, `mpv-handler://` registration, or userscript manager is needed.

## How it works

```
popup / context menu ──chrome.runtime.sendNativeMessage──▶ host/medeia_host.py (Python, Medeia's venv)
        │                                                     ├─ Medeia mpv plugin (plugins/mpv/mpv_ipc.py): start or reuse mpv
        │                                                     │  on the same IPC pipe as the REPL (\\.\pipe\mpv-medios-macina)
        │                                                     └─ Medeia CLI one-shot: scripts/cli_entry.py pipeline …
        └── Hydrus client API (search_files / file_metadata / thumbnails) fetched directly by the extension
```

Media URLs passed to mpv are `/get_files/file?file_id=…&Hydrus-Client-API-Access-Key=…`, because mpv can't send the header for them. The host redacts the key from the status it returns.

Host ops: `ping`, `play` (`items`, `mode` = replace|append), `control` (toggle, pause, play, next, prev, stop, seek, volume, jump), `status`, `pipeline`, `send_to_hydrus`, `job` (reads the one-shot `.status.json` by pid).

## Install on Windows (Edge)

Requirements: a working Medeia-Macina checkout with the mpv plugin installed (`plugins\mpv`), plus mpv and Python (Medeia's `.venv`).

1. Clone this repo, for example to `C:\Users\<you>\Medeia-Macina-Extension`.
2. Register the native host. From that folder, in PowerShell (no admin needed, it writes to HKCU):
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\install-host.ps1 -MedeiaPath "C:\path\to\Medeia-Macina"
   ```
   It picks `<Medeia>\.venv\Scripts\python.exe` by default (override with `-PythonPath`). It writes `host\host_config.json`, `host\medeia_host.bat` and `host\com.medeia.macina.json`, and registers them under
   `HKCU\Software\Microsoft\Edge\NativeMessagingHosts\com.medeia.macina` (and the same key for Chrome).
3. In Edge, open `edge://extensions`, turn on **Developer mode**, click **Load unpacked**, and pick the `extension` folder.
   The extension id must be `mkocmimaopednlkdnfdedaaphnkhijab`. It is pinned by the `key` in the manifest and allowed by the installer.
4. Open the extension's **Settings**:
   - Hydrus API URL (for example `http://<rpi-ip>:45869`) and access key. Accept the site-access prompt when you save.
   - Instance name: `rpi`.
   - The Medeia folder and Python can stay empty because they come from the installer.

   Then click **Test connection**. It should report Hydrus OK, native host OK and the Medeia path.
5. Restart Edge if the popup says the native host is not installed.

Uninstall with `scripts\uninstall-host.ps1` and remove the extension.

**Troubleshooting:** "Specified native messaging host not found" means step 2 didn't register the host, or Edge wasn't restarted. For host errors, run `host\medeia_host.bat` by hand to catch Python errors. "Send to Hydrus" failures are written to the newest `Medeia-Macina\Log\medeia-oneshot-*.log`.

## Development

```
npm test              # extension lint/build checks + Hydrus helper tests (node --test)
python -m pytest -q   # host protocol tests; the mpv integration test needs mpv and the
                      # Medeia-Macina / Medeia-Macina-Plugin checkouts next to this repo
npm run build         # dist/medeia-macina-extension.zip
```
