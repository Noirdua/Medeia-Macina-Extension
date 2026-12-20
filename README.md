# Medeia-Macina-Extension

Browser extension (Manifest V3, Edge and Chrome) that drives **mpv through Medeia-Macina**:

- Search your Hydrus library by tags (audio-only toggle), see title/artist/album and thumbnails, and **play or queue** results (one, or all) in mpv.
- Control mpv from the popup: play/pause, previous/next, ±10 s, seek bar, volume, now playing and the playlist (click an entry to jump to it).
- Right-click menu: **Play this page in mpv** (YouTube etc.: the host resolves the page URL with Medeia's own yt-dlp plugin, the same path the Medeia mpv UI uses, instead of mpv's built-in ytdl hook), **Play / Queue link in mpv**, **Send page/link to Hydrus** (runs Medeia's `file -download -url … | file -add -plugin hydrusnetwork -instance rpi` one-shot; the result shows up as an mpv OSD and in the CLI checkout's `Log\medeia-oneshot-*.log`).

It replaces the playback side of [hydrusnetwork-player](https://github.com/Noirdua/hydrusnetwork-player) and its open-in-mpv userscript: no web server, `mpv-handler://` registration, or userscript manager is needed.

## How it works

```
popup ──one long-lived chrome.runtime.connectNative port──▶ (context menu: short-lived port per click) host/medeia_host.py (Python, Medeia's venv)
        │                                                     ├─ Medeia mpv plugin (plugins/mpv/mpv_ipc.py): start or reuse mpv
        │                                                     │  on the same IPC pipe as the REPL (\\.\pipe\mpv-medios-macina)
        │                                                     └─ Medeia CLI one-shot: scripts/cli_entry.py pipeline …
        └── Hydrus client API (search_files / file_metadata / thumbnails) fetched directly by the extension
```

Media URLs passed to mpv are `/get_files/file?file_id=…&Hydrus-Client-API-Access-Key=…`, because mpv can't send the header for them. The host redacts the key from the status it returns.

The popup keeps ONE native port open while it is visible; the host pushes mpv status only while the popup is watching (about once a second, and only when something changed). Closing the popup disconnects the port and the host exits. The service worker has no timers and no polling.

Host ops: `ping`, `watch`/`unwatch` (push `status` events), `get_logs`, `set_debug`, `play` (`items`, `mode` = replace|append), `control` (toggle, pause, play, next, prev, stop, seek, volume, jump), `status`, `pipeline`, `send_to_hydrus`, `job` (reads the one-shot `.status.json` by pid).

## Install on Windows (Edge)

Requirements: the split Medeia-Macina checkouts — `Medeia-Macina-CLI` and `Medeia-Macina-API` (with `.venv` and the mpv plugin under `plugins\mpv`) — plus mpv. The old single-repo layout still works too.

1. Clone this repo, for example to `C:\Users\<you>\Medeia-Macina-Extension`.
2. Register the native host. From that folder, in PowerShell (no admin needed, it writes to HKCU):
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\install-host.ps1 -MedeiaPath "C:\path\to\Medeia-Macina-CLI"
   ```
   It auto-detects `Medeia-Macina-API` in the same folder or beside the CLI checkout (override with `-ApiPath`), picks `<API>\.venv\Scripts\python.exe` by default (then `<CLI>\.venv`, then `py`/`python`; override with `-PythonPath`), and writes `medeia_path`, `api_path` and `python_path` to `host\host_config.json`. It also writes `host\medeia_host.bat` and `host\com.medeia.macina.json`, and registers them under
   `HKCU\Software\Microsoft\Edge\NativeMessagingHosts\com.medeia.macina` (and the same key for Chrome). The Settings page can override the same paths; leave them empty to use the installer values.
3. In Edge, open `edge://extensions`, turn on **Developer mode**, click **Load unpacked**, and pick the `extension` folder.
   The extension id must be `mkocmimaopednlkdnfdedaaphnkhijab`. It is pinned by the `key` in the manifest and allowed by the installer.
4. Open the extension's **Settings**:
   - Hydrus API URL (for example `http://<rpi-ip>:45869`) and access key. Accept the site-access prompt when you save.
   - Instance name: `rpi`.
   - The Medeia CLI/API folders and Python can stay empty because they come from the installer.

   Then click **Test connection**. It should report Hydrus OK, native host OK, the Medeia CLI path and the auto-detected Medeia API path.
5. Restart Edge if the popup says the native host is not installed.

Uninstall with `scripts\uninstall-host.ps1` and remove the extension.

**Troubleshooting:** "Specified native messaging host not found" means step 2 didn't register the host, or Edge wasn't restarted. "Error when communicating with the native messaging host" usually means `host_config.json` / `medeia_host.bat` still point at an old Python path or folder; re-run step 2. For other host errors, run `host\medeia_host.bat` by hand to catch Python errors. "Send to Hydrus" failures are written to the newest `Log\medeia-oneshot-*.log` under the CLI checkout; the host drives the new API frontend (`MM_ROOT` points at the API checkout so config and the API token are loaded from its DB).

## Logs and bug reports

| What | Where |
| --- | --- |
| Native host log (rotating, about 1 MB x 3, access keys stripped) | `<Medeia-Macina-CLI>\Log\medeia-extension-host.log` |
| mpv's own log (yt-dlp/ffmpeg errors, load failures; written by every mpv the host starts) | `<Medeia-Macina-CLI>\Log\mpv-extension.log` |
| mpv helper log (yt-dlp resolve timings) | `<Medeia-Macina-API>\Log\medeia-mpv-helper.log` |
| One-shot runs ("Send to Hydrus") | `<Medeia-Macina-CLI>\Log\medeia-oneshot-*.log` (fallback: API `Log\`) |
| Extension log (last 500 entries: host connects/disconnects, errors, Hydrus failures) | `chrome.storage.local`, shown in the report |

**Export a report:** extension **Settings → Bug report → Copy debug info** or **Download log**. It bundles the extension version, browser, settings with the access key redacted, the extension log, and the tail of the host log and the newest one-shot log. Turn on **Debug logging** there only when asked (it logs request timings and status polls, so it is off by default).

## Updating

`git pull` in this folder, then **reload the extension** at `edge://extensions` (the host is read from this folder, so no installer re-run is needed unless the Medeia path or Python changed).

## Development

```
npm test              # extension lint/build checks + Hydrus helper tests (node --test)
python -m pytest -q   # host protocol tests; the mpv integration test needs mpv and the
                      # Medeia-Macina-CLI / Medeia-Macina-API checkouts next to this repo
python scripts/measure_host.py spawn|port|idle [secs]   # host CPU / spawns per minute
npm run build         # dist/medeia-macina-extension.zip
```

## The toolbar icon, quality and shortcuts (v0.4.0)

**The icon tells you if the page can be played.** On a page yt-dlp or mpv can play, the toolbar icon is coloured with a green badge dot and the tooltip says e.g. *Play in mpv (YouTube)*. Everywhere else it is grey, with no badge, and the tooltip says *Medeia Macina*.

- Matching is **local and cheap**: a set lookup against a cached list of the sites yt-dlp supports (about 3,800), plus a built-in list (YouTube, youtu.be, YouTube Music, Vimeo, SoundCloud, Twitch, Bandcamp, X/Twitter, Reddit, TikTok, Dailymotion, Instagram, Facebook, Google Drive, and more) and direct media files (.mp4, .mkv, .webm, .mp3, .flac, .m3u8 …). It never starts the native host when you switch tabs or navigate.
- It is **smarter than the domain**: on YouTube the icon lights up for `/watch`, `/shorts`, `/live`, `/embed` and `/playlist`, not for the home page, search results or channel pages. Twitch, Reddit, X, TikTok, Instagram, SoundCloud, Bandcamp and Vimeo have similar rules; any other yt-dlp site lights up on pages that are not its front page.
- The site list is fetched **once** from Medeia (the `ytdlp_domains` host op, one short host run), cached in `chrome.storage.local`, and refreshed on install/update, from **Settings → Refresh yt-dlp site list**, or opportunistically at most once a day (when you use the popup, a shortcut or a menu; there are no timers or alarms). If the host is missing the built-in list keeps working.
- The icon is repainted on tab switch and on URL changes only. The `tabs` permission is what lets the extension read the tab URL for this; the URL is matched locally and never sent anywhere.

**Quality.** Settings → *Default quality*: Best, 2160p, 1440p, 1080p, 720p, 480p, 360p, Audio only. The popup has a one-off override for the current play. Choices up to 1080p prefer H.264 (avc1) so mpv can hardware-decode, then any codec at that height, then the best single file; 1440p and 2160p take what the site has (YouTube only offers VP9/AV1 there). Best is `bv*+ba/b`, Audio only is `bestaudio/best`. The old **audioOnly** setting was a *Hydrus search filter*, not a playback option; it is migrated to **searchAudioOnly** (same value) and the popup turns it on by default when the quality is Audio only.

**Shortcuts** (rebind at `edge://extensions/shortcuts`): **Alt+Shift+P** plays the current page, **Alt+Shift+Q** queues it.

**Right-click menus.** *Play in mpv* and *Queue in mpv* appear on links and pages only when they are playable (matched with the same cached site list); *Send to Hydrus* stays everywhere.

**Other options.** *Default play mode* (replace or queue) for the Play button, menu and shortcut. *Remember volume* applies the volume you set in the popup to new plays. A `&t=621s` / `?t=1h2m3s` / `#t=30` start time in the URL is honoured. Queueing while nothing is playing just plays.

**Not done (on purpose):** per-site quality profiles, subtitle/language choices, sponsorblock, playlists expansion in the popup, and detecting playable `<video>` elements inside arbitrary pages (that needs content scripts and broad host permissions).

## "mpv opens but the video never starts"

1. Open **Settings → Bug report → Download log**; the report now includes the mpv log (`Log\mpv-extension.log`) and the host's `play ...`, `ytdlp resolve ...`, `mpv pid=... argv=...`, `post-play check` lines.
2. The popup shows `Could not play: <reason>` when yt-dlp fails, and `mpv did not start playing` when mpv ends up idle with errors in its log.
3. The host never starts mpv except for an explicit play, and never restarts it after you close it. Closing mpv logs `mpv pid=N exited with code C`.
4. mpv started by the host is launched with `--script-opts=medeia-python_path=<host python>,medeia-cli_path=...` so Medeia's Lua helper uses the same interpreter as the host (not a bare `python` from PATH).

## "mpv is busy" / mpv stuck or closed (v0.3.1)

- Every play first **probes** mpv with one IPC round trip (2 s): `ok`, `absent`, or `unresponsive` (the pipe accepts a connection but mpv never answers, e.g. an mpv whose window closed but whose process is still alive).
- An unresponsive mpv gets 3 s, then the host kills the mpv process(es) that own `\\.\pipe\mpv-medios-macina` (`taskkill /PID … /T /F`) and starts a fresh one. An `mpv.exe` that owns the pipe name without serving it is killed the same way. The popup has a **Restart mpv** button whenever mpv is reported stuck.
- The popup's "mpv is busy…" line shows seconds and clears itself as soon as mpv answers; after 12 s without a reply it becomes "mpv is not responding" with the Restart button.
- yt-dlp resolve has a hard 45 s deadline with a clear error; a newer play supersedes an older one still resolving (the old one can no longer load over it); googlevideo readiness checks run in parallel with a 4 s cap.
- mpv is started with `--network-timeout=20` and, on Windows, with `CREATE_BREAKAWAY_FROM_JOB` (falls back if the browser's job forbids it) so closing the popup cannot take mpv down with the host.
- Each stage logs its timing: `mpv probe before play`, `play: mpv ready in`, `ytdlp resolve: helper module ready in … (yt-dlp <version>)`, `ytdlp resolve ok in`, `post-play (ytdlp): PLAYING Xs after loadfile, Ys after the play request`, `mpv NOT RESPONDING`, `recovering stuck mpv`; the helper log adds `yt-dlp extract took` and `url-ready #i … in`.

Manual cleanup if something is still stuck (PowerShell):

```powershell
taskkill /IM mpv.exe /T /F
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'medeia_host.py|pipeline_helper.py' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
```
