import { Card } from './ui';

type Item = { content: string; id?: string | null; version?: number | null; source?: string; column_name?: string; evidence_status: string; evidence: string; actor?: string };
export type ProfileView = { uid: string; scope: string; sections: { title: string; items: Item[] }[]; unresolved: Item[] };

function EvidenceItem({ item }: { item: Item }) {
  let quotes: { message_id: number; quote: string; where_key: string }[] = [];
  try { const data: unknown = JSON.parse(item.evidence); if (Array.isArray(data)) quotes = data; } catch { /* Unknown is not evidence. */ }
  return <div className="border-b border-line py-1 text-[12px]">
    <p className="whitespace-pre-wrap">{item.content}</p>
    <details className="text-mute"><summary>{item.id ? `${item.id} · v${item.version}` : item.source || '旧项'} · {item.evidence_status === 'management' ? '管理字段，不代表披露许可' : item.evidence_status === 'verified' ? '来源可核验，不保证推断正确' : '来源未知 / 待核'}</summary>
      <p>原账：{item.column_name || item.source}；操作方：{item.actor || '未知'}。纠正后的旧引文仅供溯源，不证明新内容。</p>
      {quotes.map((q, i) => <blockquote key={i}>消息 #{q.message_id} · {q.where_key}：{q.quote}</blockquote>)}
    </details>
  </div>;
}

export function ProfileOverview({ value, uid }: { value?: ProfileView | null; uid: string }) {
  if (!value || value.uid !== uid || value.scope !== 'management') return <Card title="七段画像"><p>画像尚未加载。</p></Card>;
  return <Card title="七段画像 · 管理视图">
    <p className="text-[12px] text-mute">实时整理原账，不复制事实；此处可见不代表可在其他会话披露。原四账与印象仍保留。</p>
    {value.sections.map((section) => <details key={`${uid}-${section.title}`} className="group/profile mt-2">
      <summary className="cursor-pointer list-none rounded focus-visible:outline focus-visible:outline-2 [&::-webkit-details-marker]:hidden"><h3 className="flex items-center justify-between gap-2 text-base font-semibold text-leaf">
        <span>{section.title}（{section.items.length}）</span>
        <span className="shrink-0 text-[12px] text-mute"><span className="group-open/profile:hidden">展开</span><span className="hidden group-open/profile:inline">收起</span></span>
      </h3></summary>
      {section.items.length ? section.items.map((item, i) => <EvidenceItem key={`${item.id || item.source}-${i}`} item={item} />) : <p className="text-[12px] text-mute">暂无可归类条目。</p>}
    </details>)}
    <details className="mt-3"><summary>待核 / 未分类（{value.unresolved.length}）</summary>
      <p className="text-[12px] text-mute">不是第八段，不自动当事实；来源、内容与分类的确定性分别判断。</p>
      {value.unresolved.map((item, i) => <EvidenceItem key={`${item.id || item.source}-${i}`} item={item} />)}
    </details>
  </Card>;
}
