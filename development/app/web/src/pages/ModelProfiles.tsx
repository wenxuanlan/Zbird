/** 服务商与其模型列表；凭据只写、不回显。 */
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { api, errText } from '../lib/api';
import { ReasoningSettings, readReasoning, reasoningBody, type Reasoning } from '../components/ReasoningSettings';
import { Area, Btn, Card, Err, Field, Input, Select, useToast } from '../components/ui';
import './Settings.css';

/** 方案公开视图：标头只回传名称和「已存」标志，值一概不回显；旧后端没有这个字段。 */
export type RequestOptionsPublic = {
  include_body?: unknown;
  exclude_body?: unknown;
  header_names?: unknown;
  headers_saved?: unknown;
};

/** 提交体：include_body 顶层覆盖、exclude_body 顶层删除、include_headers 大小写不敏感覆盖。 */
export type RequestOptionsSubmit = {
  include_body?: Record<string, unknown>;
  exclude_body?: string[];
  include_headers?: Record<string, string>;
};

export type WireApi = 'chat_completions' | 'responses';
const wireApiLabel = (value?: WireApi) => value === 'responses' ? 'Responses' : 'Chat Completions';

export type ModelProfile = {
  id: number;
  name: string;
  base_url: string;
  model: string;
  models?: string[]; // Pre-manager profiles may only provide model.
  cheap_model: string;
  key_saved: boolean;
  wire_api?: WireApi;
  reasoning?: Reasoning;
  request_options?: RequestOptionsPublic;
};

/** 后端只读回包：当前路由的有效上下文窗口；旧后端没有这个字段。 */
export type Capacity = { model?: string; source?: string; window?: number; manual_window?: number };

export type ModelProfilesPayload = {
  ok: boolean;
  profiles: ModelProfile[];
  active_profile_id?: number | null; // Absent means the backend cannot safely honor apply:false.
  current: {
    base_url: string;
    model: string;
    cheap_model: string;
    key_saved: boolean;
    wire_api?: WireApi;
    reasoning?: Reasoning;
    request_options?: RequestOptionsPublic;
  };
  environment_override: boolean;
  capacity?: Capacity;
};

/** 后端 source 直译，不猜数值；缺字段说明读不到，不冒充已确认。 */
const CAPACITY_SOURCES: Record<string, string> = {
  'provider-models': '上游 /models 接口确认',
  verified: '上游确认',
  'manual-capped': '手动设置，已按上游确认值封顶',
  'manual-unverified': '手动设置，未经上游确认',
  'unknown-bounded-fallback': '未确认，使用保守默认值',
};

export function capacityView(cap?: Capacity | null) {
  // 只认正安全整数：0/负数/小数/NaN 都不算读到了有效窗口。
  const ok = !!cap && typeof cap === 'object' && Number.isSafeInteger(cap.window) && (cap.window as number) > 0;
  if (!ok) {
    const given = !!cap && typeof cap === 'object' && cap.window !== undefined;
    return { read: false, window: '（未读取）', source: given ? '后端给的窗口不是正安全整数' : '后端未提供', fallback: true, sourceKey: '' };
  }
  const win = cap.window as number;
  const sourceKey = String(cap.source || '');
  return {
    read: true,
    window: `${win} tokens`,
    source: CAPACITY_SOURCES[sourceKey] || (sourceKey ? `未归类的来源 ${sourceKey}` : '后端未给来源'),
    fallback: sourceKey === 'unknown-bounded-fallback',
    sourceKey,
  };
}

/** POST /models/profiles 保存后回包在 GET 结构上多一个新建/编辑方案的 id。 */
export type SavedProfilesPayload = ModelProfilesPayload & { id?: number };

/** 旧本机代理端口：已从默认启动/必要组件退役，只提示，不自动迁移也不阻止用户显式填写。 */
export function retiredProxyUrl(url?: string): boolean {
  if (!url) return false;
  let parsed: URL;
  try {
    parsed = new URL(url.trim());
  } catch {
    return false;
  }
  if (parsed.port !== '8890') return false;
  return ['localhost', '127.0.0.1', '[::1]', '::1'].includes(parsed.hostname);
}

type Draft = {
  id: string;
  name: string;
  base_url: string;
  model: string;
  models: string[];
  cheap_model: string;
  api_key: string;
  no_key: boolean;
  wire_api: WireApi;
  reasoning: Reasoning;
  /** 三栏 JSON 原文；空串＝本次不提交（保持已存值），显式 {} / [] 才是清空。 */
  body_text: string;
  exclude_text: string;
  headers_text: string;
};

const EMPTY: Draft = {
  id: '',
  name: '',
  base_url: '',
  model: '',
  models: [],
  cheap_model: '',
  api_key: '',
  no_key: false,
  wire_api: 'chat_completions',
  reasoning: readReasoning(),
  body_text: '',
  exclude_text: '',
  headers_text: '',
};

/** 已存值 → 编辑栏文本；空对象/空数组显示为空，保存时等同「不提交」。 */
function optionsText(value: unknown): string {
  if (Array.isArray(value)) return value.length ? JSON.stringify(value, null, 2) : '';
  return value && typeof value === 'object' && Object.keys(value).length ? JSON.stringify(value, null, 2) : '';
}

function savedHeaderNames(profile?: ModelProfile): string[] {
  const raw = profile?.request_options?.header_names;
  return Array.isArray(raw) ? raw.filter((name): name is string => typeof name === 'string') : [];
}

function hasSavedHeaders(profile?: ModelProfile): boolean {
  return Boolean(profile?.request_options?.headers_saved) || savedHeaderNames(profile).length > 0;
}

/** 公开视图 → 草稿：主体/排除可回填；标头值不回显，只留空草稿。 */
function draftOf(profile: ModelProfile): Draft {
  const ro = profile.request_options;
  return {
    id: String(profile.id),
    name: profile.name,
    base_url: profile.base_url,
    model: profile.model,
    models: modelIds([profile.model, ...(profile.models ?? [])]),
    cheap_model: profile.cheap_model,
    wire_api: profile.wire_api ?? 'chat_completions',
    reasoning: readReasoning(profile.reasoning),
    api_key: '',
    no_key: false,
    body_text: optionsText(ro?.include_body),
    exclude_text: optionsText(ro?.exclude_body),
    headers_text: '',
  };
}

type BuiltOptions = { options: RequestOptionsSubmit; headersGiven: boolean; error?: string };
type HeaderDraft = Pick<Draft, 'headers_text'> & Partial<Pick<Draft, 'base_url' | 'wire_api'>>;

const GO_BASE = 'https://opencode.ai/inference/go/openai/v1';
const GO_BASES = new Set([GO_BASE, 'https://opencode.ai/inference/go/v1', 'https://opencode.ai/zen/go/v1']);

function isGoChat(d: HeaderDraft): boolean {
  return d.wire_api === 'chat_completions' && GO_BASES.has((d.base_url ?? '').trim().replace(/\/+$/, ''));
}

function autoSessionName(d: HeaderDraft): boolean {
  return isGoChat(d) && d.headers_text.trim().toLowerCase() === 'x-opencode-session';
}

/** 本地严格校验三栏 JSON；错误只说栏位和原因，绝不回显输入正文（可能含敏感值）。 */
export function requestOptionsBody(d: HeaderDraft & Pick<Draft, 'body_text' | 'exclude_text'>): BuiltOptions {
  const options: RequestOptionsSubmit = {};
  const fail = (error: string, headersGiven = false): BuiltOptions => ({ options, headersGiven, error });

  const bodyText = d.body_text.trim();
  let include: Record<string, unknown> | undefined;
  if (bodyText) {
    let raw: unknown;
    try {
      raw = JSON.parse(bodyText);
    } catch {
      return fail('包括主体参数不是合法 JSON，未保存（错误不回显正文）。');
    }
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return fail('包括主体参数必须是 JSON 对象，不能是数组或 null。');
    include = raw as Record<string, unknown>;
    if (include.stream !== undefined && include.stream !== false) return fail('包括主体参数不能把 stream 覆盖成 true：这里只发非流式请求。');
    options.include_body = include;
  }

  const excludeText = d.exclude_text.trim();
  let exclude: string[] | undefined;
  if (excludeText) {
    let raw: unknown;
    try {
      raw = JSON.parse(excludeText);
    } catch {
      return fail('排除主体参数不是合法 JSON，未保存（错误不回显正文）。');
    }
    if (!Array.isArray(raw) || !raw.every((key) => typeof key === 'string' && !!key.trim())) {
      return fail('排除主体参数必须是字符串数组，例如 ["temperature"]。');
    }
    exclude = raw as string[];
    if (new Set(exclude).size !== exclude.length) return fail('排除主体参数不能重复同一个键名。');
    options.exclude_body = exclude;
  }

  const header = headerOptions(d);
  return header.error ? fail(header.error) : { options: { ...options, ...header.options }, headersGiven: header.headersGiven };
}

function headerOptions(d: HeaderDraft): BuiltOptions {
  const options: RequestOptionsSubmit = {};
  const fail = (error: string): BuiltOptions => ({ options, headersGiven: false, error });
  // 仅在 Go 自动管理的线路上把单独输入的会话头名视为留空。不保存空值或固定会话号。
  const headerText = autoSessionName(d) ? '' : d.headers_text.trim();
  let headersGiven = false;
  if (headerText) {
    let raw: unknown;
    try {
      raw = JSON.parse(headerText);
    } catch {
      return fail('包含请求标头需要 JSON 格式的名称和值，例如 {"X-Trace":"1"}，不能只填标头名。不需要自定义时请留空。');
    }
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return fail('包含请求标头必须是 JSON 对象，例如 {"X-Trace": "1"}。');
    const headers: [string, string][] = [];
    for (const [name, value] of Object.entries(raw as Record<string, unknown>)) {
      if (!name.trim() || typeof value !== 'string') return fail('包含请求标头的名称不能为空，值必须是字符串。');
      if (/[\u0000-\u001f\u007f]/.test(name) || /[\u0000-\u001f\u007f]/.test(value)) return fail('包含请求标头的名称和值不能含换行或控制字符。');
      headers.push([name, value]);
    }
    headersGiven = true; // 给了对象就整块替换；{} 就是显式清空
    options.include_headers = Object.fromEntries(headers);
  }

  // 同名不拒绝：后端先顶层覆盖、再顶层删除，exclude 最后生效。
  return { options, headersGiven };
}

/** 提交体：编辑已有方案且密钥留空时省略 api_key（保留已存密钥）；勾选“不使用密钥”才显式传空清除。 */
export function profileBody(d: Draft, options?: RequestOptionsSubmit, apply = true): Record<string, unknown> {
  const body: Record<string, unknown> = {
    name: d.name.trim(),
    base_url: d.base_url.trim(),
    model: d.model.trim(),
    models: modelIds(d.models),
    apply,
    cheap_model: d.cheap_model.trim(),
    wire_api: d.wire_api ?? 'chat_completions',
    reasoning: reasoningBody(d.reasoning),
  };
  if (d.id) body.id = Number(d.id);
  if (d.no_key) body.api_key = '';
  else if (d.api_key) body.api_key = d.api_key;
  else if (!d.id) body.api_key = '';
  // 三栏全空时整块不提交，让后端保留已存值；显式 {} / [] 已在 options 里。
  if (options && Object.keys(options).length) body.request_options = options;
  return body;
}

const PRESETS: { key: string; name: string; base_url: string; wire_api: WireApi; no_key?: boolean }[] = [
  { key: 'opencode-go', name: 'OpenCode Go / Go Plus', base_url: GO_BASE, wire_api: 'chat_completions' },
  { key: 'deepseek', name: 'DeepSeek', base_url: 'https://api.deepseek.com/v1', wire_api: 'chat_completions' },
  { key: 'openai', name: 'OpenAI', base_url: 'https://api.openai.com/v1', wire_api: 'responses' },
  { key: 'ollama', name: 'Ollama（本机）', base_url: 'http://127.0.0.1:11434/v1', wire_api: 'chat_completions', no_key: true },
  { key: 'custom', name: '自定义', base_url: '', wire_api: 'chat_completions' },
];

function modelIds(values: readonly unknown[]): string[] {
  return [...new Set(values.flatMap(value => typeof value === 'string' && value.trim() ? [value.trim()] : []))];
}

function addressError(draft: Draft, original: ModelProfile | undefined, headersGiven: boolean): string {
  if (autoSessionName(draft) && savedHeaderNames(original).some(name => name.toLowerCase() === 'x-opencode-session')) {
    return '已有自定义会话标头。要改用自动会话，请重填其他需保留的标头，或填 {} 清空全部自定义标头。';
  }
  if (!original || original.base_url.trim() === draft.base_url.trim()) return '';
  if (!draft.api_key && !draft.no_key) return 'API 地址已变更：请重填此地址的密钥，或勾选「不使用密钥」。不会把已存密钥带到新地址。';
  if (hasSavedHeaders(original) && !headersGiven) return 'API 地址已变更：请在高级设置重填请求标头，或填 {} 清空。不会把已存标头带到新地址。';
  return '';
}

function managed(payload: ModelProfilesPayload | null) {
  return !!payload && Object.prototype.hasOwnProperty.call(payload, 'active_profile_id');
}

/** 检测由设置页提供；此组件绝不自动探测上游。 */
type ModelDetail = {
  name?: string; canonical_id?: string; last_updated?: string; release_date?: string;
  context?: number; output?: number; vision?: boolean; tools?: boolean;
};
type Directory = { models: string[]; model_details?: Record<string, ModelDetail> };

function describeModel(d?: ModelDetail) {
  if (!d) return '';
  return [
    d.name, d.canonical_id, d.last_updated && `更新：${d.last_updated}`, d.release_date && `发布：${d.release_date}`,
    d.context && `上下文：${d.context}`, d.output && `输出：${d.output}`,
    typeof d.vision === 'boolean' && `视觉：${d.vision ? '支持' : '不支持'}`,
    typeof d.tools === 'boolean' && `工具：${d.tools ? '支持' : '不支持'}`,
  ].filter(Boolean).join(' · ');
}

export function ModelProfiles({ 检测 }: { 检测?: ReactNode } = {}) {
  const toast = useToast();
  const [payload, setPayload] = useState<ModelProfilesPayload | null>(null);
  const [loadError, setLoadError] = useState('');
  const [writeUnknown, setWriteUnknown] = useState(false);
  const [reload, setReload] = useState(0);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [adding, setAdding] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [loadingModels, setLoadingModels] = useState(false);
  const [directory, setDirectory] = useState<Directory | null>(null);
  const available = directory?.models ?? null;
  const [search, setSearch] = useState('');
  const [manualId, setManualId] = useState('');
  const [choices, setChoices] = useState<Record<number, string>>({});
  const [error, setError] = useState('');
  const [errorAt, setErrorAt] = useState<'service' | 'models' | 'advanced' | 'save'>('save');
  const [discoveryError, setDiscoveryError] = useState('');
  const [note, setNote] = useState('');
  const seq = useRef(0);
  const probeSeq = useRef(0);
  const pending = useRef(false);
  const initialized = useRef(false);
  const panel = useRef<HTMLDivElement>(null);
  const advanced = useRef<HTMLDetailsElement>(null);
  const errorBox = useRef<HTMLDivElement>(null);
  const positionPanel = useRef(false);

  useEffect(() => {
    // Activity 恢复时沿用编辑状态；上一次 effect 发出的请求已失效。
    if (pending.current) {
      pending.current = false;
      setBusy(false);
      setWriteUnknown(true);
    }
    setLoadingModels(false);
    const mine = ++seq.current;
    api.get<ModelProfilesPayload>('/models/profiles').then(got => {
      if (mine !== seq.current) return;
      setPayload(got);
      setLoadError('');
      if (!initialized.current) {
        initialized.current = true;
        const profile = got.profiles?.find(p => p.id === got.active_profile_id);
        if (profile && managed(got)) setDraft(draftOf(profile));
      }
    }).catch(e => {
      if (mine === seq.current) setLoadError(errText(e));
    });
    return () => { ++seq.current; ++probeSeq.current; };
  }, [reload]);

  useEffect(() => {
    const el = panel.current;
    if (!el || !positionPanel.current) return;
    positionPanel.current = false;
    if (!el.getClientRects().length) return;
    el.focus({ preventScroll: true });
    if (el.getBoundingClientRect().top > window.innerHeight * .5 || el.getBoundingClientRect().top < 0) {
      el.scrollIntoView({ block: 'start' });
    }
  }, [adding, draft]);

  useEffect(() => {
    if (error && errorBox.current?.getClientRects().length) {
      errorBox.current.scrollIntoView({ block: 'nearest' });
    }
  }, [error, errorAt]);

  const report = (message: string, at: typeof errorAt) => {
    if (at === 'advanced' && advanced.current) advanced.current.open = true;
    setErrorAt(at);
    setError(message);
  };

  // 不把可能含输入值的后端正文带出密钥和自定义标头的写入/探测请求。
  const requestError = (e: unknown) => draft?.api_key || draft?.headers_text.trim()
    ? '请求未成功，草稿已保留。请检查地址、密钥和请求参数后重试（错误正文不回显）。'
    : errText(e);

  const resetProbe = () => {
    ++probeSeq.current;
    setLoadingModels(false);
    setDirectory(null);
    setSearch('');
    setDiscoveryError('');
  };
  const edit = (next: Draft | null, choosingPreset = false) => {
    resetProbe();
    positionPanel.current = !!next || choosingPreset;
    setDraft(next);
    setDirty(false);
    setAdding(choosingPreset);
    setManualId('');
    setError('');
    setNote('');
  };
  const change = (patch: Partial<Draft>, invalidatesProbe = false) => {
    if (invalidatesProbe) resetProbe();
    setDirty(true);
    setError('');
    setDraft(current => current ? { ...current, ...patch } : current);
  };

  const profiles = payload?.profiles ?? [];
  const current = payload?.current;
  const supported = managed(payload);
  const selected = profiles.find(p => String(p.id) === draft?.id);
  const active = profiles.find(p => p.id === payload?.active_profile_id);
  const cv = capacityView(payload?.capacity);
  const savedNames = savedHeaderNames(selected);
  const unsaved = dirty || !!manualId;
  const locked = busy || unsaved || adding;

  const mutate = async (send: () => Promise<ModelProfilesPayload>, describe: (got: ModelProfilesPayload) => string, closeEditor = false) => {
    if (!supported || pending.current) return;
    pending.current = true;
    setBusy(true);
    setError('');
    setNote('');
    const mine = ++seq.current;
    try {
      const got = await send();
      if (mine !== seq.current) return;
      if (!got?.ok) throw new Error('后端未确认操作成功。');
      setPayload(got);
      setChoices({});
      if (closeEditor || draft) edit(null);
      const message = describe(got);
      setNote(message);
      toast(message, 'ok');
    } catch (e) {
      if (mine === seq.current) report(requestError(e), 'save');
    } finally {
      if (mine === seq.current) {
        pending.current = false;
        setBusy(false);
      }
    }
  };

  const appliedNote = (got: ModelProfilesPayload) => got.environment_override
    ? '活动配置已更新，但 ZB_LLM_* 环境变量可能覆盖实际路由。'
    : '活动配置已更新，从下一次请求起使用；未验证上游连通性。';

  const save = (apply: boolean) => {
    if (!draft || !supported || pending.current) return;
    if (!draft.name.trim() || !draft.base_url.trim()) return report('请填写服务商名称和 API 地址。', 'service');
    if (!draft.model || !draft.models.includes(draft.model)) return report('请添加至少一个模型并选择主模型。', 'models');
    const built = requestOptionsBody(draft);
    const invalid = built.error || addressError(draft, selected, built.headersGiven);
    if (invalid) return report(invalid, built.error || invalid.includes('标头') ? 'advanced' : 'service');
    resetProbe();
    void mutate(() => api.post<SavedProfilesPayload>('/models/profiles', profileBody(draft, built.options, apply)),
      got => apply ? `已保存并使用。${appliedNote(got)}` : '已保存服务商；当前运行模型不变。', true);
  };

  const discover = async () => {
    if (!draft || !supported || pending.current || !draft.base_url.trim()) return;
    const headers = headerOptions(draft);
    const invalid = headers.error || addressError(draft, selected, headers.headersGiven);
    if (invalid) return report(invalid, headers.error || invalid.includes('标头') ? 'advanced' : 'service');
    setError('');
    resetProbe();
    const mine = probeSeq.current;
    const body: Record<string, unknown> = { base_url: draft.base_url.trim() };
    if (draft.id) body.id = Number(draft.id);
    if (draft.no_key) body.api_key = '';
    else if (draft.api_key) body.api_key = draft.api_key;
    if (headers.headersGiven) body.request_options = headers.options;
    setLoadingModels(true);
    try {
      const got = await api.post<Directory & { ok: true }>('/models/profiles/discover', body);
      if (mine !== probeSeq.current) return;
      if (!got?.ok || !Array.isArray(got.models)) throw new Error('后端未返回可用模型列表。');
      setDirectory({ models: modelIds(got.models), model_details: got.model_details });
    } catch (e) {
      if (mine === probeSeq.current) setDiscoveryError(requestError(e));
    } finally {
      if (mine === probeSeq.current) setLoadingModels(false);
    }
  };

  const toggleModel = (id: string, include: boolean) => {
    setDirty(true);
    setError('');
    setDraft(prev => {
      if (!prev) return prev;
      const models = include ? modelIds([...prev.models, id]) : prev.models.filter(model => model !== id);
      return { ...prev, models, model: models.includes(prev.model) ? prev.model : (models[0] ?? '') };
    });
  };
  const addManual = () => {
    if (!manualId.trim()) return;
    toggleModel(manualId.trim(), true);
    setManualId('');
  };

  const filtered = available?.filter(id => id.toLowerCase().includes(search.trim().toLowerCase()));
  const retiredWhere = [retiredProxyUrl(current?.base_url) && '当前地址', retiredProxyUrl(draft?.base_url) && '编辑中的地址'].filter(Boolean).join('和');
  const option = (value: string) => ({ value, label: value });

  const alertAt = (at: typeof errorAt) => error && errorAt === at &&
    <div ref={errorBox} className="mp-error"><Err msg={error} /></div>;

  return <Card className="model-profiles">
    <header className="mp-heading">
      <h3>模型服务商</h3>
      <small>{busy ? '处理中' : '密钥只写不回显'}</small>
      <Btn className="mp-add" disabled={!supported || locked} onClick={() => supported && !locked && edit(null, true)}>添加服务商</Btn>
    </header>
    <div className="mp-current" aria-label="当前生效模型">
      <span><small>当前模型</small><b>{current?.model || '（未读取）'}</b></span>
      <span><small>当前通道</small>{active?.name || current?.base_url || '（未读取）'}</span>
      <details>
        <summary><small>有效上下文窗口</small>{cv.window}</summary>
        <p role="status">窗口来源：{cv.source}。{cv.fallback ? '此窗口未获上游确认。' : ''}</p>
        {current?.base_url && active?.name && <p>当前地址：{current.base_url}</p>}
      </details>
      {检测 && <details className="mp-probe"><summary>上次检测与连通性测试</summary><div className="mt-2 grid gap-2">{检测}</div></details>}
    </div>
    {payload?.environment_override && <p role="status" className="my-2 border border-warn p-2 text-warn">检测到 ZB_LLM_* 环境变量可能覆盖此处的活动配置，实际路由以运行环境为准。</p>}
    {retiredWhere && <p role="status" className="my-2 border border-warn p-2 text-warn">{retiredWhere}指向本机 8890：旧本地代理已退役，不会自动迁移。请核对真实上游地址及对应的密钥和标头。其他本地服务（如 Ollama）仍可使用。</p>}
    {loadError && <Err msg={`读取服务商失败：${loadError}`} />}
    {writeUnknown && <p role="alert" className="text-warn">离开时的写入结果未知，草稿已保留。请重读并核对已保存的服务商，再决定是否提交。</p>}
    {(writeUnknown || loadError) && <Btn disabled={busy} onClick={() => {
      if (pending.current) return;
      setReload(t => t + 1);
      setWriteUnknown(false);
    }}>重读服务商</Btn>}
    {!payload && !loadError && <p role="status" className="text-mute">正在读取服务商…</p>}
    {payload && !supported && <p role="status" className="my-2 border border-warn p-2 text-warn">当前后端版本不支持新版服务商管理。请更新并重启后端后刷新此页；为防止误切换，暂不允许保存、探测、启用或删除。</p>}
    {note && <p role="status" className="mt-2 text-leaf">{note}</p>}
    <div className="mp-layout">
    <div className="mp-list">
      <h4>已保存的服务商</h4>
      {unsaved && <p role="status" className="mp-lock">请先保存或取消当前草稿，再切换或管理服务商。</p>}
      {payload && !profiles.length && <p className="text-mute">还没有已保存的服务商。添加后可以仅保存，或立即启用其中一个模型。</p>}
      {profiles.map(profile => {
        const models = modelIds([profile.model, ...(profile.models ?? [])]);
        const choice = models.includes(choices[profile.id]) ? choices[profile.id] : (models.includes(profile.model) ? profile.model : (models[0] ?? ''));
        const isActive = active?.id === profile.id;
        return <article key={profile.id} aria-label={profile.name} data-editing={selected?.id === profile.id}>
          <div className="mp-name"><h5>{profile.name}</h5>{isActive && <small>当前使用</small>}</div>
          <small>{profile.base_url}</small>
          <small>{wireApiLabel(profile.wire_api)} · {profile.key_saved ? '已存密钥' : '无密钥'}</small>
          <fieldset disabled={!supported || locked}>
            <Select label={`${profile.name}的模型`} value={choice} options={models.map(option)} onChange={model => setChoices(old => ({ ...old, [profile.id]: model }))} />
            <div className="mp-controls">
              <Btn disabled={!supported || locked} onClick={() => supported && !locked && edit(draftOf(profile))}>编辑</Btn>
              <Btn disabled={!supported || locked || !choice || (isActive && current?.model === choice)} onClick={() => !locked && void mutate(() => api.post<ModelProfilesPayload>(`/models/profiles/${profile.id}/activate`, { model: choice }), appliedNote)}>启用</Btn>
              <Btn kind="danger" disabled={!supported || locked} onClick={() => {
                if (!supported || locked || !window.confirm(`删除「${profile.name}」？只删除已存条目，当前运行配置不变。`)) return;
                void mutate(() => api.del<ModelProfilesPayload>(`/models/profiles/${profile.id}`), () => '已删除已存服务商；当前运行配置不变。');
              }}>删除</Btn>
            </div>
          </fieldset>
        </article>;
      })}
    </div>
    <div className="mp-detail" ref={panel} tabIndex={-1}>
    {!draft && !adding && supported && !!profiles.length && <p className="text-mute">选择服务商的「编辑」修改配置，或在列表中选择模型并启用。</p>}
    {supported && adding && <section className="space-y-3" aria-label="选择服务商预设">
      <h3 className="font-semibold">添加服务商 · 选择预设</h3>
      <p className="text-mute">预设只预填地址和协议，不会发送请求；也可以添加任意兼容接口。</p>
      <div className="flex flex-wrap gap-2">{PRESETS.map(preset => <Btn key={preset.key} onClick={() => edit({ ...EMPTY, name: preset.key === 'custom' ? '' : preset.name, base_url: preset.base_url, wire_api: preset.wire_api, no_key: !!preset.no_key })}>{preset.name}</Btn>)}<Btn onClick={() => edit(null)}>取消</Btn></div>
    </section>}
    {supported && draft && <section key={draft.id} aria-label="服务商编辑">
      <header className="mp-edit-heading">
        <h4>{draft.id ? '编辑服务商' : '新建服务商'}</h4>
        {unsaved && <small>尚未保存</small>}
        <small>{selected?.key_saved ? '留空保留已存密钥（不回显）' : '仅填写此地址的密钥'}</small>
      </header>
      <fieldset disabled={busy} className="mp-form">
        <div className="mp-fields">
          <Field label="服务商名称"><Input label="服务商名称" value={draft.name} onChange={name => change({ name })} /></Field>
          <Field label="接口协议">
            <Select label="接口协议" value={draft.wire_api} onChange={value => change({ wire_api: value as WireApi }, true)} options={[{ value: 'chat_completions', label: 'Chat Completions' }, { value: 'responses', label: 'Responses' }]} />
          </Field>
          <Field label="API 地址"><Input label="API 地址" value={draft.base_url} onChange={base_url => change({ base_url }, true)} placeholder="https://兼容接口/v1" /></Field>
          <div className="mp-key">
            <div className="mp-line">
              <span>API 密钥</span>
              <label><input type="checkbox" checked={draft.no_key} onChange={e => change({ no_key: e.target.checked, api_key: '' }, true)} />不使用密钥</label>
            </div>
            <input aria-label="API 密钥" type="password" autoComplete="new-password" disabled={draft.no_key} value={draft.api_key}
              placeholder={draft.no_key ? '不使用密钥' : selected?.key_saved ? '填写新密钥以替换' : '填写密钥'}
              onChange={e => change({ api_key: e.target.value }, true)} />
            {selected?.key_saved && draft.no_key && <small role="status">保存时清除已存密钥</small>}
          </div>
        </div>
        {alertAt('service')}
        {isGoChat(draft) && <p className="text-mute" role="status">
          OpenCode Go：密钥只填在「API 密钥」。竹鸟按聊天窗口自动生成 X-Opencode-Session，新建时「包含请求标头」留空即可。
          {savedNames.some(name => name.toLowerCase() === 'x-opencode-session') && ' 当前已保存固定会话标头，留空将沿用该值。'}
        </p>}
        <div className="mp-models">
          <div className="mp-line">
            <h4>模型列表</h4>
            <small>读取所填地址，不保存或切换当前模型。</small>
            <Btn className="mp-discover" disabled={!draft.base_url.trim() || loadingModels} onClick={() => void discover()}>{loadingModels ? '正在获取模型…' : '获取可用模型'}</Btn>
          </div>
          {discoveryError && <Err msg={`获取失败：${discoveryError} 可重试或手动添加 ID。`} />}
          {available !== null && <div className="grid gap-2 rounded border border-line p-2">
            {directory?.model_details && <p className="text-sm text-mute">版本与能力来自上游标注，不能证明后台实际运行的版本。</p>}
            <Input label="搜索可用模型" value={search} onChange={setSearch} placeholder="搜索可用模型" />
            <div className="grid max-h-48 gap-1 overflow-auto" aria-label="可用模型列表">
              {filtered?.length ? filtered.map(id => {
                const detail = describeModel(directory?.model_details?.[id]);
                return <label key={id} className="flex min-w-0 items-center gap-2">
                  <input type="checkbox" checked={draft.models.includes(id)} onChange={e => toggleModel(id, e.target.checked)} />
                  <span className="break-all">{id}{detail && <span className="block text-sm text-mute">{detail}</span>}</span>
                </label>;
              }) : <p className="text-mute">{available.length ? '没有匹配的模型。' : '接口未返回模型，可手动添加 ID。'}</p>}
            </div>
          </div>}
          <div className="mp-manual">
            <Input label="手动输入模型 ID" value={manualId} onChange={setManualId} placeholder="手动输入模型 ID" />
            <Btn disabled={!manualId.trim()} onClick={addManual}>添加模型 ID</Btn>
          </div>
          {!!draft.models.length && <ul className="flex flex-wrap gap-2" aria-label="已选模型">{draft.models.map(id => <li key={id} className="flex max-w-full items-center gap-1 rounded border border-line px-2 py-1"><span className="break-all">{id}</span><button type="button" aria-label={`移除模型 ${id}`} className="px-1 text-mute" onClick={() => toggleModel(id, false)}>×</button></li>)}</ul>}
          <div className="mp-fields">
            <Field label="主模型"><Select label="主模型" value={draft.model} options={draft.models.length ? draft.models.map(option) : [{ value: '', label: '请先添加模型' }]} onChange={model => change({ model })} /></Field>
            <Field label="便宜模型"><Input label="便宜模型" value={draft.cheap_model} placeholder="留空跟主模型一样" onChange={cheap_model => change({ cheap_model })} /></Field>
          </div>
          {alertAt('models')}
        </div>
        {alertAt('advanced')}
        <details className="mp-advanced" ref={advanced}>
          <summary>高级设置 · 推理与请求参数</summary>
          <div className="mt-2 grid gap-2">
            <ReasoningSettings value={draft.reasoning} onChange={reasoning => change({ reasoning })} />
            <p className="text-mute">主模型和便宜模型共用接口协议。主模型推理设置不影响不同的便宜模型，润色设置也独立。Responses 不能与认领同线路的 Gemini 兼容插件同时使用。</p>
            <p className="text-mute">以下 JSON 留空沿用已存值；填 {'{}'} 或 {'[]'} 显式清空。先覆盖顶层主体参数，再删除指定键，最后覆盖标头，不递归合并。</p>
            <Field label="包括主体参数" hint="JSON 对象"><Area label="包括主体参数" value={draft.body_text} onChange={body_text => change({ body_text })} rows={4} placeholder='{"temperature": 0.2}' /></Field>
            <Field label="排除主体参数" hint="JSON 字符串数组"><Area label="排除主体参数" value={draft.exclude_text} onChange={exclude_text => change({ exclude_text })} rows={3} placeholder='["top_p"]' /></Field>
            <Field label="包含请求标头" hint="选填，JSON 对象，须同时填写名称和值"><Area label="包含请求标头" value={draft.headers_text} onChange={headers_text => change({ headers_text }, true)} rows={3} placeholder='{"X-Trace": "..."}' /></Field>
            {hasSavedHeaders(selected) && <p className="text-mute" role="status">已存标头（值不回显）{savedNames.length ? `：${savedNames.join('、')}` : ''}。地址更换时请重填，或填 {'{}'} 清空。</p>}
          </div>
        </details>
        {alertAt('save')}
        <div className="mp-actions">
          <small>仅保存不切换；保存并使用会启用主模型。</small>
          <Btn onClick={() => edit(null)}>取消</Btn>
          <Btn onClick={() => save(false)}>保存</Btn>
          <Btn kind="primary" onClick={() => save(true)}>保存并使用</Btn>
        </div>
      </fieldset>
    </section>}
    {!draft && alertAt('save')}
    </div>
    </div>
  </Card>;
}
