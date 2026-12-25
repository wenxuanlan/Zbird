/** 工作现场页的最小可运行检查：node src/pages/WorkScene.check.cjs
 *
 * 覆盖：最新窗口一次请求（latest=true，不 drain 历史）、整窗替换最多 100、
 * 开始/回执的成功·失败·未知判定、无回执不判成功、404 识别、只读与不插 HTML、导航接线。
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

const page = loadFile(path.join(__dirname, 'WorkScene.tsx'));
assert.equal(page.groupOutcomeText(null), '');
assert.equal(page.groupOutcomeText({sample: 1, groups: 1, failed: -1}), '');
assert.match(page.groupOutcomeText({sample: 20, groups: 15, unseen: 1, no_reply: 2, failed: 3}), /20.*15.*未展示 1.*主动沉默 2.*处理失败 3/);
const failedThought = { kind: 'progress', status: 'failed', details: { stage: 'thought' }, text: 'llm_rate_limit' };
assert.equal(page.eventText(failedThought), '模型服务限流（HTTP 429）');
assert.equal(page.eventText({ ...failedThought, text: 'llm' }), '模型调用失败');
for (const changed of [{ kind: 'message_received' }, { status: 'received' }, { details: { stage: 'turn' } }, { text: 'unknown-code' }]) {
  const event = { ...failedThought, ...changed };
  assert.equal(page.eventText(event), event.text);
}
assert.equal(failedThought.text, 'llm_rate_limit');
const failedRequest = (details) => page.eventText({
  kind: 'model_request', status: 'failed', ms: 60504, text: 'PRIVATE_SENTINEL',
  details: {kind:'chat', input:null, cached:null, output:null, ...details},
});
assert.match(failedRequest({}), /聊天与工具轮.*失败.*未记录原因.*用量未返回.*60504 毫秒/);
assert.match(failedRequest({failure:'read_timeout', limit_ms:120000}), /读取超时.*读取时限 120 秒/);
assert.match(failedRequest({failure:'remote_protocol', limit_ms:120000}), /对端协议异常.*读取时限 120 秒/);
assert.match(failedRequest({failure:'http',http_status:429}), /HTTP 429.*限流/);
assert.match(failedRequest({failure:'http',http_status:504}), /HTTP 504.*网关超时/);
assert.match(failedRequest({failure:'invalid_response', input:12}), /响应格式.*输入 12.*输出 未知/);
assert.doesNotMatch(failedRequest({failure:'PRIVATE_SENTINEL',http_status:429,limit_ms:'PRIVATE_SENTINEL'}), /PRIVATE_SENTINEL|429|时限/);
// 空正文进度只读白名单；状态描述是历史事实，不把调用尝试升级为理解/完成。
const progressCases = [
  ['video_material', 'generated', '材料已生成'],
  ['video_material', 'assembled', '材料已组装'],
  ['video_material', 'failed', '材料处理失败'],
  ['video_material', 'replaced', '前批材料已被替换'],
  ['model_callable_submission', 'submitted', '模型调用已提交'],
  ['model_callable_submission', 'not_submitted', '未提交模型调用'],
  ['model_callable_return', 'completed', '模型调用已返回'],
  ['model_callable_return', 'failed', '模型调用失败'],
];
const progressEvents = progressCases.map(([phase, status], i) => ({id:i+1, ts_ms:i+1, kind:'progress', tool:'open_video', status, run_id:'progress-run', text:'', details:{phase,stage:'assembly',where_key:'group:demo',source_frames:0,source_subtitles:2,image_parts:3,subtitle_parts:0,private_url:'PRIVATE_SENTINEL',model_tool_call_id:'PRIVATE_SENTINEL',raw:{fixtureOnly:'PRIVATE_SENTINEL'}}}));
for (const [i, event] of progressEvents.entries()) {
  const text = page.eventText(event);
  assert.ok(text.includes(progressCases[i][2]));
  for (const part of ['open_video','材料组装','源画面 0','源字幕 2','图片部分 3','字幕部分 0']) assert.ok(text.includes(part), part);
  assert.doesNotMatch(text, /PRIVATE_SENTINEL|正在等待|已收到|已理解|Python|不代表|不证明/);
  assert.equal(page.eventText({...event,text:'保留原正文'}),'保留原正文');
  assert.match(page.eventText({...event,text:'  '}), /open_video/);
  assert.equal(page.sourceLabel(event), '程序内部进度 · 群 demo');
}
assert.equal(page.sourceLabel({kind:'progress'}),'程序内部进度');
assert.match(page.sourceLabel({kind:'progress',details:{source:'qq',where_key:'group:demo'}}), /^QQ/);
for (const value of [undefined,null,'0',true,-1,1.5,NaN,Infinity,-Infinity,Number.MAX_SAFE_INTEGER+1]) {
  const text = page.eventText({kind:'progress',details:{source_frames:value,source_subtitles:value,image_parts:value,subtitle_parts:value}});
  assert.doesNotMatch(text,/源画面|源字幕|图片部分|字幕部分/);
}
for (const details of [{}, {phase:'PRIVATE_SENTINEL',stage:'PRIVATE_SENTINEL'}, {phase:'__proto__',stage:'constructor'}, {phase:{fixtureOnly:'PRIVATE_SENTINEL'}}]) {
  const text = page.eventText({kind:'progress',status:'PRIVATE_SENTINEL',details});
  assert.equal(text, '未提供工具 · 未提供阶段（或未知） · 未提供状态（或未知）');
  assert.doesNotMatch(text,/PRIVATE_SENTINEL|\[object Object\]/);
}
for (const [stage, label] of Object.entries({generation:'材料生成',assembly:'材料组装',llm:'模型调用',thought:'模型思考',turn_ended:'本轮结束',stopped:'已停止',context_budget:'上下文预算限制',unknown_send:'发送结果未知',no_reply:'无回复',round_limit:'轮次上限'})) {
  assert.equal(page.eventText({kind:'progress',details:{stage}}), `未提供工具 · 未提供阶段（或未知） · 未提供状态（或未知） · ${label}`);
}
for (const stage of [undefined, null, '', 'PRIVATE_SENTINEL', '__proto__', 'constructor']) {
  assert.equal(page.eventText({kind:'progress',tool:'open_video',status:'completed',details:{phase:'model_callable_return',stage}}), 'open_video · 模型调用返回 · 模型调用已返回');
}
assert.equal(page.eventText({kind:'message_received',text:''}), '');
const {
  POLL_MS,
  PAGE_LIMIT,
  MAX_KEEP,
  eventsQuery,
  idOf,
  mergeEvents,
  resultMap,
  resultOutcome,
  pendingStarts,
  runsOf,
  kindLabel,
  kindTone,
  msText,
  missingEndpoint,
} = page;

// 串行 2 秒；一页 100；最多留 100。
assert.equal(POLL_MS, 2000);
assert.equal(PAGE_LIMIT, 100);
assert.equal(MAX_KEEP, 100);

// 接口路径写死：只取最新窗口，没有 after 游标。
assert.equal(eventsQuery(), '/work-scene/events?latest=true&limit=100');
assert.equal(eventsQuery(50), '/work-scene/events?latest=true&limit=50');

// id 只认数字（或数字字符串）；空、null、非数字都丢掉，不污染去重与游标。
assert.equal(idOf({ id: 3 }), 3);
assert.equal(idOf({ id: '8' }), 8);
assert.equal(idOf({ id: 0 }), 0);
assert.equal(idOf({ id: ' 9 ' }), 9);
assert.equal(idOf({}), null);
assert.equal(idOf({ id: null }), null);
assert.equal(idOf({ id: '' }), null);
assert.equal(idOf({ id: 'abc' }), null);

// 去重：上一拍已读到的 id 再送一次不会长两条；顺序按 id 升序（时间顺序）。
const m1 = mergeEvents([{ id: 1 }, { id: 2 }], [{ id: 2 }, { id: 3 }]);
assert.deepEqual(m1.events.map((e) => e.id), [1, 2, 3]);
assert.equal(m1.dropped, 0);
const m2 = mergeEvents([{ id: 5 }], [{ id: 9 }, { id: 7 }]);
assert.deepEqual(m2.events.map((e) => e.id), [5, 7, 9]);
// 同一批里重复的 id 也只留一条。
assert.deepEqual(mergeEvents([], [{ id: 4 }, { id: 4 }]).events.map((e) => e.id), [4]);
// 坏行直接丢，不因为一条坏数据把整批弄坏。
assert.deepEqual(mergeEvents([], [{ id: 5 }, {}, { id: 'x' }]).events.map((e) => e.id), [5]);

// 100 条上限：整窗替换只留最近 100，更早的不累计也不补。
const many = Array.from({ length: 600 }, (_, i) => ({ id: i + 1 }));
const capped = mergeEvents([], many, MAX_KEEP);
assert.equal(capped.events.length, MAX_KEEP);
assert.equal(capped.dropped, 500);
assert.equal(capped.events[0].id, 501);
assert.equal(capped.events.at(-1).id, 600);
// 新窗口仍然只留最近 100，不把旧窗口叠回来。
const more = mergeEvents([], [{ id: 601 }, { id: 602 }], MAX_KEEP);
assert.equal(more.events.length, 2);
assert.equal(more.events.at(-1).id, 602);

// 回执结论：只把明确写成功的算成功；不认识的写法「未判定」，不给绿灯。
assert.deepEqual(resultOutcome('ok'), { tone: 'ok', label: '成功' });
assert.deepEqual(resultOutcome('SUCCESS'), { tone: 'ok', label: '成功' });
assert.deepEqual(resultOutcome('成功'), { tone: 'ok', label: '成功' });
assert.deepEqual(resultOutcome('failed'), { tone: 'bad', label: '失败' });
assert.deepEqual(resultOutcome('error'), { tone: 'bad', label: '失败' });
assert.deepEqual(resultOutcome('timeout'), { tone: 'bad', label: '失败' });
assert.deepEqual(resultOutcome('失败'), { tone: 'bad', label: '失败' });
assert.equal(resultOutcome('').tone, 'warn');
assert.equal(resultOutcome('').label, '回执没写状态');
assert.equal(resultOutcome(undefined).tone, 'warn');
assert.equal(resultOutcome('partial').tone, 'warn');
assert.equal(resultOutcome('partial').label, '未判定（partial）');
assert.deepEqual(resultOutcome('unknown'), {tone:'warn', label:'结果未知'});
assert.notEqual(resultOutcome('whatever').tone, 'ok');

// 开始有回执 → 不再算「等回执」；只有开始没回执 → 等回执（不能判成功也不判失败）。
const startA = { id: 1, kind: 'tool_start', call_id: 'c1', status: '' };
const resultA = { id: 2, kind: 'tool_result', call_id: 'c1', status: 'ok' };
const startB = { id: 3, kind: 'tool_start', call_id: 'c2', status: '' };
const startNoCall = { id: 4, kind: 'tool_start', call_id: '', status: '' };
assert.equal(resultMap([startA, resultA, startB]).get(page.callKey({ call_id: 'c1' })), resultA);
assert.equal(resultMap([startA, resultA]).has(page.callKey({ call_id: 'c2' })), false);
assert.deepEqual(pendingStarts([startA, resultA]).map((e) => e.id), []);
assert.deepEqual(pendingStarts([startA, resultA, startB]).map((e) => e.id), [3]);
// 没有 call_id 的开始配不上回执，也算等回执。
assert.deepEqual(pendingStarts([startNoCall]).map((e) => e.id), [4]);
// 只有回执没有开始，不会凭空造出等待项。
assert.deepEqual(pendingStarts([resultA]).map((e) => e.id), []);
// 同一 call_id 多条回执取最后一条。
const lastRes = { id: 9, kind: 'tool_result', call_id: 'c1', status: 'failed' };
assert.equal(resultMap([startA, resultA, lastRes]).get(page.callKey({ call_id: 'c1' })), lastRes);

// 事件类型只认合同 5 种，别的原样显示，不编含义。
for (const k of ['tool_start', 'tool_result', 'progress', 'context_compressed', 'subagent_message']) {
  assert.notEqual(kindLabel(k), '未知事件');
}
assert.equal(kindLabel('tool_start'), '工具开始');
assert.equal(kindLabel('tool_result'), '工具回执');
assert.equal(kindLabel('progress'), '进度');
assert.equal(kindLabel('context_compressed'), '上下文压缩');
assert.equal(kindLabel('subagent_message'), '子代理消息');
assert.equal(kindLabel('something_new'), 'something_new');
assert.equal(kindLabel(''), '未知事件');
assert.equal(kindTone('tool_start'), 'warn');
assert.equal(kindTone('tool_result'), 'plain');

// 耗时只在有正数时显示。
assert.equal(msText(0), '');
assert.equal(msText(null), '');
assert.equal(msText(undefined), '');
assert.equal(msText(350), '350 毫秒');
assert.equal(msText(2000), '2.0 秒');
assert.equal(msText(15000), '15 秒');

// 筛选项：只在留着的窗口里出现过的 run_id，选中的那个不会因为翻页消失。
assert.deepEqual(runsOf([]), []);
assert.deepEqual(runsOf([{ run_id: 'b' }, { run_id: 'a' }, { run_id: 'a' }]), ['a', 'b']);
assert.deepEqual(runsOf([{ run_id: 'a' }], 'z'), ['a', 'z']);
assert.deepEqual(runsOf([], 'z'), ['z']);

// 后端没加载这个接口是 404：要提示更新后端，不是「没有事件」。
assert.equal(missingEndpoint('HTTP 404'), true);
assert.equal(missingEndpoint('Not Found'), true);
assert.equal(missingEndpoint('404 不存在'), true);
assert.equal(missingEndpoint('HTTP 500'), false);
assert.equal(missingEndpoint('Failed to fetch'), false);


const source = fs.readFileSync(path.join(__dirname, 'WorkScene.tsx'), 'utf8');
assert.equal(/api\.(post|put|patch|del|tool)\s*\(/.test(source), false);
assert.equal(/<textarea|doIssue|doStart|doStop|doSteer/.test(source), false);
assert.equal(/innerHTML|dangerouslySetInnerHTML|setInterval/.test(source), false);
assert.equal((source.match(/window\.setTimeout/g)||[]).length,2, '仅轮询和证据过期两个定时器');
const now = Date.now();
const sample = {in_flight:1, observed_ms:now};
assert.equal(page.thinkingState(sample,now),'active');
assert.equal(page.thinkingState({...sample,in_flight:0},now),'idle');
for (const value of [null, {}, {running:true}, {...sample,in_flight:'1'}, {...sample,in_flight:-1}, {...sample,in_flight:1.5}, {...sample,observed_ms:NaN}, {...sample,observed_ms:now+page.MODEL_ACTIVITY_TTL_MS}, {...sample,observed_ms:now-page.MODEL_ACTIVITY_TTL_MS}]) assert.equal(page.thinkingState(value,now),'unknown');
const css = fs.readFileSync(path.join(__dirname,'WorkScene.css'),'utf8');
assert.match(css,/\[data-state='active'\] strong \{ animation: work-scene-thinking-glow 2\.4s/);
assert.equal((css.match(/animation:/g)||[]).length,1);
assert.match(fs.readFileSync(path.join(__dirname,'../styles.css'),'utf8'),/prefers-reduced-motion: reduce[\s\S]*animation: none !important/);
assert.match(source,/timeline\(events\)/);
assert.match(css,/scroll-behavior: auto/);
assert.equal(/DRAIN_PAGES|shouldDrain|cursorRef|eventsRef|setHidden/.test(source),false,'旧分页 drain 代码已删除');
assert.match(source,/latest=true&limit=/);
assert.match(source,/events\.length >= MAX_KEEP/);
assert.match(source,/只显示最近 \{MAX_KEEP\} 条/);
const shell=require('../App.navigation.check.cjs');
shell.checkPage('开发', 'work-scene', '运行现场', 'WorkScene');
const a = {id: 10, ts_ms: 10, run_id: 'a', call_id: 'same', kind: 'tool_start'};
const b = {id: 11, ts_ms: 20, run_id: 'b', call_id: 'same', kind: 'tool_result'};
assert.deepEqual(pendingStarts([a,b]), [a]);
const result = {...b, id: 12, run_id: 'a', ts_ms: 30};
assert.deepEqual(page.timeline([a,b,result]).map(e=>e.id), [10,11]);
assert.equal(resultMap([a,b,result]).get(page.callKey(a)), result);
assert.equal(page.sendOutcome('confirmed').tone, 'ok');
for (const state of ['not_sent','rejected','unknown','blocked','unexpected','']) assert.notEqual(page.sendOutcome(state).tone, 'ok');
assert.match(page.sendOutcome('unknown').label, /未知/);
assert.equal(page.eventText({kind:'message_sent',status:'blocked',text:'must not show'}), '发送被阻止，未展示候选正文。');
assert.match(page.eventText({text:'',details:{content_unavailable:true}}), /不可用/);
assert.match(page.sourceLabel({details:{source:'untrusted',where_key:'private:demo'}}), /非可信/);
assert.match(page.sourceLabel({}), /未知/);
assert.deepEqual(page.linkedIds({details:{received_event_ids:[3,'4',null,-1,5]}}), [3,5]);
assert.deepEqual(page.linkedIds({ts_ms:123,run_id:'a'}), [], '不能用时间或run猜收件关联');
assert.deepEqual(page.eventDetails({details:'bad'}), {});
assert.equal(kindLabel('message_received'), '收到消息');
assert.equal(kindLabel('input_prepare'), '消息进入准备阶段');
const inputLinkEvents = [
  {id:91,kind:'message_received',details:{source:'qq',where_key:'group:prepare'}},
  {id:93,kind:'message_received',details:{source:'qq',where_key:'group:turn'}},
  {id:201,kind:'input_prepare',run_id:'formal',details:{received_event_ids:[91,92]}},
  {id:202,kind:'input_prepare',run_id:'formal',details:{received_event_ids:['91']}},
  {id:203,kind:'turn_input',run_id:'formal',details:{received_event_ids:[93,94]}},
  {id:204,kind:'tool_start',run_id:'formal',call_id:'probe'},
  {id:205,kind:'tool_result',run_id:'formal',call_id:'standalone',details:{received_event_ids:[91,92]}},
  {id:206,kind:'message_sent',run_id:'formal',details:{received_event_ids:[93,94]}},
  {id:207,kind:'turn_input',run_id:'formal'},
  {id:208,kind:'message_sent',run_id:'no-input'},
];
const meterEvents = [
  {id:50, kind:'intention_batch', status:'seen', details:{event_ids:['e1','e2','e3']}},
  {id:51, kind:'model_request', status:'returned', ms:250, details:{kind:'chat', input:80, cached:null, output:0, retry:true}},
  {id:52, kind:'vector_request', status:'failed', ms:11, details:{purpose:'query', count:3, retry:false}},
  {id:53, kind:'observation_script', status:'ok', ms:0, details:{mode:'trial', revision:2}},
  {id:54, kind:'observation_script', status:'ok', ms:1, details:{mode:'preview'}},
].map(e=>({...e, text:'PRIVATE_SENTINEL', details:{...e.details, fixtureOnly:'PRIVATE_SENTINEL'}}));
assert.equal(page.sourceLabel({kind:'message_sent',details:{where_key:'group:123'}}),'发送到 QQ · 群 123');
assert.equal(page.contentLabel('image'),'图片');
assert.match(source,/不在已加载窗口/);
assert.match(source,/truncated === true/);
assert.equal(source.includes('/work-scene/context'), false);
assert.doesNotMatch(shell.render('#task-monitor'), /task-monitor|TaskMonitor/, '旧入口走已有默认路由，不再注册任务状态');
assert.equal(page.nearBottom({scrollHeight:1000,scrollTop:600,clientHeight:400}),true);
assert.equal(page.nearBottom({scrollHeight:1000,scrollTop:550,clientHeight:400}),false);
assert.equal(page.nearBottom({scrollHeight:100,scrollTop:0,clientHeight:400}),true);
for (const value of [null, undefined, '', '12', NaN, Infinity, -1]) assert.equal(page.metric(value),'未知');
assert.equal(page.metric(0), '0');
assert.equal(page.metric(12.34,1), '12.3');
assert.equal(page.cachePercent(0), '0.0%');
assert.equal(page.cachePercent(.25), '25.0%');
{
  const {renderToStaticMarkup} = require('react-dom/server');
  const sample={attempts:1,failed:0,input:31,cached:12,output:5,elapsed_ms:2550,
    missing_input:0,missing_output:0,missing_cached:0};
  const render=usage=>renderToStaticMarkup(page.ModelUsage({usage,metrics:{tool_schemas:13,deferred_tools:203}}));
  assert.equal(render(undefined),'');
  assert.equal(render({}),'');
  const html=render({chat:sample,health:{...sample,missing_cached:1},PRIVATE_MARKER:sample});
  for(const text of ['2 次请求','输入 62','输出 10','聊天与工具轮','连通性体检','不完整','已展开 13','203 项可查']) assert.ok(html.includes(text),text);
  assert.doesNotMatch(html,/PRIVATE_MARKER/);
  assert.ok(render({notice:{...sample,missing_input:1}}).includes('输入 不完整'));
  const work = render({work:{...sample, attempts:3, failed:2, retries:1, missing_input:2, missing_output:1, missing_cached:3}});
  for (const text of ['3 次请求', '后台执行', '重试', '缺报', '2 / 1 / 3', '已报 31']) assert.ok(work.includes(text), text);
  assert.match(work, /后台执行<\/th><td>3<\/td><td>2<\/td><td>1<\/td>/);
  assert.match(html, /连通性体检<\/th><td>1<\/td><td>0<\/td><td>未知<\/td>/);
}
for (const value of [null,undefined,'0',NaN,Infinity,-1,1.1]) assert.equal(page.cachePercent(value),'未知');
assert.match(source,/if \(node && followBottom.current\) node.scrollTop = node.scrollHeight/);
assert.match(source,/onScroll=.*followBottom.current = nearBottom/);
assert.match(source,/disabled=\{manualRefreshing\}/);
assert.equal((source.match(/setManualRefreshing\(true\)/g)||[]).length,1);
assert.match(source,/kickRef.current = \(\) => \{\s*manualPending = true; setManualRefreshing\(true\)/);
assert.match(source,/await statusRead;\s*busyTick = false/);
assert.match(source,/setLive\(null\); setMetricsError/);
assert.match(source,/metric\(metrics.input_estimate\).*metric\(capacity.window\)/);
assert.match(source,/cachePercent\(metrics.cache_hit_ratio\)/);
// 不启动浏览器/服务：执行真实组件的 hooks，检查轮询与滚动行为。
async function checkComponent() {
  const slots = [], effects = [], layouts = [];
  let index = 0, scheduled, expire, pendingEvents, pendingStatus;
  const requests = [];
  const scroll = {scrollHeight:1000,scrollTop:0,clientHeight:400};
  const hooks = {
    useState(initial) { const i=index++; if (!(i in slots)) slots[i]=initial; return [slots[i],v=>{slots[i]=typeof v==='function'?v(slots[i]):v;}]; },
    useRef(initial) { const i=index++; return slots[i] ||= {current:initial}; },
    useEffect(fn) { effects.push(fn); },
    useLayoutEffect(fn) { layouts.push(fn); },
  };
  const mod = {exports:{}};
  const code = ts.transpileModule(source,{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.ReactJSX}}).outputText;
  new Function('exports','require','module',code)(mod.exports,id=>id==='react'?hooks:id==='../lib/api'?{api:{get:url=>new Promise((resolve,reject)=>{requests.push(url); if(url==='/work-scene/status') pendingStatus={resolve,reject}; else pendingEvents={resolve,reject};})},errText:String}:id==='../lib/format'?loadFile(path.join(__dirname,'../lib/format.ts')):id==='../components/ui'?{Btn:'button',Loading:'loading',Tag:'tag'}:id.endsWith('.css')?{}:require(id),mod);
  const find = (node, predicate) => {
    if (!node || typeof node!=='object') return;
    if (predicate(node)) return node;
    for (const child of [node.props?.children].flat(Infinity)) { const found=find(child,predicate); if(found) return found; }
  };
  const render = () => { index=0; effects.length=0; layouts.length=0; const tree=mod.exports.default(); find(tree,n=>n.props?.className==='work-scene-transcript').props.ref.current=scroll; return tree; };
  const button = tree=>find(tree,n=>n.type==='button');
  const flush = async () => { for(let i=0;i<8;i++) await Promise.resolve(); };
  global.window = {setTimeout(fn,ms){if(ms===POLL_MS){scheduled=fn;return 1;} expire=fn;return 2;},clearTimeout(id){if(id===1)scheduled=undefined;else expire=undefined;}};
  const thinking = tree=>find(tree,n=>n.props?.className==='work-scene-thinking').props['data-state'];
  let tree=render(); const cleanup=effects[0]();
  assert.equal(button(render()).props.disabled,false,'自动首次读取不改变刷新按钮');
  assert.equal(thinking(tree),'unknown');
  pendingStatus.resolve({model_activity:{in_flight:2,observed_ms:100000},activity:{server_now_ms:100000},metrics:{},capacity:{}}); pendingEvents.resolve({events:[...progressEvents,...meterEvents,...inputLinkEvents],next_after:208}); await flush();
  const {renderToStaticMarkup} = require('react-dom/server');
  const progressTree = render();
  for (const event of progressEvents) {
    const element = find(progressTree, n=>n.props?.ev?.id===event.id);
    const html = renderToStaticMarkup(element.type(element.props));
    for (const part of [progressCases[event.id-1][2], 'open_video', '源画面 0', '字幕部分 0', '程序内部进度', '群 demo', '执行上下文 progress-run']) assert.ok(html.includes(part), part);
    assert.doesNotMatch(html, /PRIVATE_SENTINEL|正在等待|已收到|已理解/);
  }
  const eventRow = id => {
    const element = find(progressTree, n=>n.props?.ev?.id===id);
    return element.type(element.props);
  };
  for (const [id, ...parts] of [
    [50,'意向批次','3 条事件','已见'],
    [51,'模型请求','聊天与工具轮','重试','已返回','输入 80','缓存 未知','输出 0','250 毫秒'],
    [52,'向量请求','查询','3 条文本','失败','11 毫秒'],
    [53,'观察脚本','合成试跑','成功','0 毫秒'],
    [54,'观察脚本','真实来源预览','成功','1 毫秒'],
  ]) {
    const html = renderToStaticMarkup(eventRow(id));
    for (const part of parts) assert.ok(html.includes(part), part);
    assert.doesNotMatch(html, /PRIVATE_SENTINEL/);
  }
  for (const [id, linkedId, missingId, group] of [[201,91,92,'prepare'],[203,93,94,'turn']]) {
    const row = eventRow(id);
    const html = renderToStaticMarkup(row);
    assert.ok(html.includes(`查看原消息 #${linkedId} QQ · 群 ${group}`), html);
    assert.ok(html.includes(`#${missingId} 不在已加载窗口`), html);
    assert.equal((html.match(/work-scene-link/g)||[]).length, 1);
    assert.equal((html.match(/不在已加载窗口/g)||[]).length, 1);
    global.document = {getElementById(target) {
      assert.equal(target, `runtime-event-${linkedId}`);
      return {scrollIntoView: options => assert.deepEqual(options, {block:'center'})};
    }};
    try { find(row, n=>n.props?.className==='work-scene-link').props.onClick(); }
    finally { delete global.document; }
  }
  for (const id of [91,93,202,204,205,206,207,208]) {
    const html = renderToStaticMarkup(eventRow(id));
    assert.doesNotMatch(html, /work-scene-link|查看原消息|不在已加载窗口|关联收件|没有已加载的真实关联/, `事件 ${id} 不应显示链接或占位`);
  }
  assert.equal(requests.filter(url=>url.includes('/work-scene/events?')).length,1,'一拍只请求一次，不逐页 drain 历史');
  assert.ok(requests.filter(url=>url.includes('/work-scene/events?')).every(url=>url.includes('latest=true')&&url.includes('limit=100')&&!url.includes('after=')),'事件请求只带 latest=true&limit=100');
  assert.equal(thinking(render()),'active');
  expire(); assert.equal(thinking(render()),'unknown','网络下一拍挂起也须过期');
  tree=render(); layouts.forEach(fn=>fn()); assert.equal(scroll.scrollTop,1000,'首次到最底');
  scroll.scrollTop=100; find(tree,n=>n.props?.className==='work-scene-transcript').props.onScroll({currentTarget:scroll});
  scheduled(); assert.equal(button(render()).props.disabled,false,'自动轮询不禁用刷新');
  button(render()).props.onClick(); assert.equal(button(render()).props.disabled,true,'手动刷新单独显示等待');
  pendingStatus.resolve({model_activity:{in_flight:0,observed_ms:100000},activity:{server_now_ms:100000},metrics:{running:true,cache_hit_ratio:0}}); pendingEvents.resolve({events:Array.from({length:150},(_,i)=>({id:i+2,ts_ms:i+2})),next_after:151}); await flush();
  assert.equal(thinking(render()),'idle','工具/整轮running不能假冒在途模型');
  // 整窗替换：150 条也只渲染最近 100（列表项是 EventRow 元素，按 ev.id 数），不再请求下一页。
  const ids = [];
  const collect = node => { if(!node||typeof node!=='object') return; if(node.props?.ev?.id!==undefined) ids.push(node.props.ev.id); for (const child of [node.props?.children].flat(Infinity)) collect(child); };
  collect(render());
  assert.equal(ids.length, MAX_KEEP, '整窗替换最多 100 条');
  assert.deepEqual(ids, Array.from({length:MAX_KEEP},(_,i)=>i+52), '只保留窗口内最新 100 条且按时间正序');
  assert.equal(requests.filter(url=>url.includes('/work-scene/events?')).length, 2, '满页也不再请求下一页');
  scroll.scrollHeight=1200; tree=render(); layouts.forEach(fn=>fn());
  assert.equal(scroll.scrollTop,100,'向上阅读不抢滚动'); assert.equal(button(tree).props.disabled,false);
  scroll.scrollTop=800; find(tree,n=>n.props?.className==='work-scene-transcript').props.onScroll({currentTarget:scroll});
  scheduled(); pendingStatus.reject(new Error('offline')); pendingEvents.resolve({events:[{id:3,ts_ms:3}],next_after:3}); await flush();
  scroll.scrollHeight=1400; tree=render(); layouts.forEach(fn=>fn()); assert.equal(scroll.scrollTop,1400,'返回底部后跟随追加');
  assert.ok(find(tree,n=>n.props?.role==='status' && String(n.props.children).includes('指标读取失败')),'指标失败不能阻断事件');
  assert.equal(thinking(tree),'unknown','请求失败立即停止动画');
  assert.equal(requests.filter(url=>url==='/work-scene/status').length,3,'每拍只有一个状态请求');
  assert.equal(requests.filter(url=>url.includes('/work-scene/events?')).length,3,'每拍只取一次最新窗口，不翻页');
  cleanup(); assert.equal(expire,undefined); assert.equal(scheduled,undefined);

  // 独立组件只响应手动操作，读目录和查编号不参与现场轮询。
  assert.equal(requests.length, 6);
  const entry = find(tree, n=>n.type?.name==='AutonomyPanel');
  assert.ok(entry, '运行现场缺少意向查询入口');
  slots.length=0;
  const panel = () => { index=0; return entry.type(entry.props); };
  const read = () => renderToStaticMarkup(panel()).replace(/<[^>]*>/g,'');
  const submit = () => { find(panel(), n=>n.type==='form').props.onSubmit({preventDefault(){}}); };
  const change = (name,value) => find(panel(), n=>n.props?.name===name).props.onChange({target:{value}});
  const click = label=>find(panel(), n=>n.type==='button' && n.props.children===label).props.onClick();
  const pathBase='/work-scene/autonomy', id='a'.repeat(32), other='b'.repeat(32);
  const totals={requests:1,failed:0,retries:0,input:80,cached:null,output:0,model_ms:250,vectors:2,vector_ms:19,scripts:1,script_ms:4};
  const base={totals, cutoff_ms:1735000000000, truncated:true};
  assert.equal(panel().type, 'details');
  assert.ok(!panel().props.open);
  assert.equal(requests.length, 6, '挂载不取意向');
  click('最近目录');
  assert.equal(requests.at(-1), pathBase);
  pendingEvents.resolve({...base, recent:[{id,revision:2,state:'paused',body:'PRIVATE_SENTINEL'}]});
  await flush();
  const directory=read();
  for (const part of [id,'已暂停','最近 20','全部执行','近 5 天','模型请求 1','缓存 未知','向量请求 2','观察脚本 1','250 毫秒','19 毫秒','4 毫秒']) assert.ok(directory.includes(part),part);
  assert.doesNotMatch(directory, /PRIVATE_SENTINEL/);
  click('查看');
  const selected=pathBase+'?intention_id='+id+'&revision=2';
  assert.equal(requests.at(-1),selected);
  const event={event_id:'e1',condition_id:'cond',status:'seen',disposition:'',batch_id:'batch',request_id:'req1',submitted_ms:1736000000000,shared_count:3,chat:true};
  const request={request_id:'req1',run_id:'run',kind:'chat',status:'returned',input:80,cached:null,output:0,ms:250,retry:false,direct:true};
  const action={event_id:1,run_id:'run',kind:'tool_result',tool:'send_demo',status:'ok',emitted:true,ms:10};
  const detail={...base, id,revision:2,current_revision:3, totals:{...totals,requests:2,failed:1,retries:1,input:null,output:null,model_ms:264},
    conditions:[{condition_id:'cond',kind:'event',spec:'PRIVATE_SENTINEL'}],
    events:[event,{...event,event_id:'e2',disposition:'none'},{...event,event_id:'e3',disposition:'reschedule'},
      {...event,event_id:'e4',status:'pending',request_id:'',batch_id:'',submitted_ms:null,shared_count:0}],
    jobs:[{observation_id:'obs',rule_revision:7,run_id:'job',status:'failed',elapsed_ms:37,event_id:'e1',condition_id:'cond'},
      {observation_id:'obs',rule_revision:7,run_id:'job2',status:'cancelled',elapsed_ms:12,event_id:'',condition_id:'cond'}],
    requests:[request,{...request,request_id:'req2',direct:false,status:'failed',input:null,output:null,ms:14,retry:true}],
    actions:[action,{...action,event_id:2,tool:'probe',status:'unknown',emitted:false},
      {...action,event_id:3,kind:'message_sent',tool:'',status:'unknown',emitted:false},
      {...action,event_id:4,kind:'vector_request',tool:'index',status:'failed',emitted:false},
      {...action,event_id:5,kind:'observation_script',tool:'scheduled',emitted:false}], snapshot:'PRIVATE_SENTINEL'};
  pendingEvents.resolve(detail); await flush();
  const evidence=read();
  for (const part of [id,'旧版 v2','当前 v3','最新 100','cond','obs','规则 v7','job','37 毫秒','已取消',
    '已见未表态','明确本次不行动','决定改期','待看','未交','聊天记录','batch','3 条事件','req1','req2',
    '直接交模','同执行','不分摊','不能相加','失败 1','重试 1','输入 未知','输出 0','send_demo','工具报告外发','结果未知','送达未知','索引','定时观察']) {
    assert.ok(evidence.includes(part),part);
  }
  assert.equal(evidence.match(/明确本次不行动/g)?.length,1);
  assert.doesNotMatch(evidence,/PRIVATE_SENTINEL|主动沉默|已读|反馈回执/);

  // 同批同请求：回执只显示在对应事件行，未关联的事件不替它推断发送状态。
  const stamp=1736000900000;
  const reports=[
    ['confirmed', /已发送.*不等于对方已读/],
    ['partial', /部分发送.*勿重发/],
    ['unknown', /发送结果不确定.*勿重发/],
    ['not_sent', /未发送/],
    ['sending', /发送结果不确定.*勿重发/],
    ['PRIVATE_SENTINEL', /发送结果不确定.*勿重发/],
  ];
  submit();
  pendingEvents.resolve({...detail,events:[event,...reports.map(([status],i)=>({
    ...event,event_id:'report-'+i,report_status:status,report_ms:stamp+i*60000,
    text:'PRIVATE_SENTINEL',to:'private:12345',
  }))]});
  await flush();
  const html=renderToStaticMarkup(panel());
  assert.doesNotMatch(html,/PRIVATE_SENTINEL|private:12345|sending/);
  const lines=Array.from(html.matchAll(/<li>(.*?)<\/li>/g), m=>m[1].replace(/<[^>]*>/g,''));
  assert.doesNotMatch(lines.find(line=>line.includes('已见未表态') && line.includes('事件 e1')), /反馈回执/);
  const format=loadFile(path.join(__dirname,'../lib/format.ts'));
  reports.forEach(([,expected],i)=>{
    const line=lines.find(line=>line.includes('事件 report-'+i));
    assert.match(line,/已见未表态.*反馈回执/);
    assert.match(line,expected);
    assert.ok(line.includes(format.ts(stamp+i*60000)),line);
  });
  submit(); assert.equal(requests.at(-1),selected,'重查同一版');
  assert.doesNotMatch(read(),/req1/,'重查期间不可继续显示旧结果');
  const late=pendingEvents;
  change('intention_id',other);
  change('revision','');
  submit();
  assert.equal(requests.at(-1),pathBase+'?intention_id='+other);
  pendingEvents.resolve({...base,id:other,revision:1,current_revision:1,truncated:false,conditions:[],events:[],jobs:[],requests:[],actions:[],
    totals:{requests:0,failed:0,retries:0,input:null,cached:null,output:null,model_ms:0,vectors:0,vector_ms:0,scripts:0,script_ms:0}});
  await flush();
  late.resolve(detail); await flush();
  const empty=read();
  for (const part of [other,'当前 v1','没有触发记录','模型请求 0','输入 未知','动作未知']) assert.ok(empty.includes(part),part);
  assert.doesNotMatch(empty,/req1|已见|明确本次不行动|最新 100/,'迟到的旧版不覆盖新编号');
  change('revision','3');
  assert.doesNotMatch(read(),/当前 v1/,'修改版本即清空详情');
  submit();
  pendingEvents.reject(new Error('PRIVATE_SENTINEL')); await flush();
  assert.match(read(), /查询失败/);
  assert.doesNotMatch(read(), /PRIVATE_SENTINEL|没有触发记录/);
  submit(); pendingEvents.resolve(detail); await flush();
  assert.match(read(), /查询失败/, '不能把其他编号的详情当作当前查询');
  submit();
  const historical={...event,batch_id:'earlier',request_id:'expired',submitted_ms:1734000000000,shared_count:1};
  pendingEvents.resolve({...detail,id:other,revision:3,events:[
    {...historical,status:'unknown'}, {...historical,event_id:'earlier-2',disposition:'unknown'}]});
  await flush();
  const old=read();
  assert.match(old, /提交结果未知/);
  assert.match(old, /已见 · 处置未知/);
  assert.match(old, /超出计量范围/);
  assert.doesNotMatch(old, /明确本次不行动|已见未表态/);

  // 手动刷新中离开：旧的动画到期计时器和请求已终止，重入首拍必须重置两项。
  slots.length=0;
  render();
  const hide=effects[0]();
  button(render()).props.onClick();
  pendingStatus.resolve({model_activity:{in_flight:1,observed_ms:100000},activity:{server_now_ms:100000}});
  await flush();
  assert.equal(thinking(render()),'active');
  assert.equal(button(render()).props.disabled,true);
  const previous=pendingEvents;
  hide();
  assert.equal(expire,undefined);
  render();
  const leave=effects[0]();
  assert.equal(thinking(render()),'unknown','重入时不能继续展示上一次在途读数');
  assert.equal(button(render()).props.disabled,false,'重入时不得卡在刷新中');
  previous.resolve({events:[]}); await flush();
  assert.equal(scheduled,undefined,'旧请求不能启动后台轮询');
  leave(); delete global.window;
}
checkComponent().then(()=>console.log('WorkScene: PASS (read-only, latest-window replace/100 cap, cross-run pairing, received links, unknown states, component bottom-follow/manual-refresh/metrics failure, real metric formatting, removed navigation, manual autonomy evidence/versions/stale results)')).catch(error=>{console.error(error);process.exitCode=1;});
