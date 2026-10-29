/** 模型接口方案：历史方案选择、保存并使用、切换。密钥只写不回显，不写 localStorage。 */
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { api, errText } from '../lib/api';
import { ReasoningSettings, readReasoning, reasoningBody, reasoningLabel, type Reasoning } from '../components/ReasoningSettings';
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

export type ModelProfile = {
  id: number;
  name: string;
  base_url: string;
  model: string;
  cheap_model: string;
  key_saved: boolean;
  reasoning?: Reasoning;
  request_options?: RequestOptionsPublic;
};

/** 后端只读回包：当前路由的有效上下文窗口；旧后端没有这个字段。 */
export type Capacity = { model?: string; source?: string; window?: number; manual_window?: number };

export type ModelProfilesPayload = {
  ok: boolean;
  profiles: ModelProfile[];
  current: {
    base_url: string;
    model: string;
    cheap_model: string;
    key_saved: boolean;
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

/** POST /models/profiles 已应用并落盘，回包在 GET 结构上多一个新建/编辑方案的 id。 */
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
  cheap_model: string;
  api_key: string;
  no_key: boolean;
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
  cheap_model: '',
  api_key: '',
  no_key: false,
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
    cheap_model: profile.cheap_model,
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

  const headerText = d.headers_text.trim();
  let headersGiven = false;
  if (headerText) {
    let raw: unknown;
    try {
      raw = JSON.parse(headerText);
    } catch {
      return fail('包含请求标头不是合法 JSON，未保存（错误不回显正文）。');
    }
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return fail('包含请求标头必须是 JSON 对象，例如 {"X-Trace": "1"}。');
    const headers: Record<string, string> = {};
    for (const [name, value] of Object.entries(raw as Record<string, unknown>)) {
      if (!name.trim() || typeof value !== 'string') return fail('包含请求标头的名称不能为空，值必须是字符串。');
      if (/[\u0000-\u001f\u007f]/.test(name) || /[\u0000-\u001f\u007f]/.test(value)) return fail('包含请求标头的名称和值不能含换行或控制字符。');
      headers[name] = value;
    }
    headersGiven = true; // 给了对象就整块替换；{} 就是显式清空
    options.include_headers = headers;
  }

  // 同名不拒绝：后端先顶层覆盖、再顶层删除，exclude 最后生效。
  return { options, headersGiven };
}

/** 提交体：编辑已有方案且密钥留空时省略 api_key（保留已存密钥）；勾选“不使用密钥”才显式传空清除。 */
export function profileBody(d: Draft, options?: RequestOptionsSubmit): Record<string, unknown> {
  const body: Record<string, unknown> = {
    name: d.name.trim(),
    base_url: d.base_url.trim(),
    model: d.model.trim(),
    cheap_model: d.cheap_model.trim(),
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

/** 检测 slot：设置页把「上次检测结果 + 手动检测按钮」交进来，组件本身不发任何检测请求。 */
export function ModelProfiles({ 检测 }: { 检测?: ReactNode } = {}) {
  const toast = useToast();
  const [payload, setPayload] = useState<ModelProfilesPayload | null>(null);
  const [loadError, setLoadError] = useState('');
  const [draft, setDraft] = useState<Draft>(EMPTY);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [note, setNote] = useState('');
  const seq = useRef(0);
  const pending = useRef(false);

  useEffect(() => {
    const mine = ++seq.current;
    api
      .get<ModelProfilesPayload>('/models/profiles')
      .then((got) => {
        if (mine !== seq.current) return; // 旧 GET 不能覆盖之后发出的 POST
        setPayload(got);
        setLoadError('');
      })
      .catch((e) => {
        if (mine !== seq.current) return;
        setLoadError(errText(e));
      });
  }, []);

  const set = (key: 'name' | 'base_url' | 'model' | 'cheap_model', value: string) =>
    setDraft((d) => ({ ...d, [key]: value }));

  const pick = (id: string) => {
    const profile = (payload?.profiles || []).find((p) => String(p.id) === id);
    if (!profile) {
      // 新方案不继承任何已存标头（敏感草稿也不跨方案带走）。
      setDraft((d) => ({ ...d, id: '', api_key: '', no_key: false, headers_text: '' }));
      setError('');
      setNote('');
      return;
    }
    setDraft(draftOf(profile));
    setError('');
    setNote('');
  };

  const savedNote = (got: ModelProfilesPayload, name: string, verb: string) =>
    got.environment_override
      ? `${verb}「${name}」；但检测到 ZB_LLM_* 环境变量可能覆盖，实际以下次请求/启动读取的环境为准。未验证上游连通性。`
      : `${verb}「${name}」；下一次请求将使用此方案，未向上游验证连通性。`;

  const activate = async (id: string) => {
    const mine = ++seq.current;
    try {
      const got = await api.post<ModelProfilesPayload>(`/models/profiles/${encodeURIComponent(id)}/activate`, {});
      if (mine === seq.current) setPayload(got);
      const profile = (got.profiles || []).find((p) => String(p.id) === id);
      const name = profile?.name || draft.name.trim() || id;
      // 实际用的是已存方案：清掉本页 key 并回填元数据，别让新草稿冒充生效配置。
      setDraft((d) =>
        profile ? draftOf(profile) : { ...d, id, api_key: '', headers_text: '' },
      );
      setNote(savedNote(got, name, '已切换到'));
      toast('已切换到该方案', 'ok');
    } catch (e) {
      if (mine === seq.current) setError(`切换失败：${errText(e)}`);
    }
  };

  const saveAndUse = async () => {
    if (pending.current) return;
    if (!draft.name.trim() || !draft.base_url.trim() || !draft.model.trim()) {
      setError('方案名称、API 地址、模型名都要填。');
      return;
    }
    const built = requestOptionsBody(draft);
    if (built.error) {
      setError(built.error);
      return;
    }
    const original = (payload?.profiles || []).find((p) => String(p.id) === draft.id);
    const addressChanged = !!original && original.base_url.trim() !== draft.base_url.trim();
    // 前后端共同拒绝跨地址继承旧密钥；这里提交前先拦，要求重填或显式不使用密钥。
    if (addressChanged && !draft.api_key && !draft.no_key) {
      setError('编辑已有方案时改了 API 地址：请重填这个地址的密钥，或勾选「此接口不使用密钥」（也可新建方案）。不会把旧密钥自动带到新地址。');
      return;
    }
    // 标头值不回显，换地址时不能静默带过去：必须重填，或显式 {} 清空。
    if (addressChanged && hasSavedHeaders(original) && !built.headersGiven) {
      setError('编辑已有方案时改了 API 地址：此方案已存请求标头（值不回显）。请重新填写「包含请求标头」，或填 {} 明确清空；不会把旧标头带到新地址。');
      return;
    }
    pending.current = true;
    setBusy(true);
    setError('');
    setNote('');
    const mine = ++seq.current;
    try {
      let got: SavedProfilesPayload;
      try {
        // 后端保存即应用；一次 POST 就够，不再调 activate。
        got = await api.post<SavedProfilesPayload>('/models/profiles', profileBody(draft, built.options));
      } catch (e) {
        if (mine === seq.current) setError(errText(e)); // 失败保留草稿（含密钥与标头草稿），不假装成功
        return;
      }
      if (mine !== seq.current) return;
      setPayload(got);
      const savedId = got.id == null ? '' : String(got.id);
      const saved = (got.profiles || []).find((p) => String(p.id) === savedId);
      const ro = saved?.request_options;
      const name = saved?.name || draft.name.trim();
      // 已保存：清掉本页密钥与敏感标头草稿；非敏感两栏按回包回填（旧后端没这字段就不动）。
      setDraft((d) => ({
        ...d,
        id: savedId,
        api_key: '',
        headers_text: '',
        ...(ro ? { body_text: optionsText(ro.include_body), exclude_text: optionsText(ro.exclude_body) } : {}),
      }));
      if (!savedId) {
        setNote('方案已保存；回包未带方案 id，请在下拉中选中后点「切换到此方案」。');
        toast('方案已保存', 'ok');
        return;
      }
      setNote(savedNote(got, name, '已保存并切换到'));
      toast('方案已保存并切换', 'ok');
    } finally {
      pending.current = false;
      setBusy(false);
    }
  };

  const switchTo = () => {
    if (pending.current || !draft.id) return;
    pending.current = true;
    setBusy(true);
    setError('');
    setNote('');
    void activate(draft.id).finally(() => {
      pending.current = false;
      setBusy(false);
    });
  };

  const profiles = payload?.profiles || [];
  const current = payload?.current;
  const selected = profiles.find((p) => String(p.id) === draft.id);
  const cv = capacityView(payload?.capacity);
  const savedNames = selected ? savedHeaderNames(selected) : [];
  const retiredWhere = [
    retiredProxyUrl(current?.base_url) ? '当前生效地址' : '',
    retiredProxyUrl(draft.base_url) ? '正在编辑的地址' : '',
  ]
    .filter(Boolean)
    .join('和');
  // 窗口来源默认折叠；来源与补充说明均放在展开正文中。
  const 窗口说明 = cv.read
    ? cv.fallback
      ? '这是保守默认值，不是上游确认的容量：切换方案不会自动继承上一个模型的旧窗口，到「设置 · 运行设置」按这个模型真实容量填写手动窗口；确认前不要按更大窗口（比如 1M）使用。'
      : ''
    : '旧后端没有回传窗口信息；请到「设置 · 运行设置」核对当前路由的实际窗口，别按假设值使用。';

  return (
    <Card
      title="模型接口方案"
      extra={<Tag tone={busy ? 'warn' : 'plain'}>{busy ? '处理中' : '密钥只写不回显'}</Tag>}
    >
      <p className="text-mute">
        选历史方案只填元数据；选中已有方案点「切换到此方案」无需重输密钥。当前配置的自动历史由后端保留；保存与切换会改活动配置，下一次请求即使用新方案（除非被 ZB_LLM_* 覆盖），不验证连通性，也不重启服务。
      </p>
      {检测 ? <div className="my-2 grid gap-2 border border-line px-3 py-2">{检测}</div> : null}
      {payload?.environment_override ? (
        <div role="status" className="my-2 border border-warn px-3 py-2 text-warn">
          检测到 ZB_LLM_* 环境变量可能覆盖方案：这里的切换会改活动配置，但实际以下次启动/请求读取的环境为准。
        </div>
      ) : null}
      {retiredWhere ? (
        <div role="status" className="my-2 border border-warn px-3 py-2 text-warn">
          {`检测到${retiredWhere}指向本机 8890：旧本地代理已从默认启动和必要组件中退役，这里不会自动把配置迁移成别的上游，也不代表当前已经直连。请改成实际上游地址，并填写该地址的密钥/请求标头；其它本地模型服务（例如 Ollama）仍可照常填本机地址。`}
        </div>
      ) : null}
      <div className="grid grid-cols-2 gap-2">
        <Stat label="当前通道" value={current?.base_url || '（未读取）'} />
        <Stat label="当前模型" value={current?.model || '（未读取）'} />
        <Stat label="当前推理" value={current ? reasoningLabel(current.reasoning) : '（未读取）'} />
        <Stat label="便宜模型" value={current?.cheap_model || '（跟主模型）'} />
        <Stat label="当前密钥" value={current ? (current.key_saved ? '已存（不回显）' : '未存') : '（未读取）'} />
        <Stat label="有效上下文窗口" value={cv.window} />
      </div>
      <details className="group/window text-mute">
        <summary className="cursor-pointer list-none rounded py-1 focus-visible:outline focus-visible:outline-2 [&::-webkit-details-marker]:hidden">
          <span className="flex flex-wrap items-center justify-between gap-2">
            <span>窗口来源</span>
            <span className="shrink-0 text-[12px]">
              <span className="group-open/window:hidden">展开</span>
              <span className="hidden group-open/window:inline">收起</span>
            </span>
          </span>
        </summary>
        <p role="status">窗口来源：{cv.source}。{窗口说明}</p>
      </details>
      {loadError ? <Err msg={`读取方案失败：${loadError}`} /> : null}
      <fieldset disabled={busy} className="mt-4 grid gap-2">
        <Field label="选择方案" wide>
          <Select
            label="选择模型接口方案"
            value={draft.id}
            onChange={pick}
            options={[
              { value: '', label: '（新方案）' },
              ...profiles.map((p) => ({ value: String(p.id), label: `${p.name} · ${p.model} · ${p.base_url}` })),
            ]}
          />
        </Field>
        {selected ? (
          <p role="status" className="text-mute">
            已选「{selected.name}」；{selected.key_saved ? '此方案已存密钥（不回显）' : '此方案未存密钥'}。切换不需要重输密钥。
          </p>
        ) : profiles.length ? null : <p className="text-mute">还没有保存的方案；填下面的表单，保存并使用。</p>}
        <Field label="方案名称">
          <Input value={draft.name} onChange={(v) => set('name', v)} placeholder="例：本机 Ollama" />
        </Field>
        <Field label="API 地址">
          <Input value={draft.base_url} onChange={(v) => set('base_url', v)} placeholder="OpenAI 兼容地址，例：http://127.0.0.1:11434/v1" />
        </Field>
        <Field label="模型名">
          <Input value={draft.model} onChange={(v) => set('model', v)} placeholder="例：qwen2.5:7b" />
        </Field>
        <Field label="便宜模型" hint="可空；空=跟主模型一样">
          <Input value={draft.cheap_model} onChange={(v) => set('cheap_model', v)} placeholder="可空" />
        </Field>
        <ReasoningSettings value={draft.reasoning} onChange={reasoning => setDraft(d => ({ ...d, reasoning }))} />
        <p className="text-mute">主模型推理设置不作用于不同的便宜模型；润色推理设置独立。切换到此方案会使用已存档位，不使用未保存的草稿。</p>
        <details className="group/advanced col-span-2 border-t border-line pt-2">
          <summary className="cursor-pointer list-none rounded py-1 focus-visible:outline focus-visible:outline-2 [&::-webkit-details-marker]:hidden">
            <span className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-leaf">高级请求设置</span>
              <span className="shrink-0 text-[12px] text-mute">
                <span className="group-open/advanced:hidden">展开</span>
                <span className="hidden group-open/advanced:inline">收起</span>
              </span>
            </span>
          </summary>
          <div className="mt-2 grid gap-2">
          <p className="text-mute">
            高级请求设置：三栏都是 JSON。留空＝保存时不提交、沿用已存值；填 {'{}'} 或 {'[]'}＝显式清空。第一栏可能含私有模板参数，本地报错只说栏位和原因，不回显你填的正文。
          </p>
          <Field label="包括主体参数" wide hint="JSON 对象：顶层覆盖标准请求体的同名键">
            <Area
              label="包括主体参数"
              value={draft.body_text}
              onChange={(v) => setDraft((d) => ({ ...d, body_text: v }))}
              rows={5}
              placeholder='{"temperature": 0.2, "reasoning_effort": "high"}'
            />
          </Field>
          <Field label="排除主体参数" wide hint="JSON 字符串数组：顶层删除这些键">
            <Area
              label="排除主体参数"
              value={draft.exclude_text}
              onChange={(v) => setDraft((d) => ({ ...d, exclude_text: v }))}
              rows={3}
              placeholder='["top_p"]'
            />
          </Field>
          <Field label="包含请求标头" wide hint="JSON 对象：标头名→值，大小写不敏感覆盖">
            <Area
              label="包含请求标头"
              value={draft.headers_text}
              onChange={(v) => setDraft((d) => ({ ...d, headers_text: v }))}
              rows={4}
              placeholder='{"X-Trace": "..."}'
            />
          </Field>
          {savedNames.length ? (
            <p role="status" className="text-mute">
              此方案已存 {savedNames.length} 个请求标头（值不回显）：{savedNames.join('、')}。第三栏留空＝保存时保留；改 API 地址时必须重填或填 {'{}'} 清空，旧标头不会自动跟过去。
            </p>
          ) : null}
          <p className="text-mute">
            优先级：标准请求体 → 协议适配 → 上面的推理设置 → 第一栏顶层覆盖 → 第二栏顶层删除 → 第三栏标头覆盖（大小写不敏感）→ 发送前结构检查。所以第一栏会盖掉同名推理参数（reasoning_effort、thinking、generationConfig 等），第二栏再删掉；同一个键可以同时出现在两栏，最终以第二栏删除为准。不递归合并、不自动修正，类型不对在本地就拒绝保存。第三栏的值按敏感信息处理：保存后只显示名称，不写浏览器存储，也不进错误正文。
          </p>
          </div>
        </details>
        <Field label="API 密钥" hint={draft.id ? '留空保留此方案已存密钥' : '新方案可留空（本机无需密钥）'}>
          <Input
            type="password"
            value={draft.no_key ? '' : draft.api_key}
            onChange={(v) => setDraft((d) => ({ ...d, api_key: v, no_key: v ? false : d.no_key }))}
            disabled={draft.no_key}
            placeholder={draft.id ? '留空保留已存密钥' : '可留空'}
          />
        </Field>
        <label className="flex items-center gap-2 text-mute">
          <input
            type="checkbox"
            checked={draft.no_key}
            onChange={(e) => setDraft((d) => ({ ...d, no_key: e.target.checked, api_key: e.target.checked ? '' : d.api_key }))}
          />
          此接口不使用密钥{draft.id ? '（勾选会清除该方案已存密钥）' : ''}
        </label>
      </fieldset>
      {error ? <Err msg={error} /> : null}
      {note ? <p role="status" className="text-leaf">{note}</p> : null}
      <div className="mt-2 flex flex-wrap gap-2">
        <Btn kind="primary" disabled={busy} onClick={saveAndUse}>
          保存并使用
        </Btn>
        <Btn disabled={busy || !draft.id} onClick={switchTo}>
          切换到此方案
        </Btn>
        <Btn
          disabled={busy}
          onClick={() => {
            // 新方案不继承旧标头；敏感草稿不跨方案保留。
            setDraft((d) => ({ ...d, id: '', api_key: '', no_key: false, headers_text: '' }));
            setError('');
            setNote('');
          }}
        >
          新建方案
        </Btn>
      </div>
      <p className="text-mute">
        这里的密钥和请求标头按所填地址直接发起请求，不再依赖内置代理；若填写本地代理地址，仍由该地址转发。两者都不写浏览器存储，保存成功后本页输入即清空。
        原生 Gemini 协议需启用「Gemini 兼容」插件；关闭后使用默认 OpenAI 兼容协议。保存配置不代表已验证连通性。
      </p>
    </Card>
  );
}
