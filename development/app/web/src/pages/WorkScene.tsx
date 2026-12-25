/** 运行现场：只读真实记录；不创建任务、不授权、不发送消息。 */
import { type ReactNode, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { api, errText } from '../lib/api';
import { Btn, Loading, Tag } from '../components/ui';
import { arr, num, ts } from '../lib/format';
import './WorkScene.css';

export type Row = Record<string, any>;
export function groupOutcomeText(data?: Row | null): string {
  if (!data || !['sample', 'groups', 'unseen', 'no_reply', 'failed'].every(
    k => Number.isSafeInteger(data[k]) && data[k] >= 0)) return '';
  return `最近 ${data.sample} 条入箱中，群消息 ${data.groups} 条 · 未展示 ${data.unseen} · 主动沉默 ${data.no_reply} · 处理失败 ${data.failed}`;
}
export type Tone = 'ok' | 'bad' | 'warn' | 'plain';

/** 轮询间隔：读完这一拍再 setTimeout 排下一拍，不在上一拍没回来时叠请求。 */
export const POLL_MS = 2000;
export const MODEL_ACTIVITY_TTL_MS = 5000;
export type ThinkingState = 'active' | 'idle' | 'unknown';
/** 只认本进程真实 HTTP 在途快照；整轮 running、目标和旧事件都不能替代。 */
export function thinkingState(activity: Row | null | undefined, serverNow: unknown): ThinkingState {
  if (!activity || !Number.isSafeInteger(activity.in_flight) || activity.in_flight < 0 ||
      !Number.isSafeInteger(activity.observed_ms) || activity.observed_ms <= 0 ||
      typeof serverNow !== 'number' || !Number.isSafeInteger(serverNow) || serverNow <= 0 ||
      Math.abs(serverNow - activity.observed_ms) >= MODEL_ACTIVITY_TTL_MS) return 'unknown';
  return activity.in_flight > 0 ? 'active' : 'idle';
}
/** 接口一次最多送 100 条；页面也只留最新 100 条，进入即看最新，不逐页翻历史。 */
export const PAGE_LIMIT = 100;
/** 页面上最多留最近 100 条，更早的明确说「没显示」，不假装还在。 */
export const MAX_KEEP = 100;

/** 已知事件类型；其他类型原样显示，不替它编含义。 */
const KIND_LABEL: Record<string, string> = {
  message_received: '收到消息',
  input_prepare: '消息进入准备阶段',
  turn_input: '消息进入执行上下文',
  message_sent: '发送记录',
  tool_start: '工具开始',
  tool_result: '工具回执',
  progress: '进度',
  context_compressed: '上下文压缩',
  subagent_message: '子代理消息',
  intention_batch: '意向批次',
  model_request: '模型请求',
  vector_request: '向量请求',
  observation_script: '观察脚本',
};

export function eventsQuery(limit = PAGE_LIMIT): string {
  return `/work-scene/events?latest=true&limit=${encodeURIComponent(String(limit))}`;
}

/** 事件的唯一记号；拿不到合法 id 的行直接丢，不能让它污染游标或去重。 */
export function idOf(ev: Row): number | null {
  const raw = ev?.['id'];
  if (typeof raw !== 'number' && typeof raw !== 'string') return null;
  if (String(raw).trim() === '') return null;
  const n = Number(raw);
  return Number.isFinite(n) ? n : null;
}

/** 最新窗口：按 id 去重、按 id 升序（时间顺序），只留最近 max 条。 */
export function mergeEvents(prev: Row[], incoming: Row[], max = MAX_KEEP): { events: Row[]; dropped: number } {
  const seen = new Set<number>();
  const all: Row[] = [];
  for (const ev of [...prev, ...incoming]) {
    const id = idOf(ev);
    if (id === null || seen.has(id)) continue;
    seen.add(id);
    all.push(ev);
  }
  all.sort((a, b) => (idOf(a) ?? 0) - (idOf(b) ?? 0));
  const dropped = Math.max(0, all.length - max);
  return { events: dropped ? all.slice(dropped) : all, dropped };
}

export function callKey(ev: Row): string {
  return ev.call_id ? JSON.stringify([String(ev.run_id ?? ''), String(ev.call_id)]) : '';
}

/** (run_id, call_id) → 回执，跨回合不配对。 */
export function resultMap(events: Row[]): Map<string, Row> {
  const map = new Map<string, Row>();
  for (const ev of events) {
    if (String(ev?.['kind'] ?? '') !== 'tool_result') continue;
    const call = callKey(ev);
    if (call) map.set(call, ev);
  }
  return map;
}

/** 回执结论：只把明确写成功的算成功；不认识的写法一律「未判定」，不给绿灯。 */
export function resultOutcome(status: unknown): { tone: Tone; label: string } {
  const s = String(status ?? '').trim().toLowerCase();
  if (s === 'ok' || s === 'success' || s === 'succeeded' || s === '成功') return { tone: 'ok', label: '成功' };
  if (s === '') return { tone: 'warn', label: '回执没写状态' };
  if (/fail|error|timeout|cancel|abort|失败|出错|超时|取消|拒绝|denied/.test(s)) return { tone: 'bad', label: '失败' };
  return { tone: 'warn', label: s === 'unknown' ? '结果未知' : `未判定（${s}）` };
}

/** 只有开始回执、没有对应结果回执的调用：可能服务中断，不能判成功也不能判失败。 */
export function pendingStarts(events: Row[]): Row[] {
  const results = resultMap(events);
  return events.filter((ev) => String(ev?.['kind'] ?? '') === 'tool_start' && !results.has(callKey(ev)));
}

/** 筛选下拉的选项：现留着的事件里出现过的 run_id，加上当前选中的那个（别让它因为翻页消失）。 */
export function runsOf(events: Row[], current = ''): string[] {
  const set = new Set<string>();
  for (const ev of events) {
    const run = String(ev?.['run_id'] ?? '');
    if (run) set.add(run);
  }
  if (current) set.add(current);
  return [...set].sort();
}

export function kindLabel(kind: unknown): string {
  const k = String(kind ?? '');
  return KIND_LABEL[k] || k || '未知事件';
}

export function kindTone(kind: unknown): Tone {
  const k = String(kind ?? '');
  return k === 'tool_start' || k === 'context_compressed' ? 'warn' : 'plain';
}

export function msText(ms: unknown): string {
  const n = num(ms, NaN);
  if (!Number.isFinite(n) || n <= 0) return '';
  return n < 1000 ? `${Math.round(n)} 毫秒` : `${(n / 1000).toFixed(n < 10000 ? 1 : 0)} 秒`;
}

/** 后端还没加载这个接口时是 404：要明说更新后端，不能说「没有事件」。 */
export function missingEndpoint(msg: string): boolean {
  return /404|not found/i.test(msg);
}


export function timeline(events: Row[]): Row[] {
  const starts = new Set(events.filter(e => e.kind === 'tool_start').map(callKey).filter(Boolean));
  return events.filter(e => e.kind !== 'tool_result' || !starts.has(callKey(e)))
    .sort((a, b) => Number(a.ts_ms || 0) - Number(b.ts_ms || 0) || Number(a.id || 0) - Number(b.id || 0));
}
export function eventDetails(ev: Row): Row {
  return ev.details && typeof ev.details === 'object' && !Array.isArray(ev.details) ? ev.details : {};
}
export function sendOutcome(status: unknown): { tone: Tone; label: string } {
  const labels: Record<string, string> = { confirmed: '发送已确认', not_sent: '未发送', rejected: '发送被拒绝', unknown: '送达未知', blocked: '发送已阻止' };
  const key = String(status || '');
  return { tone: key === 'confirmed' ? 'ok' : key === 'rejected' ? 'bad' : 'warn', label: labels[key] || '发送状态未知' };
}
export function linkedIds(ev: Row): number[] {
  return arr<unknown>(eventDetails(ev).received_event_ids).filter((id): id is number => typeof id === 'number' && Number.isSafeInteger(id) && id > 0);
}
/** 仅解释白名单进度字段。 */
function progressText(ev: Row): string {
  const d = eventDetails(ev);
  if (d.phase === 'file_material') {
    return `文件材料 · 合并 ${metric(d.merged_lines)} 行为 ${metric(d.shown_lines)} 行 · 保留搜索位置 ${metric(d.search_hits)} 处 · ${metric(d.files)} 个文件`;
  }
  if (d.phase === 'video_sampling') {
    const stage = label({ cache: '检查缓存', cache_hit: '复用缓存', metadata: '视频信息与字幕', download: '下载视频',
      copy: '读取本地视频', probe: '探测媒体', asr: '语音转写', scenes: '分析分镜', frames: '抽取画面', save: '保存材料' }, d.stage);
    const state = label({ running: '处理中', completed: '已返回', failed: '未完成' }, ev.status);
    const count = typeof d.total === 'number' && d.total > 0 ? ` · ${metric(d.done)}/${metric(d.total)}${d.stage === 'asr' ? ' 段' : ' 帧'}` : '';
    return `视频取材 · ${stage} · ${state}${count} · 累计 ${elapsed(ev.ms)}`;
  }
  const phases: Record<string, string> = { video_material: '视频材料', model_callable_submission: '模型调用提交', model_callable_return: '模型调用返回' };
  const states: Record<string, string> = {
    'video_material:generated': '材料已生成',
    'video_material:assembled': '材料已组装',
    'video_material:failed': '材料处理失败',
    'video_material:replaced': '前批材料已被替换',
    'model_callable_submission:submitted': '模型调用已提交',
    'model_callable_submission:not_submitted': '未提交模型调用',
    'model_callable_return:completed': '模型调用已返回',
    'model_callable_return:failed': '模型调用失败',
  };
  const stages: Record<string, string> = { generation: '材料生成', assembly: '材料组装', llm: '模型调用', thought: '模型思考', turn_ended: '本轮结束', stopped: '已停止', context_budget: '上下文预算限制', unknown_send: '发送结果未知', no_reply: '无回复', round_limit: '轮次上限' };
  const phase = typeof d.phase === 'string' && typeof phases[d.phase] === 'string' ? phases[d.phase] : '未提供阶段（或未知）';
  const stage = typeof d.stage === 'string' && typeof stages[d.stage] === 'string' ? stages[d.stage] : '';
  const state = typeof d.phase === 'string' && typeof ev.status === 'string' ? states[`${d.phase}:${ev.status}`] : '';
  const parts = [typeof ev.tool === 'string' && ev.tool.trim() ? ev.tool : '未提供工具', phase, state || '未提供状态（或未知）', stage];
  for (const [key, label] of [['source_frames', '源画面'], ['source_subtitles', '源字幕'], ['image_parts', '图片部分'], ['subtitle_parts', '字幕部分']]) {
    if (typeof d[key] === 'number' && Number.isSafeInteger(d[key]) && d[key] >= 0) parts.push(`${label} ${d[key]}`);
  }
  return parts.filter(Boolean).join(' · ');
}
// 计量事件和按需查询用同一口径；只解释已知枚举和数值，不展开正文或原始 details。
function label(names: Record<string, string>, key: unknown, fallback = '未知'): string {
  return typeof key === 'string' && Object.hasOwn(names, key) ? names[key] : fallback;
}
function elapsed(ms: unknown): string {
  const value = metric(ms);
  return value === '未知' ? '耗时未知' : value + ' 毫秒';
}
function tokens(row: Row): string {
  return `输入 ${metric(row.input)} · 其中缓存 ${metric(row.cached)} · 输出 ${metric(row.output)}`;
}
const httpStates = { returned: '已返回', failed: '失败' };
const vectorKinds = { query: '查询', index: '索引', other: '其他' };
const scriptModes = { scheduled: '定时观察', trial: '合成试跑', preview: '真实来源预览' };
const requestFailures = {
  read_timeout: '读取超时', connect_timeout: '连接超时', write_timeout: '写入超时', pool_timeout: '等待连接超时',
  read_error: '读取连接异常', connect_error: '连接失败', write_error: '写入连接异常',
  remote_protocol: '对端协议异常或提前断开', proxy: '代理连接异常', transport: '传输异常',
  invalid_json: '响应不是有效 JSON', invalid_response: '响应格式或内容无效', http: 'HTTP 错误',
};
function requestFailure(row: Row): string {
  const status = row.http_status;
  if (row.failure === 'http' && Number.isInteger(status) && status >= 400 && status <= 599) {
    const reason = label({'401':'认证失败','403':'访问被拒绝','429':'限流','502':'网关错误',
      '503':'服务不可用','504':'网关超时'}, String(status), '');
    return reason ? `HTTP ${status}（${reason}）` : `HTTP ${status}`;
  }
  const reason = label(requestFailures, row.failure, '未记录原因');
  const phase = label({read_timeout:'读取',read_error:'读取',remote_protocol:'读取',write_timeout:'写入',
    write_error:'写入',connect_error:'连接',connect_timeout:'连接',pool_timeout:'等待连接'}, row.failure, '');
  const ms = row.limit_ms;
  return phase && Number.isSafeInteger(ms) && ms > 0 ? `${reason}（${phase}时限 ${ms / 1000} 秒）` : reason;
}
function requestText(row: Row, status: unknown, ms: unknown): string {
  const purpose = usageKinds.find(([key]) => key === row.kind)?.[1] ?? '用途未知';
  const failed = status === 'failed';
  const missing = row.input == null && row.output == null && row.cached == null;
  return [purpose, row.retry === true && '重试', label(httpStates, status), failed && requestFailure(row),
    failed && missing ? '用量未返回' : tokens(row), elapsed(ms)].filter(Boolean).join(' · ');
}
export function eventText(ev: Row): string {
  const d = eventDetails(ev);
  if (ev.kind === 'model_request') return requestText(d, ev.status, ev.ms);
  if (ev.kind === 'vector_request') return [label(vectorKinds, d.purpose), metric(d.count) + ' 条文本',
    d.retry === true && '重试', label(httpStates, ev.status), elapsed(ev.ms)].filter(Boolean).join(' · ');
  if (ev.kind === 'observation_script') return [label(scriptModes, d.mode), d.revision > 0 && '意向 v' + metric(d.revision),
    label({ok: '成功', failed: '失败'}, ev.status), elapsed(ev.ms)].filter(Boolean).join(' · ');
  if (ev.kind === 'intention_batch') {
    const status = label({ seen: '已见', pending: '待看（未交）', unknown: '提交结果未知', prepare_failed: '准备失败',
      release_failed: '释放失败', begin_failed: '提交准备失败', settlement_failed: '结算失败' }, ev.status);
    return Array.isArray(d.event_ids) ? `${status} · ${d.event_ids.length} 条事件` : status;
  }
  if (d.content_unavailable === true) return '内容不可用（原记录未提供正文）';
  if (ev.kind === 'message_sent' && ev.status === 'blocked') return '发送被阻止，未展示候选正文。';
  const text = String(ev.text || '');
  if (ev.kind === 'progress' && ev.status === 'failed' && eventDetails(ev).stage === 'thought') {
    if (text === 'llm_rate_limit') return '模型服务限流（HTTP 429）';
    if (text === 'llm') return '模型调用失败';
  }
  return ev.kind === 'progress' && !text.trim() ? progressText(ev) : text;
}
export function sourceLabel(ev: Row): string {
  if (['model_request', 'vector_request', 'observation_script', 'intention_batch'].includes(ev.kind)) return '程序内部记录';
  const d = eventDetails(ev);
  const where = typeof d.where_key === 'string' && d.where_key ? d.where_key : '';
  const address = where.replace(/^group:/, '群 ').replace(/^private:/, '私聊 ');
  if (ev.kind === 'progress' && !d.source) return '程序内部进度' + (where ? ' · ' + address : '');
  if (ev.kind === 'message_sent') return where ? '发送到 QQ · ' + address : '发送目标未知';
  const source = d.source === 'qq' ? 'QQ' : d.source === 'untrusted' ? '非可信来源（不能视作真人 QQ）' : '来源未标明';
  return where ? source + ' · ' + address + (d.name ? ' · ' + String(d.name) : '') + (d.uid ? '（' + String(d.uid) + '）' : '') : '来源未知（事件未记录来源）';
}
export function contentLabel(value: unknown): string {
  return ({text:'文字',mixed:'混合消息',image:'图片',file:'文件'} as Record<string,string>)[String(value)] || String(value || '类型未知');
}
function EventRow({ ev, results, events }: { ev: Row; results: Map<string, Row>; events: Row[] }) {
  const kind = String(ev.kind ?? '');
  const result = kind === 'tool_start' ? results.get(callKey(ev)) : undefined;
  const outcome = resultOutcome((result || ev).status);
  const inputs = kind === 'turn_input' || kind === 'input_prepare' ? linkedIds(ev) : [];
  const detail = (row: Row) => <><div className="work-scene-time">{ts(row.ts_ms)} · {kindLabel(row.kind)} · {row.status || '未提供状态'} {msText(row.ms)}</div>{eventText(row) && <div className="work-scene-text">{eventText(row)}</div>}{eventDetails(row).truncated === true && <Tag tone="warn">摘要已截断</Tag>}</>;
  return <article id={`runtime-event-${ev.id}`} className="work-scene-event" data-kind={kind || 'unknown'}>
    {kind === 'tool_start' || kind === 'tool_result' ? <details><summary>
      <span className="work-scene-time">{ts(ev.ts_ms)}</span> <b>{ev.tool || '工具'}</b> <Tag tone={kind === 'tool_start' && !result ? 'warn' : outcome.tone}>{kind === 'tool_start' && !result ? '无回执' : outcome.label}</Tag>
      {eventDetails(result || ev).emitted === true && <Tag>工具报告外发</Tag>}
      <span className="work-scene-summary">{eventText(result || ev) || kindLabel(kind)}</span>
    </summary>{detail(ev)}{result && detail(result)}<div className="work-scene-meta">执行上下文 {ev.run_id || '未知'} · 调用 {ev.call_id || '未知'}{!result && kind === 'tool_start' ? ' · 没有回执的调用不能判定成功或失败' : ''}</div></details>
    : <><div className="work-scene-event-head"><span className="work-scene-time">{ts(ev.ts_ms)}</span><Tag tone={kindTone(kind)}>{kindLabel(kind)}</Tag>{kind === 'message_sent' && <Tag tone={sendOutcome(ev.status).tone}>{sendOutcome(ev.status).label}</Tag>}</div><div className="work-scene-text">{eventText(ev)}</div>{eventDetails(ev).truncated === true && <Tag tone="warn">摘要已截断</Tag>}</>}
    {inputs.length > 0 && <div className="work-scene-meta">{inputs.map(id => {
      const received = events.find(row => row.id === id && row.kind === 'message_received');
      return received ? <button className="work-scene-link" key={id} onClick={() => document.getElementById(`runtime-event-${id}`)?.scrollIntoView({block:'center'})}>查看原消息 #{id} {sourceLabel(received)}</button> : <span key={id}>#{id} 不在已加载窗口 </span>;
    })}</div>}
    <div className="work-scene-meta">{sourceLabel(ev)}{eventDetails(ev).content_type ? ' · ' + contentLabel(eventDetails(ev).content_type) : ''}{ev.run_id ? ' · 执行上下文 ' + String(ev.run_id) : ''}{ev.parent_id ? ' · 父上下文 ' + String(ev.parent_id) : ''}</div>
  </article>;
}

// 与运行设置一致：缺失、null 和非数值不能当成 0。
export function metric(value: unknown, digits = 0): string {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value.toFixed(digits) : '未知';
}
export function cachePercent(value: unknown): string {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 1 ? (value * 100).toFixed(1) + '%' : '未知';
}

const usageKinds = [
  ['notice', '收件提醒与预览'], ['chat', '聊天与工具轮'], ['work', '后台执行'],
  ['impression', '记忆印象'], ['health', '连通性体检'], ['other', '其他模型请求'],
] as const;

export function ModelUsage({ usage, metrics }: { usage?: Row; metrics: Row }) {
  if (!usage) return null; // 旧后端没有这些指标，不能填成零。
  const active = usageKinds.filter(([key]) => usage[key]?.attempts > 0);
  if (!active.length) return null;
  const count = (key: string) => active.reduce((n, [kind]) =>
    Number.isFinite(usage[kind][key]) ? n + usage[kind][key] : NaN, 0);
  const tokens = (row: Row, key: string) => {
    const missing = row['missing_' + key];
    if (missing === 0) return metric(row[key]);
    return missing > 0 && missing < row.attempts ? '不完整（已报 ' + metric(row[key]) + '）' : '不完整';
  };
  const total = Object.fromEntries(['attempts', 'failed', 'retries', 'input', 'cached', 'output', 'elapsed_ms',
    'missing_input', 'missing_output', 'missing_cached'].map(key => [key, count(key)]));
  const cells = (label: string, row: Row) => <tr key={label}>
    <th scope="row">{label}</th><td>{metric(row.attempts)}</td><td>{metric(row.failed)}</td>
    <td>{metric(row.retries)}</td>
    <td>{tokens(row, 'input')}</td><td>{tokens(row, 'cached')}</td><td>{tokens(row, 'output')}</td>
    <td>{[row.missing_input, row.missing_output, row.missing_cached].map(n => metric(n)).join(' / ')}</td>
    <td>{metric(row.elapsed_ms / 1000, 1)}</td>
  </tr>;
  return <details className="work-scene-usage">
    <summary>本次启动 · 模型用量　{metric(total.attempts)} 次请求 · 输入 {tokens(total, 'input')} · 输出 {tokens(total, 'output')}</summary>
    <table aria-label="模型用量明细">
      <thead><tr>{['用途','请求','失败','重试','输入','其中缓存','输出','缺报（入 / 出 / 缓存）','耗时 (秒)'].map(s => <th key={s}>{s}</th>)}</tr></thead>
      <tbody>{active.map(([key, label]) => cells(label, usage[key]))}</tbody>
      <tfoot>{cells('合计', total)}</tfoot>
    </table>
    {metrics.deferred_tools > 0 && <p>最近请求：已展开 {metric(metrics.tool_schemas)} 项工具，另有 {metric(metrics.deferred_tools)} 项可查。</p>}
    <p>按本次启动后已结束的请求统计，含重试。无法归属单个任务的并发、跨窗或共享请求仅计入这里。缓存已含在输入中，缺报按请求次数另列。耗时为请求累计，不是回复等待时间。非套餐账单。</p>
  </details>;
}

function decision(event: Row): string {
  if (event.status === 'seen') {
    return label({ '': '已见未表态', none: '已见 · 明确本次不行动', continue: '已见 · 决定继续',
      reschedule: '已见 · 决定改期', close: '已见 · 决定结束' }, event.disposition, '已见 · 处置未知');
  }
  return label({ pending: '待看（未交）', claimed: event.submitted_ms ? '已领取，提交待确认' : '已领取（未交）',
    invalid: '已失效', unknown: '提交结果未知' }, event.status);
}

const reportStates = {
  confirmed: '已发送（不等于对方已读）',
  partial: '部分发送，请核对，勿重发',
  not_sent: '未发送',
};

function actionText(row: Row): string {
  switch (row.kind) {
    case 'tool_result': return `工具 ${row.tool || '未知'} · ${resultOutcome(row.status).label}` +
      (row.emitted === true ? ' · 工具报告外发' : '');
    case 'message_sent': return sendOutcome(row.status).label;
    case 'vector_request': return `向量请求 · ${label(vectorKinds, row.tool)} · ${label(httpStates, row.status)}`;
    case 'observation_script': return `观察脚本 · ${label(scriptModes, row.tool)} · ${resultOutcome(row.status).label}`;
    default: return '动作未知';
  }
}

function AutonomyDetail({ data }: { data: Row }) {
  const list = (title: string, rows: Row[], empty: string, render: (row: Row) => ReactNode) =>
    rows.length ? <details>
      <summary>{title} · {rows.length} 条</summary>
      <ul>{rows.map((row, i) => <li key={i}>{render(row)}</li>)}</ul>
    </details> : <p>{title} · {empty}</p>;
  return <>
    {data.events.some((row: Row) => row.status === 'seen') && <p>已见只表示交给模型，决定不等于执行。</p>}
    {(data.requests.length > 0 || data.actions.length > 0) && <p>同执行的请求和动作不一定专属本项。工具外发不代表对方看过，没有普通正文也不等于沉默。</p>}
    {data.truncated && <Tag tone="warn">部分列表只列最新 100 条，计量仍按近 5 天</Tag>}
    {list('触发条件', data.conditions, '本版无条件记录', row => <>
      {label({time:'约定时间', person:'遇见某人', context:'聊起某事', event:'出现事件', absence:'到期未观察到'}, row.kind)}
      {' · 条件 '}<code>{row.condition_id}</code>
    </>)}
    {list('观察作业', data.jobs, '无作业记录', row => <>
      <strong>{label({running:'运行中', baseline:'已建基线', initial:'首次结果', changed:'有变化',
        unchanged:'未变化', stale:'结果过期', cancelled:'已取消', failed:'失败', unknown:'结果未知'}, row.status)}</strong>
      {' · '}{elapsed(row.elapsed_ms)} · 观察 <code>{row.observation_id}</code> · 规则 v{metric(row.rule_revision)}
      {' · 作业 '}<code>{row.run_id}</code> · 条件 <code>{row.condition_id}</code>
      {row.event_id && <> · 事件 <code>{row.event_id}</code></>}
    </>)}
    {list('事件与处置', data.events, '没有触发记录', row => <>
      <strong>{decision(row)}</strong>{row.chat && ' · 聊天记录'}
      {' · 事件 '}<code>{row.event_id}</code> · 条件 <code>{row.condition_id}</code>
      {row.batch_id && <> · 批次 <code>{row.batch_id}</code></>}
      {row.submitted_ms != null && <> · 提交标记 {ts(row.submitted_ms)}{row.submitted_ms < data.cutoff_ms && '（提交时间超出计量范围）'}</>}
      {row.request_id && <> · 请求 <code>{row.request_id}</code></>}
      {row.shared_count > 1 && <> · 同批同请求提交 {metric(row.shared_count)} 条事件（含本条）</>}
      {row.report_status != null && <> · 反馈回执（{ts(row.report_ms)}）：
        <strong>{label(reportStates, row.report_status, '发送结果不确定，请核对，勿重发')}</strong>
      </>}
    </>)}
    {list('模型请求', data.requests, '近 5 天无关联计量，提交号不代表有用量记录', row => <>
      <strong>{row.direct === true ? '直接交模' : '同执行关联'}</strong> · {requestText(row, row.status, row.ms)}
      {' · 请求 '}<code>{row.request_id}</code> · 执行 <code>{row.run_id}</code>
    </>)}
    {list('关联动作与回执', data.actions, '近 5 天无关联记录，动作未知', row => <>
      <strong>{actionText(row)}</strong> · {elapsed(row.ms)} · 工作事件 #{row.event_id} · 执行 <code>{row.run_id}</code>
    </>)}
  </>;
}

/** 手动快照与两秒轮询分开。改输入或重查即作废旧结果，包括还在路上的响应。 */
function AutonomyPanel() {
  const [id, setId] = useState('');
  const [revision, setRevision] = useState('');
  const [data, setData] = useState<Row | null>(null);
  const [notice, setNotice] = useState('');
  const sequence = useRef(0);
  function edit(key: string, version: string) {
    sequence.current++;
    setId(key); setRevision(version); setData(null); setNotice('');
  }
  async function query(key = '', version = '') {
    edit(key, version);
    const ticket = sequence.current;
    setNotice('查询中…');
    const params = new URLSearchParams();
    if (key) params.set('intention_id', key);
    if (version) params.set('revision', version);
    try {
      const body = await api.get<Row>('/work-scene/autonomy' + (key ? '?' + params : ''));
      if (ticket !== sequence.current) return;
      if (key ? body?.id !== key || (version && String(body.revision) !== version) : !Array.isArray(body?.recent)) {
        setNotice('查询失败：返回的记录与查询不符。');
        return;
      }
      setData(body); setNotice('');
    } catch {
      if (ticket === sequence.current) setNotice('查询失败，请检查编号、版本或后端接口。');
    }
  }
  const total = data?.totals ?? {};
  return <details className="work-scene-usage work-scene-autonomy">
    <summary>意向追踪 · 手动查询</summary>
    <form className="work-scene-actions" onSubmit={e => { e.preventDefault(); if (id.trim()) void query(id.trim(), revision.trim()); }}>
      <button type="button" onClick={() => void query()}>最近目录</button>
      <label>意向编号 <input name="intention_id" value={id} onChange={e => edit(e.target.value, revision)} /></label>
      <label>版本 <input name="revision" inputMode="numeric" pattern="[1-9][0-9]*" placeholder="留空查当前" value={revision} onChange={e => edit(id, e.target.value)} /></label>
      <button type="submit" className="primary" disabled={!id.trim()}>{data?.id ? '重新查询' : '查询'}</button>
    </form>
    {notice && <p role="status">{notice}</p>}
    {data && <>
      <strong>{data.id ? <>意向 <code>{data.id}</code> · {data.revision === data.current_revision
        ? `当前 v${data.revision}` : `旧版 v${data.revision}（当前 v${data.current_revision}）`}关联执行</> : '全部执行来源'}</strong>
      {' · 近 5 天已记录（'}{ts(data.cutoff_ms)} 起）
      <div>模型请求 {metric(total.requests)} 次 · 失败 {metric(total.failed)} · 重试 {metric(total.retries)} · {tokens(total)} · {elapsed(total.model_ms)}</div>
      <div>向量请求 {metric(total.vectors)} 次 · {elapsed(total.vector_ms)}　观察脚本 {metric(total.scripts)} 次（含合成试跑）· {elapsed(total.script_ms)}</div>
      <p>模型请求按编号去重，用量单位为 token，缺报为未知。共享请求不分摊，多项不能相加。0 次只表示没有记录，不代表没做。非账单。</p>
      {data.id ? <AutonomyDetail data={data} /> : <>
        <strong>最近修改{data.truncated ? ' · 仅列最近 20 项' : ''}</strong>
        {!data.recent.length && <p>暂无意向编号</p>}
        <ul>{data.recent.map((row: Row) => <li key={row.id}>
          <code>{row.id}</code> · v{row.revision} · {label({active:'进行中', paused:'已暂停', closed:'已结束'}, row.state)}{' '}
          <button type="button" onClick={() => void query(row.id, String(row.revision))}>查看</button>
        </li>)}</ul>
      </>}
    </>}
  </details>;
}

export function nearBottom(node: { scrollHeight: number; scrollTop: number; clientHeight: number }): boolean {
  return node.scrollHeight - node.scrollTop - node.clientHeight <= 48;
}

export default function WorkScene() {
  const [events, setEvents] = useState<Row[]>([]);
  const [err, setErr] = useState('');
  const [lastOk, setLastOk] = useState(0);
  const [live, setLive] = useState<Row | null>(null);
  const [metricsError, setMetricsError] = useState('');
  const [thinking, setThinking] = useState<ThinkingState>('unknown');
  const [manualRefreshing, setManualRefreshing] = useState(false);
  const transcriptRef = useRef<HTMLDivElement>(null);
  const followBottom = useRef(true);
  const [ready, setReady] = useState(false);
  const kickRef = useRef<() => void>(() => {});
  useEffect(() => {
    // Activity 隐藏时已经断开到期计时器和手动刷新，新一拍只认本轮读数。
    setThinking('unknown');
    setManualRefreshing(false);
    let alive = true;
    let timer: number | undefined;
    let expiry: number | undefined;
    let busyTick = false;
    let manualPending = false;
    const tick = async () => {
      if (!alive || busyTick) return;
      busyTick = true;
      // 指标失败不阻断事件读取；两者都结束后才排下一拍。
      const statusStarted = performance.now();
      const statusRead = api.get<Row>('/work-scene/status').then(body => {
        if (alive) {
          setLive(body); setMetricsError('');
          if (expiry !== undefined) window.clearTimeout(expiry);
          const state = performance.now() - statusStarted >= MODEL_ACTIVITY_TTL_MS ? 'unknown' : thinkingState(body?.model_activity, body?.activity?.server_now_ms);
          setThinking(state);
          // 独立于网络轮询：事件读取或下一次请求挂起，也不能让旧证据一直闪光。
          if (state !== 'unknown') expiry = window.setTimeout(() => {
            if (alive) setThinking('unknown');
          }, MODEL_ACTIVITY_TTL_MS);
        }
      }).catch(e => {
        if (alive) {
          setLive(null); setMetricsError(errText(e)); setThinking('unknown');
          if (expiry !== undefined) window.clearTimeout(expiry);
        }
      });
      try {
        // 直接取最新窗口，一拍一个请求；不按游标逐页 drain 历史。
        const body = await api.get<Row>(eventsQuery());
        if (!alive) return;
        const merged = mergeEvents([], arr<Row>(body?.events), MAX_KEEP);
        setEvents(merged.events);
        setErr(''); setLastOk(Date.now()); setReady(true);
      } catch (e) { if (alive) setErr(errText(e)); }
      finally {
        await statusRead;
        busyTick = false;
        if (alive) {
          if (manualPending) { manualPending = false; setManualRefreshing(false); }
          setReady(true); timer = window.setTimeout(() => void tick(), POLL_MS);
        }
      }
    };
    kickRef.current = () => {
      manualPending = true; setManualRefreshing(true);
      if (busyTick) return;
      if (timer !== undefined) window.clearTimeout(timer);
      timer = undefined; void tick();
    };
    void tick();
    return () => { alive = false; kickRef.current = () => {}; if (timer !== undefined) window.clearTimeout(timer); if (expiry !== undefined) window.clearTimeout(expiry); };
  }, []);
  useLayoutEffect(() => {
    // 首批数据绘制前就贴底；用户上滚后不再强拉。
    const node = transcriptRef.current;
    if (node && followBottom.current) node.scrollTop = node.scrollHeight;
  }, [events, ready]);
  const results = resultMap(events);
  const items = timeline(events);
  const metrics = live?.metrics ?? {}, capacity = live?.capacity ?? {};
  return <section className="work-scene-layout" aria-label="运行现场">
    <header className="work-scene-heading"><div><p className="work-scene-hint">只查看真实运行记录，不创建工作或发送消息。</p></div><div className="work-scene-actions"><a href="#settings?section=runtime">运行设置 →</a><Btn disabled={manualRefreshing} onClick={() => kickRef.current()}>{manualRefreshing ? '刷新中…' : '刷新'}</Btn></div></header>
    <div className="work-scene-status"><Tag tone={err ? 'warn' : ready ? 'ok' : 'plain'}>{err ? '记录可能已过期' : ready ? '已同步' : '尚未读取'}</Tag><span>已加载 {events.length} 条 · 等回执 {pendingStarts(events).length} · {lastOk ? ts(lastOk) : '时间未知'}</span></div>
    <div className="work-scene-thinking" data-state={thinking} role="status" aria-live="polite" aria-atomic="true">
      <strong>{thinking === 'active' ? '正在思考' : thinking === 'idle' ? '未在思考' : '思考状态未知'}</strong>
      <span>{thinking === 'active' ? '等待模型响应' : thinking === 'idle' ? '无在途模型请求；工具可能仍在执行' : '尚无有效快照、读取失败或快照已过期'}</span>
      <small>显示竹鸟当前是否在等待模型回复；工具执行不闪光，不含外部子代理。</small>
    </div>
    <div className="work-scene-metrics" aria-label="全局最近启动轮次指标">
      <span title="API 累计输出 / 模型请求耗时，包含等待；不是纯流式速度">模型请求 {metric(metrics.model_request_tok_s, 1)} tok/s</span>
      <span title="包含工具执行和等待">整轮 {metric(metrics.round_tok_s, 1)} tok/s</span>
      {live?.group_outcomes && <span title="按消息数，仅列三种状态。沉默须明确选择 no_reply 且没有工具外发；处理失败仍可能未读。">{groupOutcomeText(live.group_outcomes)}</span>}
      <span title="最后请求输入估算含 system、工具、图片和 10% 余量；不代表 API 实际输入">上下文估算已用 {metric(metrics.input_estimate)} / {metric(capacity.window)} tokens · 输出预留 {metric(metrics.output_reserve)}</span>
      <span title="本轮累计缓存输入 / API 输入；任一请求未提供缓存用量则未知">缓存命中 {cachePercent(metrics.cache_hit_ratio)} · {metric(metrics.cached_input_tokens_actual)} tokens</span>
      <small>全局最近启动轮次 · {metrics.running === true ? '运行中' : metrics.running === false ? '已结束样本' : '状态未知'} · 更新 {metrics.updated_ms ? ts(metrics.updated_ms) : '未知'} · 样本 {metrics.run_id || '未知'}。数值来自后端快照，不代表全部渠道或当前每秒生成速度。</small>
      {metricsError && <small role="status">指标读取失败：{metricsError}；当前指标未知。</small>}
    </div>
    <ModelUsage usage={live?.model_usage} metrics={metrics} />
    <AutonomyPanel />
    <div className="work-scene-transcript" ref={transcriptRef} onScroll={e => { followBottom.current = nearBottom(e.currentTarget); }} tabIndex={0} aria-label="按时间排列的运行记录">
      {err && <p role="status" className="work-scene-notice">{missingEndpoint(err) ? '读不到 /work-scene/events：后端没有此接口（404），需更新后端。' : '读不到新记录：' + err + '。现有记录可能已过期。'}</p>}
      {events.length >= MAX_KEEP && <p className="work-scene-hint">只显示最近 {MAX_KEEP} 条；更早的记录没有显示（不额外补历史）。</p>}
      {!ready ? <Loading what="读运行记录" /> : items.length ? items.map(ev => <EventRow key={String(ev.id)} ev={ev} results={results} events={events} />) : <div className="work-scene-empty"><h2>尚无已加载运行记录</h2><p>真实工具执行及已接入的运行事件会在这里按时间显示，无需新建工作或签发授权。</p></div>}
    </div>
    <footer className="work-scene-hint">每 2 秒串行读取；仅展示已接入的运行记录，不代表所有渠道的完整历史；图片与文件只展示摘要。没有回执不等于未执行；不展示隐藏推理。</footer>
  </section>;
}
