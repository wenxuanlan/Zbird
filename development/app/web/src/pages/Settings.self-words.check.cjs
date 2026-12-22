/** node src/pages/Settings.self-words.check.cjs — real TSX, fake hooks/API; no network. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');
const source = fs.readFileSync(path.join(__dirname, 'Settings.tsx'), 'utf8');
const slots = [], effects = [], calls = [];
let cursor = 0, tree, failPut = false;
const original = { 人格四字段: { personality: 'persona', behavior_style: 'behavior', reply_style: 'reply', fallback: 'fallback' }, 规矩: 'rules' };
const full = 'Synthetic style reference\n' + '全文测试 <not-html> & 保留换行\n'.repeat(1000) + 'END';
let snapshot = { ...original, 自言: full };
const react = {
  useState(initial) { const i = cursor++; if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial; return [slots[i], v => { slots[i] = typeof v === 'function' ? v(slots[i]) : v; }]; },
  useRef(initial) { const i = cursor++; return slots[i] ||= { current: initial }; },
  useEffect(effect, deps) { const i = cursor++, old = slots[i]; if (!old || deps.some((v, n) => !Object.is(v, old.deps[n]))) { slots[i] = { deps, cleanup: old?.cleanup }; effects.push(() => { slots[i].cleanup?.(); slots[i].cleanup = effect(); }); } },
};
const jsx = (type, props) => ({ type, props });
const ContextLinksMock = props => jsx('div', { className: 'mock-association-index', 'data-mode': props.mode, children: '联想词索引内容' });
const ui = new Proxy({ useToast: () => () => {}, useLoad: () => ({}) }, { get: (target, key) => target[key] || key });
const output = ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX }, reportDiagnostics: true });
assert.deepEqual(output.diagnostics, []);
const mod = { exports: {} };
new Function('exports', 'require', 'module', output.outputText)(mod.exports, id => {
  if (id === 'react') return react;
  if (id === 'react/jsx-runtime') return { jsx, jsxs: jsx, Fragment: 'Fragment' };
  if (id === '../components/ui') return ui;
  if (id === '../lib/api') return { api: {
    async get(url) { assert.equal(url, '/settings'); calls.push(['GET', url]); return snapshot; },
    async put(url, body) { assert.equal(url, '/settings'); calls.push(['PUT', url, body]); if (failPut) throw Error('synthetic save failure'); snapshot = { ...snapshot, ...(body.规矩 !== undefined ? { 规矩: body.规矩 } : {}), ...(body.自言 !== undefined ? { 自言: body.自言 } : {}), 人格四字段: { ...snapshot.人格四字段, ...body.人格四字段 } }; return { 改了: Object.keys(body) }; },
  }, errText: String };
  if (id === '../lib/format') return { arr: v => Array.isArray(v) ? v : [], cut: String, num: String };
  if (id === './ContextLinks') return { default: ContextLinksMock };
  if (['../lib/daily-windows', './ModelProfiles', './EmbeddingSettings'].includes(id)) return {};
  throw Error(`Unexpected import: ${id}`);
}, mod);
function nodes(node = tree) { return Array.isArray(node) ? node.flatMap(nodes) : node && typeof node === 'object' ? [node, ...nodes(node.props?.children ?? null), ...nodes(node.props?.extra ?? null)] : []; }
let target;
function render() { cursor = 0; tree = mod.exports.default({ target }); }
async function settle() { for (let i = 0; i < 8; i++) { render(); effects.splice(0).forEach(f => f()); await Promise.resolve(); } render(); }
function tabs() { return nodes().find(n => n.type === 'Tabs'); }
function tab(name) { tabs().props.onChange(name); render(); }
function area(name) { return nodes().find(n => n.type === 'textarea' && n.props['aria-label'] === name); }
function button(label) { const n = nodes().find(n => n.type === 'Btn' && n.props.children === label); assert(n, `button ${label}`); return n; }
function edit(name, value) { area(name).props.onChange({ target: { value } }); render(); }
function editable(value = snapshot.自言 || '') {
  const a = area('自言全文'); assert(a); assert.equal(a.props.value, value);
  assert.equal(a.props.readOnly, undefined); assert.equal(typeof a.props.onChange, 'function');
  assert.equal(a.props.dangerouslySetInnerHTML, undefined);
  assert.match(JSON.stringify(tree), /独立保存.*额外风格参考.*不替换人格四字段或规矩/);
}
(async () => {
  await settle();
  const chapter = i => nodes().find(n => n.props.id === 'settings-chapter-' + i);
  const runtime = () => nodes().find(n => n.type === mod.exports.RuntimeSettings);
  assert.ok(!runtime(), '未进入运行设置时不能挂载');
  target = 'models'; await settle();
  assert.equal(chapter(4).props.hidden, false, '直达模型');
  assert.ok(!runtime());
  target = 'runtime'; await settle();
  assert.equal(chapter(5).props.hidden, false, '直达运行设置');
  assert.ok(runtime());
  target = undefined; await settle();
  assert.equal(chapter(5).props.hidden, false, '普通切页回来不重置运行设置');
  const changeChapter = i => nodes().find(n => n.props['aria-controls'] === 'settings-chapter-' + i).props.onClick();
  changeChapter(0); await settle();
  assert.ok(runtime() && chapter(5).props.hidden, '运行设置挂载后仅隐藏，不卸载');
  assert.equal(chapter(0).props.hidden, false);
  assert.deepEqual(tabs().props.tabs.map(t => t.key), ['脾气', '规矩', '自言', '联想词索引']);
  const card = nodes().find(n => n.type === 'Card' && n.props.title === '她是谁（人格·只有这一套）');
  assert(nodes(card).includes(tabs()), 'all four tabs share the persona card');
  assert.equal(nodes().filter(n => n.type === 'textarea').length, 4);
  edit('她是谁（人格）', 'draft persona');
  tab('规矩'); assert.equal(area('规矩').props.value, 'rules'); edit('规矩', 'draft rules');
  const writesBefore = calls.filter(c => c[0] === 'PUT').length;
  tab('自言'); editable(); assert.equal(area('自言全文').props.value, full);
  assert.equal(calls.filter(c => c[0] === 'PUT').length, writesBefore, 'view does not write');
  assert.equal(area('规矩'), undefined);
  tab('脾气'); assert.equal(area('她是谁（人格）').props.value, 'draft persona');
  tab('规矩'); assert.equal(area('规矩').props.value, 'draft rules');
  tab('自言'); await button('存下来').props.onClick(); await settle();
  assert.deepEqual(calls.filter(c => c[0] === 'PUT'), [['PUT', '/settings', { 人格四字段: { personality: 'draft persona' }, 规矩: 'draft rules' }]]);
  editable();
  tab('脾气'); edit('她怎么说话（回复风格）', 'unsaved reply');
  tab('自言'); button('撤回改动').props.onClick(); render();
  tab('脾气'); assert.equal(area('她怎么说话（回复风格）').props.value, 'reply');
  edit('她是谁（人格）', 'local conflict');
  snapshot = { ...snapshot, 人格四字段: { ...snapshot.人格四字段, personality: 'remote persona', behavior_style: 'remote behavior' }, 自言: 'new synthetic style' };
  button('刷新').props.onClick(); await settle();
  assert.equal(area('她是谁（人格）').props.value, 'local conflict');
  assert.match(JSON.stringify(tree), /服务端已更新/);
  tab('自言'); editable(); button('撤回改动').props.onClick(); render();
  tab('脾气'); assert.equal(area('她是谁（人格）').props.value, 'remote persona');
  for (const value of [undefined, '']) {
    snapshot = { ...snapshot, 自言: value }; button('刷新').props.onClick(); await settle(); tab('自言'); editable();
    assert.equal(area('自言全文').props.placeholder, '暂无自言');
    assert(nodes().some(n => n.type === 'p' && n.props.children === '暂无自言'));
  }
  assert.equal(calls.filter(c => c[0] === 'PUT').length, 1, 'refresh/reset/view never write');
  tab('联想词索引');
  const index = nodes().find(n => n.type === ContextLinksMock);
  assert(index, 'settings renders the shared association index instead of the old file editor');
  assert.equal(index.props.mode, 'index');
  assert.equal(nodes().some(n => n.type === 'textarea' && n.props['aria-label'] === '记忆库关键词'), false);
  assert.equal(calls.filter(c => c[0] === 'PUT').length, 1, 'opening association index does not write settings');
  tab('脾气'); assert.equal(area('她怎么做事（行为风格）').props.value, 'remote behavior');
  tab('自言'); editable();
  assert.match(source, /const PERSONA_FIELDS = \['personality', 'behavior_style', 'reply_style', 'fallback', '规矩', '自言'\] as const/);
  const selfDraft = full + '\n自言草稿 🌿';
  edit('自言全文', selfDraft); editable(selfDraft);
  tab('规矩'); tab('自言'); editable(selfDraft);
  button('撤回改动').props.onClick(); render(); editable();
  edit('自言全文', selfDraft);
  await button('存下来').props.onClick(); await settle();
  assert.deepEqual(calls.filter(c => c[0] === 'PUT').at(-1), ['PUT', '/settings', { 自言: selfDraft }]);
  editable(selfDraft);
  const siblings = { 人格四字段: { ...snapshot.人格四字段 }, 规矩: snapshot.规矩 };
  edit('自言全文', ''); editable('');
  assert(nodes().some(n => n.type === 'p' && n.props.children === '暂无自言'), 'empty state follows draft before save');
  await button('存下来').props.onClick(); await settle();
  assert.deepEqual(calls.filter(c => c[0] === 'PUT').at(-1), ['PUT', '/settings', { 自言: '' }]);
  assert.equal(snapshot.自言, '');
  assert.deepEqual({ 人格四字段: snapshot.人格四字段, 规矩: snapshot.规矩 }, siblings);
  edit('自言全文', 'retained after failure'); failPut = true;
  await button('存下来').props.onClick(); await settle();
  editable('retained after failure');
  assert.match(JSON.stringify(tree), /保存失败，草稿已保留，请重试/);
  button('存下来'); failPut = false;
  snapshot = { ...snapshot, 自言: 'remote self-words', 规矩: 'remote sibling rules' };
  button('刷新').props.onClick(); await settle(); editable('retained after failure');
  assert(nodes().some(n => n.type === 'p' && JSON.stringify(n.props.children).includes('服务端已更新') && JSON.stringify(n.props.children).includes('自言')));
  tab('规矩'); assert.equal(area('规矩').props.value, 'remote sibling rules');
  tab('自言'); button('撤回改动').props.onClick(); render(); editable('remote self-words');
  edit('自言全文', 'overwrite remote self-words');
  snapshot = { ...snapshot, 自言: 'newer remote self-words' }; button('刷新').props.onClick(); await settle();
  await button('存下来').props.onClick(); await settle();
  assert.deepEqual(calls.filter(c => c[0] === 'PUT').at(-1), ['PUT', '/settings', { 自言: 'overwrite remote self-words' }]);
  editable('overwrite remote self-words');
  assert.equal(calls.filter(c => c[0] === 'PUT').length, 5);
  console.log('Settings self-words + association index: PASS (real TSX + fake hooks/API; four peer tabs; editable full Unicode/newlines; index replaces archived-file editor; self-words sparse PUT/clear/conflict/reset/overwrite; failed save retains draft; clean siblings sync; no network)');
})().catch(error => { console.error(error); process.exitCode = 1; });
