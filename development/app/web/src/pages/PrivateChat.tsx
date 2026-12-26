/** 私密对话：QQ 式的一段双向聊天，主窗与小窗共用同一份后端历史。 */
import { Fragment, useEffect, useLayoutEffect, useRef, useState, type ClipboardEvent, type DragEvent, type KeyboardEvent } from 'react';
import { api, errText, token } from '../lib/api';
import { bytes, ts } from '../lib/format';
import { Tag, useToast } from '../components/ui';
import { 在软件里, 桌面 } from '../lib/desktop';
import './PrivateChat.css';

type Row = Record<string, any>;
export type AttKind = 'image' | 'audio' | 'video' | 'file';
export type Attachment = { id: string; name: string; kind: AttKind; mime: string; size: number; url: string };
export type Msg = {
  id: string;
  role: 'user' | 'assistant' | 'system';
  text: string;
  created_ms: number;
  status: string;
  /** 后端给的发送/处理错误原文；有就照原样给人看。 */
  error: string;
  attachments: Attachment[];
};
export type SendPayload = { request_id: string; text: string; attachment_ids: string[] };

/** 每轮读完后 2 秒再排下一轮；上一轮没回来不叠请求。 */
export const POLL_MS = 2000;
/** 只保留服务端最近这些条，再附加少量尚未被读取确认的本地记录。 */
export const MAX_MESSAGES = 100;
/** 附件只认这条同源路径，编号必须和后端一致：32 位小写十六进制。 */
export const ATTACH_PATH = '/api/zb/private-chat/attachments/';
const ATTACH_ID = /^[0-9a-f]{32}$/;

/** 只认 32hex；`.`、`..`、斜杠、编码串都进不来，拼不出越级路径。 */
export function safeAttachmentId(raw: unknown): string {
  const id = typeof raw === 'string' ? raw.trim() : '';
  return ATTACH_ID.test(id) ? id : '';
}

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

/** request_id 单独按 UUID 校，不和附件编号共用一套规则。 */
export function isUuid(raw: unknown): boolean {
  return typeof raw === 'string' && UUID_RE.test(raw.trim());
}

/**
 * 同源地址固定由合法附件 id 拼出来；后端给的 url 不直接拿来渲染。
 * 浏览器普通模式没有注入式请求头，只能按后端允许的读接口 query token 带上口令；
 * 桌面软件由主进程按窗口/同源注入 x-zb-token，这里传空串，不把口令写进 DOM。
 */
export function attachmentHref(raw: { id?: unknown } | null | undefined, readToken = ''): string {
  const id = safeAttachmentId(raw?.id);
  if (!id) return '';
  const t = typeof readToken === 'string' ? readToken.trim() : '';
  return ATTACH_PATH + id + (t ? '?token=' + encodeURIComponent(t) : '');
}

export function asAttachment(raw: unknown): Attachment | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const r = raw as Row;
  const id = safeAttachmentId(r['id']);
  if (!id) return null;
  const kind = r['kind'] === 'image' || r['kind'] === 'audio' || r['kind'] === 'video' ? r['kind'] : 'file';
  return {
    id,
    name: typeof r['name'] === 'string' && r['name'].trim() ? r['name'] : '附件',
    kind,
    mime: typeof r['mime'] === 'string' ? r['mime'] : '',
    size: typeof r['size'] === 'number' && Number.isFinite(r['size']) && r['size'] >= 0 ? r['size'] : 0,
    url: typeof r['url'] === 'string' ? r['url'] : '',
  };
}

export function asMessage(raw: unknown, index = 0): Msg | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const r = raw as Row;
  const role = r['role'] === 'user' || r['role'] === 'assistant' ? r['role'] : 'system';
  const list = Array.isArray(r['attachments']) ? r['attachments'] : [];
  return {
    id: typeof r['id'] === 'string' ? r['id'] : 'm' + index,
    role,
    text: typeof r['text'] === 'string' ? r['text'] : '',
    created_ms: typeof r['created_ms'] === 'number' && Number.isFinite(r['created_ms']) ? r['created_ms'] : 0,
    status: typeof r['status'] === 'string' ? r['status'] : '',
    error: typeof r['error'] === 'string' ? r['error'] : '',
    attachments: list.map((a) => asAttachment(a)).filter((a): a is Attachment => a !== null),
  };
}

/** 读接口没确认 ok 就当读取失败，不能把「读不到」画成「没有消息」。 */
export function readMessages(data: unknown): Msg[] {
  const box = data && typeof data === 'object' && !Array.isArray(data) ? (data as Row) : null;
  if (!box || box['ok'] !== true) {
    throw new Error(String(box?.['detail'] || box?.['error'] || box?.['错误'] || '这次读取没有得到确认'));
  }
  const list = box['messages'];
  if (!Array.isArray(list)) throw new Error('这次读取没拿到消息列表，不能当成空对话');
  return list.map((m, i) => asMessage(m, i)).filter((m): m is Msg => m !== null);
}

/** 服务端列表是唯一的正文来源；只附加还没被任何一次读取确认过的本地发送记录。 */
export function mergeMessages(server: Msg[], optimistic: Msg[]): Msg[] {
  const ids = new Set(server.map((m) => m.id));
  const extra = optimistic.filter((m) => m.id && !ids.has(m.id));
  return [...server, ...extra].slice(-MAX_MESSAGES);
}

export function unreadDelta(prev: Msg[], next: Msg[], ignore: Set<string> = new Set()): number {
  const seen = new Set(prev.map((m) => m.id).filter(Boolean));
  return next.reduce((n, m) => n + (m.id && (seen.has(m.id) || ignore.has(m.id)) ? 0 : 1), 0);
}

const SENT = ['sent', 'sent_out', 'submitted', 'accepted'];
const BUSY = ['processing', 'pending', 'running', 'queued', 'thinking', 'generating'];
const DONE = ['done', 'processed', 'replied', 'complete', 'completed', 'ok', 'success', 'succeeded'];
const BAD = ['failed', 'error', 'rejected', 'timeout'];

/** 后端明确给过的词要直接说清楚；真没见过的才「未知」，不拿「已送达」替后端猜。 */
export function statusLabel(raw: unknown): string {
  const s = typeof raw === 'string' ? raw.trim().toLowerCase() : '';
  if (s === 'confirmed') return '已确认';
  if (s === 'seen') return '已读';
  if (s === 'silent') return '本轮未回复';
  if (s === 'send_failed') return '发送失败';
  if (!s) return '未知';
  if (SENT.includes(s)) return '送出';
  if (BUSY.includes(s)) return '处理中';
  if (DONE.includes(s)) return '已处理';
  if (BAD.includes(s)) return '失败';
  return '未知';
}

export function statusTone(raw: unknown): 'ok' | 'bad' | 'warn' | 'plain' {
  const label = statusLabel(raw);
  if (label === '已确认' || label === '已处理') return 'ok';
  if (label === '失败' || label === '发送失败') return 'bad';
  if (label === '处理中' || label === '本轮未回复') return 'warn';
  return 'plain';
}

/** Enter 才发；Shift+Enter 换行；中文输入法组字中的 Enter 只是选词。 */
export function shouldSendOnKey(key: string, shiftKey: boolean, isComposing: boolean, keyCode: number): boolean {
  return key === 'Enter' && !shiftKey && !isComposing && keyCode !== 229;
}

export function newRequestId(): string {
  const c = typeof crypto === 'undefined' ? undefined : crypto;
  if (c && typeof c.randomUUID === 'function') return c.randomUUID();
  const b = new Uint8Array(16);
  if (c && typeof c.getRandomValues === 'function') c.getRandomValues(b);
  else for (let i = 0; i < b.length; i++) b[i] = Math.floor(Math.random() * 256);
  b[6] = (b[6] & 0x0f) | 0x40;
  b[8] = (b[8] & 0x3f) | 0x80;
  const h = Array.from(b, (x) => x.toString(16).padStart(2, '0')).join('');
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
}

/** 失败重试沿用旧 request_id，但只限同一段文字和同一批附件；改过内容就是新请求。 */
export function planSend(prior: SendPayload | null, text: string, attachmentIds: string[]): SendPayload {
  const same = !!prior
    && isUuid(prior.request_id)
    && prior.text === text
    && prior.attachment_ids.length === attachmentIds.length
    && prior.attachment_ids.every((id, i) => id === attachmentIds[i]);
  const request_id = same ? prior!.request_id : newRequestId();
  return { request_id, text, attachment_ids: [...attachmentIds] };
}

export function recordingHint(e: unknown): string {
  const name = String((e as { name?: string } | null)?.name || '');
  if (name === 'NotAllowedError' || name === 'SecurityError') return '麦克风没授权：在系统或浏览器的麦克风权限里允许竹鸟，再试一次。';
  if (name === 'NotFoundError' || name === 'OverconstrainedError') return '没找到可用的麦克风设备。';
  if (name === 'NotReadableError') return '麦克风被别的程序占用了，关掉占用的程序再试。';
  return '录音没开始：' + errText(e);
}

export function recordingName(mime: string, at = Date.now()): string {
  const d = new Date(at);
  const p = (v: number) => String(v).padStart(2, '0');
  const ext = /mp4/.test(mime) ? 'm4a' : /ogg/.test(mime) ? 'ogg' : 'webm';
  return `录音-${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}-${p(d.getHours())}${p(d.getMinutes())}${p(d.getSeconds())}.${ext}`;
}

type Upload = { key: string; name: string; file: File; status: 'queued' | 'uploading' | 'error' | 'canceled'; error?: string };
type Outbox = { text: string; attachments: Attachment[] };
type Rec = { blob: Blob; url: string; name: string; seconds: number };

function uploadKey(): string {
  return Date.now().toString(36) + '-' + Math.random().toString(36).slice(2);
}

function uploadLabel(u: Upload): string {
  if (u.status === 'queued') return '排队中';
  if (u.status === 'uploading') return '上传中…';
  if (u.status === 'error') return '上传失败';
  return '已取消';
}

const RECORDER_MIME = new Set(['audio/webm', 'audio/ogg', 'audio/mp4']);

/** 只把三种录音基础类型交给后端显式认领；带 codecs 的 blob.type 先取分号前并小写。 */
export function recorderType(blobType: unknown): string {
  const base = typeof blobType === 'string' ? blobType.split(';')[0].trim().toLowerCase() : '';
  return RECORDER_MIME.has(base) ? base : '';
}

/** 上传地址：文件名必带；只有录音类型多一个 content_type 查询参数，其余保持原样。 */
export function uploadUrl(name: string, blobType: unknown): string {
  const ct = recorderType(blobType);
  return '/private-chat/attachments?name=' + encodeURIComponent(name) + (ct ? '&content_type=' + encodeURIComponent(ct) : '');
}

async function uploadBlob(blob: Blob, name: string, signal?: AbortSignal): Promise<Attachment> {
  const res = await api.request<Row>(uploadUrl(name, blob.type), {
    method: 'POST',
    body: blob,
    headers: { 'Content-Type': 'application/octet-stream' },
    signal,
  });
  if (!res || res['ok'] !== true) throw new Error(String(res?.['detail'] || res?.['错误'] || '这次上传没有得到确认'));
  const att = asAttachment(res['attachment']);
  if (!att) throw new Error('上传回来的附件信息不完整');
  return att;
}

function AttachmentView({ a }: { a: Attachment }) {
  const lightbox = useRef<HTMLDialogElement>(null);
  const href = attachmentHref(a, typeof window === 'undefined' ? '' : token());
  if (!href) return <p className="pc-file">附件「{a.name}」的编号不合法，不能显示。</p>;
  if (a.kind === 'image') {
    return (
      <figure className="pc-att">
        <button
          type="button"
          className="pc-img-btn"
          aria-label={`预览图片 ${a.name}`}
          onClick={() => {
            const d = lightbox.current;
            if (d && !d.open) d.showModal();
          }}
        >
          <img className="pc-img" src={href} alt={a.name} loading="lazy" />
        </button>
        <dialog
          ref={lightbox}
          className="pc-lightbox"
          aria-label={`图片 ${a.name}`}
          onClick={(e) => { if (e.target === e.currentTarget) e.currentTarget.close(); }}
        >
          <img className="pc-lightbox-img" src={href} alt={a.name} />
          <div className="pc-lightbox-bar">
            <a href={href} download={a.name}>下载原图</a>
            <button type="button" onClick={() => lightbox.current?.close()}>关闭</button>
          </div>
        </dialog>
        <figcaption className="pc-att-cap">{a.name} · {bytes(a.size)} · 点图预览</figcaption>
      </figure>
    );
  }
  if (a.kind === 'audio') {
    return <div className="pc-att"><audio className="pc-audio" controls preload="metadata" src={href} aria-label={`语音 ${a.name}`} /></div>;
  }
  if (a.kind === 'video') {
    return <div className="pc-att"><video className="pc-video" controls preload="metadata" playsInline src={href} aria-label={`视频 ${a.name}`} /></div>;
  }
  return (
    <a className="pc-file" href={href} download={a.name}>
      <span className="pc-file-name">{a.name}</span>
      <span className="pc-mute">{bytes(a.size)} · 下载</span>
    </a>
  );
}

function dayLabel(ms: number) {
  const day = new Date(ms);
  if (!ms || !Number.isFinite(day.getTime())) return '';
  const today = new Date();
  const prefix = day.toDateString() === today.toDateString() ? '今天 · ' :
    day.getFullYear() === today.getFullYear() ? '' : day.getFullYear() + ' 年 ';
  return prefix + (day.getMonth() + 1) + ' 月 ' + day.getDate() + ' 日';
}

function Bubble({ m }: { m: Msg }) {
  if (m.role === 'system') {
    return (
      <article className="pc-msg is-system">
        <p className="pc-system">{m.text || '（系统消息）'}</p>
        {m.error ? <p className="pc-msg-err">{m.error}</p> : null}
        {m.created_ms ? <span className="pc-meta">{ts(m.created_ms)}</span> : null}
      </article>
    );
  }
  const tone = statusTone(m.status);
  return (
    <article className={`pc-msg is-${m.role}`}>
      <div className="pc-meta">
        <strong>{m.role === 'user' ? '我' : '竹鸟'}</strong>
        {dayLabel(m.created_ms) && (
          <time title={ts(m.created_ms)} dateTime={new Date(m.created_ms).toISOString()}>{ts(m.created_ms, false)}</time>
        )}
        <span className={`pc-status is-${tone}`} title={m.status ? '这条消息的处理状态' : '还没有处理状态'}>{statusLabel(m.status)}</span>
      </div>
      <div className="pc-bubble">
        {m.attachments.length > 0 && (
          <div className="pc-atts">{m.attachments.map((a) => <AttachmentView key={a.id} a={a} />)}</div>
        )}
        {m.text ? <p className="pc-text">{m.text}</p> : null}
        {m.error ? <p className="pc-msg-err">{m.error}</p> : null}
      </div>
    </article>
  );
}

function PendingBubble({ o }: { o: Outbox }) {
  return (
    <article className="pc-msg is-user is-pending">
      <div className="pc-meta"><strong>我</strong><span className="pc-status is-warn">发送中</span></div>
      <div className="pc-bubble">
        {o.attachments.length > 0 && (
          <div className="pc-atts">
            {o.attachments.map((a) => (
              <div className="pc-att" key={a.id}>
                <span className="pc-file-name">{a.name}</span>
                <span className="pc-mute"> · 待发</span>
              </div>
            ))}
          </div>
        )}
        {o.text ? <p className="pc-text">{o.text}</p> : null}
      </div>
    </article>
  );
}

export default function PrivateChat({ compact = false, active = true }: { compact?: boolean; active?: boolean } = {}) {
  const toast = useToast();
  const [messages, setMessages] = useState<Msg[]>([]);
  const [optimistic, setOptimistic] = useState<Msg[]>([]);
  const [loading, setLoading] = useState(true);
  const [pollErr, setPollErr] = useState('');
  const [draft, setDraft] = useState('');
  const [attachments, setAttachments] = useState<Attachment[]>([]);
  const [uploads, setUploads] = useState<Upload[]>([]);
  const [sending, setSending] = useState(false);
  const [outbox, setOutbox] = useState<Outbox | null>(null);
  const [sendErr, setSendErr] = useState('');
  const [unread, setUnread] = useState(0);
  const [rec, setRec] = useState<Rec | null>(null);
  const [recording, setRecording] = useState(false);
  const [recErr, setRecErr] = useState('');
  const [dragging, setDragging] = useState(false);
  const [scrollTick, setScrollTick] = useState(0);

  const chatRef = useRef<HTMLElement>(null);
  const threadRef = useRef<HTMLDivElement>(null);
  const taRef = useRef<HTMLTextAreaElement>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const aliveRef = useRef(true);
  const activeRef = useRef(active);
  const permissionEpoch = useRef(0);
  const pullRef = useRef<Promise<void> | null>(null);
  const nearRef = useRef(true);
  const serverRef = useRef<Msg[]>([]);
  const optimisticRef = useRef<Msg[]>([]);
  /** 每成功发出一条就加一；读请求回来时若变过，说明它比 POST 旧，整轮丢弃。 */
  const sendEpochRef = useRef(0);
  const sendingRef = useRef(false);
  const startingRef = useRef(false);
  const pendingRef = useRef<SendPayload | null>(null);
  const uploadsRef = useRef<Upload[]>([]);
  const chainRef = useRef<Promise<void>>(Promise.resolve());
  const ctrlRef = useRef(new Map<string, AbortController>());
  const streamRef = useRef<MediaStream | null>(null);
  const recorderRef = useRef<MediaRecorder | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const recUrlRef = useRef('');
  const recAttRef = useRef<Attachment | null>(null);
  const recStartRef = useRef(0);

  function stopTracks() {
    const s = streamRef.current;
    streamRef.current = null;
    s?.getTracks().forEach((t) => t.stop());
  }

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      // 卸载也要把麦克风轨道、录音器和在途上传一起收掉。
      aliveRef.current = false;
      ctrlRef.current.forEach((c) => c.abort());
      ctrlRef.current.clear();
      const r = recorderRef.current;
      recorderRef.current = null;
      if (r && r.state !== 'inactive') {
        try { r.stop(); } catch { /* 卸载时已经停了 */ }
      }
      stopTracks();
      if (recUrlRef.current) {
        URL.revokeObjectURL(recUrlRef.current);
        recUrlRef.current = '';
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 隐藏不是卸载：只暂停读取和媒体，留住待发内容、在途写请求和录音预览。
  useLayoutEffect(() => {
    activeRef.current = active;
    if (active) return;
    permissionEpoch.current++;
    chatRef.current?.querySelectorAll<HTMLMediaElement>('audio,video').forEach(media => media.pause());
    if (recorderRef.current) {
      stopRecording();
      stopTracks();
    }
    setDragging(false);
  }, [active]);

  useEffect(() => {
    if (!active || !nearRef.current || scrollTick === 0) return;
    const el = threadRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [scrollTick, active]);

  // 轮询：这一拍彻底结束后才排下一拍；卸载后旧响应不改状态。
  useEffect(() => {
    if (!active) return;
    let cancelled = false;
    let timer: number | undefined;
    const pull = async () => {
      const epoch = sendEpochRef.current;
      try {
        // 快速返回时先等上次读取收尾；那次回执不会用于本次渲染。
        if (pullRef.current) await pullRef.current;
        if (cancelled) return;
        const request = api.get<Row>('/private-chat');
        pullRef.current = request.then(() => {}, () => {});
        const data = await request;
        if (cancelled) return;
        // 这轮读是 POST 之前发的；晚回来也不能盖掉刚发出的本地记录。
        if (epoch !== sendEpochRef.current) return;
        const next = readMessages(data);
        const prev = serverRef.current;
        const confirmed = new Set(optimisticRef.current.map((m) => m.id));
        const still = optimisticRef.current.filter((m) => !next.some((n) => n.id === m.id));
        serverRef.current = next;
        setMessages(next);
        optimisticRef.current = still;
        setOptimistic(still);
        setLoading(false);
        setPollErr('');
        if (prev.length === 0) {
          if (next.length || still.length) setScrollTick((t) => t + 1);
        } else {
          const delta = unreadDelta(prev, next, confirmed);
          if (delta > 0) {
            if (nearRef.current) setScrollTick((t) => t + 1);
            else setUnread((u) => u + delta);
          }
        }
      } catch (e) {
        if (!cancelled) {
          setPollErr(errText(e));
          setLoading(false);
        }
      } finally {
        if (!cancelled) timer = window.setTimeout(() => void pull(), POLL_MS);
      }
    };
    void pull();
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [active]);

  function onScroll() {
    const el = threadRef.current;
    if (!active || !el) return;
    const near = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
    nearRef.current = near;
    if (near && unread) setUnread(0);
  }

  function jumpToLatest() {
    nearRef.current = true;
    setUnread(0);
    setScrollTick((t) => t + 1);
    threadRef.current?.focus();
  }

  function writeUploads(next: Upload[]) {
    uploadsRef.current = next;
    setUploads(next);
  }

  function patchUpload(key: string, patch: Partial<Upload>) {
    writeUploads(uploadsRef.current.map((u) => (u.key === key ? { ...u, ...patch } : u)));
  }

  async function runUpload(row: Upload, force = false) {
    if (!aliveRef.current) return;
    const cur = uploadsRef.current.find((u) => u.key === row.key);
    if (!cur || (!force && cur.status !== 'queued')) return;
    patchUpload(row.key, { status: 'uploading', error: undefined });
    const ctrl = new AbortController();
    ctrlRef.current.set(row.key, ctrl);
    try {
      const att = await uploadBlob(row.file, row.name, ctrl.signal);
      if (!aliveRef.current) return;
      const still = uploadsRef.current.find((u) => u.key === row.key);
      // 拿回结果时如果已经被取消/删除，或状态已不是上传中，就不能把附件复活。
      if (ctrl.signal.aborted || !still || still.status !== 'uploading') return;
      setAttachments((prev) => [...prev, att]);
      writeUploads(uploadsRef.current.filter((u) => u.key !== row.key));
    } catch (e) {
      if (!aliveRef.current) return;
      if (ctrl.signal.aborted) patchUpload(row.key, { status: 'canceled', error: '已取消上传' });
      else patchUpload(row.key, { status: 'error', error: errText(e) });
    } finally {
      ctrlRef.current.delete(row.key);
    }
  }

  function addFiles(files: File[]) {
    if (sendingRef.current) return; // 发出到回执期间不再改动待发附件
    const rows: Upload[] = files
      .filter((f) => f && typeof f.name === 'string')
      .map((f) => ({ key: uploadKey(), name: f.name || '未命名附件', file: f, status: 'queued' }));
    if (!rows.length) return;
    writeUploads([...uploadsRef.current, ...rows]);
    for (const row of rows) chainRef.current = chainRef.current.then(() => runUpload(row));
  }

  function cancelUpload(key: string) {
    if (sendingRef.current) return;
    ctrlRef.current.get(key)?.abort();
    writeUploads(uploadsRef.current.map((u) => (
      u.key === key && (u.status === 'queued' || u.status === 'uploading')
        ? { ...u, status: 'canceled', error: '已取消上传' }
        : u
    )));
  }

  function retryUpload(u: Upload) {
    if (sendingRef.current) return;
    patchUpload(u.key, { status: 'queued', error: undefined });
    chainRef.current = chainRef.current.then(() => runUpload({ ...u, status: 'queued' }, true));
  }

  function removeUpload(key: string) {
    if (sendingRef.current) return;
    ctrlRef.current.get(key)?.abort();
    writeUploads(uploadsRef.current.filter((u) => u.key !== key));
  }

  function addOptimistic(m: Msg) {
    sendEpochRef.current += 1;
    // 旧读取里可能已有同一条；本地这条先顶掉，等下一轮读取再采纳服务端版本。
    const server = serverRef.current.filter((x) => x.id !== m.id);
    if (server.length !== serverRef.current.length) {
      serverRef.current = server;
      setMessages(server);
    }
    const next = [...optimisticRef.current.filter((x) => x.id !== m.id), m].slice(-MAX_MESSAGES);
    optimisticRef.current = next;
    setOptimistic(next);
  }

  function hasActiveUpload(): boolean {
    return uploadsRef.current.some((u) => u.status === 'queued' || u.status === 'uploading');
  }

  async function submit() {
    if (sendingRef.current) return; // 同步 ref 挡住双击，state 只负责显示
    const raw = draft;
    const text = raw.trim();
    const ids = attachments.map((a) => a.id);
    if (!text && !ids.length) {
      setSendErr('写点什么，或先加一个附件。');
      return;
    }
    if (hasActiveUpload()) {
      setSendErr('等附件传完再发。');
      return;
    }
    const payload = planSend(pendingRef.current, text, ids);
    pendingRef.current = payload;
    sendingRef.current = true;
    setSending(true);
    setSendErr('');
    const shown = { text, attachments };
    setOutbox(shown);
    setDraft('');
    setAttachments([]);
    try {
      const res = await api.post<Row>('/private-chat/messages', payload);
      if (!res || res['ok'] !== true) throw new Error(String(res?.['detail'] || res?.['错误'] || '服务没有确认这条消息'));
      pendingRef.current = null;
      if (!aliveRef.current) return;
      setOutbox(null);
      const fresh = res['message'] ? asMessage(res['message']) : null;
      if (fresh) addOptimistic(fresh);
      else sendEpochRef.current += 1;
      nearRef.current = true;
      setUnread(0);
      setScrollTick((t) => t + 1);
      if (activeRef.current) taRef.current?.focus();
    } catch (e) {
      if (!aliveRef.current) return;
      // 没拿到明确回执：草稿和附件原样放回，request_id 留着下次重试用。
      pendingRef.current = payload;
      setOutbox(null);
      setDraft(raw);
      setAttachments(shown.attachments);
      setSendErr('未确认发送结果：' + errText(e) + '。草稿和附件都还在；再点发送会沿用同一个请求号。');
      toast('私密对话未确认发送结果：' + errText(e), 'bad');
    } finally {
      sendingRef.current = false;
      if (aliveRef.current) setSending(false);
    }
  }

  async function startRecording() {
    setRecErr('');
    if (startingRef.current || sendingRef.current || recording || recorderRef.current) return; // 权限弹窗前就同步挡住第二下
    if (!aliveRef.current || !activeRef.current) return;
    const epoch = permissionEpoch.current;
    startingRef.current = true;
    try {
      if (typeof MediaRecorder === 'undefined' || !navigator.mediaDevices?.getUserMedia) {
        setRecErr('这个环境不支持录音；桌面软件里可以录。');
        return;
      }
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (!aliveRef.current || epoch !== permissionEpoch.current) {
        stream.getTracks().forEach((t) => t.stop());
        return;
      }
      streamRef.current = stream;
      chunksRef.current = [];
      const mr = new MediaRecorder(stream);
      recorderRef.current = mr;
      mr.ondataavailable = (ev) => {
        if (ev.data && ev.data.size) chunksRef.current.push(ev.data);
      };
      mr.onstop = () => {
        stopTracks();
        const blob = new Blob(chunksRef.current, { type: mr.mimeType || 'audio/webm' });
        chunksRef.current = [];
        recorderRef.current = null;
        if (!aliveRef.current) return;
        setRecording(false);
        recAttRef.current = null;
        if (!blob.size) {
          setRecErr('没录到声音，再试一次。');
          return;
        }
        if (recUrlRef.current) URL.revokeObjectURL(recUrlRef.current);
        recUrlRef.current = URL.createObjectURL(blob);
        setRec({
          blob,
          url: recUrlRef.current,
          name: recordingName(mr.mimeType || 'audio/webm'),
          seconds: Math.max(1, Math.round((Date.now() - recStartRef.current) / 1000)),
        });
      };
      recStartRef.current = Date.now();
      mr.start();
      setRecording(true);
    } catch (e) {
      if (!aliveRef.current || epoch !== permissionEpoch.current) return;
      recorderRef.current = null;
      stopTracks();
      setRecording(false);
      setRecErr(recordingHint(e));
    } finally {
      startingRef.current = false;
    }
  }

  function stopRecording() {
    const mr = recorderRef.current;
    if (mr && mr.state !== 'inactive') mr.stop();
    else {
      stopTracks();
      setRecording(false);
    }
  }

  function discardRecording() {
    if (recUrlRef.current) {
      URL.revokeObjectURL(recUrlRef.current);
      recUrlRef.current = '';
    }
    recAttRef.current = null;
    setRec(null);
    setRecErr('');
  }

  async function sendRecording() {
    if (!rec || sendingRef.current || startingRef.current) return;
    if (hasActiveUpload()) {
      setSendErr('等附件传完再发录音。');
      return;
    }
    const voice = rec;
    const raw = draft;
    const text = raw.trim();
    const attsNow = attachments;
    const voiceCtrl = new AbortController();
    ctrlRef.current.set('recording', voiceCtrl);
    sendingRef.current = true;
    setSending(true);
    setSendErr('');
    setRecErr('');
    setOutbox({ text, attachments: [...attsNow, { id: 'recording', name: voice.name, kind: 'audio', mime: voice.blob.type || 'audio/webm', size: voice.blob.size, url: voice.url }] });
    setDraft('');
    setAttachments([]);
    try {
      const att = recAttRef.current || await uploadBlob(voice.blob, voice.name, voiceCtrl.signal);
      if (!aliveRef.current) return;
      recAttRef.current = att;
      const payload = planSend(pendingRef.current, text, [...attsNow.map((a) => a.id), att.id]);
      pendingRef.current = payload;
      const res = await api.post<Row>('/private-chat/messages', payload);
      if (!res || res['ok'] !== true) throw new Error(String(res?.['detail'] || res?.['错误'] || '服务没有确认这条消息'));
      pendingRef.current = null;
      if (!aliveRef.current) return;
      setOutbox(null);
      discardRecording();
      const fresh = res['message'] ? asMessage(res['message']) : null;
      if (fresh) addOptimistic(fresh);
      else sendEpochRef.current += 1;
      nearRef.current = true;
      setUnread(0);
      setScrollTick((t) => t + 1);
    } catch (e) {
      if (!aliveRef.current) return;
      setOutbox(null);
      setDraft(raw);
      setAttachments(attsNow);
      setSendErr('未确认发送结果：' + errText(e) + '。录音还在，可以再点发送录音。');
    } finally {
      ctrlRef.current.delete('recording');
      sendingRef.current = false;
      if (aliveRef.current) setSending(false);
    }
  }

  async function openSmall() {
    const fn = 桌面?.打开私密对话;
    if (typeof fn !== 'function') {
      toast('当前桌面软件还没有私密对话小窗；更新软件后再试。', 'bad');
      return;
    }
    try {
      await fn();
    } catch (e) {
      toast('没能打开私密对话小窗：' + errText(e), 'bad');
    }
  }

  function onKeyDown(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (shouldSendOnKey(e.key, e.shiftKey, e.nativeEvent.isComposing, e.nativeEvent.keyCode)) {
      e.preventDefault();
      void submit();
    }
  }

  function onPaste(e: ClipboardEvent<HTMLTextAreaElement>) {
    const files = Array.from(e.clipboardData.files);
    if (!files.length) return;
    e.preventDefault();
    addFiles(files);
  }

  function onDragOver(e: DragEvent<HTMLElement>) {
    if (sendingRef.current) return;
    if (!e.dataTransfer.types.includes('Files')) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = 'copy';
    setDragging(true);
  }

  function onDragLeave(e: DragEvent<HTMLElement>) {
    const next = e.relatedTarget as Node | null;
    if (next && e.currentTarget.contains(next)) return;
    setDragging(false);
  }

  function onDrop(e: DragEvent<HTMLElement>) {
    e.preventDefault();
    setDragging(false);
    addFiles(Array.from(e.dataTransfer.files));
  }

  const activeUpload = uploads.some((u) => u.status === 'queued' || u.status === 'uploading');
  const canSend = !sending && !activeUpload && !!(draft.trim() || attachments.length);
  const retrySame = !!pendingRef.current
    && pendingRef.current.text === draft.trim()
    && pendingRef.current.attachment_ids.join('\n') === attachments.map((a) => a.id).join('\n');
  const shown = mergeMessages(messages, optimistic);
  const dates = shown.map(m => dayLabel(m.created_ms));
  const today = dayLabel(Date.now());
  const showSeparators = compact || dates.some(day => day && day !== today);

  return (
    <section
      ref={chatRef}
      className={'private-chat' + (compact ? ' is-compact' : '')}
      aria-label="私密对话"
      onDragOver={onDragOver}
      onDragLeave={onDragLeave}
      onDrop={onDrop}
    >
      {!compact && (
        <div className="pc-toolbar">
          <span className="pc-day">{today}</span>
          {在软件里 ? (
            <button
              type="button"
              className="pc-open"
              onClick={() => void openSmall()}
              title={桌面?.打开私密对话 ? '在桌面软件的小窗里继续这段对话' : '当前桌面软件还不能打开小窗；更新软件后再用'}
            >
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5H4v15h15v-8M10 14 21 3m-7 0h7v7" /></svg>
              {桌面?.打开私密对话 ? '打开小窗' : '打开小窗（需更新）'}
            </button>
          ) : (
            <span className="pc-note">小窗只在桌面软件里可开</span>
          )}
        </div>
      )}
      {compact && (
        <header className="pc-handle">
          <div><p className="specimen-label">翠竹手札 / 私密对话</p><h1 className="pc-title">私密对话</h1></div>
          <Tag tone="plain">小窗</Tag>
        </header>
      )}

      {pollErr && (
        <p className="pc-err" role="alert">
          最近一次读取失败：{pollErr}。
          {shown.length ? '下面是上次读到的记录，可能不是最新。' : '消息状态未知，不等于没有消息。'}
        </p>
      )}
      <div className="pc-thread-wrap">
        <div
          className="pc-thread"
          ref={threadRef}
          onScroll={onScroll}
          role="log"
          aria-label="私密对话记录"
          aria-live="polite"
          aria-relevant="additions"
          aria-busy={loading}
          tabIndex={0}
        >
          {loading && !shown.length && <p className="state-note">正在读取私密对话…</p>}
          {!loading && !pollErr && !shown.length && (
            <p className="state-note">还没有私密对话。可以从下面开始，也可以在小窗里继续。</p>
          )}
          {shown.map((m, i) => (
            <Fragment key={m.id || 'msg-' + i}>
              {showSeparators && dates[i] && dates[i] !== dates[i - 1] &&
                <div className="pc-day">{dates[i]}</div>}
              <Bubble m={m} />
            </Fragment>
          ))}
          {outbox && <PendingBubble o={outbox} />}
        </div>
        {unread > 0 && (
          <button type="button" className="pc-new" onClick={jumpToLatest}>
            ↓ 有 {unread} 条新消息
          </button>
        )}
        {dragging && <div className="pc-drop" aria-hidden="true">松手就加进待发附件</div>}
      </div>

      <div className="pc-composer">
        {uploads.length > 0 && (
          <div className="pc-uploads" aria-label="附件上传队列">
            {uploads.map((u) => (
              <div className={'pc-upload is-' + u.status} key={u.key}>
                <span className="pc-file-name">{u.name}</span>
                <span className="pc-mute">{uploadLabel(u)}</span>
                {u.error && <span className={u.status === 'error' ? 'pc-bad' : 'pc-mute'}>{u.error}</span>}
                {u.status === 'queued' || u.status === 'uploading' ? (
                  <button type="button" disabled={sending} onClick={() => cancelUpload(u.key)}>取消</button>
                ) : u.status === 'error' ? (
                  <>
                    <button type="button" disabled={sending} onClick={() => retryUpload(u)}>重试</button>
                    <button type="button" disabled={sending} onClick={() => removeUpload(u.key)}>移除</button>
                  </>
                ) : (
                  <button type="button" disabled={sending} onClick={() => removeUpload(u.key)}>移除</button>
                )}
              </div>
            ))}
          </div>
        )}
        {attachments.length > 0 && (
          <div className="pc-chips" aria-label="待发附件">
            {attachments.map((a) => (
              <span className="pc-chip" key={a.id}>
                <span className="pc-file-name">{a.name}</span>
                <span className="pc-mute">{bytes(a.size)}</span>
                <button type="button" aria-label={`移除附件 ${a.name}`} disabled={sending} onClick={() => setAttachments((prev) => prev.filter((x) => x.id !== a.id))}>×</button>
              </span>
            ))}
          </div>
        )}
        {recording && (
          <p className="pc-rec" role="status">
            <span className="pc-rec-dot" aria-hidden="true" />录音中…结束录音后可预览，不会自动上传或发送。
          </p>
        )}
        {rec && !recording && (
          <div className="pc-rec">
            <audio className="pc-audio" controls src={rec.url} aria-label="刚录的语音预览" />
            <span className="pc-mute">{rec.name} · {rec.seconds} 秒</span>
            <button type="button" disabled={sending} onClick={() => void sendRecording()}>发送录音</button>
            <button type="button" disabled={sending} onClick={discardRecording}>丢弃</button>
          </div>
        )}
        {recErr && <p className="pc-err" role="alert">{recErr}</p>}

        <textarea
          ref={taRef}
          className="pc-input"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={onKeyDown}
          onPaste={onPaste}
          placeholder="写点什么… Enter 发送，Shift+Enter 换行"
          aria-label="私密对话输入"
          rows={2}
          disabled={sending}
        />
        <div className="pc-actions">
          <input
            ref={fileRef}
            type="file"
            multiple
            hidden
            onChange={(e) => {
              const files = Array.from(e.target.files || []);
              e.target.value = '';
              addFiles(files);
            }}
          />
          <button type="button" disabled={sending} onClick={() => fileRef.current?.click()}>
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 11 11 20A6 6 0 0 1 3 12L13 2a4 4 0 0 1 5 6L8 18a2 2 0 0 1-3-3l9-9" /></svg>
            附件
          </button>
          <button type="button" disabled={sending} aria-pressed={recording} onClick={() => void (recording ? stopRecording() : startRecording())}>
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 6a3 3 0 0 1 6 0v6a3 3 0 0 1-6 0zM5 10v2a7 7 0 0 0 14 0v-2M12 19v3M9 22h6" /></svg>
            {recording ? '结束录音' : '录音'}
          </button>
          <span className="pc-hint">Enter 发送 · Shift+Enter 换行 · 可粘贴或拖入文件</span>
          <button type="button" className="primary" disabled={!canSend} onClick={() => void submit()}>
            {sending ? '发送中…' : retrySame ? '重试发送' : '发送'}
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 4l18 8-18 8 3-8zM6 12h14" /></svg>
          </button>
        </div>
        {sendErr && <p className="pc-err" role="alert">{sendErr}</p>}
      </div>
    </section>
  );
}
