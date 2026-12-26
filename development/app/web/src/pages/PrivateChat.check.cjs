/** 私密对话页的最小可运行检查：node src/pages/PrivateChat.check.cjs
 *
 * 覆盖：消息/附件净化、同源附件地址、状态中文映射、Enter/IME、request_id 复用、
 * 串行轮询与卸载取消、失败留草稿、录音不自动发、App 小窗分支与页签接线。
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');

const loaded = new Map();

function loadFile(file) {
  const abs = path.resolve(file);
  if (loaded.has(abs)) return loaded.get(abs).exports;
  const source = fs.readFileSync(abs, 'utf8');
  const code = ts.transpileModule(source, {
    compilerOptions: {
      target: ts.ScriptTarget.ES2022,
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.ReactJSX,
      esModuleInterop: true,
    },
  }).outputText;
  const mod = { exports: {} };
  loaded.set(abs, mod);
  const req = (id) => {
    if (!id.startsWith('.')) return require(id);
    if (id.endsWith('.css')) return {};
    const base = path.resolve(path.dirname(abs), id);
    for (const candidate of [base, base + '.tsx', base + '.ts', base + '.js']) {
      if (fs.existsSync(candidate) && fs.statSync(candidate).isFile()) return loadFile(candidate);
    }
    throw new Error(`resolve failed: ${id} from ${abs}`);
  };
  new Function('exports', 'require', 'module', code)(mod.exports, req, mod);
  return mod.exports;
}

const TSX = path.join(__dirname, 'PrivateChat.tsx');
const page = loadFile(TSX);
const {
  POLL_MS,
  ATTACH_PATH,
  MAX_MESSAGES,
  safeAttachmentId,
  isUuid,
  attachmentHref,
  asAttachment,
  asMessage,
  readMessages,
  mergeMessages,
  unreadDelta,
  statusLabel,
  statusTone,
  shouldSendOnKey,
  newRequestId,
  planSend,
  recordingHint,
  recordingName,
  recorderType,
  uploadUrl,
} = page;

assert.equal(POLL_MS, 2000);
assert.equal(ATTACH_PATH, '/api/zb/private-chat/attachments/');
assert.equal(MAX_MESSAGES, 100);

// 附件编号：只认和后端一致的 32hex；路径穿越、点、斜杠、编码串一律拒。
const AT = '0123456789abcdef0123456789abcdef';
const AT2 = 'ffeeddccbbaa99887766554433221100';
assert.equal(safeAttachmentId(AT), AT);
assert.equal(safeAttachmentId(' ' + AT + ' '), AT);
assert.equal(safeAttachmentId('A'.repeat(32)), '', '后端只发小写 hex，大写不收');
for (const bad of ['', '  ', 'a'.repeat(31), 'a'.repeat(33), '.', '..', '../etc/passwd', 'a/b', 'a\\b', 'a b', 'a%2Fb', 'a?b', '<x>', 'g'.repeat(32), '11111111-1111-4111-8111-111111111111', 42, null]) {
  assert.equal(safeAttachmentId(bad), '', `坏编号应被拒：${String(bad)}`);
}

// request_id 单独按 UUID 校，不和附件编号混用。
assert.equal(isUuid('11111111-1111-4111-8111-111111111111'), true);
assert.equal(isUuid(newRequestId()), true);
assert.equal(isUuid(AT), false);
assert.equal(isUuid('not-a-uuid'), false);

// 地址只从合法附件 id 拼，同源固定路径；浏览器用后端允许的读接口 query token，桌面不塞口令。
assert.equal(attachmentHref({ id: AT, url: 'https://evil.example/x' }), '/api/zb/private-chat/attachments/' + AT);
assert.equal(attachmentHref({ id: AT }, 'a b&c'), '/api/zb/private-chat/attachments/' + AT + '?token=a%20b%26c');
assert.equal(attachmentHref({ id: AT }, ''), '/api/zb/private-chat/attachments/' + AT);
assert.equal(attachmentHref({ id: '../x' }), '');
assert.equal(attachmentHref({ id: '' }), '');
assert.equal(attachmentHref(null), '');

const att = asAttachment({ id: AT, name: '图.png', kind: 'image', mime: 'image/png', size: 12, url: '/api/zb/private-chat/attachments/' + AT });
assert.deepEqual(att, { id: AT, name: '图.png', kind: 'image', mime: 'image/png', size: 12, url: '/api/zb/private-chat/attachments/' + AT });
assert.equal(asAttachment({ id: '../x', kind: 'image' }), null);
assert.equal(asAttachment({ id: AT, kind: 'weird' }).kind, 'file');
assert.equal(asAttachment({ id: AT, size: -1 }).size, 0);
assert.equal(asAttachment(null), null);

// 消息净化：坏角色不冒充她；附件只留合法项；error 原文保留。
const msg = asMessage({
  id: 'm1', role: 'assistant', text: '你好', created_ms: 1234, status: 'done', error: '通道断了',
  attachments: [{ id: AT, name: '语音.webm', kind: 'audio', mime: 'audio/webm', size: 9, url: '/x' }, { id: '../bad' }],
});
assert.equal(msg.role, 'assistant');
assert.equal(msg.error, '通道断了');
assert.equal(msg.attachments.length, 1);
assert.equal(msg.attachments[0].kind, 'audio');
assert.equal(asMessage({ role: 'root', text: 'x' }).role, 'system');
assert.equal(asMessage({ role: 'user', text: 'x' }).error, '');
assert.equal(asMessage('nope'), null);

// 读接口：ok 不为 true 就是失败；messages 里的坏项被跳过。
assert.throws(() => readMessages({ ok: false, detail: '没有权限' }), /没有权限/);
assert.throws(() => readMessages(null), /没有得到确认/);
assert.throws(() => readMessages({ ok: true }), /消息列表/);
const rows = readMessages({ ok: true, messages: [msg, null, { role: 'user', text: 'hi', created_ms: 2 }] });
assert.equal(rows.length, 2);
assert.equal(rows[1].role, 'user');

// 合并：服务端是正文唯一来源；本地只留服务端还没读到的发送记录；总量封顶。
const mk = (id, ms, status = 'sent') => ({ id, role: 'user', text: id, created_ms: ms, status, error: '', attachments: [] });
const m1 = mk('1', 100);
const m2 = mk('2', 200, 'done');
const merged = mergeMessages([m1], [m2, { ...m1, status: 'done' }]);
assert.deepEqual(merged.map((m) => m.id), ['1', '2'], '服务端同 id 状态优先，未被读到的本地记录追加在后');
assert.equal(merged[0].status, 'sent', '旧读取不能把本地勾成已处理');
assert.deepEqual(mergeMessages([m1], []).map((m) => m.id), ['1']);
assert.deepEqual(mergeMessages([], [m2]).map((m) => m.id), ['2']);
const server100 = Array.from({ length: MAX_MESSAGES }, (_, i) => mk('s' + i, i));
const capped = mergeMessages(server100, [mk('new', 999)]);
assert.equal(capped.length, MAX_MESSAGES);
assert.equal(capped[0].id, 's1');
assert.equal(capped[capped.length - 1].id, 'new');
assert.equal(unreadDelta([m1], [m1, m2]), 1);
assert.equal(unreadDelta([m1, m2], [m1, { ...m2, status: 'done' }]), 0);
assert.equal(unreadDelta([m1], [m1, m2], new Set(['2'])), 0, '刚发出去的那条不算新消息');

// 状态中文：后端明确给过的词直说；真没见过才「未知」，绝不写成已送达。
assert.equal(statusLabel('confirmed'), '已确认');
assert.equal(statusLabel('silent'), '本轮未回复');
assert.equal(statusLabel('send_failed'), '发送失败');
assert.equal(statusLabel('sent'), '送出');
assert.equal(statusLabel('processing'), '处理中');
assert.equal(statusLabel('queued'), '处理中');
assert.equal(statusLabel('seen'), '已读');
assert.equal(statusLabel('done'), '已处理');
assert.equal(statusLabel('failed'), '失败');
assert.equal(statusLabel(''), '未知');
assert.equal(statusLabel('delivered'), '未知');
assert.equal(statusLabel(undefined), '未知');
assert.equal(statusTone('confirmed'), 'ok');
assert.equal(statusTone('done'), 'ok');
assert.equal(statusTone('send_failed'), 'bad');
assert.equal(statusTone('failed'), 'bad');
assert.equal(statusTone('silent'), 'warn');
assert.equal(statusTone('processing'), 'warn');
assert.equal(statusTone('queued'), 'warn');
assert.equal(statusTone('seen'), 'plain');
assert.equal(statusTone('sent'), 'plain');
assert.equal(statusTone('delivered'), 'plain');

// Enter 发、Shift+Enter 换行、输入法组字和 229 不发。
assert.equal(shouldSendOnKey('Enter', false, false, 13), true);
assert.equal(shouldSendOnKey('Enter', true, false, 13), false);
assert.equal(shouldSendOnKey('Enter', false, true, 13), false);
assert.equal(shouldSendOnKey('Enter', false, false, 229), false);
assert.equal(shouldSendOnKey('a', false, false, 65), false);

// request_id：标准 UUID；重试复用旧号，成功后才换新。
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const id1 = newRequestId();
assert.match(id1, uuid);
assert.notEqual(id1, newRequestId());
const prior = { request_id: '11111111-1111-4111-8111-111111111111', text: '旧', attachment_ids: ['a1'] };
assert.equal(planSend(prior, '旧', ['a1']).request_id, prior.request_id, '同内容重试复用旧号');
assert.deepEqual(planSend(prior, '旧', ['a1']).attachment_ids, ['a1']);
const badId = planSend({ ...prior, request_id: 'not-a-uuid' }, '旧', ['a1']);
assert.notEqual(badId.request_id, 'not-a-uuid', '非 UUID 的旧号不能复用');
assert.equal(isUuid(badId.request_id), true);
const changed = planSend(prior, '改过的字', ['a1']);
assert.match(changed.request_id, uuid);
assert.notEqual(changed.request_id, prior.request_id, '改文字后是新请求');
const changedIds = planSend(prior, '旧', ['a2']);
assert.notEqual(changedIds.request_id, prior.request_id, '改附件后是新请求');
assert.match(planSend(null, 'hi', []).request_id, uuid);

// 录音提示：权限/设备/占用说清楚；录音名带扩展名。
assert.match(recordingHint({ name: 'NotAllowedError' }), /麦克风没授权/);
assert.match(recordingHint({ name: 'NotFoundError' }), /没找到/);
assert.match(recordingHint({ name: 'NotReadableError' }), /占用/);
assert.match(recordingHint(new Error('boom')), /boom/);
assert.match(recordingName('audio/webm;codecs=opus'), /^录音-.*\.webm$/);
assert.match(recordingName('audio/mp4'), /\.m4a$/);
assert.match(recordingName('audio/ogg'), /\.ogg$/);

// 录音 mime：只认三种基础类型，分号参数先剥掉；其余一律不传 content_type。
assert.equal(recorderType('audio/webm;codecs=opus'), 'audio/webm');
assert.equal(recorderType(' Audio/OGG ; codecs=x '), 'audio/ogg');
assert.equal(recorderType('audio/mp4'), 'audio/mp4');
for (const bad of ['video/webm', 'audio/mpeg', 'application/octet-stream', '', null, 42]) {
  assert.equal(recorderType(bad), '', `非录音类型不认领：${String(bad)}`);
}
assert.equal(
  uploadUrl('录音.webm', 'audio/webm;codecs=opus'),
  '/private-chat/attachments?name=%E5%BD%95%E9%9F%B3.webm&content_type=audio%2Fwebm',
);
assert.equal(
  uploadUrl('录音.ogg', 'audio/ogg'),
  '/private-chat/attachments?name=%E5%BD%95%E9%9F%B3.ogg&content_type=audio%2Fogg',
);
assert.equal(
  uploadUrl('录音.m4a', 'audio/mp4'),
  '/private-chat/attachments?name=%E5%BD%95%E9%9F%B3.m4a&content_type=audio%2Fmp4',
);
assert.equal(uploadUrl('图.png', 'image/png'), '/private-chat/attachments?name=%E5%9B%BE.png');
assert.equal(uploadUrl('a b.webm', 'video/webm'), '/private-chat/attachments?name=a%20b.webm');

// ---- 源码契约：这些行为没法在 Node 里真跑，用只针对关键字的断言兜底 ----
const src = fs.readFileSync(TSX, 'utf8');
assert.doesNotMatch(src, /dangerouslySetInnerHTML|innerHTML/);
assert.doesNotMatch(src, /window\.open/);
assert.doesNotMatch(src, /target="_blank"/);
assert.doesNotMatch(src, /每 2 秒|桌面壳/);
assert.doesNotMatch(src, /setInterval/);
assert.match(src, /<dialog/);
assert.match(src, /\{m\.error \?/);
assert.match(src, /api\.get<Row>\('\/private-chat'\)/);
assert.match(src, /api\.post<Row>\('\/private-chat\/messages', payload\)/);
assert.match(src, /api\.request<Row>\(uploadUrl\(name, blob\.type\)/);
assert.match(src, /'\/private-chat\/attachments\?name=' \+ encodeURIComponent\(name\)/);
assert.match(src, /'Content-Type': 'application\/octet-stream'/);
assert.match(src, /new MediaRecorder\(stream\)/);
assert.match(src, /getTracks\(\)\.forEach\(\(t\) => t\.stop\(\)\)/);
assert.match(src, /sendingRef\.current = true/);
assert.match(src, /role="log"/);
assert.match(src, /tabIndex=\{0\}/);
assert.match(src, /aria-label="私密对话输入"/);
assert.match(src, /attachmentHref\(a, typeof window === 'undefined' \? '' : token\(\)\)/);
assert.match(fs.readFileSync(path.join(__dirname, '..', 'lib', 'api.ts'), 'utf8'), /export function token\(\)/);

// 轮询串行：await 完成后的 finally 才排下一拍；卸载置 cancelled；POST 后旧读整轮丢弃。
const poll = src.slice(src.indexOf('const pull = async'), src.indexOf('void pull();'));
assert.match(poll, /const epoch = sendEpochRef\.current/);
assert.match(poll, /epoch !== sendEpochRef\.current/);
assert.match(poll, /if \(cancelled\) return/);
assert.match(poll, /serverRef\.current = next/);
assert.match(poll, /optimisticRef\.current = still/);
assert.match(poll, /finally \{[\s\S]*setTimeout\(\(\) => void pull\(\), POLL_MS\)/);
assert.match(src, /return \(\) => \{\s*cancelled = true;[\s\S]*clearTimeout/);
assert.match(src, /ctrlRef\.current\.forEach\(\(c\) => c\.abort\(\)\)/);

// 发送：同步 ref 防双点；失败回填草稿与附件；网络错只说结果未确认；成功清 pending。
const submit = src.slice(src.indexOf('async function submit'), src.indexOf('async function startRecording'));
assert.match(submit, /if \(sendingRef\.current\) return/);
assert.match(submit, /planSend\(pendingRef\.current/);
assert.match(submit, /pendingRef\.current = null/);
assert.match(submit, /setDraft\(raw\)/);
assert.match(submit, /setAttachments\(shown\.attachments\)/);
assert.match(submit, /未确认发送结果/);
assert.doesNotMatch(submit, /没发出去/);
assert.match(submit, /addOptimistic\(fresh\)/);
assert.match(submit, /sendEpochRef\.current \+= 1/);

// 本地发出的记录：先顶掉旧读取里的同 id，再等下一轮读取采纳服务端版本。
const addOptimistic = src.slice(src.indexOf('function addOptimistic'), src.indexOf('function hasActiveUpload'));
assert.match(addOptimistic, /sendEpochRef\.current \+= 1/);
assert.match(addOptimistic, /slice\(-MAX_MESSAGES\)/);

// 上传：取消/删除后在途结果不能把附件复活。
const upload = src.slice(src.indexOf('async function runUpload'), src.indexOf('function addFiles'));
assert.match(upload, /ctrl\.signal\.aborted \|\| !still \|\| still\.status !== 'uploading'/);
assert.match(src, /function addFiles\(files: File\[\]\) \{\s*if \(sendingRef\.current\) return/);

// 录音：开始只开麦，结束可预览；开始流程里不自动上传或发送；权限弹窗前已挡住第二下。
const recStart = src.slice(src.indexOf('async function startRecording'), src.indexOf('function stopRecording'));
assert.doesNotMatch(recStart, /uploadBlob|api\.post|submit\(|sendRecording\(/);
assert.match(recStart, /startingRef\.current \|\| sendingRef\.current \|\| recording \|\| recorderRef\.current/);
assert.match(recStart, /startingRef\.current = true/);
assert.match(recStart, /finally \{\s*startingRef\.current = false/);
assert.match(recStart, /navigator\.mediaDevices\.getUserMedia\(\{ audio: true \}\)/);
const onstop = src.slice(src.indexOf('mr.onstop'), src.indexOf('recStartRef.current'));
assert.doesNotMatch(onstop, /uploadBlob|api\.post|submit\(|sendRecording\(/);
assert.match(onstop, /URL\.createObjectURL/);
assert.match(src, /setRec\(\{/);
assert.match(src, /发送录音/);

// 360px 小窗：有窄屏断点与可收缩的线程区；图片同页预览，不开新窗口。
const css = fs.readFileSync(path.join(__dirname, 'PrivateChat.css'), 'utf8');
assert.match(css, /@media \(max-width: 420px\)/);
assert.match(css, /\.private-chat\.is-compact/);
assert.match(css, /\.pc-lightbox/);
assert.match(css, /\.pc-msg-err/);
assert.doesNotMatch(css, /target="_blank"/);
// 音频固定内在宽度 + 窄屏上限；源码契约，不代替浏览器布局实测。
assert.match(css, /\.pc-audio\s*\{\s*width:\s*20rem;\s*max-width:\s*100%;\s*\}/);

// 渲染冒烟：小窗布局能真的画出来，且没有整套导航。
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const ui = loadFile(path.join(__dirname, '..', 'components', 'ui.tsx'));
const html = renderToStaticMarkup(React.createElement(ui.ToastHost, null, React.createElement(page.default, { compact: true })));
assert.match(html, /class="private-chat is-compact"/);
assert.match(html, /私密对话/);
assert.match(html, /role="log"/);
assert.doesNotMatch(html, /collection-header|section-index/);

// ---- App 接线：相处首项直达对话；小窗只看聊天 + 主题 + ToastHost ----
const shell = require('../App.navigation.check.cjs');
shell.checkPage('相处', 'private-chat', '私密对话', 'PrivateChat');
const regular = shell.render('#private-chat');
assert.match(regular, /data-active="true"/);
assert.match(regular, /<nav\b[\s\S]*?href="#private-chat"[\s\S]*?href="#overview"[\s\S]*?href="#people"/);
assert.doesNotMatch(regular, /data-compact="true"/);
const branch = shell.render('#private-chat', '?private-chat=1');
assert.match(branch, /class="toast-stack"/);
assert.match(branch, /data-component="PrivateChat" data-compact="true"/);
assert.doesNotMatch(branch, /<nav|<main|运行状态|data-page=/);
assert.match(shell.render('#overview', '?private-chat=1'), /data-page="overview"/);

console.log('PrivateChat.check.cjs PASS（净化/状态/IME/重试/轮询/录音/小窗接线）');
