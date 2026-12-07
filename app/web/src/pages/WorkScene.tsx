/** 运行现场：只读真实记录；不创建任务、不授权、不发送消息。 */
import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { api, errText } from '../lib/api';
import { Btn, Loading, Tag } from '../components/ui';
import { arr, num, ts } from '../lib/format';
import './WorkScene.css';

export type Row = Record<string, any>;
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
export function eventText(ev: Row): string {
  if (eventDetails(ev).content_unavailable === true) return '内容不可用（原记录未提供正文）';
  if (ev.kind === 'message_sent' && ev.status === 'blocked') return '发送被阻止，未展示候选正文。';
  const text = String(ev.text || '');
  if (ev.kind === 'progress' && ev.status === 'failed' && eventDetails(ev).stage === 'thought') {
    if (text === 'llm_rate_limit') return '模型服务限流（HTTP 429）';
    if (text === 'llm') return '模型调用失败';
  }
  return ev.kind === 'progress' && !text.trim() ? progressText(ev) : text;
}
export function sourceLabel(ev: Row): string {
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
    <header className="work-scene-heading"><div><h1>运行现场</h1><p className="work-scene-hint">只查看真实运行记录，不创建工作或发送消息。</p></div><div className="work-scene-actions"><a href="#settings">设置 → 运行设置</a><Btn disabled={manualRefreshing} onClick={() => kickRef.current()}>{manualRefreshing ? '刷新中…' : '刷新'}</Btn></div></header>
    <div className="work-scene-status"><Tag tone={err ? 'warn' : ready ? 'ok' : 'plain'}>{err ? '记录可能已过期' : ready ? '已同步' : '尚未读取'}</Tag><span>已加载 {events.length} 条 · 等回执 {pendingStarts(events).length} · {lastOk ? ts(lastOk) : '时间未知'}</span></div>
    <div className="work-scene-thinking" data-state={thinking} role="status" aria-live="polite" aria-atomic="true">
      <strong>{thinking === 'active' ? '正在思考' : thinking === 'idle' ? '未在思考' : '思考状态未知'}</strong>
      <span>{thinking === 'active' ? '等待模型响应' : thinking === 'idle' ? '无在途模型请求；工具可能仍在执行' : '尚无有效快照、读取失败或快照已过期'}</span>
      <small>显示竹鸟当前是否在等待模型回复；工具执行不闪光，不含外部子代理。</small>
    </div>
    <div className="work-scene-metrics" aria-label="全局最近启动轮次指标">
      <span title="API 累计输出 / 模型请求耗时，包含等待；不是纯流式速度">模型请求 {metric(metrics.model_request_tok_s, 1)} tok/s</span>
      <span title="包含工具执行和等待">整轮 {metric(metrics.round_tok_s, 1)} tok/s</span>
      <span title="最后请求输入估算含 system、工具、图片和 10% 余量；不代表 API 实际输入">上下文估算已用 {metric(metrics.input_estimate)} / {metric(capacity.window)} tokens · 输出预留 {metric(metrics.output_reserve)}</span>
      <span title="本轮累计缓存输入 / API 输入；任一请求未提供缓存用量则未知">缓存命中 {cachePercent(metrics.cache_hit_ratio)} · {metric(metrics.cached_input_tokens_actual)} tokens</span>
      <small>全局最近启动轮次 · {metrics.running === true ? '运行中' : metrics.running === false ? '已结束样本' : '状态未知'} · 更新 {metrics.updated_ms ? ts(metrics.updated_ms) : '未知'} · 样本 {metrics.run_id || '未知'}。数值来自后端快照，不代表全部渠道或当前每秒生成速度。</small>
      {metricsError && <small role="status">指标读取失败：{metricsError}；当前指标未知。</small>}
    </div>
    <div className="work-scene-transcript" ref={transcriptRef} onScroll={e => { followBottom.current = nearBottom(e.currentTarget); }} tabIndex={0} aria-label="按时间排列的运行记录">
      {err && <p role="status" className="work-scene-notice">{missingEndpoint(err) ? '读不到 /work-scene/events：后端没有此接口（404），需更新后端。' : '读不到新记录：' + err + '。现有记录可能已过期。'}</p>}
      {events.length >= MAX_KEEP && <p className="work-scene-hint">只显示最近 {MAX_KEEP} 条；更早的记录没有显示（不额外补历史）。</p>}
      {!ready ? <Loading what="读运行记录" /> : items.length ? items.map(ev => <EventRow key={String(ev.id)} ev={ev} results={results} events={events} />) : <div className="work-scene-empty"><h2>尚无已加载运行记录</h2><p>真实工具执行及已接入的运行事件会在这里按时间显示，无需新建工作或签发授权。</p></div>}
    </div>
    <footer className="work-scene-hint">每 2 秒串行读取；仅展示已接入的运行记录，不代表所有渠道的完整历史；图片与文件只展示摘要。没有回执不等于未执行；不展示隐藏推理。</footer>
  </section>;
}
