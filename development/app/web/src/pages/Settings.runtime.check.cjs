/** node src/pages/Settings.runtime.check.cjs — isolated, no network or production data. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');
const source = fs.readFileSync(path.join(__dirname, 'Settings.tsx'), 'utf8');
const calls = [], slots = [], effects = [];
let cursor = 0, failPost = false, failRead = false, tree, manual = 64000, keepLast = 12;
let route, ackRoute, afterRoute;
let count = 4, revision = 8;
const conflict = '输出预留 999999 token 超过当前模型窗口 850000 token。';
let failPut = true;
const api = {
  async put(url, body) {
    calls.push(['PUT', url, body]);
    if (failPut) throw Error(conflict);
    return { 改了: ['llm_max_tokens'] };
  },
  async get(url) {
    calls.push(['GET', url]);
    if (failRead) throw Error('offline');
    if (url === '/settings') return { 竹鸟配置: { llm_max_tokens: 2048 } };
    return url.endsWith('/status') ? { activity: { autonomy: { phase: 'unknown' } }, capacity: { manual_window: manual, window: 32000, route_id: route, hint_percent: 77, target_percent: 61 } }
      : url.endsWith('/permissions') ? { mode: 'danger-full-access', all_tools_open: true, workspace: 'fixture-workspace', command_backend: 'current-windows-account', file_boundary: 'controlled-workspace-tools', os_sandbox: false }
      : url.endsWith('/context?overview=true') ? { revision, message_count: count, archive_keep_last: keepLast, archives: [
        { id: 'old', count: 9 }, { id: 'fold', count: 4, budget: { trigger: 'after_hint', input_actual: 22777, next_input_actual: 18333, next_cached_actual: 0 } }
      ] } : { 活: [] };
  },
  async post(url, body) {
    calls.push(['POST', url, body]);
    if (failPost) throw Error(typeof failPost === 'string' ? failPost : '版本冲突：expected=8 actual=9，未写入');
    if (url.endsWith('/context-window')) {
      manual = body.window;
      const route_id = ackRoute || route;
      if (afterRoute) route = afterRoute;
      return { manual_window: manual, window: 32000, route_id };
    }
    if (url.endsWith('/archive-preference')) { keepLast = body.keep_last; return { archive_keep_last: keepLast }; }
    if (url.endsWith('/context/clear')) {
      assert.deepEqual(body, { expected_revision: revision, confirm: true });
      count = 0;
      return { revision: ++revision, message_count: 0 };
    }
    assert.ok(!url.endsWith('/permissions'), 'permissions endpoint is GET-only');
    return { revision: 9, archive_id: 'a1', archives: [{ id: 'a1', count: 5 }], messages: [{ role: 'system' }, { role: 'user' }] };
  },
};
const react = {
  useState(initial) { const i = cursor++; if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial; return [slots[i], value => { slots[i] = typeof value === 'function' ? value(slots[i]) : value; }]; },
  useRef(initial) { const i = cursor++; return slots[i] ||= { current: initial }; },
  useEffect(effect) { const i = cursor++; if (!(i in slots)) { slots[i] = true; effects.push(effect); } },
};
const jsx = (type, props) => ({ type, props });
const output = ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX }, reportDiagnostics: true });
assert.deepEqual(output.diagnostics, []);
const mod = { exports: {} };
new Function('exports', 'require', 'module', output.outputText)(mod.exports, id => {
  if (id === 'react') return react;
  if (id === 'react/jsx-runtime') return { jsx, jsxs: jsx, Fragment: 'Fragment' };
  if (id === '../lib/api') return { api, errText: e => e.message || String(e) };
  if (id === '../components/ui') return new Proxy({ useToast: () => () => {}, useLoad: () => ({}) }, { get: (o, key) => o[key] || key });
  if (id === '../lib/format') return { arr: v => Array.isArray(v) ? v : [], ts: String, cut: String, num: Number };
  if (id === '../lib/daily-windows') return {};
  if (id === './ModelProfiles') return { ModelProfiles: () => null };
  if (id === './EmbeddingSettings') return { EmbeddingSettings: () => null };
  if (id === './ContextLinks') return { default: () => null };
  throw Error(`Unexpected import: ${id}`);
}, mod);
const { runtimeRequest: req, RuntimeSettings, runtimeError } = mod.exports;
const live = { activity: { autonomy: { phase: 'unknown' } } }, context = { revision: 8 };
for (const [action, value, expected] of [['window', '0', { window: 0 }], ['window', '100000000', { window: 100000000 }], ['confirm-unknown', '', { confirm: true }], ['archive', '12', { expected_revision: 8, keep_last: 12, summary: '' }]]) {
  assert.deepEqual(req(action, value, live, context).body, expected);
}
for (const value of ['', '-1', '1.5', 'NaN', '100000001']) assert.equal(req('window', value, live, context), null);
for (const value of ['0', '1', '201', '1.5', 'Infinity']) assert.equal(req('archive', value, live, context), null);
assert.equal(req('archive', '12', live, { revision: null }), null);
assert.equal(req('permission', 'toString', live, context), null);
assert.equal(req('permission', 'danger-full-access', live, context), null);
assert.equal(req('window', '0', null, context), null);
assert.deepEqual(req('window', '0', { capacity: { route_id: 'a' } }, context).body, { window: 0, expected_route: 'a' });
assert.equal(req('confirm-unknown', '', {}, context), null);
assert.match(runtimeError(Error('版本冲突：未写入')), /手动刷新.*失败不会自动重试/);
function render() { cursor = 0; tree = RuntimeSettings(); }
function nodes(node = tree) { return Array.isArray(node) ? node.flatMap(nodes) : node && typeof node === 'object' ? [node, ...nodes(node.props?.children ?? null)] : []; }
function button(label) { return nodes().find(n => n.type === 'Btn' && n.props.children === label); }
async function settle() { for (let i = 0; i < 12; i++) await Promise.resolve(); render(); }
(async () => {
  render();
  assert.equal(calls.length, 0, 'render must not issue writes/reads before mount');
  const cleanup = effects[0]();
  await settle();
  assert.deepEqual(calls.map(c => c[1]), ['/work-scene/status', '/work-scene/permissions', '/work-scene/context?overview=true', '/subagents']);
  assert.equal(nodes().find(n => n.type === 'Select'), undefined);
  assert.equal(button('应用权限档位'), undefined);
  assert.ok(JSON.stringify(tree).includes('全部工具统一开放'));
  assert.equal(nodes().filter(n => n.type === 'Input')[0].props.value, '64000', 'manual value, not capped window');
  for (const piece of ['77%', '61%', '提示后整理', '22777', '18333', '按条数']) {
    assert.ok(JSON.stringify(tree).includes(piece), piece);
  }
  nodes().filter(n => n.type === 'Input')[0].props.onChange('48000');
  nodes().filter(n => n.type === 'Input')[1].props.onChange('24');
  render(); button('刷新运行设置').props.onClick(); await settle();
  assert.equal(nodes().filter(n => n.type === 'Input')[0].props.value, '48000', 'refresh preserves dirty draft');
  assert.ok(JSON.stringify(tree).includes('全部工具统一开放'));
  assert.equal(calls.filter(c => c[0] === 'POST').length, 0, 'edit and refresh never authorize');
  assert.equal(button('清除 unknown（已核对结果）').props.disabled, false);
  calls.length = 0;
  button('应用窗口预算').props.onClick();
  button('应用窗口预算').props.onClick();
  await settle();
  assert.equal(calls.filter(c => c[0] === 'POST').length, 1, 'ref lock blocks rapid double clicks');
  assert.deepEqual(calls[0], ['POST', '/work-scene/context-window', { window: 48000 }]);
  assert.equal(calls.filter(c => c[0] === 'GET').length, 4, 'success rereads');
  button('归档旧内容（原文保留可恢复）').props.onClick(); await settle();
  assert.equal(calls.find(c => c[1] === '/work-scene/context/archive')[2].keep_last, 24);
  assert.ok(JSON.stringify(tree).includes('已归档 5 条'));
  assert.equal(nodes().filter(n => n.type === 'Input')[1].props.value, '24', 'archive readback preserves dirty preference');
  assert.equal(keepLast, 12, 'archiving does not save preference implicitly');
  nodes().filter(n => n.type === 'Input')[1].props.onChange('150'); render();
  button('保存归档偏好').props.onClick(); button('保存归档偏好').props.onClick(); await settle();
  assert.equal(calls.filter(c => c[1] === '/work-scene/context/archive-preference').length, 1);
  assert.equal(keepLast, 150);
  assert.ok(JSON.stringify(tree).includes('已重读确认归档偏好 150 条'));
  cleanup(); slots.length = 0; effects.length = 0; calls.length = 0;
  render(); const cleanupAgain = effects[0](); await settle();
  assert.equal(nodes().filter(n => n.type === 'Input')[0].props.value, '48000', 'remount restores saved budget');
  assert.equal(nodes().filter(n => n.type === 'Input')[1].props.value, '150', 'remount restores server archive preference');
  assert.ok(JSON.stringify(tree).includes('全部工具统一开放'), 'remount reads fixed open status');
  assert.equal(calls.filter(c => c[0] === 'POST').length, 0);
  nodes().filter(n => n.type === 'Input')[0].props.onChange('0'); render();
  button('应用窗口预算').props.onClick(); await settle();
  assert.equal(nodes().filter(n => n.type === 'Input')[0].props.value, '0');
  assert.ok(JSON.stringify(tree).includes('0（自动）'));
  failPost = '没有可归档的完整非 system 旧消息';
  button('归档旧内容（原文保留可恢复）').props.onClick(); await settle();
  assert.ok(nodes().some(n => n.type === 'Err' && n.props.msg.includes(failPost)));
  failPost = false; button('刷新运行设置').props.onClick(); await settle();
  calls.length = 0; failPost = true;
  button('归档旧内容（原文保留可恢复）').props.onClick();
  await settle();
  assert.equal(calls.length, 1, 'failure never retries or rereads automatically');
  assert.equal(calls[0][1], '/work-scene/context/archive');
  assert.equal(calls[0][2].expected_revision, 8);
  assert.match(calls[0][2].operation_id, /^[0-9a-f-]{36}$/);
  assert.equal(button('归档旧内容（原文保留可恢复）').props.disabled, true);
  assert.ok(nodes().some(n => n.type === 'Err' && /手动刷新/.test(n.props.msg)));
  failPost = false; failRead = true; calls.length = 0;
  button('刷新运行设置').props.onClick(); await settle();
  assert.equal(button('应用窗口预算').props.disabled, true);
  assert.equal(button('应用权限档位'), undefined);
  const permissionCard = nodes().find(n => n.type === 'Card' && n.props.title === '全局权限边界');
  assert.ok(JSON.stringify(permissionCard).includes('未知'));
  assert.ok(!JSON.stringify(permissionCard).includes('全部工具统一开放'));
  assert.equal(button('清除 unknown（已核对结果）'), undefined);
  failRead = false;
  const windowInput = () => nodes().filter(n => n.type === 'Input')[0];
  route = 'a';
  button('刷新运行设置').props.onClick(); await settle();
  windowInput().props.onChange('14567'); render();
  route = 'b'; manual = 0;
  button('刷新运行设置').props.onClick(); await settle();
  assert.equal(windowInput().props.value, '14567');
  assert.equal(button('应用窗口预算').props.disabled, true);
  calls.length = 0;
  button('应用窗口预算').props.onClick(); await settle();
  assert.equal(calls.length, 0, '旧路由草稿不能发往新路由');
  button('放弃旧草稿，按当前路由重新编辑').props.onClick(); render();
  assert.equal(windowInput().props.value, '0');
  windowInput().props.onChange('10000'); render();
  ackRoute = 'other';
  button('应用窗口预算').props.onClick(); await settle();
  assert.deepEqual(calls[0][2], { window: 10000, expected_route: 'b' });
  assert.equal(calls.length, 1, '回执路由不匹配不自动重试');
  assert.equal(button('应用窗口预算').props.disabled, true);
  ackRoute = undefined;
  button('刷新运行设置').props.onClick(); await settle();
  afterRoute = 'c';
  button('应用窗口预算').props.onClick(); await settle();
  assert.equal(button('应用窗口预算').props.disabled, true, '重读预算相同但路由已变也不得确认');
  assert.doesNotMatch(JSON.stringify(tree), /已重读确认手动预算/);
  assert.equal(windowInput().props.value, '10000');
  console.log('PASS 预算草稿锁定路由、显式重置、核对回执与重读路由');
  button('放弃旧草稿，按当前路由重新编辑').props.onClick(); render();
  failPost = '窗口 1024 token 不足以容纳当前输出预留 2400 token。';
  calls.length = 0;
  windowInput().props.onChange('1024'); render();
  button('应用窗口预算').props.onClick(); await settle();
  const budget = nodes().find(n => n.type === 'Card' && n.props.title === '模型窗口预算 / 上下文归档');
  const warning = nodes(budget).find(n => n.type === 'Err' && n.props.msg.includes(failPost));
  assert(warning, '缩小窗口冲突，具体服务端原因必须就在预算操作旁');
  assert.match(warning.props.msg, /刷新运行设置/);
  assert.doesNotMatch(warning.props.msg, /归档/);
  assert.equal(windowInput().props.value, '1024');
  assert(button('应用窗口预算').props.disabled);
  assert.deepEqual(calls, [['POST', '/work-scene/context-window', { window: 1024, expected_route: 'c' }]]);
  failPost = false; button('刷新运行设置').props.onClick(); await settle();
  assert.equal(windowInput().props.value, '1024');
  assert.doesNotMatch(JSON.stringify(tree), /不足以容纳/);
  const clear = () => button('清空当前上下文');
  calls.length = 0;
  global.window = { confirm: message => { assert.match(message, /4 条/); return false; } };
  clear().props.onClick(); await settle();
  assert.deepEqual(calls, [], '取消不发送清空请求');
  window.confirm = () => true;
  failPost = true;
  clear().props.onClick(); await settle();
  assert.deepEqual(calls, [['POST', '/work-scene/context/clear', { expected_revision: 8, confirm: true }]]);
  assert(clear().props.disabled, '版本冲突后不能用旧快照重试');
  failPost = false; button('刷新运行设置').props.onClick(); await settle();
  calls.length = 0;
  clear().props.onClick(); clear().props.onClick(); await settle();
  assert.deepEqual(calls.filter(c => c[0] === 'POST'), [['POST', '/work-scene/context/clear', { expected_revision: 8, confirm: true }]]);
  assert.equal(calls.filter(c => c[0] === 'GET').length, 4);
  assert.match(JSON.stringify(tree), /已清空/);
  assert(clear().props.disabled, '为空时不重复提交');
  assert.equal(keepLast, 150);
  delete global.window;
  console.log('PASS 上下文清空的确认、取消、防重复、冲突和重读');
  cleanupAgain();
  const runtimeSource = source.slice(source.indexOf('export function RuntimeSettings()'), source.indexOf('const DEFAULTS_ORDER'));
  assert.doesNotMatch(runtimeSource, /setInterval|setTimeout|\/authorization|\/runs|\/settings['"]/);
  assert.doesNotMatch(source, /RUNTIME_MODES|modeDirty|setMode|action === 'permission'/);
  assert.equal(calls.filter(c => c[0] === 'POST' && c[1] === '/work-scene/permissions').length, 0);
  // Settings.self-words.check.cjs 实际进入运行设置再离开，验证只在首次进入后保持挂载。
  assert.match(source, /id="settings-chapter-5"[^>]+hidden=\{chapter !== '运行设置'\}[^>]*>[\s\S]+?<RuntimeSettings/);
  // 旧模型代理凭据组件与「帮手」配置分组已退役；读设置失败不得拿凭据当授权兜底。
  assert.doesNotMatch(source, /ProxyCredentials|proxy-credentials|ProxyStatus/);
  assert.doesNotMatch(source, /帮手: \[|dsh_enabled|dsh_helper/);
  assert.match(source, /不会用任何已保存的凭据代为授权或兜底/);
  assert.match(source, /重试读取/);
  assert.match(source, /<ModelProfiles\b/);
  assert.match(source, /检测=\{/);
  assert.match(source, /上次检测结果/);
  // 委托审批不在网页上做：只展示待批，审批只认主人 QQ 私聊原话，页面不得 POST /commissions 伪造决定。
  assert.match(source, /在 QQ 主人私聊发送「同意 编号」或「拒绝 编号」/);
  assert.doesNotMatch(source, /api\.(post|put|patch|del)[^\n]*commissions/);
  // 只读列表的 aria-label 本来就叫「待批委托列表」：字面禁「批委托」在基线上就是红的，这里只查封写接口。
  assert.match(source, /arr<设置>\(委托\.data\?\.\['待批'\]\)\.map/);
  // 使用实际 Settings → ConfigGroups → Row 保存路径，toast 不算行内可见错误。
  slots.length = 0; effects.length = 0; calls.length = 0;
  cursor = 0; mod.exports.default({ target: 'models' });
  effects.splice(0).forEach(f => f());
  for (let i = 0; i < 10; i++) await Promise.resolve();
  cursor = 0;
  const page = mod.exports.default({ target: 'models' });
  const config = nodes(page).find(n => n.type?.name === 'ConfigGroups' && n.props.组们.includes('模型'));
  const view = config.type({ ...config.props, group: '模型' });
  const output = nodes(view).find(n => n.type === mod.exports.Row && n.props.k === 'llm_max_tokens');
  assert(output);
  const rowStart = cursor;
  const row = () => { cursor = rowStart; return output.type(output.props); };
  const token = () => nodes(row()).find(n => n.type === 'input').props;
  const store = () => nodes(row()).find(n => n.type === 'Btn' && n.props.children === '存').props.onClick();
  assert.match(JSON.stringify(row()), /输出预算.*窗口/);
  token().onChange({ target: { value: '999999' } });
  await store();
  assert.equal(token().value, '999999');
  assert.deepEqual(calls.filter(c => c[0] === 'PUT'), [['PUT', '/settings', { 竹鸟配置: { llm_max_tokens: 999999 } }]]);
  assert(nodes(row()).some(n => n.props.role === 'alert' && String(n.props.children).includes(conflict)), '不能只用通用提示覆盖服务端原因');
  failPut = false;
  token().onChange({ target: { value: '4096' } });
  await store();
  assert(!JSON.stringify(row()).includes(conflict));
  assert.equal(token().value, '4096');
  console.log('PASS Settings: 输出预算和缩窗失败行内展示服务端原因、保留草稿、手动修订后清理提示');
  const study = config.type({ ...config.props, group: '每日记忆整理',
    配置: { worker_enabled: true, learn_enabled: true, impression_study_hour: 23 } });
  const panel = nodes(study).find(n => n.props?.hidden === false);
  assert.match(JSON.stringify(panel), /署理.*每日学习.*记忆整理.*联想词整理/);
  assert.match(JSON.stringify(panel), /不依赖普通意向唤醒/);
  assert.match(JSON.stringify(panel), /默认整点只影响未自行改期/);
  assert(nodes(panel).some(n => n.props.href === '#intentions'));
  const hour = nodes(panel).find(n => n.props.k === 'impression_study_hour');
  const startHour = cursor;
  const hourRow = () => { cursor = startHour; return hour.type(hour.props); };
  const changeHour = async value => {
    nodes(hourRow()).find(n => n.type === 'input').props.onChange({ target: { value } });
    await nodes(hourRow()).find(n => n.type === 'Btn' && n.props.children === '存').props.onClick();
  };
  calls.length = 0;
  await changeHour('24');
  assert.equal(calls.length, 0);
  await changeHour('0');
  assert.deepEqual(calls.filter(c => c[0] === 'PUT'), [['PUT', '/settings', { 竹鸟配置: { impression_study_hour: 0 } }]]);
  console.log('PASS Settings: 两项整理共用开关、独立改期入口与默认整点校验');
  console.log('PASS Settings runtime: real exports/component, four endpoints, bounds, GET-only fixed-open permissions, unknown gate, ref lock, success reread, failure/no retry, CAS warning, lazy mount, retired proxy-credentials/帮手 config removed, read-error no credential fallback, mandate approvals read-only (QQ 私聊 同意/拒绝 编号, no POST)');
})().catch(e => { console.error(e); process.exitCode = 1; });
