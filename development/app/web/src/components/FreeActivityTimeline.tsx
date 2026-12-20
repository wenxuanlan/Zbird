import { useEffect, useRef, useState } from 'react';
import { api, errText } from '../lib/api';
import { TIMELINE_MS, dayKey, failurePauseTime, mergeWindows, remainingTime, timelineTicks, validStatus } from './freeActivityTime';
import type { FreeActivityStatus } from './freeActivityTime';
import './FreeActivityTimeline.css';

type ActivityStatus = FreeActivityStatus & {
  autonomy?: { still: boolean; goal?: string; phase?: string };
  autonomous_state?: 'stopping' | 'still' | 'running' | 'waiting';
  autonomous_threads?: number;
};

const STATES = { idle: '等待自由时段', active: '自由活动中', resting: '小憩中', responding: '正在回应', wrapping: '正在收尾', ended: '本轮已结束', error: '活动异常', waiting: '等待自主活动', unknown: '自主状态未知', still: '自主已静止', stopping: '停止中' };

export default function FreeActivityTimeline() {
  const [sample, setSample] = useState<{ data: ActivityStatus; offset: number } | null>(null);
  const [failed, setFailed] = useState(false);
  const [now, setNow] = useState(Date.now);
  const [visible, setVisible] = useState(!document.hidden);
  const revision = useRef(0);
  const [changing, setChanging] = useState(false);
  const [actionError, setActionError] = useState('');

  async function changeStill(clearUnknown = false) {
    if (changing || !known) return;
    if (clearUnknown) {
      if (!unknownLocked || !window.confirm('已人工核对中断前执行结果？清除 unknown 会清空自主目标并保持静止，不会重放任务。确认后可显式恢复自主活动，由竹鸟自行决定目标。')) return;
    } else if (typeof data.autonomy?.still !== 'boolean' || (data.autonomy.still && unknownLocked)) return;
    revision.current += 1;
    setChanging(true);
    setActionError('');
    try {
      const result = await api.post<{ status_now: ActivityStatus }>(
        clearUnknown ? '/free-activity/confirm-unknown' : data.autonomy?.still ? '/free-activity/resume' : '/free-activity/stop', clearUnknown ? { confirm: true } : {});
      if (!validStatus(result.status_now)) throw new Error('状态回执无效，请等待同步');
      revision.current += 1;
      const received = Date.now();
      setSample({ data: result.status_now, offset: result.status_now.server_now_ms - received });
      setNow(received);
      setFailed(false);
    } catch (e) {
      setActionError(`${errText(e)}；操作未确认，不自动重试。`);
    } finally { setChanging(false); }
  }

  useEffect(() => {
    let disposed = false;
    let busy = false;
    let tick: ReturnType<typeof setInterval> | undefined;
    let poll: ReturnType<typeof setInterval> | undefined;
    async function load() {
      if (busy || document.hidden) return;
      busy = true;
      const startedRevision = revision.current;
      try {
        const data = await api.get<unknown>('/free-activity/status');
        if (!validStatus(data)) throw new Error('Invalid activity status');
        if (!disposed && startedRevision === revision.current) {
          const received = Date.now();
          setSample({ data, offset: data.server_now_ms - received });
          setNow(received);
          setFailed(false);
        }
      } catch {
        if (!disposed && startedRevision === revision.current) setFailed(true);
      } finally { busy = false; }
    }
    function visibility() {
      clearInterval(tick);
      clearInterval(poll);
      setVisible(!document.hidden);
      if (!document.hidden) {
        setNow(Date.now());
        void load();
        tick = setInterval(() => setNow(Date.now()), 1000);
        poll = setInterval(() => { void load(); }, 15000);
      }
    }
    visibility();
    document.addEventListener('visibilitychange', visibility);
    return () => {
      disposed = true;
      clearInterval(tick);
      clearInterval(poll);
      document.removeEventListener('visibilitychange', visibility);
    };
  }, []);

  const data = failed ? null : sample?.data;
  const serverNow = now + (sample?.offset ?? 0);
  const stale = !!data && serverNow - data.server_now_ms > 45000;
  const known = data && !stale;
  const expired = known && data.deadline_ms !== null && serverNow >= data.deadline_ms &&
    ['active', 'responding', 'resting'].includes(data.state);
  const restExpired = known && data.state === 'resting' && data.rest_until_ms !== null && serverNow >= data.rest_until_ms;
  const paused = known && data.autonomy?.still === true;
  const unknownLocked = !!known && data.autonomy?.phase === 'unknown';
  const stopping = known && data.autonomous_state === 'stopping';
  const unknown = known && (unknownLocked || data.state === 'unknown');
  const current = known && data.enabled && !expired && !restExpired && !stopping && !unknown && !paused;
  // 旧端也会留下上次的 last_error；只认本次状态和显式的暂停原因。
  const failureRest = current && data.state === 'resting' && data.rest_reason === 'failure';
  const failure = current && (failureRest || data.state === 'error');
  const hint = failure ? data.failure_hint?.trim() : '';
  const retry = failureRest ? failurePauseTime(data, serverNow) : '';
  const state = !known ? (failed || stale ? '状态未知 · 等待同步' : '正在读取自由活动') :
    stopping ? '停止中 · 后台工作继续' : unknown ? STATES.unknown : paused ? '自主已静止 · 聊天仍可回应' :
    !data.enabled ? '自由活动未开启' : expired || restExpired ? '等待状态更新' : failureRest ? '自由活动异常暂停' : STATES[data.state];
  const animated = current && ['active', 'responding'].includes(data.state);
  const sameDay = known && dayKey(serverNow, data.timezone) === dayKey(data.server_now_ms, data.timezone);
  const minutes = sameDay ? Math.floor(data.today_active_ms / 60000) : null;
  const duration = minutes === null ? '—' : `${Math.floor(minutes / 60)}小时${minutes % 60}分`;
  const windows = known ? mergeWindows(data.windows, serverNow) : [];
  const ticks = known ? timelineTicks(serverNow, data.timezone) : [];
  const position = (at: number) => `${(at - serverNow) / TIMELINE_MS * 100}%`;

  return <section className="free-activity" aria-label="每日自由活动" data-paused={paused || !visible}>
    <header className="free-activity-heading"><span>今日自由活动 <b>{duration}</b></span>
      <button type="button" aria-pressed={!!paused} disabled={changing || !known || typeof data?.autonomy?.still !== 'boolean' || (!!paused && unknownLocked)} onClick={() => void changeStill()} aria-label={paused ? '明确恢复自主活动' : '静止自主活动，后台工作继续'}>{changing ? '提交中…' : paused ? '继续' : '静止'}</button>
      {unknownLocked && <button type="button" disabled={changing} onClick={() => void changeStill(true)}>清除unknown</button>}
    </header>
    {actionError && <p role="alert">{actionError}</p>}
    <div className="free-activity-state" title={known && data.goal ? data.goal : undefined}>
      <span role="status" className={failure ? 'text-warn' : undefined}>{state}</span>
      {current && !failure && remainingTime(data, serverNow)}
    </div>
    {failure && <div className="free-activity-failure">
      <p>{hint || '本轮自由活动执行失败，请查看运行日志。'}</p>
      {retry && <p>{retry}</p>}
      {hint?.startsWith('上下文预算不足') && <>
        <p><a href="#settings?section=models">设置 → 模型与配置</a> → 配置项 → 模型 → 一次回复最多多少 token（llm_max_tokens）</p>
        <p><a href="#settings?section=runtime">运行设置 → 核对模型窗口预算</a></p>
      </>}
    </div>}
    <div className="free-activity-chart" role="img" aria-label={`小鸟所在处为现在，右侧为未来12小时。半小时一格。${known ? `时区 ${data.timezone}，自由时段合计${Math.round(windows.reduce((sum, w) => sum + w.end_ms - w.start_ms, 0) / 60000)}分钟；${windows.map(w => `${new Intl.DateTimeFormat('zh-CN', { timeZone: data.timezone, month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(w.start_ms)}至${new Intl.DateTimeFormat('zh-CN', { timeZone: data.timezone, month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(w.end_ms)}`).join('；') || '无已安排自由时段'}` : '时段未知'}`}>
      <svg className={`free-activity-bird${animated ? ' is-flying' : ''}`} viewBox="0 0 64 64" aria-hidden="true" fill="none">
        <path d="M17 39 5 32l5 13c4 9 13 13 22 10 9-3 15-10 15-18 0-7-4-12-10-12-7 0-11 6-11 12z" stroke="currentColor" strokeWidth="2" strokeLinejoin="round" />
        <path d="m47 33 11 5-11 3" stroke="currentColor" strokeWidth="2" strokeLinejoin="round" />
        <circle cx="40" cy="32" r="1.9" fill="currentColor" />
        <path d="M23 55l-2 5M33 54l2 6" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
        <path className="free-activity-wing" d="M17 44q6-9 14 0q-7 8-14 0" stroke="currentColor" strokeWidth="1.4" />
      </svg>
      <div className="free-activity-axis" aria-hidden="true" data-known={!!known}>
        {windows.map(w => <span className="free-activity-window" key={w.start_ms} style={{ left: position(w.start_ms), width: `${(w.end_ms - w.start_ms) / TIMELINE_MS * 100}%` }} />)}
        {ticks.map(t => <span className={`free-activity-tick${t.midnight ? ' is-midnight' : ''}`} key={t.at} style={{ left: position(t.at) }}>
          {t.label && <small style={{ transform: t.at > serverNow + TIMELINE_MS * .92 ? 'translateX(-100%)' : t.at < serverNow + TIMELINE_MS * .08 ? 'none' : undefined }}>{t.midnight ? '0' : t.label}</small>}
          {t.midnight && <small className="date" style={{ transform: t.at > serverNow + TIMELINE_MS * .75 ? 'translateX(-100%)' : 'none' }}>{t.label}</small>}
        </span>)}
      </div>
    </div>
    <footer className="free-activity-key"><span>现在 → 12h</span><span><i />自由 <i />平常</span></footer>
  </section>;
}
