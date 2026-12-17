/**
 * Isolated BGMI Production / OCR module.
 * Does NOT touch live ranking teams[], broadcast(), or screenshot OCR.
 */

const fs = require("fs");
const path = require("path");
const { spawn } = require("child_process");
const multer = require("multer");

const LOGO_IMAGE_EXTS = [".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"];
const MIN_TEAM_NUMBER = 1;
const MAX_TEAM_NUMBER = 25;
const DEFAULT_CONFIRM_COUNT = 1;
const DEFAULT_COLOR = "#00FF66";
const LOG_MAX = 200;

function logoExtFromMime(mime) {
  const m = String(mime || "").toLowerCase();
  if (m.includes("jpeg") || m.includes("jpg")) return ".jpg";
  if (m.includes("png")) return ".png";
  if (m.includes("webp")) return ".webp";
  if (m.includes("gif")) return ".gif";
  if (m.includes("svg")) return ".svg";
  if (m.includes("bmp")) return ".bmp";
  return ".png";
}

function clampHexColor(raw, fallback = DEFAULT_COLOR) {
  const s = String(raw || "").trim();
  if (/^#[0-9a-fA-F]{6}$/.test(s)) return s.toUpperCase();
  if (/^#[0-9a-fA-F]{3}$/.test(s)) {
    const h = s.slice(1);
    return ("#" + h[0] + h[0] + h[1] + h[1] + h[2] + h[2]).toUpperCase();
  }
  return fallback;
}

function emptyActive() {
  return {
    detected: null,
    confirmed: null,
    teamName: "",
    logo: null,
    color: DEFAULT_COLOR,
    confidence: "none",
    updatedAt: null,
    fps: null,
    processMs: null,
    source: "",
  };
}

function emptyState() {
  return {
    teams: {},
    active: emptyActive(),
    confirmCount: DEFAULT_CONFIRM_COUNT,
    logs: [],
    ocrConnected: false,
    ocrLastSeenAt: null,
  };
}

function defaultSeedTeams() {
  return {
    "16": {
      teamName: "STIFFLER BROS",
      logo: null,
      color: "#00FF66",
    },
  };
}

function normalizeTeamNumber(raw) {
  const n = Math.floor(Number(raw));
  if (!Number.isFinite(n) || n < MIN_TEAM_NUMBER || n > MAX_TEAM_NUMBER) return null;
  return n;
}

function confidenceLabel(score) {
  const s = Number(score);
  if (!Number.isFinite(s)) return "LOW";
  if (s >= 0.85) return "HIGH";
  if (s >= 0.6) return "MEDIUM";
  return "LOW";
}

function isOcrRoiCalibrated(cfg) {
  if (!cfg || typeof cfg !== "object") return false;
  const roi = cfg.roi && typeof cfg.roi === "object" ? cfg.roi : {};
  const width = Math.floor(Number(roi.width) || 0);
  const height = Math.floor(Number(roi.height) || 0);
  return width >= 20 && height >= 15;
}

function mountProduction(opts) {
  const { app, io, dataDir, uploadsDir } = opts;

  const productionDir = path.join(uploadsDir, "production");
  const stateFile = path.join(dataDir, "production-state.json");
  const ocrConfigPath = path.join(__dirname, "..", "production-ocr", "config.json");
  const ocrDebugDir = path.join(__dirname, "..", "production-ocr", "debug");
  const ocrTestScript = path.join(__dirname, "..", "production-ocr", "test_ocr.py");
  const ocrPickRoiScript = path.join(__dirname, "..", "production-ocr", "pick_roi.py");
  const ocrWorkerScript = path.join(__dirname, "..", "production-ocr", "ocr_worker.py");
  const projectRoot = path.join(__dirname, "..");
  let state = emptyState();
  let persistTimer = null;
  /** @type {import('child_process').ChildProcess | null} */
  let ocrWorkerProc = null;

  /** @type {{ recent: number[], lastConfirmed: number|null }} */
  const confirmBuffer = { recent: [], lastConfirmed: null };

  if (!fs.existsSync(productionDir)) fs.mkdirSync(productionDir, { recursive: true });

  const logoUpload = multer({
    storage: multer.diskStorage({
      destination: (_req, _file, cb) => cb(null, productionDir),
      filename: (req, file, cb) => {
        let ext = path.extname(file.originalname || "").toLowerCase();
        if (!LOGO_IMAGE_EXTS.includes(ext)) ext = logoExtFromMime(file.mimetype);
        cb(null, `team-${req.params.number}-${Date.now()}${ext}`);
      },
    }),
    limits: { fileSize: 8 * 1024 * 1024 },
    fileFilter: (_req, file, cb) => {
      const ext = path.extname(file.originalname || "").toLowerCase();
      const mimeOk = typeof file.mimetype === "string" && file.mimetype.startsWith("image/");
      if (LOGO_IMAGE_EXTS.includes(ext) || mimeOk) return cb(null, true);
      cb(new Error(`Only image files allowed (${ext || file.mimetype || "unknown"})`));
    },
  });

  function persist() {
    try {
      if (!fs.existsSync(dataDir)) fs.mkdirSync(dataDir, { recursive: true });
      fs.writeFileSync(stateFile, JSON.stringify(state, null, 2));
    } catch (e) {
      console.warn("Could not save production-state.json:", e.message);
    }
  }

  function schedulePersist() {
    if (persistTimer) clearTimeout(persistTimer);
    persistTimer = setTimeout(() => {
      persistTimer = null;
      persist();
    }, 280);
  }

  function load() {
    try {
      if (!fs.existsSync(stateFile)) {
        state = emptyState();
        state.teams = defaultSeedTeams();
        persist();
        return;
      }
      const raw = JSON.parse(fs.readFileSync(stateFile, "utf8"));
      state = {
        teams: raw.teams && typeof raw.teams === "object" ? raw.teams : {},
        active: { ...emptyActive(), ...(raw.active && typeof raw.active === "object" ? raw.active : {}) },
        confirmCount: Math.max(1, Math.min(10, Math.floor(Number(raw.confirmCount) || DEFAULT_CONFIRM_COUNT))),
        logs: Array.isArray(raw.logs) ? raw.logs.slice(-LOG_MAX) : [],
        ocrConnected: Boolean(raw.ocrConnected),
        ocrLastSeenAt: raw.ocrLastSeenAt || null,
      };
      if (Object.keys(state.teams).length === 0) {
        state.teams = defaultSeedTeams();
        persist();
      }
      Object.keys(state.teams).forEach((key) => {
        const row = state.teams[key];
        if (!row || typeof row !== "object") return;
        row.teamName = String(row.teamName || "").trim().toUpperCase();
        row.color = clampHexColor(row.color, DEFAULT_COLOR);
      });
    } catch (e) {
      console.warn("Could not load production-state.json:", e.message);
      state = emptyState();
      state.teams = defaultSeedTeams();
    }
  }

  function appendLog(message) {
    const ts = new Date();
    const stamp = ts.toTimeString().slice(0, 8);
    const entry = { at: ts.toISOString(), stamp, message: String(message || "") };
    state.logs = [...(state.logs || []), entry].slice(-LOG_MAX);
    return entry;
  }

  function lookupTeam(number) {
    const key = String(number);
    const row = state.teams[key];
    if (!row || typeof row !== "object") {
      return { teamName: "", logo: null, color: DEFAULT_COLOR };
    }
    return {
      teamName: String(row.teamName || "").trim().toUpperCase(),
      logo: row.logo || null,
      color: clampHexColor(row.color, DEFAULT_COLOR),
    };
  }

  function publicPayload() {
    return {
      teams: state.teams,
      active: state.active,
      confirmCount: state.confirmCount,
      logs: state.logs,
      ocrConnected: state.ocrConnected,
      ocrLastSeenAt: state.ocrLastSeenAt,
    };
  }

  function emitProduction(extraLog) {
    if (extraLog) appendLog(extraLog);
    io.emit("productionUpdated", publicPayload());
    schedulePersist();
  }

  function resetConfirmBuffer() {
    confirmBuffer.recent = [];
    confirmBuffer.lastConfirmed = null;
  }

  function tryConfirm(number) {
    const need = Math.max(1, state.confirmCount || DEFAULT_CONFIRM_COUNT);
    confirmBuffer.recent.push(number);
    if (confirmBuffer.recent.length > need) confirmBuffer.recent.shift();
    if (confirmBuffer.recent.length < need) return null;
    const allSame = confirmBuffer.recent.every((n) => n === number);
    if (!allSame) return null;
    if (confirmBuffer.lastConfirmed === number) return null;
    confirmBuffer.lastConfirmed = number;
    return number;
  }

  function ingestOcr(payload, via = "socket") {
    const body = payload && typeof payload === "object" ? payload : {};
    const number = normalizeTeamNumber(body.number);
    const now = Date.now();

    state.ocrConnected = true;
    state.ocrLastSeenAt = now;

    if (number == null) {
      state.active = {
        ...state.active,
        confidence: confidenceLabel(body.confidence),
        fps: Number(body.fps) || state.active.fps,
        processMs: Number(body.processMs) || state.active.processMs,
        source: String(body.source || state.active.source || ""),
        updatedAt: now,
      };
      emitProduction();
      return publicPayload();
    }

    const prevDetected = state.active.detected;
    const prevConfirmed = state.active.confirmed;
    if (prevDetected !== number) {
      resetConfirmBuffer();
      if (prevConfirmed != null && prevConfirmed !== number) {
        state.active = {
          ...state.active,
          confirmed: null,
          teamName: "",
          logo: null,
          color: null,
        };
      }
    }

    const conf = confidenceLabel(body.confidence);
    state.active = {
      ...state.active,
      detected: number,
      confidence: conf,
      fps: Number(body.fps) || null,
      processMs: Number(body.processMs) || null,
      source: String(body.source || ""),
      updatedAt: now,
    };

    appendLog(`Detected: ${number}`);

    const confirmed = tryConfirm(number);
    if (confirmed != null) {
      const mapped = lookupTeam(confirmed);
      state.active = {
        ...state.active,
        confirmed,
        teamName: mapped.teamName || "",
        logo: mapped.teamName ? mapped.logo : null,
        color: mapped.teamName ? mapped.color : null,
        updatedAt: now,
      };
      appendLog(`Confirmed: ${confirmed}`);
      if (mapped.teamName) {
        appendLog(`Team: ${mapped.teamName}`);
        appendLog("Overlay updated");
      } else {
        appendLog(`No mapping for slot ${confirmed} — add team in admin`);
      }
    }

    emitProduction();
    return publicPayload();
  }

  function sendOk(res, extra) {
    res.json(extra ? { ...publicPayload(), ...extra } : publicPayload());
  }

  function sendErr(res, status, message) {
    res.status(status).json({ error: message });
  }

  load();

  app.get("/production", (_req, res) => {
    sendOk(res);
  });

  app.get("/production-overlay", (_req, res) => {
    res.redirect(302, "/overlay/production");
  });

  app.post("/production/teams", (req, res) => {
    const body = req.body && typeof req.body === "object" ? req.body : {};
    const number = normalizeTeamNumber(body.number);
    if (number == null) {
      sendErr(res, 400, `Team number must be ${MIN_TEAM_NUMBER}–${MAX_TEAM_NUMBER}.`);
      return;
    }
    const key = String(number);
    const prev = state.teams[key] || {};
    state.teams[key] = {
      teamName: String(body.teamName || prev.teamName || "").trim().toUpperCase(),
      logo: Object.prototype.hasOwnProperty.call(body, "logo") ? body.logo : prev.logo || null,
      color: clampHexColor(body.color != null ? body.color : prev.color, DEFAULT_COLOR),
    };
    if (state.active.confirmed === number) {
      const mapped = lookupTeam(number);
      state.active = { ...state.active, ...mapped, updatedAt: Date.now() };
    }
    emitProduction(`Mapping saved: #${number} ${state.teams[key].teamName}`);
    sendOk(res, { message: "Team mapping saved." });
  });

  app.delete("/production/teams/:number", (req, res) => {
    const number = normalizeTeamNumber(req.params.number);
    if (number == null) {
      sendErr(res, 400, "Invalid team number.");
      return;
    }
    const key = String(number);
    if (!state.teams[key]) {
      sendErr(res, 404, "Team mapping not found.");
      return;
    }
    delete state.teams[key];
    emitProduction(`Mapping removed: #${number}`);
    sendOk(res, { message: "Team mapping deleted." });
  });

  app.post("/production/teams/:number/logo", logoUpload.single("logo"), (req, res) => {
    const number = normalizeTeamNumber(req.params.number);
    if (number == null) {
      sendErr(res, 400, "Invalid team number.");
      return;
    }
    if (!req.file) {
      sendErr(res, 400, "No logo file uploaded.");
      return;
    }
    const key = String(number);
    if (!state.teams[key]) {
      state.teams[key] = { teamName: "", logo: null, color: DEFAULT_COLOR };
    }
    state.teams[key].logo = `/uploads/production/${req.file.filename}`;
    if (state.active.confirmed === number) {
      state.active.logo = state.teams[key].logo;
      state.active.updatedAt = Date.now();
    }
    emitProduction(`Logo uploaded: #${number}`);
    sendOk(res, { message: "Logo uploaded.", logo: state.teams[key].logo });
  });

  app.post("/production/ocr", (req, res) => {
    ingestOcr(req.body, "http");
    sendOk(res, { message: "OCR ingested." });
  });

  app.get("/production/ocr-config", (_req, res) => {
    try {
      if (!fs.existsSync(ocrConfigPath)) {
        sendErr(res, 404, "OCR config not found.");
        return;
      }
      const cfg = JSON.parse(fs.readFileSync(ocrConfigPath, "utf8"));
      res.json({ ...cfg, roiCalibrated: isOcrRoiCalibrated(cfg) });
    } catch (e) {
      sendErr(res, 500, e.message || "Could not read OCR config.");
    }
  });

  app.get("/production/ocr-debug/:name", (req, res) => {
    const name = path.basename(String(req.params.name || ""));
    if (!/^roi[a-zA-Z0-9_\-.]+$/.test(name)) {
      sendErr(res, 400, "Invalid debug file name.");
      return;
    }
    const file = path.join(ocrDebugDir, name);
    if (!fs.existsSync(file)) {
      sendErr(res, 404, "Debug image not found. Run OCR test first.");
      return;
    }
    res.sendFile(file);
  });

  function killOrphanOcrWorkers() {
    if (process.platform !== "win32") return;
    try {
      spawn(
        "powershell",
        [
          "-NoProfile",
          "-Command",
          "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine -like '*ocr_worker.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }",
        ],
        { stdio: "ignore" }
      ).unref();
    } catch {
      /* ignore */
    }
  }

  app.post("/production/ocr-start", (req, res) => {
    if (!fs.existsSync(ocrWorkerScript)) {
      sendErr(res, 404, "OCR worker script not found.");
      return;
    }
    try {
      if (fs.existsSync(ocrConfigPath)) {
        const cfg = JSON.parse(fs.readFileSync(ocrConfigPath, "utf8"));
        const mode = String(cfg.captureMode || "window").toLowerCase();
        if (mode === "window" && !isOcrRoiCalibrated(cfg) && !cfg.autoFindBadge) {
          sendErr(
            res,
            400,
            "Calibrate ROI first — drag a tight box on the white slot number in OBS (same place as your Detector overlay), then press ENTER."
          );
          return;
        }
      }
    } catch {
      /* continue — worker will log errors */
    }
    const force =
      req.body?.force === true ||
      req.body?.force === "1" ||
      req.query?.force === "1";
    const recentlyConnected =
      !force &&
      state.ocrConnected &&
      state.ocrLastSeenAt &&
      Date.now() - Number(state.ocrLastSeenAt) < 8000;
    if (recentlyConnected) {
      res.json({
        message: "OCR worker already connected. Send force=1 to restart.",
        alreadyRunning: true,
      });
      return;
    }
    try {
      killOrphanOcrWorkers();
      if (ocrWorkerProc && !ocrWorkerProc.killed) {
        try {
          ocrWorkerProc.kill();
        } catch {
          /* ignore */
        }
      }
      if (force) {
        resetConfirmBuffer();
        state.confirmCount = DEFAULT_CONFIRM_COUNT;
        state.active = emptyActive();
      }
      ocrWorkerProc = spawn("python", [ocrWorkerScript], {
        cwd: projectRoot,
        detached: true,
        stdio: "ignore",
      });
      ocrWorkerProc.unref();
      appendLog("OCR worker start requested");
      emitProduction();
      res.json({
        message: "OCR worker started — status should show CONNECTED within a few seconds.",
        alreadyRunning: false,
      });
    } catch (e) {
      sendErr(res, 500, e.message || "Could not start OCR worker.");
    }
  });

  app.post("/production/ocr-calibrate", (_req, res) => {
    if (!fs.existsSync(ocrPickRoiScript)) {
      sendErr(res, 404, "ROI picker script not found.");
      return;
    }
    try {
      const proc = spawn("python", [ocrPickRoiScript], {
        cwd: projectRoot,
        detached: true,
        stdio: "ignore",
      });
      proc.unref();
      res.json({
        message:
          "ROI picker opened on your PC. Drag a tight box on the white slot number only (e.g. 14), then press ENTER.",
      });
    } catch (e) {
      sendErr(res, 500, e.message || "Could not start ROI picker.");
    }
  });

  app.post("/production/ocr-test", (_req, res) => {
    if (!fs.existsSync(ocrTestScript)) {
      sendErr(res, 404, "OCR test script not found.");
      return;
    }
    if (!fs.existsSync(ocrDebugDir)) fs.mkdirSync(ocrDebugDir, { recursive: true });

    const proc = spawn("python", [ocrTestScript], { cwd: projectRoot });
    let stdout = "";
    let stderr = "";
    proc.stdout.on("data", (chunk) => {
      stdout += String(chunk);
    });
    proc.stderr.on("data", (chunk) => {
      stderr += String(chunk);
    });
    proc.on("close", (code) => {
      const rawPath = path.join(ocrDebugDir, "roi_raw.png");
      const detectedMatch = stdout.match(/Detected number:\s*(\d+)/i);
      res.json({
        ok: code === 0,
        code,
        stdout: stdout.trim(),
        stderr: stderr.trim(),
        detected: detectedMatch ? Number(detectedMatch[1]) : null,
        hasDebugImage: fs.existsSync(rawPath),
      });
    });
    proc.on("error", (err) => {
      sendErr(res, 500, err.message || "Could not run OCR test.");
    });
  });

  app.post("/production/ocr-config", (req, res) => {
    try {
      const body = req.body && typeof req.body === "object" ? req.body : {};
      let prev = {};
      if (fs.existsSync(ocrConfigPath)) {
        prev = JSON.parse(fs.readFileSync(ocrConfigPath, "utf8"));
      }
      const next = { ...prev, ...body };
      if (body.windowTitle != null) {
        next.windowTitle = String(body.windowTitle || "OBS").trim() || "OBS";
      }
      if (body.captureMode != null) {
        const mode = String(body.captureMode || "monitor").toLowerCase();
        next.captureMode = ["monitor", "camera", "window"].includes(mode) ? mode : "monitor";
      }
      if (body.roiRelative != null) {
        next.roiRelative = Boolean(body.roiRelative);
      }
      if (body.autoFindBadge != null) {
        next.autoFindBadge = Boolean(body.autoFindBadge);
      }
      if (body.maxTeamNumber != null) {
        next.maxTeamNumber = Math.max(1, Math.min(MAX_TEAM_NUMBER, Math.floor(Number(body.maxTeamNumber) || MAX_TEAM_NUMBER)));
      }
      if (body.roi && typeof body.roi === "object") {
        next.roi = {
          left: Math.max(0, Math.floor(Number(body.roi.left) || 0)),
          top: Math.max(0, Math.floor(Number(body.roi.top) || 0)),
          width: Math.max(0, Math.floor(Number(body.roi.width) || 0)),
          height: Math.max(0, Math.floor(Number(body.roi.height) || 0)),
        };
      }
      if (next.captureMode === "window") {
        next.roiRelative = true;
      }
      fs.writeFileSync(ocrConfigPath, JSON.stringify(next, null, 2));
      res.json({
        message: "OCR config saved.",
        config: { ...next, roiCalibrated: isOcrRoiCalibrated(next) },
      });
    } catch (e) {
      sendErr(res, 500, e.message || "Could not save OCR config.");
    }
  });

  app.post("/production/override", (req, res) => {
    const body = req.body && typeof req.body === "object" ? req.body : {};
    const number = normalizeTeamNumber(body.number);
    if (number == null) {
      sendErr(res, 400, "Invalid team number.");
      return;
    }
    resetConfirmBuffer();
    confirmBuffer.lastConfirmed = number;
    const mapped = lookupTeam(number);
    const now = Date.now();
    state.active = {
      ...emptyActive(),
      detected: number,
      confirmed: number,
      teamName: mapped.teamName || "",
      logo: mapped.teamName ? mapped.logo : null,
      color: mapped.teamName ? mapped.color : null,
      confidence: "MANUAL",
      updatedAt: now,
      source: "manual",
    };
    emitProduction(`Manual override: ${number}`);
    sendOk(res, { message: "Manual team override applied." });
  });

  app.post("/production/clear", (_req, res) => {
    resetConfirmBuffer();
    confirmBuffer.lastConfirmed = null;
    state.active = emptyActive();
    emitProduction("Active production cleared");
    sendOk(res, { message: "Production overlay cleared." });
  });

  io.on("connection", (socket) => {
    socket.emit("productionUpdated", publicPayload());

    socket.on("requestProduction", () => {
      socket.emit("productionUpdated", publicPayload());
    });

    socket.on("productionOcr", (payload) => {
      ingestOcr(payload, "socket");
    });

    socket.on("productionOcrHeartbeat", () => {
      state.ocrConnected = true;
      state.ocrLastSeenAt = Date.now();
      schedulePersist();
      socket.emit("productionUpdated", publicPayload());
    });

    socket.on("disconnect", () => {
      /* OCR worker may reconnect; stale flag cleared by timeout in panel if needed */
    });
  });

  setInterval(() => {
    if (!state.ocrLastSeenAt) return;
    const staleMs = Date.now() - state.ocrLastSeenAt;
    if (staleMs > 15000 && state.ocrConnected) {
      state.ocrConnected = false;
      io.emit("productionUpdated", publicPayload());
      schedulePersist();
    }
  }, 5000);

  console.log("Production OCR module: GET /production, overlay /production-overlay → /overlay/production");

  return { publicPayload, ingestOcr };
}

module.exports = mountProduction;
