/** node src/components/StudyStatusCard.check.cjs — isolated; no network, no production data.
 * 只读整理状态卡：旧版、两条内置事务、开关与静止；缺项不冒充 0 成功。 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');

const source = fs.readFileSync(path.join(__dirname, 'StudyStatusCard.tsx'), 'utf8');
const output = ts.transpileModule(source, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  reportDiagnostics: true,
});
assert.deepEqual(output.diagnostics, []);

let payload = null;
const calls = [];
const api = {
  get(url) { calls.push(['GET', url]); return Promise.resolve(payload); },
  post() { throw Error('卡片不得写'); },
  put() { throw Error('卡片不得写'); },
  patch() { throw Error('卡片不得写'); },
  del() { throw Error('卡片不得写'); },
};

let cursor = 0;
const slots = [];
/** 与 ui.tsx 的 useLoad 同契约的测试替身：deps 变化或 reload 才重新读。 */
function useLoad(fn, deps = []) {
  const i = cursor++;
  if (!(i in slots)) slots[i] = { key: null, data: null, err: '', loading: true };
  const s = slots[i];
  const key = JSON.stringify(deps);
  if (s.key !== key) {
    s.key = key;
    if (s.data === null) s.loading = true;
    fn().then((d) => { s.data = d; s.err = ''; })
      .catch((e) => { s.err = e instanceof Error ? e.message : String(e); })
      .finally(() => { s.loading = false; });
  }
  return { data: s.data, err: s.err, loading: s.loading, reload: () => { s.key = null; } };
}

const jsx = (type, props) => typeof type === 'function' ? type(props || {}) : { type, props: props || {} };
const ui = {
  useLoad,
  Card: 'Card',
  Btn: 'Btn',
  Loading: (p) => ({ type: 'Loading', props: { children: p.what } }),
  Err: (p) => ({ type: 'Err', props: { children: p.msg } }),
};

const mod = { exports: {} };
new Function('exports', 'require', 'module', output.outputText)(mod.exports, (id) => {
  if (id === 'react/jsx-runtime') return { jsx, jsxs: jsx, Fragment: 'Fragment' };
  if (id === '../lib/api') return { api };
  if (id === './ui') return ui;
  throw Error(`Unexpected import: ${id}`);
}, mod);

const Card = mod.exports.default;
assert.equal(typeof Card, 'function');
assert.equal(typeof mod.exports.statusTime, 'function');

function nodes(node) {
  if (Array.isArray(node)) return node.flatMap(nodes);
  if (!node || typeof node !== 'object') return [];
  return [node, ...nodes(node.props?.children ?? null), ...nodes(node.props?.extra ?? null)];
}
function collect(node, out) {
  if (Array.isArray(node)) { for (const n of node) collect(n, out); return out; }
  if (typeof node === 'string' || typeof node === 'number') { out.push(String(node)); return out; }
  if (node && typeof node === 'object' && node.props) collect(node.props.children, out);
  return out;
}
function text() { return collect(tree, []).join(''); }
async function settle() { for (let i = 0; i < 8; i++) await Promise.resolve(); render(); }
let extraProps = {};
function render() { cursor = 0; tree = Card({ refreshKey: 0, ...extraProps }); }
function button(label) { return nodes(tree).find((n) => n.type === 'Btn' && n.props.children === label); }
let tree;

(async () => {
  payload = {ok: true, scope: 'daily_memory', hour: 23, worker_enabled: true, learn_enabled: true,
    first_day: '2026-11-26', attempt_day: '2026-11-27', coverage_start_ms: 1700000000000, last_success_ms: 1700000001000};
  render(); assert.deepEqual(calls, [['GET', '/study/status']]); await settle();
  assert.match(text(), /档案 \/ 记住 \/ 事件 \/ 知识 \/ 说法/);
  assert.match(text(), /已开启 · 本地 23:00/);
  assert.match(text(), /最近自动尝试的计划日：2026-11-27/);
  assert.match(text(), /最近成功的覆盖截止：/);
  assert.match(text(), /手动整理不推进自动截止点/);
  assert.doesNotMatch(text(), /积压|重试|待人工核验|处理完/);
  assert.equal(calls.length, 1);
  let reloads = 0; extraProps = {onReload: () => reloads++}; render();
  payload = {ok: true, scope: 'daily_memory', worker_enabled: false};
  button('刷新状态').props.onClick(); render(); await settle();
  assert.equal(calls.length, 2); assert.equal(reloads, 1);
  assert.match(text(), /已关闭 · 时点未知/);
  assert.match(text(), /最近成功的覆盖截止：未记录/);
  payload = {ok: true, scope: 'paged', backlog_messages: 100};
  extraProps = {refreshKey: 1}; render(); await settle();
  assert.match(text(), /未收到可识别的每日整理状态/);
  assert.doesNotMatch(text(), /积压/);
  assert.equal(mod.exports.studyCounts({印象: 2, 档案: 0, 记住: 1, 事件: 0, 知识: null, 说法: 0}, 3), '档案 0 · 记住 1 · 事件 0 · 知识新增未单独计数 · 说法 0 · 文件写入成功 3 次（不等于新增知识数）');
  assert.equal(mod.exports.studyCounts({印象: 2}), null);
  payload = {ok: true, scope: 'daily_memory', worker_enabled: true, learn_enabled: true};
  extraProps = {refreshKey: 2}; render(); await settle();
  assert.match(text(), /档案 \/ 记住 \/ 事件 \/ 知识 \/ 说法/);
  assert.doesNotMatch(text(), /印象/);
  const five = {档案: 2, 记住: 1, 事件: 0, 知识: null, 说法: 0};
  assert.match(mod.exports.studyCounts(five, 0), /^档案 2 · 记住 1/);
  console.log('PASS daily study status, unknowns, read-only refresh and five confirmed counters');

  const memory = { id: 'm+1', routine: 'memory', title: '傍晚回顾', state: 'active',
    next_due_ms: 1800000000000, last_success_ms: 1700000000000,
    last: { status: 'completed', ts_ms: 1700010000000, changes: 0, shared: true } };
  const words = { id: 'a/b ?', routine: 'associations', title: '傍晚回顾', state: 'paused',
    next_due_ms: 1800010000000, last_success_ms: null,
    last: { status: 'partial', ts_ms: 1700020000000, remaining: 7, changes: 2, shared: true } };
  const read = async (patch = {}) => {
    payload = { ok: true, scope: 'daily_memory', worker_enabled: true, learn_enabled: true, hour: 8,
      routines: [memory, words], routine_blocked: false, ...patch };
    const before = calls.length;
    button('刷新状态').props.onClick(); render(); await settle();
    assert.deepEqual(calls.slice(before), [['GET', '/study/status']]);
  };
  await read();
  const lines = () => nodes(tree).filter(n => n.type === 'li').map(n => collect(n, []).join(''));
  assert.deepEqual(nodes(tree).filter(n => n.props.href?.startsWith('#intentions?id=')).map(n => n.props.href),
    ['#intentions?id=m%2B1', '#intentions?id=a%2Fb%20%3F']);
  assert.match(lines()[0], /记忆整理.*傍晚回顾.*进行中/);
  assert.match(lines()[1], /联想词整理.*傍晚回顾.*已暂停/);
  assert(lines()[0].includes(mod.exports.statusTime(memory.next_due_ms)));
  assert(lines()[0].includes(mod.exports.statusTime(memory.last.ts_ms)));
  assert(lines()[0].includes(mod.exports.statusTime(memory.last_success_ms)));
  assert.match(lines()[0], /材料已覆盖.*变更 0.*共享批次/);
  assert.match(lines()[1], /部分覆盖.*剩余 7.*变更 2/);
  assert.doesNotMatch(lines()[1], /下次执行|下次整理|材料已覆盖/);
  assert.match(text(), /覆盖.*不代表.*写入/);
  assert.match(text(), /默认.*本地 08:00/);
  for (const [status, expected] of [['skipped', '暂不整理'], ['failed', '失败'], ['unknown', '结果未知'],
    ['running', '进行中'], ['invalidated', '已失效']]) {
    await read({ routines: [{ ...words, state: 'closed', next_due_ms: null, last: { status, ts_ms: 1700030000000 } }] });
    assert(lines()[0].includes('已结束') && lines()[0].includes(expected), status);
    assert.doesNotMatch(lines()[0], /材料已覆盖|剩余 0|变更 0|共享批次/);
  }
  await read({ routines: [{ ...words, state: 'active', next_due_ms: null, last: undefined }] });
  assert.match(text(), /未安排.*暂无记录/);
  await read({ routine_blocked: true });
  assert.match(text(), /静止.*待核实.*暂不调度/);
  assert.doesNotMatch(text(), /下次执行|下次整理|下次计划|自动调度：已开启/);
  await read({ routine_blocked: true, routines: undefined });
  assert.match(text(), /暂不调度/);
  for (const [key, label] of [['worker_enabled', '署理'], ['learn_enabled', '每日学习']]) {
    await read({ [key]: false });
    assert(text().includes(label + '已关闭'));
    assert.doesNotMatch(text(), /下次执行|下次整理|下次计划|静止/);
    assert.match(text(), /材料已覆盖/);
  }
  await read({ routines: [] });
  assert.match(text(), /暂无内置整理事务/);
  console.log('PASS 内置整理：双项独立进度、覆盖与零写入、共享批次、暂停与关闭、静止和直达意向');
})().catch((e) => { console.error(e); process.exitCode = 1; });
