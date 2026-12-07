/** 服务商与其模型列表；凭据只写、不回显。 */
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { api, errText } from '../lib/api';
import { ReasoningSettings, readReasoning, reasoningBody, type Reasoning } from '../components/ReasoningSettings';
import { Area, Btn, Card, Err, Field, Input, Select, Stat, Tag, useToast } from '../components/ui';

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

/** 本地严格校验三栏 JSON；错误只说栏位和原因，绝不回显输入正文（可能含敏感值）。 */
export function requestOptionsBody(d: Pick<Draft, 'body_text' | 'exclude_text' | 'headers_text'>): BuiltOptions {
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

  const header = headerOptions(d.headers_text);
  return header.error ? fail(header.error) : { options: { ...options, ...header.options }, headersGiven: header.headersGiven };
}

function headerOptions(text: string): BuiltOptions {
  const options: RequestOptionsSubmit = {};
  const fail = (error: string): BuiltOptions => ({ options, headersGiven: false, error });
  const headerText = text.trim();
  let headersGiven = false;
  if (headerText) {
    let raw: unknown;
    try {
      raw = JSON.parse(headerText);
    } catch {
      return fail('包含请求标头不是合法 JSON，未保存（错误不回显正文）。');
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
  { key: 'deepseek', name: 'DeepSeek', base_url: 'https://api.deepseek.com/v1', wire_api: 'chat_completions' },
  { key: 'openai', name: 'OpenAI', base_url: 'https://api.openai.com/v1', wire_api: 'responses' },
  { key: 'ollama', name: 'Ollama（本机）', base_url: 'http://127.0.0.1:11434/v1', wire_api: 'chat_completions', no_key: true },
  { key: 'custom', name: '自定义', base_url: '', wire_api: 'chat_completions' },
];

function modelIds(values: readonly unknown[]): string[] {
  return [...new Set(values.flatMap(value => typeof value === 'string' && value.trim() ? [value.trim()] : []))];
}

function addressError(draft: Draft, original: ModelProfile | undefined, headersGiven: boolean): string {
  if (!original || original.base_url.trim() === draft.base_url.trim()) return '';
  if (!draft.api_key && !draft.no_key) return 'API 地址已变更：请重填此地址的密钥，或勾选「不使用密钥」。不会把已存密钥带到新地址。';
  if (hasSavedHeaders(original) && !headersGiven) return 'API 地址已变更：请在高级设置重填请求标头，或填 {} 清空。不会把已存标头带到新地址。';
  return '';
}

function managed(payload: ModelProfilesPayload | null) {
  return !!payload && Object.prototype.hasOwnProperty.call(payload, 'active_profile_id');
}

/** 检测由设置页提供；此组件绝不自动探测上游。 */
export function ModelProfiles({ 检测 }: { 检测?: ReactNode } = {}) {
  const toast = useToast();
  const [payload, setPayload] = useState<ModelProfilesPayload | null>(null);
  const [loadError, setLoadError] = useState('');
  const [draft, setDraft] = useState<Draft | null>(null);
  const [adding, setAdding] = useState(false);
  const [busy, setBusy] = useState(false);
  const [loadingModels, setLoadingModels] = useState(false);
  const [available, setAvailable] = useState<string[] | null>(null);
  const [search, setSearch] = useState('');
  const [manualId, setManualId] = useState('');
  const [choices, setChoices] = useState<Record<number, string>>({});
  const [error, setError] = useState('');
  const [discoveryError, setDiscoveryError] = useState('');
  const [note, setNote] = useState('');
  const seq = useRef(0);
  const probeSeq = useRef(0);
  const pending = useRef(false);

  useEffect(() => {
    const mine = ++seq.current;
    api.get<ModelProfilesPayload>('/models/profiles').then(got => {
      if (mine === seq.current) setPayload(got);
    }).catch(e => {
      if (mine === seq.current) setLoadError(errText(e));
    });
    return () => { ++seq.current; ++probeSeq.current; };
  }, []);

  const resetProbe = () => {
    ++probeSeq.current;
    setLoadingModels(false);
    setAvailable(null);
    setSearch('');
    setDiscoveryError('');
  };
  const edit = (next: Draft | null, choosingPreset = false) => {
    resetProbe();
    setDraft(next);
    setAdding(choosingPreset);
    setManualId('');
    setError('');
    setNote('');
  };
  const change = (patch: Partial<Draft>, invalidatesProbe = false) => {
    if (invalidatesProbe) resetProbe();
    setDraft(current => current ? { ...current, ...patch } : current);
  };

  const profiles = payload?.profiles ?? [];
  const current = payload?.current;
  const supported = managed(payload);
  const selected = profiles.find(p => String(p.id) === draft?.id);
  const active = profiles.find(p => p.id === payload?.active_profile_id);
  const cv = capacityView(payload?.capacity);
  const savedNames = savedHeaderNames(selected);
  const locked = busy || !!draft || adding;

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
      if (closeEditor) edit(null);
      const message = describe(got);
      setNote(message);
      toast(message, 'ok');
    } catch (e) {
      if (mine === seq.current) setError(errText(e));
    } finally {
      pending.current = false;
      if (mine === seq.current) setBusy(false);
    }
  };

  const appliedNote = (got: ModelProfilesPayload) => got.environment_override
    ? '活动配置已更新，但 ZB_LLM_* 环境变量可能覆盖实际路由。'
    : '活动配置已更新，从下一次请求起使用；未验证上游连通性。';

  const save = (apply: boolean) => {
    if (!draft || !supported || pending.current) return;
    if (!draft.name.trim() || !draft.base_url.trim() || !draft.model || !draft.models.includes(draft.model)) {
      setError('请填写服务商名称和 API 地址，添加至少一个模型并选择主模型。');
      return;
    }
    const built = requestOptionsBody(draft);
    const invalid = built.error || addressError(draft, selected, built.headersGiven);
    if (invalid) { setError(invalid); return; }
    resetProbe();
    void mutate(() => api.post<SavedProfilesPayload>('/models/profiles', profileBody(draft, built.options, apply)),
      got => apply ? `已保存并使用。${appliedNote(got)}` : '已保存服务商；当前运行模型不变。', true);
  };

  const discover = async () => {
    if (!draft || !supported || pending.current || !draft.base_url.trim()) return;
    const headers = headerOptions(draft.headers_text);
    const invalid = headers.error || addressError(draft, selected, headers.headersGiven);
    if (invalid) { setDiscoveryError(invalid); return; }
    const mine = ++probeSeq.current;
    const body: Record<string, unknown> = { base_url: draft.base_url.trim() };
    if (draft.id) body.id = Number(draft.id);
    if (draft.no_key) body.api_key = '';
    else if (draft.api_key) body.api_key = draft.api_key;
    if (headers.headersGiven) body.request_options = headers.options;
    setDiscoveryError('');
    setLoadingModels(true);
    try {
      const got = await api.post<{ ok: true; models: string[] }>('/models/profiles/discover', body);
      if (mine !== probeSeq.current) return;
      if (!got?.ok || !Array.isArray(got.models)) throw new Error('后端未返回可用模型列表。');
      setAvailable(modelIds(got.models));
      setSearch('');
    } catch (e) {
      if (mine === probeSeq.current) setDiscoveryError(errText(e));
    } finally {
      if (mine === probeSeq.current) setLoadingModels(false);
    }
  };

  const toggleModel = (id: string, include: boolean) => {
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

  return <Card title="模型服务商" extra={<Tag tone={busy ? 'warn' : 'plain'}>{busy ? '处理中' : '密钥只写不回显'}</Tag>}>
    <div className="mb-3 grid gap-2 border border-line p-3 sm:grid-cols-2" aria-label="当前生效模型">
      <Stat label="当前模型" value={current?.model || '（未读取）'} />
      <Stat label="当前通道" value={active?.name || current?.base_url || '（未读取）'} />
      {current?.base_url && active?.name && <p className="break-all text-mute sm:col-span-2">{current.base_url}</p>}
      <Stat label="有效上下文窗口" value={cv.window} />
      <details className="text-mute">
        <summary className="cursor-pointer">窗口来源</summary>
        <p role="status">窗口来源：{cv.source}。{cv.fallback ? '此窗口未获上游确认。' : ''}</p>
      </details>
    </div>
    {检测 && <details className="my-2 border border-line px-3 py-2"><summary className="cursor-pointer">上次检测与连通性测试</summary><div className="mt-2 grid gap-2">{检测}</div></details>}
    {payload?.environment_override && <p role="status" className="my-2 border border-warn p-2 text-warn">检测到 ZB_LLM_* 环境变量可能覆盖此处的活动配置，实际路由以运行环境为准。</p>}
    {retiredWhere && <p role="status" className="my-2 border border-warn p-2 text-warn">{retiredWhere}指向本机 8890：旧本地代理已退役，不会自动迁移。请核对真实上游地址及对应的密钥和标头。其他本地服务（如 Ollama）仍可使用。</p>}
    {loadError && <Err msg={`读取服务商失败：${loadError}`} />}
    {!payload && !loadError && <p role="status" className="text-mute">正在读取服务商…</p>}
    {payload && !supported && <p role="status" className="my-2 border border-warn p-2 text-warn">当前后端版本不支持新版服务商管理。请更新并重启后端后刷新此页；为防止误切换，暂不允许保存、探测、启用或删除。</p>}
    <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
      <h3 className="font-semibold">已保存的服务商</h3>
      <Btn kind="primary" disabled={!supported || locked} onClick={() => edit(null, true)}>添加服务商</Btn>
    </div>
    {payload && !profiles.length && <p className="text-mute">还没有已保存的服务商。添加后可以仅保存，或立即启用其中一个模型。</p>}
    <div className="grid gap-2 sm:grid-cols-2">
      {profiles.map(profile => {
        const models = modelIds([profile.model, ...(profile.models ?? [])]);
        const choice = models.includes(choices[profile.id]) ? choices[profile.id] : (models.includes(profile.model) ? profile.model : (models[0] ?? ''));
        const isActive = active?.id === profile.id;
        return <article key={profile.id} aria-label={profile.name} className="min-w-0 space-y-2 rounded border border-line p-3">
          <div className="flex flex-wrap items-center gap-2"><h4 className="break-all font-semibold">{profile.name}</h4>{isActive && <Tag tone="ok">当前使用</Tag>}</div>
          <p className="break-all text-sm text-mute">{profile.base_url} · {wireApiLabel(profile.wire_api)} · {profile.key_saved ? '已存密钥' : '无密钥'}</p>
          <fieldset disabled={!supported || locked} className="grid gap-2">
            <Select label={`${profile.name}的模型`} value={choice} options={models.map(option)} onChange={model => setChoices(old => ({ ...old, [profile.id]: model }))} />
            <div className="flex flex-wrap gap-2">
              <Btn disabled={!choice || (isActive && current?.model === choice)} onClick={() => !locked && void mutate(() => api.post<ModelProfilesPayload>(`/models/profiles/${profile.id}/activate`, { model: choice }), appliedNote)}>启用</Btn>
              <Btn onClick={() => supported && !locked && edit(draftOf(profile))}>编辑</Btn>
              <Btn kind="danger" onClick={() => {
                if (!supported || locked || !window.confirm(`删除「${profile.name}」？只删除已存条目，当前运行配置不变。`)) return;
                void mutate(() => api.del<ModelProfilesPayload>(`/models/profiles/${profile.id}`), () => '已删除已存服务商；当前运行配置不变。');
              }}>删除</Btn>
            </div>
          </fieldset>
        </article>;
      })}
    </div>
    {supported && adding && <section className="mt-4 space-y-2 border border-line p-3" aria-label="选择服务商预设">
      <h3 className="font-semibold">添加服务商 · 选择预设</h3>
      <p className="text-mute">预设只预填地址和协议，不会发送请求；也可以添加任意兼容接口。</p>
      <div className="flex flex-wrap gap-2">{PRESETS.map(preset => <Btn key={preset.key} onClick={() => edit({ ...EMPTY, name: preset.key === 'custom' ? '' : preset.name, base_url: preset.base_url, wire_api: preset.wire_api, no_key: !!preset.no_key })}>{preset.name}</Btn>)}<Btn onClick={() => edit(null)}>取消</Btn></div>
    </section>}
    {supported && draft && <section className="mt-4 space-y-2 border border-line p-3" aria-label="服务商编辑">
      <h3 className="font-semibold">{draft.id ? '编辑服务商' : '新建服务商'}</h3>
      <fieldset disabled={busy} className="grid gap-2">
        <div className="grid gap-2 sm:grid-cols-2">
          <Field label="服务商名称"><Input label="服务商名称" value={draft.name} onChange={name => change({ name })} /></Field>
          <Field label="API 地址"><Input label="API 地址" value={draft.base_url} onChange={base_url => change({ base_url }, true)} placeholder="https://gateway.example/v1" /></Field>
          <Field label="API 密钥" hint={selected?.key_saved ? '留空保留已存密钥（不回显）' : '仅填写此地址的密钥'}>
            <input aria-label="API 密钥" type="password" autoComplete="new-password" className="w-full rounded border border-line bg-paper px-2 py-1" disabled={draft.no_key} value={draft.api_key} onChange={e => change({ api_key: e.target.value }, true)} />
          </Field>
          <label className="flex items-center gap-2 text-mute"><input type="checkbox" checked={draft.no_key} onChange={e => change({ no_key: e.target.checked, api_key: '' }, true)} />不使用密钥{selected?.key_saved ? '（保存时清除已存密钥）' : ''}</label>
        </div>
        <div className="grid gap-2 border-t border-line pt-2">
          <h4 className="font-semibold">模型列表</h4>
          <div className="flex flex-wrap items-center gap-2">
            <Btn disabled={!draft.base_url.trim() || loadingModels} onClick={() => void discover()}>{loadingModels ? '正在获取模型…' : '获取可用模型'}</Btn>
            <span className="text-mute">主动向所填地址读取模型；不会保存或切换当前模型。</span>
          </div>
          {discoveryError && <Err msg={`获取失败：${discoveryError} 可重试或手动添加 ID。`} />}
          {available !== null && <div className="grid gap-2 rounded border border-line p-2">
            <Input label="搜索可用模型" value={search} onChange={setSearch} placeholder="搜索可用模型" />
            <div className="grid max-h-48 gap-1 overflow-auto" aria-label="可用模型列表">
              {filtered?.length ? filtered.map(id => <label key={id} className="flex min-w-0 items-center gap-2"><input type="checkbox" checked={draft.models.includes(id)} onChange={e => toggleModel(id, e.target.checked)} /><span className="break-all">{id}</span></label>) : <p className="text-mute">{available.length ? '没有匹配的模型。' : '接口未返回模型，可手动添加 ID。'}</p>}
            </div>
          </div>}
          <div className="flex flex-wrap items-center gap-2">
            <Input label="手动输入模型 ID" value={manualId} onChange={setManualId} placeholder="手动输入模型 ID" className="min-w-48 flex-1" />
            <Btn disabled={!manualId.trim()} onClick={addManual}>添加模型 ID</Btn>
          </div>
          {!!draft.models.length && <ul className="flex flex-wrap gap-2" aria-label="已选模型">{draft.models.map(id => <li key={id} className="flex max-w-full items-center gap-1 rounded border border-line px-2 py-1"><span className="break-all">{id}</span><button type="button" aria-label={`移除模型 ${id}`} className="px-1 text-mute" onClick={() => toggleModel(id, false)}>×</button></li>)}</ul>}
          <Field label="主模型" hint="保存并使用时启用此模型；也可从服务商卡片另选。"><Select label="主模型" value={draft.model} options={draft.models.length ? draft.models.map(option) : [{ value: '', label: '请先添加模型' }]} onChange={model => change({ model })} /></Field>
        </div>
        <details className="border-t border-line pt-2">
          <summary className="cursor-pointer text-leaf">高级设置：接口协议、推理与请求参数</summary>
          <div className="mt-2 grid gap-2">
            <Field label="接口协议" hint="此服务商的主模型和便宜模型共用。">
              <Select label="接口协议" value={draft.wire_api} onChange={value => change({ wire_api: value as WireApi })} options={[{ value: 'chat_completions', label: 'Chat Completions' }, { value: 'responses', label: 'Responses' }]} />
            </Field>
            <Field label="便宜模型" hint="可空；空＝跟主模型一样。"><Input label="便宜模型" value={draft.cheap_model} onChange={cheap_model => change({ cheap_model })} /></Field>
            <ReasoningSettings value={draft.reasoning} onChange={reasoning => change({ reasoning })} />
            <p className="text-mute">主模型推理设置不影响不同的便宜模型，润色设置也独立。Responses 不能与认领同线路的 Gemini 兼容插件同时使用。</p>
            <p className="text-mute">以下 JSON 留空沿用已存值；填 {'{}'} 或 {'[]'} 显式清空。先覆盖顶层主体参数，再删除指定键，最后覆盖标头，不递归合并。</p>
            <Field label="包括主体参数" hint="JSON 对象"><Area label="包括主体参数" value={draft.body_text} onChange={body_text => change({ body_text })} rows={4} placeholder='{"temperature": 0.2}' /></Field>
            <Field label="排除主体参数" hint="JSON 字符串数组"><Area label="排除主体参数" value={draft.exclude_text} onChange={exclude_text => change({ exclude_text })} rows={3} placeholder='["top_p"]' /></Field>
            <Field label="包含请求标头" hint="JSON 对象，键不区分大小写"><Area label="包含请求标头" value={draft.headers_text} onChange={headers_text => change({ headers_text }, true)} rows={3} placeholder='{"X-Trace": "..."}' /></Field>
            {hasSavedHeaders(selected) && <p className="text-mute" role="status">已存标头（值不回显）{savedNames.length ? `：${savedNames.join('、')}` : ''}。地址更换时请重填，或填 {'{}'} 清空。</p>}
          </div>
        </details>
        <div className="flex flex-wrap gap-2">
          <Btn onClick={() => save(false)}>保存</Btn><Btn kind="primary" onClick={() => save(true)}>保存并使用</Btn><Btn onClick={() => edit(null)}>取消</Btn>
        </div>
      </fieldset>
    </section>}
    {error && <Err msg={error} />}
    {note && <p role="status" className="mt-2 text-leaf">{note}</p>}
  </Card>;
}
