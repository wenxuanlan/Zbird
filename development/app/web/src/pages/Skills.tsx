/** 技能摘要、现行副本、历史快照各有来源。写入只以编辑时读到的版本为准。 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { Area, Blank, Btn, Field, Input, Loading, Select, Tabs, Tag } from '../components/ui';
import { api, errText } from '../lib/api';
import './Skills.css';

const methods = { attention: '长期关注', phone: '手机操作', library: '内部技术文库' };
const verification = { passed: '合成试跑通过', failed: '合成试跑未通过', unknown: '验证未知', notes: '未试跑' };
const disableNote = '停用会暂停引用它的观察，恢复不会自动重启。';
const textFields = { title: '标题', purpose: '用途', scene: '适用场景', inputs: '输入', outputs: '输出',
  method: '文字方法', guide_name: '规范方法', script_path: '脚本路径' };
const runStatuses = {
  running: '运行中', waiting: '等待判断', completed: '已完成', failed: '失败', unknown: '结果未知', cancelled: '已取消',
};
const tools: Record<string, string> = {
  list_directory: '列出目录', glob_files: '按名称找文件', search_files: '搜索文件内容', read_file: '读取文件',
  write_file: '写入文件', current_time: '查看当前时间', list_image_models: '查看绘画模型',
  generate_image: '生成图片', send_image: '发送图片', send_message: '发送消息',
};
const example = {
  workflow: [
    { id: 'draw', tool: 'generate_image', args: { prompt: { $ref: 'input.prompt' }, image_model: { $ref: 'input.model' },
      loras: { $ref: 'input.loras' } } },
    { id: 'post', tool: 'send_image', args: { path: { $ref: 'draw.payload.path' }, where: { $ref: 'input.where' } } },
  ],
  trial: {
    input: { prompt: '竹林', model: 'anima', loras: ['sample'], where: 'private:123' },
    mock: { draw: { ok: true, payload: { path: 'a.png' } }, post: { ok: true, emitted: true } },
  },
};
type Draft = Record<keyof typeof textFields | 'dependencies' | 'samples' | 'experience_ids' | 'workflow' | 'trial', string>;
type JsonObject = Record<string, unknown>;
type RunProgress = { status: string; step?: string | null; emitted?: boolean; error?: string | null };
type RunSummary = RunProgress & { run_id: string; revision: number; updated_ms: number };
type ExperienceSource = { id: number; title: string; state: 'current' | 'uncertain' | 'retracted' | 'missing' };
type Verification = { verification: keyof typeof verification; result: string; missing: string[]; script_version: string };
type TestResult = Pick<Verification, 'verification' | 'result'> & Partial<Pick<Verification, 'missing' | 'script_version'>> & {
  simulation?: RunProgress & { output?: unknown };
};
type Summary = Pick<Verification, 'verification' | 'missing'> & {
  skill_id: string; revision: number; title: string; purpose: string; state: 'active' | 'disabled';
  available: boolean; selected_revision: number | null; is_workflow?: boolean;
};
type Skill = Summary & Verification & Pick<Draft, keyof typeof textFields> & {
  latest_revision: number; guide_version: string; dependencies: string[]; samples: unknown[];
  source: string; updated_ms: number; history?: Summary[]; runs?: RunSummary[];
  experience_ids?: number[]; experience_sources?: ExperienceSource[]; workflow?: JsonObject[]; trial?: JsonObject;
  declared_dependencies?: string[];
};
type Catalog = { items: Summary[]; total: number; next_offset: number | null };
type GuideInfo = { name: keyof typeof methods; version: string; custom: boolean };
type Guide = GuideInfo & { text: string; history?: string[] };

class FieldError extends Error {
  constructor(readonly field: keyof Draft, message: string) { super(message); }
}

const isObject = (value: unknown): value is JsonObject =>
  value !== null && typeof value === 'object' && !Array.isArray(value);
const json = (value: unknown) => JSON.stringify(value, null, 2);

function parseJson(field: keyof Draft, raw: string, fallback: string, label: string): unknown {
  try { return JSON.parse(raw.trim() || fallback); }
  catch { throw new FieldError(field, label + '不是有效的 JSON。'); }
}

function parseWorkflow(raw: string): JsonObject[] {
  const workflow = parseJson('workflow', raw, '[]', '流程');
  if (!Array.isArray(workflow) || workflow.length > 64) {
    throw new FieldError('workflow', '流程应是按执行顺序排列的 JSON 数组，最多 64 步。');
  }
  const seen = new Set<string>();
  for (const [index, node] of workflow.entries()) {
    if (!isObject(node) || typeof node.id !== 'string' || !/^[A-Za-z_][A-Za-z0-9_-]{0,63}$/.test(node.id)
      || seen.has(node.id) || node.id === 'input' || node.id === 'end') {
      throw new FieldError('workflow', `第 ${index + 1} 步需要唯一的 id（使用字母、数字、下划线或连字符，以字母或下划线开头，不能使用 input 或 end）。`);
    }
    const kinds = ['tool', 'if', 'ask'].filter(key => key in node);
    const action = node[kinds[0]];
    if (kinds.length !== 1 || (kinds[0] === 'if' ? !isObject(action) : typeof action !== 'string' || !action.trim())) {
      throw new FieldError('workflow', `第 ${index + 1} 步应只配置一种动作：工具 tool、比较 if 或判断 ask。`);
    }
    if ('args' in node && !isObject(node.args)) throw new FieldError('workflow', `第 ${index + 1} 步的 args 应为对象。`);
    seen.add(node.id);
  }
  return workflow;
}

function draftOf(row?: Skill): Draft {
  const { title = '', purpose = '', scene = '', inputs = '', outputs = '', method = '', guide_name = '',
    script_path = '', dependencies = [], declared_dependencies = dependencies, samples = [], experience_ids = [],
    workflow = [], trial = {} } = row || {};
  return { title, purpose, scene, inputs, outputs, method, guide_name, script_path,
    dependencies: declared_dependencies.join('\n'), samples: json(samples), experience_ids: experience_ids.join('、'),
    workflow: json(workflow), trial: json(trial) };
}

function changes(draft: Draft, base?: Skill) {
  if (!draft.title.trim()) throw new FieldError('title', '请填写标题。');
  if (!draft.purpose.trim()) throw new FieldError('purpose', '请填写用途。');
  const workflow = parseWorkflow(draft.workflow);
  if (workflow.length && draft.script_path.trim()) {
    throw new FieldError('script_path', '同一版本的流程和观察脚本不能同时启用，请清除其中一项。');
  }
  if (!draft.method.trim() && !draft.guide_name && !draft.script_path.trim() && !workflow.length) {
    throw new FieldError('method', '请填写文字方法、选择规范方法、添加流程步骤或提供脚本路径。');
  }
  const original = draftOf(base);
  const record: Record<string, unknown> = base ? { skill_id: base.skill_id } : {};
  // 重发同一个路径或方法名会重新读取工作区，不能把它当普通文本回写。
  for (const key of Object.keys(textFields) as (keyof typeof textFields)[]) {
    if (original[key] !== draft[key]) record[key] = draft[key];
  }
  if (original.dependencies !== draft.dependencies) {
    record.dependencies = draft.dependencies.split('\n').map(s => s.trim()).filter(Boolean);
  }
  if (original.experience_ids !== draft.experience_ids) {
    const parts = draft.experience_ids.split(/[\s,，、]+/).filter(Boolean);
    const ids = parts.map(Number);
    if (parts.some((item, index) => !/^[1-9]\d*$/.test(item) || !Number.isSafeInteger(ids[index]))) {
      throw new FieldError('experience_ids', '来源经验编号应为正整数，可用逗号或空格分隔。');
    }
    const unique = [...new Set(ids)];
    if (unique.length > 100) throw new FieldError('experience_ids', '一个版本最多关联 100 条来源经验。');
    record.experience_ids = unique;
  }
  if (original.workflow !== draft.workflow) record.workflow = workflow;
  const trial = parseJson('trial', draft.trial, '{}', '试跑样本');
  if (!isObject(trial)) throw new FieldError('trial', '试跑样本应为 JSON 对象。');
  for (const [key, value] of Object.entries(trial)) {
    if (!['input', 'mock', 'answers'].includes(key) || !isObject(value)) {
      throw new FieldError('trial', `试跑样本只接受 input、mock 和 answers，且各项须为对象（请核对 ${key}）。`);
    }
  }
  if (!workflow.length && Object.keys(trial).length) {
    throw new FieldError('trial', '试跑样本需要配套流程。若只保留文字方法，请清空试跑 JSON。');
  }
  if (original.trial !== draft.trial) record.trial = trial;
  if (original.samples !== draft.samples) {
    const samples = parseJson('samples', draft.samples, '[]', '合成样本');
    if (!Array.isArray(samples) || samples.length > 16 || samples.some(s => !s || typeof s.text !== 'string'
      || !('expected' in s) || Object.keys(s).length !== 2)) {
      throw new FieldError('samples', '合成样本需要 JSON 数组，最多 16 条，每条仅包含 text 文本和 expected 值。');
    }
    record.samples = samples;
  }
  return record;
}

function useCatalog<T>(url: string, active: boolean) {
  const [tick, reload] = useState(0);
  const [page, setPage] = useState<{ url: string; data: T }>();
  const [error, setError] = useState('');
  useEffect(() => {
    if (!active) return;
    let alive = true;
    setError('');
    api.get<T>(url).then(data => { if (alive) setPage({ url, data }); })
      .catch(e => { if (alive) setError(errText(e)); });
    return () => { alive = false; };
  }, [url, tick, active]);
  // 重新激活时保留同一页的列表节点和滚动；换查询则不能展示上一页。
  return { data: page?.url === url ? page.data : null, error, refresh: () => reload(n => n + 1) };
}

function Status({ row, workflow = row.is_workflow }: { row: Summary; workflow?: boolean }) {
  return <span className="sk-actions">
    <span>v{row.revision}</span>
    <Tag tone={row.available ? 'ok' : 'warn'}>{row.available ? '可用' : '不可用'}</Tag>
    <span>{workflow && row.verification === 'unknown' ? '工作流' : verification[row.verification] || '验证未知'}</span>
    {row.state === 'disabled' && <Tag>已停用</Tag>}
  </span>;
}

function Versions({ row }: { row: Skill }) {
  return <div className="sk-versions">
    <Status row={row} workflow={!!row.workflow?.length} />
    <span>{row.result}</span>
    {!!row.missing.length && <span className="text-warn">缺少依赖：{row.missing.join('、')}</span>}
    <span>观察选用的程序版：{row.selected_revision ? 'v' + row.selected_revision : '未选用'}</span>
    <span>规范方法版本 <code>{row.guide_version || '无'}</code></span>
    <span>脚本版本 <code>{row.script_version || '无'}</code></span>
  </div>;
}

function FlowValue({ value }: { value: unknown }) {
  const ref = isObject(value) && typeof value.$ref === 'string' ? value.$ref : '';
  if (!ref) return <code>{JSON.stringify(value) ?? '—'}</code>;
  const [from, ...parts] = ref.split('.');
  return from === 'input'
    ? <>本次输入 <code>{parts.join('.')}</code></>
    : <>来自步骤 <code>{from}</code>{parts.length > 0 && <> 的 <code>{parts.join('.')}</code></>}</>;
}

function WorkflowPreview({ steps }: { steps: JsonObject[] }) {
  if (!steps.length) return <p className="sk-note">还没有流程步骤，可先填写文字方法或套用示例。</p>;
  const target = (value: unknown) => value === 'end' ? '结束'
    : typeof value === 'string' && value.trim() ? `跳到 ${value}` : '无效去向';
  return <ol className="sk-steps" aria-label="流程步骤预览">
    {steps.map((node, index) => <li key={String(node.id ?? index)}>
      <code>{String(node.id ?? index + 1)}</code>
      {typeof node.tool === 'string' ? <>
        <strong>{Object.hasOwn(tools, node.tool) ? tools[node.tool] : node.tool}</strong>
        {isObject(node.args) && Object.keys(node.args).length > 0 && <ul className="sk-args">
          {Object.entries(node.args).map(([name, value]) => <li key={name}><code>{name}</code>：<FlowValue value={value} /></li>)}
        </ul>}
      </> : isObject(node.if) ? <>
        <strong>比较后选择去向</strong>
        <p><FlowValue value={node.if.left} /> 与 <FlowValue value={node.if.equals} /> 相同：{target(node.then)}；否则：{target(node.else)}。</p>
      </> : typeof node.ask === 'string' ? <>
        <strong>等待竹鸟判断</strong>
        <p>{node.ask}</p>
        {'data' in node && <p>判断材料：<FlowValue value={node.data} /></p>}
      </> : <strong>未识别的步骤</strong>}
    </li>)}
  </ol>;
}

function ExperienceSources({ row, saved = false }: { row: Skill; saved?: boolean }) {
  const labels = { current: '', uncertain: '存疑', retracted: '已推翻', missing: '找不到来源' };
  const ids = row.experience_ids ?? [];
  if (!ids.length) return saved ? null : <span>未关联</span>;
  const sources = new Map((row.experience_sources ?? []).map(source => [source.id, source]));
  return <div className="sk-sources">
    {saved && <small>已保存的来源</small>}
    <ul aria-label={saved ? '已保存的来源经验' : '此版的来源经验'}>
      {ids.map(id => {
        const source = sources.get(id);
        const state = source && labels[source.state];
        return <li key={id}>
          <code>#{id}</code> {source?.title && <span>{source.title}</span>}
          {state && <Tag tone="warn">{state}</Tag>}
        </li>;
      })}
    </ul>
  </div>;
}

function SkillFields({ draft, current, change, problem }: {
  draft: Draft; current?: Skill; change: (patch: Partial<Draft>) => void; problem?: FieldError;
}) {
  const issue = useRef<HTMLElement>(null);
  useEffect(() => {
    if (problem && issue.current) {
      issue.current.closest('details')?.setAttribute('open', '');
      issue.current.scrollIntoView({ block: 'center' });
    }
  }, [problem]);
  const feedback = (key: keyof Draft) => problem?.field === key &&
    <small role="alert" ref={issue}>{problem.message}</small>;
  const propsFor = (key: keyof Draft, label: string) => ({ label, value: draft[key], onChange: (value: string) => change({ [key]: value }) });
  const textField = (key: keyof typeof textFields) => {
    const label = textFields[key];
    const props = propsFor(key, label);
    return <Field key={key} label={label} wide={key === 'method' || key === 'scene'}
      hint={key === 'script_path' ? '工作区内的 JSON 程序路径，仅供观察使用' : undefined}>
      {key === 'method' ? <Area {...props} rows={4} /> : key === 'guide_name'
        ? <Select {...props} options={[{value:'', label:'不引用'}, ...Object.entries(methods).map(([value, label]) => ({value, label}))]} />
        : <Input {...props} />}
      {feedback(key)}
    </Field>;
  };
  const steps = useMemo(() => {
    try { return parseWorkflow(draft.workflow); } catch { return null; }
  }, [draft.workflow]);
  function fillExample() {
    if ((draft.workflow.trim() && draft.workflow.trim() !== '[]' || draft.trial.trim() && draft.trial.trim() !== '{}')
      && !window.confirm('用示例替换草稿中的流程和试跑样本？')) return;
    change({ workflow: json(example.workflow), trial: json(example.trial) });
  }
  return <div className="sk-form">
    <div className="sk-fields">
      {(['title', 'purpose', 'scene', 'method', 'guide_name'] as const).map(textField)}
      <div>
        <Field label="来源经验编号" hint="只关联编号，不复制经验原文。多个编号可用逗号或空格分隔。">
          <Input {...propsFor('experience_ids', '来源经验编号')} placeholder="例如 12, 34" />
          {feedback('experience_ids')}
        </Field>
        {current && <ExperienceSources row={current} saved />}
      </div>
    </div>
    <section className="sk-fold" aria-label="可执行流程">
      <div className="sk-actions">
        <h3>可执行流程</h3>
        <Btn onClick={fillExample}>填入画图并发图示例</Btn>
      </div>
      <p className="sk-note">预览会随草稿更新。示例只填表，不执行；本次收件窗口从运行输入读取，不沿用历史收件人。</p>
      {steps ? <WorkflowPreview steps={steps} /> : <p className="sk-note">当前流程无法预览，请检查下方的 JSON。</p>}
      <details className="sk-details">
        <summary>高级编辑：流程和模拟样本（JSON）</summary>
        <div className="sk-fields">
          <Field label="流程 JSON" wide hint="节点按顺序运行；支持工具、向后分支和等待判断，不执行任意代码。">
            <Area rows={8} {...propsFor('workflow', '流程 JSON')} />
            {feedback('workflow')}
          </Field>
          <Field label="试跑 JSON" wide hint="input 是虚构输入，mock 按步骤编号提供模拟工具返回；判断步骤可在 answers 中填入模拟回答。">
            <Area rows={7} {...propsFor('trial', '试跑 JSON')} />
            {feedback('trial')}
          </Field>
        </div>
      </details>
    </section>
    <details className="sk-details sk-fold">
      <summary>更多资料与观察脚本</summary>
      <div className="sk-fields">
        {(['inputs', 'outputs', 'script_path'] as const).map(textField)}
        <Field label="依赖工具" hint="每行一个工具名；流程使用的工具自动计入依赖，无需重复填写。">
          <Area rows={4} {...propsFor('dependencies', '依赖工具')} />
        </Field>
        <Field label="合成样本" wide hint="用于观察脚本。JSON 数组，每条包含 text 文本和 expected 值，最多 16 条。">
          <Area rows={4} {...propsFor('samples', '合成样本')} />
          {feedback('samples')}
        </Field>
      </div>
    </details>
  </div>;
}

function PastSkill({ row }: { row: Skill }) {
  return <article className="sk-past">
    <h3>历史 v{row.revision} · {row.title}</h3>
    <p>可用性按当前开关和依赖判断；试跑结果为当时记录。</p>
    <Versions row={row} />
    <dl>
      {Object.entries(textFields).map(([key, label]) => <div key={key}>
        <dt>{label}</dt><dd>{row[key as keyof typeof textFields] || '—'}</dd>
      </div>)}
      <div><dt>来源经验</dt><dd><ExperienceSources row={row} /></dd></div>
      <div><dt>依赖</dt><dd>{row.dependencies.join('、') || '无'}</dd></div>
      <div><dt>合成样本</dt><dd><pre>{json(row.samples)}</pre></dd></div>
    </dl>
    <h4>此版流程</h4>
    <WorkflowPreview steps={row.workflow ?? []} />
    {!!Object.keys(row.trial ?? {}).length && <details className="sk-details"><summary>查看此版模拟样本</summary>
      <pre>{json(row.trial)}</pre>
    </details>}
  </article>;
}

function RunStatus({ status }: { status: string }) {
  const tone = status === 'completed' ? 'ok' : status === 'failed' ? 'bad'
    : status === 'unknown' || status === 'waiting' ? 'warn' : 'plain';
  return <Tag tone={tone}>{Object.hasOwn(runStatuses, status)
    ? runStatuses[status as keyof typeof runStatuses] : '未识别状态'}</Tag>;
}

function RunProgressInfo({ progress, synthetic = false }: { progress: RunProgress; synthetic?: boolean }) {
  const stopped = progress.status === 'failed' || progress.status === 'unknown' || !!progress.error;
  return <>
    <div className="sk-actions">
      <RunStatus status={progress.status} />
      {progress.step && <span>{stopped ? '出错步骤' : progress.status === 'completed' ? '最后步骤' : '当前步骤'}：<code>{progress.step}</code></span>}
      {synthetic ? progress.emitted && <span>模拟发出（未实际外发）</span>
        : progress.emitted ? <span>有发出回执</span> : <span>无已确认的发出回执</span>}
    </div>
    {progress.error && <p className="sk-run-error">{progress.error}</p>}
  </>;
}

function TrialResult({ result }: { result: TestResult }) {
  return <section className="sk-fold" aria-label="本次试跑结果">
    <p role="status">本次试跑：{!result.simulation && `${verification[result.verification] || '验证未知'} · `}{result.result}
      {result.script_version && <code> · 脚本版本 {result.script_version}</code>}
      {!!result.missing?.length && <span> · 缺少依赖：{result.missing.join('、')}</span>}
    </p>
    {result.simulation && <>
      <p className="sk-note">模拟结果只来自合成样本，不代表真实执行，也没有调用工具或外发。</p>
      <RunProgressInfo progress={result.simulation} synthetic />
      {result.simulation.output != null && <details className="sk-details">
        <summary>查看模拟输出</summary>
        <pre>{json(result.simulation.output)}</pre>
      </details>}
    </>}
  </section>;
}

function RunHistory({ runs, refresh, busy }: { runs?: RunSummary[]; refresh: () => void; busy: boolean }) {
  return <section className="sk-history">
    <div className="sk-actions">
      <h3>最近运行</h3>
      <Btn disabled={busy} onClick={refresh}>刷新运行记录</Btn>
    </div>
    <p className="sk-note">这里仅查看真实运行记录，不可运行或继续。结果未知不代表没有发出。</p>
    {runs == null ? <Blank>暂无运行摘要，刷新后重试。</Blank>
      : !runs.length ? <Blank>还没有真实运行记录。</Blank> : <ol className="sk-runs" aria-label="真实运行记录">
        {runs.map((run, index) => <li key={run.run_id}>
          <div className="sk-actions">
            <strong>{index === 0 && '最新 · '}<code>{run.run_id}</code></strong>
            <small>技能 v{run.revision} · {new Date(run.updated_ms).toLocaleString('zh-CN')}</small>
          </div>
          <RunProgressInfo progress={run} />
        </li>)}
      </ol>}
  </section>;
}

function Personal({ active }: { active: boolean }) {
  const [search, setSearch] = useState('');
  const [query, setQuery] = useState('');
  const [offsets, setOffsets] = useState([0]);
  const offset = offsets[offsets.length - 1];
  const catalog = useCatalog<Catalog>(`/skills?query=${encodeURIComponent(query)}&limit=20&offset=${offset}`, active);
  const [detail, setDetail] = useState(false);
  const [current, setCurrent] = useState<Skill>();
  const [draft, setDraft] = useState<Draft | null>(null);
  const [past, setPast] = useState<Skill>();
  const [trial, setTrial] = useState<TestResult>();
  const [problem, setProblem] = useState<FieldError>();
  const [readError, setReadError] = useState('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [reading, setReading] = useState(false);
  const [working, setWorking] = useState(false);
  const sequence = useRef(0);
  const lock = useRef(false);
  const baseline = useMemo(() => draftOf(current), [current]);
  const dirty = !!draft && (Object.keys(draft) as (keyof Draft)[]).some(key => draft[key] !== baseline[key]);
  const busy = reading || working;
  const discard = () => !dirty || window.confirm('有未保存的技能草稿，放弃这些修改吗？');

  function show(row?: Skill) {
    setCurrent(row);
    setDraft(draftOf(row));
    setPast(undefined);
    setTrial(undefined);
    setProblem(undefined);
    setReadError('');
    setError('');
    setNotice('');
  }

  async function read(id: string, revision?: number, force = false) {
    if (lock.current) return;
    if (!revision && current?.skill_id === id && !force) {
      sequence.current++;
      setReading(false);
      setDetail(true);
      return;
    }
    if (!revision && !discard()) return;
    const request = ++sequence.current;
    setReading(true);
    setDetail(true);
    setReadError('');
    setError('');
    setNotice('');
    setPast(undefined);
    try {
      const row = await api.get<Skill>('/skills/' + encodeURIComponent(id) + (revision ? '?revision=' + revision : ''));
      if (request !== sequence.current) return;
      if (row.skill_id !== id || row.revision !== (revision || row.latest_revision)) throw Error('返回的技能或版本不匹配。');
      if (revision) setPast(row);
      else show(row);
    } catch (e) {
      if (request === sequence.current) setReadError('读取失败：' + errText(e) + (draft ? ' · 仍保留原来的编辑内容。' : ''));
    } finally {
      if (request === sequence.current) setReading(false);
    }
  }

  async function refreshRuns() {
    if (!current || busy || lock.current) return;
    const { skill_id: id } = current;
    const request = ++sequence.current;
    setReading(true);
    setReadError('');
    try {
      const row = await api.get<Skill>('/skills/' + encodeURIComponent(id));
      if (request !== sequence.current) return;
      if (row.skill_id !== id || row.revision !== row.latest_revision || !Array.isArray(row.runs)) {
        throw Error('返回的运行摘要不匹配。');
      }
      setCurrent(old => old?.skill_id === id ? { ...old, runs: row.runs } : old);
    } catch (e) {
      if (request === sequence.current) setReadError('运行记录刷新失败：' + errText(e));
    } finally {
      if (request === sequence.current) setReading(false);
    }
  }

  async function submit(action: 'save' | 'test' | 'state' | 'restore') {
    if (!draft || busy || lock.current) return;
    lock.current = true;
    setWorking(true);
    setProblem(undefined);
    setReadError('');
    setError('');
    setNotice('');
    setTrial(undefined);
    try {
      let record;
      if (action === 'state' || action === 'restore') {
        if (!current || dirty) throw Error('请先保存或放弃当前草稿。');
        if (action === 'restore') {
          if (!past || !window.confirm(`用 v${past.revision} 的方法生成新版本？当前启停状态不变。`)) return;
          record = { skill_id: current.skill_id, restore_revision: past.revision };
        } else {
          const disable = current.state === 'active';
          if (!window.confirm((disable ? '停用这项技能？' : '恢复这项技能？') + disableNote)) return;
          record = { skill_id: current.skill_id, state: disable ? 'disabled' : 'active' };
        }
      } else {
        record = changes(draft, current);
      }
      const expected_revision = current?.revision ?? 0;
      if (action === 'test') {
        setTrial(await api.post<TestResult>('/skills/test', { record, expected_revision }));
        return;
      }
      const saved = await api.post<Skill>('/skills', { record, expected_revision });
      if (!saved?.skill_id || (current && saved.skill_id !== current.skill_id) || saved.revision !== expected_revision + 1) {
        throw Error('服务未确认新版，请先重读核对。');
      }
      // 保存回执带完整正文但不带 history；只补读历史，不把其他人的新修订套给编辑器。
      show(saved);
      setNotice('已保存 v' + saved.revision);
      setOffsets([0]);
      catalog.refresh();
      try {
        const fresh = await api.get<Skill>('/skills/' + encodeURIComponent(saved.skill_id));
        if (fresh.skill_id !== saved.skill_id || fresh.revision !== saved.revision) throw Error('版本已变，请重读。');
        setCurrent(fresh);
      } catch (e) { setError('历史更新失败：' + errText(e)); }
    } catch (e) {
      if (e instanceof FieldError) setProblem(e);
      else setError(errText(e));
    } finally {
      lock.current = false;
      setWorking(false);
    }
  }

  const list = catalog.data;
  const listed = list?.items.find(row => row.skill_id === current?.skill_id);
  const previous = current?.history?.filter(h => h.revision < current.revision);
  return <div className="sk-split" data-detail={detail}>
    <aside className="sk-index">
      <div className="sk-actions">
        <Btn kind="primary" disabled={working} onClick={() => {
          if (!discard()) return;
          sequence.current++;
          setReading(false);
          setDetail(true);
          show();
        }}>新建技能</Btn>
        <Btn onClick={catalog.refresh}>刷新列表</Btn>
        {draft && <button type="button" className="sk-mobile" onClick={() => setDetail(true)}>继续编辑</button>}
      </div>
      <form className="sk-search" onSubmit={e => {
        e.preventDefault(); setQuery(search.trim()); setOffsets([0]); catalog.refresh();
      }}>
        <Input label="搜索个人技能" placeholder="标题、用途、场景或方法" value={search} onChange={setSearch} />
        <button type="submit">搜索</button>
      </form>
      {catalog.error ? <p role="alert">{catalog.error}</p> : !list ? <Loading what="读取技能列表" /> : <>
        <div className="sk-list">
          {list.items.map(row => <button type="button" key={row.skill_id} aria-pressed={row.skill_id === current?.skill_id}
            disabled={working} onClick={() => void read(row.skill_id)}>
            <strong>{row.title}</strong><span>{row.purpose}</span><Status row={row} />
          </button>)}
          {!list.items.length && <Blank>没有符合条件的技能</Blank>}
        </div>
        <div className="sk-actions">
          <small>共 {list.total} 项 · 第 {offsets.length} 页</small>
          <Btn disabled={!offset} onClick={() => setOffsets(offsets.slice(0, -1))}>上一页</Btn>
          <Btn disabled={list.next_offset === null} onClick={() => setOffsets([...offsets, list.next_offset!])}>下一页</Btn>
        </div>
      </>}
    </aside>
    <section className="sk-editor">
      <button type="button" className="sk-mobile" onClick={() => setDetail(false)}>返回列表</button>
      {reading && <Loading what="读取技能" />}
      {readError && <p role="alert">{readError}</p>}
      {!draft ? !reading && !readError && <Blank>选择一项技能，或新建技能。</Blank> : <>
        <header className="sk-actions">
          <h2>{current?.title || '新建个人技能'}</h2>
          {dirty && <Tag tone="warn">草稿未保存</Tag>}
          {current && <>
            <Btn disabled={busy} onClick={() => void read(current.skill_id, undefined, true)}>重新读取</Btn>
            <Btn disabled={busy || dirty} onClick={() => void submit('state')}>{current.state === 'active' ? '停用' : '恢复'}</Btn>
          </>}
        </header>
        {current && <>
          <small>技能编号 {current.skill_id} · {new Date(current.updated_ms).toLocaleString('zh-CN')}</small>
          {listed && listed.revision > current.revision &&
            <p role="alert">已有 v{listed.revision}，这里仍是 v{current.revision}。请先核对草稿再重新读取。</p>}
          <Versions row={current} />
          <p className="sk-note">{disableNote}</p>
        </>}
        <fieldset disabled={busy}>
          <SkillFields draft={draft} current={current} problem={problem} change={patch => {
            setProblem(undefined);
            setDraft(old => old ? { ...old, ...patch } : old); setTrial(undefined); setError(''); setNotice('');
          }} />
        </fieldset>
        <p className="sk-note">合成试跑以当前编辑的版本和草稿为准，不保存、不调用工具或外发。未修改的脚本和规范方法沿用已存版本。</p>
        <div className="sk-actions">
          <Btn disabled={busy} onClick={() => void submit('test')}>合成试跑</Btn>
          <Btn kind="primary" disabled={busy || !dirty} onClick={() => void submit('save')}>保存技能</Btn>
          {working && <span role="status">处理中…</span>}
          {notice && <span role="status">{notice}</span>}
        </div>
        {error && <p role="alert">{error}</p>}
        {trial && <TrialResult result={trial} />}
        {current && <RunHistory runs={current.runs} busy={busy} refresh={() => void refreshRuns()} />}
        {current && <section className="sk-history">
          <h3>历史版本</h3>
          <div className="sk-actions">
            {previous?.map(v => <Btn key={v.revision} title={v.title} disabled={busy}
              onClick={() => void read(current.skill_id, v.revision)}>查看 v{v.revision}</Btn>)}
            {previous?.length === 0 && <small>还没有更早的版本</small>}
          </div>
          {past && <>
            <PastSkill row={past} />
            <Btn disabled={busy || dirty || past.latest_revision !== current.revision}
              onClick={() => void submit('restore')}>回退到 v{past.revision}</Btn>
            {past.latest_revision !== current.revision && <p role="alert">现行版本已变，请重读后再回退。</p>}
          </>}
        </section>}
      </>}
    </section>
  </div>;
}

function GuideEditor({ name, refresh, listed }: { name: GuideInfo['name']; refresh: () => void; listed?: GuideInfo }) {
  const [row, setRow] = useState<Guide>();
  const [draft, setDraft] = useState('');
  const [past, setPast] = useState<Guide>();
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const lock = useRef(false);
  const dirty = !!row && row.text !== draft;
  const discard = () => !dirty || window.confirm('放弃这份方法的未保存修改？');
  const path = '/method-guides/' + encodeURIComponent(name);

  function put(data: Guide) {
    if (data.name !== name || !/^[0-9a-f]{64}$/.test(data.version) || typeof data.text !== 'string') {
      throw Error('方法名、版本或正文不匹配，请重读核对。');
    }
    setRow(data);
    setDraft(data.text);
    setPast(undefined);
  }

  async function read(version?: string) {
    if (lock.current || (!version && !discard())) return;
    lock.current = true;
    setBusy(true);
    setError('');
    setNotice('');
    setPast(undefined);
    try {
      const data = await api.get<Guide>(path + (version ? '?version=' + encodeURIComponent(version) : ''));
      if (!version) put(data);
      else {
        if (data.name !== name || data.version !== version) throw Error('返回的历史版本不匹配。');
        setPast(data);
      }
    } catch (e) { setError('读取失败：' + errText(e)); }
    finally { lock.current = false; setBusy(false); }
  }

  useEffect(() => {
    if (!row) void read();
  }, [row]);

  async function save(reset = false) {
    if (!row || lock.current) return;
    if (reset && (dirty || !window.confirm('恢复这份规范方法的内置默认正文？现行副本会进入历史。'))) return;
    if (!reset && !draft.trim()) { setError('方法正文不能为空。'); return; }
    lock.current = true;
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const saved = await api.post<Guide>('/method-guides', {
        name, expected_version: row.version, ...(reset ? { reset: true } : { text: draft }),
      });
      put(saved);
      refresh();
      setNotice(reset ? '已恢复默认' : '方法已保存');
      try {
        const fresh = await api.get<Guide>(path);
        if (fresh.name !== name || fresh.version !== saved.version) throw Error('方法已更新，请重读。');
        setRow(fresh);
      } catch (e) { setError('历史更新失败：' + errText(e)); }
    } catch (e) { setError(errText(e)); }
    finally { lock.current = false; setBusy(false); }
  }

  const history = row?.history?.filter(version => version !== row.version);
  return <>
    <header className="sk-actions">
      <h2>{methods[name]}</h2>
      {dirty && <Tag tone="warn">草稿未保存</Tag>}
      <Btn disabled={busy} onClick={() => void read()}>重新读取</Btn>
    </header>
    {row && <>
      <p className="sk-note">{row.custom ? '工作区副本' : '内置默认'} · 当前版本 <code>{row.version}</code></p>
      {!busy && listed && listed.version !== row.version &&
        <p role="alert">目录版本与当前编辑版不同，请先核对草稿再重新读取。</p>}
      <fieldset disabled={busy}>
        <Field label="方法正文">
          <Area label="方法正文" rows={13} value={draft} onChange={v => {
            setDraft(v); setError(''); setNotice('');
          }} />
        </Field>
      </fieldset>
      <div className="sk-actions">
        <Btn kind="primary" disabled={busy || !dirty} onClick={() => void save()}>保存方法</Btn>
        <Btn disabled={busy || dirty || !row.custom} onClick={() => void save(true)}>恢复默认</Btn>
      </div>
    </>}
    {busy && <span role="status">处理中…</span>}
    {notice && <p role="status">{notice}</p>}
    {error && <p role="alert">{error}</p>}
    {row && <section className="sk-history">
      <h3>历史版本</h3>
      <div className="sk-actions">
        {history?.map(version => <Btn key={version} title={version} disabled={busy}
          onClick={() => void read(version)}>查看 {version.slice(0, 12)}</Btn>)}
        {history?.length === 0 && <small>还没有更早的版本</small>}
      </div>
      {past && <article className="sk-past">
        <p>历史版本 <code>{past.version}</code></p>
        <pre>{past.text}</pre>
        <Btn disabled={busy} onClick={() => {
          if (!discard()) return;
          setDraft(past.text); setNotice('已放入草稿，尚未写入'); setError('');
        }}>用此版作草稿</Btn>
      </article>}
    </section>}
  </>;
}

function Methods({ active }: { active: boolean }) {
  const catalog = useCatalog<{ items: GuideInfo[] }>('/method-guides', active);
  const [opened, setOpened] = useState<GuideInfo['name'][]>([]);
  const [selected, setSelected] = useState<GuideInfo['name']>();
  const [detail, setDetail] = useState(false);
  return <div className="sk-split" data-detail={detail}>
    <aside className="sk-index">
      <div className="sk-actions">
        <Btn onClick={catalog.refresh}>刷新列表</Btn>
        {selected && <button type="button" className="sk-mobile" onClick={() => setDetail(true)}>继续编辑</button>}
      </div>
      {catalog.error ? <p role="alert">{catalog.error}</p> : !catalog.data ? <Loading what="读取方法目录" /> :
        <div className="sk-list">
          {catalog.data.items.map(row => <button key={row.name} type="button" aria-pressed={selected === row.name}
            onClick={() => {
              if (!opened.includes(row.name)) setOpened([...opened, row.name]);
              setSelected(row.name);
              setDetail(true);
            }}>
            <strong>{methods[row.name]}</strong>
            <small>{row.custom ? '工作区副本' : '内置默认'} · {row.version.slice(0, 12)}</small>
          </button>)}
          {!catalog.data.items.length && <Blank>没有规范方法</Blank>}
        </div>}
    </aside>
    <div>
      <button type="button" className="sk-mobile" onClick={() => setDetail(false)}>返回列表</button>
      {!selected && <Blank>选择一份规范方法查看正文。</Blank>}
      {opened.map(name => <section className="sk-editor" key={name} hidden={name !== selected}>
        <GuideEditor name={name} refresh={catalog.refresh} listed={catalog.data?.items.find(g => g.name === name)} />
      </section>)}
    </div>
  </div>;
}

export default function Skills() {
  const [tab, setTab] = useState('skills');
  return <div className="sk-page">
    <details className="mb-4 text-sm leading-6">
      <summary className="text-leaf">什么时候把经验做成技能？</summary>
      <p>经验记这一次的经过，技能留给下次用。例如经常按月份筛花期，先搜已有方法，没有再新建技能。写清适用场景和步骤即可，也可关联来源经验编号。</p>
      <p>要连用多个工具，再编排流程、用样本合成试跑。试跑不保存也不外发，实际运行可能产生费用或发出消息。到「规范方法」可查阅和修订内部技术文库、长期关注和手机指南。</p>
      <p className="flex flex-wrap gap-x-4">工具说明：
        <a href="#tools?name=skills">查找、试跑与执行技能</a>
        <a href="#tools?name=learn_experience">记录经验</a>
        <a href="#tools?name=read_method">读取规范方法</a>
      </p>
    </details>
    <Tabs tabs={[{ key: 'skills', label: '个人技能' }, { key: 'methods', label: '规范方法' }]}
      value={tab} onChange={setTab} />
    <div hidden={tab !== 'skills'}><Personal active={tab === 'skills'} /></div>
    <div hidden={tab !== 'methods'}><Methods active={tab === 'methods'} /></div>
  </div>;
}
