/** 人物账本：每个跟她说过话的人一页账。改名字、加印象、翻账、整条删，都行。 */
import { useState } from 'react';
import { api, errText } from '../lib/api';
import { ProfileOverview } from '../components/ProfileOverview';
import { Btn, Card, Confirm, EditDialog, Err, Input, Loading, useLoad, useToast } from '../components/ui';
import { arr, cut, num, pick, ts } from '../lib/format';

type Person = Record<string, any>;

function asItems(v: unknown): string[] {
  if (Array.isArray(v)) return v.map(String);
  const s = String(v ?? '').trim();
  if (!s) return [];
  try {
    const got = JSON.parse(s);
    return Array.isArray(got) ? got.map(String) : [s];
  } catch {
    return [];
  }
}

const LEDGERS = [
  { key: 'traits', label: '她眼里这人' },
  { key: 'facts', label: '这人说过的事' },
  { key: 'topics', label: '聊过的话题' },
  { key: 'pending', label: '记着没说出口' },
];

export default function People() {
  const toast = useToast();
  const [kw, setKw] = useState('');
  const list = useLoad(() => api.get<Record<string, any>>(`/people?limit=300${kw ? `&keyword=${encodeURIComponent(kw)}` : ''}`), [kw]);
  const [edit, setEdit] = useState<Person | null>(null);
  const [impress, setImpress] = useState<Person | null>(null);
  const [del, setDel] = useState<Person | null>(null);
  const [detail, setDetail] = useState<Person | null>(null);
  const [studyUid, setStudyUid] = useState<{ uid: string; name: string } | null>(null);
  const one = useLoad(
    () => (detail ? api.get<Record<string, any>>(`/people/${encodeURIComponent(String(detail['uid']))}`) : Promise.resolve(null)),
    [detail ? String(detail['uid']) : ''],
  );
  const [delLedger, setDelLedger] = useState<{ uid: string; field: string; item: string; name: string } | null>(null);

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

  return (
    <div className="botanical-page space-y-6">
      <header className="page-intro"><p className="page-kicker">PERSONAE · 人物索引</p><h2>人物账本</h2><p className="text-mute">从姓名索引翻开一页档案；印象、往事与待说的话，分栏存放。</p></header>
      <div className="archive-layout grid gap-6 lg:grid-cols-[300px_minmax(0,1fr)]">
      <aside className="archive-index min-w-0">
      <Card
        title={`人物账本（${num(list.data?.['总数'])} 人）`}
        extra={
          <>
            <div className="w-full">
              <Input value={kw} onChange={setKw} label="检索人物" placeholder="按名字 / 昵称 / uid 搜…" />
            </div>
            <Btn onClick={list.reload}>刷新</Btn>
          </>
        }
      >
        {list.loading ? (
          <Loading what="翻账本" />
        ) : list.err ? (
          <Err msg={list.err} />
        ) : (
          <div className="flex max-h-[68vh] flex-col gap-1 overflow-auto">
            {人物.length ? (
              人物.map((p, i) => {
                const uid = String(p['uid'] || '');
                const 名 = String(p['显示名'] || p['name'] || uid);
                return (
                  <button type="button" key={`${uid}-${i}`} aria-pressed={String(detail?.['uid']) === uid} className="block w-full border-b border-line px-3 py-4 text-left" onClick={() => setDetail(p)}>
                    <span className="block text-leaf">{名}{Number(p['is_master']) === 1 ? '（主人）' : ''}</span>
                    <span className="mt-1 block text-xs text-mute">{pick<string>(p, 'relation') || '关系未记'} · {num(p['印象条数'])} 条印象</span>
                    <span className="mt-1 block truncate text-xs text-mute">{pick<string>(p, 'note') || uid}</span>
                    <span className="mt-1 block text-xs text-mute">最近 {ts(p['last_seen_ms'])}</span>
                  </button>
                );
              })
            ) : (
              <p className="py-4 text-center text-mute">{kw ? '没搜到这个人。' : '账本还空着。'}</p>
            )}
          </div>
        )}
      </Card>
      </aside>
      <div className="archive-reader min-w-0">
      {detail ? (
        <article aria-label="人物档案" className="space-y-5">
          <header className="border-b border-line pb-4"><p className="page-kicker">档案 / {String(detail['uid'])}</p><h2>{String(detail['显示名'] || detail['name'] || detail['uid'])}</h2>
            <div className="mt-3 flex flex-wrap gap-2">
              <Btn onClick={() => setImpress(detail)}>加印象</Btn>
              {Number(detail['is_master']) !== 1 && <Btn onClick={() => setStudyUid({ uid: String(detail['uid']), name: String(detail['显示名'] || detail['name'] || detail['uid']) })}>学一学</Btn>}
              <Btn onClick={() => setEdit(detail)}>改名字 / 关系 / 备注</Btn>
              <Btn kind="danger" onClick={() => setDel(detail)}>删除人物…</Btn>
              <Btn onClick={() => setDetail(null)}>合上档案</Btn>
            </div>
          </header>
          {one.loading ? (
            <Loading what="翻账" />
          ) : one.err ? (
            <Err msg={one.err} />
          ) : (
            <div className="flex flex-col gap-3">
              <div className="flex flex-wrap gap-x-6 gap-y-1 text-[12px] text-mute">
                <span>uid：{String(detail['uid'])}</span>
                {pick<string>(detail, 'nickname') && <span>群名片：{pick<string>(detail, 'nickname')}</span>}
                {pick<number>(detail, 'first_seen_ms', 'created_ms') ? <span>初见 {ts(pick<number>(detail, 'first_seen_ms', 'created_ms'))}</span> : null}
                <span>最近 {ts(detail['last_seen_ms'])}</span>
              </div>
              {String(one.data?.['她的说法'] || '') && (
                <p className="border-l-2 border-leaf-2 pl-2 text-[12px] text-mute">她这么说这人：{cut(one.data?.['她的说法'], 200)}</p>
              )}
              <ProfileOverview value={one.loading || one.err ? null : one.data?.['七段画像']} uid={String(detail['uid'])} onChanged={() => { one.reload(); list.reload(); }} />
              <div className="grid gap-3 lg:grid-cols-2">
                {LEDGERS.map((L) => {
                  const p2 = (one.data?.['人物'] as Person) || detail;
                  const items = asItems(p2[L.key]);
                  return (
                    <Card key={`${detail['uid']}-${L.key}`} className="self-start">
                      <details className="group/ledger">
                        <summary className="cursor-pointer list-none rounded py-2 focus-visible:outline focus-visible:outline-2 [&::-webkit-details-marker]:hidden"><h3 className="flex items-center justify-between gap-2 text-base font-semibold text-leaf">
                          <span>{L.label}（{items.length}）</span>
                          <span className="shrink-0 text-[12px] font-normal text-mute"><span className="group-open/ledger:hidden">展开</span><span className="hidden group-open/ledger:inline">收起</span></span>
                        </h3></summary>
                      <div className="flex flex-col gap-1">
                        {items.length ? (
                          items.map((it, i) => (
                            <div key={i} className="flex items-start gap-2 border-b border-line pb-1 text-[12px] last:border-0">
                              <span className="min-w-0 flex-1 whitespace-pre-wrap">{it}</span>
                              <Btn kind="danger" className="!px-1.5 !py-px text-[11px]" onClick={() => setDelLedger({ uid: String(detail['uid']), field: L.key, item: it, name: String(detail['显示名'] || detail['name'] || '') })}>
                                删
                              </Btn>
                            </div>
                          ))
                        ) : (
                          <p className="text-mute">还没记过。</p>
                        )}
                      </div>
                      </details>
                    </Card>
                  );
                })}
              </div>

            </div>
          )}
        </article>
      ) : <div className="py-16 text-center text-mute"><p className="page-kicker">人物档案阅览处</p><h2>从索引选择一个人</h2><p>在这里并排翻阅画像与四本账。</p></div>}

      </div>
      </div>

      {edit && (
        <EditDialog
          title={`改 ${String(edit['显示名'] || edit['name'] || edit['uid'])} 的名字`}
          onClose={() => setEdit(null)}
          onSave={async (v) => {
            await patch(String(edit['uid']), { call_name: v.call_name, relation: v.relation, note: v.note }, '改好了');
          }}
          fields={[
            { key: 'call_name', label: '她平时怎么喊这人', value: String(edit['call_name'] ?? '') },
            { key: 'relation', label: '关系', value: String(edit['relation'] ?? '') },
            { key: 'note', label: '备注', value: String(edit['note'] ?? ''), area: true, rows: 3 },
          ]}
        />
      )}

      {impress && (
        <EditDialog
          title={`给 ${String(impress['显示名'] || impress['name'] || impress['uid'])} 记一笔印象`}
          hint='类型选「承诺」就是「说好了要做的事」，她会一直记着'
          onClose={() => setImpress(null)}
          onSave={async (v) => {
            const t = (v['内容'] || '').trim();
            if (!t) return;
            await api.post('/impressions', { 内容: t, 谁: String(impress['uid']), 类型: v['类型'] || '印象' });
            toast('记下了', 'ok');
            list.reload();
          }}
          fields={[
            { key: '内容', label: '写一句', value: '', area: true, rows: 3, placeholder: '一句话，写具体点她才记得住' },
            { key: '类型', label: '类型（印象 / 承诺）', value: '印象' },
          ]}
        />
      )}

      {del && (
        <Confirm
          question={`把 ${String(del['显示名'] || del['name'] || del['uid'])} 整条从账本里划掉？`}
          note="这个人的名字、称呼、账全没了。印象单列的还在印象页。删了就找不回来。"
          yesLabel="整条删"
          onClose={() => setDel(null)}
          onYes={async () => {
            await api.del(`/people/${encodeURIComponent(String(del['uid']))}`);
            toast('划掉了', 'ok');
            if (String(detail?.['uid']) === String(del['uid'])) setDetail(null);
            list.reload();
          }}
        />
      )}


      {delLedger && (
        <Confirm
          question={`把这笔从「${delLedger.name}」的账里划掉？`}
          note={delLedger.item}
          onClose={() => setDelLedger(null)}
          onYes={async () => {
            await patch(delLedger.uid, { [`删${delLedger.field}`]: delLedger.item }, '划掉了');
          }}
        />
      )}

      {studyUid && (
        <Confirm
          question={`让竹鸟专门学一学「${studyUid.name}」？`}
          note="她会参考这人的近期相关对话，整理有依据的新印象，不会新增档案。要花一点模型时间。"
          yesLabel="学"
          onClose={() => setStudyUid(null)}
          onYes={async () => {
            const got = await api.post<Record<string, any>>(`/people/${studyUid.uid}/study`, {});
            toast(`学完了：新增 ${Number(got['新增'] || 0)} 条印象`, 'ok');
            list.reload();
          }}
        />
      )}
    </div>
  );
}
