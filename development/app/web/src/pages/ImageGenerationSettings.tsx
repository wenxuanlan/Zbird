import { useEffect,useRef,useState } from 'react';
import { api } from '../lib/api';
import { Btn,Err,Field,Input,Loading } from '../components/ui';

const id='org.zhuniao.image-generation';
const path=`/plugin-settings/${encodeURIComponent(id)}`;
const localDefaults={comfy_url:'http://127.0.0.1:8188',comfy_width:768,comfy_height:768,comfy_steps:25,comfy_edit_steps:30,comfy_anima_steps:30,comfy_timeout:1800,comfy_upscale:false};
type Local=typeof localDefaults;
const numbers=[['comfy_width','默认宽度'],['comfy_height','默认高度'],['comfy_steps','MOSS文生图步数'],['comfy_edit_steps','MOSS编辑步数'],['comfy_anima_steps','Anima文生图步数'],['comfy_timeout','等待秒数']] as const;
type Draft={max_reference_images:string;comfy_url:string;comfy_upscale:boolean}&Record<typeof numbers[number][0],string>;
type Settings={max_reference_images?:number}&Partial<Local>;

function validUrl(value:string) {
  try {
    const url=new URL(value);
    return ['https:','http:'].includes(url.protocol)&&!url.username&&!url.password&&!value.includes('?')&&!value.includes('#')&&(/^https?:\/\/(127\.0\.0\.1|\[::1\]|localhost)(?::[0-9]+)?(?:[/?#]|$)/i.test(value));
  } catch { return false; }
}
function localSettings(data:Partial<Local>):Local {
  const local={...localDefaults};
  for(const key of Object.keys(localDefaults) as (keyof Local)[]) if(data[key]!==undefined) Object.assign(local,{[key]:data[key]});
  if('comfy_upscale' in data&&typeof data.comfy_upscale!=='boolean') throw new Error('AI超分必须为布尔值。');
  if(typeof local.comfy_url!=='string'||!validUrl(local.comfy_url)) throw new Error('ComfyUI URL 必须为本机 HTTP(S) 地址（127.0.0.1、[::1] 或 localhost），不含凭据、查询或片段。');
  for(const [key,label] of numbers) {
    const value=local[key];
    if(!Number.isSafeInteger(value)||value<1||(key==='comfy_width'||key==='comfy_height'?value>16384||value%16!==0:key!=='comfy_timeout'&&value>10000)) throw new Error(`${label}必须为正安全整数；宽高须为16的倍数且不超过16384，步数不超过10000。`);
  }
  return local;
}
function localDraft(local:Local) {
  return {...local,comfy_width:String(local.comfy_width),comfy_height:String(local.comfy_height),comfy_steps:String(local.comfy_steps),comfy_edit_steps:String(local.comfy_edit_steps),comfy_anima_steps:String(local.comfy_anima_steps),comfy_timeout:String(local.comfy_timeout)};
}

export function ImageGenerationSettings({enabled,busy=false}:{enabled:boolean;busy?:boolean}) {
  const [draft,setDraft]=useState<Draft>({max_reference_images:'10',...localDraft(localDefaults)});
  const [loaded,setLoaded]=useState(false);
  const [pending,setPending]=useState('');
  const [error,setError]=useState('');
  const [notice,setNotice]=useState('');
  const [tick,setTick]=useState(0);
  const dirty=useRef(new Set<keyof Draft>());
  const request=useRef<AbortController|null>(null);

  useEffect(() => {
    setLoaded(false);
    setError('');
    setNotice('');
    if(!enabled||busy) { setPending(''); return; }
    const controller=new AbortController();
    request.current=controller;
    setPending('load');
    void api.request<Settings>(path,{signal:controller.signal}).then(data => {
      if(request.current!==controller||controller.signal.aborted) return;
      if(!data||(data.max_reference_images!==undefined&&(!Number.isSafeInteger(data.max_reference_images)||data.max_reference_images<1))) throw new Error('Invalid settings');
      const incoming={max_reference_images:String(data.max_reference_images??10),...localDraft(localSettings(data))};
      setDraft(prev => {
        const next={...prev};
        for(const key of Object.keys(incoming) as (keyof typeof incoming)[]) if(!dirty.current.has(key)) Object.assign(next,{[key]:incoming[key]});
        return next;
      });
      setLoaded(true);
    }).catch(() => {
      if(request.current===controller&&!controller.signal.aborted) setError('读取生图配置失败，请重试。草稿已保留。');
    }).finally(() => {
      if(request.current===controller) { request.current=null; setPending(''); }
    });
    return () => { request.current?.abort(); request.current=null; };
  },[enabled,busy,tick]);

  const change=<K extends keyof Draft>(key:K,value:Draft[K]) => {
    dirty.current.add(key);
    setDraft(prev => ({...prev,[key]:value}));
    setNotice('');
  };
  const save=async () => {
    if(!enabled||busy||!loaded||request.current) return;
    let local:Local;
    try {
      local=localSettings({comfy_url:draft.comfy_url.trim(),comfy_width:Number(draft.comfy_width),comfy_height:Number(draft.comfy_height),comfy_steps:Number(draft.comfy_steps),comfy_edit_steps:Number(draft.comfy_edit_steps),comfy_anima_steps:Number(draft.comfy_anima_steps),comfy_timeout:Number(draft.comfy_timeout),comfy_upscale:draft.comfy_upscale});
    } catch(e) { setError((e as Error).message); return; }
    const max_reference_images=Number(draft.max_reference_images);
    if(!/^[1-9][0-9]*$/.test(draft.max_reference_images)||!Number.isSafeInteger(max_reference_images)) { setError('参考图数量上限必须为正整数。'); return; }
    const body={max_reference_images,...local};
    const controller=new AbortController();
    request.current=controller;
    setPending('save'); setError(''); setNotice('');
    try {
      await api.request(path,{method:'POST',body:JSON.stringify(body),signal:controller.signal});
      if(request.current!==controller||controller.signal.aborted) return;
      setDraft({...draft,...localDraft(local),max_reference_images:String(max_reference_images)});
      dirty.current.clear();
      setNotice('配置已保存；未发起生图请求。');
    } catch {
      if(request.current===controller&&!controller.signal.aborted) setError('保存生图配置失败，草稿已保留；请确认后重试。');
    } finally {
      if(request.current===controller) { request.current=null; setPending(''); }
    }
  };

  if(!enabled) return <p className="mt-3 text-mute">先「装上」此插件，再配置独立生图服务。</p>;
  if(busy) return <p role="status" className="mt-3 text-mute">正在切换插件状态，请稍候再配置。</p>;
  return (
    <section className="mt-3 flex flex-col gap-2" aria-label="独立生图配置">
      <b className="font-normal">独立生图配置</b>
      <p className="text-mute">此配置仅供本插件使用，不共享 DSH 生图配置。支持文本生图与参考图；参考图可用图库编号或本轮 QQ 图片预览（本轮预览仍最多两张可用，可与图库编号混合多图）。不会自动上传全部记忆。你在 QQ 私聊要求绘图时，模型可用现有 send_image 发回当前私聊。</p>
      <p className="text-[11px] text-mute">generate_image 可逐次传 image_model=default/moss/anima；default 固定为 MOSS。list_image_models 查询固定模型及兼容 LoRA 文件是否存在，不代表服务运行或加载成功；loras 为字符串数组，项为 ID:权重，同模型 LoRA 可叠加。参考图支持 workspace 相对路径。Anima 支持单图角色参考，MOSS 支持参考图编辑，不承诺角色一致性。</p>
      {pending==='load'&&<Loading what="读生图配置" />}
      <fieldset disabled={pending==='save'} className="flex min-w-0 flex-col gap-2">
        <p className="text-mute">生图服务：本地ComfyUI（MOSS / Anima）</p>
          <Field label="ComfyUI URL"><Input label="ComfyUI URL" value={draft.comfy_url} onChange={v => change('comfy_url',v)} placeholder="http://127.0.0.1:8188" /></Field>
          {numbers.map(([key,label]) => <Field key={key} label={label}><input className="min-w-0 flex-1" type="number" min={key==='comfy_width'||key==='comfy_height'?16:1} max={key==='comfy_timeout'?undefined:key==='comfy_width'||key==='comfy_height'?16384:10000} step={key==='comfy_width'||key==='comfy_height'?16:1} value={draft[key]} onChange={e => change(key,e.target.value)} /></Field>)}
          <Field label="AI超分（2倍）"><input type="checkbox" checked={draft.comfy_upscale} onChange={e => change('comfy_upscale',e.target.checked)} /></Field>
          <p className="text-[11px] text-mute">默认关闭；开启后在生成/编辑后将宽高各放大2倍，size/默认宽高仍为基础尺寸。需要模型 RealESRGAN_x2plus.pth；保存不会自动提交任务。</p>
          <p className="text-[11px] text-mute">仅连接本机 ComfyUI（127.0.0.1、[::1] 或 localhost），无需 API 密钥。8GB 显存建议初始768×768，可调整；参考编辑 auto 按首图比例约1MP。更大分辨率可能更慢，生成需本地等待，实际耗时取决于本机配置与分辨率，不承诺速度。</p>
        <Field label="参考图数量上限"><input className="min-w-0 flex-1" type="number" min="1" step="1" value={draft.max_reference_images} onChange={e => change('max_reference_images',e.target.value)} /></Field>
        <p className="text-[11px] text-mute">默认10张，单次合并计算；当前 MOSS 编辑节点最多支持10张，实际还受此处配置上限限制。本轮预览仍最多两张，其余可用图库编号。</p>
      </fieldset>
      {error&&<Err msg={error} />}
      {notice&&<p role="status">{notice}</p>}
      <div className="flex flex-wrap gap-2">
        <Btn disabled={!!pending} onClick={() => setTick(n => n+1)}>重新读取配置</Btn>
        <Btn kind="primary" disabled={!!pending||!loaded} onClick={() => void save()}>{pending==='save'?'保存中…':'保存生图配置'}</Btn>
      </div>
      <p className="text-[11px] text-mute">保存仅更新配置，不自动提交本地任务；实际生成耗时取决于本机配置与分辨率。</p>
    </section>
  );
}
