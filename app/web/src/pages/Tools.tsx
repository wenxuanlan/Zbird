/** 工具：她手上有哪些手和眼，以及「试一试」——真调一个工具、真问一句、真看拟人化参数。 */
import { useState } from 'react';
import { api,errText } from '../lib/api';
import { Btn,Card,Err,Loading,Tag,useLoad,useToast } from '../components/ui';
import { arr,cut,num } from '../lib/format';

export default function Tools() {
  const toast=useToast();
  const d=useLoad(() => api.get<Record<string,any>>('/tools'),[]);
  const [名字,set名字]=useState('current_time');
  const [参数,set参数]=useState('{}');
  const [结果,set结果]=useState('');
  const [跑着,set跑着]=useState(false);

  const [试话,set试话]=useState('请说明你可以协助完成哪些任务。');
  const [对话,set对话]=useState('');
  const [问答,set问答]=useState<Record<string,any>|null>(null);
  const human=useLoad(() => api.get<Record<string,any>>(`/humanize?text=${encodeURIComponent('这是一条表达效果测试消息。')}`),[]);

  const 分组=(d.data?.['分组']||{}) as Record<string,any[]>;

  const 跑=async () => {
    set跑着(true);
    try {
      let p: Record<string,unknown>={};
      try {
        p=JSON.parse(参数||'{}');
      } catch {
        throw new Error('参数不是合法 JSON');
      }
      const got=await api.tool(名字,p);
      set结果(JSON.stringify(got,null,2));
      toast('调完了','ok');
    } catch(e) {
      set结果(errText(e));
      toast(errText(e),'bad');
    } finally {
      set跑着(false);
    }
  };

  const 问她=async (路径: '/plan'|'/think') => {
    set跑着(true);
    try {
      const got=await api.post<Record<string,any>>(路径,{ 说: 试话 });
      set问答(got);
      if(路径==='/think') set对话(String(got['话']||''));
      toast(路径==='/think'? '她想完了':'参谋算完了','ok');
    } catch(e) {
      toast(errText(e),'bad');
    } finally {
      set跑着(false);
    }
  };

  if(d.loading) return <Loading what="读工具箱" />;
  if(d.err) return <Err msg={d.err} />;

  const 全部=Object.entries(分组).flatMap(([组,xs]) =>
    arr<Record<string,any>>(xs).map((x) => ({ ...x,组 }) as Record<string,any>),
  );

  return (
    <>
      <header className="chapter-intro">
        <p className="eyebrow">翠竹手札 · 工具工作台</p>
        <p>从工具索引选择名称，核对 JSON 参数后执行，在下方读取回执。这里的测试会真实调用工具或模型。</p>
      </header>
      <div className="editorial-layout">

        <div className="editorial-main">
          <Card title="试一试：真调一个工具" extra={<Tag>{名字}</Tag>}>
            <input
              aria-label="工具名字" value={名字}
              onChange={(e) => set名字(e.target.value)}
              className="w-full border border-line bg-ink-3 px-2 py-1 font-mono outline-none focus:border-leaf"
            />
            <textarea
              aria-label="工具参数 JSON" value={参数}
              onChange={(e) => set参数(e.target.value)}
              rows={5}
              spellCheck={false}
              className="mt-2 w-full resize-y border border-line bg-ink-3 px-2 py-1 font-mono outline-none focus:border-leaf"
            />
            <div className="mt-2 flex gap-2">
              <Btn kind="primary" disabled={跑着} onClick={跑}>
                调它
              </Btn>
              <Btn
                onClick={() => {
                  set结果('');
                  set问答(null);
                  set对话('');
                }}
              >
                清空
              </Btn>
            </div>
          </Card>
          <Card title="执行回执">
            {结果? (
              <pre className="mt-2 max-h-[30vh] overflow-auto border border-line bg-ink px-2 py-1 font-mono whitespace-pre-wrap">
                {结果}
              </pre>
            ):<p className="text-mute">尚无回执。执行工具后在这里核对结果。</p>}
          </Card>

          <Card title="试一试：她会怎么接话" extra={<span className="text-mute">先说参谋怎么想，再让她真开口</span>}>
            <textarea
              aria-label="试说内容" value={试话}
              onChange={(e) => set试话(e.target.value)}
              rows={2}
              className="w-full resize-y border border-line bg-ink-3 px-2 py-1 outline-none focus:border-leaf"
            />
            <div className="mt-2 flex gap-2">
              <Btn disabled={跑着} onClick={() => 问她('/plan')}>
                参谋怎么说
              </Btn>
              <Btn kind="primary" disabled={跑着} onClick={() => 问她('/think')}>
                让她真的想一遍
              </Btn>
            </div>
            {问答?.['话']? (
              <div className="mt-2 border border-line bg-ink-3 px-2 py-1">
                <div className="text-leaf">{String(问答['话'])}</div>
                <div className="text-mute">
                  轮数 {num(问答['轮数'])} {问答['工具']? `· 动了 ${arr<string>(问答['工具']).join('、')}`:''}{' '}
                  {问答['错误']? `· 出错：${String(问答['错误'])}`:''}
                </div>
              </div>
            ):null}
            {问答?.['沉默']!==undefined? (
              <pre className="mt-2 max-h-[26vh] overflow-auto border border-line bg-ink px-2 py-1 font-mono whitespace-pre-wrap">
                {cut(JSON.stringify(问答,null,2),2000)}
              </pre>
            ):null}
            {对话? null:null}
          </Card>

          <Card title="拟人化参数（她现在会怎么发）">
            {human.loading? (
              <Loading what="算" />
            ):(
              <pre className="max-h-[26vh] overflow-auto border border-line bg-ink px-2 py-1 font-mono whitespace-pre-wrap">
                {JSON.stringify(human.data,null,2)}
              </pre>
            )}
          </Card>
        </div>
        <aside className="editorial-aside">
          <section className="section-index">
            <h2>工具索引</h2>
            <Card title={`工具箱（${num(d.data?.['总数'])} 件）`}>
              <div className="flex flex-wrap gap-1">
                {Object.keys(分组).map((g) => (
                  <Tag key={g}>
                    {g} {arr(分组[g]).length}
                  </Tag>
                ))}
              </div>
              <div className="mt-3 max-h-[70vh] overflow-auto">
                {全部.map((t) => (
                  <button
                    key={String(t['名字'])}
                    onClick={() => {
                      set名字(String(t['名字']));
                      const 例: Record<string,unknown>={};
                      for(const p of arr<Record<string,any>>(t['参数'])) {
                        if(p['必填']) 例[String(p['名字'])]='';
                      }
                      set参数(JSON.stringify(例,null,2));
                    }}
                    className="w-full border-b border-line py-1 text-left last:border-0"
                  >
                    <div className="flex items-center gap-2">
                      <span className="w-24 shrink-0 text-mute">{String(t['组'])}</span>
                      <b className="font-normal text-leaf">{String(t['名字'])}</b>
                      {t['危险']? <Tag tone="bad">危险</Tag>:null}
                    </div>
                    <div className="text-mute">{cut(t['说明'],96)}</div>
                  </button>
                ))}
              </div>
            </Card>
          </section>
        </aside>
      </div>
    </>
  );
}
