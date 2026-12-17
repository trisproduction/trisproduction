# BGMI Production OCR Worker



Python sidecar that reads **team numbers only** from the OBS/game HUD gold badge and sends them to the Node production module.



## Prerequisites



1. Install [Tesseract OCR](https://github.com/UB-Mannheim/tesseract/wiki) on Windows.

2. Python 3.10+



## Setup



```bash

npm run ocr:install

```



## Configure



Edit `config.json` or use the admin panel (**BGMI Production / OCR**):



- `serverUrl` — Node API (default `http://127.0.0.1:3001`)

- `captureMode` — `"window"` (recommended), `"monitor"`, or `"camera"`

- `windowTitle` — partial window title match, e.g. `"OBS"` or `"BGMI"`

- `monitorIndex` — `0` = auto primary monitor (monitor mode only)

- `cameraIndex` — 0 = first camera / OBS Virtual Camera

- `roiRelative` — `true` for window/camera mode (ROI relative to window frame)

- `roi` — `{ left, top, width, height }` crop for the **gold team number badge only**

- `tesseractPath` — optional path to `tesseract.exe`



## Calibrate ROI (required first time)



1. Open OBS with the game HUD visible (gold team number badge on screen).

2. Run:



```bash

npm run ocr:pick-roi

```



3. Drag a **tight box around ONLY the gold number** (e.g. `12`) — not Team name or player name.

4. Press **ENTER**.



## Test



Use **Test OCR now** in admin, or:



```bash

npm run ocr:test

```



Check `production-ocr/debug/roi_raw.png` — the crop must show only the gold number.



## Run



```bash

npm run ocr:start

```



Or double-click `start-ocr.bat` on Windows.



The worker connects via Socket.IO and emits `productionOcr`. Team name, logo, and color are resolved on the server from your mapping table (e.g. `#12` → FF + logo).



## OBS



Add a Browser Source:



```

http://localhost:3001/production-overlay

```



(or `http://localhost:5173/overlay/production` in dev)


