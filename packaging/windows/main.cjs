'use strict';
const { app, BrowserWindow, Menu, Tray, ipcMain, session, shell, dialog } = require('electron');
const { randomBytes } = require('node:crypto');
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const readline = require('node:readline');

const check = process.argv.includes('--verify-install');
const home = check ? fs.mkdtempSync(path.join(app.getPath('temp'), 'Zbird-check-2.7-'))
                   : path.join(app.getPath('appData'), 'Zbird', '2.7');
const logs = path.join(home, 'logs');
const install = path.resolve(process.resourcesPath, '..', '..');
const icon = path.join(install, 'icon.ico');
const profile = path.join(home, 'desktop');
fs.mkdirSync(logs, { recursive: true });
fs.mkdirSync(profile, { recursive: true });
app.setPath('userData', profile);
app.setPath('sessionData', profile);
app.setAppUserModelId('org.zbird.desktop.27');
if (check) app.disableHardwareAcceleration();
let backend, origin, main, chat, tray, stopping = false;
const key = randomBytes(32).toString('hex');
const report = (s) => fs.appendFileSync(path.join(logs, 'desktop.log'), new Date().toISOString() + ' ' + s + '\n');

function startBackend() {
  return new Promise((resolve, reject) => {
    const env = { ...process.env };
    for (const k of Object.keys(env)) if (/^(ZB_|PYTHON|ELECTRON_|NODE_OPTIONS)/i.test(k)) delete env[k];
    const fd = fs.openSync(path.join(logs, 'backend.log'), 'a');
    try {
      backend = spawn(path.join(install, 'python', 'python.exe'),
        ['-I', '-B', '-X', 'utf8', path.join(install, 'launcher.py')],
        { cwd: home, env, windowsHide: true, stdio: ['pipe', 'pipe', fd] });
    } finally { fs.closeSync(fd); }
    const timer = setTimeout(() => reject(Error('backend timeout')), 60000);
    backend.once('error', reject);
    backend.stdin.on('error', () => reject(Error('backend pipe')));
    backend.stdin.write(key + '\n');
    backend.once('exit', (code) => {
      clearTimeout(timer);
      if (!stopping) fail('backend exited: ' + code);
    });
    readline.createInterface({ input: backend.stdout }).on('line', line => {
      const match = /^ZB_READY ([0-9]{1,5})$/.exec(line);
      if (match && !origin && !stopping) {
        clearTimeout(timer);
        origin = 'http://127.0.0.1:' + match[1];
        resolve();
      }
    });
  });
}

function stop(code = 0) {
  if (stopping) return;
  stopping = true;
  if (tray) tray.destroy();
  for (const w of BrowserWindow.getAllWindows()) w.destroy();
  if (!backend?.pid || backend.exitCode !== null || backend.signalCode) return app.exit(code);
  const timer = setTimeout(() => {
    report('shutdown timeout');
    if (!check) dialog.showErrorBox('竹鸟', '后端尚未结束，软件将等待其完成。请检查日志。');
  }, 30000);
  backend.once('exit', (status) => {
    clearTimeout(timer);
    report('backend stopped: ' + status);
    app.exit(status === 0 ? code : 1);
  });
  backend.stdin.end('stop\n');
}

function fail(message) {
  if (stopping) return;
  report(message);
  if (!check) dialog.showErrorBox('竹鸟无法运行', '请查看日志：' + logs);
  stop(1);
}

function own(contents) {
  return !!contents && [main, chat].some(w => w && !w.isDestroyed() && w.webContents === contents);
}
function secureSession() {
  const s = session.defaultSession;
  s.setPermissionRequestHandler((_w, _p, cb) => cb(false));
  s.setPermissionCheckHandler(() => false);
  s.webRequest.onBeforeSendHeaders((d, cb) => {
    const url = new URL(d.url);
    const top = d.resourceType === 'mainFrame';
    const trusted = own(d.webContents) && url.origin === origin && !stopping &&
      (top ? url.pathname === '/' : d.resourceType !== 'subFrame' &&
        d.frame === d.webContents.mainFrame && new URL(d.webContents.getURL()).origin === origin);
    if (!trusted) return cb({ cancel: true });
    const headers = d.requestHeaders;
    for (const name in headers) if (name.toLowerCase() === 'x-zb-token') delete headers[name];
    headers['x-zb-token'] = key;
    cb({ requestHeaders: headers });
  });
  s.on('will-download', (event, item) => {
    if (new URL(item.getURL()).origin !== origin) event.preventDefault();
  });
  function handle(name, fn) {
    ipcMain.handle(name, event => {
      if (!own(event.sender) || event.senderFrame !== event.sender.mainFrame ||
          new URL(event.senderFrame.url).origin !== origin) throw Error('Invalid sender');
      return fn();
    });
  }
  handle('info', () => ({ root: home, base: origin, logs, version: app.getVersion() }));
  handle('logs', () => shell.openPath(logs));
  handle('chat', () => openChat());
  handle('exit', () => { setImmediate(() => stop()); return { ok: true }; });
}

function show(w) {
  if (w && !w.isDestroyed() && !check) {
    if (w.isMinimized()) w.restore();
    w.show();
    w.focus();
  }
}
function makeWindow(small) {
  const w = new BrowserWindow({
    title: small ? '竹鸟 · 私密对话' : '竹鸟', icon, show: false,
    width: small ? 550 : 1350, height: small ? 740 : 900, minWidth: small ? 390 : 880,
    minHeight: 520, backgroundColor: '#f5f3e9', autoHideMenuBar: true,
    webPreferences: { preload: path.join(__dirname, 'preload.cjs'), sandbox: true,
      contextIsolation: true, nodeIntegration: false, webviewTag: false }
  });
  w.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  w.webContents.on('will-navigate', e => e.preventDefault());
  w.webContents.on('will-redirect', e => e.preventDefault());
  w.webContents.on('will-frame-navigate', (e, details) => {
    if (!details.isMainFrame) e.preventDefault();
  });
  w.webContents.on('render-process-gone', (_e, d) => fail('renderer: ' + d.reason));
  w.once('ready-to-show', () => show(w));
  return w;
}
async function openChat() {
  if (chat && !chat.isDestroyed()) return show(chat);
  chat = makeWindow(true);
  chat.once('closed', () => { chat = null; });
  await chat.loadURL(origin + '/?private-chat=1#private-chat');
}
async function verify() {
  if ((await fetch(origin + '/api/health')).status !== 403) throw Error('unauthorized access');
  const routines = await main.webContents.executeJavaScript('(' + (async () => {
    const get = async name => {
      const res = await fetch('/api/' + name);
      if (!res.ok) throw Error(name + ':' + res.status);
      return res.json();
    };
    const health = await get('health');
    const overview = await get('zb/overview');
    const settings = (await get('zb/settings'))['竹鸟配置'];
    const plugins = await get('zb/plugins');
    const valid = document.querySelector('#root')?.innerText.length > 10 && !!window.zhuniao &&
      (await window.zhuniao.版本()) === '2.7.3' && health['版本'] === '2.7.3' &&
      overview['她']['在跑'] && settings.qq_enabled === false && !settings.llm_api_key &&
      settings.work_permission_mode === 'read-only' && plugins['总数'] === 8;
    if (!valid) throw Error('UI or defaults');

    // Check registration only. Never enable a worker or start a maintenance run.
    const study = await get('zb/study/report');
    if (study.ok !== true || typeof study.worker_enabled !== 'boolean' ||
        study.worker_enabled !== settings.worker_enabled) throw Error('worker setting');
    const rows = study.routines ?? [];
    if (!Array.isArray(rows)) throw Error('routine report');
    if (!study.worker_enabled && !rows.length) return 'disabled';
    if (rows.length !== 2 || rows[0].id === rows[1].id ||
        !['memory', 'associations'].every(topic => rows.some(row =>
          row.routine === topic && /^[0-9a-f]{32}$/.test(row.id)))) throw Error('built-in routines');
    return 'verified';
  }).toString() + ')()');
  if (routines === 'verified') report('PASS routines: memory + associations');
  else if (routines === 'disabled') report('SKIP routines: worker_enabled=false');
  else throw Error('routine verification incomplete');
  await openChat();
  await new Promise(r => setTimeout(r, 800));
  if (!(await chat.webContents.executeJavaScript("!!document.querySelector('.private-chat-standalone')")))
    throw Error('private chat window');
  report('PASS desktop + backend + settings + plugins + private chat');
  stop();
}

async function boot() {
  await startBackend();
  if (stopping) return;
  await session.defaultSession.setProxy({ mode: 'direct' });
  secureSession();
  Menu.setApplicationMenu(null);
  main = makeWindow(false);
  if (!check) {
    tray = new Tray(icon);
    tray.setToolTip('竹鸟 2.7');
    tray.setContextMenu(Menu.buildFromTemplate([
      { label: '打开竹鸟', click: () => show(main) },
      { label: '私密对话', click: () => openChat().catch(() => fail('chat')) },
      { label: '打开日志文件夹', click: () => shell.openPath(logs) },
      { label: '退出竹鸟', click: () => stop() }
    ]));
    tray.on('click', () => show(main));
    main.on('close', e => { if (!stopping) { e.preventDefault(); main.hide(); } });
  }
  await main.loadURL(origin + '/');
  if (check) await verify();
}
if (!app.requestSingleInstanceLock()) app.exit(0);
else {
  app.on('second-instance', () => show(main));
  app.on('window-all-closed', () => {});
  app.on('before-quit', e => { e.preventDefault(); stop(); });
  app.whenReady().then(boot).catch(e => fail('startup: ' + e.message.slice(0, 240)));
}
