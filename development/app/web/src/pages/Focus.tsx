import { useState } from 'react';
import { Btn, Card, Err, Loading, useLoad } from '../components/ui';
import { api } from '../lib/api';
import { cut, ts } from '../lib/format';
import type { Intention, Page } from './Intentions';
import { ObservationList } from './Observations';
import './Focus.css';

function RecentIdea({ item, refresh }: { item: Intention; refresh: number }) {
  const [open, setOpen] = useState(false);
  // spec.at 是原始约定，已消费或已推进的条件只看现行排期。
  const due = item.conditions.flatMap(c =>
    (c.kind === 'time' || c.kind === 'absence') && c.next_due_ms != null ? [c.next_due_ms] : []);
  const spaces = item.links.filter(l => l.kind === 'space');
  return <li>
    <div className="focus-row">
      {item.title && <strong>{item.title}</strong>}
      <span className="focus-meta">{ts(item.updated_ms)} 修订</span>
      <a href={'#intentions?id=' + encodeURIComponent(item.id)}
        aria-label={'查看并编辑：' + cut(item.title || item.body, 48)}>查看与编辑 →</a>
    </div>
    <p className="focus-body">{cut(item.body, 240)}</p>
    <div className="focus-row focus-meta">
      <span>{due.length ? '下次自约 ' + new Date(Math.min(...due)).toLocaleString('zh-CN', { hour12: false }) : '暂无下次自约'}</span>
      {spaces.map((s, i) => <a key={i} href={'#spaces?id=' + encodeURIComponent(s.ref)}>作品：{s.ref}</a>)}
      <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}>{open ? '收起观察' : '近期观察'}</button>
    </div>
    {open && <ObservationList item={item} compact refresh={refresh} />}
  </li>;
}

export default function Focus({ onRefresh }: { onRefresh: () => void }) {
  const [refresh, setRefresh] = useState(0);
  const list = useLoad(() => api.get<Page>('/intentions?state=active&limit=3'));
  const recent = list.data?.items.slice(0, 3);
  return <Card title="她在关心什么" className="focus-recent" extra={<>
    <a href="#intentions">全部想法 →</a>
    <Btn onClick={() => { list.reload(); onRefresh(); setRefresh(n => n + 1); }}>刷新近况</Btn>
  </>}>
    {list.loading ? <Loading what="读想法" /> : list.err ? <Err msg={list.err} /> : !recent?.length ?
      <p className="text-mute">没有进行中的想法。<a href="#intentions?id=new">新增意向</a></p> : <>
        <p className="focus-meta">进行中 {list.data?.total} 条 · 按创建时间取最近 {recent.length} 条</p>
        <ul>{recent.map(item => <RecentIdea key={item.id + ':' + item.revision} item={item} refresh={refresh} />)}</ul>
      </>}
  </Card>;
}
