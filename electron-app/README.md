# Industrial Safety Monitor (Electron desktop app)

A desktop dashboard for the `industrial_safety_ai` surveillance pipeline. It keeps the
existing Python detection stack and adds a native window with live camera tiles,
performance metrics, alerts, and evidence review.

The interface follows the Apple design skill tokens: system fonts, semantic light/dark
colors from `prefers-color-scheme`, 4.5:1 text contrast, glass only on the sidebar and
toolbar, text + dot severity labels, and no external fonts, icons, or network assets.

## Requirements

- Node.js 18+ and npm (dependencies are already installed in `node_modules/`)
- The project virtual environment at `D:/projects/tanmay/.venv`
  (otherwise set `SURVEILLANCE_PYTHON` to a Python executable that has
  `industrial_safety_ai/requirements.txt` installed)

## Run

```bash
cd AI-surveillance-system/electron-app
npm start
```

`npm start` opens the window, starts `backend/server.py` on a free local port, and waits
for `/api/status` before showing the UI. Closing the window stops the backend.

Check syntax only:

```bash
npm run check
```

## How it works

| File | Role |
| --- | --- |
| `main.js` | Electron main process: finds Python, spawns the backend, creates the window and native menu, owns the app lifecycle |
| `preload.js` | Exposes `window.desktop.onMenuAction` and `openEvidenceFolder` to the renderer |
| `backend/server.py` | Local HTTP + MJPEG API (stdlib only) over the existing `InferenceManager`, camera workers, alert worker, alert manager, and notification service |
| `renderer/index.html`, `styles.css`, `app.js` | Dashboard UI: sidebar camera list, toolbar, metrics, capability callout, camera grid, alerts inspector, dialogs |

The renderer talks only to `http://127.0.0.1:<port>` from the backend. Cameras keep
running in the backend when their tile is hidden, so switching layouts or collapsing
the panels does not stop detection.

## Features

- Camera tiles with separate Connection and AI status pills, capture/AI frame ages, and live detection labels
- Connection states: Offline, Connecting, Online, Retrying, Failed, Replay finished. Retrying cameras show **Retry now** and **Stop retrying** on the tile
- AI states per camera: Loading models, Warming up, AI active, AI degraded, AI stale, AI unavailable. **AI active** appears only after that camera's own frames were analyzed and the required detectors are loaded
- Live previews share one WebSocket connection (`/api/ws`), so grid layouts up to 4x4 do not hit browser connection limits. Tiles reconnect and retry automatically
- Layout switch: 1x1, 2x2, 3x3, 4x4. Selecting a camera in the sidebar pins it into the visible grid; a note lists other connected cameras that keep monitoring off-screen
- Connect, disconnect, connect-all, disconnect-all, add camera (USB index, video file, or RTSP/HTTP URL), remove camera. Bulk connect returns per-camera errors
- USB camera auto-detection: the backend scans USB indices 0 to 9 shortly after start and every 15 s. A detected USB camera that is not registered yet is added (for example `CAM-USB-1`, "USB camera 1") and connected. Registered USB indices are never probed, so running cameras are not touched. The Add Camera dialog also scans when it opens and lists every USB device: detected ones get a **Use** button, registered ones show their camera name
- Restricted zone per camera: press the zone button on a tile. Draw a box on a snapshot of the camera picture, or type the box corners as percentages of the frame, then give the zone a name and save. The tile shows "Zone: name" and the annotated picture draws the box. A person inside the box logs a restricted area intrusion. "Clear zone" removes it. Zones are saved in the camera row, so they survive restarts and also work for disconnected cameras
- Input modes: USB and RTSP/HTTP streams are **live**; recorded video files are **replay** and never send SMS alerts. Sidebar and tile show a Replay marker, and a banner explains that replay notifications are off
- Recorded files play at their native speed and end in a **Replay finished** state. Press **Replay** to watch again
- Metrics: inference FPS, oldest AI frame age (active cameras only; dash when none), alert latency P95, dropped frames, plus a detection-limit callout
- Alerts inspector with search, Live/Demo/Replay/All source filter, acknowledge/resolve actions, and evidence snapshots. Cards update in place, so keyboard focus is kept across refreshes
- Desktop toasts for new alerts and backend errors, and a banner when the backend is unreachable
- Native menu: File (Add Camera, Connect All, Disconnect All, Settings, Quit), View (toggle sidebar `Ctrl+B`, toggle alerts `Ctrl+Alt+B`, reload, dev tools, zoom, full screen), Help (About, Open Evidence Folder)
- Responsive layout below 900 px, reduced-transparency and reduced-motion support, visible keyboard focus rings
- Closing the app waits for the backend to finish queued work (bounded) before forcing it to stop

## Notes

- Camera sources are shown in a safe form in the UI: RTSP credentials and query values are hidden, and file sources show only the file name.
- The `.env` file of `industrial_safety_ai` controls notification settings (`TWILIO_SMS_ENABLED`, etc.). The backend reports `sms_enabled` from that environment. Only live incidents can enqueue notifications; replay, demo and unknown sources are rejected in the notification queue, including on retry.
- Detections from recorded files are stored with source type `replay`. Detection limits come from the loaded model: helmet and vest checks appear as unavailable unless the fire/smoke + PPE model is present.
- Enabled registered cameras reconnect automatically at startup. Set `SURVEILLANCE_AUTO_CONNECT=0` before `npm start` to keep them disconnected. Set `SURVEILLANCE_AUTO_DISCOVERY=0` to turn off USB camera detection.
- If the model or camera is already in use by another running instance of the desktop app, stop that instance first.
