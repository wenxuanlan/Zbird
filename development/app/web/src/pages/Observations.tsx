import { useEffect, useRef, useState } from 'react';
import { Btn, Err, Input, Loading, Select, useLoad } from '../components/ui';
import { api, errText } from '../lib/api';
import { cut, ts } from '../lib/format';
import type { Intention } from './Intentions';
import './Focus.css';

type Binding = { id: string; revision: number; condition_id: string };
type Identity = Binding & { observation_id: string; rule_revision: number };
type Rule = Identity & {
  source_ref: string; max_age_ms?: number | null; script_path: string; script_version: string;
  skill_id?: string; skill_revision?: number; skill_available?: boolean;
  mode: 'fact' | 'semantic'; state: 'active' | 'paused'; initial: boolean;
  intention_state?: Intention['state']; failure_count?: number;
  next_due_ms: number | null; interval_ms: number; last_error: string;
  last_success_ms: number | null; last_run_status: string | null; last_run_ms: number | null;
  previous_run_status?: string | null; previous_run_ms?: number | null;
  last_event_kind: string | null; last_event_status: string | null; last_event_ms: number | null;
};
type Trial = {
  id: string; revision: number; status: 'ok' | 'failed'; updated_ms: number;
  diagnostic?: { step: number; op: string; expected: string; actual: string; reason: string };
};
type Run = Identity & {
  run_id: string; status: string; error: string;
  report_status?: keyof typeof reports | null; recovered?: boolean;
  started_ms: number; finished_ms: number | null;
};
type Material = Run & { source_ref: string; value: unknown; diff: unknown };
const statuses: Record<string, string> = {
  baseline: '建立基线（不算新增）', initial: '首次结果（不算新增）', unchanged: '未变化', changed: '有变化',
  failed: '失败', running: '检查中', unknown: '结果未知', cancelled: '已取消', stale: '已过期',
};
const clues: Record<string, string> = {
  baseline: '基线线索', unchanged: '未变化线索', changed: '变化线索', initial: '首次线索',
  failed: '故障线索', restored: '恢复线索',
};
const clueStates: Record<string, string> = {
  pending: '待看', claimed: '已领取', seen: '已看过线索，不代表已交付', unknown: '是否看过未知', invalid: '已撤回',
};
const reports = { confirmed: '发送已确认', unknown: '发送未确认', not_sent: '未发送', partial: '部分发送' };
const eachCheck = '每次检查成功都给竹鸟线索，首次建立基线，不算新增。';
const failures: Record<string, string> = {
  stale_source: '文件已过期，请先更新来源文件', source_denied: '请在管理端确认完整 HTTPS 来源',
  file_unavailable: '工作区文件无法读取', skill_unavailable: '指定技能版本不可用',
  capability_unavailable: '取数工具不可用', timeout: '检查超时', network: '网络请求失败',
  http_status: '来源未返回 HTTP 200', unsupported_encoding: '不支持该响应编码',
  http_403: '来源拒绝访问', http_429: '请求过于频繁，来源已限流',
  input_too_large: '来源内容过大', invalid_data: '来源数据无法解析', empty: '取值为空',
  invalid_result: '取值无效', structure: '取值结构与基线不符', interrupted: '检查中断',
};
const failureText = (code: string) => Object.hasOwn(failures, code) ? `${failures[code]}（${code}）` : code;
const path = (row: Identity) => '/observations/' + encodeURIComponent(row.observation_id);
const events = (item: Intention) => item.conditions.filter(c => c.kind === 'event' && c.condition_id);
const current = (row: Binding, item: Intention) => row.id === item.id && row.revision === item.revision
  && events(item).some(c => c.condition_id === row.condition_id);
const matches = (a: Identity, b: Identity) => a.observation_id === b.observation_id && a.rule_revision === b.rule_revision
  && a.id === b.id && a.revision === b.revision && a.condition_id === b.condition_id;

function duration(ms: number) {
  const parts: string[] = [];
  for (const [unit, name] of [[86400000, '天'], [3600000, '小时'], [60000, '分钟'], [1000, '秒']] as const) {
    if (ms >= unit) parts.push(`${Math.floor(ms / unit)} ${name}`);
    ms %= unit;
  }
  if (ms || !parts.length) parts.push(`${ms} 毫秒`);
  return parts.join(' ');
}

function RawMaterial({ label, value, folded = false }: { label: string; value: unknown; folded?: boolean }) {
  const json = JSON.stringify(value, null, 2);
  const block = <pre tabIndex={0} aria-label={label}>{json}</pre>;
  return folded || json.length > 1000
    ? <details><summary>{label}</summary>{block}</details>
    : <><p>{label}</p>{block}</>;
}

function entryText(entry: unknown) {
  if (entry && typeof entry === 'object') {
    const { title, name } = entry as Record<string, unknown>;
    if (typeof title === 'string' && title.trim()) return cut(title.trim(), 160);
    if (typeof name === 'string' && name.trim()) return cut(name.trim(), 160);
  }
  return cut(typeof entry === 'string' && entry.trim() ? entry : JSON.stringify(entry), 160);
}

function Difference({ diff }: { diff: unknown }) {
  // 历史材料可能与当前规则模式不同，只认当次保存的增删结构。
  if (!diff || typeof diff !== 'object' || !('added' in diff) || !Array.isArray(diff.added)
      || !('removed_count' in diff) || typeof diff.removed_count !== 'number'
      || !Number.isSafeInteger(diff.removed_count) || diff.removed_count < 0) {
    return <RawMaterial label="差异" value={diff} />;
  }
  const preview = diff.added.slice(0, 8);
  return <>
    <p className="text-leaf">新增 {diff.added.length} 项 · 移除 {diff.removed_count} 项</p>
    {preview.length > 0 && <ol className="obs-additions" aria-label="新增清单">
      {preview.map((entry, i) => <li key={i}>{entryText(entry)}</li>)}
    </ol>}
    {preview.length < diff.added.length && <p className="text-mute">仅列出前 {preview.length} 项，完整内容见原始差异。</p>}
    <RawMaterial label="原始差异" value={diff} folded />
  </>;
}

function Evidence({ run }: { run: Run }) {
  const { data, err, loading, reload } = useLoad(async () => {
    const got = await api.get<Material>(path(run) + '/runs/' + encodeURIComponent(run.run_id));
    if (got.run_id !== run.run_id || !matches(got, run)) throw Error('材料与所选记录的编号或版本不符。');
    return got;
  });
  if (loading) return <Loading what="读取材料" />;
  if (err || !data) return <><Err msg={err || '材料读取失败'} /><Btn onClick={reload}>重试读取材料</Btn></>;
  return <div className="obs-evidence">
    <p>当次来源：{data.source_ref}</p>
    {data.diff != null && <Difference diff={data.diff} />}
    {data.value != null ? <RawMaterial label="当次取值" value={data.value} folded={data.diff != null} /> : <p>没有保存取值。</p>}
    <p className="text-mute">运行编号：{data.run_id}</p>
  </div>;
}

function RunLine({ run, old }: { run: Run; old: boolean }) {
  const [open, setOpen] = useState(false);
  return <li>
    <div className="focus-row">
      <span>{ts(run.finished_ms ?? run.started_ms)} · {statuses[run.status] ?? run.status}</span>
      {run.recovered && <span className="text-leaf">来源已恢复</span>}
      {run.report_status !== undefined && <span className={run.report_status && run.report_status !== 'confirmed' ? 'text-warn' : 'text-mute'}>
        {run.report_status ? '回执：' + reports[run.report_status] : '无发送回执'}
      </span>}
      {old && <span className="text-warn">历史 · 规则 {run.rule_revision} / 意向 {run.revision}</span>}
      {run.error && <span className="text-bad">{failureText(run.error)}</span>}
      {run.status !== 'running' && <Btn onClick={() => setOpen(!open)}>{open ? '收起材料' : '查看材料'}</Btn>}
    </div>
    {open && <Evidence run={run} />}
  </li>;
}

function Records({ rule, isCurrent, compact }: { rule: Rule; isCurrent: boolean; compact: boolean }) {
  const { data, err, loading, reload } = useLoad(async () => {
    const detail = await api.get<Rule & { runs: Run[] }>(path(rule));
    if (!matches(detail, rule)) throw Error('观察已换版，请刷新观察后查看。');
    return detail.runs;
  });
  if (loading) return <Loading what="读观察记录" />;
  if (err || !data) return <><Err msg={err || '记录读取失败'} /><Btn onClick={reload}>重试读取记录</Btn></>;
  const visible = compact ? data.filter(run => isCurrent && matches(run, rule)).slice(0, 3) : data;
  return <>
    <p className="text-mute">{compact ? '近 20 次中的本版记录，最多 3 次' : '最近 20 次记录'}
      {visible.some(run => run.report_status) && ' · 发送回执不代表对方已读'}</p>
    {visible.length ? <ul>{visible.map(run =>
      <RunLine key={run.run_id} run={run} old={!isCurrent || !matches(run, rule)} />)}</ul>
      : <p>{data.length ? '最近记录中没有本版结果。' : '还没有观察记录。'}</p>}
  </>;
}

function TrialSummary({ trial }: { trial: Trial }) {
  const d = trial.diagnostic;
  return <p className={trial.status === 'failed' ? 'text-warn' : 'text-mute'}>
    {ts(trial.updated_ms)} · 最近试跑{trial.status === 'ok' ? '通过' : '失败'}（仅测样本，不登记规则）
    {d && <> · 第 {d.step} 步 {d.op}：期望{d.expected}，实际{d.actual}；{d.reason}</>}
  </p>;
}

function ObservationRow({ rule, item, compact, edit, disabled, refresh }: {
  rule: Rule; item: Intention; compact: boolean; edit: () => void; disabled: boolean; refresh: number;
}) {
  const [open, setOpen] = useState(false);
  const isCurrent = current(rule, item);
  const state = item.state === 'active' ? rule.intention_state ?? item.state : item.state;
  const enabled = isCurrent && state === 'active' && rule.state === 'active';
  const retry = !!rule.last_error || rule.last_run_status === 'failed';
  return <li>
    <div className="focus-row">
      <span>{rule.source_ref}</span>
      {!isCurrent ? <span>旧版 · 未绑定当前意向</span> : <>
        {state !== 'active' && <span>意向{state === 'paused' ? '已暂停' : '已结束'} · 不检查</span>}
        {rule.state === 'paused' && <span>观察已暂停</span>}
        {enabled && <span>{retry ? '等待重试' : '按计划检查'}</span>}
      </>}
      {enabled && rule.last_success_ms === null && <span>待基线</span>}
      <Btn onClick={() => setOpen(!open)}>{open ? '收起记录' : '查看记录'}</Btn>
      {!compact && <Btn disabled={disabled} onClick={edit}>{isCurrent ? '编辑观察' : '重新绑定'}</Btn>}
    </div>
    <div className="focus-meta">
      {rule.last_run_status ? <p>最近运行 {ts(rule.last_run_ms)} · {statuses[rule.last_run_status] ?? rule.last_run_status}</p>
        : rule.previous_run_status && <p>本版暂无运行 · 上一版记录（同一来源）{ts(rule.previous_run_ms)} · {statuses[rule.previous_run_status] ?? rule.previous_run_status}</p>}
      {!compact && rule.last_success_ms != null && rule.last_success_ms !== rule.last_run_ms
        && <p>同一来源最近成功 {ts(rule.last_success_ms)}</p>}
      {rule.last_error && <p className="text-bad">最近错误：{failureText(rule.last_error)}
        {!!rule.failure_count && <> · 连续失败 {rule.failure_count} 次</>}</p>}
      {enabled && rule.next_due_ms != null && <p>{retry ? '预定重试 ' : '预定检查 '}
        {new Date(rule.next_due_ms).toLocaleString('zh-CN', { hour12: false })}</p>}
      {rule.last_event_status && rule.last_event_kind && <p>
        最近{clues[rule.last_event_kind] ?? '线索'} {ts(rule.last_event_ms)} · {clueStates[rule.last_event_status] ?? '状态未知'}
      </p>}
    </div>
    {!compact && <div className="focus-meta">
      <p>规则第 {rule.rule_revision} 版 · 意向第 {rule.revision} 版 · 事件 {rule.condition_id}</p>
      <p>取数：{rule.source_ref.startsWith('https://') ? 'HTTPS · 每次直接取数' : <>
        工作区文件 · {rule.max_age_ms == null
          ? <span className="text-warn">未校验文件时效，未变化不代表已刷新</span>
          : '文件时效上限 ' + duration(rule.max_age_ms)}
      </>}</p>
      <p>{rule.mode === 'fact' ? '事实' : '语义'} · 间隔 {duration(rule.interval_ms)} · {item.commitment?.report === 'each'
        ? eachCheck : rule.initial ? '首次也提供线索' : '首次只建基线'}</p>
      {rule.skill_id ? <p>技能 {rule.skill_id} 第 {rule.skill_revision} 版 · {rule.skill_available ? '可用' : '不可用'}</p>
        : <p>脚本：{rule.script_path || '直接读取 JSON'}</p>}
      <p>脚本版本：{rule.script_version}</p>
    </div>}
    {open && <Records key={refresh} rule={rule} isCurrent={isCurrent} compact={compact} />}
  </li>;
}

export type ObservationEdit = 'idle' | 'draft' | 'saving';
type Draft = {
  condition_id: string; source_ref: string; path: string; kind: string;
  skill: string; version: string; mode: string; state: string;
  initial: boolean; interval: string; next: string;
};

function editable(item: Intention, old: Rule | null): Draft {
  return {
    condition_id: old && current(old, item) ? old.condition_id : '',
    source_ref: old?.source_ref ?? '', path: old?.script_path ?? '', kind: old?.skill_id ? 'skill' : 'script',
    skill: old?.skill_id ?? '', version: String(old?.skill_revision ?? ''),
    mode: old?.mode ?? 'fact', state: old?.state ?? 'active', initial: old?.initial ?? false,
    interval: String(old?.interval_ms ?? ''), next: '',
  };
}
const positive = (s: string) => Number.isSafeInteger(Number(s)) && Number(s) > 0;
const presets = [1, 6, 12, 24, 72, 168].map(hours => {
  const ms = hours * 3600000;
  return { value: String(ms), label: '每 ' + duration(ms) };
});
// 规则清单已含完整编辑字段。修订不复制之前的脚本、排期及运行信息。
function patch(old: Rule | null, draft: Draft) {
  const rule: Record<string, unknown> = {};
  for (const key of ['mode', 'state', 'source_ref', 'initial'] as const) {
    if (draft[key] !== old?.[key]) rule[key] = draft[key];
  }
  if (Number(draft.interval) !== old?.interval_ms) rule.interval_ms = Number(draft.interval);
  if (draft.next && new Date(draft.next).getTime() !== old?.next_due_ms) rule.next_due_ms = new Date(draft.next).getTime();
  if (draft.kind === 'skill') {
    if (draft.skill !== old?.skill_id || Number(draft.version) !== old?.skill_revision)
      Object.assign(rule, { skill_id: draft.skill, skill_revision: Number(draft.version) });
  } else if (old?.skill_id || old?.script_path !== draft.path) rule.script_path = draft.path;
  return rule;
}

function RuleEditor({ item, old, disabled, onEdit, close }: {
  item: Intention; old: Rule | null; disabled: boolean;
  onEdit: (status: ObservationEdit) => void; close: (refresh: boolean) => void;
}) {
  const [draft, setDraft] = useState(() => editable(item, old));
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  const writing = useRef(false);
  const form = useRef<HTMLDivElement>(null);
  const alert = useRef<HTMLDivElement>(null);
  const entered = useRef(false);
  useEffect(() => {
    if (!entered.current) { form.current?.focus(); entered.current = true; }
  }, []);
  useEffect(() => { if (error) alert.current?.scrollIntoView({ block: 'nearest' }); }, [error]);
  const change = (v: Partial<Draft>) => {
    if (!writing.current) { setError(''); setDraft({ ...draft, ...v }); }
  };
  const fields = patch(old, draft);
  const rebind = !old || !current(old, item) || draft.condition_id !== old.condition_id;
  const validBinding = events(item).some(c => c.condition_id === draft.condition_id);
  const canSave = !disabled && !saving && validBinding && (rebind || Object.keys(fields).length > 0);
  async function save() {
    if (!canSave || writing.current) return;
    if (!draft.source_ref.trim()) return setError('请填写观察来源。');
    if (!positive(draft.interval)) return setError('检查间隔须为正整数毫秒。');
    if (draft.kind === 'skill' && (!draft.skill.trim() || !positive(draft.version)))
      return setError('请填写技能编号和正整数版本。');
    if (draft.next && !Number.isFinite(new Date(draft.next).getTime())) return setError('请检查下次检查时间。');
    writing.current = true;
    setSaving(true);
    setError('');
    onEdit('saving');
    try {
      const result = await api.post<Rule>('/observations', {
        // 意向单改正文也会推进绑定的 revision，但不一定改变 rule_revision。
        rule: { ...(old && { observation_id: old.observation_id }), id: item.id, revision: item.revision,
          condition_id: draft.condition_id, ...fields },
        expected_revision: old?.rule_revision ?? 0,
      });
      if (!result.observation_id || (old && result.observation_id !== old.observation_id)
          || !current(result, item) || result.condition_id !== draft.condition_id
          || result.rule_revision !== (old?.rule_revision ?? 0) + 1)
        throw Error('保存回执的观察编号或版本不符，请重读确认。');
      close(true);
    } catch (e) {
      onEdit('draft');
      setError(errText(e) + '。观察草稿仍在。');
    } finally {
      writing.current = false;
      setSaving(false);
    }
  }
  return <div ref={form} tabIndex={-1} className="obs-form">
    <p>{old ? `修改规则第 ${old.rule_revision} 版` : '新增观察'} · 绑定已保存的意向第 {item.revision} 版</p>
    {old && !current(old, item) && <p className="text-warn">旧版规则不会自动生效，请重新选定事件。</p>}
    <fieldset disabled={saving}>
      <label>绑定事件
        <Select label="绑定事件" value={draft.condition_id} onChange={condition_id => change({ condition_id })}
          options={[{ value: '', label: '请选择已保存的事件' }, ...events(item).map(c =>
            ({ value: c.condition_id!, label: String(c.spec.key) + ' · ' + c.condition_id }))]} />
      </label>
      <label>观察来源
        <Input label="观察来源" value={draft.source_ref} placeholder="工作区相对路径或已授权的 HTTPS 地址" onChange={source_ref => change({ source_ref })} />
      </label>
      <div className="idea-pair">
        <label>取数方式
          <Select label="取数方式" value={draft.kind} onChange={kind => change({ kind })}
            options={[{ value: 'script', label: 'JSON 或脚本' }, { value: 'skill', label: '指定技能版本' }]} />
        </label>
        <label>观察模式
          <Select label="观察模式" value={draft.mode} onChange={mode => change({ mode })}
            options={[{ value: 'fact', label: '事实 · fact' }, { value: 'semantic', label: '语义 · semantic' }]} />
        </label>
      </div>
      {draft.kind === 'script' ?
        <label>脚本路径<Input label="脚本路径" placeholder="留空直接读取 JSON" value={draft.path} onChange={path => change({ path })} /></label>
        : <div className="idea-pair">
          <label>技能编号<Input label="技能编号" value={draft.skill} onChange={skill => change({ skill })} /></label>
          <label>技能版本<Input label="技能版本" value={draft.version} onChange={version => change({ version })} /></label>
        </div>}
      <div className="idea-pair">
        <label>常用间隔
          <Select label="常用间隔" options={[{ value: '', label: '自定义间隔' }, ...presets]}
            value={presets.some(p => p.value === draft.interval) ? draft.interval : ''}
            onChange={interval => change({ interval })} />
        </label>
        <label>检查间隔（毫秒）<Input label="检查间隔（毫秒）" value={draft.interval} onChange={interval => change({ interval })} /></label>
        <label>下次检查时间（留空{old ? '不改' : '由服务安排'}）
          <Input type="datetime-local" label="下次检查时间" value={draft.next} onChange={next => change({ next })} />
        </label>
        {item.commitment?.report === 'each' ? <p className="text-mute">{eachCheck}</p> : <label>首次检查
          <Select label="首次通知" value={draft.initial ? 'yes' : 'no'} onChange={v => change({ initial: v === 'yes' })}
            options={[{ value: 'no', label: '首次只建基线' }, { value: 'yes', label: '首次也给竹鸟线索' }]} />
        </label>}
        <label>观察状态
          <Select label="观察状态" value={draft.state} onChange={state => change({ state })}
            options={[{ value: 'active', label: '启用' }, { value: 'paused', label: '暂停' }]} />
        </label>
      </div>
    </fieldset>
    {error && <div ref={alert}><Err msg={error} /></div>}
    <div className="focus-row">
      <Btn kind="primary" disabled={!canSave} onClick={() => void save()}>{saving ? '正在保存观察…' : '保存观察'}</Btn>
      <Btn disabled={saving} onClick={() => close(!!old)}>{old ? '放弃观察修改并重读' : '取消新增观察'}</Btn>
    </div>
  </div>;
}

export function ObservationList({ item, compact = false, disabled = false, onEdit, refresh = 0 }: {
  item: Intention; compact?: boolean; disabled?: boolean; onEdit?: (status: ObservationEdit) => void; refresh?: number;
}) {
  const [tick, setTick] = useState(0);
  const reload = () => setTick(n => n + 1);
  const { data, err, loading } = useLoad(async () => {
    const list = await api.get<{ items: Rule[]; trial?: Trial }>('/observations?id=' + encodeURIComponent(item.id));
    if (list.items.some(rule => rule.id !== item.id)) throw Error('观察与所选意向的编号不符。');
    return list;
  }, [item.id, item.revision, tick, refresh]);
  // 编辑器独立于清单，重查失败或版本冲突不能销毁草稿。
  const [editor, setEditor] = useState<{ old: Rule | null } | null>(null);
  const edit = (old: Rule | null) => { setEditor({ old }); onEdit?.('draft'); };
  const close = (refresh: boolean) => { setEditor(null); onEdit?.('idle'); if (refresh) reload(); };
  const changed = !err && editor?.old && !data?.items.some(row => matches(row, editor.old!));
  const rows = (data?.items ?? []).filter(rule => !compact || current(rule, item));
  const trial = data?.trial;
  const conditions = events(item);
  const canBind = conditions.length > 0;
  const bound = new Set(rows.filter(rule => current(rule, item)).map(rule => rule.condition_id));
  const missing = conditions.filter(c => !bound.has(c.condition_id!));
  return <section className="obs-section">
    {!compact && <>
      <div className="idea-header">
        <h2>观察与证据</h2>
        <div className="focus-row">
          <Btn onClick={reload}>刷新观察</Btn>
          {canBind && <Btn disabled={disabled || !!editor} onClick={() => edit(null)}>新增观察</Btn>}
        </div>
      </div>
      {!canBind && <p className="text-mute">保存「出现事件」条件后可绑定观察。</p>}
      {(canBind || rows.length > 0) && <p className="text-mute">技术手册：在规范方法「长期关注」（attention）中查阅「网页清单」和「来源与时效」。</p>}
      {item.state !== 'active' && <p className="text-warn">意向不在进行中，观察不会运行。</p>}
      {changed && <p className="text-warn" role="alert">规则已换版，当前草稿仍基于旧版。请重读后编辑。</p>}
      {editor && onEdit && <RuleEditor old={editor.old} item={item} onEdit={onEdit} close={close} disabled={disabled || !!changed} />}
    </>}
    {loading ? <Loading what="读观察" /> : err ? <><Err msg={err} /><Btn onClick={reload}>重试读取观察</Btn></> : <>
      {trial && trial.id === item.id && trial.revision === item.revision && <TrialSummary trial={trial} />}
      {missing.length > 0 && <p className="text-warn">
        {bound.size ? '部分事件未绑定：' : ''}{missing.map(c => String(c.spec.key)).join('、')} 尚未登记观察。
      </p>}
      {rows.length ? <ul className="obs-rows">{rows.map(rule =>
        <ObservationRow key={rule.observation_id + ':' + rule.rule_revision} rule={rule} item={item} refresh={refresh + tick}
          compact={compact} disabled={disabled || !!editor || !canBind} edit={() => edit(rule)} />
      )}</ul> : !canBind && compact && <p className="text-mute">没有绑定当前意向的观察。</p>}
    </>}
  </section>;
}
