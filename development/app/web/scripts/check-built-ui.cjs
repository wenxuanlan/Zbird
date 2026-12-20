/* Verify the authored shell and daily-memory UI in the actual served entry. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const dist = path.resolve(__dirname, '../dist');
const index = fs.readFileSync(path.join(dist, 'index.html'), 'utf8');
const scripts = [...index.matchAll(/<script\b[^>]*\bsrc="(\/assets\/[\w-]+\.js)"/g)];
const styles = [...index.matchAll(/<link\b[^>]*\bhref="(\/assets\/[\w-]+\.css)"/g)];
assert.ok(scripts.length, 'dist index is missing its built JS entries');
assert.ok(styles.length, 'dist index is missing its built styles');
const readAsset = ([, filename]) => fs.readFileSync(path.join(dist, filename.slice(1)), 'utf8');
const bundle = scripts.map(readAsset).join('\n');
const css = styles.map(readAsset).join('\n');
for (const label of ['过滤入口', '想法与关注', '技能与方法', '#settings?section=models',
                     '生图工具配置', '运行现场', '每日记忆整理', '知识新增未单独计数',
                     '当前档案', '我眼中的他', '认识的变化', '自定义栏目', 'person_embedding_enabled',
                     '文件写入成功', '首次覆盖起点', '手动整理一轮', '档案', '记住', '事件', '知识', '说法']) {
  assert.ok(bundle.includes(label), `served JS is missing authored UI label: ${label}`);
}
assert.doesNotMatch(bundle, /人物迁移完成|旧承诺不会转为待办|旧画像|四本账|印象收藏|加印象|\/profile-history|\/impressions/);
assert.ok(css.includes('.botanical-shell'), 'served CSS is missing the current shell');
assert.ok(css.includes('.shell-directory') && css.includes('.page-content'), 'served CSS is missing the workspace layout');
console.log(`PASS built UI: ${[...scripts, ...styles].map((m) => m[1]).join(', ')}`);
