// rpi-nfc-tablet: touch NFC sign-in kiosk for a Raspberry Pi 4 B
// Created by LunarcatOwO (https://github.com/LunarcatOwO)
// Copyright (C) 2026 LunarcatOwO
// SPDX-License-Identifier: GPL-3.0-or-later
//
// This program is free software: you can redistribute it and/or modify it
// under the terms of the GNU General Public License as published by the Free
// Software Foundation, either version 3 of the License, or (at your option)
// any later version. It comes WITHOUT ANY WARRANTY; see the LICENSE file.

// NFC Kiosk desktop app: boots the whole sign-in system and shows it.
//
// On launch, in order, with each step shown on screen:
//   1. the MariaDB database: checked, and started if it's on this Pi and down
//   2. the Python kiosk (python -m nfc_login --web-ui PORT) from the
//      rpi-nfc-tablet install, which brings up the NFC reader and the
//      live web page on :8080
//   3. the kiosk screen, fullscreen at 1024x600 (the 7 inch touchscreen)
// If any step fails, the screen says which and why, and it tries again.
// Quitting (Ctrl+Alt+Q, or System > Close the kiosk app) stops the kiosk, and the
// database too if this app started it. System > Restart the kiosk app, and an update
// installed from the admin menu, restart the app: it stops the kiosk and starts a fresh copy
// of itself, which runs whatever code is now on disk. The database keeps running.
//
// Options (command line, or the matching environment variable):
//   --home PATH     the rpi-nfc-tablet folder   NFC_KIOSK_HOME (default ~/rpi-nfc-tablet)
//   --config PATH   config.toml to use            NFC_KIOSK_CONFIG (default HOME/config.toml)
//   --port N        local port for the screen     NFC_KIOSK_PORT (default 8081)
//   --simulate      no card reader (try it on a PC)
//   --windowed      a 1024x600 window instead of fullscreen kiosk mode

const { app, BrowserWindow, globalShortcut, session } = require("electron");
const { spawn } = require("child_process");
const fs = require("fs");
const http = require("http");
const net = require("net");
const os = require("os");
const path = require("path");

// A command-line option (--name value), else the environment variable, else the default.
function option(name, envName, fallback) {
  const i = process.argv.indexOf(`--${name}`);
  if (i !== -1 && process.argv[i + 1]) return process.argv[i + 1];
  return process.env[envName] || fallback;
}

const HOME = path.resolve(option("home", "NFC_KIOSK_HOME", path.join(os.homedir(), "rpi-nfc-tablet")));
const CONFIG = option("config", "NFC_KIOSK_CONFIG", path.join(HOME, "config.toml"));
const PORT = Number(option("port", "NFC_KIOSK_PORT", "8081"));
const SIMULATE = process.argv.includes("--simulate");
const WINDOWED = process.argv.includes("--windowed");
const URL = `http://127.0.0.1:${PORT}/`;
const RETRY_SECONDS = 5;       // after a failed step, try the whole boot again
const DB_WAIT_SECONDS = 30;     // how long to wait for MariaDB to come up

let win = null;                 // the app's one window
let backend = null;             // the running Python kiosk process
// A restart hands this on, so the database is still stopped when the app finally quits.
let startedDatabase = process.env.NFC_KIOSK_STARTED_DB === "1";
let quitting = false;           // quit started: stop retrying
let shutDown = false;           // clean-up finished: really quit now
let restarting = false;         // quitting only to start again
// Started by systemd/nfc-kiosk.service (cage, no desktop): systemd brings the app back
// whenever it exits, so a restart just quits, and closing switches to the desktop.
const SERVICE = process.env.NFC_KIOSK_SERVICE === "1";
const MODE_SWITCH = ["-n", "/usr/bin/systemd-run", "--no-block", "--collect",
                     "--unit=nfc-kiosk-mode", "/usr/local/sbin/nfc-kiosk-mode"];
let logTail = [];               // last lines of the kiosk's log, shown when it fails
let steps = [];                 // the boot checklist on the status screen
let ready = false;              // the kiosk screen is showing (not the status page)

// What went wrong goes to logs/app.log in the repo folder (the kiosk program's
// own log is logs/kiosk.log), so it can still be read after a reboot.
const LOG_FILE = path.join(HOME, "logs", "app.log");
function note(message) {
  try {
    fs.mkdirSync(path.dirname(LOG_FILE), { recursive: true });
    if (fs.existsSync(LOG_FILE) && fs.statSync(LOG_FILE).size > 1_000_000) {
      fs.renameSync(LOG_FILE, LOG_FILE + ".1");   // keep it small: one old copy
    }
    const when = new Date().toLocaleString("sv-SE");   // 2026-12-04 09:30:00
    fs.appendFileSync(LOG_FILE, `${when} ${message}\n`);
  } catch { /* no log is better than no kiosk */ }
}

// Wayland (Raspberry Pi OS Bookworm and later) or X11, whichever the desktop runs.
app.commandLine.appendSwitch("ozone-platform-hint", "auto");
// Under cage, Wayland itself: "auto" would pick cage's X11 helper (Xwayland) instead.
if (process.env.NFC_KIOSK_SERVICE === "1") app.commandLine.appendSwitch("ozone-platform", "wayland");

// One copy at a time (two can't share the reader): opening NFC Kiosk again from
// the desktop menu just brings this one back. A restart's new copy may start
// while the old one is still exiting, so it waits for the lock instead of quitting.
const RELAUNCHED = process.env.NFC_KIOSK_RELAUNCHED === "1";
delete process.env.NFC_KIOSK_RELAUNCHED;
let haveLock = app.requestSingleInstanceLock();
if (!haveLock && !RELAUNCHED) app.exit(0);

// ------------------------------------------------------------ status screen

// The boot checklist: [id, label shown on screen].
const STEPS = [
  ["database", "Database"],
  ["python", "Kiosk program"],
  ["reader", "Card reader"],
  ["web", "Live web page (:8080)"],
  ["screen", "Kiosk screen"],
];

function resetSteps() {
  steps = STEPS.map(([id, label]) => ({ id, label, state: "wait", detail: "" }));
}

// Mark one step: state is wait / run / ok / off / warn / fail.
function step(id, state, detail = "") {
  const s = steps.find(x => x.id === id);
  if (s) Object.assign(s, { state, detail });
  render();
}

let status = { title: "Starting the kiosk…", message: "" };

// Push the checklist to the status page (loading.html draws it).
function render() {
  if (!win || ready) return;
  const data = { ...status, steps, log: status.showLog ? logTail.slice(-6).join("\n") : "" };
  win.webContents.executeJavaScript(`window.setStatus && setStatus(${JSON.stringify(data)})`)
    .catch(() => {});
}

// Show loading.html instead of the kiosk screen.
function showStatusPage() {
  ready = false;
  win.loadFile(path.join(__dirname, "loading.html")).then(render).catch(() => {});
}

// A step failed: say why, show the log, and boot again in a few seconds.
function fail(id, detail, message) {
  step(id, "fail", detail);
  status = { title: "The kiosk couldn't start", message: `${message} Trying again in ${RETRY_SECONDS} s.`,
             showLog: true };
  render();
  setTimeout(() => { if (!quitting) boot(true); }, RETRY_SECONDS * 1000);
}

// ------------------------------------------------------------ 1. database

// Run a command and wait for it; resolves to its exit code and error output.
function run(cmd, args, timeoutMs) {
  return new Promise(resolve => {
    const child = spawn(cmd, args, { timeout: timeoutMs });
    let err = "";
    child.stderr.on("data", d => { err += d; });
    child.on("error", e => resolve({ code: -1, err: e.message }));
    child.on("exit", code => resolve({ code, err: err.trim() }));
  });
}

// Where the database is, read from config.toml.
function databaseAddress() {
  // Just enough TOML to find [database] host/port; defaults match config.py.
  let host = "localhost", port = 3306, section = "";
  try {
    for (const raw of fs.readFileSync(CONFIG, "utf8").split("\n")) {
      const line = raw.replace(/#.*/, "").trim();
      const head = line.match(/^\[(.+)\]$/);
      if (head) { section = head[1].trim(); continue; }
      const kv = line.match(/^(\w+)\s*=\s*"?([^"]*)"?$/);
      if (section === "database" && kv) {
        if (kv[1] === "host") host = kv[2];
        if (kv[1] === "port") port = Number(kv[2]);
      }
    }
  } catch { /* no config file: defaults */ }
  return { host, port };
}

// True if something accepts a connection on host:port within 1.5 s.
function reachable({ host, port }) {
  return new Promise(resolve => {
    const sock = net.connect({ host, port, timeout: 1500 });
    sock.on("connect", () => { sock.destroy(); resolve(true); });
    sock.on("error", () => resolve(false));
    sock.on("timeout", () => { sock.destroy(); resolve(false); });
  });
}

// Step 1: make sure MariaDB is answering, starting it if it's on this Pi.
async function ensureDatabase() {
  const addr = databaseAddress();
  step("database", "run", `${addr.host}:${addr.port}`);
  if (await reachable(addr)) return step("database", "ok", "running");
  if (!["localhost", "127.0.0.1", "::1"].includes(addr.host)) {
    return fail("database", "not reachable", `The database at ${addr.host}:${addr.port} isn't answering.`);
  }
  step("database", "run", "starting MariaDB…");
  // Raspberry Pi OS lets the desktop user sudo without a password; -n never asks.
  const result = await run("sudo", ["-n", "systemctl", "start", "mariadb"], 60_000);
  if (result.code === 0) startedDatabase = true;
  else if (!logTail.some(l => l.startsWith("systemctl start mariadb"))) {
    logTail = logTail.concat(`systemctl start mariadb: ${result.err}`).slice(-12);
  }
  // Give it up to DB_WAIT_SECONDS to start accepting connections.
  for (let i = 0; i < DB_WAIT_SECONDS; i++) {
    if (await reachable(addr)) return step("database", "ok", startedDatabase ? "started" : "running");
    await new Promise(r => setTimeout(r, 1000));
  }
  return fail("database", "won't start",
              "MariaDB isn't running. Check it with: sudo systemctl status mariadb.");
}

// ------------------------------------------------------------ 2. the Python kiosk

// The install's own Python (with its packages) if there is one.
function python() {
  const venv = path.join(HOME, ".venv", "bin", "python");
  return fs.existsSync(venv) ? venv : "python3";
}

// Startup lines from nfc_login/__main__.py and web/server.py -> steps.
const PROGRESS = [
  [/active season: (.*)/, m => step("database", "ok", `season ${m[1]}`)],
  [/NFC reader: (.*)/, m => step("reader", "ok", m[1])],
  [/live page on (\S+)/, () => step("web", "ok", "port 8080")],
  [/web page not started on port (\d+): (.*)/, m => step("web", "warn", m[2])],
  [/live page: off/, () => step("web", "off", "off")],
  [/kiosk screen at/, () => step("screen", "run", "")],
];

// Commands from the kiosk on its own pipe (fd 3, NFC_KIOSK_CONTROL_FD), never from the
// log: the log also carries web page requests, which anyone on the network can word.
// 2.5 s first so the screen can be read.
const CONTROL = {
  close: () => setTimeout(close, 2500),                // System > 6 in the admin menu
  restart: () => setTimeout(restart, 2500),            // System > 5, or an update installed
  minimize: () => setTimeout(minimize, 2500),          // System > 9
};

// Close the kiosk. As a service, show the Pi's desktop instead: nfc-kiosk-mode stops
// this service (which quits the app through SIGTERM) and starts the desktop.
async function close() {
  if (quitting) return;
  if (SERVICE) {
    const result = await run("sudo", [...MODE_SWITCH, "desktop"], 15_000);
    if (result.code === 0) return;
    note(`couldn't switch to the desktop (${result.err.trim()}): quitting instead`);
  }
  app.quit();   // as a service, systemd starts it again in a few seconds
}

// Hide the window; the Python kiosk keeps running, so card scans still count.
// Not as a service: there's no desktop to hide it on (the menu doesn't offer it).
function minimize() {
  if (!win || SERVICE) return;
  if (WINDOWED) return win.minimize();
  win.setKiosk(false);                    // desktops won't minimize a kiosk window
  setTimeout(() => win.minimize(), 300);  // give it a moment to leave fullscreen
}

// Back from the taskbar or the desktop menu: fullscreen kiosk again.
function showKiosk() {
  if (!win) return;
  if (win.isMinimized()) win.restore();
  if (!WINDOWED && !win.isKiosk()) win.setKiosk(true);
  win.show();
  win.focus();
}

// Quit, then start a fresh copy of the app (System > 5, or after an update).
function restart() {
  if (quitting) return;
  restarting = true;
  if (SERVICE) return app.quit();   // systemd starts the new copy
  process.env.NFC_KIOSK_RELAUNCHED = "1";
  process.env.NFC_KIOSK_STARTED_DB = startedDatabase ? "1" : "";
  // relaunch() starts a new copy once this one has quit (before-quit stops the kiosk
  // first). An AppImage must be started through its own file, not the unpacked one.
  if (process.env.APPIMAGE) app.relaunch({ execPath: process.env.APPIMAGE, args: process.argv.slice(1) });
  else app.relaunch();
  app.quit();
}

// Step 2: start the Python kiosk and follow its log to tick off the steps.
function startBackend() {
  const args = ["-m", "nfc_login", "--web-ui", String(PORT)];
  if (fs.existsSync(CONFIG)) args.push("--config", CONFIG);
  if (SIMULATE) args.push("--simulate");
  step("python", "run", path.basename(python()));
  if (!fs.existsSync(path.join(HOME, "nfc_login"))) {
    return fail("python", "not found", `No rpi-nfc-tablet in ${HOME}. Use --home to point at it.`);
  }
  const child = spawn(python(), args, {
    cwd: HOME,
    env: { ...process.env, PYTHONUNBUFFERED: "1", NFC_KIOSK_CONTROL_FD: "3" },
    stdio: ["ignore", "pipe", "pipe", "pipe"],   // stdin, stdout, stderr, fd 3 = control pipe
  });
  backend = child;
  // Control pipe: one command per line ("close" or "restart").
  let control = "";
  child.stdio[3].on("data", chunk => {
    control += String(chunk);
    const lines = control.split("\n");
    control = lines.pop();   // keep a half-received line for the next chunk
    for (const line of lines) {
      if (backend === child && Object.hasOwn(CONTROL, line)) CONTROL[line]();
    }
  });
  // The kiosk's log: copied to our output, kept for the error screen, and
  // matched against PROGRESS to tick off steps.
  let buffer = "";
  const read = chunk => {
    process.stdout.write(chunk);
    buffer += String(chunk);
    const lines = buffer.split("\n");
    buffer = lines.pop();
    for (const line of lines) {
      if (!line.trim()) continue;
      logTail = logTail.concat(line).slice(-12);
      if (steps.find(s => s.id === "python").state === "run") step("python", "ok", "running");
      for (const [pattern, apply] of PROGRESS) {
        const m = line.match(pattern);
        if (m) apply(m);
      }
    }
  };
  child.stdout.on("data", read);
  child.stderr.on("data", read);
  child.on("error", err => logTail.push(`Couldn't start ${python()}: ${err.message}`));
  child.on("exit", (code, signal) => {
    if (backend === child) backend = null;
    if (quitting) return;
    note(`kiosk program stopped (code ${code}, signal ${signal})\n  ` + logTail.slice(-6).join("\n  "));
    // Whatever was still starting is what broke (e.g. the reader not wired).
    const broken = steps.find(s => s.state === "run" || s.state === "wait") || steps[1];
    showStatusPage();
    fail(broken.id, `stopped (code ${code})`, "The kiosk program stopped.");
  });
  return true;
}

// True once the kiosk's web server answers.
function answering(timeoutMs = 1000) {
  return new Promise(resolve => {
    const req = http.get(URL + "api/kiosk", res => { res.resume(); resolve(res.statusCode === 200); });
    req.on("error", () => resolve(false));
    req.setTimeout(timeoutMs, () => { req.destroy(); resolve(false); });
  });
}

// Watchdog: a kiosk program that's still running but stopped answering (the
// "Kiosk service not responding" pill) is restarted after WATCHDOG_MISSES checks
// in a row, instead of waiting for someone to reboot the Pi. Before it's
// stopped it's asked to write what every thread was doing to logs/crash.log.
const WATCHDOG_SECONDS = 10;
const WATCHDOG_MISSES = 3;
let misses = 0;
setInterval(async () => {
  const child = backend;
  if (!ready || !child || quitting) { misses = 0; return; }
  if (await answering(5000)) { misses = 0; return; }
  if (backend !== child || ++misses < WATCHDOG_MISSES) return;
  misses = 0;
  note(`kiosk program not answering for ${WATCHDOG_MISSES * WATCHDOG_SECONDS} s: restarting it`);
  child.kill("SIGUSR1");                              // stack dump into logs/crash.log
  setTimeout(() => child.kill("SIGKILL"), 1000);    // the exit handler starts it again
}, WATCHDOG_SECONDS * 1000);

// Step 3: when the kiosk answers, swap the status page for the kiosk screen.
async function waitThenShow(child) {
  for (;;) {
    if (quitting || backend !== child) return;
    if (await answering()) break;
    await new Promise(r => setTimeout(r, 500));
  }
  step("screen", "ok");
  status = { title: "Starting the kiosk…", message: "" };
  await new Promise(r => setTimeout(r, 600));   // a moment to see everything ticked
  if (quitting || backend !== child) return;
  ready = true;
  win.loadURL(URL + (WINDOWED ? "" : "?kiosk=1"));
}

// ------------------------------------------------------------ boot and shutdown

// Run the steps in order. Called at launch and again after any failure.
async function boot(retry = false) {
  if (quitting) return;
  resetSteps();
  // On a retry the last error stays on screen until this attempt gets past it.
  status = retry ? { ...status, message: "Trying again…" } : { title: "Starting the kiosk…", message: "" };
  if (!retry) logTail = [];
  showStatusPage();
  await ensureDatabase();
  if (quitting || steps[0].state !== "ok") return;   // fail() already set up a retry
  if (startBackend() !== true) return;
  waitThenShow(backend);
}

// Stop the Python kiosk: politely first, forcefully after 5 s.
function stopBackend() {
  return new Promise(resolve => {
    if (!backend) return resolve();
    const child = backend;
    const timer = setTimeout(() => { child.kill("SIGKILL"); resolve(); }, 5000);
    child.once("exit", () => { clearTimeout(timer); resolve(); });
    child.kill("SIGINT");   // lets Python release the GPIO pins
  });
}

// Clean up before quitting: stop the kiosk (and MariaDB if we started it).
async function shutdown() {
  quitting = true;
  // A restart leaves the database running for the new copy of the app.
  const stopDatabase = startedDatabase && !restarting;
  if (win) {
    ready = false;
    resetSteps();
    status = restarting
      ? { title: "Restarting the kiosk…", message: "Back in a few seconds." }
      : { title: "Shutting down…", message: "Stopping the kiosk" +
          (stopDatabase ? " and the database." : ".") };
    showStatusPage();
  }
  await stopBackend();
  if (stopDatabase) await run("sudo", ["-n", "systemctl", "stop", "mariadb"], 30_000);
}

// One fullscreen window, locked down: it can't browse anywhere else.
function createWindow() {
  win = new BrowserWindow({
    width: 1024,
    height: 600,
    fullscreen: !WINDOWED,
    kiosk: !WINDOWED,
    autoHideMenuBar: true,
    backgroundColor: "#0f1318",
    title: "Team Sign In",
    // The pages get no access to Node.js or the Pi's files. Sounds may play without a
    // tap first (a card scan's chime), and pinching doesn't zoom the screen.
    webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true,
                      autoplayPolicy: "no-user-gesture-required" },
  });
  win.setMenu(null);
  // A two-finger pinch can't zoom the kiosk (fails harmlessly if the page is reloading).
  win.webContents.setVisualZoomLevelLimits(1, 1).catch(() => {});
  // The window only ever shows the local kiosk page or the status page.
  win.webContents.on("will-navigate", (event, url) => {
    if (!url.startsWith(URL) && !url.startsWith("file://")) event.preventDefault();
  });
  win.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  // The page itself crashed (out of memory, a GPU fault...): without this the
  // window just stays black until a reboot. Log it and load the page again.
  win.webContents.on("render-process-gone", (_event, details) => {
    note(`screen page crashed (${details.reason}, exit code ${details.exitCode})`);
    if (quitting) return;
    setTimeout(() => {
      if (!win || quitting) return;
      if (ready) win.loadURL(URL + (WINDOWED ? "" : "?kiosk=1"));
      else showStatusPage();
    }, 1000);
  });
  // A page frozen for 20 s is crashed on purpose, which reloads it (above).
  let frozen = null;
  win.webContents.on("unresponsive", () => {
    note("screen page not responding");
    clearTimeout(frozen);
    frozen = setTimeout(() => {
      note("screen page still frozen after 20 s: reloading it");
      win.webContents.forcefullyCrashRenderer();
    }, 20_000);
  });
  win.webContents.on("responsive", () => { clearTimeout(frozen); frozen = null; });
  // Wayland doesn't always report "restore", so getting focus back counts too.
  for (const event of ["restore", "focus"]) {
    win.on(event, () => { if (!WINDOWED && !win.isMinimized() && !win.isKiosk()) win.setKiosk(true); });
  }
}

app.on("second-instance", showKiosk);
// The GPU or another helper process died: Chromium restarts it, but note it.
app.on("child-process-gone", (_event, d) => note(`${d.type} process gone (${d.reason}, exit code ${d.exitCode})`));

app.whenReady().then(() => {
  // Refuse every permission request (camera, microphone, ...).
  session.defaultSession.setPermissionRequestHandler((_wc, _perm, done) => done(false));
  globalShortcut.register("Control+Alt+Q", close);
  createWindow();
  note(`app started (pid ${process.pid})`);
  boot();
  // A restarted copy takes the lock once the old copy has gone.
  if (!haveLock) {
    const timer = setInterval(() => {
      if ((haveLock = app.requestSingleInstanceLock())) clearInterval(timer);
    }, 1000);
  }
});

// Every quit goes through here: hold it until shutdown() has cleaned up.
app.on("before-quit", event => {
  if (shutDown) return;
  event.preventDefault();
  if (quitting) return;
  shutdown().finally(() => { shutDown = true; app.quit(); });
});
app.on("window-all-closed", () => app.quit());
for (const sig of ["SIGTERM", "SIGINT"]) process.on(sig, () => app.quit());
