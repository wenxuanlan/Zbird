/** 当前认识与版本史来自同一份档案。标题只管陈列，修订和回看始终按条目 ID。 */
import { useLayoutEffect, useRef, useState } from 'react';
import { api, errText } from '../lib/api';
import { whereLabel } from '../lib/format';
import { Area, Btn, Card, Err, Input, Modal, Select, Tag, useToast } from './ui';

type Entry = {
  uid: string; id: string; version: number; title: string; content: string;
  action: string; basis: string; reason: string; period: string; actor: string;
  ts_ms: number; where_key: string; current: boolean;
  task_id?: string; task_status?: string; evidence?: { id: number; ts_ms: number }[];
};
export type BookView = {
  uid: string; fields: string[]; current: Entry[]; history: Entry[];
};
type Target = { uid: string; title: string; row?: Entry };
const INTRO = '我眼中的他';
const ACTORS: Record<string, string> = {
  management: '管理修订', chat: '竹鸟 · 对话', daily: '竹鸟 · 每日整理', migration: '竹鸟 · 初次整理',
};
const date = (ms: number) => ms ? new Date(ms).toLocaleString('zh-CN', { hour12: false }) : '时间不详';
// 只标记分组起点，完整栏目及顺序由档案返回，后端增栏时不会漏掉。
const SECTIONS = new Map([
  ['我对他的感受', '我的感受'], ['平台展示名', '基本资料'], ['教育', '生活与经历'],
  ['兴趣', '兴趣与交流'], ['相识过程', '我和他的故事'],
]);

function EntryText({ row, history = false }: { row: Entry; history?: boolean }) {
  const evidence = row.evidence || [];
  return (
    <div className="min-w-0 flex-1 space-y-1">
      <div className="flex flex-wrap items-center gap-2 text-xs text-mute">
        {history && <strong>{row.title} · {row.current ? '当前' : '历史'}</strong>}
        <Tag tone={row.action === '存疑' ? 'warn' : row.action === '推翻' ? 'bad' : 'plain'}>{row.action}</Tag>
        <span>{row.basis}</span>
        {row.period && <span>{row.period}</span>}
        {row.where_key && <span>{whereLabel(row.where_key)}</span>}
      </div>
      <p className={`whitespace-pre-wrap ${!history && row.title === INTRO ? 'text-base leading-loose' : ''}`}>{row.content}</p>
      {row.task_id && <p className="text-xs text-leaf">任务 {row.task_id} · {row.task_status || '状态不可用'}</p>}
      {row.reason && <p className="text-xs text-mute">原因：{row.reason}</p>}
      <p className="text-xs text-mute">v{row.version} · {ACTORS[row.actor] || row.actor} · {date(row.ts_ms)}</p>
      {!!evidence.length && (
        <details className="text-xs text-mute">
          <summary className="cursor-pointer">依据 · {evidence.length} 条消息</summary>
          {evidence.map(item => <p key={item.id}>消息 #{item.id} · {date(item.ts_ms)}</p>)}
        </details>
      )}
    </div>
  );
}

function History({ rows }: { rows: Entry[] }) {
  const groups = new Map<string, Entry[]>();
  for (const row of rows) {
    if (!groups.has(row.id)) groups.set(row.id, []);
    groups.get(row.id)!.push(row);
  }
  const changes = Array.from(groups.values()).filter(versions => versions.length > 1 || !versions[0].current);
  return (
    <Card title={<span data-book-section tabIndex={-1}>认识的变化</span>}>
      {!changes.length && <p className="text-mute">还没有改过的记录。</p>}
      {changes.map(versions => {
        const latest = versions[0]; // 服务端按最新版本在前返回，改名仍属于同一条。
        return (
          <details key={latest.id} className="border-b border-line py-2">
            <summary className="cursor-pointer text-leaf">
              {latest.title} · {latest.action} · v{latest.version} · {date(latest.ts_ms)}
              {latest.where_key && ` · ${whereLabel(latest.where_key)}`}
            </summary>
            <ol className="mt-3 space-y-4 border-l border-line-2 pl-3">
              {versions.map(row => <li key={row.version}><EntryText row={row} history /></li>)}
            </ol>
          </details>
        );
      })}
    </Card>
  );
}

function Editor({ target, isCurrent, onClose, onChanged }: {
  target: Target; isCurrent: () => boolean; onClose: () => void; onChanged: () => void;
}) {
  const toast = useToast();
  const { uid, row } = target;
  const [title, setTitle] = useState(target.title);
  const [content, setContent] = useState(row?.content || '');
  const [period, setPeriod] = useState(row?.period || '');
  const [action, setAction] = useState(row ? '修正' : '补充');
  const [reason, setReason] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const running = useRef(false);
  const retract = action === '推翻';
  const actions = row ? ['修正', '变化', '补充', '存疑', '推翻', '维持'] : ['补充', '存疑'];

  const save = async () => {
    if (running.current || !isCurrent()) return;
    if (!title.trim() || !content.trim()) return setError('请填写栏目和内容。');
    if (retract && !reason.trim()) return setError('请说明为什么撤下这条认识。');
    const change = {
      ...(row ? { id: row.id, version: row.version } : {}),
      title: title.trim(), content: content.trim(), action, period: period.trim(), reason: reason.trim(),
    };
    running.current = true;
    setBusy(true);
    setError('');
    try {
      const result = await api.post<{ 改了: number }>(`/people/${encodeURIComponent(uid)}/book`, { changes: [change] });
      if (!isCurrent()) return;
      toast(result.改了 ? '档案已更新' : '没有产生新版本', 'ok');
      onClose();
      onChanged();
    } catch (e) {
      setError(errText(e));
    } finally {
      running.current = false;
      setBusy(false);
    }
  };

  return (
    <Modal width={600} title={row ? `修订档案 · v${row.version}` : '新增档案记录'} onClose={onClose}>
      <div className="space-y-3">
        <p className="text-xs text-mute">
          UID {uid} · {row?.where_key ? `沿用原会话：${whereLabel(row.where_key)}` : '管理记录'}。
          人物档案跨窗口共享。
        </p>
        <div className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_8rem]">
          <label>栏目<Input className="block w-full" value={title} onChange={setTitle} placeholder="例如：我们一起做过的项目" /></label>
          <label>这次是<Select className="block w-full" value={action} onChange={setAction}
            options={actions.map(value => ({ value, label: value }))} /></label>
        </div>
        <label className="block">内容
          <Area value={content} onChange={setContent} rows={title === INTRO ? 7 : 4}
            placeholder={title === INTRO ? '用「我」写下对他的认识、感受和还没拿准的地方。' : '写下这次整理后的完整内容'} />
        </label>
        <label className="block">时间段<Input className="block w-full" value={period} onChange={setPeriod} placeholder="不详可留空" /></label>
        <label className="block">原因<Area value={reason} onChange={setReason} rows={2} placeholder="什么让我改变了看法？" /></label>
        {retract && <p className="text-bad">推翻后，这条认识只在变化史中保留。</p>}
        {error && <Err msg={error} />}
        <div className="flex justify-end gap-2">
          <Btn onClick={onClose} disabled={busy}>取消</Btn>
          <Btn kind={retract ? 'danger' : 'primary'} disabled={busy} onClick={save}>
            {busy ? '保存中…' : retract ? '确认推翻' : '保存档案'}
          </Btn>
        </div>
      </div>
    </Modal>
  );
}

export function PersonBook({ uid, value, onChanged }: {
  uid: string; value?: BookView | null; onChanged: () => void;
}) {
  const [edit, setEdit] = useState<Target | null>(null);
  const editing = edit?.uid === uid && value?.uid === uid ? edit : null;
  const active = useRef<Target | null>(null);
  useLayoutEffect(() => {
    active.current = editing;
    return () => { active.current = null; };
  }, [editing]);
  const open = (title: string, row?: Entry) => setEdit({ uid, title, row });
  if (!value || value.uid !== uid) return <Err msg="人物档案尚未加载，请刷新。" />;
  const current = value.current.filter(row => row.uid === uid && row.current && row.action !== '推翻');
  const uncertain = current.filter(row => row.action === '存疑').length;
  const intros = current.filter(row => row.title === INTRO);
  const custom = current.filter(row => !value.fields.includes(row.title) && row.title !== INTRO);
  let group = '基本资料';
  const fields = value.fields.filter(title => title !== INTRO).map(title => {
    group = SECTIONS.get(title) || group;
    return { title, group, rows: current.filter(row => row.title === title) };
  });
  const filled = fields.filter(field => field.rows.length);
  const empty = fields.filter(field => !field.rows.length);
  const entry = (row: Entry) => (
    <div key={row.id} className="people-entry flex items-start gap-2 py-2">
      <EntryText row={row} />
      <Btn className="shrink-0" title={`修订「${row.title}」`} onClick={() => open(row.title, row)}>修订</Btn>
    </div>
  );
  const table = (items: typeof fields) => (
    <table className="w-full table-fixed text-left" aria-label="基础档案">
      <colgroup><col className="w-1/4" /><col /></colgroup>
      {items.map(({ title, group, rows }, index) => (
        <tbody key={title}>
          {group !== items[index - 1]?.group && (
            <tr><th colSpan={2} className="bg-ink-3 px-2 py-1 text-xs font-medium text-mute">{group}</th></tr>
          )}
          <tr className="border-b border-line align-top">
            <th scope="row" className="py-3 pr-2 font-medium text-leaf">{title}</th>
            <td className="py-1">
              {rows.map(entry)}
              <Btn className="text-xs" title={`填写「${title}」`} onClick={() => open(title)}>
                {rows.length ? '另记一条' : '填写'}
              </Btn>
            </td>
          </tr>
        </tbody>
      ))}
    </table>
  );
  return (
    <div className="space-y-3">
      <Card title={<span data-book-section tabIndex={-1}>{INTRO}</span>} extra={<>
        <span className="text-xs text-mute">{current.length ? `当前 ${current.length} 条` : '暂无当前记录'}</span>
        {uncertain > 0 && <Tag tone="warn">{`存疑 ${uncertain} 条`}</Tag>}
        {!intros.length && <Btn kind="primary" onClick={() => open(INTRO)}>写下认识</Btn>}
      </>}>
        {intros.length ? intros.map(entry) : <p className="py-2 text-mute">我还没写下对他的整体印象。</p>}
      </Card>
      <Card title={<span data-book-section tabIndex={-1}>基础档案</span>}>
        {filled.length ? table(filled) : <p className="text-mute">还没有确认的资料。</p>}
        {!!empty.length && (
          <details className="mt-3">
            <summary className="cursor-pointer text-mute">未填写的栏目（{empty.length}）</summary>
            {table(empty)}
          </details>
        )}
      </Card>
      <Card title={<span data-book-section tabIndex={-1}>自定义栏目</span>} extra={<Btn onClick={() => open('')}>新增栏目</Btn>}>
        {custom.length ? custom.map(row => (
          <section key={row.id} className="border-b border-line pt-2">
            <h4 className="font-medium text-leaf">{row.title}</h4>{entry(row)}
          </section>
        )) : <p className="text-mute">可以单独记下你们一起做过的项目或其他往事。</p>}
      </Card>
      <History rows={value.history.filter(row => row.uid === uid)} />
      {editing && <Editor target={editing} isCurrent={() => active.current === editing} onClose={() => setEdit(null)} onChanged={onChanged} />}
    </div>
  );
}
