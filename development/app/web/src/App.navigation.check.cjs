/** 离线挂载真实壳与导航表；页身只留下组件名和传参，不读业务数据。 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');

const location = { hash: '', search: '' };
function load(file, imports = {}) {
  const { outputText } = ts.transpileModule(fs.readFileSync(path.join(__dirname, file), 'utf8'), {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  });
  const exports = {};
  new Function('exports', 'require', 'location', 'window', outputText)(exports, id => {
    if (id in imports) return imports[id];
    if (id === 'react' || id === 'react-dom' || id === 'react/jsx-runtime') return require(id);
    if (id.startsWith('./pages/')) {
      return new Proxy({}, { get: (_, name) => props => React.createElement('output', {
        'data-component': name === 'default' ? path.basename(id) : name,
        'data-target': props.target, 'data-compact': props.compact, 'data-active': props.active,
      }) });
    }
    throw Error('未模拟的依赖：' + id);
  }, location, {});
  return exports;
}

const nav = load('navigation.ts');
const App = load('App.tsx', {
  './navigation': nav, './lib/api': {}, './lib/desktop': {}, './components/ui': load('components/ui.tsx'),
}).default;
const render = (hash, search = '') => {
  Object.assign(location, { hash, search });
  return renderToStaticMarkup(React.createElement(App));
};

// 页级检查也走真实注册、链接与挂载，避免用过期分类名判断入口。
function checkPage(group, key, label, name) {
  const section = nav.NAVIGATION.find(g => g.title === group);
  assert.equal(section?.pages.find(p => p.key === key)?.label, label);
  const html = render('#' + key);
  assert.ok(html.includes('href="#' + key + '"'), '跨组直达 #' + key);
  assert.equal(html.match(/data-page="([^"]+)"/)?.[1], key);
  assert.equal(html.match(/data-component="([^"]+)"/)?.[1], name);
}
module.exports = { checkPage, render };
if (require.main !== module) return;

const expected = {
  相处: 'private-chat overview',
  生活: 'intentions spaces diary calendar timetable self-notes surf-notes gallery faces',
  记忆: 'people owner corpus temp-memory group-events turns context-links',
  工作: 'tasks skills browser',
  管理: 'settings image-tool-config tools plugins group-settings backup power',
  开发: 'work-scene logs raw-files',
};
assert.deepEqual(Object.fromEntries(nav.NAVIGATION.map(g => [g.title, g.pages.map(p => p.key).join(' ')])), expected);
const keys = Object.values(expected).join(' ').split(' ');
const links = render('');
assert.match(links, /href="#workspace"/);
assert.match(links, /href="#settings\?section=models"/);
for (const key of keys) {
  const hash = '#' + key;
  const html = render(hash);
  const name = key === 'timetable' ? 'WeeklyTimetable' : key.replace(/(^|-)(\w)/g, (_, _dash, ch) => ch.toUpperCase());
  assert.equal(nav.pageFromHash(hash), key);
  assert.ok(links.includes('href="' + hash + '"'), '跨组直达 ' + hash);
  assert.equal(html.match(/data-page="([^"]+)"/)?.[1], key);
  assert.equal(html.match(/data-component="([^"]+)"/)?.[1], name);
  assert.equal((html.match(/data-component=/g) || []).length, 1, '只挂载访问过的页');
  assert.equal((html.match(/<h1\b/g) || []).length, 1);
  assert.equal((html.match(/aria-current="page"/g) || []).length, 1);
}
for (const [hash, key, target] of [
  ['', 'overview'], ['#unknown', 'overview'], ['#task-monitor', 'overview'], ['#impressions', 'people'],
  ['#settings', 'settings'], ['#settings?section=models', 'settings', 'models'],
  ['#settings?section=runtime', 'settings', 'runtime'], ['#settings?section=bogus', 'settings'],
  ['#intentions?id=' + encodeURIComponent('意向/?a+b'), 'intentions', '意向/?a+b'],
  ['#spaces?id=' + encodeURIComponent('作品/?a+b'), 'spaces', '作品/?a+b'],
  ['#intentions?section=runtime', 'intentions'], ['#tasks?id=abc', 'tasks'],
]) {
  const html = render(hash);
  assert.equal(nav.pageFromHash(hash), key);
  assert.equal(html.match(/data-page="([^"]+)"/)?.[1], key);
  assert.equal(html.match(/data-target="([^"]+)"/)?.[1], target);
}
checkPage('生活', 'spaces', '作品空间', 'Spaces');
assert.doesNotMatch(links, /#impressions|#task-monitor/);
assert.match(render('#private-chat'), /data-active="true"/);
const small = render('#private-chat', '?private-chat=1');
assert.match(small, /data-component="PrivateChat" data-compact="true"/);
assert.match(small, /class="theme-toggle"/);
assert.doesNotMatch(small, /<nav|<main|运行状态|data-page=/);
assert.match(render('#overview', '?private-chat=1'), /data-page="overview"/);
console.log('PASS App navigation: 6 组 31 个直达入口与实际挂载、兼容路由、章节参数、独立窗');
