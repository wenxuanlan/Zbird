/** 管理专属实例。只显示服务返回的静态页面图；每个动作都要重新取图。 */
import { useLayoutEffect, useRef, useState, type MouseEvent } from 'react';
import { Btn, Input, Select, Tag } from '../components/ui';
import { api, errText } from '../lib/api';
import './Browser.css';

const phases = {
  external: '外部连接', stopped: '未启动', bird: '竹鸟操作', handoff: '交接中', user: '用户接管', unknown: '状态未知',
};
const keys = ['Enter', 'Tab', 'Escape', 'Backspace', 'Delete', 'ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight']
  .map(value => ({ value, label: value }));
type Status = {
  mode: 'external' | 'dedicated'; phase: keyof typeof phases;
  generation: string; busy: boolean; note: string;
};
type View = {
  generation: string; tabs: { id: string; title: string; url: string }[]; tab_id: string;
  image: string; width: number; height: number;
};
type Snapshot = { status?: Status; view?: View };
type Control = 'dedicated' | 'external' | 'start' | 'stop' | 'take' | 'give';
type Action =
  | { action: 'click'; x: number; y: number }
  | { action: 'scroll'; x: number; y: number; delta: number }
  | { action: 'type' | 'key' | 'open'; text: string };

function checkedStatus(status: Status) {
  if (!status?.generation || !Object.hasOwn(phases, status.phase) ||
      !['dedicated', 'external'].includes(status.mode) ||
      (!['unknown', 'handoff'].includes(status.phase) && (status.phase === 'external') !== (status.mode === 'external'))) {
    throw Error('模式或操作状态未确认。');
  }
  return status;
}

async function capture(status: Status, tabId?: string): Promise<Snapshot> {
  const { generation } = status;
  const view = await api.post<View>('/browser/view', { generation, ...(tabId ? { tab_id: tabId } : {}) });
  if (view?.generation !== generation || (tabId && tabId !== view.tab_id) || !Array.isArray(view.tabs)) {
    throw Error('页面或接管状态已变化。');
  }
  const valid = view.tabs.length
    ? view.tabs.some(tab => tab.id === view.tab_id && tab.id) && view.image?.startsWith('data:image/jpeg;base64,')
      && Number.isInteger(view.width) && view.width > 0 && Number.isInteger(view.height) && view.height > 0
    : view.tab_id === '' && view.image === '' && view.width === 0 && view.height === 0;
  if (!valid) throw Error('页面和画面不匹配。');
  return { status, view };
}

export default function Browser() {
  const [snapshot, setSnapshot] = useState<Snapshot>({});
  const [progress, setProgress] = useState('');
  const [error, setError] = useState('');
  const [address, setAddress] = useState('');
  const [draft, setDraft] = useState('');
  const [key, setKey] = useState('Enter');
  const current = useRef<Snapshot | null>(null);
  const serial = useRef(0);
  const { status, view } = snapshot;
  const busy = !!progress;
  const user = status?.mode === 'dedicated' && status.phase === 'user';
  const selected = view?.tabs.find(t => t.id === view.tab_id);

  // 正在请求时立刻注销旧快照。即使 React 尚未提交渲染，旧按钮也不能再发送。
  async function run(message: string, operation: (valid: () => boolean) => Promise<Snapshot>, keepStatus = false) {
    if (current.current !== snapshot) return;
    const ticket = ++serial.current;
    const valid = () => ticket === serial.current;
    current.current = null;
    setSnapshot(keepStatus ? { status } : {});
    setProgress(message);
    setError('');
    setDraft('');
    setAddress('');
    setKey('Enter');
    let next: Snapshot = {};
    try {
      next = await operation(valid);
    } catch (e) {
      if (valid()) setError(errText(e) + ' 请先刷新状态并核对结果，不会自动重试。');
    } finally {
      if (valid()) {
        current.current = next;
        setSnapshot(next);
        setProgress('');
      }
    }
  }

  const refresh = () => run('正在核对状态…', async () => ({
    status: checkedStatus(await api.get<Status>('/browser')),
  }));
  useLayoutEffect(() => {
    // Activity 重入：不能把之前接管的页面当作仍由本窗口操作。
    current.current = snapshot;
    void refresh();
    return () => { serial.current++; current.current = null; };
  }, []);

  function control(action: Control) {
    if (!status) return;
    const message = action === 'take' || action === 'give' ? '交接中…'
      : action === 'start' ? (status.phase === 'unknown' ? '正在重新核验…' : '正在启动…')
      : action === 'stop' ? '正在停止…' : '正在切换模式…';
    void run(message, async valid => {
      const next = checkedStatus(await api.post<Status>('/browser/control', { action, generation: status.generation }));
      if (next.generation === status.generation && next.phase !== 'unknown') throw Error('操作代次未变化。');
      if (valid() && action === 'take' && next.phase === 'user') return capture(next);
      return { status: next };
    });
  }

  function read(tabId?: string) {
    if (user) void run('正在读取页面…', () => capture(status, tabId), true);
  }

  function input(event: Action) {
    if (!user || (!selected && event.action !== 'open')) return;
    const tab_id = event.action === 'open' ? '' : selected!.id;
    void run('正在操作并更新画面…', async valid => {
      const reply = await api.post<{ok: boolean; tab_id?: string}>('/browser/input', { generation: status.generation, tab_id, ...event });
      if (!valid()) return {};
      if (reply?.ok !== true) throw Error('操作结果未知。');
      if (event.action !== 'open') return capture(status, tab_id);
      if (!reply.tab_id) throw Error('未确认新开页面的编号。');
      return capture(status, reply.tab_id);
    }, true);
  }

  function openPage() {
    try {
      const url = new URL(address.trim());
      if (!['http:', 'https:'].includes(url.protocol)) throw Error();
    } catch {
      setError('请填写完整的 http:// 或 https:// 网址。');
      return;
    }
    input({ action: 'open', text: address.trim() });
  }

  function clickPage(e: MouseEvent<HTMLButtonElement>) {
    if (!view || !e.detail) return;
    const box = e.currentTarget.getBoundingClientRect();
    const x = Math.floor((e.clientX - box.left) * view.width / box.width);
    const y = Math.floor((e.clientY - box.top) * view.height / box.height);
    if (x >= 0 && x < view.width && y >= 0 && y < view.height) input({ action: 'click', x, y });
  }

  function scroll(direction: number) {
    if (view) input({ action: 'scroll', x: Math.floor(view.width / 2), y: Math.floor(view.height / 2),
      delta: direction * Math.round(view.height * 0.7) });
  }

  const phase = status?.phase;
  return <div className="br-page">
    <header className="br-overview">
      <div className="br-row">
        <h2>{!status ? '浏览器状态' : status.mode === 'external' ? '外部 CDP' : '本地专属模式'}</h2>
        <span role="status">{progress || <Tag tone={phase === 'unknown' || !phase ? 'warn' : 'leaf'}>
          {phase ? phases[phase] : '状态未知'}
        </Tag>}</span>
        {!busy && status?.busy && <span>有操作在途</span>}
        <div className="br-controls">
          <Btn disabled={busy} onClick={refresh}>刷新状态</Btn>
          {phase === 'external' &&
            <Btn kind="primary" disabled={busy} onClick={() => control('dedicated')}>切换到专属模式</Btn>}
          {phase === 'stopped' && <>
            <Btn disabled={busy} onClick={() => control('external')}>切换到外部模式</Btn>
            <Btn kind="primary" disabled={busy} onClick={() => control('start')}>启动</Btn>
          </>}
          {status?.mode === 'dedicated' && (phase === 'bird' || user || phase === 'unknown') &&
            <Btn disabled={busy || status?.busy} onClick={() => control('stop')}>停止</Btn>
          }
          {status?.mode === 'dedicated' && phase === 'unknown' &&
            <Btn kind="primary" disabled={busy || status.busy} onClick={() => control('start')}>重新核验专属实例</Btn>}
          {phase === 'bird' && <Btn kind="primary" disabled={busy} onClick={() => control('take')}>接管</Btn>}
          {user && <Btn kind="primary" disabled={busy || status.busy} onClick={() => control('give')}>交还</Btn>}
        </div>
      </div>
      {!busy && status?.note && <p>{status.note}</p>}
      {phase === 'external' && <p>外部连接不支持接管。切换后使用单独的浏览资料和下载目录，不使用日常浏览器窗口。</p>}
      {phase === 'stopped' && <p>专属浏览器可手动启动，竹鸟使用浏览器工具时也会按需启动。</p>}
      {phase === 'bird' && <p>接管会等当前操作结束。切回外部模式前，先停止专属浏览器。</p>}
      {user && <p>点击专属页面截图可操作，交还后竹鸟需要重新观察。</p>}
      {error && <p role="alert">{error}</p>}
    </header>
    {user && <fieldset className="br-console" disabled={busy || status.busy}>
      <div className="br-row">
        {selected && <Select label="切换页面" value={selected.id} onChange={read}
          options={view!.tabs.map((tab, i) => ({ value: tab.id, label: `${i + 1} · ${tab.title || tab.url}` }))} />}
        <Btn onClick={() => read(selected?.id)}>{selected ? '刷新画面' : '查看页面'}</Btn>
        <div className="br-inline">
          <Input label="打开网址" value={address} onChange={setAddress} placeholder="https://" type="url" />
          <Btn disabled={!address.trim()} onClick={openPage}>打开</Btn>
        </div>
      </div>
      {view && !selected && <p>没有可查看的页面。可以在上方打开网址。</p>}
      {view && selected && <>
        <p className="br-location">{selected.url}</p>
        <div className="br-row">
          <Btn onClick={() => scroll(-1)}>向上滚动</Btn>
          <Btn onClick={() => scroll(1)}>向下滚动</Btn>
          <div className="br-inline">
            <Input label="输入文字" value={draft} onChange={setDraft} placeholder="先在画面中选择输入位置" />
            <Btn disabled={!draft} onClick={() => input({action:'type', text:draft})}>输入到页面</Btn>
          </div>
          <div className="br-keys">
            <Select label="常用键" value={key} onChange={setKey} options={keys} />
            <Btn onClick={() => input({action:'key', text:key})}>发送按键</Btn>
          </div>
        </div>
        <button type="button" className="br-picture" aria-label="点击专属页面" onClick={clickPage}
          style={{ maxWidth: view.width }}>
          <img draggable={false} src={view.image} width={view.width} height={view.height}
            alt={selected.title || '专属网页截图'} />
        </button>
      </>}
    </fieldset>}
  </div>;
}
