/** ContextLinks 离线行为检查：node app/web/src/pages/ContextLinks.check.cjs */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');

const state = [];
let cursor = 0;
const effects = [];
const jsx = (type, props, key) => ({ type, props: { ...(props || {}), ...(key === undefined ? {} : { key }) } });
const react = {
  useState(initial) {
    const index = cursor++;
    if (!(index in state)) state[index] = typeof initial === 'function' ? initial() : initial;
    return [state[index], next => { state[index] = typeof next === 'function' ? next(state[index]) : next; }];
  },
  useMemo(factory) { return factory(); },
  useEffect(callback) { effects.push(callback); },
};
const components = {
  Btn: props => jsx('button', props),
  Loading: props => jsx('p', { role: 'status', children: `正在${props.what}…` }),
  Tag: props => jsx('span', props),
};
const apiCalls = [];
const fixture = {
  id: 'term-1', revision: 4, kind: 'memory_index', term: '竹鸟协议', aliases: ['bamboo-protocol', '协议简称'],
  explanation: '这是合成的测试解释。', recall_query: '竹鸟协议 相关记忆', source_path: 'E:\\fixture\\source.txt', anchor: '第 8 行',
  source_state: { changed: true },
};
const api = {
  async get(url) {
    apiCalls.push(url);
    if (url === '/work-scene/context') return { revision: 9, messages: [{ role: 'user', content: '请解释竹鸟协议和 bamboo-protocol。' }] };
    if (url === '/work-scene/context-associations') return { records: [fixture] };
    throw new Error(`未预期 GET：${url}`);
  },
};

function loadPage(file) {
  const source = fs.readFileSync(file, 'utf8');
  const code = ts.transpileModule(source, {
    compilerOptions: {
      target: ts.ScriptTarget.ES2022,
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.ReactJSX,
      esModuleInterop: true,
    },
  }).outputText;
  const mod = { exports: {} };
  const req = id => {
    if (id === 'react') return react;
    if (id === 'react/jsx-runtime') return { jsx, jsxs: jsx, Fragment: Symbol('Fragment') };
    if (id === '../lib/api') return { api, errText: e => e instanceof Error ? e.message : String(e), token: () => '' };
    if (id === '../components/ui') return components;
    if (id.endsWith('.css')) return {};
    throw new Error(`未 mock 的依赖：${id}`);
  };
  new Function('exports', 'require', 'module', code)(mod.exports, req, mod);
  return mod.exports;
}

function materialize(node) {
  if (Array.isArray(node)) return node.map(materialize);
  if (node === null || node === undefined || typeof node === 'boolean' || typeof node === 'string' || typeof node === 'number') return node;
  if (typeof node !== 'object' || !('type' in node)) return node;
  const { type, props } = node;
  if (typeof type === 'function') return materialize(type(props));
  return { type, props: { ...props, children: materialize(props.children) } };
}
function textOf(node) {
  if (Array.isArray(node)) return node.map(textOf).join('');
  if (node === null || node === undefined || typeof node === 'boolean') return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  return textOf(node.props?.children);
}
function findAll(node, predicate, found = []) {
  if (Array.isArray(node)) { for (const item of node) findAll(item, predicate, found); return found; }
  if (!node || typeof node !== 'object' || !('type' in node)) return found;
  if (predicate(node)) found.push(node);
  findAll(node.props?.children, predicate, found);
  return found;
}
function buttonByText(tree, value) {
  const button = findAll(tree, item => item.type === 'button' && textOf(item).includes(value))[0];
  assert.ok(button, `按钮存在：${value}`);
  return button;
}
function render(Page, props = {}) { cursor = 0; return materialize(Page(props)); }
const tick = () => new Promise(resolve => setImmediate(resolve));

async function main() {
  const page = loadPage(path.join(__dirname, 'ContextLinks.tsx'));
  const { findAssociationOccurrences, highlightAssociationText, downloadFilename } = page;
  const terms = [
    { id: 'cn', revision: 1, term: '竹鸟协议', aliases: ['协议简称'], explanation: 'x', source_path: 'fixture' },
    { id: 'ascii', revision: 1, term: 'DSV4', aliases: ['bamboo-protocol'], explanation: 'x', source_path: 'fixture' },
    { id: 'short', revision: 1, term: 'D4', aliases: [], explanation: 'x', source_path: 'fixture' },
    { id: 'long', revision: 1, term: 'D4.1', aliases: [], explanation: 'x', source_path: 'fixture' },
  ];
  const matches = findAssociationOccurrences('竹鸟协议；协议简称。dsv4, DSV4x xDSV4；D4.1 D4。', terms);
  assert.deepEqual(matches.map(item => [item.item.id, item.matched]), [
    ['cn', '竹鸟协议'], ['cn', '协议简称'], ['ascii', 'dsv4'], ['long', 'D4.1'], ['short', 'D4'],
  ]);
  // 中文前后允许相接；ASCII 词边界则拦掉长单词内部的命中。
  assert.equal(findAssociationOccurrences('中文DSV4术语', terms).length, 1);
  assert.equal(findAssociationOccurrences('xDSV4 DSV4x', terms).length, 0);
  // 同一位置重叠时保留更长的词条，不把 D4.1 拆成 D4 + .1。
  assert.equal(findAssociationOccurrences('D4.1', terms)[0].item.id, 'long');

  let chosen = null;
  const highlighted = highlightAssociationText('谈竹鸟协议。', terms, item => { chosen = item; });
  const hit = findAll(materialize(highlighted), item => item.type === 'button' && item.props.className === 'context-association-hit')[0];
  assert.ok(hit, '匹配文本生成可点击按钮');
  hit.props.onClick();
  assert.equal(chosen.id, 'cn', '点击词条选中对应解释');

  assert.equal(downloadFilename(null), 'association-source');
  assert.equal(downloadFilename("attachment; filename=plain.txt"), 'plain.txt');
  assert.equal(downloadFilename("attachment; filename=plain.txt; filename*=UTF-8''%E7%AB%B9%E9%B8%9F.md"), '竹鸟.md');
  const unsafe = downloadFilename('attachment; filename="../C:\\secret\\bad?.txt"');
  assert.equal(unsafe.includes('/'), false);
  assert.equal(unsafe.includes('\\'), false);
  assert.equal(/[\u0000-\u001f\u007f]/.test(unsafe), false);

  const sourceCalls = [];
  global.fetch = async url => {
    sourceCalls.push(String(url));
    if (String(url).endsWith('/source')) return {
      ok: false, status: 409,
      async json() { return { detail: '来源版本已变化，尚未读取正文。' }; },
    };
    if (String(url).endsWith('/source?accept_changed=true')) return {
      ok: true, status: 200,
      async json() { return { ok: true, changed: true, text: '当前版本正文' }; },
    };
    throw new Error(`未预期 fetch：${url}`);
  };
  const rootSource = fs.readFileSync(path.join(__dirname, 'ContextLinks.tsx'), 'utf8');
  assert.doesNotMatch(rootSource, /innerHTML|dangerouslySetInnerHTML/);
  assert.doesNotMatch(rootSource, /api\.(?:post|put|patch|del)\s*\(/, '页面只读，不调用写接口');
  assert.match(rootSource, /context-associations\/\$\{encodeURIComponent\(selected\.id\)\}\/source/);
  assert.match(rootSource, /accept_changed=true/);

  state.length = 0;
  effects.length = 0;
  apiCalls.length = 0;
  let tree = render(page.default);
  for (const effect of effects) effect();
  await tick();
  await tick();
  tree = render(page.default);
  assert.deepEqual(apiCalls, ['/work-scene/context-associations', '/work-scene/context']);
  assert.ok(findAll(tree, item => item.type === 'button' && item.props.className === 'context-links-index-card').length >= 1,
    '联想词索引直接显示可打开的记录');
  assert.ok(findAll(tree, item => item.type === 'button' && item.props.className === 'context-association-hit').length >= 2);
  const termButton = findAll(tree, item => item.type === 'button' && item.props.className === 'context-association-hit')[0];
  termButton.props.onClick();
  tree = render(page.default);
  assert.equal(sourceCalls.length, 0, '点击对话词只打开解释，不自动读取原文');
  assert.ok(textOf(tree).includes('这是合成的测试解释。'));
  assert.ok(textOf(tree).includes('记忆检索线索：竹鸟协议 相关记忆'));
  buttonByText(tree, '查看原文').props.onClick();
  await tick();
  tree = render(page.default);
  assert.deepEqual(sourceCalls, ['/api/zb/work-scene/context-associations/term-1/source'], '来源请求仅含稳定词条 id');
  assert.ok(textOf(tree).includes('来源版本已变化'));
  assert.ok(!textOf(tree).includes('当前版本正文'), '409 时没有展示新版本正文');
  buttonByText(tree, '打开当前版本').props.onClick();
  await tick();
  tree = render(page.default);
  assert.equal(sourceCalls[1], '/api/zb/work-scene/context-associations/term-1/source?accept_changed=true');
  assert.ok(textOf(tree).includes('当前版本正文'), '只有第二次明确点击后展示当前版本');
  assert.ok(textOf(tree).includes('已明确打开当前文件版本'));

  state.length = 0;
  effects.length = 0;
  apiCalls.length = 0;
  tree = render(page.default, { mode: 'index' });
  for (const effect of effects) effect();
  await tick(); await tick();
  tree = render(page.default, { mode: 'index' });
  assert.deepEqual(apiCalls, ['/work-scene/context-associations'], '索引页不请求聊天正文');
  assert.ok(textOf(tree).includes('联想词索引'));
  assert.ok(textOf(tree).includes('记忆检索索引'));
  assert.ok(textOf(tree).includes('竹鸟协议'));
  const indexCard = findAll(tree, item => item.type === 'button' && item.props.className === 'context-links-index-card')[0];
  indexCard.props.onClick();
  tree = render(page.default, { mode: 'index' });
  assert.ok(textOf(tree).includes('记忆检索线索：竹鸟协议 相关记忆'));

  console.log('ContextLinks.check: all offline assertions passed');
}

main().catch(error => { console.error(error); process.exitCode = 1; });
