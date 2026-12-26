/** node src/pages/Overview.vectors.check.cjs — 在内存中渲染总览，只给合成响应。 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const ts = require('typescript');
const runtime = require('react/jsx-runtime');
const { renderToStaticMarkup } = require('react-dom/server');

const compiled = ts.transpileModule(fs.readFileSync(path.join(__dirname, 'Overview.tsx'), 'utf8'), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  reportDiagnostics: true,
});
assert.deepEqual(compiled.diagnostics, []);

function render(data, load = {}) {
  const page = {};
  const api = { get: url => url === '/embedding/status' ? { data, ...load } : { data: {} } };
  const ui = {
    useLoad: get => get(), useToast: () => () => {},
    Card: ({ title, children }) => title === '服务状态' ? children : null,
    Tag: 'span', Btn: 'button', Err: ({ msg }) => msg, Loading: ({ what }) => what,
  };
  new Function('exports', 'require', compiled.outputText)(page, id => {
    if (id === 'react/jsx-runtime') return runtime;
    if (id === '../lib/api') return { api };
    if (id === '../components/ui') return ui;
    if (id === '../lib/format') return { arr: v => v || [], num: Number };
    if (['../components/InitialSetup', '../components/FreeActivityTimeline', '../components/StudyStatusCard', './Focus'].includes(id)) {
      return { default: () => null };
    }
    throw Error('Unexpected import: ' + id);
  });
  return renderToStaticMarkup(runtime.jsx(page.default, {})).replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ');
}

const legacy = { 开了: true, 模型: 'mock-embed', 记忆总数: 35, 已嵌: 31, 待嵌: 4 };
const coverage = {
  memory: { state: 'enabled', total: 23, indexed: 16, pending: 5, excluded: 12, blocked: 2 },
  person: { state: 'disabled', total: 5, indexed: 2, pending: 3, excluded: 0, blocked: 0 },
  knowledge: { state: 'restricted', total: 9, indexed: 1, pending: 0, excluded: 0, blocked: 8 },
};
const status = { ...legacy, short_days: 400, coverage };
const empty = { state: 'enabled', total: 0, indexed: 0, pending: 0, excluded: 0, blocked: 0 };

test('分开显示全部记忆、适用范围及当前模型覆盖，待补不含受限条目', () => {
  const text = render(status);
  assert.match(text, /向量模型.*mock-embed/);
  assert.match(text, /记忆总数 35.*长期不限.*短期近 400 天/);
  assert.match(text, /普通记忆 已启用 范围内 23 · 当前模型有效 16 · 待补 5 · 范围外 12 · 未授权 2/);
  assert.match(text, /人物片段 已停用 范围内 5 · 当前模型有效 2 · 重开后待补 3/);
  assert.match(text, /知识片段 受限 范围内 9 · 当前模型有效 1 · 待补 0 · 未授权 8/);
  assert.doesNotMatch(text, /31\/35|待嵌|发送中/);
});

test('单项失败不显示占位零值或错误原文，缺项不可用，其他项仍可读', () => {
  const text = render({ ...status, coverage: {
    memory: { ...empty, state: 'error', error: '不应回显的原文' },
    person: coverage.person,
  } });
  assert.match(text, /普通记忆 读取失败/);
  assert.match(text, /人物片段 已停用.*重开后待补 3/);
  assert.match(text, /知识片段 数据不可用/);
  assert.doesNotMatch(text, /原文|待补 0|范围内 0|待嵌|31\/35/);
});

test('无效计数不补零，真实空范围保留零值', () => {
  const text = render({ ...status, coverage: {
    memory: { ...empty, pending: null }, person: { ...empty, state: 'unknown' }, knowledge: empty,
  } });
  assert.match(text, /普通记忆 已启用 数据不可用/);
  assert.match(text, /人物片段 数据不可用/);
  assert.match(text, /知识片段 已启用 范围内 0 · 当前模型有效 0 · 待补 0/);
});

test('加载、读取失败和无数据不混用，也不回显旧快照或失败正文', () => {
  const failed = render(status, { err: '不应回显的原文' });
  assert.match(failed, /向量状态读取失败/);
  assert.doesNotMatch(failed, /原文|待补|mock-embed/);
  assert.match(render(status, { loading: true }), /读向量状态/);
  assert.match(render(null), /向量状态不可用/);
  assert.match(render({}), /向量状态不可用/);
});

test('旧版只显示返回的记忆统计，不推算缺口或虚构片段数', () => {
  const text = render(legacy);
  assert.match(text, /旧版/);
  assert.match(text, /mock-embed/);
  assert.match(text, /记忆总数 35 · 已嵌 31 · 待嵌 4/);
  assert.doesNotMatch(text, /人物片段|知识片段|400 天/);
  const partial = render({ 开了: false, 记忆总数: 12 });
  assert.match(partial, /已停用/);
  assert.doesNotMatch(partial, /已嵌 0|0\/12|待嵌|待补/);
});
