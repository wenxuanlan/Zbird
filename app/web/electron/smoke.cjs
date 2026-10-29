// Offline shell check only. Never import main.cjs or production helpers here.
const electron = require('electron');
let finished = false;
let timer;
function finish(code) {
  if (finished) return;
  finished = true;
  clearTimeout(timer);
  console.log(code === 0 ? 'SMOKE_OK: offline shell/preload' : 'SMOKE_FAILED');
  if (electron && electron.app) electron.app.exit(code);
  else process.exitCode = code;
}

(async () => {
  if (!electron || !electron.app) throw new Error('Electron app required');
  const { app, BrowserWindow, ipcMain, session } = electron;
  const fs = require('fs');
  const path = require('path');
  const os = require('os');
  // Refuse inherited sandbox bypasses rather than silently testing a weaker shell.
  if (app.commandLine.hasSwitch('no-sandbox') || app.commandLine.hasSwitch('disable-setuid-sandbox')) {
    throw new Error('Sandbox required');
  }
  const temp = path.resolve(os.tmpdir());
  for (const root of [path.resolve(__dirname, '../../..')]) {
    const rel = path.relative(root, temp);
    if (!rel || (!rel.startsWith('..' + path.sep) && rel !== '..' && !path.isAbsolute(rel))) {
      throw new Error('Production temp directory refused');
    }
  }
  // Reject redirected temp roots; create our own unpredictable child, never accept a profile argument.
  if (fs.realpathSync(temp).toLowerCase() !== temp.toLowerCase()) throw new Error('Redirected temp');
  const profile = fs.mkdtempSync(path.join(temp, 'zbird-smoke-'));
  for (const name of ['userData', 'sessionData', 'logs', 'crashDumps']) app.setPath(name, profile);
  app.commandLine.appendSwitch('disable-background-networking');
  app.commandLine.appendSwitch('disable-component-update');
  app.enableSandbox();
  // ponytail: retain the isolated temp profile; cleanup only after Chromium has fully exited.
  timer = setTimeout(() => finish(1), 10000);
  await app.whenReady();
  if (finished) return;
  const isolated = session.fromPartition('smoke', { cache: false });
  isolated.webRequest.onBeforeRequest((details, callback) => callback({ cancel: !details.url.startsWith('data:') }));
  isolated.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
  isolated.setPermissionCheckHandler(() => false);
  ipcMain.handle('zb:info', () => ({ root: profile, logs: profile, base: '', version: app.getVersion() }));
  for (const channel of ['zb:start-all', 'zb:stop-all', 'zb:open-logs']) {
    ipcMain.handle(channel, () => { throw new Error('Unavailable in offline smoke'); });
  }
  // An early quit is not a successful smoke assertion.
  ipcMain.handle('zb:quit', () => finish(1));
  const win = new BrowserWindow({
    show: false,
    webPreferences: { session: isolated, sandbox: true, contextIsolation: true, nodeIntegration: false,
      preload: path.join(__dirname, 'preload.cjs') },
  });
  win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  for (const event of ['will-navigate', 'will-redirect', 'will-attach-webview']) {
    win.webContents.on(event, (e) => e.preventDefault());
  }
  win.webContents.on('render-process-gone', () => finish(1));
  win.webContents.on('preload-error', () => finish(1));
  win.on('closed', () => finish(1));
  await win.loadURL('data:text/html;charset=utf-8,' + encodeURIComponent(
    '<!doctype html><meta http-equiv="Content-Security-Policy" content="default-src \'none\'"><title>Offline smoke</title>'));
  const ok = await win.webContents.executeJavaScript(
    'window.zhuniao?.在软件里 === true && window.zhuniao.版本().then(v => typeof v === "string" && v.length > 0)');
  finish(ok === true ? 0 : 1);
})().catch(() => finish(1));
