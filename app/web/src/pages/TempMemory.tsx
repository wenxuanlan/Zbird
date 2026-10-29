/** 临时记忆：短期上下文，默认 180 分钟没动静就淡掉。也能试想她会想起什么。 */
import { useRef,useState } from 'react';
import { api,errText } from '../lib/api';
import { Btn,Card,Confirm,EditDialog,Err,Input,Loading,Stat,Tag,useLoad,useToast } from '../components/ui';
import { arr,cut,num,pick,ts } from '../lib/format';

export default function TempMemory() {
  const toast=useToast();
  const [where,setWhere]=useState('');
  const short=useLoad(() => api.get<Record<string,any>>(`/memory/short?limit=300${where? `&where=${encodeURIComponent(where)}`:''}`),[where]);
  const quality=useLoad(() => api.get<Record<string,any>>('/memory/quality'),[]);
  const [recallWhere,setRecallWhere]=useState('');
  const [recallQ,setRecallQ]=useState('');
  const [recall,setRecall]=useState<Record<string,any>|null>(null);
  const [recallBusy,setRecallBusy]=useState(false);
  const recallGeneration=useRef(0);
  const [editing,setEditing]=useState<Record<string,any>|null>(null);
  const [del,setDel]=useState<Record<string,any>|null>(null);
  const [tidy,setTidy]=useState(false);

  const 列表=arr<Record<string,any>>(short.data?.['列表']);

  const 试想=async () => {
    if(!recallWhere.trim()) return toast('请填写场合：group:群号 或 private:账号','bad');
    const generation=++recallGeneration.current;
    setRecallBusy(true);
    try {
      const q=recallQ.trim();
      const got=await api.get<Record<string,any>>(
        `/memory/recall?where=${encodeURIComponent(recallWhere.trim())}&limit=6${q? `&q=${encodeURIComponent(q)}`:''}`,
      );
      if(generation===recallGeneration.current) setRecall(got);
    } catch(e) {
      toast(errText(e),'bad');
    } finally {
      setRecallBusy(false);
    }
  };

  return (
    <>
      <header className="chapter-intro">
        <p className="eyebrow">翠竹手札 · 短期记忆</p>
        <p>阅读最近上下文，按场合缩小范围；召回实验与记忆正文分列，避免把试想当作修改。</p>
      </header>
      <div className="editorial-layout">
        <div className="editorial-main">

          <Card
            title="临时记忆（跨会话，最新的在前）"

          >
            {short.loading? (
              <Loading what="翻临时记忆" />
            ):short.err? (
              <Err msg={short.err} />
            ):(
              <div className="flex max-h-[52vh] flex-col overflow-auto">
                {列表.length? (
                  列表.map((m,i) => (
                    <div key={i} className="flex flex-wrap items-start gap-3 border-b border-line py-4 text-[13px] last:border-0">
                      <span className="w-16 shrink-0 text-mute">{ts(pick<number>(m,'ts_ms'))}</span>
                      <span className="w-40 shrink-0 truncate text-[11px] text-mute" title={String(m['where_key']||'')}>
                        {String(m['where_key']||'—')}
                      </span>
                      <span className="min-w-0 flex-1 whitespace-pre-wrap">{cut(pick(m,'content','text','内容'),200)}</span>
                      <Btn className="!px-1.5 !py-px text-[11px]" onClick={() => setEditing(m)}>改</Btn>
                      <Btn kind="danger" className="!px-1.5 !py-px text-[11px]" onClick={() => setDel(m)}>
                        删
                      </Btn>
                    </div>
                  ))
                ):(
                  <p className="py-4 text-center text-mute">还没攒到。聊几天就有了。</p>
                )}
              </div>
            )}
          </Card>

        </div>
        <aside className="editorial-aside">
          <div className="flex flex-col gap-4">
            <Stat label="临时记忆条数" value={num(列表.length)} hint="180 分钟没动静会自己淡掉" />
            <Stat label="质量检查" value={quality.data? String(quality.data['总结']??quality.data['结论']??'已出'):'—'} hint="点「收拾」见详情" />
          </div>
          <section className="section-index">
            <h2>场合筛选</h2>
            <div className="w-56">
              <Input value={where} onChange={setWhere} placeholder="只看某个场合：group:xxx / private:xxx" />
            </div>
            <Btn onClick={short.reload}>刷新</Btn>
            <Btn onClick={() => setTidy(true)}>收拾一下</Btn>
          </section>
        </aside>
      </div>
      <Card title="她会想起什么？（试一下）" extra={<span className="text-mute">填了「想什么」就走完整召回（关键词+语义向量）；只填场合就顺着印象想——主人能直接看见她的记忆抓没抓对</span>}>
        <div className="flex flex-wrap items-center gap-2">
          <div className="w-72">
            <Input value={recallWhere} onChange={setRecallWhere} placeholder="场合：group:群号 / private:账号" />
          </div>
          <div className="w-80">
            <Input value={recallQ} onChange={setRecallQ} placeholder="想什么（选填）：比如 周末吃火锅 之约" />
          </div>
          <Btn kind="primary" disabled={recallBusy} onClick={() => void 试想()}>
            {recallBusy? '想着…':'试一下'}
          </Btn>
        </div>
        {recall&&(
          <div className="mt-3 flex flex-col gap-1 max-h-[68vh] overflow-auto min-w-0 break-words pr-2" tabIndex={0} role="region" aria-label="召回结果列表，可上下滚动查看">
            <p className="text-[12px] text-mute">
              场合：{String(recall['场合'])}
              {recall['试想']? ` · 试想：${String(recall['试想'])}`:''} · 她的印象：{cut(recall['印象'],80)} · 在场的人：{String(recall['在场的人']||'—')}
            </p>
            {num(recall['条数'])? (
              arr<Record<string,any>>(recall['想起']).map((m,i) => (
                <div key={i} className="flex items-start gap-2 border-b border-line py-1 text-[12px] last:border-0">
                  <Tag>{String(m['kind']||'')}</Tag>
                  <span className="min-w-0 flex-1 whitespace-pre-wrap">{cut(pick(m,'content'),160)}</span>
                  <span className="shrink-0 text-[11px] text-mute">重要 {String(m['重要']??'—')} · 分 {String(m['分']??'—')}</span>
                </div>
              ))
            ):(
              <p className="text-mute">什么也没想起来——不是坏了，是还没攒到。</p>
            )}
          </div>
        )}
      </Card>

      {editing&&(
        <EditDialog
          title="改临时记忆正文"
          fields={[{
            key: '内容',label: '正文',value: String(pick(editing,'content','text','内容')??''),area: true,
            hint: '最多 1200 字；只改数据库正文，不改归属、时间、种类，也不重写历史镜像。向量将等待后台重建。'
          }]}
          onClose={() => setEditing(null)}
          onSave={async (v) => {
            if(!v['内容'].trim()) throw new Error('内容不能是空的');
            if(Array.from(v['内容'].trim()).length>1200) throw new Error('内容不能超过 1200 字');
            await api.put(`/memory/short/${num(pick(editing,'id'))}`,{ 内容: v['内容'] });
            toast('改好了','ok');
            short.reload();
            quality.reload();
            recallGeneration.current++;
            setRecall(null);
          }}
        />
      )}

      {del&&(
        <Confirm
          question="把这条临时记忆删了？"
          note={cut(pick(del,'content','text','内容'),120)}
          onClose={() => setDel(null)}
          onYes={async () => {
            await api.del(`/memory/${num(pick(del,'id'))}`);
            toast('删了','ok');
            short.reload();
          }}
        />
      )}

      {tidy&&(
        <Confirm
          question="让署理把记忆收拾一遍？"
          note="先预览要动什么（不动手）；下一轮确认才真删。人物档案也一起梳。"
          yesLabel="先预览"
          onClose={() => {
            setTidy(false);
            quality.reload();
          }}
          onYes={async () => {
            const got=await api.post<Record<string,any>>('/memory/tidy',{ 真的删: false });
            toast(`收拾预览：${cut(JSON.stringify(got),160)}`,'ok');
            quality.reload();
          }}
        />
      )}
    </>
  );
}
