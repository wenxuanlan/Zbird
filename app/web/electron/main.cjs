/**
 * 竹鸟 2.0 桌面软件 —— 主进程
 *
 * 干的事（一句话）：双击这个程序 → 她自己把服务叫起来 → 窗口里就是竹鸟的面板。
 *
 * 为什么不直接开浏览器：主人要的是「软件」。所以这里做三件浏览器做不到的事——
 *   ① 启动时确保竹鸟服务在跑（不在就用 .venv 的 pythonw 静默拉起，不弹黑框）；
 *   ② 托盘常驻：打开面板 / 一键启动 / 一键关闭 / 看日志 / 退出；
 *   ③ 关窗口 = 收进托盘，竹鸟继续在后台跑（跟别的软件一样）。
 *
 * 界面本身不改：窗口载入的就是本机服务托管的同一份 React 界面（http://127.0.0.1:7712/），
 * 所以「软件里看到的」和「浏览器里看到的」永远是同一套，不会各写一份。
 */

// Smoke must return before production logging, root discovery or relaunch guards.
if (process.argv.includes('--smoke')) {
  require('./smoke.cjs');
  return;
}

let __bootLog;
function __boot(m) {
  if (!__bootLog) return;
  try { require('fs').appendFileSync(__bootLog, new Date().toISOString() + ' ' + m + '\n', 'utf8'); } catch {}
}
process.on('uncaughtException', () => __boot('uncaughtException'));
process.on('unhandledRejection', () => __boot('unhandledRejection'));

const electronMod = require('electron');
// 当成纯 node 跑了 = 壳废了（多半是 ELECTRON_RUN_AS_NODE 在环境里赖着，1.0 面板同款坑：
// 就算值是 '0' 也算数）。干净环境重拉起自己，然后这条进程退场。
if (typeof electronMod !== 'object' || !electronMod.app) {
  __boot('降级守卫触发：当成纯 node 跑了，重拉自己退场');
  const env = { ...process.env };
  delete env.ELECTRON_RUN_AS_NODE;
  require('child_process')
    .spawn(process.execPath, process.argv.slice(1), { env, detached: true, stdio: 'ignore', windowsHide: true })
    .unref();
  process.exit(0);
}
const { app, BrowserWindow, Tray, Menu, shell, nativeImage, dialog, ipcMain } = electronMod;
const { spawn, spawnSync } = require('child_process');
const http = require('http');
const net = require('net');
const path = require('path');
const fs = require('fs');

// Paths are confined to this distribution; no legacy installation fallback.
function resolveRoot() {
  const root = app.isPackaged ? path.resolve(path.dirname(process.execPath), '..') : path.resolve(__dirname, '../../..');
  if (!fs.existsSync(path.join(root, 'app', 'zhuniao2', 'zhuniao', 'service')))
    throw new Error('发行目录不完整：找不到 app/zhuniao2 后端');
  return root;
}
const ROOT = resolveRoot();
const PKG_DIR = path.join(ROOT, 'app', 'zhuniao2');
function resolveBackendPython() { return path.join(ROOT, '.venv', 'Scripts', 'python.exe'); }
const BACKEND_PY = resolveBackendPython();
const LOGS_DIR = path.join(ROOT, 'logs');
fs.mkdirSync(LOGS_DIR, { recursive: true });
__bootLog = path.join(LOGS_DIR, 'desktop-boot.log');
app.setPath('userData', path.join(ROOT, 'data', 'desktop', 'profile'));
const BASE = 'http://127.0.0.1:7712';
const PRIVATE_CHAT_URL = `${BASE}/?private-chat=1#private-chat`; // 私密对话小窗的唯一入口（同一份界面，靠查询串认路）
const SMOKE = process.argv.includes('--smoke'); // 自检用：起来了就自己退

let desktopToken = ''; // Main-process memory only; never exposed through IPC.

function loadDesktopToken() {
  const result = spawnSync(BACKEND_PY, ['-c',
    'import json; from zhuniao.config import load_config; print(json.dumps(load_config().get("webapi_token")))'], {
    cwd: PKG_DIR, env: { ...process.env, ZB_ROOT: ROOT },
    windowsHide: true, encoding: 'utf8', timeout: 15000, maxBuffer: 32768,
    stdio: ['ignore', 'pipe', 'ignore'],
  });
  try {
    if (result.error || result.status !== 0) throw new Error();
    const token = JSON.parse(result.stdout);
    if (typeof token !== 'string' || !token || token.length > 8192 || /[^\x21-\x7e]/.test(token)) throw new Error();
    return token;
  } catch { throw new Error('本机自动授权失败；请检查配置与本机文件权限（不会匿名启动）'); }
}

// 固定窗口只有两个：主窗 + 私密对话小窗。授权、权限一律只认它们自己的主 frame。
function knownWindows() {
  return [win, privateChatWindow].filter((w) => w && !w.isDestroyed());
}

function isKnownContents(contents) {
  if (!contents) return false;
  return knownWindows().some((w) => w.webContents === contents || w.webContents.id === contents.id);
}

function isBaseOrigin(url) {
  try { return new URL(url).origin === BASE; } catch { return false; }
}

function trustedSender(event) {
  let origin;
  try { origin = new URL(event.senderFrame?.url).origin; } catch {}
  const owner = event.sender ? knownWindows().find((w) => w.webContents === event.sender) : null;
  if (!owner || !event.senderFrame || event.senderFrame !== owner.webContents.mainFrame || origin !== BASE)
    throw new Error('Unauthorized sender');
}

async function authorizeRequest(details, callback) {
  if (isBaseOrigin(details.url) && details.resourceType === 'mainFrame') {
    try { if (!(await serviceAlive())) throw new Error('服务未就绪'); }
    catch { callback({ cancel: true }); return; }
  }
  const headers = { ...details.requestHeaders };
  for (const key of Object.keys(headers)) {
    if (key.toLowerCase() === 'x-zb-token') delete headers[key];
  }
  let allowed = false;
  try {
    const url = new URL(details.url);
    const owner = knownWindows().find((w) => w.webContents.id === details.webContentsId);
    // 只认这两个窗口自己的主 frame：未知 webContents、任意子 frame、外站一律拿不到令牌。
    allowed = url.origin === BASE && url.pathname.startsWith('/api/') &&
      !!owner && !!details.frame && details.frame === owner.webContents.mainFrame &&
      isBaseOrigin(details.frame.url);
  } catch {}
  if (allowed && desktopToken) headers['x-zb-token'] = desktopToken;
  callback({ requestHeaders: headers });
}
let win = null;
let privateChatWindow = null; // 私密对话小窗：单例；关了就是真关，不碰主窗、托盘与服务
let splash = null;
let tray = null;
let quitting = false;
let hiddenToTray = false;
let quitTask = null;       // 进行中的退出：重复点击共用同一个 Promise
let stopping = false;      // 退出进行中：看门狗与拉起入口一律停手，不许再拉回服务
let quitCommitted = false; // 回执与端口都过了：允许真正退出（before-quit 放行）

// 自检/自动化用：某些受限环境（把进程关在作业对象里的壳）里 Chromium 的沙箱起不来，
// 会以 0x80000003 直接崩。主人自己双击时走默认（带沙箱），只有显式给 ZB_NO_SANDBOX=1
// 才降级——这样「假装跑起来」和「真跑起来」不会混为一谈。
if (process.env.ZB_NO_SANDBOX === '1') {
  app.commandLine.appendSwitch('no-sandbox');
  app.commandLine.appendSwitch('disable-gpu');
  app.commandLine.appendSwitch('disable-software-rasterizer');
}

// ── 小工具

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// 只给超时留一个可调旋钮（本机/慢机器可放宽），非正整数一律退回默认值。
const envNumber = (name, fallback) => {
  const n = Number(process.env[name]);
  return Number.isFinite(n) && n > 0 ? n : fallback;
};

function httpJson(url, { method = 'GET', body = null, timeout = 3000 } = {}) {
  return new Promise((resolve, reject) => {
    const data = body ? Buffer.from(JSON.stringify(body)) : null;
    const req = http.request(
      url,
      {
        method,
        timeout,
        headers: {
          ...(data ? { 'Content-Type': 'application/json', 'Content-Length': data.length } : {}),
          ...(desktopToken && new URL(url).origin === BASE ? { 'x-zb-token': desktopToken } : {}),
        },
      },
      (res) => {
        let text = '';
        res.setEncoding('utf8');
        res.on('data', (c) => (text += c));
        res.on('end', () => {
          if (!(res.statusCode >= 200 && res.statusCode < 300)) {
            reject(new Error(`HTTP ${res.statusCode}`));
            return;
          }
          try {
            resolve(JSON.parse(text));
          } catch {
            reject(new Error(`不是 JSON：${text.slice(0, 120)}`));
          }
        });
      },
    );
    req.on('timeout', () => req.destroy(new Error('超时')));
    req.on('error', reject);
    if (data) req.write(data);
    req.end();
  });
}

/** TCP 只检测端口占用；服务身份必须另经本目录令牌验证。 */
function portOpen(port, timeout = 1200) {
  return new Promise((resolve) => {
    const sock = net.connect({ port, host: '127.0.0.1' });
    let settled = false;
    const fin = (v) => {
      if (settled) return;
      settled = true;
      try { sock.destroy(); } catch {}
      resolve(v);
    };
    sock.setTimeout(timeout, () => fin(false));
    sock.once('connect', () => fin(true));
    sock.once('error', () => fin(false));
  });
}

async function serviceAlive() {
  if (!(await portOpen(7712))) return false;
  try {
    const got = await httpJson(`${BASE}/api/zb/time`, { timeout: 4000 });
    if (got?.ok === true && typeof got.epoch === 'number' && Number.isFinite(got.epoch) && got.epoch > 0) return true;
  } catch {}
  throw new Error('端口 7712 被占用或本发行服务未通过授权验证；未接管其他服务');
}

/** 服务没在跑就自己拉起来（静默，日志进 logs\desktop-service.*.log） */
async function ensureService() {
  if (stopping || quitting) return false; // 退出已经开始：不探、不拉
  if (await serviceAlive()) return true;
  if (stopping || quitting) return false;
  // 首次、重试和看门狗共用带实例凭据的入口；不认领已经运行的旧进程。
  if (!spawnBackend()) return false;
  for (let i = 0; i < 16; i++) {
    await sleep(500);
    if (stopping || quitting) return false; // 等待期间开始退出：放弃等待
    if (await serviceAlive()) return true;
  }
  // 第一发可能撞上端口释放竞态；仍走同一入口，绝不退回无凭据启动。
  if (stopping || quitting) return false;
  if (!spawnBackend()) return false;
  for (let i = 0; i < 64; i++) {
    await sleep(500);
    if (stopping || quitting) return false;
    if (await serviceAlive()) return true;
  }
  return false;
}

// 每 30 秒核对本发行服务；空端口才尝试恢复本体，归属冲突则退出。
// 不自动启动 QQ 网关或模型代理。
function spawnBackend() {
  // 唯一的重拉入口：退出开始后一律不认，保证看门狗/ensureService 都拉不回来。
  if (stopping || quitting) return false;
  const launcher = path.join(ROOT, 'scripts', 'service-instance.py');
  if (!fs.existsSync(BACKEND_PY) || !fs.existsSync(launcher)) return false;
  try {
    let out;
    let err;
    try {
      fs.mkdirSync(LOGS_DIR, { recursive: true });
      out = fs.openSync(path.join(LOGS_DIR, 'direct-backend.log'), 'a');
      err = fs.openSync(path.join(LOGS_DIR, 'direct-backend.err.log'), 'a');
    } catch {}
    const child = spawn(BACKEND_PY, [launcher], {
      detached: true,
      windowsHide: true,
      cwd: PKG_DIR,
      env: { ...process.env, ZB_ROOT: ROOT },
      stdio: ['ignore', out || 'ignore', err || 'ignore'],
    });
    child.on('error', () => __boot('服务进程创建失败；检查启动程序与权限'));
    child.unref();
    return true;
  } catch (e) {
    __boot('Watchdog spawn 异常：' + String((e && e.message) || e));
    return false;
  }
}

let watchdogTimer = null;
let watchdogBusy = false;
let lastSpawnAt = 0;
function stopWatchdog() {
  if (watchdogTimer) { try { clearInterval(watchdogTimer); } catch {} watchdogTimer = null; }
  watchdogBusy = false;
}
function startWatchdog() {
  if (watchdogTimer) return;
  watchdogTimer = setInterval(async () => {
    if (watchdogBusy) return; // 上一轮还没探完就别叠
    if (stopping || quitting) return; // 退出进行中：不许再拉
    watchdogBusy = true;
    try {
      if (!(await serviceAlive())) {
        if (stopping || quitting) return; // 探测期间开始退出：这一发不拉
        // 3 分钟闸门：上一发还在 boot 时再拉，只会多造一个撞 10048 的幻影进程
        if (Date.now() - lastSpawnAt < 180000) {
          __boot('Watchdog：服务没回，但 3 分钟内刚拉过，等下一轮');
          return;
        }
        lastSpawnAt = Date.now();
        __boot('Watchdog：服务死了，重拉');
        spawnBackend();
        // Backend recovery does not authorize starting QQ or the model proxy.
      }
    } catch {
      stopWatchdog();
      quitting = true;
      dialog.showErrorBox('服务归属冲突', '服务授权验证失败；已停止监测并退出桌面，没有停止其他服务。');
      app.quit();
    }
    finally {
      watchdogBusy = false;
    }
  }, 30000);
  watchdogTimer.unref();
}

/** 一键启动其余部件（内圈、网关、模型通道、署理、接线员）——不挡界面 */
async function startAll(quiet = false) {
  try {
    const result = await httpJson(`${BASE}/api/zb/power`, {
      method: 'POST',
      body: { 部件: 'all', 动作: 'start' },
      timeout: 120000,
    });
    if (result.ok === false) throw new Error(result.text || result.error || '启动未受理');
    return result;
  } catch (e) {
    if (!quiet) dialog.showErrorBox('一键启动没成功', String(e.message || e));
    return { ok: false, error: String(e.message || e) };
  }
}

async function stopAll() {
  try {
    return await httpJson(`${BASE}/api/zb/power`, {
      method: 'POST',
      body: { 部件: 'all', 动作: 'stop' },
      timeout: 120000,
    });
  } catch (e) {
    return { ok: false, error: String(e.message || e) };
  }
}

// ── 退出（唯一入口）
// 退出 = 关窗口 + 撤托盘 + 停竹鸟本体服务（7712）。
// QQ / 模型代理 8890 / 接线员一律保留，所以只给脚本 -Component service。
// 脚本按启动回执认领进程，认不出的实例它自己保留——因此这里只认三件事：
// ① 脚本退出码 0；② stdout 最后一条非空行是完整 JSON 回执，且 ok 为真、retained 为 0；
// ③ 7712 真的不再监听。旧的成功回执、残留 garbage、非零退出码一律不算成功。
// 认不下来就不退：保留窗口与托盘、显著报失败。不强杀、不假退出、不自动重拉。
const STOP_SCRIPT = path.join(ROOT, 'scripts', 'zhuniao-stop.ps1');
const STOP_TIMEOUT_MS = envNumber('ZB_QUIT_STOP_TIMEOUT_MS', 45000); // 脚本回执上限（本机 PowerShell 冷启动约 2 秒）
const PORT_CLOSE_TIMEOUT_MS = envNumber('ZB_QUIT_PORT_CLOSE_TIMEOUT_MS', 15000); // 端口落下上限

/** 只看 stdout 最后一条非空行：必须是完整 JSON 回执（脚本成功时最后就输出它）；更早的旧 JSON 不算。 */
function readStopReceipt(text) {
  const lines = String(text || '').split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
  if (!lines.length) return null;
  const last = lines[lines.length - 1];
  if (!last.startsWith('{') || !last.endsWith('}')) return null;
  let v;
  try { v = JSON.parse(last); } catch { return null; }
  if (!v || typeof v !== 'object' || Array.isArray(v)) return null;
  if (typeof v.ok !== 'boolean') return null;
  if (!Number.isInteger(v.stopped) || v.stopped < 0) return null;
  if (!Number.isInteger(v.retained) || v.retained < 0) return null;
  return v;
}

/** 跑一次安全停止脚本：成功 resolve(null)，否则 resolve({ error })——本函数绝不 reject。 */
function stopServiceOnce() {
  return new Promise((resolve) => {
    if (!fs.existsSync(STOP_SCRIPT)) { resolve({ error: '找不到关闭脚本 scripts\\zhuniao-stop.ps1' }); return; }
    const powershell = process.env.SystemRoot
      ? path.join(process.env.SystemRoot, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')
      : 'powershell.exe';
    let child;
    try {
      child = spawn(powershell,
        ['-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', STOP_SCRIPT,
         '-Component', 'service', '-ResultJson'],
        { cwd: ROOT, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] });
    } catch { resolve({ error: '关闭脚本没能启动' }); return; }
    let out = '';
    let settled = false;
    const finish = (r) => { if (settled) return; settled = true; clearTimeout(timer); resolve(r); };
    const timer = setTimeout(() => {
      try { child.kill(); } catch {}
      finish({ error: '关闭脚本超时未回执' });
    }, STOP_TIMEOUT_MS);
    if (child.stdout) child.stdout.setEncoding('utf8').on('data', (c) => { if (out.length < 65536) out += c; });
    if (child.stderr) child.stderr.setEncoding('utf8').on('data', () => {}); // 诊断不落回执判定
    child.on('error', () => finish({ error: '关闭脚本启动失败' }));
    child.on('close', (code) => {
      if (code !== 0) { finish({ error: `关闭脚本异常退出（退出码 ${code}），后端是否已停未确认` }); return; }
      const receipt = readStopReceipt(out);
      if (!receipt) { finish({ error: '关闭脚本没给出合法回执，后端状态不明' }); return; }
      if (!receipt.ok || receipt.retained !== 0) {
        finish({ error: `有 ${receipt.retained} 个实例无法证明归属或未确认停止` });
        return;
      }
      finish(null);
    });
  });
}

/** 轮询 7712 直到不听了；仍占用返回 false。 */
async function waitServiceStopped() {
  const until = Date.now() + PORT_CLOSE_TIMEOUT_MS;
  for (;;) {
    if (!(await portOpen(7712))) return true;
    if (Date.now() >= until) return false;
    await sleep(500);
  }
}

async function quitTaskImpl(source) {
  stopping = true;   // 先立退出状态：看门狗/spawnBackend 此后一律不拉
  stopWatchdog();
  __boot('退出：开始停本体服务（来源 ' + source + '）');
  let error = '';
  try {
    if (await portOpen(7712)) await serviceAlive();
    const failed = await stopServiceOnce();
    if (failed) error = failed.error || '关闭脚本未成功';
    else if (!(await waitServiceStopped())) error = '本体服务端口 7712 仍在监听';
  } catch (e) {
    error = String((e && e.message) || e);
  }
  if (error) {
    // 失败就是失败：窗口、托盘留着，允许重试（脚本可能已停了服务，所以不宣称后端一定还在）。
    stopping = false;
    quitTask = null;
    __boot('退出失败：' + error);
    if (win && !win.isDestroyed()) { try { showWindow(); } catch {} }
    if (source !== 'ipc') {
      try {
        dialog.showErrorBox('没能退出', error + '\n\n软件已保留，后端是否完全停止尚未确认；请检查后重试。没有强制结束任何进程。');
      } catch {}
    }
    return { ok: false, error };
  }
  quitCommitted = true; // 先放行 before-quit，再真退（否则 before-quit 会再拦一次）
  stopping = true;
  quitting = true;
  __boot('退出：本体服务已停、7712 已落，关闭窗口与托盘');
  saveState();
  desktopToken = '';
  app.quit();
  return { ok: true };
}

/** 所有明确退出入口都走这里：进行中的那次共用同一个 Promise（幂等）。 */
async function gracefulQuit(source) {
  if (quitCommitted) return { ok: true };
  if (!quitTask) quitTask = quitTaskImpl(source);
  return quitTask;
}

// ── 窗口状态记忆

const stateFile = () => path.join(ROOT, 'data', 'desktop', 'window.json');

function loadState() {
  try {
    const st = JSON.parse(fs.readFileSync(stateFile(), 'utf8'));
    if (!st || typeof st !== 'object' || Array.isArray(st)) return {};
    const out = {};
    for (const key of ['width', 'height', 'x', 'y']) {
      const value = st[key];
      // Electron bounds are signed 32-bit integers; negative monitor coordinates are valid.
      if (Number.isInteger(value) && value >= -2147483648 && value <= 2147483647 &&
          (!['width', 'height'].includes(key) || value > 0)) out[key] = value;
    }
    if (typeof st.maximized === 'boolean') out.maximized = st.maximized;
    return out;
  } catch {
    return {};
  }
}

function saveState() {
  if (!win) return;
  try {
    const b = win.getNormalBounds();
    fs.mkdirSync(path.dirname(stateFile()), { recursive: true });
    fs.writeFileSync(
      stateFile(),
      JSON.stringify({ ...b, maximized: win.isMaximized() }, null, 0),
      'utf8',
    );
  } catch {}
}

const iconPath = () => {
  // 托盘图优先磁盘真文件（1.0 的成功配方是 PNG：resources\ 下有实体 icon.png，不从 asar 里抠）
  for (const base of [process.resourcesPath, path.join(__dirname, '..', 'build')]) {
    if (!base) continue;
    for (const f of ['icon.png', 'icon.ico']) {
      const p = path.join(base, f);
      if (fs.existsSync(p)) return p;
    }
  }
  return undefined;
};

// ── 启动小窗（服务没就绪时先给个交代，不白屏）

function makeSplash() {
  splash = new BrowserWindow({
    width: 380,
    height: 210,
    frame: false,
    resizable: false,
    show: true,
    center: true,
    backgroundColor: '#0f1210',
    webPreferences: { contextIsolation: true },
  });
  const html = `<!doctype html><html lang="zh-CN"><meta charset="utf-8">
  <body style="margin:0;height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;
    background:#0f1210;color:#e6e8e3;font:14px/1.7 'Microsoft YaHei',system-ui;user-select:none">
    <div style="font-size:22px;letter-spacing:.28em;color:#c8d96f">竹 鸟</div>
    <div id="s" style="margin-top:10px;color:#8d9a86">正在叫醒她…</div>
    <div style="margin-top:18px;width:190px;height:3px;background:#1b211b;overflow:hidden">
      <div style="width:40%;height:100%;background:#c8d96f;animation:r 1.1s infinite ease-in-out"></div>
    </div>
    <style>@keyframes r{0%{transform:translateX(-100%)}100%{transform:translateX(260%)}}</style>
  </body></html>`;
  splash.loadURL('data:text/html;charset=utf-8,' + encodeURIComponent(html));
  splash.on('closed', () => (splash = null));
}

function say(msg) {
  if (splash && !splash.isDestroyed()) {
    splash.webContents.executeJavaScript(
      `document.getElementById('s').textContent=${JSON.stringify(msg)}`,
    ).catch(() => {});
  }
}

// ── 主窗口

function makeWindow() {
  const st = loadState();
  const bounds = {
    width: Math.max(1080, st.width || 1440),
    height: Math.max(700, st.height || 920),
    x: st.x,
    y: st.y,
  };
  win = new BrowserWindow({
    ...bounds,
    minWidth: 1080,
    minHeight: 700,
    show: false,
    backgroundColor: '#0f1210',
    title: '竹鸟',
    icon: iconPath(),
    autoHideMenuBar: true,
    webPreferences: {
      partition: 'zhuniao-desktop',
      contextIsolation: true,
      nodeIntegration: false,
      preload: path.join(__dirname, 'preload.cjs'),
    },
  });
  win.webContents.session.webRequest.onBeforeSendHeaders(authorizeRequest);
  wirePermissions(win.webContents); // 麦克风只给这两个固定窗口，视频/屏幕捕获一律不给
  win.webContents.on('will-navigate', (event, url) => {
    if (new URL(url).origin !== BASE) event.preventDefault();
  });
  if (st.maximized) win.maximize();
  // Only fixed markers / numeric codes: console errors can contain chat or credentials.
  win.webContents.on('console-message', (details) => {
    if (details?.message === '[zb-ui] page-render-failed') __boot('renderer: page-render-failed');
  });
  win.webContents.on('did-fail-load', (_event, code, _description, _url, isMainFrame) => {
    if (!isMainFrame || code === -3) return;
    __boot('renderer: main-load-failed code=' + Number(code));
    if (!quitting) dialog.showErrorBox('界面未能载入', '本机页面暂时无法打开。服务就绪后会再次载入，也可按 Ctrl+R 重试；这不会重发任务。');
  });
  win.webContents.on('render-process-gone', (_event, details) => {
    __boot('renderer: process-gone exitCode=' + Number(details.exitCode));
    if (!quitting) dialog.showErrorBox('界面进程已退出', '请按 Ctrl+R 重新载入界面；这不会重发任务。诊断已记入 desktop-boot.log。');
  });
  win.loadURL(`${BASE}/`).catch(() => {}); // did-fail-load records the safe diagnostic.
  // Ctrl+R / Ctrl+Shift+R = 翻新界面：界面包在 7712 上更新了，旧窗口按一下就换新，不用退出重进。
  win.webContents.on('before-input-event', (e, input) => {
    if (input.type === 'keyDown' && (input.control || input.metaKey) && (input.key === 'r' || input.key === 'R')) {
      e.preventDefault();
      win.webContents.reloadIgnoringCache();
    }
  });
  win.once('ready-to-show', () => {
    if (!hiddenToTray && !quitting) win.show();
    if (splash && !splash.isDestroyed()) splash.close();
  });
  // getBounds 只提供位置，不代表可用性；再次打开同一软件也可通过 second-instance 恢复。
  win.on('close', (e) => {
    if (quitting) return;
    e.preventDefault();
    saveState();
    if (tray && !tray.isDestroyed()) {
      hiddenToTray = true;
      win.hide();
      if (splash && !splash.isDestroyed()) splash.close();
    } else {
      showWindow();
      const choice = dialog.showMessageBoxSync(win, {
        type: 'question', buttons: ['退出软件', '最小化', '取消'], defaultId: 2, cancelId: 2,
        message: '托盘暂不可用',
        detail: '可退出桌面软件（同时关掉竹鸟后端服务），或最小化到任务栏继续运行。QQ 与模型代理不受影响。',
      });
      if (choice === 0) void gracefulQuit('close-dialog');
      else if (choice === 1) win.minimize();
    }
  });
  win.on('closed', () => { win = null; hiddenToTray = false; });
  win.on('moved', saveState);
  win.on('resized', saveState);
  win.on('maximize', saveState);
  win.on('unmaximize', saveState);
  // 外链走系统浏览器，别在软件里开网页
  win.webContents.setWindowOpenHandler(({ url }) => {
    openExternalSafe(url);
    return { action: 'deny' };
  });
}

function showWindow() {
  hiddenToTray = false;
  if (quitting) return;
  if (!win || win.isDestroyed()) {
    makeWindow();
    return;
  }
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
}

// ── 私密对话小窗（单例）
// 它是主窗的附属小窗：主窗能开它/聚焦它；它自己关掉就是真关（不停服务、不动托盘与退出链路）。

function makePrivateChatWindow() {
  const w = new BrowserWindow({
    width: 480,
    height: 720,
    minWidth: 360,
    minHeight: 480,
    alwaysOnTop: true,
    show: false,
    backgroundColor: '#0f1210',
    title: '私密对话',
    icon: iconPath(),
    autoHideMenuBar: true,
    webPreferences: {
      partition: 'zhuniao-desktop', // 与主窗同一会话：令牌、权限、请求头一套规则
      contextIsolation: true,
      nodeIntegration: false,
      preload: path.join(__dirname, 'preload.cjs'),
    },
  });
  privateChatWindow = w;
  // 小窗只跑本机界面：外站导航（含服务端跳转）一律拦下。
  w.webContents.on('will-navigate', (event, url) => { if (!isBaseOrigin(url)) event.preventDefault(); });
  w.webContents.on('will-redirect', (event, url) => { if (!isBaseOrigin(url)) event.preventDefault(); });
  w.webContents.setWindowOpenHandler(({ url }) => {
    openExternalSafe(url);
    return { action: 'deny' };
  });
  w.once('ready-to-show', () => { if (!quitting) w.show(); });
  w.on('closed', () => { if (privateChatWindow === w) privateChatWindow = null; });
  w.loadURL(PRIVATE_CHAT_URL).catch(() => {}); // 固定入口，不接受外部地址
  return w;
}

function openPrivateChat() {
  if (quitting) return;
  if (privateChatWindow && !privateChatWindow.isDestroyed()) {
    if (privateChatWindow.isMinimized()) privateChatWindow.restore();
    privateChatWindow.show();
    privateChatWindow.focus();
    return;
  }
  makePrivateChatWindow();
}

// 外链只交给系统浏览器，且只认 http(s)：file:/javascript: 之类一律不碰。
function openExternalSafe(url) {
  try {
    const u = new URL(url);
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return;
    const p = shell.openExternal(url);
    if (p && typeof p.catch === 'function') p.catch(() => {});
  } catch {}
}

// 麦克风只给这两个固定窗口自己的主 frame（BASE 来源、纯音频）；视频与屏幕捕获一律拒绝。
// request 与 check 两道都按同一把尺子严格判，不放宽、不赌“后面还会再问一次”。
// 类型依据 electron.d.ts:10944 / 23534（两个 details 的 isMainFrame 都是必填 boolean）。
// ponytail: 其余权限维持 Electron 的宽松默认（不加新限制，避免顺手关掉剪贴板等既有能力）；
// 要收紧就把最后的 callback(true)/return true 换成白名单。
let permissionsWired = false;
function wirePermissions(contents) {
  if (permissionsWired) return;
  const ses = contents && contents.session;
  if (!ses || typeof ses.setPermissionRequestHandler !== 'function') return; // 旧壳/测试桩没有这两项就不碰
  permissionsWired = true;
  ses.setPermissionRequestHandler((webContents, permission, callback, details) => {
    if (permission === 'display-capture') { callback(false); return; }
    if (permission === 'media') {
      callback(isKnownContents(webContents) && !!details && details.isMainFrame === true &&
        isBaseOrigin(details.requestingUrl) && Array.isArray(details.mediaTypes) &&
        details.mediaTypes.length > 0 && details.mediaTypes.every((t) => t === 'audio'));
      return;
    }
    callback(true);
  });
  ses.setPermissionCheckHandler((webContents, permission, requestingOrigin, details) => {
    if (permission === 'display-capture') return false;
    if (permission !== 'media') return true;
    return isKnownContents(webContents) && !!details && details.isMainFrame === true &&
      isBaseOrigin(requestingOrigin) && details.mediaType === 'audio';
  });
}

// ── 托盘

async function makeTray() {
  try {
  const from = iconPath();
  let img = nativeImage.createFromPath(from || '');
  let src = from ? path.basename(from) : '没找到图标文件';
  if (img.isEmpty()) {
    // 磁盘文件没拿到，退而求其次：直接从 exe 本体抠图标（exe 一定带）
    try { img = await app.getFileIcon(process.execPath, { size: 'normal' }); src = 'exe图标兜底'; } catch {}
  }
  __boot('托盘图来源=' + src + ' 空图=' + img.isEmpty());
  if (img.isEmpty()) { __boot('托盘没建：图标两路都拿不到'); return; }
  if (quitting) return;
  // 不 resize：避免部分 Windows 上的 hicon 兼容问题。
  tray = new Tray(img);
  __boot('托盘已建');
  // 气泡调用完成不保证系统实际显示；恢复窗口还可再次打开同一软件。
  try {
    tray.displayBalloon({ title: '竹鸟', content: '点 X 收入托盘；可从任务栏 ^ 打开面板，也可再次双击本软件恢复窗口。', quiet: true });
    __boot('托盘气泡调用完成');
  } catch (e) { __boot('托盘气泡失败 ' + ((e && e.message) || e)); }
  // 位置探针只用于诊断；零矩形不能证明图标不存在。
  setTimeout(() => {
    try {
      const b = tray && tray.getBounds ? tray.getBounds() : null;
      __boot('托盘探针 bounds=' + (b ? JSON.stringify(b) : 'tray 没了'));
    } catch (e) { __boot('托盘探针异常 ' + ((e && e.message) || e)); }
  }, 3000);
  tray.setToolTip('竹鸟 2.1.0');
  const menu = Menu.buildFromTemplate([
    { label: '打开面板', click: showWindow },
    {
      label: '让她想一圈（署理走一圈）',
      click: async () => {
        try {
          await httpJson(`${BASE}/api/zb/tick`, { method: 'POST', body: {}, timeout: 180000 });
        } catch {}
      },
    },
    { type: 'separator' },
    {
      label: '一键启动（全部）',
      click: async () => {
        showWindow();
        await startAll();
      },
    },
    {
      label: '一键关闭（全部）',
      click: async () => {
        const r = await dialog.showMessageBox({
          type: 'question',
          buttons: ['关掉', '算了'],
          defaultId: 1,
          message: '把竹鸟整套停掉？',
          detail: '内圈、网关、模型通道、署理、接线员全停；面板还能开，但她在 QQ 上不会回话。',
        });
        if (r.response === 0) await stopAll();
      },
    },
    { type: 'separator' },
    { label: '打开日志文件夹', click: () => shell.openPath(LOGS_DIR) },
    { label: '在浏览器里打开', click: async () => {
      try { if (await serviceAlive()) await shell.openExternal(BASE); }
      catch { dialog.showErrorBox('服务归属冲突', '授权验证失败，没有打开页面。'); }
    } },
    { type: 'separator' },
    {
      label: '退出软件（同时关掉竹鸟后端）',
      click: () => { void gracefulQuit('tray'); },
    },
  ]);
  tray.setContextMenu(menu);
  tray.on('click', showWindow);
  tray.on('double-click', showWindow);
  } catch (e) {
    __boot('托盘初始化失败：' + ((e && e.message) || String(e)));
    try { if (tray && !tray.isDestroyed()) tray.destroy(); } catch {}
    tray = null;
  }
}

// ── 主流程

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on('second-instance', showWindow);

  app.whenReady().then(async () => {
    __boot('whenReady 进入');
    app.setAppUserModelId('com.zhuniao.desktop');
    try { desktopToken = loadDesktopToken(); }
    catch {
      dialog.showErrorBox('自动授权失败', '配置或本机令牌不可读取；未匿名启动。请检查配置与文件权限。');
      quitting = true;
      app.quit();
      return;
    }
    try {
      if (!(await ensureService())) throw new Error('本发行服务未能启动，请检查初始化环境与日志');
    } catch (error) {
      quitting = true;
      dialog.showErrorBox('无法启动', String(error.message || error));
      app.quit();
      return;
    }
    makeWindow();
    makeTray();
    // Opening settings never starts QQ/model work; use the explicit start action.
    if (!SMOKE && !stopping && !quitting) startWatchdog(); // 服务此后死任何一次，30 秒内自动拉回（退出中不拉）

    if (SMOKE) {
      setTimeout(async () => {
        const alive = await serviceAlive();
        const line = `[自检] 服务在跑=${alive} 窗口=${!!win} 标题=${win ? win.getTitle() : '-'} 地址=${win ? win.webContents.getURL() : '-'}`;
        console.log(line);
        try {
          fs.appendFileSync(path.join(LOGS_DIR, 'desktop-smoke.log'), line + '\n', 'utf8');
        } catch {}
        quitting = true;
        app.quit();
      }, 9000);
    }
  });

  const handle = (channel, fn) => ipcMain.handle(channel, (event, ...args) => {
    trustedSender(event);
    return fn(...args);
  });
  handle('zb:info', () => ({
    root: ROOT,
    base: BASE,
    logs: LOGS_DIR,
    version: app.getVersion(),
  }));
  handle('zb:open-logs', () => shell.openPath(LOGS_DIR));
  handle('zb:start-all', () => startAll(false));
  handle('zb:stop-all', () => stopAll());
  handle('zb:quit', () => gracefulQuit('ipc'));
  handle('zb:private-chat-open', () => { openPrivateChat(); });

  app.on('window-all-closed', () => {
    // Windows 上不收工：竹鸟是常驻软件，窗口关了她在后台继续
  });
  app.on('activate', showWindow);
  app.on('before-quit', (event) => {
    if (quitCommitted) { desktopToken = ''; return; } // 本体已停：放行真正退出
    if (quitting) {
      // 内部退出（自检 / 启动授权失败 / 单实例让位）：不碰后端
      desktopToken = '';
      saveState();
      return;
    }
    // 系统正常退出 / 其它路径的 app.quit：也先停本体，别留孤儿服务。
    event.preventDefault();
    void gracefulQuit('before-quit'); // 失败只显著提示，不假退出
  });
}
