/** 每个 UID 一份人物档案。 */
import { useLayoutEffect, useRef, useState } from 'react';
import { api, errText } from '../lib/api';
import { PersonBook, type BookView } from '../components/PersonBook';
import { Btn, Confirm, EditDialog, Err, Input, Loading, useLoad, useToast } from '../components/ui';
import { arr, num, pick, ts } from '../lib/format';
import './People.css';

type Person = Record<string, any>;
const SECTIONS = ['我眼中的他', '基础档案', '自定义栏目', '认识的变化'];

export default function People() {
  const toast = useToast();
  const [kw, setKw] = useState('');
  const list = useLoad(() => api.get<Record<string, any>>(`/people?limit=300${kw ? `&keyword=${encodeURIComponent(kw)}` : ''}`), [kw]);
  const [edit, setEdit] = useState<Person | null>(null);
  const [del, setDel] = useState<Person | null>(null);
  const [detail, setDetail] = useState<Person | null>(null);
  const [studyUid, setStudyUid] = useState<{ uid: string; name: string } | null>(null);
  const rows = useRef<HTMLDivElement>(null);
  const reader = useRef<HTMLElement>(null);
  const page = useRef<HTMLDivElement>(null);
  const lastButton = useRef<HTMLButtonElement | null>(null);
  const listPosition = useRef(0);
  const positions = useRef(new Map<string, number>());
  const restoring = useRef(false);
  const [section, setSection] = useState(0);
  const one = useLoad(
    () => (detail ? api.get<Record<string, any>>(`/people/${encodeURIComponent(String(detail['uid']))}`) : Promise.resolve(null)),
    [detail ? String(detail['uid']) : ''],
  );

  const patch = async (uid: string, body: Record<string, unknown>, ok: string) => {
    try {
      await api.patch(`/people/${encodeURIComponent(uid)}`, body);
      toast(ok, 'ok');
      list.reload();
      one.reload();
    } catch (e) {
      toast(errText(e), 'bad');
      throw e; // Keep the editing draft or confirmation open on failure.
    }
  };

  const 人物 = arr<Person>(list.data?.['人物']);
  const uid = String(detail?.['uid'] ?? '');
  // useLoad 静默刷新时保留旧数据。选中项和返回值 UID 不同，整页正文都不能沿用。
  const data = !one.loading && !one.err && one.data?.['人物']?.uid === uid ? one.data : null;
  const book: BookView | undefined = data?.['人物档案']?.uid === uid ? data['人物档案'] : undefined;
  const person = data?.['人物'] || detail;
  const name = String(data?.['显示名'] || detail?.['显示名'] || detail?.['name'] || uid);
  const refresh = () => { one.reload(); list.reload(); };

  function selectPerson(next: Person | null, button?: HTMLButtonElement) {
    if (next && String(next.uid) === uid) return;
    if (uid && page.current) positions.current.set(uid, page.current.scrollTop);
    if (next) {
      listPosition.current = rows.current?.scrollTop ?? 0;
      lastButton.current = button ?? null;
    }
    restoring.current = true;
    setSection(0);
    setDetail(next);
  }

  // 切页再回来不抢焦点；只在显式翻开/合上时恢复。档案须等本人的正文就位。
  useLayoutEffect(() => {
    if (!restoring.current) return;
    if (!uid && rows.current) {
      rows.current.scrollTop = listPosition.current;
      const last = lastButton.current;
      (last?.isConnected ? last : rows.current).focus({ preventScroll: true });
      restoring.current = false;
    } else if (reader.current && page.current) {
      reader.current.focus({ preventScroll: true });
      if (!data) return;
      page.current.scrollTop = positions.current.get(uid) ?? 0;
      restoring.current = false;
    }
  }, [uid, data]);

  function jumpTo(index: number) {
    const target = reader.current?.querySelectorAll<HTMLElement>('[data-book-section]')[index];
    if (!target) return;
    target.focus({ preventScroll: true });
    target.scrollIntoView({ block: 'start' });
    setSection(index);
  }

  useLayoutEffect(() => {
    const scroller = page.current;
    const root = reader.current;
    if (!scroller || !root) return;
    const locateSection = () => {
      const top = root.querySelector('.people-tabs')?.getBoundingClientRect().bottom;
      if (!top) return;
      const headings = root.querySelectorAll('[data-book-section]');
      let at = 0;
      headings.forEach((el, i) => { if (el.getBoundingClientRect().top <= top + 12) at = i; });
      if (scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 1) {
        const focused = Array.from(headings).findIndex(el => el === document.activeElement);
        at = focused < 0 ? headings.length - 1 : focused;
      }
      setSection(at);
    };
    scroller.addEventListener('scroll', locateSection);
    return () => scroller.removeEventListener('scroll', locateSection);
  }, [uid]);

  return (
    <div className="people-page" data-open={!!detail}
      ref={node => { page.current = node?.closest<HTMLDivElement>('.page-content') ?? null; }}>
      <aside className="people-index" aria-label="人物索引">
        <header>
          <h2>人物索引</h2>
          {list.data && !list.err && <small>{num(list.data['总数'])} 人</small>}
          <Btn className="people-text-button" onClick={list.reload}>刷新</Btn>
        </header>
        <label className="people-search">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0zM15 15l6 6" /></svg>
          <Input value={kw} onChange={setKw} label="检索人物" placeholder="名字、昵称或 UID" />
        </label>
        <div ref={rows} className="people-rows" tabIndex={-1}>
        {list.loading ? (
          <Loading what="翻账本" />
        ) : list.err ? (
          <Err msg={list.err} />
        ) : (
          <>
            {人物.length ? (
              人物.map((p, i) => {
                const id = String(p['uid'] || '');
                const 名 = String(p['显示名'] || p['name'] || id);
                const relation = Number(p['is_master']) === 1 ? '主人' : pick<string>(p, 'relation') || '关系未记';
                return (
                  <button type="button" key={id || i} disabled={!id} aria-pressed={uid === id}
                    onClick={e => selectPerson(p, e?.currentTarget)}>
                    <span className="people-row-name"><b>{名}</b><time title="最近出现">{ts(p['last_seen_ms'])}</time></span>
                    <small>{relation}　·　UID {id}</small>
                    {p['note'] && <small className="people-note" title={String(p.note)}>{p.note}</small>}
                  </button>
                );
              })
            ) : (
              <p className="py-4 text-center text-mute">{kw ? '没搜到这个人。' : '账本还空着。'}</p>
            )}
          </>
        )}
        </div>
      </aside>
      {detail ? (
        <article key={uid} aria-label="人物档案" className="people-reader" ref={reader} tabIndex={-1}>
          <div className="people-return">
            <Btn className="people-text-button" onClick={() => selectPerson(null)}>返回列表</Btn>
            <small>{name}　·　UID {uid}</small>
          </div>
          <header className="people-head">
            <h2>{name}</h2><small>UID {uid}</small>
            <Btn className="people-text-button people-refresh" onClick={refresh}>刷新档案</Btn>
            <Btn className="people-close" onClick={() => selectPerson(null)}>合上档案</Btn>
          </header>
          {one.err ? (
            <Err msg={one.err} />
          ) : !data ? (
            <Loading what="翻阅档案" />
          ) : (
            <>
              <div className="people-meta">
                {person.name && <span>平台名：{person.name}</span>}
                {person.nickname && <span>群名片：{person.nickname}</span>}
                {person.call_name && <span>平时称呼：{person.call_name}</span>}
                {person.relation && <span>关系：{person.relation}</span>}
                {person.first_seen_ms && <span>初见 {ts(person.first_seen_ms)}</span>}
                <span>最近 {ts(person.last_seen_ms)}</span>
              </div>
              {book && (
                <nav aria-label="档案栏目" className="people-tabs">
                  {SECTIONS.map((title, i) => (
                    <button type="button" key={title} aria-current={i === section ? 'location' : undefined}
                      onClick={() => jumpTo(i)}>{title}</button>
                  ))}
                </nav>
              )}
              <PersonBook uid={uid} value={book} onChanged={refresh} />
              <div className="flex flex-wrap gap-2 border-t border-line pt-4">
                {Number(person.is_master) !== 1 && <Btn onClick={() => setStudyUid({ uid, name })}>学一学</Btn>}
                <Btn onClick={() => setEdit({ ...person, 显示名: name })}>改姓名 / 称呼 / 关系 / 备注</Btn>
                <Btn className="ml-auto" kind="danger" onClick={() => setDel({ ...person, 显示名: name })}>删除人物…</Btn>
              </div>
            </>
          )}
        </article>
      ) : <div className="people-empty">从索引选择一个人，同名时请核对 UID。</div>}

      {edit && (
        <EditDialog
          title={`改 ${String(edit['显示名'] || edit['name'] || edit['uid'])} 的基本资料 · UID ${edit.uid}`}
          onClose={() => setEdit(null)}
          onSave={async (v) => {
            const body = Object.fromEntries(Object.entries(v).filter(([key, value]) => value !== String(edit[key] ?? '')));
            if (Object.keys(body).length) await patch(String(edit['uid']), body, '改好了');
          }}
          fields={[
            { key: 'name', label: '姓名（平台名）', value: String(edit['name'] ?? '') },
            { key: 'call_name', label: '她平时怎么喊这人', value: String(edit['call_name'] ?? '') },
            { key: 'relation', label: '关系', value: String(edit['relation'] ?? '') },
            { key: 'note', label: '备注', value: String(edit['note'] ?? ''), area: true, rows: 3 },
          ]}
        />
      )}

      {del && (
        <Confirm
          question={`把 ${String(del['显示名'] || del['name'] || del['uid'])}（UID ${del.uid}）整条从账本里划掉？`}
          note="这个人的名字、称呼和当前档案都会删除。"
          yesLabel="整条删"
          onClose={() => setDel(null)}
          onYes={async () => {
            await api.del(`/people/${encodeURIComponent(String(del['uid']))}`);
            toast('划掉了', 'ok');
            if (String(detail?.['uid']) === String(del['uid'])) selectPerson(null);
            list.reload();
          }}
        />
      )}

      {studyUid && (
        <Confirm
          question={`让竹鸟专门学一学「${studyUid.name}」（UID ${studyUid.uid}）？`}
          note="她会参考这人的相关对话修订档案，会使用模型额度。"
          yesLabel="学"
          onClose={() => setStudyUid(null)}
          onYes={async () => {
            const got = await api.post<{ 档案修订?: number }>(`/people/${encodeURIComponent(studyUid.uid)}/study`, {});
            toast(`学完了：档案修订 ${got.档案修订 ?? 0} 条`, 'ok');
            refresh();
          }}
        />
      )}
    </div>
  );
}
