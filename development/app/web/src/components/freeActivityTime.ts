export const DAY_MS = 24 * 60 * 60 * 1000;
export const TIMELINE_MS = 12 * 60 * 60 * 1000;
export type ActivityWindow = { start_ms: number; end_ms: number; kind: 'scheduled' | 'temporary' };
export type FreeActivityStatus = {
  ok: true;
  server_now_ms: number;
  timezone: string;
  enabled: boolean;
  state: 'idle' | 'active' | 'resting' | 'responding' | 'wrapping' | 'ended' | 'error' | 'waiting' | 'unknown' | 'still' | 'stopping';
  goal: string;
  started_ms: number | null;
  deadline_ms: number | null;
  rest_until_ms: number | null;
  rest_reason?: 'failure' | 'voluntary' | '';
  failure_hint?: string;
  today_active_ms: number;
  windows: ActivityWindow[];
  last_error: string;
};

export function validStatus(value: unknown): value is FreeActivityStatus {
  if (!value || typeof value !== 'object') return false;
  const s = value as FreeActivityStatus;
  const timestamp = (n: unknown) => typeof n === 'number' && Number.isFinite(n) && Math.abs(n) <= 8.64e15 - DAY_MS;
  if (s.ok !== true || !timestamp(s.server_now_ms) || typeof s.enabled !== 'boolean' ||
      !['idle', 'active', 'resting', 'responding', 'wrapping', 'ended', 'error', 'waiting', 'unknown', 'still', 'stopping'].includes(s.state) ||
      typeof s.goal !== 'string' || typeof s.last_error !== 'string' ||
      (s.rest_reason !== undefined && !['failure', 'voluntary', ''].includes(s.rest_reason)) ||
      (s.failure_hint !== undefined && typeof s.failure_hint !== 'string') ||
      ![s.started_ms, s.deadline_ms, s.rest_until_ms].every(n => n === null || timestamp(n)) ||
      !Number.isFinite(s.today_active_ms) || s.today_active_ms < 0 ||
      !Array.isArray(s.windows) || !s.windows.every(w => w && timestamp(w.start_ms) && timestamp(w.end_ms) &&
        w.end_ms > w.start_ms && ['scheduled', 'temporary'].includes(w.kind))) return false;
  try {
    if (typeof s.timezone !== 'string' || !s.timezone) return false;
    new Intl.DateTimeFormat('en', { timeZone: s.timezone }).format(s.server_now_ms);
    return true;
  } catch { return false; }
}

/** 暂停结束仅解除等待，不表示已安排执行。到本时段截止时没有重试窗口。 */
export function failurePauseTime(data: FreeActivityStatus, now: number) {
  const until = data.rest_until_ms;
  if (until === null || until <= now) return '';
  if (data.deadline_ms !== null && until >= data.deadline_ms) return '暂停至本时段结束。';
  const parts = new Intl.DateTimeFormat('zh-CN', {
    timeZone: data.timezone, month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
  }).formatToParts(until);
  const field = (type: string) => parts.find(p => p.type === type)?.value;
  const time = `${field('month')}月${field('day')}日 ${field('hour')}:${field('minute')}:${field('second')}`;
  return `下次最早可尝试：${time}（${data.timezone}）。`;
}

/** Minute precision keeps the visible countdown calm; only the state is a live region. */
export function remainingTime(data: FreeActivityStatus, now: number) {
  if (!data.enabled || !['active', 'responding', 'resting'].includes(data.state) || data.deadline_ms === null || data.deadline_ms <= now) return '';
  const minutes = Math.ceil((data.deadline_ms - now) / 60000);
  return ` · 剩余 ${Math.floor(minutes / 60)}h ${minutes % 60}m`;
}

/** Clip to the visible horizon before merging: overlapping windows count only once. */
export function mergeWindows(windows: ActivityWindow[], start: number, end = start + TIMELINE_MS) {
  const merged: { start_ms: number; end_ms: number }[] = [];
  for (const w of windows.map(w => ({ start_ms: Math.max(start, w.start_ms), end_ms: Math.min(end, w.end_ms) }))
    .filter(w => w.end_ms > w.start_ms).sort((a, b) => a.start_ms - b.start_ms)) {
    const last = merged.at(-1);
    if (last && w.start_ms <= last.end_ms) last.end_ms = Math.max(last.end_ms, w.end_ms);
    else merged.push(w);
  }
  return merged;
}

export function timelineTicks(now: number, timezone: string) {
  const clock = new Intl.DateTimeFormat('en-GB', { timeZone: timezone, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  const date = new Intl.DateTimeFormat('zh-CN', { timeZone: timezone, month: 'numeric', day: 'numeric' });
  const minute = Math.floor(now / 60000) * 60000;
  const localMinute = Number(clock.format(minute).split(':')[1]);
  const first = minute - localMinute % 30 * 60000;
  const ticks = [];
  for (let at = first; at <= now + TIMELINE_MS; at += 30 * 60000) {
    if (at < now) continue;
    const time = clock.format(at);
    const midnight = time === '00:00';
    const parts = midnight ? date.formatToParts(at) : [];
    const dateLabel = `${parts.find(p => p.type === 'month')?.value}月${parts.find(p => p.type === 'day')?.value}日`;
    ticks.push({ at, time, midnight, label: midnight ? dateLabel : time.endsWith(':00') && Number(time.slice(0, 2)) % 3 === 0 ? String(Number(time.slice(0, 2))) : '' });
  }
  return ticks;
}

export function dayKey(at: number, timezone: string) {
  return new Intl.DateTimeFormat('en-CA', { timeZone: timezone, year: 'numeric', month: '2-digit', day: '2-digit' }).format(at);
}
