import { useEffect, useRef, useState } from 'react';
import { api, errText } from '../lib/api';
import { Btn, Card, Confirm, Err, useToast } from './ui';
import { PROFILE_SECTIONS } from '../lib/profileSections';

type Item = { content: string; id?: string | null; version?: number | null; source?: string; column_name?: string; projection_id?: number | null; recorded_date?: string | null; evidence_status: string; evidence: string; actor?: string };

function deleteField(item: Item) {
  const fields = [item.column_name, item.source];
  if (fields.some((field) => ['name', 'nickname', 'call_name', 'relation'].includes(field || ''))) return undefined;
  return fields.find((field) => ['traits', 'facts', 'topics', 'pending'].includes(field || '') || (field === 'impression' && Number.isSafeInteger(item.projection_id) && item.projection_id! > 0));
}
export type ProfileView = { uid: string; scope: string; sections: { title: string; items: Item[] }[]; unresolved?: Item[] };

function EvidenceItem({ item, onDelete, busy }: { item: Item; onDelete: () => void; busy: boolean }) {
  let quotes: { message_id: number; quote: string; where_key: string }[] = [];
  try { const data: unknown = JSON.parse(item.evidence); if (Array.isArray(data)) quotes = data; } catch { /* Unknown is not evidence. */ }
  return <div className="border-b border-line py-1 text-[12px]">
    <div className="flex items-start gap-2"><p className="min-w-0 flex-1 whitespace-pre-wrap">{item.content}</p>
      {deleteField(item) && <Btn kind="danger" disabled={busy} className="!px-1.5 !py-px text-[11px]" onClick={onDelete}>删除</Btn>}
    </div>
    {![item.column_name, item.source].some((field) => ['name', 'nickname', 'call_name', 'relation'].includes(field || '')) && <p className="text-[11px] text-mute">{item.recorded_date ? `记录于 ${item.recorded_date}` : '记录日期未知'}</p>}
    <details className="text-mute"><summary>{item.id ? `${item.id} · v${item.version}` : item.source || '旧项'} · {item.evidence_status === 'management' ? '管理字段，不代表披露许可' : item.evidence_status === 'verified' ? '来源可核验，不保证推断正确' : '来源未知 / 待核'}</summary>
      <p>原账：{item.column_name || item.source}；操作方：{item.actor || '未知'}。纠正后的旧引文仅供溯源，不证明新内容。</p>
      {quotes.map((q, i) => <blockquote key={i}>消息 #{q.message_id} · {q.where_key}：{q.quote}</blockquote>)}
    </details>
  </div>;
}

export function ProfileOverview({ value, uid, onChanged }: { value?: ProfileView | null; uid: string; onChanged?: () => void }) {
  const toast = useToast();
  const [target, setTarget] = useState<{ uid: string; item: Item } | null>(null);
  const [busy, setBusy] = useState(false);
  const running = useRef(false);
  const currentUid = useRef(uid);
  currentUid.current = uid;
  useEffect(() => { setTarget(null); }, [uid]);
  const remove = async () => {
    if (running.current) throw new Error('正在删除，请勿重复提交');
    if (!target || target.uid !== currentUid.current) throw new Error('人物已切换，请重新选择条目');
    const field = deleteField(target.item);
    if (!field) throw new Error('条目没有可删除的原账地址');
    running.current = true; setBusy(true);
    try {
      if (field === 'impression') await api.del(`/impressions/${target.item.projection_id}`);
      else await api.patch(`/people/${encodeURIComponent(target.uid)}`, { [`删${field}`]: target.item.content });
      toast('划掉了', 'ok');
      onChanged?.();
    } catch (e) {
      toast(errText(e), 'bad');
      throw e;
    } finally { running.current = false; setBusy(false); }
  };
  if (!value || value.uid !== uid || value.scope !== 'management') return <Card title="七段画像"><p>画像尚未加载。</p></Card>;
  return <Card title="七段画像 · 管理视图">
    <p className="text-[12px] text-mute">实时整理原账，不复制事实；此处可见不代表可在其他会话披露。原四账与印象仍保留。</p>
    {!!value.unresolved?.length && <Err msg="资料分类数据尚未完成，请刷新或完成整理" />}
    {PROFILE_SECTIONS.map((title) => ({ title, items: value.sections.find((section) => section.title === title)?.items || [] })).map((section) => <details key={`${uid}-${section.title}`} className="group/profile mt-2">
      <summary className="cursor-pointer list-none rounded focus-visible:outline focus-visible:outline-2 [&::-webkit-details-marker]:hidden"><h3 className="flex items-center justify-between gap-2 text-base font-semibold text-leaf">
        <span>{section.title}（{section.items.length}）</span>
        <span className="shrink-0 text-[12px] text-mute"><span className="group-open/profile:hidden">展开</span><span className="hidden group-open/profile:inline">收起</span></span>
      </h3></summary>
      {section.items.length ? section.items.map((item, i) => <EvidenceItem key={`${item.id || item.source}-${i}`} item={item} busy={busy} onDelete={() => { if (!running.current) setTarget({ uid, item: { ...item } }); }} />) : <p className="text-[12px] text-mute">暂无可归类条目。</p>}
    </details>)}
    {target && target.uid === uid && <Confirm question={`删除「${target.uid}」的这条记忆？`} note={target.item.content} onClose={() => { if (!running.current) setTarget(null); }} onYes={remove} />}
  </Card>;
}
