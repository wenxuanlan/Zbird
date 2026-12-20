/** 插件 · 帮手：她能装的插件（装上/停用/重载，文件夹即插件）与分身干过的活。 */
import { useState } from 'react';
import { api,errText } from '../lib/api';
import { Btn,Card,Err,Loading,Tag,useLoad,useToast } from '../components/ui';
import { arr,cut,num,ts } from '../lib/format';
import { ImageGenerationSettings } from './ImageGenerationSettings';
import { ReplyPolishSettings } from './ReplyPolishSettings';
import { VoiceSettings } from './VoiceSettings';

// 仅接受服务端生成的规范根相对 URL；不从磁盘路径猜 URL，不携带 token。
export function pluginPageUrl(pid: string,page: Record<string,any>,origin: string): string|null {
  if(!/^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(pid)||!/^[a-f0-9]{64}$/.test(page.id||'')) return null;
  const expected=`/plugins/${pid}/ui/${page.id}/index.html`;
  if(page.URL!==expected||page['出错']) return null;
  try {
    const url=new URL(page.URL,origin);
    return url.origin===origin&&['http:','https:'].includes(url.protocol)? expected:null;
  } catch { return null; }
}

export default function Plugins() {
  const toast=useToast();
  const p=useLoad(() => api.get<Record<string,any>>('/plugins'),[]);
  const s=useLoad(() => api.get<Record<string,any>>('/subagents'),[]);
  const [忙着,set忙着]=useState('');

  const 插件=arr<Record<string,any>>(p.data?.['插件']);
  const 活=arr<Record<string,any>>(s.data?.['活']);

  const 动作=async (id: string,名: string) => {
    if(p.err) return;
    set忙着(id);
    try {
      const got=await api.post<Record<string,any>>(`/plugins/${encodeURIComponent(id)}/${名}`,{});
      toast(String(got['结果']||'改好了'),'ok');
      p.reload();
      window.dispatchEvent(new Event('zb-plugins-changed'));
      if (typeof BroadcastChannel !== 'undefined') {
        const channel = new BroadcastChannel('zb-plugins-changed');
        channel.postMessage(id);
        channel.close();
      }
    } catch(e) {
      toast(errText(e),'bad');
    } finally {
      set忙着('');
    }
  };

  return (
    <>
      <header className="chapter-intro">
        <p className="eyebrow">翠竹手札 · 插件与帮手</p>
        <p>插件能力清单与分身任务分别归档。开关即时生效，插件页面只在主动点击后打开。</p>
      </header>
      <div className="editorial-layout">
        <div className="editorial-main">
          <Card
            title={`我的插件（${插件.length}）`}
            extra={
              <>
                {p.data && <Tag>{p.data['装着的']||'没装东西'}</Tag>}
                <Btn onClick={p.reload}>刷新</Btn>
              </>
            }
          >
            {p.err && <Err msg={p.data ? '插件列表重读失败，保留上次列表和草稿。刷新成功后再操作：' + p.err : p.err} />}
            {p.loading && <Loading what="读插件" />}
            {p.data && (
              <div className="flex flex-col gap-2 max-h-[68vh] overflow-auto min-w-0 break-words pr-2" tabIndex={0} role="region" aria-label="插件列表，可上下滚动查看">
                {插件.map((x) => {
                  const id=String(x['id']);
                  const 开着=Boolean(x['开着']);
                  return (
                    <fieldset key={id} disabled={!!p.err} className="min-w-0 border-b border-line py-5">
                      <div className="flex flex-wrap items-center gap-2">
                        <Tag tone={开着? 'ok':'plain'}>{开着? '装着':'停着'}</Tag>
                        <b className="font-normal">{String(x['名字'])}</b>
                        <span className="text-mute">{id}</span>
                        <span className="text-mute">v{String(x['版本']||'?')}</span>
                        <span className="flex-1" />
                        <Btn disabled={!!p.err || 忙着===id} onClick={() => 动作(id,'重载')}>重载</Btn>
                        <Btn disabled={!!p.err || 忙着===id} onClick={() => 动作(id,开着? '停用':'装上')}>{开着? '停用':'装上'}</Btn>
                      </div>
                      <div className="mt-1 text-mute">{String(x['说明']||'（没有说明）')}</div>
                      {String(x['出错']||'').trim()? (
                        <div className="mt-1 text-[12px] text-bad">出错：{cut(String(x['出错']),260)}</div>
                      ):null}
                      {arr<string>(x['钩子']).length? (
                        <div className="mt-1 flex flex-wrap gap-1">
                          {arr<string>(x['钩子']).map((c) => (
                            <Tag key={c}>{c}</Tag>
                          ))}
                        </div>
                      ):null}
                      {arr<string>(x['工具']).length? (
                        <div className="mt-1 flex flex-wrap gap-1">
                          {arr<string>(x['工具']).map((c) => (
                            <Tag key={c} tone="ok">
                              工具 {c}
                            </Tag>
                          ))}
                        </div>
                      ):null}
                      <div className="mt-1 flex flex-wrap gap-2">
                        {arr<Record<string,any>>(x['页面']).length? arr<Record<string,any>>(x['页面']).map((page,i) => {
                          const url=开着&&!x['出错']? pluginPageUrl(id,page,window.location.origin):null;
                          return url? (
                            <a key={i} href={url} target="_blank" rel="noopener noreferrer" className="text-accent underline">打开插件页：{String(page['名字'])}</a>
                          ):<span key={i} className="text-mute">{String(page['名字']||'插件页')}：{String(page['出错']||'停用或页面地址无效')}</span>;
                        }):<span className="text-mute">{开着? '未提供插件页':'停用或加载失败，无可打开页面'}</span>}
                      </div>
                      {id==='org.zhuniao.image-generation'&&<ImageGenerationSettings enabled={开着} busy={忙着===id} />}
                      {id==='org.zhuniao.reply-polish'&&<ReplyPolishSettings enabled={开着} busy={忙着===id} />}
                      {id==='org.zhuniao.voice'&&<VoiceSettings enabled={开着} busy={忙着===id} />}
                      <div className="mt-1 text-[11px] text-mute">{String(x['目录'])}</div>
                    </fieldset>
                  );
                })}

              </div>
            )}
          </Card>

        </div>
        <aside className="editorial-aside">
          <section className="section-index">
            <h2>使用边界</h2>            <p className="text-mute">插件页仅在点击后新标签打开；桌面端使用系统浏览器，不自动传递口令。只打开可信插件：同源页面不是安全沙箱。</p>
            <p className="text-mute">
              插件就是 <code>plugins\&lt;编号&gt;\</code> 一个文件夹（plugin.json + main.py），放进去点「装上」立刻生效；停用随时能再装上。
            </p>
          </section>
          <Card title={`分身的活（最近 ${活.length}）`} extra={<Btn onClick={s.reload}>刷新</Btn>}>
            {s.loading? (
              <Loading what="读分身" />
            ):s.err? (
              <Err msg={s.err} />
            ):活.length? (
              <div className="max-h-[52vh] overflow-auto">
                {活.map((j,i) => (
                  <div key={i} className="border-b border-line py-1 last:border-0">
                    <div className="flex items-center gap-2">
                      <Tag tone={j['状态']==='干完了'? 'ok':'bad'}>{String(j['状态'])}</Tag>
                      <span className="min-w-0 flex-1 truncate">{String(j['任务'])}</span>
                      <span className="text-mute">{num(j['轮数'])} 轮</span>
                      <span className="text-mute">{j['用时秒']!==undefined&&j['用时秒']!==null? `${num(j['用时秒'])} 秒`:''}</span>
                      <span className="text-mute">{ts(j['ts_ms'])}</span>
                    </div>
                    {String(j['结论']||'').trim()? <div className="text-mute">{cut(String(j['结论']),220)}</div>:null}
                  </div>
                ))}
              </div>
            ):(
              <p className="text-mute">她还没派过分身。让她用 spawn_subagent 工具试试。</p>
            )}
          </Card>
        </aside>
      </div>
    </>
  );
}
