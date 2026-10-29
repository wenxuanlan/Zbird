/** 主人：单独一栏。她在账本里给主人记的每一笔，都在这儿看、改、删。 */
import { useRef, useState } from 'react';
import { api, errText } from '../lib/api';
import { ProfileOverview } from '../components/ProfileOverview';
import StudyStatusCard, { statusTime } from '../components/StudyStatusCard';
import { Btn, Card, Confirm, EditDialog, Err, Loading, Tag, useLoad, useToast } from '../components/ui';
import { arr, cut, num, pick, ts } from '../lib/format';

type Person = Record<string, any>;

function OwnerStudy({ uid, refresh }: { uid: string; refresh: () => void }) {
  const history = useLoad(() => api.get<any>(`/owner/study?uid=${encodeURIComponent(uid)}`), [uid]);
  const [confirm, setConfirm] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const running = useRef(false);
  const [unknown, setUnknown] = useState(false);
  const run = async () => {
    if (running.current || confirm !== uid || unknown) return;
    const frozen = confirm;
    running.current = true; setBusy(true); setConfirm(null);
    try {
      const result = await api.post<any>('/owner/study', { uid: frozen, confirm: true });
      const uncertain = result.status === 'commit_unknown' || result.status === 'owner_pending';
      setUnknown(uncertain);
      setMessage(result.ok ? `已提交：${result.input_count} 条输入，范围 ${JSON.stringify(result.start)} → ${JSON.stringify(result.end)}` : `本次状态：${result.status}${uncertain ? '。请核验原请求；不要重试。' : ''}`);
      history.reload();
      if (result.ok) refresh();
    } catch (e) {
      setUnknown(true); setMessage(`请求结果未知：${errText(e)}。刷新记录并核验原请求，不自动重试。`);
    } finally { running.current = false; setBusy(false); }
  };
  const data = history.data;
  return <Card title="已提交的主人整理记录" extra={<Btn onClick={history.reload}>刷新记录</Btn>}>
    <p className="text-[12px] text-mute">仅主人私聊双方新消息，每次最多 {data?.page_limit ?? '配置上限'} 条；不含群聊、不回扫历史、不清空四账。只列最近20条成功收据，失败及未结算不在此列表；时间是提交参数记录，不保证自动计划。</p>
    <Btn disabled={busy || unknown || !data?.ok || data?.uid !== uid || data?.enabled !== true} onClick={() => setConfirm(uid)}>{busy ? '正在整理…' : '整理这一页新私聊'}</Btn>
    {history.loading ? <Loading what="读取整理记录" /> : history.err ? <Err msg={history.err} /> : !data?.ok ? <p>当前不可整理：{data?.status ?? '状态未知'}（不会回退全局整理）。</p> : <>
      {data.enabled !== true && <p>学习开关关闭。</p>}
      <div className="max-h-[68vh] overflow-auto break-words pr-2" tabIndex={0} role="region" aria-label="主人整理记录">{data.records?.length ? data.records.map((r: any) => <div key={r.batch_id} className="border-b border-line py-2 text-[12px]">{statusTime(r.committed_ms)} · {r.input_count}条 · {JSON.stringify(r.start)} → {JSON.stringify(r.end)}<p>产物：{JSON.stringify(r.products)}</p></div>) : <p>尚无此主人当前epoch的已提交记录。</p>}</div>
    </>}
    {message && <p role="status">{message}</p>}
    {confirm && <Confirm question="整理这一页主人私聊？" note="将调用模型并独立复审两次，成功后写入学习产物和增量游标。不会处理群聊或重写历史。" onClose={() => setConfirm(null)} onYes={run} />}
  </Card>;
}

function asItems(v: unknown): string[] {
  if (Array.isArray(v)) return v.map(String);
  const s = String(v ?? '').trim();
  if (!s) return [];
  try {
    const got = JSON.parse(s);
    return Array.isArray(got) ? got.map(String) : [s];
  } catch {
    return s.split(/[,，;；\n]/).map((x) => x.trim()).filter(Boolean);
  }
}

function editableItems(raw: unknown): string[] | null {
  if (typeof raw !== 'string') return null;
  try {
    const items: unknown = JSON.parse(raw);
    return Array.isArray(items) && items.every((x) => typeof x === 'string') ? items : null;
  } catch {
    return null;
  }
}

type ProfileEntry = { source_verified?: boolean; evidence_status?: 'verified' | 'unknown' | 'invalid'; id: string; version: number; uid: string; column_name: string; content: string; status: string; evidence: string; actor: string; previous_version: number | null; projection_id: number | null };
type ProfileHistory = { ok: boolean; uid: string; 历史: ProfileEntry[]; 当前: ProfileEntry[] };
type ItemEdit = { uid: string; field: string; index: number; expected_old: string; expected_snapshot: string; entry_id?: string; expected_version?: number };

function EntryEvidence({ entry }: { entry?: ProfileEntry }) {
  let quotes: { message_id: number; quote: string; where_key: string; full_hash: string }[] = [];
  try { const raw = JSON.parse(entry?.evidence ?? '[]'); if (Array.isArray(raw)) quotes = raw; } catch { /* Unknown is not evidence. */ }
  return <details className="text-[12px] text-mute">
    <summary>{entry ? `条目 ${entry.id} · v${entry.version} · ${entry.status}` : '来源未知（旧项未补证）'}</summary>
    {entry && <p>操作方：{entry.actor}；前版：{entry.previous_version ?? '无'}；来源状态：{entry.evidence_status === 'verified' && entry.source_verified === true ? '原始来源已核验' : entry.evidence_status === 'invalid' ? '来源已失效' : '未知（人工条目不补证）'}。人工修改不代表来源域授权。</p>}
    {quotes.length ? <><p>原始来源引文（纠正后仅作溯源，不代表引文支持新内容）：</p>{quotes.map((q, i) => <div key={i} className="whitespace-pre-wrap break-all">消息 #{q.message_id} · {q.where_key}<blockquote>{q.quote}</blockquote><p>hash：{q.full_hash}</p></div>)}</> : <p>没有可展示的逐条消息证据；不追认来源。</p>}
  </details>;
}

/** 四本账：她给主人记的四种小纸条 */
const LEDGERS: { key: string; label: string; hint: string }[] = [
  { key: 'traits', label: '她眼里主人', hint: '性格、习惯、脾气（最多 40 条）' },
  { key: 'facts', label: '他告诉你的事', hint: '主人自己说的事（最多 60 条）' },
  { key: 'topics', label: '聊过的话题', hint: '最近聊的，滚动的（20 条）' },
  { key: 'pending', label: '记着没说出口', hint: '她想跟主人说还没说的（12 条）' },
];

export default function Owner() {
  const toast = useToast();
  const list = useLoad(() => api.get<Record<string, any>>('/people?limit=50'), []);
  const [editNote, setEditNote] = useState(false);
  const [chapter, setChapter] = useState('画像');
  const [editItem, setEditItem] = useState<ItemEdit | null>(null);
  const editBusy = useRef(false);
  const [addItem, setAddItem] = useState<string>(''); // 哪本账在加
  const [delItem, setDelItem] = useState<{ field: string; item: string } | null>(null);

  const 人物: Person[] = arr<Person>(list.data?.['人物']);
  const master = 人物.find((p) => Number(p['is_master']) === 1) || null;
  const one = useLoad(
    () => (master ? api.get<Record<string, any>>(`/people/${encodeURIComponent(String(master['uid']))}`) : Promise.resolve(null)),
    [master ? String(master['uid']) : ''],
  );

  const profile = useLoad(
    () => master ? api.get<ProfileHistory>(`/people/${encodeURIComponent(String(master['uid']))}/profile-history`) : Promise.resolve(null),
    [master ? String(master['uid']) : ''],
  );
  const profileReady = profile.data?.ok === true && profile.data.uid === String(master?.['uid']) && !profile.loading && !profile.err;
  const currentEntries = profileReady ? profile.data!.当前 : [];
  const entryFor = (field: string, content: string, projectionId?: number) => {
    const matches = currentEntries.filter((e) => e.column_name === field && e.content === content && (projectionId === undefined || e.projection_id === projectionId));
    return matches.length === 1 ? matches[0] : undefined;
  };

  const unresolvedEntry = (field: string, content: string) => profileReady && !entryFor(field, content) && profile.data!.历史.some((e) => e.column_name === field && e.content === content);

  const patch = async (body: Record<string, unknown>, ok: string) => {
    try {
      await api.patch(`/people/${encodeURIComponent(String(master?.['uid']))}`, body);
      toast(ok, 'ok');
      list.reload();
      one.reload();
      profile.reload();
    } catch (e) {
      toast(errText(e), 'bad');
      throw e; // Keep the editing draft or confirmation open on failure.
    }
  };

  if (list.loading) return <Loading what="找主人" />;
  if (list.err) return <Err msg={list.err} />;
  if (!master)
    return (
      <div className="flex flex-col gap-3">
        <Card title="主人">
          <p className="text-mute">账本里还没有确认主人。请打开总览时间线上方的“初次指引”，填写并确认主人的 QQ 号与姓名。</p>
        </Card>
        <StudyStatusCard />
      </div>
    );

  const p = (one.data?.['人物'] as Person) || master;
  const 称呼 = String(one.data?.['显示名'] || p['call_name'] || p['name'] || master['uid']);
  const 印象 = arr<Record<string, any>>(one.data?.['印象']);
  const 短期 = arr<Record<string, any>>(one.data?.['短期']);
  const 说法 = String(one.data?.['她的说法'] || '');

  return (
    <div className="botanical-page space-y-6">
      <header className="page-intro"><p className="page-kicker">PRINCIPAL · 主人档案</p><h2>写给最重要的人</h2><p className="text-mute">主档案与章节分开阅读；每一笔记忆保留来源与纠正记录。</p></header>
      <Card
        title={`主人 · ${称呼}`}
        extra={
          <>
            {Number(p['is_master']) === 1 && <Tag tone="leaf">正主</Tag>}
            <Btn onClick={() => setEditNote(true)}>改称呼 / 关系 / 备注</Btn>
            <Btn onClick={() => { list.reload(); one.reload(); profile.reload(); }}>刷新</Btn>
          </>
        }
      >
        <div className="flex flex-wrap items-center gap-x-6 gap-y-1 text-[13px]">
          <span className="text-mute">uid：{String(p['uid'] || master['uid'])}</span>
          {pick<string>(p, 'relation') && <span>关系：{pick<string>(p, 'relation')}</span>}
          {pick<string>(p, 'note') && <span>备注：{cut(pick<string>(p, 'note'), 40)}</span>}
          {pick<number>(p, 'first_seen_ms', 'created_ms', 'first_ms') ? <span className="text-mute">初见 {ts(pick<number>(p, 'first_seen_ms', 'created_ms', 'first_ms'))}</span> : null}
          {pick<number>(p, 'last_seen_ms') ? <span className="text-mute">最近 {ts(pick<number>(p, 'last_seen_ms'))}</span> : null}
          <span className="text-mute">她记了 {num(p['印象条数'])} 条印象</span>
        </div>
        {说法 && <p className="mt-2 border-l-2 border-leaf-2 pl-2 text-[12px] text-mute">她这么说你：{cut(说法, 200)}</p>}
      </Card>

<div className="chapter-layout grid gap-6 lg:grid-cols-[220px_minmax(0,1fr)]">
        <aside className="chapter-nav"><p className="page-kicker">档案目录</p><nav aria-label="主人档案章节" className="flex flex-col gap-2">{['画像', '四本账', '印象与短期', '整理记录', '证据历史'].map((name, index) => <button type="button" key={name} aria-current={chapter === name ? 'page' : undefined} aria-controls={`owner-chapter-${index}`} onClick={() => setChapter(name)} className="border-b border-line px-3 py-3 text-left"><span className="mr-3 text-mute">0{index + 1}</span>{name}</button>)}</nav><p className="mt-4 text-sm text-mute">管理视图不代表跨会话披露许可。历史与当前画像分别阅读。</p></aside>
        <div className="chapter-workspace min-w-0">
          {one.loading ? <Loading what="读取主人档案" /> : one.err ? <Err msg={one.err} /> : null}
          <section id="owner-chapter-0" aria-label="画像" hidden={chapter !== '画像'} className="chapter-panel space-y-6">
      <ProfileOverview value={one.loading || one.err ? null : one.data?.['七段画像']} uid={String(master['uid'])} />
          </section>
          <section id="owner-chapter-1" aria-label="四本账" hidden={chapter !== '四本账'} className="chapter-panel space-y-6">
      <div className="space-y-6">
        {LEDGERS.map((L) => {
          const items = asItems(p[L.key]);
          const safeItems = editableItems(p[L.key]);
          const sameOwner = String(p['uid']) === String(master['uid']);
          const canEdit = safeItems !== null && sameOwner && profileReady;
          return (
            <Card key={`${master['uid']}-${L.key}`}>
              <details className="group/ledger">
                <summary className="cursor-pointer list-none rounded py-2 focus-visible:outline focus-visible:outline-2 [&::-webkit-details-marker]:hidden"><h3 className="flex items-center justify-between gap-2 text-base font-semibold text-leaf">
                  <span>{L.label}（{items.length}）</span>
                  <span className="shrink-0 text-[12px] font-normal text-mute"><span className="group-open/ledger:hidden">展开</span><span className="hidden group-open/ledger:inline">收起</span></span>
                </h3></summary>
                <div className="mb-2 flex justify-end"><Btn onClick={() => setAddItem(L.key)} title={L.hint}>记一笔</Btn></div>
              {!canEdit && <p className="text-[12px] text-mute">{!sameOwner ? '主人详情正在切换，请刷新后再编辑。' : !profileReady ? '证据状态尚未读取成功，请刷新后再编辑。' : '历史数据不是规范 JSON 字符串数组，暂不能逐条编辑（不会自动清洗）。'}</p>}
              <div className="flex flex-col gap-1">
                {items.length ? (
                  items.map((it, i) => (
                    <div key={i} className="flex items-start gap-2 border-b border-line pb-1 text-[13px] last:border-0">
                      <div className="min-w-0 flex-1 whitespace-pre-wrap">{it}{profileReady && (unresolvedEntry(L.key, it) ? <p className="text-[12px] text-mute">已有历史但当前证据失效或身份不唯一，请刷新核验；不会按未知旧项编辑。</p> : <EntryEvidence entry={entryFor(L.key, it)} />)}</div>
                      <Btn disabled={!canEdit || unresolvedEntry(L.key, it)} className="!px-1.5 !py-px text-[11px]" onClick={() => {
                        const entry = entryFor(L.key, it);
                        if (canEdit && !unresolvedEntry(L.key, it) && !editBusy.current) setEditItem({ uid: String(p['uid']), field: L.key, index: i, expected_old: it, expected_snapshot: p[L.key] as string, ...(entry ? { entry_id: entry.id, expected_version: entry.version } : {}) });
                      }}>改</Btn>
                      <Btn kind="danger" className="!px-1.5 !py-px text-[11px]" onClick={() => setDelItem({ field: L.key, item: it })}>
                        删
                      </Btn>
                    </div>
                  ))
                ) : (
                  <p className="py-2 text-center text-mute">还没记过。聊几天就有了。</p>
                )}
              </div>
              </details>
            </Card>
          );
        })}
      </div>


          </section>
          <section id="owner-chapter-2" aria-label="印象与短期" hidden={chapter !== '印象与短期'} className="chapter-panel space-y-6">
      <div className="space-y-6">
        <Card title={`她给主人记的印象（${印象.length}）`} extra={<Btn onClick={one.reload}>刷新</Btn>}>
          {印象.length ? (
            <div className="flex max-h-56 flex-col gap-1 overflow-auto text-[13px]">
              {印象.map((m, i) => (
                <div key={i} className="border-b border-line pb-1 last:border-0">
                  {cut(m['content'] ?? m['内容'], 120)}
                  <span className="ml-2 text-[11px] text-mute">{ts(m['ts_ms'])}</span>
                   {profileReady && <EntryEvidence entry={entryFor('impression', String(m['content'] ?? m['内容']), Number(m['id']))} />}
                </div>
              ))}
            </div>
          ) : (
            <p className="text-mute">还没有。</p>
          )}
        </Card>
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
      </div>


          </section>
          <section id="owner-chapter-3" aria-label="整理记录" hidden={chapter !== '整理记录'} className="chapter-panel space-y-6">
      <StudyStatusCard />
      <OwnerStudy key={String(master['uid'])} uid={String(master['uid'])} refresh={() => { list.reload(); one.reload(); profile.reload(); }} />
          </section>
          <section id="owner-chapter-4" aria-label="证据历史" hidden={chapter !== '证据历史'} className="chapter-panel space-y-6">
      <Card title="画像证据与纠正历史（仅审计）" extra={<Btn onClick={profile.reload}>刷新证据</Btn>}>
        <p className="text-[12px] text-mute">旧版本、撤销和完成记录仅供追溯，不代表当前画像；没有历史的旧项保持来源未知。</p>
        {profile.loading ? <Loading what="读取画像证据" /> : profile.err ? <Err msg={profile.err} /> : !profileReady ? <p>证据状态未知。</p> : profile.data!.历史.length ? (
          <div className="max-h-80 overflow-auto">{profile.data!.历史.map((entry) => <div key={`${entry.id}:${entry.version}`} className="border-b border-line py-2 text-[13px]">
            <p>{entry.column_name} · {entry.content}</p><EntryEvidence entry={entry} />
          </div>)}</div>
        ) : <p>暂无逐条证据或纠正记录；不自动为历史内容补证。</p>}
      </Card>


          </section>
        </div>
      </div>

      {editItem && (
        <EditDialog
          title={`改一笔：${LEDGERS.find((l) => l.key === editItem.field)?.label}`}
          hint="若账目已变化，请取消、刷新后重新选择；不会自动定位其它同文条目。"
          onClose={() => { if (!editBusy.current) setEditItem(null); }}
          onSave={async (v) => {
            if (editBusy.current) throw new Error('正在保存，请勿重复提交');
            const value = (v.value || '').trim();
            if (!value) throw new Error('新内容不能为空');
            const { uid, ...target } = editItem;
            editBusy.current = true;
            try {
              await api.patch(`/people/${encodeURIComponent(uid)}`, { replace_item: { ...target, value } });
              toast('改好了', 'ok');
              list.reload();
              one.reload();
              profile.reload();
            } finally {
              // Reject propagates to EditDialog: preserve its draft and frozen target.
              editBusy.current = false;
            }
          }}
          fields={[{ key: 'value', label: '内容', value: editItem.expected_old, area: true, rows: 3 }]}
        />
      )}

      {editNote && (
        <EditDialog
          title="改主人的称呼 / 关系 / 备注"
          onClose={() => setEditNote(false)}
          onSave={async (v) => {
            const body: Record<string, unknown> = {};
            if (v.call_name !== String(p['call_name'] ?? '')) body.call_name = v.call_name;
            if (v.relation !== String(p['relation'] ?? '')) body.relation = v.relation;
            if (v.note !== String(p['note'] ?? '')) body.note = v.note;
            if (!Object.keys(body).length) return;
            await patch(body, '改好了');
          }}
          fields={[
            { key: 'call_name', label: '她平时怎么喊你', value: String(p['call_name'] ?? '') },
            { key: 'relation', label: '关系', value: String(p['relation'] ?? '') },
            { key: 'note', label: '备注', value: String(p['note'] ?? ''), area: true, rows: 3 },
          ]}
        />
      )}

      {addItem && (
        <EditDialog
          title={`记一笔：${LEDGERS.find((l) => l.key === addItem)?.label}`}
          hint={LEDGERS.find((l) => l.key === addItem)?.hint}
          onClose={() => setAddItem('')}
          onSave={async (v) => {
            const t = (v['内容'] || '').trim();
            if (t) await patch({ [`加${addItem}`]: t }, '记下了');
          }}
          fields={[{ key: '内容', label: '写一句', value: '', area: true, rows: 3, placeholder: '一句话，写具体点她才记得住' }]}
        />
      )}

      {delItem && (
        <Confirm
          question={`把这笔从「${LEDGERS.find((l) => l.key === delItem.field)?.label}」里划掉？`}
          note={delItem.item}
          onClose={() => setDelItem(null)}
          onYes={async () => {
            await patch({ [`删${delItem.field}`]: delItem.item }, '划掉了');
          }}
        />
      )}
    </div>
  );
}
