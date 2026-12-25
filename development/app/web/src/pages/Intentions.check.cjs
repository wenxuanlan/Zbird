/** node src/pages/Intentions.check.cjs — 真实 TSX + 合成接口，不连接服务。 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');

const instances = new Map(), effects = [], requests = [], writes = [];
let slots = [], cursor, tree, failList = false, failDetail = false, failSave = false, holdA, holdSave;
const react = {
  useState(initial) {
    const i = cursor++, local = slots;
    if (!(i in local)) local[i] = typeof initial === 'function' ? initial() : initial;
    return [local[i], v => { local[i] = typeof v === 'function' ? v(local[i]) : v; }];
  },
  useRef(initial) { return slots[cursor++] ||= { current: initial }; },
  useEffect(fn, deps) {
    const i = cursor++, last = slots[i];
    if (!last || deps.some((d, n) => d !== last.deps[n])) {
      const effect = slots[i] = { deps };
      effects.push(() => { last?.cleanup?.(); effect.cleanup = fn(); });
    }
  },
  createContext: () => ({}), Component: class {},
};
const at = '2028-09-10T13:14:15-04:00';
const originalTime = { condition_id: 'c1', kind: 'time', spec: { at, note: '原时区' }, next_due_ms: Date.parse(at) };
const a = { id: 'i-a', title: '春游', state: 'active', revision: 2, source: 'model', body: '看看花期', reason: '想踏青', next_thought: '', created_ms: 1, updated_ms: 2, links: [{ kind: 'task', ref: 'T-8' }], conditions: [originalTime] };
const b = { ...a, id: 'i-b', title: '画画', body: '试试水彩', revision: 1, links: [], conditions: [] };
const rows = { 'i-a': a, 'i-b': b };
const due = Date.parse('2032-05-03T04:32:00Z');
const event = { kind: 'event', condition_id: 'e1', spec: { key: '开花' }, next_due_ms: null };
const focus = { ...a, id: 'a+b', source: 'model:fixture-account', links: [{ kind: 'space', ref: '作品引用' }, { kind: 'source', ref: 'notes.md' }], conditions: [
  { ...originalTime, next_due_ms: null }, { ...originalTime, next_due_ms: due }, event,
] };
let recent = [focus];
const rule = { id: focus.id, revision: 2, condition_id: 'e1', observation_id: 'o+1', rule_revision: 4,
  state: 'active', source_ref: '观测.json', script_path: '树.json', script_version: 'v1',
  mode: 'fact', interval_ms: 3600000, initial: true, next_due_ms: due };
const run = { ...rule, run_id: 'r+1', status: 'unchanged', finished_ms: due };
let runs = [
  { ...run, run_id: 'old-rule', rule_revision: 3, status: 'failed', error: 'stale_source' },
  { ...run, run_id: 'old-idea', revision: 1, status: 'failed', error: 'other_failure' }, run,
];
let material = { value: '原样的值', diff: null };
const obsWrites = [];
let mismatch = false, failRules = false, failRulePost = false, currentRule = rule, wrongRule = false;
let trial = null, otherRules = [];
const api = {
  async get(url) {
    requests.push(url);
    const { pathname, searchParams } = new URL(url, 'http://test.invalid');
    if (pathname === '/overview') return { 今天: { msgs_in: 19, replies: 3 }, 最近: [{ text: '实际活动记录' }] };
    if (pathname === '/intentions/continuity') return { wake_enabled: true, total: 1, usage: null,
      items: [{ id: focus.id, title: '合成关注', state: 'active', has_conditions: true, report: null }] };
    if (['/memory/quality', '/embedding/status'].includes(pathname)) return {};
    if (pathname === '/observations') {
      if (failRules) throw Error('规则离线');
      return searchParams.get('id') === focus.id
        ? { items: [currentRule, ...otherRules].filter(Boolean), trial } : { items: [] };
    }
    if (pathname === '/observations/o%2B1') return { ...currentRule, id: wrongRule ? 'i-b' : currentRule.id, runs };
    if (pathname === '/observations/o%2B1/runs/r%2B1') {
      return { ...run, revision: mismatch ? 1 : 2, ...material };
    }
    if (pathname === '/intentions') {
      if (failList) throw Error('列表离线');
      if (searchParams.get('limit') === '3') return { items: recent, total: recent.length };
      assert.equal(searchParams.get('limit'), '20');
      const second = searchParams.get('cursor') === 'b & c';
      return { items: second ? [b] : Object.values(rows), total: 3, next_cursor: second ? null : 'b & c' };
    }
    assert.equal(searchParams.get('history'), 'true');
    const row = rows[decodeURIComponent(pathname.split('/').pop())];
    if (failDetail) throw Error('详情离线');
    if (row === a && holdA) await holdA;
    const previous = { ...a, revision: 1, source: 'first-source', body: '旧想法' };
    if (row === focus) return { ...row, history: [{ ...row, source: 'model:fixture-history', revision: 1 }, row] };
    return { ...row, history: row === a ? [previous, row] : [row] };
  },
  async post(url, data) {
    if (url === '/observations') {
      obsWrites.push(structuredClone(data));
      if (failRulePost) throw Error('观察版本冲突');
      currentRule = { ...currentRule, ...data.rule, rule_revision: data.expected_revision + 1 };
      return currentRule;
    }
    assert.equal(url, '/intentions');
    writes.push(structuredClone(data));
    if (holdSave) await holdSave;
    if (failSave) throw Error('意向版本冲突');
    const id = data.record.id || 'new';
    assert.equal(data.expected_revision, rows[id]?.revision || 0);
    const row = { ...(rows[id] || b), ...data.record, id, revision: data.expected_revision + 1, source: 'admin' };
    return rows[id] = row;
  },
};
const jsx = (type, props, key) => ({ type, props, key });
function load(name) {
  const ext = ['../lib/format', '../navigation'].includes(name) ? '.ts' : '.tsx';
  const code = ts.transpileModule(fs.readFileSync(path.join(__dirname, name + ext), 'utf8'), {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
    reportDiagnostics: true,
  });
  assert.deepEqual(code.diagnostics.map(d => d.messageText), [], name);
  const out = {};
  new Function('exports', 'require', code.outputText)(out, id => {
    if (id === 'react') return react;
    if (id === 'react/jsx-runtime') return { jsx, jsxs: jsx, Fragment: 'Fragment' };
    if (id === '../components/ui') return new Proxy({ useToast: () => () => {}, useLoad }, { get: (obj, key) => obj[key] || key });
    if (id === '../lib/format') return format;
    if (id.startsWith('../components/')) return { default: id };
    if (id.endsWith('.css')) return {};
    if (id === './Focus' || id === './Observations') return load(id.slice(2));
    if (id === '../lib/api') return { api, errText: e => e.message };
    if (id === './Intentions') return { Intentions };
    throw Error(id);
  });
  return out;
}
const { useLoad } = load('../components/ui'), format = load('../lib/format');
const { default: Overview } = load('Overview');
const { Intentions } = load('Intentions');
const { ActivityNotes } = load('ActivityNotes');
function nodes(n = tree) { return Array.isArray(n) ? n.flatMap(child => nodes(child ?? null)) : n && typeof n === 'object' ? [n, ...nodes(n.props?.children ?? null), ...nodes(n.props?.extra ?? null)] : []; }
function text(n) { return Array.isArray(n) ? n.map(text).join('') : n?.props ? text(n.props.children) : String(n ?? ''); }
let root = Overview, target;
function render() {
  const mounted = new Set();
  function visit(node, path) {
    if (Array.isArray(node)) return node.map((n, i) => visit(n, path + '/' + (n?.key ?? i)));
    if (!node?.props) return node;
    if (typeof node.type === 'function') {
      const key = path + ':' + node.type.name + ':' + (node.key ?? '');
      mounted.add(key);
      if (!instances.has(key)) instances.set(key, []);
      slots = instances.get(key); cursor = 0;
      return visit(node.type(node.props), key);
    }
    const p = node.props;
    return { ...node, props: { ...p, children: visit(p.children, path + '/c'), extra: visit(p.extra, path + '/x') } };
  }
  tree = visit(jsx(root, { target }), 'root');
  for (const [path, hooks] of instances) {
    if (mounted.has(path)) continue;
    hooks.forEach(h => h?.cleanup?.());
    instances.delete(path);
  }
}
async function settle() {
  for (let i = 0; i < 8; ++i) { render(); effects.splice(0).forEach(fn => fn()); await Promise.resolve(); }
}
async function resume() {
  // Activity 断开并重连副作用，不丢组件 state/ref。
  for (const hooks of instances.values()) hooks.forEach((hook, i) => {
    if (hook?.deps) { hook.cleanup?.(); delete hooks[i]; }
  });
  await settle();
}
function button(name) {
  const btn = nodes().find(n => ['Btn', 'button'].includes(n.type) && (name instanceof RegExp ? name.test(text(n)) : name === text(n)));
  assert(btn, '找不到按钮 ' + name);
  return btn.props;
}
async function click(name) { const btn = button(name); assert(!btn.disabled, name + ' 不应禁用'); btn.onClick(); await settle(); }
function field(label, index = 0) {
  const el = nodes().filter(n => n.props?.label === label)[index];
  assert(el, '找不到字段 ' + label);
  return el.props;
}
function edit(label, value, index) { field(label, index).onChange(value); render(); }
function commitment(checked) {
  const box = nodes().find(n => n.type === 'input' && n.props['aria-label'] === '记录已接约定');
  assert(box, '应能明确勾选已有约定');
  if (checked === undefined) return box.props.checked;
  box.props.onChange({ target: { checked } });
  render();
}
function shows(re) { assert.match(JSON.stringify(tree), re); }

(async () => {
  await settle();
  assert(requests.includes('/intentions?state=active&limit=3'), '近况应只取最近三条进行中的意向');
  shows(/她在关心什么/); shows(/春游/); shows(/看看花期/); shows(/作品引用/);
  assert.match(text(tree), /收到 19 条消息，回应 3 句/); shows(/实际活动记录/);
  assert.doesNotMatch(text(tree), /没跑|探测：上次未通过|手头还有 —|表情 —|占位名.*— 个/, '缺字段不能视为停机、探测失败或拼出缺数字的句子');
  assert(text(tree).includes(new Date(due).toLocaleString('zh-CN', { hour12: false })));
  assert(!text(tree).includes('2028'), '已消费的时间不能回退到 spec.at');
  assert(nodes().some(n => n.props.href === '#intentions?id=a%2Bb'));
  const link = nodes().find(n => n.type === 'a' && text(n) === '合成关注');
  assert.equal(link?.props.href, '#intentions?id=a%2Bb');
  const route = load('../navigation').routeFromHash(link.props.href);
  assert.deepEqual(route, { page: 'intentions', target: 'a+b' });
  const work = '#spaces?id=' + encodeURIComponent('作品引用');
  assert(nodes().some(n => n.type === 'a' && n.props.href === work), '近况应可直达作品空间');
  assert(!requests.some(url => url.startsWith('/observations/')), '未展开时不读取作业与材料');
  await click('近期观察');
  assert(requests.includes('/observations?id=a%2Bb'));
  assert.doesNotMatch(text(tree), /工作区文件|文件时效|网页清单|来源与时效/, '近况不展开取数说明和手册提示');
  await click(/查看记录/);
  assert.equal(nodes().filter(n => n.type === 'Btn' && text(n) === '查看材料').length, 1, '近况只显示意向和规则两版均吻合的记录');
  assert(!requests.some(url => url.includes('/runs/')));
  mismatch = true;
  await click('查看材料'); shows(/不符/);
  assert(!text(tree).includes('原样的值'));
  mismatch = false; await click('重试读取材料');
  assert(requests.includes('/observations/o%2B1/runs/r%2B1'));
  shows(/未变化/); shows(/原样的值/);
  wrongRule = true; await click('刷新近况');
  shows(/观察已换版/);
  assert(!text(tree).includes('原样的值'), '刷新后不再保留换版前的证据');
  wrongRule = false;
  failList = true; await click('刷新近况'); shows(/列表离线/);
  failList = false; recent = []; await click('刷新近况'); shows(/没有进行中/);
  console.log('Focus: 活动记录、自约时间、原文链接、观察两版核对、按需材料与失败空态通过');

  root = Intentions;
  for (const kind of ['self', 'surf']) {
    slots = [];
    cursor = 0;
    const view = nodes(ActivityNotes({ kind }));
    assert(!view.some(n => n.type === Intentions), '独立页以外不挂第二个编辑器');
    const links = view.filter(n => n.type === 'a').map(n => n.props.href);
    assert.equal(links.includes('#intentions'), kind === 'self');
    assert.equal(links.includes('#intentions?id=new'), kind === 'self');
    effects.length = 0;
  }
  failList = true;
  await settle(); shows(/列表离线/);
  failList = false;
  await click('刷新列表'); await click('下一页');
  assert.equal(new URL(requests.at(-1), 'http://test.invalid').searchParams.get('cursor'), 'b & c');
  assert(button('下一页').disabled);
  await click('上一页');
  edit('按状态筛选', 'paused'); await settle();
  assert.match(requests.at(-1), /state=paused/);
  edit('按状态筛选', ''); await settle();

  let release;
  holdA = new Promise(resolve => { release = resolve; });
  await click(/春游/); await click(/画画/);
  release(); await settle(); holdA = null;
  assert.equal(field('正文').value, '试试水彩', '慢响应不得覆盖新选择');
  failDetail = true; await click(/春游/); shows(/详情离线/);
  failDetail = false; await click(/春游/);
  shows(/旧想法/); shows(/first-source/); shows(/原时区|2028-09-10T13:14:15-04:00/);
  assert.equal(writes.length, 0);
  edit('标题', '花期'); failSave = true;
  await click('保存意向'); shows(/意向版本冲突/);
  assert.equal(field('标题').value, '花期');
  assert(button(/画画/).disabled);
  assert.deepEqual(writes.at(-1), { expected_revision: 2, record: { id: a.id, title: '花期' } });
  failSave = false; await click('放弃修改并重读');
  assert.equal(field('标题').value, '春游');
  edit('意向状态', 'paused');
  holdSave = new Promise(resolve => { release = resolve; });
  const save = button('保存意向').onClick;
  save(); save(); await settle();
  assert.equal(writes.length, 2, '重复提交必须合并');
  assert(button('新增意向').disabled);
  release(); await settle(); holdSave = null;
  assert.equal(rows[a.id].state, 'paused');
  edit('意向状态', 'closed'); await click('保存意向');
  assert.deepEqual(writes.at(-1), { expected_revision: 3, record: { id: a.id, state: 'closed' } });
  edit('意向状态', 'active');
  await click('添加条件'); edit('条件类型', 'person', 1); edit('人物 UID', '42');
  await click('保存意向');
  assert.equal(rows[a.id].state, 'active');
  assert.deepEqual(rows[a.id].conditions[0], originalTime);
  assert.equal(rows[a.id].conditions[1].spec.uid, '42');
  assert.equal(rows[a.id].conditions[1].condition_id, undefined);
  edit('本地时间', '2029-10-11T13:45');
  await click('移除关联'); await click('保存意向');
  const time = rows[a.id].conditions[0];
  assert.equal(time.condition_id, 'c1');
  assert.equal(time.spec.note, '原时区');
  assert.equal(time.next_due_ms, new Date('2029-10-11T13:45').getTime());
  assert.equal(Date.parse(time.spec.at), time.next_due_ms);
  assert.match(time.spec.at, /[+-]\d\d:\d\d$/);
  assert.deepEqual(rows[a.id].links, []);

  await click('新增意向');
  assert(button('保存意向').disabled);
  edit('正文', '无期限的点子'); await click('保存意向');
  assert.equal(writes.at(-1).expected_revision, 0);
  assert.equal(writes.at(-1).record.id, undefined);
  assert(!('commitment' in writes.at(-1).record), '普通想法不应多交约定字段');
  assert.equal(rows.new.body, '无期限的点子');
  assert.deepEqual(rows.new.conditions, []);
  await click('添加关联'); edit('关联类型', 'task'); edit('关联编号或出处', 'T-7');
  await click('添加条件'); edit('条件类型', 'absence');
  edit('事件标识', 'test-event'); edit('本地时间', '2029-10-11T11:24');
  await click('保存意向');
  assert.deepEqual(rows.new.links, [{ kind: 'task', ref: 'T-7' }]);
  assert.equal(rows.new.conditions[0].spec.key, 'test-event');
  await click('移除条件'); await click('保存意向');
  assert.deepEqual(rows.new.conditions, []);
  await click('添加条件'); edit('条件类型', 'context'); edit('话题或线索', '水彩');
  await click('添加条件'); edit('条件类型', 'event', 1); edit('事件标识', 'new-frame');
  await click('保存意向');
  assert.deepEqual(rows.new.conditions.map(c => c.spec), [{ query: '水彩' }, { key: 'new-frame' }]);
  const count = writes.length;
  await click('新增意向');
  edit('正文', '保留这一条'); await click('添加条件'); await click('保存意向');
  shows(/请填写约定的本地时间/);
  assert.equal(writes.length, count, '不应提交空条件');
  await click('放弃新增');
  assert(!nodes().some(n => n.type === 'Err'), '放弃新增后不能残留错误');
  assert(writes.every(({ record }) => !('source' in record) && !('history' in record)));
  console.log('Intentions: 编辑、历史、翻页、加载失败、读写竞争及状态修订通过');

  rows[focus.id] = focus;
  target = route.target; await settle();
  assert(requests.includes('/intentions/a%2Bb?history=true'));
  assert.equal(field('正文').value, focus.body);
  assert(nodes().some(n => n.props.className === 'idea-layout' && n.props['data-detail'] === true));
  assert.doesNotMatch(text(tree), /fixture-account|fixture-history/, '详情和历史均不展示模型账号');
  assert.match(text(nodes().find(n => n.type === 'legend')), /竹鸟/);
  assert.match(text(tree), /历史版本.*第 1 版 · 竹鸟/);
  assert(nodes().some(n => n.type === 'a' && n.props.href === work), '意向编辑器应可直达作品空间');
  assert(nodes().some(n => n.type === 'a' && n.props.href === '#tools?name=read_file&path=notes.md'),
    '意向档案的文件来源应能直达手动核对原文的入口');
  edit('正文', '手头的草稿');
  await click('返回列表'); await click('继续编辑');
  target = b.id; await settle();
  assert.equal(field('正文').value, '手头的草稿');
  await click('继续当前编辑');
  target = undefined; await resume();
  assert.equal(field('正文').value, '手头的草稿');
  assert(button('保存意向').disabled === false);
  rows[focus.id] = { ...focus, revision: 3 };
  await resume(); shows(/版本已变化/);
  assert.equal(field('正文').value, '手头的草稿');
  target = 'new'; await settle(); await click('放弃草稿并打开');
  assert.equal(field('正文').value, '');
  target = a.id; await settle();
  edit('周期（毫秒）', '0'); await click('保存意向'); shows(/正整数/);
  edit('周期（毫秒）', '7200000'); await click('保存意向');
  assert.equal(rows[a.id].conditions[0].spec.interval_ms, 7200000);
  assert.equal(rows[a.id].conditions[0].next_due_ms, time.next_due_ms);
  edit('周期（毫秒）', ''); await click('保存意向');
  assert.deepEqual(rows[a.id].conditions[0], time);
  rows['bad-id'] = b;
  target = 'bad-id'; await settle(); shows(/编号或版本不符/);
  assert(!nodes().some(n => n.props.label === '正文'));
  console.log('Intentions: 回忆页实链、目标转入、丢弃确认、窄窗返回、切页版本核对与周期增删通过');

  rows[focus.id] = focus;
  target = focus.id; await settle();
  shows(/编号或版本不符/); // 清单仍为第 3 版，不能接受第 2 版旧响应。
  await click('刷新列表'); await click('重试读取意向');
  assert.equal(field('正文').value, focus.body);
  const written = writes.length;
  await click('查看记录');
  assert.equal(nodes().filter(n => n.type === 'span' && text(n).includes('历史 · 规则')).length, 2);
  assert.match(text(tree), /文件已过期.*stale_source/);
  assert.match(text(tree), /other_failure/, '未知故障保留原错误码');
  wrongRule = true; await click('刷新观察'); shows(/观察已换版/);
  wrongRule = false; await click('重试读取记录'); shows(/未变化/);
  await click('编辑观察');
  assert(button('保存观察').disabled, '只打开观察不能产生新版本');
  edit('正文', '意向独立草稿'); edit('观察状态', 'paused');
  assert(button('保存意向').disabled, '不能换掉观察草稿的绑定版本');
  failRules = true; await resume(); shows(/规则离线/);
  assert.equal(field('观察状态').value, 'paused');
  failRules = false; await click('重试读取观察');
  failRulePost = true; await click('保存观察'); shows(/观察版本冲突/);
  const pinned = { observation_id: 'o+1', id: 'a+b', revision: 2, condition_id: 'e1' };
  assert.deepEqual(obsWrites.at(-1), { expected_revision: 4, rule: { ...pinned, state: 'paused' } });
  assert.equal(field('观察状态').value, 'paused');
  assert.equal(field('正文').value, '意向独立草稿');
  target = b.id; await settle();
  await click('继续当前编辑');
  assert.equal(field('观察状态').value, 'paused');
  await click('放弃观察修改并重读');
  failRulePost = false; await click('编辑观察');
  edit('观察模式', 'semantic'); edit('首次通知', 'no'); edit('检查间隔（毫秒）', '60000');
  const submit = button('保存观察').onClick;
  submit(); submit(); await settle();
  assert.equal(obsWrites.length, 2, '观察双击只能保存一次');
  assert.deepEqual(obsWrites.at(-1), { expected_revision: 4,
    rule: { ...pinned, mode: 'semantic', initial: false, interval_ms: 60000 } });
  assert.equal(field('正文').value, '意向独立草稿');
  currentRule = { ...rule, revision: 1, rule_revision: 6 };
  await click('刷新观察'); shows(/未绑定当前意向/);
  await click('重新绑定');
  assert.equal(field('绑定事件').value, '', '同名条件也不能让旧观察自行换版');
  assert(button('保存观察').disabled);
  edit('绑定事件', 'e1'); await click('保存观察');
  assert.deepEqual(obsWrites.at(-1), { expected_revision: 6, rule: {
    observation_id: 'o+1', id: 'a+b', revision: 2, condition_id: 'e1',
  } });
  await click('新增观察');
  edit('绑定事件', 'e1'); edit('观察来源', '花期资料.json');
  edit('取数方式', 'skill'); edit('技能编号', 's1'); edit('技能版本', '3');
  edit('检查间隔（毫秒）', '45000'); edit('首次通知', 'yes');
  await click('保存观察');
  assert.deepEqual(obsWrites.at(-1), { expected_revision: 0, rule: {
    id: 'a+b', revision: 2, condition_id: 'e1', source_ref: '花期资料.json', mode: 'fact', state: 'active',
    initial: true, skill_id: 's1', skill_revision: 3, interval_ms: 45000,
  } });
  await click('编辑观察');
  edit('取数方式', 'script'); edit('脚本路径', '新脚本.json');
  edit('下次检查时间', '2029-03-03T11:20'); await click('保存观察');
  assert.deepEqual(obsWrites.at(-1), { expected_revision: 1, rule: {
    ...pinned, script_path: '新脚本.json', next_due_ms: new Date('2029-03-03T11:20').getTime(),
  } });
  assert.equal(field('正文').value, '意向独立草稿');
  assert.equal(writes.length, written, '观察保存不能偷偷保存意向草稿');
  console.log('Observations: 新增、独立草稿、读取失败与冲突、只提交变更、旧版重绑、技能及脚本切换通过');

  const start = requests.length;
  currentRule = { ...rule, max_age_ms: null, last_run_status: 'unchanged', last_run_ms: due };
  await click('刷新观察');
  assert.match(text(tree), /工作区文件.*未校验文件时效，未变化不代表已刷新/);
  assert.match(text(tree), /间隔 1 小时/);
  assert.match(text(tree), /规范方法.*attention.*网页清单.*来源与时效/);
  currentRule = { ...rule, interval_ms: 45000, max_age_ms: 930001,
    last_run_status: 'failed', last_run_ms: due, last_error: 'stale_source' };
  await click('刷新观察');
  assert.match(text(tree), /最近错误.*文件已过期.*stale_source/);
  assert.match(text(tree), /工作区文件.*文件时效.*15 分钟 30 秒 1 毫秒/, '时效上限不能取整丢掉余数');
  assert.match(text(tree), /间隔 45 秒/);
  assert.doesNotMatch(text(tree), /未校验文件时效/);
  currentRule = { ...rule, source_ref: 'https://test.invalid/list', max_age_ms: null, interval_ms: 500,
    last_run_status: 'failed', last_run_ms: due, last_error: 'source_denied' };
  await click('刷新观察');
  assert.match(text(tree), /最近错误.*确认完整 HTTPS 来源.*source_denied/);
  assert.match(text(tree), /HTTPS · 每次直接取数/);
  assert.match(text(tree), /间隔 500 毫秒/);
  assert.doesNotMatch(text(tree), /工作区文件|文件时效/);
  assert.deepEqual(requests.slice(start), Array(3).fill('/observations?id=a%2Bb'), '来源、时效和手册提示只使用规则清单');

  currentRule = null;
  trial = { id: focus.id, revision: 2, status: 'failed', updated_ms: due,
    diagnostic: { step: 3, op: 'between', expected: '文本', actual: '列表', reason: '输入类型不符' } };
  await click('刷新观察');
  assert.match(text(tree), /尚未登记/);
  assert.match(text(tree), /试跑失败.*第 3 步.*between.*期望文本.*实际列表.*输入类型不符/);
  trial = { id: focus.id, revision: 2, status: 'ok', updated_ms: due };
  await click('刷新观察');
  assert.match(text(tree), /试跑通过/);
  assert.match(text(tree), /尚未登记/);
  assert.doesNotMatch(text(tree), /待基线|试跑失败/);
  trial = { ...trial, revision: 1 };
  currentRule = { ...rule, last_success_ms: null, last_run_status: null };
  await click('刷新观察');
  assert.match(text(tree), /待基线/);
  assert.doesNotMatch(text(tree), /试跑通过|尚未登记/);
  currentRule = { ...currentRule, state: 'paused' };
  await click('刷新观察');
  assert.match(text(tree), /已暂停/);
  assert.doesNotMatch(text(tree), /待基线|预定检查/);
  currentRule = { ...rule, last_success_ms: null, last_run_status: 'failed', last_run_ms: due, last_error: 'timeout',
    last_event_status: 'pending', last_event_kind: 'failed', last_event_ms: due };
  await click('刷新观察');
  assert.match(text(tree), /最近运行.*失败/);
  assert.match(text(tree), /最近错误.*超时.*timeout/);
  assert.doesNotMatch(text(tree), /有变化/);
  currentRule = { ...rule, last_success_ms: due, last_run_status: 'unchanged', last_run_ms: due,
    last_event_status: 'seen', last_event_kind: 'changed', last_event_ms: due - 1000 };
  await click('刷新观察');
  assert.match(text(tree), /最近运行.*未变化/);
  assert.match(text(tree), /变化线索.*已看过/);
  currentRule = { ...currentRule, last_run_status: 'changed', last_event_status: 'pending' };
  await click('刷新观察');
  assert.match(text(tree), /最近运行.*有变化/);
  assert.match(text(tree), /变化线索.*待看/);
  assert.doesNotMatch(text(tree), /已看过/);
  await click('放弃修改并重读');
  const secondEvent = { ...event, condition_id: 'e2', spec: { key: '结果' } };
  rows[focus.id] = { ...focus, conditions: [...focus.conditions, secondEvent] };
  otherRules = [{ ...rule, observation_id: 'o+2' }, { ...rule, observation_id: 'o+3', condition_id: 'e2', revision: 1 }];
  target = focus.id; await resume();
  assert.match(text(tree), /部分事件未绑定：结果 尚未登记/);
  assert(!requests.slice(start).some(url => url.startsWith('/observations/')), '刷新摘要不应逐条读记录或正文');
  console.log('Observations: 按版显示最近试跑；区分未登记、部分绑定、待基线、暂停、失败及线索回执，无逐条取数');

  otherRules = [];
  currentRule = { ...rule, last_run_status: null, last_run_ms: null, previous_run_status: 'failed',
    previous_run_ms: due - 10000, last_success_ms: null, last_error: 'http_403' };
  await click('刷新观察');
  assert.match(text(tree), /上一版.*失败/);
  assert(text(tree).includes(format.ts(due - 10000)));
  assert.match(text(tree), /拒绝访问.*http_403/);
  assert.doesNotMatch(text(tree), /最近运行|最近成功/);
  currentRule = { ...currentRule, last_run_status: 'failed', last_run_ms: due, last_error: 'http_429' };
  await click('刷新观察');
  assert.match(text(tree), /请求过于频繁.*http_429/);
  assert.doesNotMatch(text(tree), /上一版/);
  currentRule = { ...rule, last_success_ms: null, last_error: 'timeout', failure_count: 2,
    last_run_status: 'failed', last_run_ms: due - 9000, last_event_status: 'seen',
    last_event_kind: 'failed', last_event_ms: due - 10000 };
  rows[focus.id] = { ...focus, state: 'paused' };
  await click('重读此条');
  assert.match(text(tree), /意向已暂停/);
  assert.doesNotMatch(text(tree), /规则已启用|待基线|预定检查|预定重试/);
  assert.match(text(tree), /最近错误.*超时/);
  rows[focus.id] = focus;
  await click('重读此条');
  assert.match(text(tree), /待基线/);
  assert.match(text(tree), /连续失败 2 次/);
  assert(text(tree).includes('预定重试 ' + new Date(due).toLocaleString('zh-CN', { hour12: false })));
  assert.match(text(tree), /故障线索.*已看过.*不代表已交付/);
  currentRule = { ...rule, last_run_status: 'unchanged', last_run_ms: due, last_success_ms: due,
    last_event_kind: 'restored', last_event_status: 'pending', last_event_ms: due };
  await click('刷新观察');
  assert.match(text(tree), /最近运行.*未变化.*恢复线索.*待看/);
  assert.doesNotMatch(text(tree), /预定重试|待基线/);
  for (const [status, clue] of [['baseline', '基线线索'], ['unchanged', '未变化线索']]) {
    currentRule = { ...currentRule, last_run_status: status, last_event_kind: status };
    await click('刷新观察');
    assert(text(tree).includes(clue), '按次反馈时不能把首检、无变化当成上新或恢复');
    assert.doesNotMatch(text(tree), /恢复线索|有变化线索/);
  }
  await click('编辑观察');
  assert.equal(field('常用间隔').value, '3600000');
  edit('常用间隔', '86400000');
  assert.equal(field('检查间隔（毫秒）').value, '86400000');
  await click('保存观察');
  assert.deepEqual(obsWrites.at(-1), { expected_revision: 4, rule: { ...pinned, interval_ms: 86400000 } });
  await click('编辑观察'); edit('常用间隔', '3600000');
  assert.equal(field('检查间隔（毫秒）').value, '3600000');
  edit('检查间隔（毫秒）', '123456');
  assert.equal(field('常用间隔').value, '');
  await click('放弃观察修改并重读');
  console.log('Observations: 暂停、最近故障与重试、恢复线索、已见非交付、小时/天预设通过');

  rows.note = { ...a, id: 'note', body: '每天看看花期' };
  target = 'note'; await settle();
  assert.equal(commitment(), false, '正文提到每天、关联委托均不能自动认领');
  assert(nodes().some(n => n.props.href === '#tasks' && /查看任务/.test(text(n))));
  commitment(true);
  assert.equal(field('反馈目的地').value, '');
  commitment(false);
  assert(button('保存意向').disabled, '旧版取消未保存勾选不能产生更改');
  commitment(true);
  await click('保存意向');
  assert.deepEqual(writes.at(-1).record, { id: 'note', commitment: { to: '', report: 'changes' } });
  edit('反馈节奏', 'each');
  const before = writes.length;
  for (const bad of ['private:0', 'group:01', 'private:１２', 'group:7x', 'local:other', '123', ' group:1', 'private:9007199254740992']) {
    edit('反馈目的地', bad); await click('保存意向');
    assert.equal(writes.length, before, '不可提交不规范地址 ' + bad);
    shows(/请.*目的地/);
  }
  for (const to of ['private:42', 'group:65', 'local:desktop']) {
    edit('反馈目的地', to); await click('保存意向');
    assert.deepEqual(writes.at(-1).record, { id: 'note', commitment: { to, report: 'each' } });
  }
  await click('重读此条');
  assert.equal(commitment(), true);
  assert.equal(field('反馈目的地').value, 'local:desktop');
  edit('正文', '写写花期'); await click('保存意向');
  assert.deepEqual(writes.at(-1).record, { id: 'note', body: '写写花期' });
  commitment(false); await click('保存意向');
  assert.deepEqual(writes.at(-1).record, { id: 'note', commitment: null });
  assert.match(text(tree), /历史版本.*每次检查.*local:desktop/);
  assert.equal(commitment(), false);
  console.log('Intentions: 普通想法、明确记录约定、目的地、只改正文、解除与历史通过');

  target = b.id; await settle();
  await click('添加条件');
  const days = field('日历重复').options.map(p => p.value);
  for (const value of ['daily', 'weekly', 'monthly', 'month_end']) assert(days.includes(value));
  const countBeforeTime = writes.length;
  edit('日历重复', 'daily'); await click('保存意向');
  assert.equal(writes.length, countBeforeTime, '日历重复不能没有时间锚点');
  edit('本地时间', '2028-02-28T09:00');
  edit('日历重复', 'month_end'); await click('保存意向');
  assert.equal(writes.length, countBeforeTime, '闰年 2 月 28 日不是月末');
  shows(/首次.*月末/);
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  edit('本地时间', '2028-02-29T09:00');
  await click('保存意向');
  const anchor = rows[b.id].conditions[0];
  assert.equal(anchor.spec.repeat, 'month_end');
  assert.equal(anchor.spec.zone, zone);
  assert.match(anchor.spec.at, /^2028-02-29T09:00[+-]\d\d:\d\d$/);
  assert.equal(Date.parse(anchor.spec.at), new Date(2028, 1, 29, 9).getTime());
  assert.equal(anchor.next_due_ms, Date.parse(anchor.spec.at));
  edit('日历重复', '');
  edit('周期（毫秒）', '7200000'); await click('保存意向');
  assert.deepEqual(rows[b.id].conditions[0].spec, { at: anchor.spec.at, interval_ms: 7200000 });
  for (const repeat of ['monthly', 'weekly', 'daily']) {
    edit('日历重复', repeat); await click('保存意向');
    assert.deepEqual(rows[b.id].conditions[0].spec, { at: anchor.spec.at, repeat, zone });
  }
  rows[b.id].conditions = [{ ...rows[b.id].conditions[0], next_due_ms: due }];
  await click('重读此条');
  assert.equal(field('日历重复').value, 'daily');
  assert.equal(field('本地时间').value, '2028-02-29T09:00');
  edit('标题', '日历'); await click('保存意向');
  assert.deepEqual(writes.at(-1).record, { id: b.id, title: '日历' });
  assert.match(text(tree), /历史版本.*每天/);
  edit('条件类型', 'absence');
  assert(!nodes().some(n => n.props.label === '日历重复'), '缺席条件只支持原固定周期');
  edit('本地时间', '2030-01-01T12:00'); edit('事件标识', 'test'); edit('周期（毫秒）', '1234');
  await click('保存意向');
  const absent = rows[b.id].conditions[0];
  assert.equal(absent.spec.interval_ms, 1234);
  assert(!('repeat' in absent.spec) && !('zone' in absent.spec));
  if (zone === 'America/New_York') {
    edit('条件类型', 'time'); edit('日历重复', 'daily');
    const sent = writes.length;
    edit('本地时间', '2028-03-12T02:30'); await click('保存意向');
    assert.equal(writes.length, sent, '夏令时跳过的墙钟时间不能被悄悄改成其他时间');
    edit('本地时间', '2028-03-12T09:00'); await click('保存意向');
    assert.equal(rows[b.id].conditions[0].spec.at, '2028-03-12T09:00-04:00');
  }
  console.log('Intentions: 四种日历周期、本地锚点、月末、固定间隔互斥和进度保留通过');

  rows[focus.id] = { ...focus, commitment: { to: '', report: 'each' } };
  currentRule = { ...rule, mode: 'semantic', initial: false, last_run_status: 'changed', last_run_ms: due,
    last_event_kind: 'restored', last_event_status: 'seen', last_event_ms: due };
  runs = [
    { ...run, status: 'changed', recovered: true, report_status: 'confirmed' },
    { ...run, run_id: 'uncertain', recovered: false, report_status: 'unknown' },
    { ...run, run_id: 'not-sent', status: 'failed', report_status: 'not_sent' },
    { ...run, run_id: 'partial', status: 'initial', report_status: 'partial' },
    { ...run, run_id: 'none', status: 'baseline', report_status: null },
    { ...run, run_id: 'legacy' },
  ];
  target = focus.id; await settle();
  assert.match(text(tree), /恢复线索.*已看过线索，不代表已交付/);
  const beforeRecords = requests.length;
  await click('查看记录');
  assert.deepEqual(requests.slice(beforeRecords), ['/observations/o%2B1'], '看回执不用逐条加载材料');
  const lines = nodes().filter(n => n.props.className === 'focus-row' && text(n).includes('查看材料')).map(text);
  assert.equal(lines.length, 6);
  assert.match(lines[0], /有变化.*来源已恢复.*发送已确认/);
  assert.match(lines[1], /未变化.*发送未确认/);
  assert.match(lines[2], /失败.*未发送/);
  assert.match(lines[3], /首次结果.*不算新增.*部分发送/);
  assert.match(lines[4], /建立基线.*不算新增.*无发送回执/);
  assert.doesNotMatch(lines[5], /未发送|已确认|已读/);
  assert(lines.slice(1).every(line => !line.includes('来源已恢复')));
  assert.match(text(tree), /发送回执不代表对方已读/);
  await click('收起记录');
  await click('编辑观察');
  assert.doesNotMatch(JSON.stringify(tree), /只建基线|改变才提示/, '按次反馈含首检和无变化');
  assert.match(text(tree), /每次检查.*线索.*首次.*不算新增/);
  assert(button('保存观察').disabled, '按次反馈不能自动改变旧规则的 initial');
  await click('放弃观察修改并重读');
  console.log('Observations: 逐次回执、来源恢复、旧记录、首检与按次反馈通过');

  const rawLink = 'https://test.invalid/sample.png';
  const added = ['紫藤', { title: '山茶', image: rawLink }, '<img src="' + rawLink + '">',
    '长'.repeat(12000), ...Array.from({ length: 80 }, (_, i) => '花期 ' + i)];
  material = { status: 'changed', value: added, diff: { added, removed_count: 3 } };
  await click('查看记录');
  const beforeMaterials = requests.length;
  await click('查看材料');
  const evidence = () => nodes().find(n => n.props.className === 'obs-evidence');
  const additions = () => nodes(evidence()).find(n => n.props['aria-label'] === '新增清单');
  assert.match(text(evidence()).slice(0, 120), /新增 84 项.*移除 3 项/, '先看当次差异，而非整份材料');
  const entries = nodes(additions()).filter(n => n.type === 'li').map(text);
  assert.equal(entries[0], '紫藤');
  assert.equal(entries[1], '山茶');
  assert.equal(entries[2], added[2], '外部内容作为文本原样展示');
  assert(entries.length <= 10 && entries[3].length < 200 && entries[3].endsWith('…'));
  assert.match(text(evidence()), /仅列出前/);
  const raw = nodes(evidence()).find(n => n.type === 'details' && text(n).startsWith('原始差异'));
  assert(raw && !raw.props.open, '原始差异默认折叠');
  assert.deepEqual(JSON.parse(text(nodes(raw).find(n => n.type === 'pre'))), material.diff, '预览裁剪不影响原始差异');
  assert(!nodes(evidence()).some(n => n.props.href || n.props.src || n.props.dangerouslySetInnerHTML));
  assert.deepEqual(requests.slice(beforeMaterials), ['/observations/o%2B1/runs/r%2B1']);
  await click('收起材料');
  material = { status: 'changed', value: ['保留'], diff: { added: [], removed_count: 2 } };
  await click('查看材料');
  assert.match(text(evidence()), /新增 0 项.*移除 2 项/);
  assert(!additions(), '只有移除时不显示空清单');
  for (const diff of [{ before: '旧值', after: '新值' }, { added: ['错型'], removed_count: '未知' }]) {
    await click('收起材料');
    material = { status: 'changed', value: '新值', diff };
    await click('查看材料');
    assert(!additions(), '事实差异或非标准结构不推断增删数量');
    assert(nodes(evidence()).some(n => n.type === 'pre' && text(n) === JSON.stringify(diff, null, 2)));
  }
  console.log('Observations: 紧凑新增清单、移除数、原始差异、超长材料和纯文本安全展示通过');

  const localDaily = { condition_id: 'clock', kind: 'time', next_due_ms: due,
    spec: { at: '2028-02-29T08:00:00+08:00', repeat: 'daily', zone: 'local' } };
  const title = '每日记忆整理';
  rows.ordinary = { ...b, id: 'ordinary', title };
  rows['internal+one'] = { ...b, id: 'internal+one', title, routine: 'memory', source: 'builtin:calendar', conditions: [localDaily] };
  rows.two = { ...b, id: 'two', title: '花开时看看', routine: 'associations', conditions: [localDaily], state: 'paused' };
  target = 'ordinary'; await settle();
  assert.equal(commitment(), false, '同名普通意向不自动成为整理事务');
  assert(!button('添加条件').disabled);
  await click('刷新列表');
  const list = nodes().filter(n => n.type === 'button' && text(n).includes(title));
  assert.equal(list.filter(n => text(n).includes('内置')).length, 1, '列表按 routine 而非标题区分');
  const firstRoutineRequest = requests.length;
  target = load('../navigation').routeFromHash('#intentions?id=internal%2Bone').target; await settle();
  assert.equal(field('标题').value, title);
  assert.match(text(nodes().find(n => n.type === 'legend')), /内置日历/);
  assert.match(text(tree), /内置.*记忆整理.*署理.*每日学习/);
  assert.match(text(tree), /本机时区/);
  assert.doesNotMatch(text(tree), /按 local |记录已接约定|想起的条件（可选）/);
  assert(nodes().some(n => n.props.href === '#corpus'), '能从意向页查看整理记录');
  assert(nodes().some(n => n.props.href === '#settings?section=models'), '能找到默认调度设置');
  assert(!nodes().some(n => ['条件类型', '周期（毫秒）', '反馈目的地'].includes(n.props.label)));
  assert(!nodes().some(n => ['添加条件', '移除条件', '新增观察'].includes(text(n))));
  assert.deepEqual(field('日历重复').options.map(o => o.value), ['daily', 'weekly', 'monthly', 'month_end']);
  assert.equal(field('日历重复').value, 'daily');
  edit('标题', '整理旅途见闻'); edit('意向状态', 'paused'); await click('保存意向');
  assert.deepEqual(writes.at(-1), { expected_revision: 1, record: { id: target, title: '整理旅途见闻', state: 'paused' } });
  assert.deepEqual(rows[target].conditions[0], localDaily, '改名和暂停不应改写 local 时区或进度');
  assert.match(text(tree), /历史版本.*每天.*本机时区/);
  assert.match(text(tree), /原定时间/);
  assert(!nodes().some(n => n.props['aria-label'] === '记录已接约定'));
  const attempts = writes.length;
  edit('日历重复', ''); await click('保存意向');
  assert.equal(writes.length, attempts, '内置事务不可切换到单次时间');
  edit('日历重复', 'weekly'); edit('本地时间', '2032-03-19T15:00');
  edit('意向状态', 'active'); await click('保存意向');
  const rescheduled = writes.at(-1);
  assert.equal(rescheduled.expected_revision, 2);
  assert.deepEqual(Object.keys(rescheduled.record).sort(), ['conditions', 'id', 'state']);
  assert.equal(rescheduled.record.state, 'active');
  const [clock] = rescheduled.record.conditions;
  assert.equal(rescheduled.record.conditions.length, 1);
  assert.equal(clock.kind, 'time'); assert.equal(clock.condition_id, 'clock');
  assert.equal(clock.spec.repeat, 'weekly'); assert.equal(clock.spec.zone, zone);
  assert.equal(Date.parse(clock.spec.at), new Date('2032-03-19T15:00').getTime());
  target = 'two'; await settle();
  assert.match(text(tree), /内置.*联想词整理/);
  assert(nodes().some(n => n.props.href === '#context-links'));
  edit('意向状态', 'closed'); await click('保存意向');
  assert.deepEqual(writes.at(-1).record, { id: 'two', state: 'closed' });
  assert(!requests.slice(firstRoutineRequest).some(url => url.startsWith('/observations')), '内置事务不查询观察');
  rows.invalid = { ...rows.two, id: 'invalid', conditions: [localDaily, localDaily] };
  target = 'invalid'; await settle();
  edit('标题', '不能带两个条件'); const oldCount = writes.length;
  await click('保存意向');
  assert.equal(writes.length, oldCount);
  assert.match(nodes().find(n => n.type === 'Err').props.msg, /只能.*一条.*日历/);
  console.log('Intentions: 两项内置标识、同名普通意向、日历限制、暂停恢复、独立改期及历史通过');
})().catch(error => { console.error(error); process.exitCode = 1; });
