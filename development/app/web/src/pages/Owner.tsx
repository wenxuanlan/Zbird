/** 主人档案、短期记忆与每日整理记录。 */
import { useLayoutEffect, useRef, useState } from 'react';
import { api, errText } from '../lib/api';
import { PersonBook } from '../components/PersonBook';
import StudyStatusCard from '../components/StudyStatusCard';
import { Btn, Card, EditDialog, Err, Loading, Tag, useLoad, useToast } from '../components/ui';
import { arr, cut, pick, ts } from '../lib/format';

type Person = Record<string, any>;

export default function Owner() {
  const toast = useToast();
  const list = useLoad(() => api.get<Record<string, any>>('/people?limit=50'), []);
  const [edit, setEdit] = useState<Person | null>(null);
  const [chapter, setChapter] = useState('当前档案');

  const 人物: Person[] = arr<Person>(list.data?.['人物']);
  const master = 人物.find((p) => Number(p['is_master']) === 1) || null;
  const one = useLoad(
    () => (master ? api.get<Record<string, any>>(`/people/${encodeURIComponent(String(master['uid']))}`) : Promise.resolve(null)),
    [master ? String(master['uid']) : ''],
  );

  const uid = String(master?.uid ?? '');
  const data = uid && one.data?.['人物']?.uid === uid && Number(one.data['人物'].is_master) === 1 ? one.data : null;
  const verified = data && !list.err && !one.err ? uid : '';
  // EditDialog 的快捷键可能握着旧的 onSave，即使如此也必须核对当前主人。
  const current = useRef('');
  useLayoutEffect(() => {
    current.current = verified;
    return () => { current.current = ''; };
  }, [verified]);

  const patch = async (target: string, body: Record<string, unknown>, ok: string) => {
    if (current.current !== target) throw Error('主人身份尚未确认或已变化，不能保存这份草稿。');
    try {
      await api.patch(`/people/${encodeURIComponent(target)}`, body);
      toast(ok, 'ok');
      list.reload();
      one.reload();
    } catch (e) {
      toast(errText(e), 'bad');
      throw e; // Keep the editing draft or confirmation open on failure.
    }
  };

  if (list.loading) return <Loading what="找主人" />;
  if (list.err && !master) return <Err msg={list.err} />;
  if (!master)
    return (
      <div className="flex flex-col gap-3">
        <Card title="主人">
          <p className="text-mute">账本里还没有确认主人。请打开总览时间线上方的“初次指引”，填写并确认主人的 QQ 号与姓名。</p>
        </Card>
        <StudyStatusCard />
      </div>
    );

  const p = data?.['人物'] || master;
  const 称呼 = String(data?.['显示名'] || p['call_name'] || p['name'] || uid);
  const 短期 = arr<Record<string, any>>(data?.['短期']);
  const refresh = () => { one.reload(); list.reload(); };
  const chapters = ['当前档案', '短期记忆', '整理记录'];

  return (
    <div className="botanical-page space-y-6">
      <header className="page-intro"><p className="page-kicker">PRINCIPAL · 主人档案</p><h2>写给最重要的人</h2><p className="text-mute">主档案与章节分开阅读；每一笔记忆保留来源与纠正记录。</p></header>
      {list.err && <Err msg={'主人身份重读失败，显示上次读取的资料：' + list.err} />}
      <Card
        title={`主人 · ${称呼}`}
        extra={
          <>
            {Number(p['is_master']) === 1 && <Tag tone="leaf">正主</Tag>}
            <Btn disabled={!verified} onClick={() => setEdit({ uid, name: p.name, call_name: p.call_name,
              relation: p.relation, note: p.note })}>改姓名 / 称呼 / 关系 / 备注</Btn>
            <Btn onClick={refresh}>刷新</Btn>
          </>
        }
      >
        <div className="flex flex-wrap items-center gap-x-6 gap-y-1 text-[13px]">
          <span className="text-mute">uid：{String(p['uid'] || master['uid'])}</span>
          {pick<string>(p, 'relation') && <span>关系：{pick<string>(p, 'relation')}</span>}
          {pick<string>(p, 'note') && <span>备注：{cut(pick<string>(p, 'note'), 40)}</span>}
          {pick<number>(p, 'first_seen_ms', 'created_ms', 'first_ms') ? <span className="text-mute">初见 {ts(pick<number>(p, 'first_seen_ms', 'created_ms', 'first_ms'))}</span> : null}
          {pick<number>(p, 'last_seen_ms') ? <span className="text-mute">最近 {ts(pick<number>(p, 'last_seen_ms'))}</span> : null}
        </div>
      </Card>

      <div className="chapter-layout grid gap-6 lg:grid-cols-[220px_minmax(0,1fr)]">
        <aside className="chapter-nav">
          <p className="page-kicker">档案目录</p>
          <nav aria-label="主人档案章节" className="flex flex-col gap-2">
            {chapters.map((name, index) => (
              <button type="button" key={name} aria-current={chapter === name ? 'page' : undefined}
                aria-controls={`owner-chapter-${index}`} onClick={() => setChapter(name)}
                className="border-b border-line px-3 py-3 text-left">
                <span className="mr-3 text-mute">0{index + 1}</span>{name}
              </button>
            ))}
          </nav>
          <p className="mt-4 text-sm text-mute">当前档案与人物账本同步。</p>
        </aside>
        <div className="chapter-workspace min-w-0">
          {one.err ? <Err msg={(data ? '档案重读失败，显示上次读取的资料：' : '') + one.err} />
            : !data && one.data ? <Err msg="主人身份与档案不符，请刷新。" /> : !data ? <Loading what="读取主人档案" /> : null}
          <section id="owner-chapter-0" aria-label="当前档案" hidden={chapter !== '当前档案'} className="chapter-panel space-y-6 [overflow-wrap:anywhere]">
            {data && <PersonBook key={uid} value={data['人物档案']} uid={uid} onChanged={refresh} />}
          </section>
          <section id="owner-chapter-1" aria-label="短期记忆" hidden={chapter !== '短期记忆'} className="chapter-panel space-y-6">
            <Card title={`跟主人的临时记忆（${短期.length}）`} extra={<span className="text-mute">会过期的短期上下文</span>}>
              {短期.length ? (
                <div className="flex max-h-56 flex-col gap-1 overflow-auto text-[12px]">
                  {短期.map((m, i) => (
                    <div key={i} className="border-b border-line pb-1 text-mute last:border-0">
                      {cut(m['content'] ?? m['text'] ?? m['内容'], 120)} · {ts(m['ts_ms'])}
                    </div>
                  ))}
                </div>
              ) : (
                <p className="text-mute">还没攒到。</p>
              )}
            </Card>
          </section>
          <section id="owner-chapter-2" aria-label="整理记录" hidden={chapter !== '整理记录'} className="chapter-panel space-y-6">
            <StudyStatusCard />
          </section>
        </div>
      </div>

      {edit && edit.uid === uid && (
        <EditDialog
          title={`改主人的姓名 / 称呼 / 关系 / 备注 · UID ${uid}`}
          onClose={() => setEdit(null)}
          onSave={async (v) => {
            const body = Object.fromEntries(Object.entries(v).filter(([key, value]) => value !== String(edit[key] ?? '')));
            if (!Object.keys(body).length) return;
            await patch(edit.uid, body, '改好了');
          }}
          fields={[
            { key: 'name', label: '姓名（平台名）', value: String(edit.name ?? '') },
            { key: 'call_name', label: '她平时怎么喊你', value: String(edit.call_name ?? '') },
            { key: 'relation', label: '关系', value: String(edit.relation ?? '') },
            { key: 'note', label: '备注', value: String(edit.note ?? ''), area: true, rows: 3 },
          ]}
        />
      )}
    </div>
  );
}
