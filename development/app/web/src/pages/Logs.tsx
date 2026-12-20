/** 日志：她自己的日志、服务与署理的输出，都能在这儿看尾巴。 */
import { useEffect,useRef,useState } from 'react';
import { api } from '../lib/api';
import { Btn,Card,Err,Loading,Switch,Tag,useLoad } from '../components/ui';
import { arr,num } from '../lib/format';

const 种类: { key: string; label: string }[]=[
  { key: 'zhuniao',label: '竹鸟（服务 · 署理）' },
  { key: 'service',label: '服务的标准输出' },
  { key: 'worker',label: '署理的标准输出' },
];

export default function Logs() {
  const [kind,setKind]=useState('zhuniao');
  const [lines,setLines]=useState(300);
  const [自动,set自动]=useState(true);
  const d=useLoad(() => api.get<Record<string,any>>(`/logs?kind=${kind}&lines=${lines}`),[kind,lines]);
  const boxRef=useRef<HTMLDivElement>(null);

  useEffect(() => {
    if(!自动) return;
    const t=setInterval(d.reload,5000);
    return () => clearInterval(t);
  },[自动,kind,lines]);

  useEffect(() => {
    if(自动&&boxRef.current) boxRef.current.scrollTop=boxRef.current.scrollHeight;
  },[d.data,自动]);

  const 行=arr<string>(d.data?.['行']);

  return (
    <>
      <header className="chapter-intro">
        <p className="eyebrow">翠竹手札 · 运行日志</p>
        <p>先选来源与尾部行数，再读取输出。自动刷新开启时，每五秒更新并跟随末行。</p>
      </header>
      <div className="editorial-layout">
        <div className="editorial-main">
          <Card
            title="日志"

          >
            <div className="mb-2 text-mute">文件：{String(d.data?.['文件']||'')||'（没有）'}</div>
            {d.loading? (
              <Loading what="读日志" />
            ):d.err? (
              <Err msg={d.err} />
            ):(
              <div
                ref={boxRef}
                className="max-h-[72vh] overflow-auto border border-line bg-ink px-2 py-1 font-mono text-[12px] leading-5 whitespace-pre-wrap"
              >
                {行.length? 行.join('\n'):'（这个日志还是空的）'}
              </div>
            )}
            {d.data?.['说明']? <div className="mt-2 text-mute">{String(d.data['说明'])}</div>:null}
          </Card>
        </div>
        <aside className="editorial-aside">
          <section className="section-index">
            <h2>日志筛选</h2>
            <select
              aria-label="日志种类" value={kind}
              onChange={(e) => setKind(e.target.value)}
              className="border border-line bg-ink-3 px-2 py-1 outline-none focus:border-leaf"
            >
              {种类.map((k) => (
                <option key={k.key} value={k.key}>
                  {k.label}
                </option>
              ))}
            </select>
            <select
              aria-label="日志行数" value={String(lines)}
              onChange={(e) => setLines(Number(e.target.value))}
              className="border border-line bg-ink-3 px-2 py-1 outline-none focus:border-leaf"
            >
              {[100,300,800,2000].map((n) => (
                <option key={n} value={n}>
                  尾巴 {n} 行
                </option>
              ))}
            </select>
            <label className="flex items-center gap-1 text-mute">
              <Switch on={自动} onChange={set自动} labels={['自动刷新','手动刷新']} />
              5 秒一刷
            </label>
            <Btn onClick={d.reload}>立刻刷新</Btn>
            <Tag>{num(行.length)} 行</Tag>
          </section>
        </aside>
      </div>
    </>
  );
}
