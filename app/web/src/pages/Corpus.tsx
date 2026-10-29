/** 知识库：三层分开看——记忆（关于人）/ 知识（关于世界）/ 表达（怎么说）。
 *  知识层两个来源：她消化出来的长条目（kb）、主人教过的一问一答（knowledge）。
 *  别再拿「语料」装事实了——语料只放大话、梗、口头禅。 */
import { useState } from 'react';
import { api,errText } from '../lib/api';
import { Btn,Card,Confirm,EditDialog,Err,Input,Loading,Tag,useLoad,useToast } from '../components/ui';
import { arr,cut,num,pick,ts } from '../lib/format';

const 表达栏=['梗','黑话','口头禅','段子'];

export default function Corpus() {
  const toast=useToast();
  const [kw,setKw]=useState('');
  const [kwc,setKwC]=useState('');
  const kb=useLoad(
    () => api.get<Record<string,any>>(`/kb?limit=300${kw? `&keyword=${encodeURIComponent(kw)}`:''}`),
    [kw],
  );
  const corpusList=useLoad(
    () => api.get<Record<string,any>>(`/corpus?limit=300${kwc? `&keyword=${encodeURIComponent(kwc)}`:''}`),
    [kwc],
  );
  const knowledge=useLoad(() => api.get<Record<string,any>>('/knowledge?limit=300'),[]);
  const study=useLoad(() => api.get<Record<string,any>>('/study/report'),[]);
  const [add,setAdd]=useState(false);
  const [addC,setAddC]=useState(false);
  const [del,setDel]=useState<Record<string,any>|null>(null);
  const [delK,setDelK]=useState<Record<string,any>|null>(null);
  const [delC,setDelC]=useState<Record<string,any>|null>(null);
  const [busy,setBusy]=useState(false);
  const [选中id,set选中id]=useState<number>(0);

  const 知识=arr<Record<string,any>>(kb.data?.['列表']);
  const 问答=arr<Record<string,any>>(knowledge.data?.['列表']);
  const 说法=arr<Record<string,any>>(corpusList.data?.['列表']);
  const 当前=知识.find((k) => num(pick(k,'id'))===选中id)||知识[0];
  const 来源们=String(pick(当前,'source')||'')
    .split(/(?=https?:\/\/)/)
    .map((s) => s.trim())
    .filter(Boolean);

  const 消化=async () => {
    setBusy(true);
    try {
      const got=await api.post<Record<string,any>>('/study/now',{ 强制: true });
      if(got?.ok===true) {
        toast(`消化请求返回：${cut(JSON.stringify(got),140)}`,'ok');
      } else if(got?.ok===false) {
        toast(`消化未成功：${cut(JSON.stringify(got),140)}`,'bad');
      } else {
        toast(`消化结果未确认：${cut(JSON.stringify(got),140)}`,'bad');
      }
      kb.reload();
      corpusList.reload();
      knowledge.reload();
      study.reload();
    } catch(e) {
      toast(errText(e),'bad');
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <header className="chapter-intro">
        <p className="eyebrow">翠竹手札 · 知识与说法</p>
        <p>先读知识的正文与来源，再看教过的问答；表达只收说法，不把梗当作事实。</p>
      </header>
      <div className="editorial-layout">
        <div className="editorial-main">

          <Card
            title={`知识库（${num(知识.length)} 条）`}
            extra={
              <>
                <div className="w-56">
                  <Input value={kw} onChange={setKw} placeholder="搜知识…" />
                </div>
                <Btn kind="primary" onClick={() => setAdd(true)}>
                  补一条知识
                </Btn>
                <Btn onClick={kb.reload}>刷新</Btn>
              </>
            }
          >
            {kb.loading? (
              <Loading what="翻知识库" />
            ):kb.err? (
              <Err msg={kb.err} />
            ):知识.length? (
              <div className="grid gap-0 md:grid-cols-[17rem_1fr]">
                <div className="flex max-h-[62vh] flex-col overflow-auto border-line md:border-r md:pr-2">
                  {知识.map((k) => {
                    const id=num(pick(k,'id'));
                    const 选中=id===选中id;
                    const 正文=String(pick(k,'body','内容')||'');
                    return (
                      <button
                        key={id}
                        className={`mb-0.5 flex flex-col gap-0.5 rounded px-2 py-1.5 text-left text-[12px] transition-colors ${选中? 'bg-leaf/10 text-leaf':'hover:bg-ink-3'
                          }`}
                        onClick={() => set选中id(id)}
                      >
                        <span className="truncate font-medium">{String(pick(k,'title','标题')||'（无标题）')}</span>
                        <span className="truncate text-[11px] text-mute">
                          {正文.length} 字 · {ts(pick<number>(k,'ts_ms'))}
                        </span>
                      </button>
                    );
                  })}
                </div>
                {当前? (
                  <div className="min-w-0 pt-3 md:pl-4 md:pt-0">
                    <div className="flex items-start gap-2">
                      <div className="min-w-0 flex-1">
                        <div className="text-[14px] font-medium">{String(pick(当前,'title','标题')||'（无标题）')}</div>
                        <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[11px] text-mute">
                          {pick(当前,'tags')? <span>#{String(pick(当前,'tags')).replace(/,/g,' #')}</span>:null}
                          <span>{String(pick(当前,'body','内容')||'').length} 字</span>
                          <span>{ts(pick<number>(当前,'ts_ms'))}</span>
                          <span>被翻出来用过 {num(pick(当前,'hits'))} 次</span>
                        </div>
                      </div>
                      <Btn kind="danger" className="!px-1.5 !py-px text-[11px]" onClick={() => setDel(当前)}>
                        删
                      </Btn>
                    </div>
                    <div className="mt-2 max-h-[44vh] overflow-auto whitespace-pre-wrap break-words pr-1 text-[13px] leading-7 text-body/90">
                      {String(pick(当前,'body','内容')||'')}
                    </div>
                    {来源们.length? (
                      <div className="mt-3 border-t border-line pt-2">
                        <div className="mb-1 text-[11px] text-mute">来源（{来源们.length}）</div>
                        <div className="flex max-h-28 flex-col gap-0.5 overflow-auto">
                          {来源们.map((src,si) =>
                            /^https?:\/\//.test(src)? (
                              <a
                                key={si}
                                href={src}
                                target="_blank"
                                rel="noreferrer"
                                className="truncate text-[11px] text-leaf/80 hover:underline"
                                title={src}
                              >
                                {src}
                              </a>
                            ):(
                              <span key={si} className="break-all text-[11px] text-mute">
                                {src}
                              </span>
                            ),
                          )}
                        </div>
                      </div>
                    ):null}
                  </div>
                ):null}
              </div>
            ):(
              <p className="py-4 text-center text-mute">知识库还空着。她消化对话、或你点「补一条知识」都会往里写。</p>
            )}
          </Card>

          <div className="flex flex-col gap-6">
            <Card title={`一问一答（${num(问答.length)}）`} extra={<span className="text-mute">教过的口径，问到了就照答</span>}>
              {knowledge.loading? (
                <Loading what="翻问答" />
              ):knowledge.err? (
                <Err msg={knowledge.err} />
              ):问答.length? (
                <div className="flex max-h-72 flex-col overflow-auto">
                  {问答.map((k,i) => (
                    <div key={i} className="flex items-start gap-2 border-b border-line py-1.5 text-[12px] last:border-0">
                      <div className="min-w-0 flex-1">
                        <div className="text-mute">问：{cut(pick(k,'question','问'),90)}</div>
                        <div className="whitespace-pre-wrap">答：{cut(pick(k,'answer','答'),220)}</div>
                      </div>
                      <span className="shrink-0 text-[11px] text-mute">{ts(pick<number>(k,'ts_ms'))}</span>
                      <Btn kind="danger" className="!px-1.5 !py-px text-[11px]" onClick={() => setDelK(k)}>
                        删
                      </Btn>
                    </div>
                  ))}
                </div>
              ):(
                <p className="py-3 text-center text-mute">还没有人教过她固定答案。</p>
              )}
            </Card>

            <Card
              title={`说法（${num(说法.length)} 条）`}
              extra={
                <>
                  <div className="w-40">
                    <Input value={kwc} onChange={setKwC} placeholder="搜说法…" />
                  </div>
                  <Btn kind="primary" onClick={() => setAddC(true)}>
                    补一条说法
                  </Btn>
                </>
              }
            >
              {corpusList.loading? (
                <Loading what="翻说法" />
              ):corpusList.err? (
                <Err msg={corpusList.err} />
              ):说法.length? (
                <div className="flex max-h-72 flex-col overflow-auto">
                  {说法.map((c,i) => (
                    <div key={i} className="flex items-start gap-2 border-b border-line py-1 text-[12px] last:border-0">
                      <Tag>{String(pick(c,'section','分栏')||'杂')}</Tag>
                      <span className="min-w-0 flex-1 whitespace-pre-wrap">{cut(pick(c,'content','内容','text'),220)}</span>
                      <span className="shrink-0 text-[11px] text-mute">{ts(pick<number>(c,'ts_ms'))}</span>
                      <Btn kind="danger" className="!px-1.5 !py-px text-[11px]" onClick={() => setDelC(c)}>
                        删
                      </Btn>
                    </div>
                  ))}
                </div>
              ):(
                <p className="py-3 text-center text-mute">还空着。梗、黑话、口头禅会随消化慢慢多起来。</p>
              )}
            </Card>
          </div>

        </div>
        <aside className="editorial-aside">
          <Card title="这里各装什么（别混）">
            <div className="flex flex-col gap-4 text-[13px]">
              <div className="rounded-md border border-line p-2">
                <div className="mb-1 font-medium">记忆 · 关于人和经历</div>
                <div className="text-[12px] text-mute">短期对话、长期记忆、印象、人物档案、日记、群事件。去「她的记忆」看。</div>
              </div>
              <div className="rounded-md border border-leaf/40 bg-leaf/5 p-2">
                <div className="mb-1 font-medium">知识 · 关于世界</div>
                <div className="text-[12px] text-mute">这一页：长条目知识库 + 一问一答（主人教过的）+ 消化出来的东西。</div>
              </div>
              <div className="rounded-md border border-line p-2">
                <div className="mb-1 font-medium">表达 · 怎么说</div>
                <div className="text-[12px] text-mute">这一页下半：梗、黑话、口头禅、段子。只学说法，不装事实。</div>
              </div>
            </div>
          </Card>
          <Card title="消化（最近的对话 → 印象 / 档案 / 说法 / 知识）" extra={<Btn kind="primary" disabled={busy} onClick={() => void 消化()}>{busy? '啃着…':'现在消化一轮'}</Btn>}>
            {study.loading? (
              <Loading what="看进度" />
            ):study.err? (
              <Err msg={study.err} />
            ):(
              <pre className="max-h-64 overflow-auto whitespace-pre-wrap text-[12px] text-mute">{cut(JSON.stringify(study.data,null,2),1200)}</pre>
            )}
          </Card>
        </aside>
      </div>
      {add&&(
        <EditDialog
          title="补一条知识"
          onClose={() => setAdd(false)}
          onSave={async (v) => {
            const body=(v['内容']||'').trim();
            if(body.length<20) {
              toast('太短了，知识至少写清一件事（20 字以上）','bad');
              return;
            }
            await api.post('/kb',{ 标题: v['标题']||'',内容: body,标签: v['标签']||'' });
            toast('记上了','ok');
            kb.reload();
          }}
          fields={[
            { key: '标题',label: '这条叫什么',value: '',placeholder: '比如：Minecraft 1.21 的试炼回响怎么用' },
            { key: '内容',label: '知识正文（写清机制/做法/结论）',value: '',area: true,rows: 6 },
            { key: '标签',label: '标签（可空，逗号分隔）',value: '' },
          ]}
        />
      )}

      {addC&&(
        <EditDialog
          title="补一条说法"
          onClose={() => setAddC(false)}
          onSave={async (v) => {
            const t=(v['内容']||'').trim();
            if(!t) return;
            await api.post('/corpus',{ 内容: t,分栏: v['分栏']||'梗' });
            toast('补上了','ok');
            corpusList.reload();
          }}
          fields={[
            { key: '内容',label: '她学到的说法（梗 / 黑话 / 口头禅）',value: '',area: true,rows: 3 },
            { key: '分栏',label: `分栏：${表达栏.join(' / ')}`,value: '梗' },
          ]}
        />
      )}

      {del&&(
        <Confirm
          question="把这条知识删了？"
          note={cut(pick(del,'title','标题'),120)}
          onClose={() => setDel(null)}
          onYes={async () => {
            await api.del(`/kb/${num(pick(del,'id'))}`);
            toast('删了','ok');
            kb.reload();
          }}
        />
      )}

      {delK&&(
        <Confirm
          question="把这条问答删了？"
          note={cut(pick(delK,'question','问'),120)}
          onClose={() => setDelK(null)}
          onYes={async () => {
            await api.del(`/knowledge/${num(pick(delK,'id','kid'))}`);
            toast('删了','ok');
            knowledge.reload();
          }}
        />
      )}

      {delC&&(
        <Confirm
          question="把这条说法删了？"
          note={cut(pick(delC,'content','内容','text'),120)}
          onClose={() => setDelC(null)}
          onYes={async () => {
            await api.del(`/corpus/${num(pick(delC,'id','cid'))}`);
            toast('删了','ok');
            corpusList.reload();
          }}
        />
      )}
    </>
  );
}
