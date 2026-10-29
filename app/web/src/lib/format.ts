/** 小工具：时间、数字、裁字。界面上到处都要用。 */

export function num(v: unknown, fallback = 0): number {
  const n = typeof v === 'number' ? v : Number(v);
  return Number.isFinite(n) ? n : fallback;
}

/** 毫秒时间戳 → 「10-19 00:12」；今天只显示时分 */
export function ts(ms: unknown, withDate = true): string {
  const n = num(ms);
  if (!n) return '—';
  const d = new Date(n);
  if (Number.isNaN(d.getTime())) return '—';
  const p = (v: number) => String(v).padStart(2, '0');
  const hm = `${p(d.getHours())}:${p(d.getMinutes())}`;
  const today = new Date();
  const sameDay = d.toDateString() === today.toDateString();
  if (!withDate || sameDay) return hm;
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${hm}`;
}

/** 秒 → 「3 分 20 秒」 */
export function dur(sec: unknown): string {
  const s = Math.max(0, Math.round(num(sec)));
  if (s < 60) return `${s} 秒`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} 分 ${s % 60} 秒`;
  return `${Math.floor(m / 60)} 时 ${m % 60} 分`;
}

export function cut(s: unknown, n = 60): string {
  const t = String(s ?? '');
  return t.length > n ? t.slice(0, n) + '…' : t;
}

export function bytes(v: unknown): string {
  let n = num(v);
  const unit = ['B', 'KB', 'MB', 'GB'];
  let i = 0;
  while (n >= 1024 && i < unit.length - 1) {
    n /= 1024;
    i++;
  }
  return `${n < 10 && i > 0 ? n.toFixed(1) : Math.round(n)} ${unit[i]}`;
}

/** 列表里的字段可能叫这几种名字，取第一个有值的（后端字段名不完全统一） */
export function pick<T = unknown>(row: Record<string, unknown> | null | undefined, ...names: string[]): T | undefined {
  if (!row) return undefined;
  for (const n of names) {
    const v = row[n];
    if (v !== undefined && v !== null && v !== '') return v as T;
  }
  return undefined;
}

export function arr<T = Record<string, unknown>>(v: unknown): T[] {
  return Array.isArray(v) ? (v as T[]) : [];
}

/** 将会话标识转换为已知的显示名称。 */
export function whereLabel(where: string, names?: Record<string, string>): string {
  const w = String(where || '');
  if (names && names[w]) return names[w];
  const [kind, id] = w.split(':');
  if (kind === 'group') return `群 ${id}`;
  if (kind === 'private') return `私聊 ${id}`;
  return w || '—';
}
