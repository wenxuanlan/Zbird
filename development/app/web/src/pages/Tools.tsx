/** 浏览注册说明与实际执行分开；查阅或切回说明书不覆盖执行草稿。 */
import { useEffect, useRef, useState } from 'react';
import { api,errText } from '../lib/api';
import { Btn,Card,Err,Loading,Tabs,Tag,useLoad,useToast } from '../components/ui';
import { arr,cut,num } from '../lib/format';
import { argumentTemplate, selectTool, ToolGuide, type Catalog, type Tool } from './ToolGuide';

function Humanize() {
  const human=useLoad(() => api.get<Record<string,any>>(`/humanize?text=${encodeURIComponent('在忙什么呢，这么晚了还不睡呀')}`),[]);
  if (human.loading) return <Loading what="计算拟人化参数" />;
  if (human.err) return <Err msg={human.err} />;
  return <pre className="max-h-[26vh] overflow-auto font-mono whitespace-pre-wrap">
    {JSON.stringify(human.data,null,2)}
  </pre>;
}

export default function Tools() {
  const toast=useToast();
  const d=useLoad(() => api.get<Catalog>('/tools'),[]);
  const [tab,setTab]=useState('guide');
  const [filter,setFilter]=useState(() => selectTool());
  const [human,setHuman]=useState(false);
  const [名字,set名字]=useState('current_time');
  const [参数,set参数]=useState('{}');
  const [结果,set结果]=useState<{ ok: boolean; text: string } | null>(null);
  const [跑着,set跑着]=useState(false);
  const sourceLink=useRef('');

  const [试话,set试话]=useState('有人问我竹鸟是不是 2.0 了，我该怎么回？');
  const [问答,set问答]=useState<Record<string,any>|null>(null);

  useEffect(() => {
    // 从机制页进来只能定位说明，不把链接里的内容带入执行区。
    function locate() {
      const hash = window.location.hash;
      if (!hash.startsWith('#tools?')) return;
      const query = new URLSearchParams(hash.slice('#tools?'.length));
      const name = query.get('name');
      const filePath = query.get('path');
      if (name === 'read_file' && filePath) {
        const key = name + '\n' + filePath;
        if (sourceLink.current === key) return;
        sourceLink.current = key;
        set名字(name);
        set参数(JSON.stringify({ path: filePath }, null, 2));
        set结果(null);
        setTab('run');
        set跑着(true);
        void api.tool(name, { path: filePath }).then(got => {
          set结果({ ok: got?.ok === true, text: JSON.stringify(got, null, 2) });
        }).catch(e => set结果({ ok: false, text: errText(e) }))
          .finally(() => set跑着(false));
      }
      if (name) { setTab(name === 'read_file' && filePath ? 'run' : 'guide'); setFilter(selectTool(name)); }
    }
    locate();
    window.addEventListener('hashchange', locate);
    return () => window.removeEventListener('hashchange', locate);
  }, []);

  function fill(tool: Tool) {
    set名字(tool.名字);
    set参数(argumentTemplate(tool));
    set结果(null);
    setTab('run');
  }

  const 跑=async () => {
    set跑着(true);
    try {
      let p: Record<string,unknown>={};
      try {
        p=JSON.parse(参数||'{}');
      } catch {
        throw new Error('参数不是合法 JSON');
      }
      if (p === null || typeof p !== 'object' || Array.isArray(p)) {
        throw new Error('工具参数必须是 JSON 对象，无参数可填 {}');
      }
      const got=await api.tool(名字,p);
      const ok=got?.ok === true;
      set结果({ ok, text: JSON.stringify(got,null,2) });
      if (ok) toast('工具调用成功','ok');
      else toast('工具调用失败或结果未确认，请先核对回执','bad');
    } catch(e) {
      set结果({ ok: false, text: errText(e) });
      toast(errText(e),'bad');
    } finally {
      set跑着(false);
    }
  };

  const 问她=async (路径: '/plan'|'/think') => {
    set跑着(true);
    try {
      const got=await api.post<Record<string,any>>(路径,{ 说: 试话,在哪: 'local:desktop' });
      set问答(got);
      toast(路径==='/think'? '她想完了':'已查看准备信息','ok');
    } catch(e) {
      toast(errText(e),'bad');
    } finally {
      set跑着(false);
    }
  };

  if(d.loading) return <Loading what="读工具箱" />;
  if(d.err) return <><Err msg={d.err} /><Btn onClick={d.reload}>重试读取目录</Btn></>;

  const 分组: Catalog['分组']=d.data?.分组 ?? {};
  const 全部=Object.entries(分组).flatMap(([组,xs]) => xs.map(x => ({ ...x,组 })));
  const 当前=全部.find(t => t.名字 === 名字.trim());

  return (
    <>
      <header className="chapter-intro">
        <p className="eyebrow">翠竹手札 · 工具工作台</p>
        <Tabs value={tab} onChange={setTab} tabs={[{ key: 'guide', label: '工具说明书' }, { key: 'run', label: '实际执行' }]} />
        {tab === 'guide' ?
          <p>点工具名展开定义，不会调用工具。这里列出已注册的工具，具体会话只看到获准的部分。</p> :
          <p className="text-warn">这里会真实调用工具或模型，可能写入数据、外发或产生费用。未标危险也不表示只读。</p>}
      </header>
      {tab === 'guide' ?
        <ToolGuide tools={全部} filter={filter} change={setFilter} busy={跑着} fill={fill} refresh={d.reload} /> :
        <div className="editorial-main">
          <Card title="实际调用工具" extra={<><Tag>{名字}</Tag>{当前?.危险 && <Tag tone="bad">危险</Tag>}</>}>
            <p className="mb-2 whitespace-pre-wrap">{当前?.说明 || '请核对工具名称和参数。'}</p>
            <input
              aria-label="工具名字" value={名字} disabled={跑着}
              onChange={(e) => set名字(e.target.value)}
              className="w-full border border-line bg-ink-3 px-2 py-1 font-mono outline-none focus:border-leaf"
            />
            <textarea
              aria-label="工具参数 JSON" value={参数} disabled={跑着}
              onChange={(e) => set参数(e.target.value)}
              rows={5}
              spellCheck={false}
              className="mt-2 w-full resize-y border border-line bg-ink-3 px-2 py-1 font-mono outline-none focus:border-leaf"
            />
            <div className="mt-2 flex gap-2">
              <Btn kind={当前?.危险 ? 'danger' : 'primary'} disabled={跑着} onClick={跑}>
                实际调用工具
              </Btn>
              <Btn
                onClick={() => {
                  set结果(null);
                  set问答(null);
                }}
              >
                清空
              </Btn>
            </div>
          </Card>
          <Card title="执行回执" extra={结果 && <Tag tone={结果.ok ? 'ok' : 'bad'}>
            {结果.ok ? '调用成功' : '失败或未确认'}
          </Tag>}>
            {结果? (
              <pre className="mt-2 max-h-[30vh] overflow-auto border border-line bg-ink px-2 py-1 font-mono whitespace-pre-wrap">
                {结果.text}
              </pre>
            ):<p className="text-mute">尚无回执。执行工具后在这里核对结果。</p>}
          </Card>

          <Card title="试一试：输入准备与模型试答" extra={<span className="text-mute">准备信息不预测是否回复；模型试答会真实调用模型与工具</span>}>
            <textarea
              aria-label="试说内容" value={试话}
              onChange={(e) => set试话(e.target.value)}
              rows={2}
              className="w-full resize-y border border-line bg-ink-3 px-2 py-1 outline-none focus:border-leaf"
            />
            <div className="mt-2 flex gap-2">
              <Btn disabled={跑着} onClick={() => 问她('/plan')}>
                查看准备信息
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
            {问答?.['输入准备']===true? (
              <pre className="mt-2 max-h-[26vh] overflow-auto border border-line bg-ink px-2 py-1 font-mono whitespace-pre-wrap">
                {cut(JSON.stringify(问答,null,2),2000)}
              </pre>
            ):null}
          </Card>

          <Card title="拟人化参数（她现在会怎么发）">
            {human ? <Humanize /> : <Btn onClick={() => setHuman(true)}>查看拟人化参数</Btn>}
          </Card>
        </div>}
    </>
  );
}
