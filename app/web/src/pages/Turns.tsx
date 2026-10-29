/** 对话流：哪个会话、聊了什么、她说过什么。也能替她说一句、或让她当场答一句。 */
import { useEffect,useMemo,useState } from 'react';
import { api,errText,legacy } from '../lib/api';
import { Btn,Card,Err,Loading,Tag,useLoad,useToast } from '../components/ui';
import { arr,cut,num,ts,whereLabel } from '../lib/format';

export default function Turns() {
  const toast=useToast();
  const sessions=useLoad(() => api.get<Record<string,any>>('/sessions'),[]);
  const [where,setWhere]=useState('');
  const [say,setSay]=useState('');
  const [busy,setBusy]=useState('');

  const 会话=arr<Record<string,any>>(sessions.data?.['会话']);
  useEffect(() => {
    if(!where&&会话.length) setWhere(String(会话[0]['where_key']||''));
  },[sessions.data]);

  const turns=useLoad(
    () => (where? api.get<Record<string,any>>(`/turns?where=${encodeURIComponent(where)}&limit=200`):Promise.resolve({ 消息: [] })),
    [where],
  );

  const names=useMemo(() => {
    const m: Record<string,string>={};
    if(where) m[where]=whereLabel(where);
    return m;
  },[where]);

  const 消息=arr<Record<string,any>>(turns.data?.['消息']);

  const doSay=async () => {
    if(!where||!say.trim()) return toast('先选个会话、写一句话','bad');
    setBusy('say');
    try {
      const got=await legacy.post<Record<string,any>>('/api/say',{ where,text: say });
      if(got.ok!==true) throw new Error(got.为什么||got.text||'发送未确认，请先核实，勿重发');
      toast(got.text||'已取得发送确认','ok');
      setSay('');
      turns.reload();
    } catch(e) {
      toast(errText(e),'bad');
    } finally {
      setBusy('');
    }
  };

  const doTalk=async () => {
    if(!where||!say.trim()) return toast('先选个会话、写一句','bad');
    setBusy('talk');
    try {
      const got=await legacy.post<Record<string,any>>('/api/talk',{ where,text: say });
      toast(`她答了：${cut(JSON.stringify(got),160)}`,'ok');
      setSay('');
      turns.reload();
    } catch(e) {
      toast(errText(e),'bad');
    } finally {
      setBusy('');
    }
  };

  if(sessions.loading) return <Loading what="读会话" />;
  if(sessions.err) return <Err msg={sessions.err} />;

  return (
    <>
      <header className="chapter-intro">
        <p className="eyebrow">翠竹手札 · 对话抄本</p>
        <p>按会话翻阅往来。发送区独立列在阅读末尾，操作前请核对当前会话。</p>
      </header>
      <div className="editorial-layout">

        <div className="editorial-main">
          <Card
            title={where? `说了什么 · ${names[where]||where}`:'说了什么'}
            extra={
              <>
                <Btn onClick={turns.reload}>刷新</Btn>
                <Tag>{num(turns.data?.['总数'])} 条</Tag>
              </>
            }
          >
            {turns.loading? (
              <Loading what="读消息" />
            ):turns.err? (
              <Err msg={turns.err} />
            ):(
              <div className="flex max-h-[62vh] flex-col gap-1 overflow-auto">
                {消息.length? (
                  消息.map((m,i) => (
                    <div key={i} className={`flex gap-2 border-b border-line pb-1 last:border-0 ${m['is_bot']? 'text-leaf':''}`}>
                      <span className="w-16 shrink-0 text-mute">{ts(m['ts_ms'])}</span>
                      <span className="w-24 shrink-0 truncate" title={String(m['who_id']||'')}>
                        {m['is_bot']? '她':String(m['who_name']||m['who_id']||'?')}
                        {m['is_master']? '（主人）':''}
                      </span>
                      <span className="min-w-0 flex-1 whitespace-pre-wrap">{String(m['text']??'')}</span>
                    </div>
                  ))
                ):(
                  <p className="text-mute">这个会话还没有消息。</p>
                )}
              </div>
            )}
          </Card>

          <Card title="试试说话" extra={<span className="text-mute">替她说 = 直接发；让她答 = 走一遍她的脑子（真花 token）</span>}>
            <textarea
              aria-label="消息内容" value={say}
              onChange={(e) => setSay(e.target.value)}
              rows={2}
              placeholder="写一句话…"
              className="w-full resize-y border border-line bg-ink-3 px-2 py-1 outline-none focus:border-leaf"
            />
            <div className="mt-2 flex gap-2">
              <Btn kind="primary" disabled={busy==='say'} onClick={doSay}>
                替她说这一句
              </Btn>
              <Btn disabled={busy==='talk'} onClick={doTalk}>
                让她答一句
              </Btn>
            </div>
          </Card>
        </div>
        <aside className="editorial-aside">
          <section className="section-index">
            <h2>会话索引</h2>
            <Card title={`会话（${会话.length}）`} extra={<Btn onClick={sessions.reload}>刷新</Btn>}>
              <div className="flex flex-col gap-1 max-h-[68vh] overflow-auto min-w-0 break-words pr-2" tabIndex={0} role="region" aria-label="会话索引列表，可上下滚动查看">
                {会话.length? (
                  会话.map((s) => {
                    const k=String(s['where_key']||'');
                    const on=k===where;
                    return (
                      <button
                        key={k}
                        onClick={() => setWhere(k)}
                        aria-pressed={on}
                        className={`border-b border-line py-3 text-left ${on? 'border-leaf text-leaf':'hover:border-line-2'}`}
                      >
                        <div className="flex items-center justify-between gap-2">
                          <b className="truncate font-normal">{whereLabel(k)}</b>
                          <span className="text-mute">{num(s['msg_count'])}</span>
                        </div>
                        <div className="text-[11px] text-mute">
                          {k} · 她说过 {num(s['bot_count'])} 句 · 最后 {ts(s['last_ms'])}
                        </div>
                      </button>
                    );
                  })
                ):(
                  <p className="text-mute">还没有会话。</p>
                )}
              </div>
            </Card>
          </section>
        </aside>
      </div>
    </>
  );
}
