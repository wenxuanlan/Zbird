/** 她的日记：她每天写给自己看的。一条一行，能补一条，能删。 */
import { useState } from 'react';
import { api } from '../lib/api';
import { Btn,Card,Confirm,EditDialog,Err,Input,Loading,Tag,useLoad,useToast } from '../components/ui';
import { arr,cut,num,pick,ts } from '../lib/format';

export default function Diary() {
  const toast=useToast();
  const [kw,setKw]=useState('');
  const list=useLoad(() => api.get<Record<string,any>>(`/diary?limit=300${kw? `&keyword=${encodeURIComponent(kw)}`:''}`),[kw]);
  const [add,setAdd]=useState(false);
  const [edit,setEdit]=useState<Record<string,any>|null>(null);
  const [del,setDel]=useState<Record<string,any>|null>(null);

  const 列表=arr<Record<string,any>>(list.data?.['列表']);
  const 心情=arr<unknown>(list.data?.['心情']);

  return (
    <>
      <header className="chapter-intro">
        <p className="eyebrow">翠竹手札 · 日记册</p>
        <p>循时间阅读她的自述；检索、补记与心情词留在页边。</p>
      </header>
      <div className="editorial-layout">
        <div className="editorial-main">
          <Card
            title={`她的日记（${num(列表.length)} 篇）`}

          >
            {list.loading? (
              <Loading what="翻日记" />
            ):list.err? (
              <Err msg={list.err} />
            ):(
              <div className="flex flex-col gap-6 max-h-[68vh] overflow-auto min-w-0 break-words pr-2" tabIndex={0} role="region" aria-label="她的日记列表，可上下滚动查看">
                {列表.length? (
                  列表.map((d,i) => (
                    <div key={String(d.id??i)} className="border-b border-line py-1.5 text-[13px] last:border-0">
                      <div className="flex items-center gap-2">
                        <span className="text-mute">{ts(pick<number>(d,'ts_ms','time_ms','day_ms'))}</span>
                        {pick<string>(d,'mood','心情')&&<Tag tone="leaf">{pick<string>(d,'mood','心情')}</Tag>}
                        <span className="flex-1" />
                        <Btn className="!px-1.5 !py-px text-[11px]" onClick={() => setEdit(d)}>
                          改
                        </Btn>
                        <Btn kind="danger" className="!px-1.5 !py-px text-[11px]" onClick={() => setDel(d)}>
                          删
                        </Btn>
                      </div>
                      <p className="mt-3 whitespace-pre-wrap leading-8">{String(pick(d,'text','content','内容')??'')}</p>
                    </div>
                  ))
                ):(
                  <p className="py-4 text-center text-mute">还没写过。她每天收工的时候自己会写。</p>
                )}
              </div>
            )}
          </Card>

        </div>
        <aside className="editorial-aside">
          <section className="section-index">
            <h2>检索与补记</h2>
            <div className="w-56">
              <Input value={kw} onChange={setKw} placeholder="搜日记内容…" />
            </div>
            <Btn kind="primary" onClick={() => setAdd(true)}>
              替她补一篇
            </Btn>
            <Btn onClick={list.reload}>刷新</Btn>
          </section>      {心情.length>0&&(
            <p className="text-[11px] text-mute">她用过的心情词：{心情.map(String).join('、')}</p>
          )}</aside>
      </div>
      {add&&(
        <EditDialog
          title="替她补一篇日记"
          hint="补的算今天的；她写的别乱删，删了就真没了"
          onClose={() => setAdd(false)}
          onSave={async (v) => {
            const t=(v['内容']||'').trim();
            if(!t) return;
            await api.post('/diary',{ 内容: t,心情: v['心情'] });
            toast('写上了','ok');
            list.reload();
          }}
          fields={[
            { key: '内容',label: '写什么',value: '',area: true,rows: 8,placeholder: '用她的口气写……' },
            { key: '心情',label: '今天心情',value: '' },
          ]}
        />
      )}

      {edit&&(
        <EditDialog
          title="改这篇日记"
          hint="改完就落下去了；真要大改不如删了重写"
          onClose={() => setEdit(null)}
          onSave={async (v) => {
            const t=(v['内容']||'').trim();
            if(!t) return;
            await api.put(`/diary/${num(pick(edit,'id','did'))}`,{ 内容: t,心情: v['心情'] });
            toast('改好了','ok');
            list.reload();
          }}
          fields={[
            { key: '内容',label: '写什么',value: String(pick(edit,'text','content','内容')??''),area: true,rows: 8 },
            { key: '心情',label: '今天心情',value: String(pick(edit,'mood','心情')??'') },
          ]}
        />
      )}

      {del&&(
        <Confirm
          question="把这篇日记删了？删了就找不回来了。"
          note={cut(pick(del,'text','content','内容'),120)}
          onClose={() => setDel(null)}
          onYes={async () => {
            await api.del(`/diary/${num(pick(del,'id','did'))}`);
            toast('删了','ok');
            list.reload();
          }}
        />
      )}
    </>
  );
}
