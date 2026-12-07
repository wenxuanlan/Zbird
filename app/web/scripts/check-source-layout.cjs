/* Stop stale emitted JS from shadowing the authored TypeScript UI. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const web = path.resolve(__dirname, '..');
const shadowConfigs = ['js', 'mjs', 'cjs', 'mts', 'cts']
  .map((ext) => `vite.config.${ext}`).filter((name) => fs.existsSync(path.join(web, name)));
assert.deepEqual(shadowConfigs, [], 'only vite.config.ts should be present in the Web root');
assert.ok(fs.existsSync(path.join(web, 'vite.config.ts')), 'the canonical TypeScript config is missing');

function shadows(dir) {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const file = path.join(dir, entry.name);
    if (entry.isDirectory()) return shadows(file);
    if (!entry.name.endsWith('.js')) return [];
    return ['.ts', '.tsx'].some((ext) => fs.existsSync(file.slice(0, -3) + ext))
      ? [path.relative(web, file)] : [];
  });
}
assert.deepEqual(shadows(path.join(web, 'src')).sort(), [], 'emitted JS shadows authored TypeScript');
console.log('PASS source layout: one TypeScript Vite config, no same-stem JavaScript copies');
