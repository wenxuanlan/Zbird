/** 植物学标本组件：两套主题共享语义 token，不改变页面数据与动作。 */
import { Component, createContext, useCallback, useContext, useEffect, useId, useMemo, useRef, useState, type ReactNode } from 'react';

/* ------------------------------------------------------------------ 卡片 */

export function Card(props: { title?: ReactNode; extra?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <section className={`botanical-card ${props.className || ''}`}>
      {props.title !== undefined && (
        <header className="card-heading">
          <h3>{props.title}</h3>
          <div className="card-tools">{props.extra}</div>
        </header>
      )}
      <div className="card-body">{props.children}</div>
    </section>
  );
}

/** 竹节分割线：比普通 hr 更「竹鸟」一点 */
export function Bamboo({ className = '' }: { className?: string }) {
  return <div className={`bamboo my-3 ${className}`} />;
}

/* ------------------------------------------------------------------ 标签 */

export function Tag({ children, tone = 'plain', title }: { children: ReactNode; tone?: 'ok' | 'bad' | 'warn' | 'leaf' | 'plain'; title?: string }) {
  const color =
    tone === 'ok' ? 'text-leaf border-leaf-2' : tone === 'bad' ? 'text-bad border-bad' : tone === 'warn' ? 'text-warn border-warn' : tone === 'leaf' ? 'text-leaf border-line-2' : 'text-mute border-line-2';
  return (
    <span title={title} className={`specimen-tag ${color}`}>
      {children}
    </span>
  );
}

/* ------------------------------------------------------------------ 按钮 */

export function Btn(props: { children: ReactNode; onClick?: () => void; disabled?: boolean; kind?: 'plain' | 'primary' | 'danger'; title?: string; className?: string }) {
  const kind = props.kind || 'plain';
  return (
    <button
      title={props.title}
      disabled={props.disabled}
      type="button"
      onClick={props.onClick}
      className={`${kind === 'primary' ? 'primary' : ''} ${kind === 'danger' ? 'danger' : ''} ${props.className || ''}`}
    >
      {props.children}
    </button>
  );
}

/* ------------------------------------------------------------------ 表单 */

export function Field(props: { label: string; hint?: string; children: ReactNode; wide?: boolean }) {
  return (
    <label className={`botanical-field ${props.wide ? 'is-wide' : ''}`}>
      <span>{props.label}</span>
      {props.children}
      {props.hint && <small className="text-mute">{props.hint}</small>}
    </label>
  );
}

export function Input(props: { value: string; onChange: (v: string) => void; placeholder?: string; label?: string; className?: string; type?: string; disabled?: boolean }) {
  return (
    <input
      type={props.type || 'text'}
      disabled={props.disabled}
      className={`min-w-0 flex-1 ${props.className || ''}`}
      placeholder={props.placeholder}
      aria-label={props.label || props.placeholder}
      value={props.value}
      onChange={(e) => props.onChange(e.target.value)}
    />
  );
}

export function Area(props: { value: string; onChange: (v: string) => void; rows?: number; className?: string; placeholder?: string; label?: string }) {
  return (
    <textarea
      rows={props.rows || 8}
      className={`w-full font-mono ${props.className || ''}`}
      placeholder={props.placeholder}
      aria-label={props.label || props.placeholder}
      value={props.value}
      onChange={(e) => props.onChange(e.target.value)}
    />
  );
}

export function Select(props: { value: string; onChange: (v: string) => void; options: { value: string; label: string }[]; label?: string; className?: string }) {
  return (
    <select aria-label={props.label} className={props.className} value={props.value} onChange={(e) => props.onChange(e.target.value)}>
      {props.options.map((o) => (
        <option key={o.value} value={o.value}>
          {o.label}
        </option>
      ))}
    </select>
  );
}

export function Switch(props: { on: boolean; onChange: (v: boolean) => void; disabled?: boolean; labels?: [string, string] }) {
  const [a, b] = props.labels || ['开', '关'];
  return (
    <button type="button" role="switch" aria-checked={props.on} disabled={props.disabled} className={props.on ? 'primary' : ''} onClick={() => props.onChange(!props.on)}>
      {props.on ? a : b}
    </button>
  );
}

/* ------------------------------------------------------------------ 表格 */

export type Col<T> = { key: string; title: string; width?: string; render: (row: T, i: number) => ReactNode };

export function Table<T>(props: { cols: Col<T>[]; rows: T[]; empty?: string; max?: number; rowKey?: (row: T, i: number) => string }) {
  const rows = props.max ? props.rows.slice(0, props.max) : props.rows;
  if (!rows.length) return <p className="state-note">{props.empty || '这儿还没东西'}</p>;
  return (
    <div className="overflow-auto" tabIndex={0} role="region" aria-label={props.cols.map(c => c.title).join('、')}>
      <table className="zb">
        <thead>
          <tr>
            {props.cols.map((c) => (
              <th key={c.key} scope="col" style={c.width ? { width: c.width } : undefined}>
                {c.title}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, i) => (
            <tr key={props.rowKey ? props.rowKey(row, i) : i}>
              {props.cols.map((c) => (
                <td key={c.key}>{c.render(row, i)}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/* ------------------------------------------------------------------ 状态位 */

export function Loading({ what = '读' }: { what?: string }) {
  return <p role="status" className="state-note">正在{what}…</p>;
}

export function Blank({ children }: { children: ReactNode }) {
  return <p className="state-note">{children}</p>;
}

export function Err({ msg }: { msg: string }) {
  return <p role="alert" className="state-note state-error">出错了：{msg}</p>;
}

/** 页面渲染失败时保留导航；不要把任务内容或异常原文写入日志。 */
export class PageBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  componentDidCatch() { console.error('[zb-ui] page-render-failed'); }
  render() {
    return this.state.failed ? <div><Err msg="本页显示失败；可切换页面，或重试读取。" /><Btn onClick={() => this.setState({ failed: false })}>重试本页</Btn></div> : this.props.children;
  }
}

export function Stat({ label, value, tone, hint }: { label: string; value: ReactNode; tone?: 'ok' | 'bad' | 'warn'; hint?: string }) {
  const color = tone === 'ok' ? 'text-leaf' : tone === 'bad' ? 'text-bad' : tone === 'warn' ? 'text-warn' : 'text-body';
  return (
    <div className="specimen-stat">
      <div className="text-[12px] text-mute">{label}</div>
      <div className={`mt-0.5 text-[15px] ${color}`}>{value}</div>
      {hint && <div className="mt-0.5 text-[12px] text-mute">{hint}</div>}
    </div>
  );
}

/* ------------------------------------------------------------------ 弹出 */

export function Modal({ title, onClose, children, width = 760 }: { title: ReactNode; onClose: () => void; children: ReactNode; width?: number }) {
  const titleId = useId();
  const dialogRef = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (!dialog.open) dialog.showModal();
    return () => { if (dialog.open) dialog.close(); };
  }, []);
  const close = () => { dialogRef.current?.close(); onClose(); };
  return (
    <dialog ref={dialogRef} className="botanical-modal" style={{ width }} aria-labelledby={titleId} onCancel={(e) => { e.preventDefault(); close(); }} onClick={(e) => { if (e.target === e.currentTarget) close(); }}>
      <header className="flex items-center justify-between gap-3 border-b border-line px-3 py-2">
        <b id={titleId}>{title}</b>
        <Btn onClick={close}>关</Btn>
      </header>
      <div className="p-3">{children}</div>
    </dialog>
  );
}

/* ------------------------------------------------------------------ 页签 */

export function Tabs(props: { tabs: { key: string; label: string; hint?: string }[]; value: string; onChange: (k: string) => void }) {
  return (
    <div className="botanical-tabs" role="group" aria-label="内容分类">
      {props.tabs.map((t) => (
        <button
          key={t.key}
          type="button"
          title={t.hint}
          aria-pressed={props.value === t.key}
          onClick={() => props.onChange(t.key)}
          className={props.value === t.key ? 'primary' : 'border-transparent bg-transparent text-mute'}
        >
          {t.label}
        </button>
      ))}
    </div>
  );
}

/* ------------------------------------------------------------------ 轻提示 */

type Toast = { id: number; text: string; tone: 'ok' | 'bad' | 'plain' };
const ToastCtx = createContext<(text: string, tone?: 'ok' | 'bad' | 'plain') => void>(() => {});
export const useToast = () => useContext(ToastCtx);

export function ToastHost({ children }: { children: ReactNode }) {
  const [list, setList] = useState<Toast[]>([]);
  const push = useCallback((text: string, tone: 'ok' | 'bad' | 'plain' = 'plain') => {
    const id = Date.now() + Math.random();
    setList((l) => [...l, { id, text, tone }]);
    setTimeout(() => setList((l) => l.filter((t) => t.id !== id)), 4200);
  }, []);
  const value = useMemo(() => push, [push]);
  return (
    <ToastCtx.Provider value={value}>
      {children}
      <div className="toast-stack" role="status" aria-live="polite" aria-relevant="additions">
        {list.map((t) => (
          <div
            key={t.id}
            className={`max-w-[420px] border bg-ink-2 px-3 py-2 ${t.tone === 'ok' ? 'border-leaf-2 text-leaf' : t.tone === 'bad' ? 'border-bad text-bad' : 'border-line-2'}`}
          >
            {t.text}
          </div>
        ))}
      </div>
    </ToastCtx.Provider>
  );
}

/* ------------------------------------------------------------------ 自绘编辑弹窗（1.0 安全垫：Ctrl+Enter 存 / Esc 取消 / 点外面取消） */

export type EditField = { key: string; label: string; value: string; area?: boolean; rows?: number; placeholder?: string; hint?: string };

export function EditDialog(props: {
  title: string;
  fields: EditField[];
  hint?: string;
  onClose: () => void;
  onSave: (values: Record<string, string>) => Promise<void> | void;
}) {
  const [vals, setVals] = useState<Record<string, string>>(() =>
    Object.fromEntries(props.fields.map((f) => [f.key, f.value ?? ''])),
  );
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');

  const save = async () => {
    if (busy) return;
    setBusy(true);
    setErr('');
    try {
      await props.onSave({ ...vals });
      props.onClose();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
      setBusy(false);
    }
  };

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
        e.preventDefault();
        void save();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [vals, busy]);

  return (
    <Modal title={props.title} onClose={props.onClose} width={620}>
      <div className="flex flex-col gap-3" onKeyDown={() => setErr('')}>
        {props.fields.map((f) => (
          <div key={f.key}>
            <div className="mb-1 flex items-baseline gap-2">
              <b className="font-medium text-body">{f.label}</b>
              {f.hint && <small className="text-mute">{f.hint}</small>}
            </div>
            {f.area ? (
              <Area label={f.label} value={vals[f.key] ?? ''} onChange={(v) => setVals((s) => ({ ...s, [f.key]: v }))} rows={f.rows || 6} placeholder={f.placeholder} />
            ) : (
              <div className="flex">
                <Input label={f.label} value={vals[f.key] ?? ''} onChange={(v) => setVals((s) => ({ ...s, [f.key]: v }))} placeholder={f.placeholder} />
              </div>
            )}
          </div>
        ))}
        {err && <p role="alert" className="text-bad">存不上：{err}</p>}
        <p className="text-[12px] text-mute">Ctrl+Enter 保存 · Esc 或点外面取消</p>
        <div className="flex justify-end gap-2">
          <Btn onClick={props.onClose}>取消</Btn>
          <Btn kind="primary" disabled={busy} onClick={() => void save()}>
            {busy ? '存着…' : '存（Ctrl+Enter）'}
          </Btn>
        </div>
      </div>
    </Modal>
  );
}

/* ------------------------------------------------------------------ 删除确认（删先弹确认框，1.0 的规矩） */

export function Confirm(props: { question: string; note?: string; yesLabel?: string; onClose: () => void; onYes: () => Promise<void> | void }) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');
  const yes = async () => {
    if (busy) return;
    setBusy(true);
    setErr('');
    try {
      await props.onYes();
      props.onClose();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
      setBusy(false);
    }
  };
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Enter' && !(e.target instanceof HTMLElement && e.target.closest('button'))) {
        e.preventDefault();
        void yes();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [busy, props.onYes]);
  return (
    <Modal title="确认一下" onClose={props.onClose} width={520}>
      <p className="whitespace-pre-wrap">{props.question}</p>
      {props.note && <p className="mt-1 text-[12px] text-mute">{props.note}</p>}
      {err && <p role="alert" className="mt-2 text-bad">操作未完成：{err}</p>}
      <div className="mt-3 flex justify-end gap-2">
        <Btn onClick={props.onClose}>先算了</Btn>
        <Btn kind="danger" disabled={busy} onClick={() => void yes()}>
          {busy ? '处理中…' : props.yesLabel || '删（回车）'}
        </Btn>
      </div>
    </Modal>
  );
}

/** 拉数据的通用小钩子：给页面省掉一堆 loading/error 样板。
 * 刷新时不闪 Loading、不重建列表——删一条后滚动位置还在原处（主人的原话：别删完就回顶）。 */
export function useLoad<T>(fn: () => Promise<T>, deps: unknown[] = []): { data: T | null; err: string; loading: boolean; reload: () => void } {
  const [data, setData] = useState<T | null>(null);
  const [err, setErr] = useState('');
  const [loading, setLoading] = useState(true);
  const [tick, setTick] = useState(0);
  const hasData = data !== null;
  useEffect(() => {
    let alive = true;
    if (!hasData) setLoading(true); // 首载才转圈；刷新静默换数据，列表和滚动都不动
    fn()
      .then((d) => {
        if (alive) {
          setData(d);
          setErr('');
        }
      })
      .catch((e) => {
        if (alive) setErr(e instanceof Error ? e.message : String(e));
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, tick]);
  return { data, err, loading, reload: () => setTick((t) => t + 1) };
}
