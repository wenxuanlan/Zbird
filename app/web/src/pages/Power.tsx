/** 开关：一键启动 / 一键关闭，也能单独起停某一个部件。 */
import { useState } from 'react';
import { api,errText } from '../lib/api';
import { Btn,Card,Err,Loading,Stat,Tag,useLoad,useToast } from '../components/ui';
import { arr,num } from '../lib/format';

const 顺序=['service','gateway','worker','voice','comfy'];

// 已退役的旧部件：旧后端仍可能在部件列表里返回，只过滤不显示。
const 退役=['proxy','relay'];
// 「基础全开」只看页面上真正必要的三件；语音和生图后端是独立手动件，不算基础。
const 必要=['service','worker','gateway'];

// 未知部件排到最后，后端新加的部件不会因为 indexOf 返回 -1 挤到第一行。
const 排位=(名: string) => {
  const i=顺序.indexOf(名);
  return i<0? 顺序.length:i;
};

const 说明: Record<string,string>={
  service: '竹鸟服务：记忆、人格、工具、任务、这个界面',
  worker: '后台署理：消化记忆、推进任务、主动说话',
  gateway: 'QQ 网关（SnowLuma）：营业/安静的总闸——点「起」只是把网关拉起来，不等于小号已登录；点「停」她安静（管理端 5099 / API 3000 / 事件 3001）。要上 QQ 得去管理端选小号手动加载',
  voice: '语音工具：本机语音生成服务（GPT-SoVITS），在后台隐藏运行；独立手动启动，不随一键启动，但会跟随一键关闭一起停。插件关掉后这里就不显示',
  comfy: '生图后端（ComfyUI）：独立手动启动，不随一键启动，但会跟随一键关闭一起停；停止会中断正在生成的图',
};

// 语音和生图后端的静态说明只是兜底：后端会带「加载中 / 端口被占 / 进程未知」等诊断，有就优先显示。
const 描述=(名: string,c: Record<string,any>) => (名==='voice'||名==='comfy')
  ? String(c['说明']||说明[名]||'')
  : 说明[名]||String(c['说明']);

export default function Power() {
  const toast=useToast();
  const d=useLoad(() => api.get<Record<string,any>>('/power'),[]);
  const [忙,set忙]=useState('');

  const 部件=arr<Record<string,any>>(d.data?.['部件'])
    .filter((c) => !退役.includes(String(c['部件'])))
    .sort((a,b) => 排位(String(a['部件']))-排位(String(b['部件'])));
  // 全开只按可见的必需三件现算：旧后端的「全开」把已退役的代理/接线员也算进必要，不能信。
  const 全开=必要.every((名) => 部件.some((c) => String(c['部件'])===名 && c['在跑']));

  const 干=async (名字: string,动作: string) => {
    set忙(名字+动作);
    try {
      const got=await api.post<Record<string,any>>('/power',{ 部件: 名字,动作 });
      toast(String(got['text']||got['detail']||'做完了'),got['ok']===false? 'bad':'ok');
      setTimeout(() => d.reload(),3000);
    } catch(e) {
      toast(errText(e),'bad');
    } finally {
      set忙('');
    }
  };

  if(d.loading) return <Loading what="读开关" />;
  if(d.err) return <Err msg={d.err} />;

  const 开着的数=部件.filter((x) => x['在跑']).length;

  return (
    <>
      <header className="chapter-intro">
        <p className="eyebrow">翠竹手札 · 运行总闸</p>
        <p>启停都会影响真实服务。一键启动会由后端拉起基础部件（含 QQ 网关）；起网关不等于小号登录，要上 QQ 需到 SnowLuma 管理端（5099）选小号手动加载。语音工具（GPT-SoVITS）和生图后端（ComfyUI）独立手动启动、不随一键启动，但一键关闭会连两者一起停；语音插件关掉后这里就不显示语音工具。停止生图后端会中断正在生成的图。</p>
      </header>
      <div className="editorial-layout">
        <div className="editorial-main">
          <Card
            title="运行状态与总闸"
            extra={
              <>
                <Tag tone={全开? 'ok':'warn'}>{全开? '基础部件全在跑':`开着 ${开着的数}/${部件.length}`}</Tag>
                <Btn onClick={d.reload}>刷新</Btn>
              </>
            }
          >
            <div className="flex flex-wrap items-center gap-2">
              <Btn
                kind="primary"
                disabled={忙!==''}
                onClick={() => {
                  if(confirm('启动基础部件（不含独立手动的语音工具和生图后端）？已运行的部件会跳过；起网关不等于小号登录，要上 QQ 请到 SnowLuma 管理端选小号加载。')) 干('all','start');
                }}
              >
                一键启动
              </Btn>
              <Btn
                kind="danger"
                disabled={忙!==''}
                onClick={() => {
                  if(confirm('停掉基础部件、语音工具和生图后端？她会在 QQ 上消失，竹鸟服务也没了（这个界面会打不开）。语音工具和生图后端会跟着这次一键关闭一起停；停止生图后端会中断正在生成的图。')) 干('all','stop');
                }}
              >
                一键关闭
              </Btn>
              <Btn disabled={忙!==''} onClick={() => 干('all','restart')}>
                全重启
              </Btn>
              <span className="text-mute">顺序：{顺序.join(' → ')}</span>
            </div>
            <div className="mt-3 grid grid-cols-2 gap-2 md:grid-cols-3">
              <Stat label="在跑" value={`${开着的数} / ${部件.length}`} tone={开着的数===部件.length? 'ok':'warn'} />
              <Stat label="更新时间" value={String(d.data?.['时间']||'')} />
              <Stat label="她的界面" value="就这页" hint="关了服务这页也打不开，得用 scripts\\zhuniao-stop.cmd" />
            </div>
          </Card>

          <Card title="部件清单 · 独立启停">
            <div className="flex flex-col gap-2">
              {部件.map((c) => {
                const 名=String(c['部件']);
                const 端口=(c['端口']||{}) as Record<string,boolean>;
                return (
                  <div key={名} className="flex flex-wrap items-center gap-3 border-b border-line py-4">
                    <Tag tone={c['在跑']? 'ok':'bad'}>{c['在跑']? '在跑':'停着'}</Tag>
                    <b className="w-24 font-normal">{String(c['名字']||名)}</b>
                    {c['手动']? <Tag tone="leaf" title="独立手动启动，不随一键启动；一键关闭会连它一起停">手动</Tag>:null}
                    <span className="min-w-0 flex-1 text-mute">{描述(名,c)}</span>
                    {Object.entries(端口).map(([port,up]) => (
                      <Tag key={port} title={up? '在听':'没在听'}>
                        {port} {up? '✓':'✗'}
                      </Tag>
                    ))}
                    {c['进程数']? <span className="text-mute">{num(c['进程数'])} 个进程</span>:null}
                    <Btn disabled={忙!==''} onClick={() => 干(名,'start')}>
                      起
                    </Btn>
                    <Btn disabled={忙!==''} onClick={() => 干(名,'restart')}>
                      重启
                    </Btn>
                    <Btn
                      kind="danger"
                      disabled={忙!==''||名==='service'}
                      title={名==='service'? '关了服务这个界面就打不开了，请用 scripts\\zhuniao-stop.cmd':名==='comfy'? '停止生图后端会中断正在生成的图':''}
                      onClick={() => 干(名,'stop')}
                    >
                      停
                    </Btn>
                  </div>
                );
              })}
            </div>
          </Card>

        </div>
        <aside className="editorial-aside">
          <Card title="怎么开机 / 关机（不打开这个界面也能用）">
            <div className="flex flex-col gap-1 text-mute">
              <span>
                开：双击 <code className="text-leaf">scripts\zhuniao-start.cmd</code>（或 <code>启动竹鸟.cmd</code>）
              </span>
              <span>
                关：双击 <code className="text-leaf">scripts\zhuniao-stop.cmd</code>（或 <code>关闭竹鸟.cmd</code>）
              </span>
              <span>
                看看她怎么样：双击 <code className="text-leaf">scripts\zhuniao-status.cmd</code>
              </span>
              <span>想让她先闭嘴（人在但不在群里说话）：设置页 →「她开不开口」的安静模式；彻底下线就点上面「QQ 网关」的停。</span>
            </div>
          </Card>
        </aside>
      </div>
    </>
  );
}
