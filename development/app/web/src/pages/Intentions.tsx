/** 意向是单独的记录。关联委托仅引用编号，修订时只交更改过的字段。 */
import { useEffect, useRef, useState } from 'react';
import { Area, Btn, Err, Input, Loading, Select } from '../components/ui';
import { api, errText } from '../lib/api';
import { cut, ts } from '../lib/format';
import { ObservationList, type ObservationEdit } from './Observations';
import './Intentions.css';

const states = { active: '进行中', paused: '已暂停', closed: '已结束' };
const routineNames = { memory: '记忆整理', associations: '联想词整理' };
const reports = { changes: '有变化才说', each: '每次检查后都想听到结果' };
const repeats = { daily: '每天', weekly: '每周', monthly: '每月', month_end: '每月末' };
const browserZone = () => Intl.DateTimeFormat().resolvedOptions().timeZone;
type Commitment = { to: string; report: keyof typeof reports };
const linkKinds = { person: '人物', task: '委托', memory: '记忆', source: '出处', space: '作品' };
const kinds = { time: '约定时间', person: '遇见某人', context: '聊起某事', event: '出现事件', absence: '到时仍未发生' };
const options = (names: Record<string, string>) => Object.entries(names).map(([value, label]) => ({ value, label }));
type Link = { kind: keyof typeof linkKinds; ref: string };
type Condition = {
  condition_id?: string;
  kind: keyof typeof kinds;
  spec: Record<string, unknown>;
  next_due_ms: number | null;
};
type Draft = {
  state: keyof typeof states;
  title: string;
  body: string;
  reason: string;
  next_thought: string;
  commitment?: Commitment | null;
  links: Link[];
  conditions: Condition[];
};
// 内置身份由服务端提供，不进入编辑草稿或保存参数。
export type Intention = Draft & {
  id: string; revision: number; source: string; created_ms: number; updated_ms: number;
  routine?: keyof typeof routineNames;
};
type Detail = Intention & { history: Intention[] };
export type Page = { items: Intention[]; next_cursor: string | null; total: number };

function editable(row?: Intention): Draft {
  const { state = 'active', title = '', body = '', reason = '', next_thought = '', links = [], conditions = [] } = row ?? {};
  return { state, title, body, reason, next_thought, links, conditions,
    ...(row?.commitment && { commitment: row.commitment }) };
}
function changed(base: Draft, draft: Draft) {
  return Object.fromEntries(Object.entries(draft).filter(([k, v]) => {
    const old = base[k as keyof Draft];
    return old !== v && JSON.stringify(old) !== JSON.stringify(v);
  }));
}
function replace<T>(list: T[], index: number, item: T) {
  return list.map((v, i) => i === index ? item : v);
}

const keyFields = {
  time: null,
  person: { key: 'uid', label: '人物 UID' },
  context: { key: 'query', label: '话题或线索' },
  event: { key: 'key', label: '事件标识' },
  absence: { key: 'key', label: '事件标识' },
};
const timed = (c: Condition) => c.kind === 'time' || c.kind === 'absence';
const dateText = (ms: number) => new Date(ms).toLocaleString('zh-CN', { hour12: false });
function sourceText(source: string) {
  if (source === 'management') return '管理端';
  if (source === 'builtin:calendar') return '内置日历';
  return source === 'model' || source.startsWith('model:') ? '竹鸟' : source;
}

// 表单显示原约定时间，不把周期的下一次、或已经消费的空值当成改期。
function localTime(c: Condition) {
  const ms = c.spec.at ? Date.parse(String(c.spec.at)) : c.next_due_ms;
  if (ms === null) return '';
  const d = new Date(ms);
  if (!Number.isFinite(d.getTime())) return '';
  return new Date(ms - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}
function reschedule(c: Condition, local: string): Condition {
  const d = new Date(local);
  // 夏令时跳过的本地时刻会被 Date 自动顺延，不能把它当作用户选定的时间。
  const offset = -d.getTimezoneOffset();
  const pad = (x: number) => String(x).padStart(2, '0');
  const zone = (offset < 0 ? '-' : '+') + pad(Math.floor(Math.abs(offset) / 60)) + ':' + pad(Math.abs(offset) % 60);
  if (!Number.isFinite(d.getTime()) || Date.parse(local + zone) !== d.getTime()) {
    const spec = { ...c.spec };
    delete spec.at;
    return { ...c, spec, next_due_ms: null };
  }
  const spec = { ...c.spec, at: local + zone, ...(c.spec.repeat ? { zone: browserZone() } : {}) };
  return { ...c, spec, next_due_ms: d.getTime() };
}
function calendar(c: Condition, repeat: string): Condition {
  const spec = { ...c.spec };
  if (repeat) {
    delete spec.interval_ms;
    spec.repeat = repeat;
    spec.zone = browserZone();
    // 兼容旧的仅有 next_due_ms 的时间条件；不以推进后的时间覆盖原锚点。
    if (!spec.at && c.next_due_ms != null && localTime(c)) spec.at = new Date(c.next_due_ms).toISOString();
  } else {
    delete spec.repeat;
    delete spec.zone;
  }
  return { ...c, spec };
}
const zoneText = (zone: unknown) => zone === 'local' ? '本机时区' : String(zone ?? '');
function describe(c: Condition) {
  const field = keyFields[c.kind];
  const when = c.spec.at || (c.next_due_ms === null ? '' : dateText(c.next_due_ms));
  const repeat = repeats[c.spec.repeat as keyof typeof repeats];
  return [kinds[c.kind], field && c.spec[field.key], when, repeat, zoneText(c.spec.zone),
    c.spec.interval_ms && `每 ${c.spec.interval_ms} 毫秒`].filter(Boolean).join(' · ');
}

function interval(c: Condition, value: string) {
  const spec = { ...c.spec };
  if (!value.trim()) delete spec.interval_ms;
  else spec.interval_ms = Number.isSafeInteger(Number(value)) ? Number(value) : value;
  return { ...c, spec };
}

async function readDetail(id: string, minimum = 1) {
  const row = await api.get<Detail>('/intentions/' + encodeURIComponent(id) + '?history=true');
  if (row.id !== id || !Number.isSafeInteger(row.revision) || row.revision < minimum) throw Error('返回的意向编号或版本不符。');
  if (!Array.isArray(row.history)) throw Error('未读到版本历史。');
  return row;
}

export function Intentions({ target }: { target?: string } = {}) {
  const [filter, setFilter] = useState('');
  const [cursors, setCursors] = useState(['']);
  const [page, setPage] = useState<Page | null>(null);
  const [listError, setListError] = useState('');
  const [selected, setSelected] = useState<Detail | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [reading, setReading] = useState(false);
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  const [detail, setDetail] = useState(false);
  const [pending, setPending] = useState('');
  const [stale, setStale] = useState('');
  const [failedId, setFailedId] = useState('');
  const [observation, setObservation] = useState<ObservationEdit>('idle');
  const request = useRef(0);
  const writing = useRef(false);
  const listQuery = useRef('');
  const initial = useRef(true);
  const reader = useRef<HTMLDivElement>(null);
  const index = useRef<HTMLDivElement>(null);
  const alert = useRef<HTMLDivElement>(null);
  const moveFocus = useRef(false);

  useEffect(() => {
    let active = true;
    const query = new URLSearchParams({ state: filter, cursor: cursors.at(-1)!, limit: '20' });
    if (query.toString() !== listQuery.current) setPage(null);
    listQuery.current = query.toString();
    setListError('');
    api.get<Page>('/intentions?' + query)
      .then(result => { if (active) setPage(result); })
      .catch(e => { if (active) setListError(errText(e)); });
    return () => { active = false; };
  }, [filter, cursors]);

  const changes = draft ? changed(editable(selected ?? undefined), draft) : {};
  const routine = selected?.routine;
  const commitment = draft?.commitment;
  const dirty = Object.keys(changes).length > 0;
  const observing = observation !== 'idle';
  const locked = dirty || saving || observing;
  const history = selected?.history.filter(h => h.revision !== selected.revision).sort((a, b) => b.revision - a.revision) ?? [];

  function show(showDetail: boolean) {
    moveFocus.current = true;
    setDetail(showDetail);
  }

  useEffect(() => {
    if (!moveFocus.current) return;
    moveFocus.current = false;
    const panel = detail ? reader.current : index.current;
    panel?.focus({ preventScroll: true });
    panel?.scrollIntoView({ block: 'start' });
  }, [detail, pending, reading]);

  useEffect(() => { if (error) alert.current?.scrollIntoView({ block: 'nearest' }); }, [error]);

  async function open(id?: string, auto = false) {
    if (writing.current || observation === 'saving') return;
    const ticket = ++request.current;
    initial.current = false;
    setObservation('idle');
    if (!auto) show(true);
    setPending('');
    setFailedId('');
    setStale('');
    setError('');
    setSelected(null);
    setDraft(id ? null : editable());
    setReading(!!id);
    if (!id) return;
    try {
      const result = await readDetail(id, page?.items.find(i => i.id === id)?.revision);
      if (request.current !== ticket) return;
      setSelected(result);
      setDraft(editable(result));
    } catch (e) {
      if (request.current === ticket) { setError(errText(e)); setFailedId(id); }
    } finally {
      if (request.current === ticket) setReading(false);
    }
  }

  useEffect(() => {
    // 首次打开显示最近一条；窄窗仍从列表进入，不在刷新或翻页时重置选择。
    if (initial.current && !target && page?.items[0]) void open(page.items[0].id, true);
  }, [page]);

  function follow(id: string) {
    void open(id === 'new' ? undefined : id);
  }

  useEffect(() => {
    if (target && target !== selected?.id) {
      if (locked) { show(true); setPending(target); }
      else follow(target);
      return;
    }
    if (target) show(true);
    if (!selected || writing.current) return;
    // Activity 再连接时核对同一条、同一版。保留未保存表单，不自动将草稿套到新版本。
    const ticket = ++request.current;
    readDetail(selected.id, selected.revision).then(row => {
      if (request.current !== ticket) return;
      if (row.revision !== selected.revision) {
        setStale(`版本已变化（现为第 ${row.revision} 版），此处仍是旧版。请重读后编辑。`);
        return;
      }
      setStale('');
      if (!locked) { setSelected(row); setDraft(editable(row)); }
    }).catch(e => {
      if (request.current === ticket) setStale('核对失败，显示上次读取的版本：' + errText(e));
    });
    return () => { if (ticket === request.current) request.current++; };
  }, [target]);

  async function save() {
    if (!draft || !dirty || writing.current || observing || !draft.body.trim()) return;
    if (routine) {
      const [clock] = draft.conditions;
      if (commitment || draft.conditions.length !== 1 || clock.kind !== 'time'
          || !Object.hasOwn(repeats, String(clock.spec.repeat)) || clock.spec.interval_ms !== undefined)
        return setError('内置整理只能使用一条日历重复时间，不能绑定反馈约定。');
    }
    if (commitment?.to && commitment.to !== 'local:desktop') {
      const target = /^(?:private|group):([1-9][0-9]*)$/.exec(commitment.to);
      if (!target || !Number.isSafeInteger(Number(target[1])))
        return setError('请核对反馈目的地：留空、local:desktop、private:QQ号或 group:群号。号码须为有效正整数，不含空格和前导零。');
    }
    if (draft.links.some(link => !link.ref.trim())) return setError('请补上关联编号或出处，或移除空行。');
    for (const c of draft.conditions) {
      const field = keyFields[c.kind];
      if (field && !String(c.spec[field.key] ?? '').trim()) return setError('请填写' + field.label + '。');
      if (timed(c) && !localTime(c) && !selected?.conditions.includes(c)) return setError('请填写约定的本地时间。');
      const period = c.spec.interval_ms;
      if (c.spec.repeat !== undefined && !selected?.conditions.includes(c)) {
        const { repeat, at, zone } = c.spec;
        if (c.kind !== 'time' || !Object.hasOwn(repeats, String(repeat)) || period !== undefined)
          return setError('日历重复只适用于时间条件，不能同时设置固定间隔。');
        if (!zone || zone !== browserZone() || typeof at !== 'string' || !/(Z|[+-]\d\d:\d\d)$/.test(at))
          return setError('请按浏览器所在时区重新填写首次时间。');
        const first = new Date(at);
        if (repeat === 'month_end' && first.getDate() !== new Date(first.getFullYear(), first.getMonth() + 1, 0).getDate())
          return setError('每月末重复时，首次时间必须是当地月末的最后一天。');
      }
      if (timed(c) && period !== undefined && (!Number.isSafeInteger(period) || Number(period) < 1)) return setError('周期须为正整数毫秒，或留空。');
    }
    request.current++;
    writing.current = true;
    setSaving(true);
    setError('');
    try {
      const result = await api.post<Intention>('/intentions', {
        expected_revision: selected?.revision ?? 0,
        record: selected ? { id: selected.id, ...changes } : draft,
      });
      if (!result.id || (selected && result.id !== selected.id) || result.revision !== (selected?.revision ?? 0) + 1)
        throw Error('保存回执的意向编号或版本不符，请重读确认。');
      if (result.routine !== routine) throw Error('保存回执的事务类型不符，请重读确认。');
      setSelected({ ...result, history: [...(selected?.history ?? []), result] });
      setStale('');
      setDraft(editable(result));
      setCursors(current => selected ? [...current] : ['']);
    } catch (e) {
      setError(errText(e) + '。草稿仍在此处。');
    } finally {
      writing.current = false;
      setSaving(false);
    }
  }

  const edit = (patch: Partial<Draft>) => {
    if (draft && !writing.current) {
      request.current++;
      const next = { ...draft, ...patch };
      // 只在解除已保存的约定时发送 null，撤回新勾选仍按普通想法保存。
      if (!selected?.commitment && next.commitment === null) delete next.commitment;
      setDraft(next);
      setError('');
    }
  };

  return (
    <div className="idea-page">
      <details className="mb-4 text-sm leading-6">
        <summary className="text-leaf">意向和观察怎么用？</summary>
        <p>想做一本花历，先新增意向。不设条件也能回看，但不会自动到期；答应替人交付时，另到<a href="#tasks">任务现场</a>跟进。</p>
        <p>想在指定时间再想起，就添加时间条件。人物或语境条件只看主动完整查阅的新消息。开启意向唤醒后，命中只提供线索，不保证发消息。</p>
        <p>想等花期表更新，先给意向添加事件并保存，再新增观察，绑定事件、固定来源和间隔。试跑不等于登记。首次成功建立基线，不算新增。约定按次反馈时，首检和未变化也会给竹鸟线索。</p>
        <p className="flex flex-wrap gap-x-4">工具说明：
          <a href="#tools?name=intentions">保存与修订意向</a>
          <a href="#tools?name=observations">试跑、登记与查看观察</a>
          <a href="#tools?name=read_method">读取长期关注方法</a>
        </p>
      </details>
      <div className="idea-layout" data-detail={detail}>
        <div ref={index} tabIndex={-1} className="idea-index">
          <div className="idea-header">
            <h2>意向</h2>
            <Btn kind="primary" disabled={locked} onClick={() => void open()}>新增意向</Btn>
          </div>
          <a className="text-sm" href="#corpus">记忆与联想词整理 · 查看进度与排期 →</a>
          <div className="flex flex-wrap items-center gap-2">
            <Select label="按状态筛选" value={filter} options={[{ value: '', label: '全部状态' }, ...options(states)]}
              onChange={v => { setFilter(v); setCursors(['']); }} />
            <Btn onClick={() => setCursors([''])}>刷新列表</Btn>
          </div>
          {draft && <Btn className="idea-back" onClick={() => show(true)}>{locked ? '继续编辑' : '返回详情'}</Btn>}
          {listError ? <Err msg={listError} /> : !page ? <Loading what="读意向" /> : <>
            <div className="idea-list overflow-auto">
              {!page.items.length && <p className="py-3 text-mute">没有符合条件的意向。</p>}
              {page.items.map(item => (
                <button key={item.id} type="button"
                  disabled={locked} aria-current={item.id === selected?.id} onClick={() => void open(item.id)}>
                  <strong>{cut(item.title || item.body, 40)}</strong>
                  <span>{item.routine ? '内置 · ' + routineNames[item.routine] + ' · ' : item.commitment && '已接约定 · '}
                    {states[item.state]} · {ts(item.updated_ms)}</span>
                </button>
              ))}
            </div>
            <div className="idea-pager">
              <Btn disabled={cursors.length < 2} onClick={() => setCursors(cursors.slice(0, -1))}>上一页</Btn>
              <span className="text-mute">第 {cursors.length} 页 · 共 {page.total} 条</span>
              <Btn disabled={!page.next_cursor} onClick={() => page.next_cursor && setCursors([...cursors, page.next_cursor])}>下一页</Btn>
            </div>
          </>}
        </div>

        <div ref={reader} tabIndex={-1} className="idea-editor">
          <Btn className="idea-back" onClick={() => show(false)}>返回列表</Btn>
          {pending && <div className="idea-prompt" role="alert">
            <p>当前还有未保存的编辑。要{pending === 'new' ? '新增意向' : '打开意向 ' + pending} 吗？</p>
            <Btn onClick={() => setPending('')}>继续当前编辑</Btn>
            <Btn disabled={saving || observation === 'saving'} onClick={() => follow(pending)}>{dirty || observing ? '放弃草稿并打开' : '打开目标'}</Btn>
          </div>}
          {stale && <p className="text-warn" role="alert">{stale}</p>}
          {reading ? <Loading what="读意向与历史" /> : !draft ? (
            error ? <><Err msg={error} /><Btn onClick={() => void open(failedId)}>重试读取意向</Btn></> :
              <p className="text-mute">选一条查看详情与历史，或新增意向。</p>
          ) : <>
            <div className="idea-header">
              <h2>{selected ? cut(selected.title || selected.body, 56) : '新意向'}</h2>
              {selected && <span className="text-mute">{states[selected.state]} · 第 {selected.revision} 版</span>}
            </div>
            <fieldset disabled={saving} className="min-w-0 space-y-3">
              {selected && <legend className="mb-3 text-mute">
                {sourceText(selected.source)} · {dateText(selected.updated_ms)} · {selected.id}
              </legend>}
              <div className="idea-title">
                <label className="flex min-w-0 items-center gap-2">标题
                  <Input label="标题" placeholder="可留空" value={draft.title} onChange={title => edit({ title })} />
                </label>
                <label>状态 <Select label="意向状态" value={draft.state}
                  options={options({ active: selected && selected.state !== 'active' ? '重新开始' : '进行中', paused: '暂停', closed: '结束' })}
                  onChange={state => edit({ state: state as Draft['state'] })} /></label>
              </div>
              <label className="block">正文（必填）
                <Area label="正文" rows={3} value={draft.body} onChange={body => edit({ body })} />
              </label>
              {routine ? <div className="idea-commitment">
                <strong>内置事务 · {routineNames[routine]}</strong>
                <p>由署理和每日学习开关共同控制，不依赖普通意向唤醒。到点只提供整理机会，读哪些材料、是否写入由竹鸟决定，不自动汇报。</p>
                <p>可单独改期、暂停、恢复或结束。改期后不再跟随默认整点。</p>
                <p className="flex flex-wrap gap-x-4">
                  <a href="#corpus">查看两项整理进度 →</a>
                  <a href="#settings?section=models">署理与默认整点设置 →</a>
                  {routine === 'associations' && <a href="#context-links">查看上下文联想 →</a>}
                </p>
              </div> : <div className="idea-commitment">
                <label className="flex items-center gap-2">
                  <input type="checkbox" aria-label="记录已接约定" checked={!!commitment}
                    onChange={e => edit({ commitment: e.target.checked
                      ? selected?.commitment ?? { to: '', report: 'changes' } : null })} />
                  记录已接约定
                </label>
                <p className="text-mute">这里只记录已有约定。是否接下、何时行动、是否表达，都由竹鸟自己决定。</p>
                {commitment ? <>
                  <div className="idea-pair">
                    <label>反馈节奏
                      <Select label="反馈节奏" options={options(reports)} value={commitment.report}
                        onChange={report => edit({ commitment: { ...commitment, report: report as Commitment['report'] } })} />
                    </label>
                    <label>反馈目的地（可选）
                      <Input label="反馈目的地" value={commitment.to} placeholder="留空不指定收件人"
                        onChange={to => edit({ commitment: { ...commitment, to } })} />
                    </label>
                  </div>
                  <p className="text-mute">可填 local:desktop、private:数字 或 group:数字。记录偏好不会授权或自动发送消息。</p>
                </> : selected?.commitment && <p className="text-warn">保存后解除约定，保留意向、条件和关联。</p>}
              </div>}
              <div className="idea-pair">
                <label>来由或修订说明
                  <Area label="来由或修订说明" rows={2} value={draft.reason} onChange={reason => edit({ reason })} />
                </label>
                <label>下一步想法
                  <Area label="下一步想法" rows={2} value={draft.next_thought} onChange={next_thought => edit({ next_thought })} />
                </label>
              </div>
              <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line pt-2">
                <span>关联（可选）</span>
                <Btn onClick={() => edit({ links: [...draft.links, { kind: 'person', ref: '' }] })}>添加关联</Btn>
              </div>
              {draft.links.map((link, i) => (
                <div key={i} className="flex flex-wrap items-center gap-2">
                  <Select label="关联类型" value={link.kind} options={options(linkKinds)}
                    onChange={kind => edit({ links: replace(draft.links, i, { ...link, kind: kind as Link['kind'] }) })} />
                  <Input label="关联编号或出处" placeholder="关联编号或出处" value={link.ref} className="basis-32"
                    onChange={ref => edit({ links: replace(draft.links, i, { ...link, ref }) })} />
                  {link.kind === 'space' && link.ref.trim() && <a href={'#spaces?id=' + encodeURIComponent(link.ref.trim())}>查看作品 →</a>}
                  {link.kind === 'task' && link.ref.trim() && <a href="#tasks">查看任务 →</a>}
                  {link.kind === 'source' && link.ref.trim() && !/^[a-z][a-z0-9+.-]*:\/\//i.test(link.ref.trim())
                    && <a href={'#tools?name=read_file&path=' + encodeURIComponent(link.ref.trim())}>读取文件来源 →</a>}
                  <Btn onClick={() => edit({ links: draft.links.filter((_, n) => n !== i) })}>移除关联</Btn>
                </div>
              ))}
              <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line pt-2">
                {routine ? <span>整理时间（日历重复）</span> : <>
                  <span>想起的条件（可选）</span>
                  <Btn onClick={() => edit({ conditions: [...draft.conditions, { kind: 'time', spec: {}, next_due_ms: null }] })}>添加条件</Btn>
                </>}
              </div>
              {draft.conditions.map((c, i) => {
                const field = keyFields[c.kind];
                const update = (item: Condition) => edit({ conditions: replace(draft.conditions, i, item) });
                return (
                  <div key={c.condition_id ?? i} className="space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      {!routine && <Select label="条件类型" value={c.kind} options={options(kinds)}
                        onChange={kind => update({ ...c, kind: kind as Condition['kind'], spec: {}, next_due_ms: null })} />}
                      {field && <Input label={field.label} placeholder={field.label} className="basis-32"
                        value={String(c.spec[field.key] ?? '')}
                        onChange={v => update({ ...c, spec: { ...c.spec, [field.key]: v } })} />}
                      {timed(c) && <>
                        <label>本地时间 <Input label="本地时间" type="datetime-local" value={localTime(c)} onChange={v => update(reschedule(c, v))} /></label>
                        {c.kind === 'time' && <label>日历重复 <Select label="日历重复" value={String(c.spec.repeat ?? '')}
                          options={routine ? options(repeats) : [{ value: '', label: c.spec.interval_ms != null ? '固定间隔' : '仅一次' }, ...options(repeats)]}
                          onChange={v => update(calendar(c, v))} /></label>}
                        {!routine && !c.spec.repeat && <details className="idea-interval">
                          <summary>{c.spec.interval_ms == null ? '固定间隔（可选）' : '每 ' + c.spec.interval_ms + ' 毫秒'}</summary>
                          <label>周期（毫秒） <Input label="周期（毫秒）" className="w-32" placeholder="留空不重复"
                            value={String(c.spec.interval_ms ?? '')} onChange={v => update(interval(c, v))} /></label>
                        </details>}
                      </>}
                      {!routine && <Btn onClick={() => edit({ conditions: draft.conditions.filter((_, n) => n !== i) })}>移除条件</Btn>}
                    </div>
                    {!!c.spec.repeat && <p className="text-mute">
                      按 {zoneText(c.spec.zone)} 重复。{c.spec.repeat === 'month_end' ? '首次请选择月末最后一天。' : '从首次时间算起。'}
                      {c.spec.zone !== browserZone() && '修改时间或周期将改用浏览器时区 ' + browserZone() + '。'}
                    </p>}
                    {timed(c) && <p className="text-mute">
                      {c.spec.at ? (routine ? '首次：' : '约定：') + String(c.spec.at) + ' · ' : ''}
                      {c.next_due_ms === null ? '未安排下一次' : (draft.state === 'active' ? '下一次：' : '原定时间：') + dateText(c.next_due_ms)}
                    </p>}
                  </div>
                );
              })}
            </fieldset>
            {error && <div ref={alert}><Err msg={error} /></div>}
            <div className="my-3 flex flex-wrap items-center gap-2">
              <Btn kind="primary" disabled={!dirty || !draft.body.trim() || saving || observing} onClick={() => void save()}>
                {saving ? '正在保存…' : '保存意向'}
              </Btn>
              {selected ? (
                <Btn disabled={saving || observing} onClick={() => void open(selected.id)}>{dirty ? '放弃修改并重读' : '重读此条'}</Btn>
              ) : (
                <Btn disabled={saving} onClick={() => { setDraft(null); setError(''); show(false); }}>放弃新增</Btn>
              )}
              {observing ? <span className="text-warn">请先保存或取消观察编辑，再修订意向。</span>
                : dirty && <span className="text-warn">改动尚未保存</span>}
            </div>
            {selected && <details key={selected.id} className="border-t border-line py-3">
              <summary className="cursor-pointer">历史版本（{history.length}）</summary>
              {history.map(h => (
                <section key={h.revision} className="space-y-1 border-b border-line py-3 whitespace-pre-wrap">
                  <p className="text-mute">第 {h.revision} 版 · {sourceText(h.source)} · {dateText(h.updated_ms)} · {states[h.state]}</p>
                  {h.title && <strong>{h.title}</strong>}
                  <p>{h.body}</p>
                  {h.commitment && <p>已接约定：{reports[h.commitment.report]} · {h.commitment.to || '未指定收件人'}</p>}
                  {h.reason && <p>来由：{h.reason}</p>}
                  {h.next_thought && <p>下一步：{h.next_thought}</p>}
                  {h.links.map((l, i) => <p key={i}>{linkKinds[l.kind]}：{l.kind === 'space'
                    ? <a href={'#spaces?id=' + encodeURIComponent(l.ref)}>{l.ref}</a>
                    : l.kind === 'task' ? <a href="#tasks">{l.ref}</a> : l.ref}</p>)}
                  {h.conditions.map((c, i) => <p key={i}>条件：{describe(c)}</p>)}
                </section>
              ))}
            </details>}
            {selected && !routine && <ObservationList key={selected.id + ':' + selected.revision} item={selected}
              onEdit={setObservation} disabled={saving || !!stale} />}
          </>}
        </div>
      </div>
    </div>
  );
}
