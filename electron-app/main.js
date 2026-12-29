"use strict";

const { app, BrowserWindow, Menu, dialog, ipcMain, nativeTheme, shell } = require("electron");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const net = require("node:net");
const path = require("node:path");

const BACKEND_SCRIPT = path.join(__dirname, "backend", "server.py");
const READY_TIMEOUT_MS = 120000;

let mainWindow = null;
let backendProcess = null;
let backendUrl = null;
let backendErrorLog = "";
let quitting = false;
let backendStopRequested = false;
const BACKEND_FORCE_KILL_MS = 12000;
const BACKEND_GIVE_UP_MS = 14000;

function findPython() {
  const candidates = [];
  if (process.env.SURVEILLANCE_PYTHON) candidates.push(process.env.SURVEILLANCE_PYTHON);
  candidates.push(
    path.resolve(__dirname, "..", "..", ".venv", "Scripts", "python.exe"),
    path.resolve(__dirname, "..", ".venv", "Scripts", "python.exe"),
    path.resolve(__dirname, "..", "..", ".venv", "bin", "python"),
    path.resolve(__dirname, "..", ".venv", "bin", "python")
  );
  for (const candidate of candidates) {
    if (candidate && fs.existsSync(candidate)) return candidate;
  }
  return process.platform === "win32" ? "python" : "python3";
}

function findFreePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address();
      server.close(() => resolve(port));
    });
  });
}

function checkStatus(url) {
  return new Promise((resolve) => {
    const request = http.get(`${url}/api/status`, { timeout: 2000 }, (response) => {
      response.resume();
      resolve(response.statusCode === 200);
    });
    request.on("timeout", () => {
      request.destroy();
      resolve(false);
    });
    request.on("error", () => resolve(false));
  });
}

async function startBackend() {
  const port = await findFreePort();
  const url = `http://127.0.0.1:${port}`;
  const python = findPython();

  backendProcess = spawn(python, ["-u", BACKEND_SCRIPT, "--port", String(port)], {
    cwd: __dirname,
    env: {
      ...process.env,
      SURVEILLANCE_PORT: String(port),
      PYTHONIOENCODING: "utf-8",
      // Reconnect enabled cameras at startup unless the user turns it off.
      SURVEILLANCE_AUTO_CONNECT: process.env.SURVEILLANCE_AUTO_CONNECT ?? "1",
    },
    stdio: ["pipe", "pipe", "pipe"],
    windowsHide: true,
  });

  backendProcess.stdout.on("data", (chunk) => {
    process.stdout.write(`[backend] ${chunk}`);
  });
  backendProcess.stderr.on("data", (chunk) => {
    const text = chunk.toString();
    backendErrorLog = (backendErrorLog + text).slice(-4000);
    process.stderr.write(`[backend:err] ${text}`);
  });
  backendProcess.on("exit", (code, signal) => {
    if (quitting) return;
    const detail = backendErrorLog.trim() || "No backend error output was captured.";
    dialog.showErrorBox(
      "Backend stopped",
      `The Python detection backend exited unexpectedly (code ${code ?? "?"}, signal ${signal ?? "none"}).\n\n${detail}`
    );
    app.quit();
  });

  const deadline = Date.now() + READY_TIMEOUT_MS;
  while (Date.now() < deadline) {
    if (backendProcess.exitCode !== null) {
      throw new Error(backendErrorLog.trim() || "Backend exited before it became ready.");
    }
    if (await checkStatus(url)) {
      return url;
    }
    await new Promise((resolve) => setTimeout(resolve, 400));
  }
  throw new Error("The backend did not become ready in time.");
}

function stopBackend() {
  const child = backendProcess;
  backendProcess = null;
  if (!child) return Promise.resolve();
  return new Promise((resolve) => {
    let settled = false;
    let forceTimer = null;
    let giveUpTimer = null;
    const finish = () => {
      if (settled) return;
      settled = true;
      clearTimeout(forceTimer);
      clearTimeout(giveUpTimer);
      resolve();
    };
    child.once("exit", finish);
    // Closing stdin tells the backend to shut down and finish queued work.
    try {
      child.stdin.end();
    } catch (_error) {
      /* ignore */
    }
    // Force termination only when the graceful shutdown does not finish in time.
    forceTimer = setTimeout(() => {
      try {
        child.kill();
      } catch (_error) {
        /* ignore */
      }
    }, BACKEND_FORCE_KILL_MS);
    giveUpTimer = setTimeout(finish, BACKEND_GIVE_UP_MS);
  });
}

function sendMenuAction(action) {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send("menu-action", action);
  }
}

function buildMenu() {
  const isMac = process.platform === "darwin";
  const template = [
    ...(isMac
      ? [
          {
            label: app.name,
            submenu: [
              { role: "about" },
              { type: "separator" },
              {
                label: "Settings…",
                accelerator: "CmdOrCtrl+,",
                click: () => sendMenuAction("open-settings"),
              },
              { type: "separator" },
              { role: "hide" },
              { role: "hideOthers" },
              { role: "unhide" },
              { type: "separator" },
              { role: "quit" },
            ],
          },
        ]
      : []),
    {
      label: "&File",
      submenu: [
        {
          label: "Add Camera…",
          accelerator: "CmdOrCtrl+N",
          click: () => sendMenuAction("add-camera"),
        },
        {
          label: "Connect All Cameras",
          accelerator: "CmdOrCtrl+Shift+C",
          click: () => sendMenuAction("connect-all"),
        },
        {
          label: "Disconnect All Cameras",
          click: () => sendMenuAction("disconnect-all"),
        },
        { type: "separator" },
        ...(!isMac
          ? [
              {
                label: "Settings…",
                accelerator: "CmdOrCtrl+,",
                click: () => sendMenuAction("open-settings"),
              },
              { type: "separator" },
            ]
          : []),
        { role: isMac ? "close" : "quit", label: isMac ? "Close Window" : "Quit" },
      ],
    },
    {
      label: "&Edit",
      submenu: [
        { role: "undo" },
        { role: "redo" },
        { type: "separator" },
        { role: "cut" },
        { role: "copy" },
        { role: "paste" },
        { role: "selectAll" },
      ],
    },
    {
      label: "&View",
      submenu: [
        {
          label: "Show or Hide Cameras Panel",
          accelerator: "CmdOrCtrl+B",
          click: () => sendMenuAction("toggle-sidebar"),
        },
        {
          label: "Show or Hide Alerts Panel",
          accelerator: "CmdOrCtrl+Alt+B",
          click: () => sendMenuAction("toggle-inspector"),
        },
        { type: "separator" },
        { label: "Reload", accelerator: "CmdOrCtrl+R", click: () => mainWindow?.webContents.reload() },
        { role: "toggleDevTools" },
        { type: "separator" },
        { role: "resetZoom" },
        { role: "zoomIn" },
        { role: "zoomOut" },
        { type: "separator" },
        { role: "togglefullscreen" },
      ],
    },
    {
      label: "&Window",
      submenu: [
        { role: "minimize" },
        { role: "zoom" },
        ...(isMac ? [{ type: "separator" }, { role: "front" }] : [{ role: "close" }]),
      ],
    },
    {
      role: "help",
      submenu: [
        {
          label: "About Industrial Safety Monitor",
          click: () => {
            dialog.showMessageBox(mainWindow, {
              type: "info",
              title: "Industrial Safety Monitor",
              message: "Industrial Safety Monitor",
              detail:
                `Desktop monitoring dashboard for the Industrial Safety AI surveillance system.\n\n` +
                `Version ${app.getVersion()}\n` +
                `Backend: ${backendUrl || "not connected"}\n` +
                `Mode: Live monitoring (demo and replay never send SMS).`,
              buttons: ["OK"],
            });
          },
        },
        {
          label: "Open Evidence Folder",
          click: () => sendMenuAction("open-evidence-folder"),
        },
      ],
    },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

function createWindow(url) {
  mainWindow = new BrowserWindow({
    width: 1380,
    height: 860,
    minWidth: 960,
    minHeight: 640,
    show: false,
    title: "Industrial Safety Monitor",
    backgroundColor: nativeTheme.shouldUseDarkColors ? "#000000" : "#f2f2f7",
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });

  mainWindow.once("ready-to-show", () => mainWindow.show());
  mainWindow.on("closed", () => {
    mainWindow = null;
  });
  mainWindow.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  mainWindow.webContents.on("did-fail-load", (_event, code, description, url) => {
    console.error(`[renderer] Failed to load ${url}: ${description} (${code})`);
  });
  mainWindow.webContents.on("console-message", (event) => {
    const level = event && event.level;
    const message = event && event.message;
    if (!message) return;
    const text = `[renderer:${level}] ${message}`;
    if (level === "error" || level === "warning") console.error(text);
    else console.log(text);
  });
  mainWindow.webContents.on("will-navigate", (event, target) => {
    if (!target.startsWith("file://")) event.preventDefault();
  });
  mainWindow.loadFile(path.join(__dirname, "renderer", "index.html"), {
    query: { api: url },
  });
}

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on("second-instance", () => {
    if (mainWindow) {
      if (mainWindow.isMinimized()) mainWindow.restore();
      mainWindow.focus();
    }
  });

  app.whenReady().then(async () => {
    try {
      backendUrl = await startBackend();
    } catch (error) {
      dialog.showErrorBox(
        "Unable to start the detection backend",
        `${error.message}\n\nMake sure the project's Python environment is installed:\n` +
          `  cd AI-surveillance-system/industrial_safety_ai\n  python -m pip install -r requirements.txt\n\n` +
          `Or set SURVEILLANCE_PYTHON to a Python executable.`
      );
      app.quit();
      return;
    }
    buildMenu();
    createWindow(backendUrl);

    ipcMain.handle("open-evidence-folder", () => {
      const evidenceDir = path.resolve(__dirname, "..", "industrial_safety_ai", "evidence");
      if (fs.existsSync(evidenceDir)) shell.openPath(evidenceDir);
      return evidenceDir;
    });
  });

  app.on("before-quit", (event) => {
    quitting = true;
    if (backendProcess && !backendStopRequested) {
      // Wait for the backend to finish queued incident writes before the app exits.
      backendStopRequested = true;
      event.preventDefault();
      stopBackend().finally(() => app.quit());
    }
  });

  app.on("window-all-closed", () => {
    app.quit();
  });

  app.on("activate", () => {
    if (BrowserWindow.getAllWindows().length === 0 && backendUrl) createWindow(backendUrl);
  });
}
