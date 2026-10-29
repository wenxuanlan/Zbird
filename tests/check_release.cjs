'use strict';
// Offline only: extract two functions; no Electron import, sockets, subprocesses or timers.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../app/web/electron/main.cjs'), 'utf8');
function block(start, end) {
  const a = source.indexOf(start), b = source.indexOf(end, a);
  assert(a >= 0 && b > a);
  return source.slice(a, b);
}
(async () => {
  const context = { BASE: 'http://127.0.0.1:7712', portOpen: async () => false,
    httpJson: async () => { throw Error('unexpected HTTP'); } };
  vm.createContext(context);
  vm.runInContext(block('async function serviceAlive()', '/** 服务没在跑'), context);
  assert.equal(await context.serviceAlive(), false);
  context.portOpen = async () => true;
  context.httpJson = async (url, opts) => {
    assert.equal(url, context.BASE + '/api/zb/time');
    assert.equal(opts.timeout, 4000);
    return {ok: true, epoch: 1};
  };
  assert.equal(await context.serviceAlive(), true);
  for (const response of [{ok:false,epoch:1}, '<html>foreign</html>', {ok:true,epoch:'1'}, {ok:true,epoch:NaN}]) {
    context.httpJson = async () => response;
    await assert.rejects(context.serviceAlive(), /7712/);
  }
  for (const message of ['HTTP 401', 'network failed']) {
    context.httpJson = async () => { throw Error(message); };
    await assert.rejects(context.serviceAlive(), /7712/);
  }
  // Startup errors propagate before spawning; the production caller closes without stop.
  context.stopping = false; context.quitting = false;
  let spawned = 0;
  context.spawnBackend = () => { spawned++; return false; };
  context.sleep = async () => {};
  vm.runInContext(block('async function ensureService()', '// 每 30 秒核对'), context);
  await assert.rejects(context.ensureService(), /7712/);
  assert.equal(spawned, 0);
  context.portOpen = async () => false;
  assert.equal(await context.ensureService(), false);
  assert.equal(spawned, 1);
  const boot = source.slice(source.indexOf('app.whenReady()'));
  assert(boot.indexOf('await ensureService()') < boot.indexOf('makeWindow();'));
  assert(boot.indexOf('await ensureService()') < boot.indexOf('makeTray();'));
  console.log('Offline service identity and startup ordering checks passed');
})().catch(e => { console.error(e.message); process.exitCode = 1; });
