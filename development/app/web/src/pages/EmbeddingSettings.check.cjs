/** node src/pages/EmbeddingSettings.check.cjs — 真实 EmbeddingSettings.tsx + 设置页归属断言；无网络、不碰生产配置。 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const web = [path.resolve(__dirname, '../..'), path.resolve(__dirname, '../../app/web')].find((p) =>
  fs.existsSync(path.join(p, 'node_modules/typescript')),
);
assert.ok(web, '找不到 app/web');
const ts = require(path.join(web, 'node_modules/typescript'));
const source = fs.readFileSync(path.join(web, 'src/pages/EmbeddingSettings.tsx'), 'utf8');
const settingsSource = fs.readFileSync(path.join(web, 'src/pages/Settings.tsx'), 'utf8');

const slots = [];
let cursor = 0;
let tree;
const react = {
  useState(init) {
    const i = cursor++;
    if (!(i in slots)) slots[i] = typeof init === 'function' ? init() : init;
    return [slots[i], (v) => { slots[i] = typeof v === 'function' ? v(slots[i]) : v; }];
  },
  useRef(init) {
    const i = cursor++;
    return (slots[i] ||= { current: init });
  },
};
const jsx = (type, props) => ({ type, props });
const output = ts.transpileModule(source, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  reportDiagnostics: true,
});
assert.deepEqual(output.diagnostics, []);
const mod = { exports: {} };
new Function('exports', 'require', 'module', output.outputText)(mod.exports, (id) => {
  if (id === 'react') return react;
  if (id === 'react/jsx-runtime') return { jsx, jsxs: jsx, Fragment: 'Fragment' };
  if (id === '../components/ui') return { Card: 'Card', Btn: 'Btn', Field: 'Field', Input: 'Input' };
  throw Error(`Unexpected import: ${id}`);
}, mod);

const { EmbeddingSettings, EMBEDDING_ROWS } = mod.exports;

// GET 只回 _mask（空=未配置，否则是掩码）：掩码只判断存没存，绝不预填、绝不回传。
const MASK = 'sk-abc1…7xyz';
let 配置 = {
  embedding_enabled: true,
  person_embedding_enabled: false,
  embedding_provider: 'cloudflare',
  embedding_base_url: '',
  embedding_model: '@cf/qwen/qwen3-embedding-0.6b',
  embedding_min_sim: 0.6,
  embedding_weight: 1,
  embedding_batch: 16,
  embedding_account: 'acc-1',
  embedding_key: MASK,
};
const 改了 = ['embedding_min_sim'];
let secretCalls = [];
let secretImpl = async (v, clear) => { secretCalls.push([v, clear]); return true; };
const props = {
  配置,
  改了,
  renderRow: (k, v, dirty) => ({ type: 'StubRow', props: { k, v, dirty } }),
  onSaveSecret: (v, clear) => secretImpl(v, clear),
};
let confirmAnswer = false;
global.window = { confirm: () => confirmAnswer };

const dump = () => JSON.stringify(tree);
function render() { cursor = 0; tree = EmbeddingSettings(props); }
function nodes(node = tree) {
  return Array.isArray(node) ? node.flatMap(nodes) : node && typeof node === 'object' ? [node, ...nodes(node.props?.children ?? null)] : [];
}
const details = () => nodes().find((n) => n.type === 'details');
const summary = () => nodes().find((n) => n.type === 'summary');
const keyInput = () => nodes().find((n) => n.type === 'Input');
const button = (label) => nodes().find((n) => n.type === 'Btn' && String(n.props.children).includes(label));
const alert = () => nodes().find((n) => n.props?.role === 'alert');
const status = () => nodes().find((n) => n.props?.role === 'status');
async function settle() { for (let i = 0; i < 24; i++) await Promise.resolve(); render(); }

// 穿过实际的设置页、通用配置行和布尔开关，验证授权不会跟随浏览、读取或其它配置提交。
async function checkPersonPermission() {
  const writes = [];
  const api = {
    get: async () => ({ 竹鸟配置: { embedding_enabled: true, person_embedding_enabled: false, embedding_key: MASK } }),
    put: async (url, body) => { writes.push([url, body]); return { 改了: ['person_embedding_enabled'] }; },
  };
  const page = {};
  const ui = new Proxy({ useToast: () => () => {}, useLoad: () => ({}) }, { get: (obj, key) => obj[key] || key });
  const compiled = ts.transpileModule(settingsSource, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  });
  new Function('exports', 'require', compiled.outputText)(page, id => {
    if (id === 'react') return { ...react, useEffect(fn, deps) {
      const i = cursor++;
      if (!slots[i] || deps.some((v, j) => slots[i][j] !== v)) { slots[i] = deps; fn(); }
    } };
    if (id === 'react/jsx-runtime') return { jsx, jsxs: jsx, Fragment: 'Fragment' };
    if (id === '../components/ui') return ui;
    if (id === '../lib/api') return { api, errText: String };
    if (id === '../lib/format') return { arr: value => value || [], cut: String, num: Number, ts: String };
    if (id === './EmbeddingSettings') return mod.exports;
    if (['../lib/daily-windows', './ModelProfiles', './ContextLinks'].includes(id)) return {};
    throw Error(`Unexpected import: ${id}`);
  });
  slots.length = cursor = 0;
  page.default();
  for (let i = 0; i < 8; i++) await Promise.resolve();
  cursor = 0;
  const card = nodes(page.default()).find(n => n.type === EmbeddingSettings);
  const row = nodes(card.type(card.props)).find(n => n.type === page.Row && n.props.k === 'person_embedding_enabled');
  const setting = nodes(row.type(row.props)).find(n => typeof n.type === 'function');
  const toggle = nodes(setting.type(setting.props)).find(n => n.type === 'Switch');
  assert.equal(toggle.props.on, false);
  assert.deepEqual(writes, [], '打开设置不写配置');
  toggle.props.onChange(true);
  assert.deepEqual(writes, [['/settings', { 竹鸟配置: { person_embedding_enabled: true } }]]);
}

(async () => {
  render();

  // 人物索引另行授权，不能随总开关被打开；密钥绝不交给通用 Row。
  assert.deepEqual(EMBEDDING_ROWS, [
    'embedding_enabled', 'person_embedding_enabled', 'embedding_provider', 'embedding_base_url', 'embedding_model',
    'embedding_min_sim', 'embedding_weight', 'embedding_batch', 'embedding_account',
  ]);
  const rows = nodes().filter((n) => n.type === 'StubRow');
  assert.deepEqual(rows.map((r) => r.props.k), EMBEDDING_ROWS);
  assert.equal(rows.some((r) => r.props.k === 'embedding_key'), false);
  assert.equal(rows.find((r) => r.props.k === 'embedding_min_sim').props.dirty, true);
  assert.equal(rows.find((r) => r.props.k === 'embedding_enabled').props.dirty, false);
  assert.equal(rows.find((r) => r.props.k === 'embedding_account').props.v, 'acc-1');
  const personRow = () => nodes().find(n => n.type === 'StubRow' && n.props.k === 'person_embedding_enabled');
  assert.equal(personRow().props.v, false);
  for (const message of ['人物档案', '默认关闭', '同一向量服务', '可能包括详细住址', '联系方式', '本地检索']) {
    assert.ok(dump().includes(message), message);
  }
  cursor = 0;
  tree = EmbeddingSettings({ ...props, 配置: { ...配置, embedding_enabled: false, person_embedding_enabled: true }, 改了: ['person_embedding_enabled'] });
  // 开启前就能在总开关上方看到历史补嵌和查询的外发范围、隐私及费用提示。
  const items = nodes();
  const beforeSwitch = items.slice(0, items.findIndex(n => n.props.k === 'embedding_enabled'));
  const notice = beforeSwitch.filter(n => n.type === 'p').map(n => n.props.children).join('');
  assert.match(notice, /开启.*分批.*历史普通记忆.*知识片段.*向量服务/);
  assert.match(notice, /查询/);
  assert.match(notice, /私人内容/);
  assert.match(notice, /计费/);
  assert.equal(personRow().props.v, true, '暂停总开关不自动撤销单独的授权');
  assert.equal(personRow().props.dirty, true);
  assert.deepEqual(secretCalls, []);
  render();

  // 默认折叠：原生 details 无 open、非受控，children 仍挂载（折叠不卸载，草稿不丢）。
  assert.equal('open' in details().props, false, '默认折叠');
  assert.ok(details().props.children, '折叠时 children 仍在树里');
  assert.doesNotMatch(source, /<details[^>]*\bopen\b/);
  assert.match(JSON.stringify(summary()), /语义召回/);
  assert.match(JSON.stringify(summary()), /密钥已存（不回显）/);
  assert.match(JSON.stringify(summary()), /展开/);
  assert.match(JSON.stringify(summary()), /收起/);
  assert.doesNotMatch(JSON.stringify(details()), new RegExp(MASK.replace(/\./g, '\\.')), '掩码不进页面任何位置');

  // 密钥输入：password、空草稿，不预填掩码。
  assert.equal(keyInput().props.type, 'password');
  assert.equal(keyInput().props.value, '');
  assert.match(keyInput().props.placeholder, /已存密钥（不回显）/);
  assert.equal(button('保存密钥').props.disabled, true, '没填就不能提交');
  assert.match(source, /只写不回显|不回显/);

  // 保存新密钥：同一 render 连点也只发一次；成功清空草稿并提示不回显。
  keyInput().props.onChange('sk-brand-new');
  render();
  assert.equal(keyInput().props.value, 'sk-brand-new');
  secretCalls = [];
  button('保存密钥').props.onClick();
  button('保存密钥').props.onClick();
  await settle();
  assert.deepEqual(secretCalls, [['sk-brand-new', false]], '同帧连点只发一次请求');
  assert.equal(keyInput().props.value, '', '成功后清空草稿');
  assert.match(String(status().props.children), /密钥已保存/);
  assert.equal(alert(), undefined);
  assert.equal(button('保存密钥').props.disabled, true);

  // 后端返回失败（false）：草稿保留、固定提示、不回显草稿。
  secretImpl = async () => false;
  keyInput().props.onChange('sk-keep-me');
  render();
  button('保存密钥').props.onClick();
  await settle();
  assert.equal(keyInput().props.value, 'sk-keep-me', '失败保留草稿');
  assert.match(String(alert().props.children), /密钥没保存成功/);
  assert.match(String(alert().props.children), /错误正文不回显/);
  assert.doesNotMatch(String(alert().props.children), /sk-keep-me/, '错误提示不带草稿');
  assert.equal(button('保存密钥').props.disabled, false, '可重试');

  // onSaveSecret 抛错：同样保留草稿，后端正文一个字都不回显。
  secretImpl = async () => { throw Error('后端说 sk-keep-me 不合法'); };
  button('保存密钥').props.onClick();
  await settle();
  assert.equal(keyInput().props.value, 'sk-keep-me', '抛错也保留草稿');
  assert.match(String(alert().props.children), /密钥没保存成功/);
  assert.doesNotMatch(String(alert().props.children), /后端说|不合法/, '后端正文不回显');

  // 清除：用户取消不发请求；确认后传空串，同帧连点仍只发一次。
  secretImpl = async (v, clear) => { secretCalls.push([v, clear]); return true; };
  confirmAnswer = false;
  secretCalls = [];
  button('清除已存密钥').props.onClick();
  await settle();
  assert.deepEqual(secretCalls, [], '用户取消清除：不发请求');
  assert.match(String(keyInput().props.placeholder), /已存密钥/);
  assert.equal(keyInput().props.value, 'sk-keep-me', '取消后草稿不动');
  confirmAnswer = true;
  secretCalls = [];
  button('清除已存密钥').props.onClick();
  button('清除已存密钥').props.onClick();
  await settle();
  assert.deepEqual(secretCalls, [['', true]], '清除只发一次、传空串');
  assert.match(String(status().props.children), /密钥已清除/);

  // 没存密钥：summary 说未存，清除按钮不可点，仍不出现 embedding_key 行。
  slots.length = 0;
  cursor = 0;
  配置 = { embedding_enabled: false, embedding_provider: 'cloudflare', embedding_key: '' };
  tree = EmbeddingSettings({ ...props, 配置, 改了: [] });
  assert.match(JSON.stringify(summary()), /密钥未存/);
  assert.equal(button('清除已存密钥').props.disabled, true);
  assert.match(String(keyInput().props.placeholder), /贴上密钥/);
  assert.equal(nodes().some((n) => n.type === 'StubRow' && n.props.k === 'embedding_key'), false);
  assert.equal(personRow(), undefined, '旧后端没有人物向量开关时，不构造新配置');
  assert.doesNotMatch(source, /localStorage|console\.log/, '不写浏览器存储、不打日志');

  // 说话与自由活动同章，向量记忆独立折叠。
  assert.match(settingsSource, /const 说话与活动组 = \['说话', '自由活动'\];/);
  assert.match(settingsSource, /const 通用配置组 = Object\.keys\(DEFAULTS_ORDER\)\.filter\(\(组\) => 组 !== '向量记忆' && !说话与活动组\.includes\(组\)\);/);
  assert.equal((settingsSource.match(/组们=\{/g) || []).length, 2, '只有两处挂分组面板，同一个键不会挂两回');
  const chapter1 = settingsSource.slice(settingsSource.indexOf('id="settings-chapter-1"'), settingsSource.indexOf('id="settings-chapter-2"'));
  const chapter4 = settingsSource.slice(settingsSource.indexOf('id="settings-chapter-4"'), settingsSource.indexOf("chapter === '运行设置'"));
  assert.match(chapter1, /组们=\{说话与活动组\}/);
  assert.match(chapter1, /存\(\{ 说话闸: v \}\)/, '安静模式仍可保存');
  assert.doesNotMatch(chapter1, /组们=\{通用配置组\}/);
  assert.match(chapter4, /组们=\{通用配置组\}/);
  assert.doesNotMatch(chapter4, /组们=\{说话与活动组\}/);
  assert.doesNotMatch(settingsSource, /configGroups|activeConfigGroup/, '旧的全组遍历已删');
  assert.match(settingsSource, /hidden=\{active !== 组\}/, '分组行用 hidden 隐藏，不卸载（草稿保留）');
  assert.doesNotMatch(settingsSource, /主动班|主动找话|主动干活|proactive_/, '旧自动找话和挑活不再提供开关');
  // 向量记忆：账户 ID 可在界面填；密钥不进通用 Row，改由专门组件管。
  const embeddingGroup = settingsSource.match(/向量记忆: \[([^\]]*)\]/);
  assert.ok(embeddingGroup);
  assert.match(embeddingGroup[1], /'embedding_account'/);
  assert.match(embeddingGroup[1], /'person_embedding_enabled'/);
  assert.doesNotMatch(embeddingGroup[1], /'embedding_key'/);
  assert.match(chapter4, /<EmbeddingSettings/);
  assert.match(chapter4, /onSaveSecret=\{存密钥\}/);
  assert.match(settingsSource, /embedding_account: '.*Cloudflare 账户 ID/);

  // 密钥保存不走 存()/errText：直接 PUT /settings，失败只用固定提示；纳入 beginSave/endSave 防并发旧读覆盖。
  const secretFn = settingsSource.slice(settingsSource.indexOf('const 存密钥'), settingsSource.indexOf('if (d.loading)'));
  assert.match(secretFn, /api\.put<设置>\('\/settings', \{ 竹鸟配置: \{ embedding_key: 值 \} \}\)/);
  assert.match(secretFn, /d\.beginSave\(\)/);
  assert.match(secretFn, /d\.endSave\(\)/);
  assert.doesNotMatch(secretFn, /errText/, '失败只用固定提示，不弹后端正文');

  await checkPersonPermission();
  console.log('PASS EmbeddingSettings: 外发范围、隐私与计费提示，人物索引单独授权与旧配置兼容；9 个普通配置项、密钥遮罩、清除与保存、分组归属。');
})().catch((e) => { console.error(e); process.exitCode = 1; });
