/** 群事件：群里发生的事。还没攒到就是空的，不是坏了（1.0 手册原话）。 */
import { useState } from 'react';
import { api } from '../lib/api';
import StudyStatusCard from '../components/StudyStatusCard';
import { Btn,Card,Confirm,EditDialog,Err,Loading,Tag,useLoad,useToast } from '../components/ui';
import { arr,cut,num,pick,ts,whereLabel } from '../lib/format';

export default function GroupEvents() {
  const toast=useToast();
  const [edit,setEdit]=useState<Record<string,any>|null>(null);
  const [del,setDel]=useState<Record<string,any>|null>(null);
  const list=useLoad(() => api.get<Record<string,any>>('/group-events?limit=500'),[]);
  // 本页刷新同时重读群事件与整理状态，避免只刷新其中一边。
  const [studyTick,setStudyTick]=useState(0);
  const 全部刷新=()=>{list.reload();setStudyTick((t)=>t+1);};
  const 列表=arr<Record<string,any>>(list.data?.['列表']);

  return (
    <>
      <header className="chapter-intro">
        <p className="eyebrow">翠竹手札 · 群中纪事</p>
        <p>按记录翻阅群里发生的事，时间、群号与在场状态随正文一起保留。</p>
      </header>
      <div className="editorial-layout">
        <div className="editorial-main">
          <Card
            title={`群事件（${num(列表.length)} 条）`}

          >
            {list.loading? (
              <Loading what="翻群事件" />
            ):list.err? (
              <Err msg={list.err} />
            ):列表.length? (
              <div className="flex max-h-[72vh] flex-col overflow-auto">
                {列表.map((m) => (
                  <div key={m['id']} className="flex flex-wrap items-start gap-3 border-b border-line py-5 text-[13px] last:border-0">
                    <span className="w-24 shrink-0 text-mute">{ts(pick<number>(m,'ts_ms'))}</span>
                    <span className="w-40 shrink-0 truncate text-mute" title={String(m['group_id']||'')}>
                      {whereLabel(`group:${m['group_id']??''}`)}
                    </span>
                    <span className="min-w-0 flex-1 whitespace-pre-wrap">{cut(pick(m,'event','事件'),200)}</span>
                    {pick(m,'present')!==undefined&&(
                      <Tag tone={String(m['present'])==='True'||m['present']===true? 'ok':'plain'}>{String(m['present'])==='True'||m['present']===true? '在场':'没在场'}</Tag>
                    )}
                    <Btn className="shrink-0 !px-1.5 !py-px text-[11px]" onClick={() => setEdit(m)}>改</Btn>
                    <Btn kind="danger" className="shrink-0 !px-1.5 !py-px text-[11px]" onClick={() => setDel(m)}>删</Btn>
                  </div>
                ))}
              </div>
            ):(
              <p className="py-6 text-center text-mute">还没攒到群事件——空的不是坏了。等群里再热闹几天就有。</p>
            )}
          </Card>
        </div>
        <aside className="editorial-aside">
          <section className="section-index">
            <h2>阅读索引</h2><p>记录 {num(列表.length)} 条</p><Btn onClick={全部刷新}>刷新</Btn><p className="text-mute">刷新会同时重读群事件与整理状态。编辑只改事件正文，不改变群号、时间或在场状态。删除前仍需确认。</p>
          </section>
          <StudyStatusCard refreshKey={studyTick} onReload={list.reload} />
        </aside>
      </div>
      {edit&&(
        <EditDialog
          title="改这条群事件"
          onClose={() => setEdit(null)}
          onSave={async (v) => {
            const text=(v['事件']||'').trim();
            if(!text) throw new Error('事件内容不能为空');
            if(Array.from(text).length>800) throw new Error('事件内容不能超过 800 字');
            await api.put(`/group-events/${edit['id']}`,{ 事件: text });
            toast('改好了','ok');
            list.reload();
          }}
          fields={[{
            key: '事件',label: '事件正文',value: String(pick(edit,'event','事件')??''),
            area: true,rows: 8,hint: '最多 800 字；只改正文，群号、时间及在场状态不变',
          }]}
        />
      )}
      {del&&(
        <Confirm
          question="把这条群事件删了？删了就找不回来了。"
          note={cut(pick(del,'event','事件'),120)}
          onClose={() => setDel(null)}
          onYes={async () => {
            await api.del(`/group-events/${del['id']}`);
            toast('删了','ok');
            list.reload();
          }}
        />
      )}
    </>
  );
}
