/** 日历与每周课表共用同一份规划数据；日期均按上海时区解释。 */
import { useRef, useState } from 'react';
import { api, errText } from '../lib/api';
import { Btn, Card, Confirm, Err, Loading, useLoad, useToast } from '../components/ui';
import './Planner.css';

type Entry = {
  id: number; title: string; date?: string; weekday?: number;
  start_time: string; end_time: string; location: string; notes: string;
};
type Draft = Omit<Entry, 'id'>;
const WEEK = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
const ZONE = 'Asia/Shanghai';
export function shanghaiToday(now = new Date()): string {
  const parts = new Intl.DateTimeFormat('en-US', { timeZone: ZONE, year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(now);
  return ['year', 'month', 'day'].map((type) => parts.find((p) => p.type === type)!.value).join('-');
}
// 用本地年月日做纯日历运算，不把日期字符串转换成 UTC 时间戳。
const dateKey = (d: Date) => `${String(d.getFullYear()).padStart(4, '0')}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
function calendarDate(year: number, month: number, day: number): Date {
  const date = new Date(2000, 0, 1, 12);
  date.setFullYear(year, month, day);
  return date;
}
export function monthDates(month: string): string[] {
  const [year, m] = month.split('-').map(Number);
  const first = calendarDate(year, m - 1, 1);
  const offset = (first.getDay() + 6) % 7;
  const count = Math.ceil((offset + calendarDate(year, m, 0).getDate()) / 7) * 7;
  return Array.from({ length: count }, (_, i) => {
    const date = calendarDate(year, m - 1, 1 - offset + i);
    return date.getFullYear() < 1 || date.getFullYear() > 9999 ? '' : dateKey(date);
  });
}
export function validateDraft(d: Draft, weekly: boolean): string {
  if (!d.title.trim() || d.title.trim().length > 200) return '标题必填，最多 200 字。';
  if (d.location.length > 200 || d.notes.length > 2000) return '地点最多 200 字，备注最多 2000 字。';
  if (weekly ? !Number.isInteger(d.weekday) || d.weekday! < 1 || d.weekday! > 7 : !d.date || !/^\d{4}-\d{2}-\d{2}$/.test(d.date) || d.date < '0001-01-01' || dateKey(new Date(`${d.date}T12:00:00`)) !== d.date) return weekly ? '请选择星期。' : '请选择有效日期。';
  if (!weekly && !d.start_time && !d.end_time) return '';
  if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(d.start_time) || !/^([01]\d|2[0-3]):[0-5]\d$/.test(d.end_time) || d.end_time <= d.start_time) return '请填写起止时间，结束须晚于开始（不跨日）。';
  return '';
}
function checked<T extends { ok?: boolean; error?: string; detail?: string }>(result: T): T {
  if (result?.ok !== true) throw new Error(result?.error || result?.detail || '服务未确认操作成功，请重试。');
  return result;
}
const order = (a: Entry, b: Entry) => (a.start_time || '').localeCompare(b.start_time || '') || a.title.localeCompare(b.title) || a.id - b.id;

function PlannerEditor({ weekly, initial, pending, onCancel, onSave }: {
  weekly: boolean; initial: Draft; pending: boolean; onCancel: () => void; onSave: (draft: Draft) => Promise<void>;
}) {
  const [draft, setDraft] = useState(initial);
  const [error, setError] = useState('');
  const lock = useRef(false);
  const field = (key: keyof Draft, value: string | number) => setDraft((d) => ({ ...d, [key]: value }));
  return <form onSubmit={async (e) => {
    e.preventDefault();
    if (lock.current || pending) return;
    const invalid = validateDraft(draft, weekly);
    setError(invalid);
    if (invalid) return;
    lock.current = true;
    try { await onSave(draft); } catch (e) { setError(errText(e)); } finally { lock.current = false; }
  }}>
    <fieldset disabled={pending} className="planner-fields">
      <label>标题<input autoFocus required maxLength={200} value={draft.title} onChange={(e) => field('title', e.target.value)} /></label>
      {weekly ? <label>星期<select value={draft.weekday} onChange={(e) => field('weekday', Number(e.target.value))}>{WEEK.map((day, i) => <option key={day} value={i + 1}>{day}</option>)}</select></label>
        : <label>日期<input type="date" required min="0001-01-01" max="9999-12-31" value={draft.date} onChange={(e) => field('date', e.target.value)} /></label>}
      <label>开始时间<input type="time" required={weekly || !!draft.end_time} value={draft.start_time} onChange={(e) => field('start_time', e.target.value)} /></label>
      <label>结束时间<input type="time" required={weekly || !!draft.start_time} value={draft.end_time} onChange={(e) => field('end_time', e.target.value)} /></label>
      <label>地点<input maxLength={200} value={draft.location} onChange={(e) => field('location', e.target.value)} /></label>
      <label className="planner-wide">备注<textarea rows={3} maxLength={2000} value={draft.notes} onChange={(e) => field('notes', e.target.value)} /></label>
    </fieldset>
    <p className="text-mute text-[12px]">{weekly ? '每周重复；暂无节假日、学期或调课规则。' : '起止时间都留空表示全天；有时间须双填且不跨日。'} 时区：Asia/Shanghai（上海）。</p>
    {error && <Err msg={error} />}
    <div className="planner-toolbar"><button type="button" disabled={pending} onClick={onCancel}>取消</button><button className="primary" type="submit" disabled={pending}>{pending ? '保存中…' : '保存'}</button></div>
  </form>;
}

function Planner({ weekly }: { weekly: boolean }) {
  const today = shanghaiToday();
  const [month, setMonth] = useState(() => today.slice(0, 7));
  const [selected, setSelected] = useState(today);
  const days = monthDates(month);
  const validDays = days.filter(Boolean);
  const range = `${validDays[0]}:${validDays[validDays.length - 1]}`;
  const path = weekly ? '/planner/classes' : '/planner/events';
  const list = useLoad(async () => {
    const result = checked(await api.get<{ ok: boolean; items: Entry[] }>(weekly ? path : `${path}?start=${validDays[0]}&end=${validDays[validDays.length - 1]}`));
    if (!Array.isArray(result.items)) throw new Error('服务返回的列表格式不正确。');
    return { items: result.items, range };
  }, [weekly, range]);
  const items = list.data && (weekly || list.data.range === range) ? list.data.items : [];
  const [editor, setEditor] = useState<{ id?: number; draft: Draft } | null>(null);
  const [deleting, setDeleting] = useState<Entry | null>(null);
  const [pending, setPending] = useState(false);
  const mutationLock = useRef(false);
  const toast = useToast();
  const mutate = async (run: () => Promise<unknown>) => {
    if (mutationLock.current) throw new Error('正在处理上一项操作，请稍候。');
    mutationLock.current = true;
    setPending(true);
    try { await run(); list.reload(); } finally { mutationLock.current = false; setPending(false); }
  };
  const add = (weekday = 1) => setEditor({ draft: { title: '', ...(weekly ? { weekday } : { date: selected }), start_time: '', end_time: '', location: '', notes: '' } });
  const moveMonth = (delta: number) => {
    const [y, m] = month.split('-').map(Number);
    const nextDate = calendarDate(y, m - 1 + delta, 1);
    if (nextDate.getFullYear() < 1 || nextDate.getFullYear() > 9999) return;
    const next = dateKey(nextDate);
    setMonth(next.slice(0, 7)); setSelected(next);
  };
  const record = (item: Entry) => <article key={item.id} className="planner-record">
    <p className="text-mute text-[12px]">{item.start_time ? `${item.start_time}–${item.end_time}` : '全天'}</p>
    <h4>{item.title}</h4>
    {item.location && <p>地点：{item.location}</p>}
    {item.notes && <p className="whitespace-pre-wrap">{item.notes}</p>}
    <div className="planner-toolbar"><Btn disabled={pending} title={`编辑${item.title}`} onClick={() => setEditor({ id: item.id, draft: { title: item.title, ...(weekly ? { weekday: item.weekday } : { date: item.date }), start_time: item.start_time || '', end_time: item.end_time || '', location: item.location || '', notes: item.notes || '' } })}>编辑</Btn><Btn disabled={pending} kind="danger" title={`删除${item.title}`} onClick={() => setDeleting(item)}>删除</Btn></div>
  </article>;
  return <>
    <header className="chapter-intro"><p className="eyebrow">翠竹手札 · {weekly ? '每周课程' : '日常日历'}</p><p>时区：Asia/Shanghai（上海）。竹鸟可以查询这里的同一份数据。{weekly ? '课程每周重复，暂无节假日、学期或调课规则。' : '选一天，记下当天的安排。'}</p></header>
    <div className="planner-toolbar">
      {!weekly && <><Btn disabled={month === '0001-01'} onClick={() => moveMonth(-1)}>上月</Btn><strong aria-live="polite">{month.replace('-', ' 年 ')} 月</strong><Btn disabled={month === '9999-12'} onClick={() => moveMonth(1)}>下月</Btn><Btn onClick={() => { const now = shanghaiToday(); setSelected(now); setMonth(now.slice(0, 7)); }}>今天</Btn></>}
      <Btn disabled={pending} kind="primary" onClick={() => add()}>{weekly ? '新增课程' : '新增当天记录'}</Btn><Btn disabled={pending} onClick={list.reload}>刷新</Btn>
    </div>
    {editor && <Card title={editor.id !== undefined ? '编辑' : weekly ? '新增课程' : '新增日历记录'}><PlannerEditor key={`${editor.id ?? 'new'}:${editor.draft.date ?? editor.draft.weekday}`} weekly={weekly} initial={editor.draft} pending={pending} onCancel={() => setEditor(null)} onSave={async (draft) => {
      const body = { title: draft.title.trim(), ...(weekly ? { weekday: draft.weekday } : { date: draft.date }), start_time: draft.start_time, end_time: draft.end_time, location: draft.location, notes: draft.notes };
      await mutate(async () => checked(await (editor.id !== undefined ? api.put(`${path}/${editor.id}`, body) : api.post(path, body))));
      setEditor(null); toast('保存好了', 'ok');
    }} /></Card>}
    {list.loading && <Loading what="读取安排" />}
    {list.err && <Err msg={`${list.err} 已有数据和未保存内容仍保留；可点刷新重试。`} />}
    {weekly ? <Card title="每周课表"><div className="planner-scroll" tabIndex={0} role="region" aria-label="七天课表，窄屏可横向滚动"><div className="planner-week">{WEEK.map((day, i) => <section key={day} className="planner-day"><h3>{day}</h3>{items.filter((item) => item.weekday === i + 1).sort(order).map(record)}{!items.some((item) => item.weekday === i + 1) && <p className="text-mute">暂无课程</p>}<Btn disabled={pending} onClick={() => add(i + 1)}>添加{day}课程</Btn></section>)}</div></div></Card>
      : <><Card title="月历"><div className="planner-scroll" tabIndex={0} role="region" aria-label="周一开始的月历，窄屏可横向滚动"><table className="planner-month"><thead><tr>{WEEK.map((day) => <th key={day} scope="col">{day}</th>)}</tr></thead><tbody>{Array.from({ length: days.length / 7 }, (_, week) => <tr key={week}>{days.slice(week * 7, week * 7 + 7).map((day, column) => {
        if (!day) return <td key={`outside-${column}`} aria-label="超出支持日期范围" />;
        const entries = items.filter((item) => item.date === day).sort(order);
        return <td key={day}><button className={`${selected === day ? 'primary' : ''} ${day.slice(0, 7) !== month ? 'planner-outside' : ''}`} aria-pressed={selected === day} aria-current={day === today ? 'date' : undefined} aria-label={`${day}${day === today ? ' 今天' : ''}，${entries.length} 条记录`} onClick={() => setSelected(day)}><span>{Number(day.slice(-2))}{day === today ? ' · 今天' : ''}</span>{entries.slice(0, 2).map((item) => <small key={item.id}>{item.start_time || '全天'} {item.title}</small>)}{entries.length > 2 && <small>另有 {entries.length - 2} 条</small>}</button></td>;
      })}</tr>)}</tbody></table></div></Card><Card title={`${selected} 的记录`}>{items.filter((item) => item.date === selected).sort(order).map(record)}{!items.some((item) => item.date === selected) && <p className="text-mute">当天暂无记录，可新增一条。</p>}</Card></>}
    {deleting && <Confirm question={`删除“${deleting.title}”？删除后无法恢复。`} onClose={() => setDeleting(null)} onYes={async () => { await mutate(async () => checked(await api.del(`${path}/${deleting.id}`))); toast('已删除', 'ok'); }} />}
  </>;
}
export function Calendar() { return <Planner weekly={false} />; }
export function WeeklyTimetable() { return <Planner weekly />; }
