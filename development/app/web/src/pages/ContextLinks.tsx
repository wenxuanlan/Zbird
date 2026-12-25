/** 只读查看共享上下文中的联想词；来源正文仅在主人主动点击后读取。 */
import { useEffect, useMemo, useState, type ReactNode } from 'react';
import { api, errText, token } from '../lib/api';
import { Btn, Loading, Tag } from '../components/ui';
import './ContextLinks.css';

export type Association = {
  id: string;
  revision: number;
  kind?: 'glossary' | 'memory_index' | 'source_link' | string;
  term: string;
  aliases: string[];
  explanation: string;
  recall_query?: string;
  source_path: string;
  anchor?: string;
  source_state?: { changed?: boolean; size?: number; mtime_ns?: number; sha256?: string };
};

type ContextMessage = {
  role?: string;
  name?: string;
  content?: unknown;
  tool_calls?: unknown[];
  tool_call_id?: string;
  archive_ref?: string;
};

type SourceResult = {
  text?: string;
  kind?: string;
  changed?: boolean;
  source_changed?: boolean;
  status?: string;
  source_path?: string;
  size?: number;
  reason?: string;
  message?: string;
};

type Occurrence = { start: number; end: number; item: Association; matched: string };

function visibleText(message: ContextMessage): string {
  const content = typeof message.content === 'string' ? message.content : '';
  const calls = Array.isArray(message.tool_calls) && message.tool_calls.length
    ? '\n' + message.tool_calls.map(call => {
      const row = call && typeof call === 'object' ? call as Record<string, unknown> : {};
      const fn = row.function && typeof row.function === 'object' ? row.function as Record<string, unknown> : {};
      const args = typeof fn.arguments === 'string' ? fn.arguments : JSON.stringify(fn.arguments ?? '');
      return `工具 ${String(fn.name ?? row.name ?? '调用')}\n${args}`;
    }).join('\n')
    : '';
  return content + calls;
}

/** 与后端的字面匹配约定一致：大小写不敏感；仅 ASCII 词边界防止单词内部误中。 */
export function findAssociationOccurrences(text: string, associations: Association[]): Occurrence[] {
  if (!text || !associations.length) return [];
  const candidates: Occurrence[] = [];
  const escape = (value: string) => value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  for (const item of associations) {
    const forms = [item.term, ...(Array.isArray(item.aliases) ? item.aliases : [])]
      .filter(value => typeof value === 'string' && value.trim());
    const seenForms = new Set<string>();
    for (const raw of forms) {
      const form = raw.trim();
      const key = form.toLocaleLowerCase('en-US');
      if (!key || seenForms.has(key)) continue;
      seenForms.add(key);
      const pattern = new RegExp(escape(form), 'giu');
      for (const found of text.matchAll(pattern)) {
        const at = found.index ?? -1;
        if (at < 0) continue;
        const before = at > 0 ? text[at - 1] : '';
        const matched = found[0];
        const after = text[at + matched.length] || '';
        const asciiWord = /[A-Za-z0-9_]/;
        const startsAsciiWord = /^[A-Za-z0-9]/.test(form);
        const endsAsciiWord = /[A-Za-z0-9]$/.test(form);
        if ((!startsAsciiWord || !asciiWord.test(before)) && (!endsAsciiWord || !asciiWord.test(after))) {
          candidates.push({ start: at, end: at + matched.length, item, matched });
        }
      }
    }
  }
  candidates.sort((a, b) => a.start - b.start || (b.end - b.start) - (a.end - a.start) || a.item.id.localeCompare(b.item.id));
  const result: Occurrence[] = [];
  let end = -1;
  for (const candidate of candidates) {
    if (candidate.start < end) continue;
    result.push(candidate);
    end = candidate.end;
  }
  return result;
}

export function highlightAssociationText(text: string, associations: Association[], onSelect: (item: Association) => void): ReactNode {
  const matches = findAssociationOccurrences(text, associations);
  if (!matches.length) return text;
  const parts: ReactNode[] = [];
  let from = 0;
  for (const match of matches) {
    if (match.start > from) parts.push(text.slice(from, match.start));
    parts.push(<button key={`${match.item.id}:${match.start}`} type="button" className="context-association-hit"
      title={`查看「${match.item.term}」的解释`} onClick={() => onSelect(match.item)}>{text.slice(match.start, match.end)}</button>);
    from = match.end;
  }
  if (from < text.length) parts.push(text.slice(from));
  return parts;
}

function asAssociations(value: unknown): Association[] {
  const root = value && typeof value === 'object' ? value as Record<string, unknown> : {};
  const rows = Array.isArray(root.records) ? root.records : Array.isArray(root.associations) ? root.associations : Array.isArray(root.items) ? root.items : [];
  return rows.flatMap(raw => {
    if (!raw || typeof raw !== 'object') return [];
    const row = raw as Record<string, unknown>;
    if (typeof row.id !== 'string' || typeof row.term !== 'string') return [];
    return [{
      id: row.id,
      revision: typeof row.revision === 'number' ? row.revision : 0,
      kind: typeof row.kind === 'string' ? row.kind : 'glossary',
      term: row.term,
      aliases: Array.isArray(row.aliases) ? row.aliases.filter((x): x is string => typeof x === 'string') : [],
      explanation: typeof row.explanation === 'string' ? row.explanation : '',
      recall_query: typeof row.recall_query === 'string' ? row.recall_query : '',
      source_path: typeof row.source_path === 'string' ? row.source_path : '',
      anchor: typeof row.anchor === 'string' ? row.anchor : undefined,
      source_state: row.source_state && typeof row.source_state === 'object' ? row.source_state as Association['source_state'] : undefined,
    }];
  });
}

function asMessages(value: unknown): ContextMessage[] {
  if (!value || typeof value !== 'object') return [];
  const rows = (value as Record<string, unknown>).messages;
  return Array.isArray(rows) ? rows.filter((item): item is ContextMessage => !!item && typeof item === 'object') : [];
}

function roleLabel(message: ContextMessage): string {
  const role = String(message.role ?? '未知');
  if (role === 'user') return '输入';
  if (role === 'assistant') return '竹鸟';
  if (role === 'tool') return `工具回执${message.name ? ` · ${message.name}` : ''}`;
  if (role === 'system') return '上下文说明';
  return role;
}

function Content({ message, associations, onSelect }: {
  message: ContextMessage; associations: Association[]; onSelect: (item: Association) => void;
}) {
  const text = visibleText(message);
  return <div className="context-links-message-text">{highlightAssociationText(text, associations, onSelect)}
    {message.archive_ref && <span className="context-links-archive">原文已归档：{message.archive_ref}</span>}
  </div>;
}

async function downloadSource(id: string, acceptChanged: boolean): Promise<void> {
  const auth = token();
  const query = acceptChanged ? '?accept_changed=true' : '';
  const response = await fetch(`/api/zb/work-scene/context-associations/${encodeURIComponent(id)}/source/download${query}`, {
    headers: auth ? { 'x-zb-token': auth } : {},
  });
  if (!response.ok) {
    let detail = `HTTP ${response.status}`;
    try {
      const payload = await response.json() as Record<string, unknown>;
      if (typeof payload.detail === 'string') detail = payload.detail;
    } catch { /* 保留状态码即可。 */ }
    throw new Error(detail);
  }
  const blob = await response.blob();
  const href = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = href;
  link.download = downloadFilename(response.headers.get('Content-Disposition'));
  document.body.append(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(href), 60_000);
}

/** Content-Disposition is untrusted input; keep only a safe local basename. */
export function downloadFilename(header: string | null): string {
  const safe = (raw: string) => {
    const name = raw.replace(/[\\/<>:"|?*\u0000-\u001f\u007f]/g, '_').replace(/[. ]+$/g, '').trim().slice(0, 180);
    return name && name !== '.' && name !== '..' ? name : 'association-source';
  };
  if (!header) return 'association-source';
  const encoded = header.match(/(?:^|;)\s*filename\*\s*=\s*(?:"([^"]*)"|([^;]+))/i);
  if (encoded) {
    let value = (encoded[1] ?? encoded[2] ?? '').trim();
    const firstQuote = value.indexOf("'");
    const secondQuote = firstQuote < 0 ? -1 : value.indexOf("'", firstQuote + 1);
    if (secondQuote >= 0) {
      const charset = value.slice(0, firstQuote).toLowerCase();
      value = value.slice(secondQuote + 1);
      if (charset === 'utf-8') {
        try { return safe(decodeURIComponent(value)); } catch { /* 非法编码时尝试普通 filename。 */ }
      }
    }
  }
  const plain = header.match(/(?:^|;)\s*filename\s*=\s*(?:"((?:\\.|[^"])*)"|([^;]+))/i);
  if (!plain) return 'association-source';
  const value = (plain[1] ?? plain[2] ?? '').trim().replace(/\\([\\"])/g, '$1');
  return safe(value);
}

export default function ContextLinks({ mode = 'context' }: { mode?: 'context' | 'index' }) {
  const [messages, setMessages] = useState<ContextMessage[]>([]);
  const [associations, setAssociations] = useState<Association[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [selected, setSelected] = useState<Association | null>(null);
  const [source, setSource] = useState<SourceResult | null>(null);
  const [sourceLoading, setSourceLoading] = useState(false);
  const [sourceError, setSourceError] = useState('');
  const [sourceChangedPending, setSourceChangedPending] = useState(false);
  const [sourceChangedAccepted, setSourceChangedAccepted] = useState(false);
  const [downloadError, setDownloadError] = useState('');
  const [busyDownload, setBusyDownload] = useState(false);

  const refresh = async () => {
    setLoading(true);
    setError('');
    try {
      const dictionary = await api.get<unknown>('/work-scene/context-associations');
      if (mode === 'index') setMessages([]);
      else setMessages(asMessages(await api.get<Record<string, unknown>>('/work-scene/context')));
      setAssociations(asAssociations(dictionary));
    } catch (e) {
      setError(errText(e));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { void refresh(); }, [mode]);
  useEffect(() => {
    if (!selected) return;
    const close = (event: KeyboardEvent) => { if (event.key === 'Escape') setSelected(null); };
    window.addEventListener('keydown', close);
    return () => window.removeEventListener('keydown', close);
  }, [selected]);

  const matchCount = useMemo(() => messages.reduce((count, message) => count + findAssociationOccurrences(visibleText(message), associations).length, 0), [messages, associations]);
  const openAssociation = (item: Association) => {
    setSelected(item);
    setSource(null);
    setSourceError('');
    setSourceChangedPending(false);
    setSourceChangedAccepted(false);
    setDownloadError('');
  };
  const openSource = async (acceptChanged = false) => {
    if (!selected) return;
    setSourceLoading(true);
    setSource(null);
    setSourceError('');
    if (!acceptChanged) setSourceChangedPending(false);
    try {
      const auth = token();
      const query = acceptChanged ? '?accept_changed=true' : '';
      const response = await fetch(`/api/zb/work-scene/context-associations/${encodeURIComponent(selected.id)}/source${query}`, {
        headers: auth ? { 'x-zb-token': auth } : {},
      });
      let payload: unknown = null;
      try { payload = await response.json(); } catch { /* 使用状态码给出简短失败状态。 */ }
      const result = payload && typeof payload === 'object' ? payload as SourceResult & { detail?: unknown } : {};
      const changed = result.changed === true || result.source_changed === true;
      if (response.status === 409 || (changed && !acceptChanged)) {
        setSourceChangedPending(true);
        setSourceError(typeof result.detail === 'string' ? result.detail : '来源文件相较于词条记录已变化。原文尚未打开。');
        return;
      }
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : `HTTP ${response.status}`);
      setSource(result);
      setSourceChangedAccepted(acceptChanged);
    } catch (e) {
      setSourceError(errText(e));
    } finally {
      setSourceLoading(false);
    }
  };

  return <section className="context-links-page">
    <header className="context-links-intro">
      <div><p className="eyebrow">竹鸟的词条联想 · 只读抄本</p>
        <h2>{mode === 'index' ? '联想词索引' : '上下文联想'}</h2>
        <p>{mode === 'index'
          ? '查看竹鸟维护的术语解释、文件入口和记忆检索索引。记忆索引只提供 recall_memory 线索，不代表已自动读取记忆；点击条目查看解释，来源正文需再主动打开。'
          : '查看持久化的共享对话上下文。临时提示和未写入共享记录的运行时材料不会出现在这里；点击高亮词才查看解释，来源正文仅在再次点击后读取。'}</p>
      </div>
      <Btn onClick={() => void refresh()} disabled={loading}>刷新</Btn>
    </header>

    <div className="context-links-summary" aria-live="polite">
      {mode !== 'index' && <Tag>{messages.length} 条上下文记录</Tag>}
      <Tag>{associations.length} 个词条</Tag>
      {mode !== 'index' && <Tag tone="leaf">{matchCount} 处可点联想</Tag>}
      {mode !== 'index' && <a className="text-sm" href="#settings?section=runtime">管理或清空上下文 →</a>}
    </div>

    {!loading && !error && <section className="context-links-index" aria-label="联想词索引">
      <header><h3>联想词索引</h3><span>{associations.length} 条</span></header>
      {associations.length === 0 ? <p className="context-links-state">索引暂时为空。竹鸟可通过 association_words 工具建立术语卡或记忆索引。</p>
        : <div className="context-links-index-grid">{associations.map(item => <button type="button" className="context-links-index-card" key={item.id}
          onClick={() => openAssociation(item)}>
          <span className="context-links-index-kind">{item.kind === 'memory_index' ? '记忆检索索引' : item.kind === 'source_link' ? '原文入口' : '术语解释'}</span>
          <strong>{item.term}</strong>
          <span className="context-links-index-explanation">{item.explanation || '没有填写解释。'}</span>
          {item.aliases.length > 0 && <span className="context-links-index-aliases">别名：{item.aliases.join('、')}</span>}
        </button>)}</div>}
    </section>}
    {mode === 'index' && loading && <Loading what="联想词索引" />}
    {mode === 'index' && error && <div className="context-links-state" role="alert"><p>读取失败：{error}</p><Btn onClick={() => void refresh()}>重试</Btn></div>}

    {mode !== 'index' && (loading ? <Loading what="共享上下文与联想词" /> : error ? <div className="context-links-state" role="alert">
      <p>读取失败：{error}</p><Btn onClick={() => void refresh()}>重试</Btn>
    </div> : messages.length === 0 ? <div className="context-links-state"><h3>共享上下文为空</h3><p>之后持久化到共享上下文的对话会显示在这里。</p></div> : <div className="context-links-transcript">
      {messages.map((message, index) => <article className={`context-links-message role-${String(message.role ?? 'unknown')}`} key={`${index}:${message.tool_call_id ?? ''}`}>
        <header><strong>{roleLabel(message)}</strong>{message.tool_call_id && <code>{message.tool_call_id}</code>}</header>
        <Content message={message} associations={associations} onSelect={openAssociation} />
      </article>)}
    </div>)}

    {selected && <div className="context-links-backdrop" role="presentation" onMouseDown={event => {
      if (event.target === event.currentTarget) setSelected(null);
    }}>
      <section className="context-links-dialog" role="dialog" aria-modal="true" aria-labelledby="context-links-dialog-title">
        <header className="context-links-dialog-head">
          <div><span className="eyebrow">{selected.kind === 'memory_index' ? '记忆检索索引' : '联想词条'} · revision {selected.revision}</span><h3 id="context-links-dialog-title">{selected.term}</h3></div>
          <button type="button" className="context-links-close" aria-label="关闭" onClick={() => setSelected(null)}>×</button>
        </header>
        {selected.aliases.length > 0 && <p className="context-links-aliases">别名：{selected.aliases.join('、')}</p>}
        <p className="context-links-explanation">{selected.explanation || '没有填写解释。'}</p>
        {selected.kind === 'memory_index' && selected.recall_query && <p className="context-links-source-status">记忆检索线索：{selected.recall_query}（是否调用 recall_memory 由竹鸟决定）</p>}
        {selected.source_state?.changed === true && <p className="context-links-changed" role="status">来源文件与词条记录的版本不同；点击“查看原文”只会检查差异，不会自动打开新版本。</p>}
        <dl className="context-links-source-meta"><dt>原始文件</dt><dd>{selected.source_path || '词条未关联来源文件'}</dd>
          {selected.anchor && <><dt>位置锚点</dt><dd>{selected.anchor}</dd></>}</dl>
        <div className="context-links-dialog-actions">
          <Btn kind="primary" onClick={() => void openSource()} disabled={!selected.source_path || sourceLoading}>查看原文</Btn>
          <Btn onClick={() => setSelected(null)}>关闭</Btn>
        </div>
        {sourceLoading && <Loading what="原文" />}
        {sourceError && <p className="context-links-source-error" role="alert">{sourceChangedPending ? '检测到来源版本变化：' : '来源读取失败：'}{sourceError}</p>}
        {sourceChangedPending && <div className="context-links-version-actions">
          <p>旧锚点不再被当作当前文件内容。若要继续，请明确选择打开当前版本；这一步会读取当前文件。</p>
          <Btn kind="primary" disabled={sourceLoading} onClick={() => void openSource(true)}>打开当前版本</Btn>
        </div>}
        {source && <div className="context-links-source-result">
          {(source.changed === true || source.source_changed === true || sourceChangedAccepted) && <p className="context-links-changed" role="status">已明确打开当前文件版本；它不同于词条最初记录的来源版本。</p>}
          {source.status && <p className="context-links-source-status">{source.status}</p>}
          {typeof source.text === 'string' ? <pre className="context-links-source-text">{source.text}</pre> : <p>该文件不适合在页面内预览，可下载后在本机查看。</p>}
          {selected.source_path && <div className="context-links-download">
            <Btn disabled={busyDownload} onClick={async () => {
              setBusyDownload(true); setDownloadError('');
              try { await downloadSource(selected.id, sourceChangedAccepted); } catch (e) { setDownloadError(errText(e)); }
              finally { setBusyDownload(false); }
            }}>{busyDownload ? '准备下载…' : '下载原文件'}</Btn>
            {downloadError && <span role="alert">下载失败：{downloadError}</span>}
          </div>}
        </div>}
      </section>
    </div>}
  </section>;
}
