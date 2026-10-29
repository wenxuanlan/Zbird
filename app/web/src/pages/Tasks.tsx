/** 任务现场看板：只读展示真实队列积压、模型计划任务与最近异常，数字和状态都以后端记录为准。 */
import { useEffect, useRef, useState } from 'react';
import { api, errText } from '../lib/api';
import { Btn, Card, Loading, Stat, Table, Tag } from '../components/ui';
import { arr, dur, ts, whereLabel } from '../lib/format';
import './Tasks.css';

type Row = Record<string, any>;
export const POLL_MS = 2500;
export const TASK_CAP = 100;
export const ATTENTION_CAP = 50;
export const OPEN = '在干';

export function checked(data: Row | null): Row {
  if (!data || data.ok !== true) throw new Error(String(data?.detail || data?.error || data?.错误 || '后端未确认这次读取'));
  return data;
}
/** 后端给 null 就是不知道，不能当成 0；只有非负整数才算读数。 */
export function count(v: unknown): string {
  return typeof v === 'number' && Number.isFinite(v) && Number.isInteger(v) && v >= 0 ? String(v) : '未知';
}
export function waitSpan(ms: unknown): string {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms < 0) return '未知';
  return ms === 0 ? '—' : dur(ms / 1000);
}
export function queueTotals(inbound: Row | null | undefined): { pending: string; running: string; batches: string; oldest: string } {
  if (inbound?.available !== true) return { pending: '未知', running: '未知', batches: '未知', oldest: '未知' };
  return { pending: count(inbound.pending), running: count(inbound.running), batches: count(inbound.running_batches), oldest: waitSpan(inbound.oldest_wait_ms) };
}
export const SETTLED = ['干完了', '算了', '跳过'];
/** 只有认识的结束状态才算完成；状态缺失的单独列出，不当未结束也不当完成。 */
export function planBuckets(tasks: Row[]): { open: Row[]; settled: Row[]; other: Row[] } {
  const open: Row[] = [], settled: Row[] = [], other: Row[] = [];
  for (const t of tasks) {
    const s = String(t?.status ?? '');
    if (s === OPEN) open.push(t);
    else if (SETTLED.includes(s)) settled.push(t);
    else other.push(t);
  }
  return { open, settled, other };
}
export function statusTone(status: unknown): 'ok' | 'warn' | 'plain' {
  const s = String(status ?? '');
  if (s === '干完了') return 'ok';
  if (s === OPEN) return 'warn';
  return 'plain';
}
const RUN_LABELS: Record<string, string> = { running: '执行中', queued: '排队', pausing: '暂停中', stopping: '停止中', stopped: '已停止', error: '执行错误', paused: '已暂停', completed: '执行结束', succeeded: '执行结束', failed: '执行失败', cancelled: '已取消', waiting: '等待条件', unknown: '结果未知' };
/** 没有执行记录就说没有；不能写成正在运行。 */
export function runLabel(run: Row | null | undefined): string {
  if (!run) return '无执行记录';
  const s = String(run.status ?? '');
  if (!s) return '状态未记录';
  return RUN_LABELS[s] || '未记录状态：' + s;
}
export function runTone(run: Row | null | undefined): 'bad' | 'warn' | 'plain' {
  const s = String(run?.status ?? '');
  if (s === 'failed' || s === 'error') return 'bad';
  if (s === 'running' || s === 'queued' || s === 'waiting' || s === 'pausing' || s === 'stopping') return 'warn';
  return 'plain';
}
export function waitText(wait: Row | null | undefined): string {
  if (!wait) return '';
  const bits = [String(wait.kind ?? '') || '条件'];
  if (wait.status) bits[0] += ' · ' + String(wait.status);
  const value = typeof wait.value === 'string' ? wait.value : wait.value == null ? '' : JSON.stringify(wait.value);
  if (value) bits.push('条件：' + value);
  if (wait.reason) bits.push('原因：' + String(wait.reason));
  return bits.join('；');
}
export function nextStepOf(task: Row): string {
  return String(task?.checkpoint?.next_step ?? task?.next_step ?? '');
}
export function blockerOf(task: Row): string {
  return String(task?.checkpoint?.blocked_reason || task?.run?.last_error || task?.fail_reason || '');
}
export function verificationText(task: Row): string {
  const v = task?.verification;
  const s = String(v?.status ?? '');
  const label = s === 'verified' ? '记录为通过' : s === 'failed' ? '记录为失败' : s && s !== 'unknown' ? '记录状态：' + s : '尚无核验记录';
  const source = v?.source === 'model' ? '模型提交，非独立核验' : v?.source === 'manual' ? '人工提交' : '来源未记录';
  return label + '（' + source + '）';
}
/** 只有 verified 才算核验通过；模型自评通过也可能不算独立核验。 */
export function unverifiedDone(task: Row): boolean {
  return String(task?.status) === '干完了' && String(task?.verification?.status ?? '') !== 'verified';
}
const KIND_LABELS: Record<string, string> = { tool_error: '工具报错', tool_result: '工具结果', progress: '进度更新', message_sent: '消息发送', checkpoint: '恢复点', task: '计划任务' };
export function kindLabel(kind: unknown): string {
  const s = String(kind ?? '');
  if (!s) return '种类未记录';
  return KIND_LABELS[s] || s;
}
export function attentionTone(a: Row | null | undefined): 'ok' | 'bad' | 'warn' | 'plain' {
  const s = String(a?.status ?? '').toLowerCase();
  if (!s || s === 'unknown') return 'plain';
  if (s === 'ok' || s === 'success' || s === 'succeeded' || s === 'done') return 'ok';
  if (s === 'error' || s === 'failed' || s === 'fail' || s === 'timeout' || s === 'cancelled' || s === 'denied') return 'bad';
  return 'warn';
}
export function attentionBody(a: Row | null | undefined): string {
  const body = text(a?.text);
  if (body) return body;
  return a?.tool ? '没有正文记录；详情里可能只剩工具名和阶段。' : '没有正文记录。';
}
/** 历史记录不等于仍未解决；状态未知时先核对副作用。 */
export function attentionState(a: Row | null | undefined): string {
  const s = String(a?.status ?? '');
  if (!s || s.toLowerCase() === 'unknown') return '结果未知：先核对这一步是否真的产生了副作用，再决定要不要重做。';
  if (attentionTone(a) === 'bad') return '当时记为失败；这是历史记录，现在是否仍未解决要看现状。';
  return '';
}
export function boardState(data: Row | null, stale: boolean): 'unknown' | 'stale' | 'live' {
  if (!data) return 'unknown';
  return stale ? 'stale' : 'live';
}
/** 优先用后端明确的 truncated；字段缺失时才退回容量判断，且只说“到容量”，不断言有遗漏。 */
export function capNote(truncated: unknown, total: unknown, showed: number, cap: number, what: string): string {
  if (truncated === true) return `${what}被后端截断：这里只是窗口内的一部分。`;
  if (truncated === false) return '';
  if (typeof total === 'number' && Number.isFinite(total) && total > showed) return `${what}后端共 ${total} 条，这里只显示 ${showed} 条。`;
  if (showed >= cap) return `${what}已到达显示窗口容量 ${cap} 条；不能据此断言更早有遗漏。`;
  return '';
}
const SUBAGENT_LABELS: Record<string, string> = { queued: '排队中', running: '运行中', stopping: '停止中', stopped: '已停止', done: '返回待核验', error: '执行失败', unknown: '结果未知' };
export function subagentLabel(status: unknown): string {
  const s = typeof status === 'string' ? status.trim() : '';
  if (!s) return '状态未记录';
  return SUBAGENT_LABELS[s] || '未记录状态：' + s;
}
/** 只有运行中/排队/停止中才算在跑；返回待核验不等于核验通过。 */
export function subagentTone(status: unknown): 'bad' | 'warn' | 'plain' {
  const s = String(status ?? '');
  if (s === 'error') return 'bad';
  if (s === 'running' || s === 'queued' || s === 'stopping') return 'warn';
  return 'plain';
}
export function subagentTask(item: Row): string {
  const t = typeof item?.task === 'string' ? item.task.trim() : '';
  return t || '任务未记录';
}
/** 更新时间缺失或无效时说未知，不拿 0 当时间。 */
export function subagentUpdated(ms: unknown): string {
  return typeof ms === 'number' && Number.isFinite(ms) && ms > 0 ? ts(ms) : '未知';
}
export const SUBAGENT_UNAVAILABLE = '后端没有提供分身协作读数（字段缺失或格式无效）：分身状态与数量都未知，不是 0。';
export type SubagentCounts = { running: string; review: string; attention: string };
export type SubagentView = { available: boolean; items: Row[]; skipped: number; counts: SubagentCounts; note: string; truncated: boolean };
/** 可选子合同：缺 subagents、available 不为 true、items 不是数组都按不可用；计数缺失按未知，不能写成 0。 */
export function subagentView(raw: unknown): SubagentView {
  const none: SubagentView = { available: false, items: [], skipped: 0, counts: { running: '未知', review: '未知', attention: '未知' }, note: SUBAGENT_UNAVAILABLE, truncated: false };
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return none;
  const box = raw as Row;
  const list = Array.isArray(box.items) ? (box.items as Row[]) : null;
  if (box.available !== true || !list) return none;
  const counts: SubagentCounts = { running: count(box.counts?.running), review: count(box.counts?.review), attention: count(box.counts?.attention) };
  const items: Row[] = [];
  let skipped = 0;
  for (const item of list) {
    if (item && typeof item === 'object' && !Array.isArray(item) && typeof item.jid === 'string' && item.jid.trim()) items.push(item);
    else skipped++;
  }
  const notes: string[] = [];
  if (counts.running === '未知' || counts.review === '未知' || counts.attention === '未知') notes.push('后端没有提供完整的分身计数；缺失的按未知显示，不当作 0。');
  if (skipped) notes.push(`有 ${skipped} 条分身记录缺少有效 jid，已略过；列表条数可能与后端计数对不上。`);
  return { available: true, items, skipped, counts, note: notes.join(' '), truncated: box.truncated === true };
}
function text(value: unknown): string { return value == null ? '' : typeof value === 'string' ? value : JSON.stringify(value, null, 2); }

/** scene meta 损坏时后端并不真的“没有等待”，只是详情不可用：不能据此说没有条件。 */
export function sceneUnavailable(task: Row | null | undefined): boolean {
  return task?.scene_unavailable === true;
}
function PlanItem({ task }: { task: Row }) {
  const broken = sceneUnavailable(task);
  const next = nextStepOf(task);
  const block = blockerOf(task);
  const wait = waitText(task.wait);
  return <article className="task-plan-item">
    <div className="task-plan-head">
      <Tag tone={statusTone(task.status)}>计划：{String(task.status || '状态未记录')}</Tag>
      <Tag tone={runTone(task.run)}>执行：{runLabel(task.run)}</Tag>
      <span className="text-mute">{whereLabel(String(task.where_key ?? ''))} · 更新 {ts(task.updated_ms)}</span>
    </div>
    <p className="task-plan-goal">{String(task.goal || '未命名目标')}</p>
    {broken
      ? <p className="text-warn">计划详情记录损坏或不可用：下一步、等待条件与核验状态都未知，不能当作没有。</p>
      : <dl>
        <dt>下一步</dt><dd>{next || '尚未记录'}</dd>
        <dt>阻塞 / 执行错误</dt><dd>{block || '未报告'}</dd>
        {wait ? <><dt>等待条件</dt><dd>{wait}</dd></> : null}
        <dt>核验</dt><dd>{verificationText(task)}{unverifiedDone(task) ? ' · 尚无通过的核验记录' : ''}</dd>
        <dt>执行编号</dt><dd>{String(task.run?.id || '无')}</dd>
      </dl>}
    <details><summary>技术字段</summary><pre>{text(task)}</pre></details>
  </article>;
}

function AttentionItem({ item }: { item: Row }) {
  const state = attentionState(item);
  return <article className="task-attention-item">
    <div className="task-attention-head">
      <Tag tone={attentionTone(item)}>{String(item.status || '结果未知')}</Tag>
      <b>{String(item.tool || kindLabel(item.kind) || '异常记录')}</b>
      <span className="text-mute">{kindLabel(item.kind)} · {ts(item.ts_ms)}</span>
    </div>
    <pre>{attentionBody(item)}</pre>
    {state && <p className="text-warn">{state}</p>}
    <details><summary>原始记录（阶段、会话与工具字段）</summary>
      <dl>
        <dt>记录编号</dt><dd>{item.id == null ? '未提供' : String(item.id)}</dd>
        <dt>种类 / 工具</dt><dd>{kindLabel(item.kind)} / {String(item.tool || '未记录')}</dd>
        <dt>阶段</dt><dd>{String(item.details?.stage || '未记录')}</dd>
        <dt>会话</dt><dd>{item.details?.where_key ? whereLabel(String(item.details.where_key)) : '未记录'}</dd>
      </dl>
      <pre>{text(item)}</pre>
    </details>
  </article>;
}

function SubagentItem({ item }: { item: Row }) {
  const done = String(item.status) === 'done';
  const result = text(item.result);
  return <article className="task-subagent-item">
    <details>
      <summary>
        <Tag tone={subagentTone(item.status)}>{subagentLabel(item.status)}</Tag>
        <span className="task-subagent-task">{subagentTask(item)}</span>
        <span className="text-mute">{String(item.jid)} · 更新 {subagentUpdated(item.updated_ms)}</span>
      </summary>
      <dl>
        <dt>分身编号</dt><dd>{String(item.jid)}</dd>
        {item.tid ? <><dt>关联任务</dt><dd>{String(item.tid)}</dd></> : null}
        <dt>状态</dt><dd>{subagentLabel(item.status)}（后端原值：{typeof item.status === 'string' && item.status ? item.status : '未记录'}）</dd>
        <dt>更新时间</dt><dd>{subagentUpdated(item.updated_ms)}</dd>
        <dt>工具调用次数</dt><dd>{count(item.tool_count)}</dd>
        <dt>最新结论</dt><dd>{result ? <pre>{result}</pre> : '尚未返回结论。'}</dd>
        <dt>说明 / 原因</dt><dd>{typeof item.reason === 'string' && item.reason ? item.reason : '未说明'}</dd>
      </dl>
      {done && <p className="text-warn">分身返回只代表它交了结论；仍待主模型核验，不等于目标已验收。</p>}
    </details>
  </article>;
}

export default function Tasks() {
  const [data, setData] = useState<Row | null>(null);
  const [err, setErr] = useState('');
  const [stale, setStale] = useState(false);
  const [lastAt, setLastAt] = useState(0);
  const [tick, setTick] = useState(0);
  const busy = useRef(false);

  useEffect(() => {
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const pull = async () => {
      if (busy.current) { // 手动刷新与轮询撞上时只保留一个在飞，排队等它先落地
        if (!cancelled) timer = setTimeout(() => void pull(), POLL_MS);
        return;
      }
      busy.current = true;
      try {
        const next = checked(await api.get<Row>('/task-dashboard'));
        if (cancelled) return; // 卸载或重开一轮后，旧响应不许写回
        setData(next); setLastAt(Date.now()); setStale(false); setErr('');
      } catch (e) {
        if (cancelled) return;
        setErr(errText(e)); // 保留上次数据，只标过期；没数据就是未知
        setStale(true);
      } finally {
        busy.current = false;
        if (!cancelled) timer = setTimeout(() => void pull(), POLL_MS); // 上一次读写完才排下一次
      }
    };
    void pull();
    return () => { cancelled = true; if (timer) clearTimeout(timer); };
  }, [tick]);

  const inbound = data?.inbound as Row | undefined;
  const totals = queueTotals(inbound);
  const chats = arr<Row>(inbound?.chats);
  const allTasks = arr<Row>(data?.tasks);
  const tasks = allTasks.slice(0, TASK_CAP);
  const buckets = planBuckets(tasks);
  const attention = arr<Row>(data?.attention).slice(0, ATTENTION_CAP);
  const state = boardState(data, stale);
  const taskNote = capNote(data?.tasks_truncated, data?.tasks_total, allTasks.length, TASK_CAP, '计划任务');
  const attentionNote = capNote(data?.attention_truncated, null, arr<Row>(data?.attention).length, ATTENTION_CAP, '异常记录');
  const attentionDays = typeof data?.attention_window_days === 'number' ? String(data.attention_window_days) : '';
  const sub = subagentView(data?.subagents);

  return <div className="task-board">
    <header className="chapter-intro">
      <p className="eyebrow">翠竹手札 · 任务现场</p>
      <p>真实队列里的待处理，不等于欠回复：可能正在合批，也可能是她选择沉默。这里只读后端读数，不推断意图，也不替你回复。</p>
    </header>
    <div className="task-board-bar">
      <span className="text-mute" role="status">{state === 'unknown' ? '尚未读到看板数据' : `观测 ${ts(data?.observed_ms || lastAt)} · ${state === 'stale' ? '数据已过期' : '每轮读完后 2.5 秒刷新'}`}</span>
      <Btn onClick={() => setTick(t => t + 1)}>刷新</Btn>
    </div>
    <div className="task-board-stats">
      <Stat label="待处理消息" value={totals.pending} hint="可能合批或沉默，不是欠回复条数" />
      <Stat label="处理中消息" value={totals.running} />
      <Stat label="处理中批次" value={totals.batches} />
      <Stat label="最长等待" value={totals.oldest} hint={inbound?.available === true ? undefined : '后端未提供真实队列读数'} />
    </div>
    {err && <p role="status" className="state-note">{data
      ? `最近一次读取失败：${err}。下面是 ${ts(lastAt)} 的旧记录，可能已过期。`
      : `读取失败：${err}。看板状态未知——这不等于没有积压、没有任务、没有异常。`}</p>}
    {!data && !err && <Loading what="读任务看板" />}

    <Card title="待处理积压" extra={<Tag tone={inbound?.truncated ? 'warn' : 'plain'}>{inbound?.truncated ? '明细已截断' : '按会话'}</Tag>}>
      {!data && <p className="state-note">还没读到队列读数，积压总量与会话明细都未知。</p>}
      {data && inbound?.available !== true && <p role="status" className="state-note">后端没有提供真实队列读数：待处理、处理中、最长等待全都未知，未知不是 0。</p>}
      {data && inbound?.available === true && <>
        <div className="max-h-[68vh] overflow-auto min-w-0 break-words pr-2" tabIndex={0} role="region" aria-label="待处理积压会话明细，可上下滚动查看">
        <Table<Row> cols={[
          { key: 'where', title: '会话', render: c => whereLabel(String(c.where_key ?? '')) },
          { key: 'pending', title: '待处理', render: c => count(c.pending) },
          { key: 'running', title: '处理中', render: c => count(c.running) },
          { key: 'mentioned', title: '点名待处理', render: c => count(c.mentioned_pending) },
          { key: 'wait', title: '最长等待', render: c => waitSpan(c.oldest_wait_ms) },
        ]} rows={chats} empty="后端返回的会话明细为空；这不代表整个队列没有积压。" />
        </div>
        {inbound.truncated && <p className="text-warn">会话明细被后端截断：这里只是其中一部分，行数与顶部合计可能对不上。</p>}
      </>}
    </Card>

    <Card title="模型计划任务" extra={<Tag>显示 {tasks.length}{typeof data?.tasks_total === 'number' ? ` / ${data.tasks_total}` : ''}</Tag>}>
      <p className="text-mute">队列状态只是计划：没有执行记录不代表在运行，任务结束也不代表结果已核验。后端按未结束优先、再按最近更新排序。</p>
      {!data && <p className="state-note">还没读到计划任务，任务状态未知。</p>}
      {data && <>
        {taskNote && <p className="text-warn">{taskNote}</p>}
        <div className="max-h-[68vh] overflow-auto min-w-0 break-words pr-2" tabIndex={0} role="region" aria-label="模型计划任务列表，可上下滚动查看">
        <section aria-label="未结束的计划任务">
          <h4 className="task-plan-title">未结束 <span className="text-mute">{buckets.open.length}</span></h4>
          {buckets.open.map(t => <PlanItem key={String(t.tid)} task={t} />)}
          {!buckets.open.length && <p className="text-mute">当前显示窗口内没有未结束的计划任务。</p>}
        </section>
        <section aria-label="最近完成的计划任务">
          <h4 className="task-plan-title">最近完成 <span className="text-mute">{buckets.settled.length}</span></h4>
          {buckets.settled.map(t => <PlanItem key={String(t.tid)} task={t} />)}
          {!buckets.settled.length && <p className="text-mute">当前显示窗口内没有已结束的计划任务。</p>}
        </section>
        {buckets.other.length > 0 && <section aria-label="状态未记录的计划任务">
          <h4 className="task-plan-title">状态未记录 <span className="text-mute">{buckets.other.length}</span></h4>
          <p className="text-mute">后端没给出计划状态，单独列出。</p>
          {buckets.other.map(t => <PlanItem key={String(t.tid)} task={t} />)}
        </section>}
        </div>
      </>}
    </Card>

    <Card title="最近异常 · 待核对" extra={<Tag tone="warn">历史记录</Tag>}>
      <p className="text-mute">{String(data?.attention_note || `已记录的最近${attentionDays ? ` ${attentionDays} 天` : ''}异常。历史记录不等于现在仍未解决，也不代表已经解决：先核对当时是否产生副作用，再去源头处理。`)}</p>
      {!data && <p className="state-note">还没读到异常记录，异常状态未知。</p>}
      {data && <>
        {attentionNote && <p className="text-warn">{attentionNote}</p>}
        <div className="max-h-[68vh] overflow-auto min-w-0 break-words pr-2" tabIndex={0} role="region" aria-label="最近异常记录列表，可上下滚动查看">
        {attention.map((a, i) => <AttentionItem key={String(a.id ?? i)} item={a} />)}
        {!attention.length && <p className="text-mute">后端这次没有返回异常记录。</p>}
        </div>
      </>}
    </Card>

    <Card title="分身协作" extra={<Tag tone={sub.available ? (sub.truncated ? 'warn' : 'plain') : 'warn'}>{sub.available ? (sub.truncated ? '明细已截断' : '按 jid') : '不可用'}</Tag>}>
      <details className="task-subagents">
        <summary>分身协作 · 运行中 {sub.counts.running} · 待核验 {sub.counts.review} · 失败/未知 {sub.counts.attention}</summary>
        <p className="text-mute">这里只是分身回报的只读摘要，结论按纯文本显示，不展示完整对话；返回之后仍待主模型核验。</p>
        {!data && <p className="state-note">还没读到分身读数，分身状态未知。</p>}
        {data && !sub.available && <p role="status" className="state-note">{sub.note}</p>}
        {data && sub.available && <>
          {sub.note && <p className="text-warn">{sub.note}</p>}
          {sub.items.map(item => <SubagentItem key={String(item.jid)} item={item} />)}
          {!sub.items.length && <p className="text-mute">后端这次没有返回分身记录；这不等于分身都在空闲。</p>}
          {sub.truncated && <p className="text-warn">分身明细被后端截断：列表只是其中一部分，与收起处的计数可能对不上。</p>}
        </>}
      </details>
    </Card>
  </div>;
}
