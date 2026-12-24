/** node src/pages/Tools.check.cjs：真实 TSX、内存注册表和模拟传输，不连接服务。 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');

const calls = [], gets = [], effects = [];
const notices = [];
let receipt = { ok: true, text: '收到合成请求' };
const browser = Object.assign(new EventTarget(), { location: { hash: '#tools' } });
const builtin = name => ({ 名字: name, 说明: '说明：' + name, 短说明: '简介', 来源: '内置', 危险: false, 参数: [] });
const plugin = {
  名字: 'garden_weather', 来源: 'garden-box', 危险: true, 短说明: '合成天气。',
  说明: '合成天气。' + '长'.repeat(130) + '末尾说明',
  参数: [
    { 名字: 'region', 类型: 'string', 说明: '地理分区', 必填: true, 默认: null, 可选值: ['coast', 'plateau'] },
    { 名字: 'months', 类型: 'array', 说明: '月份', 必填: true, 默认: null, 可选值: [] },
    { 名字: 'push', 类型: 'bool', 说明: '发送', 必填: false, 默认: false, 可选值: [] },
    { 名字: 'offset', 类型: 'int', 说明: '偏移', 必填: false, 默认: 0, 可选值: [] },
  ],
};
const groups = {
  通用: [builtin('current_time')], 文件: [builtin('spaces'), builtin('read_file')], 任务: [builtin('start_task')],
  记忆: ['intentions', 'observations', 'skills', 'read_method', 'recall_memory'].map(builtin),
  学习: [builtin('learn_experience')], 花园: [plugin],
};
const api = {
  async get(url) {
    gets.push(url);
    if (url === '/tools') return { 总数: 10, 分组: groups };
    throw Error('不应自动请求 ' + url);
  },
  async tool(name, args) { calls.push([name, args]); return receipt; },
  async post(url, args) { calls.push([url, args]); },
};

let slots, cursor, tree;
const instances = new Map();
const react = {
  ...require('react'),
  useState(init) {
    const local = slots, i = cursor++;
    if (!(i in local)) local[i] = typeof init === 'function' ? init() : init;
    return [local[i], v => { local[i] = typeof v === 'function' ? v(local[i]) : v; }];
  },
  useRef(init) { return slots[cursor++] ||= { current: init }; },
  useMemo(fn) { return fn(); },
  useEffect(fn, deps) {
    const i = cursor++, old = slots[i];
    if (!old || deps.some((d, j) => d !== old.deps[j])) {
      const next = slots[i] = { deps };
      effects.push(() => { old?.cleanup?.(); next.cleanup = fn(); });
    }
  },
};
react.useLayoutEffect = react.useEffect;
const jsx = (type, props, key) => ({ type, props, key });
const cache = {};
function load(id) {
  if (id === 'react') return react;
  if (id === 'react/jsx-runtime') return { jsx, jsxs: jsx, Fragment: 'Fragment' };
  if (id === '../lib/api') return { api, errText: e => e.message };
  if (id.endsWith('.css') || id === './Observations' || id === './SpaceFrame') return {};
  if (cache[id]) return cache[id];
  const source = fs.readFileSync(path.join(__dirname, id + (id === '../lib/format' ? '.ts' : '.tsx')), 'utf8');
  const js = ts.transpileModule(source, { reportDiagnostics: true, compilerOptions: {
    target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX,
  } });
  assert.deepEqual(js.diagnostics, [], id);
  const out = cache[id] = {};
  new Function('exports', 'require', 'window', js.outputText)(out, load, browser);
  if (id === '../components/ui') out.useToast = () => (message, tone) => notices.push({ message, tone });
  return out;
}
const Tools = load('./Tools').default;
const clearable = { 参数: [{ 名字: 'content', 类型: 'string', 必填: true, 允许空串: true }] };
assert.deepEqual(JSON.parse(load('./ToolGuide').argumentTemplate(clearable)), {content: null});
function render(n, key = 'root') {
  if (Array.isArray(n)) return n.map((x, i) => render(x, key + '/' + (x?.key ?? i)));
  if (!n?.props || n.props.hidden) return n?.props ? null : n;
  if (typeof n.type === 'function') {
    key += ':' + n.type.name;
    if (!instances.has(key)) instances.set(key, []);
    slots = instances.get(key); cursor = 0;
    return render(n.type(n.props), key);
  }
  return { ...n, props: { ...n.props, children: render(n.props.children, key + '/c') } };
}
async function settle() {
  for (let n = 0; n < 6; n++) {
    tree = render(jsx(Tools, {}));
    effects.splice(0).forEach(effect => effect());
    await Promise.resolve();
  }
}
const nodes = n => Array.isArray(n) ? n.flatMap(nodes) : n?.props ? [n, ...nodes(n.props.children)] : [];
const text = n => Array.isArray(n) ? n.map(text).join('') : n?.props ? text(n.props.children) : String(n ?? '');
function field(label) {
  const entry = nodes(tree).find(n => n.props['aria-label'] === label);
  assert(entry, '找不到 ' + label);
  return entry.props;
}
async function edit(label, value) { field(label).onChange({ target: { value } }); await settle(); }
function button(title) {
  return nodes(tree).find(n => n.type === 'button' && (title instanceof RegExp ? title.test(text(n)) : text(n) === title));
}
async function click(title) {
  const entry = button(title);
  assert(entry && !entry.props.disabled, '不能点击 ' + title);
  await entry.props.onClick();
  await settle();
}

(async () => {
  await settle();
  assert.deepEqual(gets, ['/tools'], '浏览只取一次清单，不请求拟人化参数或试答');
  assert(!nodes(tree).some(n => n.props['aria-label'] === '工具参数 JSON'));
  assert.equal(nodes(tree).filter(n => n.props['aria-expanded'] !== undefined).length, 11);
  assert(!text(tree).includes('末尾说明'));
  for (const term of ['GARDEN_WEATHER', 'garden-box', '末尾说明', 'months', '地理分区', 'plateau']) {
    await edit('搜索工具', term);
    assert(button(/garden_weather/) && !button(/current_time/), term);
  }
  await edit('工具分组', '记忆');
  assert(!button(/garden_weather/));
  assert.match(text(tree), /没有符合/);
  await click('清除筛选');
  await click(/garden_weather/);
  for (const word of ['末尾说明', 'garden-box', '必填', '选填', '可选值', 'plateau', '危险', 'array', '地理分区']) {
    assert(text(tree).includes(word), word);
  }
  assert.match(text(tree), /默认[： ]*false/);
  assert.match(text(tree), /默认[： ]*0/);
  const preview = nodes(tree).find(n => n.type === 'pre');
  assert(preview, '查阅时就能看 JSON 模板，不用进执行区');
  assert.deepEqual(JSON.parse(text(preview)), { region: '', months: [] });
  await click(/garden_weather/);
  assert(!text(tree).includes('末尾说明'));
  await click(/current_time/);
  assert.match(text(tree), /无参数|无需参数/);
  assert.deepEqual(calls, []);
  await click(/garden_weather/);
  await click('填入执行区');
  assert.equal(field('工具名字').value, 'garden_weather');
  assert.deepEqual(JSON.parse(field('工具参数 JSON').value), { region: '', months: [] });
  assert.deepEqual(calls, [], '填入不应实际调用');
  const args = { region: 'coast', months: ['5'] };
  await edit('工具参数 JSON', JSON.stringify(args));
  await click('工具说明书');
  await click(/current_time/);
  await click('实际执行');
  assert.deepEqual(JSON.parse(field('工具参数 JSON').value), args, '查阅其他工具不能改执行草稿');
  await click('实际调用工具');
  assert.deepEqual(calls, [['garden_weather', args]]);
  assert.match(text(tree), /收到合成请求/);
  assert.equal(notices.at(-1).tone, 'ok');
  console.log('Tools: 全部分组、参数与插件检索、折叠、默认值、执行隔离、草稿与回执通过');

  for (const [id, targets] of [['Intentions', ['intentions', 'observations']], ['Skills', ['skills']], ['Spaces', ['spaces']]]) {
    const page = load('./' + id);
    slots = []; cursor = 0;
    // 只取机制页首屏的折叠入口，不启动详情编辑器的数据加载。
    const entry = (page.default || page.Intentions)({});
    effects.length = 0;
    for (const name of targets) {
      const links = nodes(entry).filter(n => n.type === 'details').flatMap(nodes);
      const link = links.find(n => n.props.href === '#tools?name=' + name);
      assert(link, id + ' 缺说明书入口 ' + name);
      browser.location.hash = link.props.href;
      browser.dispatchEvent(new Event('hashchange'));
      await settle();
      assert.equal(field('搜索工具').value, name);
      assert(text(tree).includes('说明：' + name));
    }
  }
  for (const [concept, name] of [['任务', 'start_task'], ['经验', 'learn_experience']]) {
    await click(concept);
    assert(text(tree).includes('说明：' + name));
  }
  const sourcePath = 'field notes/episode-7.md';
  browser.location.hash = '#tools?name=read_file&path=' + encodeURIComponent(sourcePath);
  browser.dispatchEvent(new Event('hashchange'));
  await settle();
  assert.equal(field('工具名字').value, 'read_file');
  assert.deepEqual(JSON.parse(field('工具参数 JSON').value), { path: sourcePath });
  assert.deepEqual(calls.at(-1), ['read_file', { path: sourcePath }], '关联出处跳转只调用已有只读工具');
  assert.match(text(tree), /收到合成请求/, '读取回执直接呈现在工作台');
  assert.deepEqual(gets, ['/tools']);
  assert.equal(calls.length, 2);
  console.log('ToolGuide: 意向、观察、技能、作品入口与任务、经验查阅联动通过，无额外请求');

  await click('实际执行');
  await edit('工具名字', 'current_time');
  for (const raw of ['false', 'null', '0', '1', 'true', '[]', '[{}]', '""', '"test"']) {
    await edit('工具参数 JSON', raw);
    await click('实际调用工具');
    assert.equal(calls.length, 2, raw + ' 不可当作空参数执行');
    assert.match(text(tree), /JSON 对象/);
    assert.equal(notices.at(-1).tone, 'bad');
  }
  await edit('工具参数 JSON', '{');
  await click('实际调用工具');
  assert.match(text(tree), /合法 JSON/);
  assert.equal(calls.length, 2);
  receipt = { ok: false, text: '合成业务冲突', payload: { revision: 3 } };
  await edit('工具参数 JSON', '');
  await click('实际调用工具');
  assert.deepEqual(calls.at(-1), ['current_time', {}], '未填写参数继续按空对象调用');
  assert.equal(calls.length, 3);
  assert.equal(notices.at(-1).tone, 'bad', 'HTTP 200 但 ok:false 不得提示成功');
  assert.match(text(tree), /失败|未确认/);
  const rawReceipt = nodes(tree).find(n => n.type === 'pre');
  assert.deepEqual(JSON.parse(text(rawReceipt)), receipt, '完整保留业务回执');
  console.log('Tools: 拒绝非对象、保留缺省参数、区分业务失败与请求成功');
})().catch(e => { console.error(e); process.exitCode = 1; });
