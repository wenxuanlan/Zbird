import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Area, Btn, Err, Field, Input, Loading, Tag, useLoad } from '../components/ui';
import { api, errText, type Json } from '../lib/api';
import { ts } from '../lib/format';
import SpaceFrame, { type Frame } from './SpaceFrame';
import './Spaces.css';

type Summary = {
  space_id: string; title: string; description: string; project_path: string;
  revision: number; updated_ms: number; pinned: boolean; hidden: boolean; schema: string;
  published_version: number | null; draft_version: number | null; data_version: number;
};
type Version = { version: number; schema: string; created_ms: number; source: string; digest: string; published: boolean };
type RecordRow = Summary & { versions: Version[] };
const states = { active: '进行中', paused: '已暂停', closed: '已结束' };
type Detail = RecordRow & { intentions: { id: string; revision: number; state: keyof typeof states; title: string }[] };
type Editor = {
  mode: 'create' | 'edit' | 'draft'; title: string; description: string;
  project_path: string; schema: string; initial: string; useCurrent: boolean;
};
type Session = { frame: Frame; preview: boolean };
const path = (id: string) => '/spaces/' + encodeURIComponent(id);

function sourceName(source: string) {
  if (source === 'model' || source.startsWith('model:')) return '竹鸟';
  return source === 'management' ? '管理端' : source === 'restore' ? '恢复副本' : source;
}

function parseObject(raw: string, name: string) {
  let data: unknown;
  try {
    data = JSON.parse(raw, (_, value) => {
      if (typeof value === 'number' && !Number.isFinite(value)) throw Error();
      return value;
    });
  } catch { throw Error(name + '须为有效的 JSON 对象。'); }
  if (!data || typeof data !== 'object' || Array.isArray(data)) throw Error(name + '须为 JSON 对象。');
  return data;
}

function fields(form: Editor, original?: string) {
  const { mode, title, description, project_path, schema, initial } = form;
  if (mode !== 'draft' && !title.trim()) throw Error('请填写作品标题。');
  if (mode === 'edit') return { op: 'edit', title: title.trim(), description };
  if (!project_path.trim() || !schema.trim()) throw Error('请填写工作区子目录和结构标记。');
  const draft = { op: 'draft', schema: schema.trim() };
  // 省略目录才会由后端核对原工作区。预填、核对或切回页面都不是用户同意改绑。
  if (mode === 'draft' && project_path.trim() === original && !form.useCurrent) return draft;
  const project = { ...draft, project_path: project_path.trim() };
  return mode === 'draft' ? project : { ...project, title: title.trim(), description, initial_data: parseObject(initial, '初始数据') };
}

function ProjectFields({ form, original, change }: { form: Editor; original?: string; change: (form: Editor) => void }) {
  function input(key: Exclude<keyof Editor, 'mode' | 'useCurrent'>, label: string) {
    return { label, value: form[key], onChange: (value: string) => change({
      ...form, [key]: value, useCurrent: key === 'project_path' ? false : form.useCurrent,
    }) };
  }
  return <>
    <h2>{{ create: '新建作品', edit: '编辑资料', draft: '继续修改' }[form.mode]}</h2>
    {form.mode !== 'draft' && <>
      <Field label="标题"><Input {...input('title', '标题')} /></Field>
      <Field label="说明"><Area rows={2} {...input('description', '说明')} /></Field>
    </>}
    {form.mode !== 'edit' && <>
      <p className="space-note">{form.mode === 'draft' ? '先在工作区修改项目，再从原目录或另一子目录读取新版。' : ''}
        子目录须包含 index.html；可附带 JS、CSS 和 JSON 文件。保存草稿不会发布。</p>
      <div className="space-pair">
        <Field label="工作区子目录"><Input {...input('project_path', '工作区子目录')} /></Field>
        <Field label="结构标记"><Input {...input('schema', '结构标记')} /></Field>
      </div>
      {form.mode === 'draft' && original && form.project_path.trim() === original && <label className="space-row">
        <input type="checkbox" style={{ width: 'auto' }} checked={form.useCurrent}
          onChange={e => change({ ...form, useCurrent: e.currentTarget.checked })} />
        允许改用当前工作区同名目录
        <span className="space-note">默认只读原工作区。</span>
      </label>}
      {form.mode === 'create' ? <Field label="初始数据" hint="JSON 对象，例如 {}。仅全新作品采用初始数据。">
        <Area rows={4} {...input('initial', '初始数据')} />
      </Field> : <p className="space-note">结构标记须与原数据兼容，更新不会重置已保存的数据。</p>}
    </>}
  </>;
}

export default function Spaces({ active = true, target }: { active?: boolean; target?: string }) {
  const list = useLoad(() => api.get<{ items: Summary[] }>('/spaces'));
  const [hidden, setHidden] = useState(false);
  const [detail, setDetail] = useState<Detail | null>(null);
  const [form, setForm] = useState<Editor | null>(null);
  const [reading, setReading] = useState(false);
  const [retry, setRetry] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [outdated, setOutdated] = useState('');
  const [pending, setPending] = useState('');
  const [session, setSession] = useState<Session | null>(null);
  const [opening, setOpening] = useState(false);
  const [showDetail, setShowDetail] = useState(false);
  const index = useRef<HTMLDivElement>(null);
  const reader = useRef<HTMLDivElement>(null);
  const alert = useRef<HTMLDivElement>(null);
  const moveFocus = useRef(false);
  const initial = useRef(true);
  const request = useRef(0);
  const launch = useRef(0);
  const writing = useRef(false);
  const shown = list.data?.items.filter(row => hidden || !row.hidden);
  const listed = list.data?.items.find(row => row.space_id === detail?.space_id);
  const stale = outdated || (detail && listed && (listed.revision > detail.revision || listed.data_version > detail.data_version)
    ? '版本已变化，请重读作品。' : '');
  const locked = !!form || busy;

  function move(toDetail: boolean) { moveFocus.current = true; setShowDetail(toDetail); }
  useEffect(() => {
    if (!moveFocus.current) return;
    moveFocus.current = false;
    const panel = showDetail ? reader.current : index.current;
    panel?.focus({ preventScroll: true });
    panel?.scrollIntoView({ block: 'start' });
  }, [showDetail, reading, form?.mode, opening, session, pending]);
  useEffect(() => { if (error) alert.current?.scrollIntoView({ block: 'nearest' }); }, [error]);

  function stop() {
    launch.current++;
    setOpening(false);
    setSession(null);
  }
  useLayoutEffect(() => stop, [active]);

  async function inspect(id: string, floor = 1, mode: 'open' | 'check' | 'discard' = 'open') {
    const ticket = ++request.current;
    const known = list.data?.items.find(row => row.space_id === id);
    setReading(true);
    setRetry('');
    if (mode === 'open') { setDetail(null); setOutdated(''); setError(''); }
    try {
      if (id === '.' || id === '..') throw Error('作品编号不符。');
      const row = await api.get<Detail>(path(id));
      if (ticket !== request.current) return;
      if (row.space_id !== id || !Number.isSafeInteger(row.revision) || row.revision < Math.max(floor, known?.revision ?? 1)
          || !Array.isArray(row.versions) || !Array.isArray(row.intentions)) throw Error('返回的作品编号、修订或详情不符。');
      // 活动页重新连接时，不将旧草稿套在刚读到的新修订上。
      if (mode === 'check' && row.revision !== floor) {
        setOutdated('版本已变化（现为修订 ' + row.revision + '），这里仍是旧版。请核对后重读。');
        return;
      }
      if (mode === 'discard') { setForm(null); setError(''); }
      setOutdated('');
      setDetail(row);
    } catch (e) {
      if (ticket !== request.current) return;
      if (mode !== 'open') setOutdated('核对失败，仍显示上次读取的版本：' + errText(e));
      else { setError(errText(e)); setRetry(id); }
    } finally { if (ticket === request.current) setReading(false); }
  }

  function choose(id: string, auto = false) {
    if (writing.current) return;
    initial.current = false;
    stop();
    setNotice('');
    setPending('');
    setForm(null);
    if (!auto) move(true);
    void inspect(id);
  }

  useEffect(() => {
    if (!active) return;
    if (target) {
      move(true);
      if (target === detail?.space_id) setPending('');
      else {
        if (locked) setPending(target);
        else { choose(target); return; }
      }
    }
    if (detail && !writing.current) void inspect(detail.space_id, detail.revision, 'check');
  }, [active, target]);
  useEffect(() => {
    if (!target && initial.current && shown?.length) choose(shown[0].space_id, true);
  }, [list.data]);

  function begin(mode: Editor['mode']) {
    initial.current = false;
    if (mode === 'create') {
      request.current++;
      setDetail(null);
      setReading(false);
      setRetry('');
      setOutdated('');
    }
    const base = mode === 'create' ? null : detail;
    setForm({ mode, title: base?.title ?? '', description: base?.description ?? '',
      project_path: base?.project_path ?? '', schema: base?.schema ?? 'v1', initial: '{}', useCurrent: false });
    stop();
    setError('');
    setNotice('');
    move(true);
  }

  async function change(record: Json, file?: File) {
    if (writing.current) return;
    initial.current = false;
    writing.current = true;
    const base = file ? null : detail;
    setBusy(true);
    setError('');
    setNotice('');
    if (file) move(true);
    try {
      const row = file
        ? await api.post<RecordRow>('/spaces/restore', { bundle: parseObject(await file.text(), '备份') })
        : await api.post<RecordRow>('/spaces', {
          record: base ? { ...record, space_id: base.space_id } : record, expected_revision: base?.revision ?? 0,
        });
      if (!row.space_id || (base && base.space_id !== row.space_id) || !Number.isSafeInteger(row.revision)
          || row.revision < (base?.revision ?? 1)) throw Error('保存回执的作品编号或修订不符，请重读确认。');
      setForm(null);
      const known = base ?? list.data?.items.find(item => item.space_id === row.space_id);
      const reused = known?.revision === row.revision || (!base && row.revision > 1);
      setNotice(file ? '已恢复独立副本，未运行作品。'
        : reused ? '内容未变，复用已有版本。' : '已保存，当前修订 ' + row.revision + '。');
      list.reload();
      move(true);
      await inspect(row.space_id, row.revision);
    } catch (e) {
      setError(errText(e) + (form ? ' 草稿仍在这里，未自动重试。' : ''));
      move(true);
    } finally { writing.current = false; setBusy(false); }
  }

  async function backup(row: Detail) {
    if (writing.current) return;
    writing.current = true;
    setBusy(true);
    setNotice('');
    setError('');
    try {
      const bundle = await api.get(path(row.space_id) + '/backup');
      const a = document.createElement('a');
      const url = URL.createObjectURL(new Blob([JSON.stringify(bundle)], { type: 'application/json' }));
      a.download = 'space-' + row.space_id + '.json';
      a.href = url;
      try { a.click(); } finally { setTimeout(() => URL.revokeObjectURL(url), 1000); }
    } catch (e) { setError(errText(e)); }
    finally { writing.current = false; setBusy(false); }
  }

  async function open(row: Detail, version: number, preview: boolean) {
    const ticket = ++launch.current;
    setOpening(true);
    setError('');
    setNotice('');
    move(true);
    try {
      const frame = await api.get<Frame>(path(row.space_id) + '/frame/' + version);
      if (ticket !== launch.current) return;
      if (frame.space_id !== row.space_id || frame.version !== version || frame.revision !== row.revision
          || !Number.isSafeInteger(frame.data_version) || frame.data_version < row.data_version
          || typeof frame.files?.['index.html'] !== 'string' || !frame.data || typeof frame.data !== 'object' || Array.isArray(frame.data))
        throw Error('作品或版本已变化，请重读作品。');
      setSession({ frame, preview: preview || version !== row.published_version || frame.writable !== true });
    } catch (e) { if (ticket === launch.current) setError(errText(e)); }
    finally { if (ticket === launch.current) setOpening(false); }
  }

  const running = opening || !!session;
  const blocked = reading || busy || !!stale;
  return <div className="space-page">
    {!running && <details className="mb-4 text-sm leading-6">
      <summary className="text-leaf">怎样把项目做成可反复使用的作品？</summary>
      <p>例如做一本离线花历：先在工作区子目录准备含 index.html 的项目，再新建作品、保存草稿并只读预览。本地发布后可「打开作品」，页面保存的数据与代码版本分开。</p>
      <p>发布不会外发或自动更新。想等花期资料变化时再改版，可到<a href="#intentions">想法与关注</a>关联作品编号并登记观察，之后按需从项目保存新版。</p>
      <p className="flex flex-wrap gap-x-4">工具说明：
        <a href="#tools?name=spaces">保存、发布与回退作品</a>
        <a href="#tools?name=observations">关注资料变化</a>
      </p>
    </details>}
    <div className="space-layout" data-detail={showDetail} data-running={running}>
      {!running && <div className="space-index" tabIndex={-1} ref={index}>
        <div className="space-row">
          <h2>我的作品</h2>
          <Btn kind="primary" disabled={locked} onClick={() => begin('create')}>新建作品</Btn>
        </div>
        <div className="space-row">
          <Btn onClick={list.reload}>刷新列表</Btn>
          <Btn onClick={() => setHidden(!hidden)}>{hidden ? '收起隐藏' : '显示隐藏'}</Btn>
        </div>
        {(detail || form || error) && <Btn className="space-back" onClick={() => move(true)}>{form ? '继续编辑' : '返回详情'}</Btn>}
        {list.err && <Err msg={list.err + (list.data ? ' 当前为上次读取的列表。' : '')} />}
        {list.loading ? <Loading what="读作品" /> : <div className="space-list">
          {shown?.map(row => <button key={row.space_id} type="button" disabled={locked} aria-current={row.space_id === detail?.space_id}
            onClick={() => choose(row.space_id)}>
            <strong>{row.title}</strong>
            <span>{row.pinned && '固定 · '}{row.hidden && '已隐藏 · '}
              {row.published_version ? '发布 v' + row.published_version : '未发布'}{row.draft_version && ' · 草稿 v' + row.draft_version}</span>
          </button>)}
          {!shown?.length && !list.err && <p className="space-note">暂无可见作品。</p>}
        </div>}
        <label className="space-import">从 JSON 恢复副本
          <input type="file" aria-label="从 JSON 恢复副本" accept=".json,application/json" disabled={locked || reading}
            onChange={e => {
              const file = e.currentTarget.files?.[0];
              e.currentTarget.value = '';
              if (file) void change({}, file);
            }} />
        </label>
      </div>}

      <div className="space-detail" ref={reader} tabIndex={-1}>
        {!running && <Btn className="space-back" onClick={() => move(false)}>返回列表</Btn>}
        {pending && <div role="alert" className="space-row">
          <p>要切换到作品 {pending} 吗？{form && '当前还有未保存的编辑。'}</p>
          <Btn onClick={() => setPending('')}>继续当前编辑</Btn>
          <Btn disabled={busy} onClick={() => choose(pending)}>{form ? '放弃草稿并打开' : '打开目标'}</Btn>
        </div>}
        {stale && <p role="alert" className="text-warn">{stale}</p>}
        {busy ? <Loading what="处理" /> : notice && <p role="status" className="space-note">{notice}</p>}
        {reading && <Loading what="读详情" />}
        {error && <div ref={alert}><Err msg={error} /></div>}
        {retry && <Btn onClick={() => choose(retry)}>重试读取作品</Btn>}
        {running && detail ? <>
          <div className="space-row">
            <h2>{detail.title}</h2>
            {session && <Tag>{session.preview ? '只读预览' : '发布版'} v{session.frame.version}</Tag>}
            <Btn onClick={() => { stop(); move(true); list.reload(); void inspect(detail.space_id, detail.revision); }}>关闭作品</Btn>
          </div>
          {opening && <Loading what="打开作品" />}
          {active && session && <SpaceFrame frame={session.frame} preview={session.preview} />}
        </> : form ? <fieldset disabled={busy || reading} className="space-editor">
          <ProjectFields form={form} original={detail?.project_path}
            change={value => { if (!writing.current) { setForm(value); setError(''); } }} />
          <div className="space-row">
            <Btn kind="primary" disabled={blocked} onClick={() => {
              try { void change(fields(form, detail?.project_path)); } catch (e) { setError(errText(e)); }
            }}>{{ create: '保存草稿', edit: '保存资料', draft: '保存新版草稿' }[form.mode]}</Btn>
            {detail ? <>
              <Btn onClick={() => void inspect(detail.space_id, detail.revision, 'check')}>核对作品</Btn>
              <Btn onClick={() => void inspect(detail.space_id, detail.revision, 'discard')}>放弃修改并重读</Btn>
            </> :
              <Btn onClick={() => { setForm(null); setError(''); move(false); }}>放弃新增</Btn>}
          </div>
        </fieldset> : detail ? <>
          <div className="space-row">
            <h2>{detail.title}</h2>
            {detail.pinned && <Tag tone="leaf">已固定</Tag>}
            {detail.hidden && <Tag>已隐藏</Tag>}
            {detail.published_version !== null && <Btn kind="primary" disabled={blocked}
              onClick={() => void open(detail, detail.published_version!, false)}>打开作品</Btn>}
          </div>
          {detail.description && <p className="whitespace-pre-wrap">{detail.description}</p>}
          <div className="space-note">
            <p>编号：{detail.space_id} · 修订 {detail.revision} · 数据版 {detail.data_version} · 结构 {detail.schema}</p>
            <p>源目录：{detail.project_path || '未绑定，可在继续修改时选择工作区子目录'}</p>
          </div>
          <div className="space-row">
            <Btn disabled={blocked} onClick={() => begin('edit')}>编辑资料</Btn>
            <Btn disabled={blocked} onClick={() => begin('draft')}>继续修改</Btn>
            <Btn disabled={blocked} onClick={() => void change({ op: 'edit', pinned: !detail.pinned })}>{detail.pinned ? '取消固定' : '固定'}</Btn>
            <Btn disabled={blocked} onClick={() => void change({ op: 'edit', hidden: !detail.hidden })}>{detail.hidden ? '取消隐藏' : '隐藏'}</Btn>
            <Btn disabled={blocked} onClick={() => void backup(detail)}>导出备份</Btn>
            <Btn disabled={busy} onClick={() => { list.reload(); choose(detail.space_id); }}>重读作品</Btn>
          </div>
          <section>
            <h3>关联关注</h3>
            <p className="space-note">隐藏只会收起作品。要停止更新，请到对应意向暂停关注；也可以在那里恢复。</p>
            {detail.intentions.length ? detail.intentions.map(item => <div className="space-row" key={item.id}>
              <a href={'#intentions?id=' + encodeURIComponent(item.id)}>{item.title || item.id} →</a>
              <span className="space-note">{states[item.state]} · 修订 {item.revision}</span>
            </div>) : <p className="space-note">暂无关联。可在<a href="#intentions">想法与关注</a>中按作品编号添加关联。</p>}
          </section>
          <section>
            <h3>作品版本</h3>
            <p className="space-note">预览只读。仅可回退到曾发布的版本，回退不会撤销用户数据。</p>
            {detail.versions.map(v => {
              const live = v.version === detail.published_version;
              const draft = v.version === detail.draft_version;
              const incompatible = v.schema !== detail.schema;
              return <div className="space-version" key={v.version}>
                <div>
                  <strong>v{v.version} {live ? '当前发布' : draft ? '当前草稿' : v.published ? '历史发布' : '旧草稿'}</strong>
                  <p className="space-note">{ts(v.created_ms)} · {sourceName(v.source)} · {v.schema}</p>
                  {incompatible && <p className="text-warn">结构不兼容，原发布版和数据保留。</p>}
                </div>
                <div className="space-row">
                  <Btn disabled={blocked} onClick={() => void open(detail, v.version, true)}>预览 v{v.version}</Btn>
                  {draft ? <Btn kind="primary" disabled={blocked || incompatible}
                    onClick={() => void change({ op: 'publish', version: v.version })}>发布 v{v.version}</Btn>
                    : !live && v.published === true && detail.published_version !== null && <Btn disabled={blocked || incompatible}
                      onClick={() => void change({ op: 'rollback', version: v.version })}>回退到 v{v.version}</Btn>}
                </div>
              </div>;
            })}
          </section>
        </> : !reading && !retry && <p className="space-note">选择作品查看详情，或从工作区子目录新建作品。</p>}
      </div>
    </div>
  </div>;
}
