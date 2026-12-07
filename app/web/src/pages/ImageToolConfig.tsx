import { useEffect,useRef,useState } from 'react';
import { api } from '../lib/api';
import { Btn,Err,Field,Loading } from '../components/ui';
import { ImageGenerationSettings } from './ImageGenerationSettings';

const pluginId='org.zhuniao.image-generation';
const path=`/plugin-settings/${pluginId}`;
type Entry={file:string;model:string;trigger:string;default_weight:number;description:string};
type Row=Omit<Entry,'default_weight'>&{id:string;weight:string};
type Catalog={lora_catalog:Record<string,Entry>;lora_revision:string;lora_catalog_error?:string|null};
const emptyRow=():Row=>({id:'',file:'',model:'',trigger:'',weight:'1',description:''});
function readCatalog(data:Catalog):Row[] {
  if(!data||typeof data.lora_revision!=='string'||!data.lora_catalog||typeof data.lora_catalog!=='object'||Array.isArray(data.lora_catalog)||data.lora_catalog_error) throw Error('LoRA 清单不可用，请检查清单配置后重新读取。');
  return Object.entries(data.lora_catalog).map(([id,item])=>{
    if(!item||typeof item.file!=='string'||typeof item.model!=='string'||typeof item.trigger!=='string'||typeof item.description!=='string'||typeof item.default_weight!=='number'||!Number.isFinite(item.default_weight)) throw Error('LoRA 清单格式无效。');
    return {id,file:item.file,model:item.model,trigger:item.trigger,description:item.description,weight:String(item.default_weight)};
  });
}
function catalogFrom(rows:Row[]) {
  const entries:Record<string,Entry>=Object.create(null);
  for(const row of rows) {
    if(!/^[a-z][a-z0-9_]*$/.test(row.id)||Object.prototype.hasOwnProperty.call(entries,row.id)) throw Error('ID 必须为小写字母开头，仅含小写字母、数字、下划线，且不可重复。');
    if(!['moss','anima'].includes(row.model)) throw Error('请选择兼容模型 MOSS 或 Anima。');
    if(!row.file.startsWith('loras/')||row.file.includes('\\')||row.file.includes(':')||row.file.split('/').some(part=>!part||part==='.'||part==='..'||/[ .]$/.test(part))||!row.file.endsWith('.safetensors')||/[\x00-\x1f\x7f]/.test(row.file)) throw Error('文件须为 loras/ 开头的相对 .safetensors 路径，不含反斜线、盘符、路径穿越或段尾空格和点。');
    if(!row.weight.trim()||!Number.isFinite(Number(row.weight))||Math.abs(Number(row.weight))>100) throw Error('权重必须为 [-100,100] 内的有限数字。');
    entries[row.id]={file:row.file,model:row.model,trigger:row.trigger,default_weight:Number(row.weight),description:row.description};
  }
  return entries;
}

export default function ImageToolConfig() {
  const [enabled,setEnabled]=useState(false);
  const [rows,setRows]=useState<Row[]>([]);
  const [revision,setRevision]=useState('');
  const [loaded,setLoaded]=useState(false);
  const [pending,setPending]=useState('');
  const [error,setError]=useState('');
  const [notice,setNotice]=useState('');
  const [availability,setAvailability]=useState('正在读取插件状态。');
  const dirty=useRef(false);
  const request=useRef<AbortController|null>(null);
  const fileInput=useRef<HTMLInputElement|null>(null);

  const load=async (confirm=true) => {
    if(request.current||(confirm&&dirty.current&&!window.confirm('有未保存的 LoRA 草稿，重新读取会丢弃草稿。继续？'))) return;
    const controller=new AbortController(); request.current=controller;
    setPending('load'); setError(''); setNotice('');
    try {
      const plugins=await api.request<{插件:{id:string;开着:boolean;出错?:string}[]}>('/plugins',{signal:controller.signal});
      if(request.current!==controller||controller.signal.aborted) return;
      if(!Array.isArray(plugins?.插件)) throw Error('插件状态格式无效');
      const plugin=plugins.插件.find(item=>item.id===pluginId);
      const available=plugin?.开着===true&&!plugin.出错;
      setEnabled(!!available);
      setAvailability(available?'':'生图插件已关闭或不可用，请到插件页检查并启用；此处不会自动启用或重载。');
      if(!available) { setLoaded(false); return; }
      const data=await api.request<Catalog>(path,{signal:controller.signal});
      if(request.current!==controller||controller.signal.aborted) return;
      const incoming=readCatalog(data);
      setRows(incoming); setRevision(data.lora_revision); setLoaded(true); dirty.current=false;
    } catch {
      if(request.current===controller&&!controller.signal.aborted) {
        setLoaded(false);
        setAvailability('插件状态或 LoRA 清单不可用，请到插件页检查；此处不会自动启用或重载。');
        setError('读取 LoRA 清单或插件状态失败（清单可能损坏），草稿已保留；请到插件页检查后手动重新读取。');
      }
    } finally { if(request.current===controller) { request.current=null; setPending(''); } }
  };
  useEffect(()=>{
    void load(false);
    return ()=>{request.current?.abort();request.current=null;};
  },[]);

  const change=(index:number,key:keyof Row,value:string)=>{
    dirty.current=true; setNotice(''); setRows(previous=>previous.map((row,i)=>i===index?{...row,[key]:value}:row));
  };
  const save=async()=>{
    if(!enabled||!loaded||request.current) return;
    let catalog:Record<string,Entry>;
    try { catalog=catalogFrom(rows); } catch(e) { setError((e as Error).message); return; }
    if(!window.confirm('将保存完整 LoRA 清单；移除的条目只从清单删除，不删除物理权重文件。继续保存？')) return;
    const controller=new AbortController(); request.current=controller;
    setPending('save');setError('');setNotice('');
    try {
      const data=await api.request<Catalog>(path,{method:'POST',body:JSON.stringify({lora_catalog:catalog,lora_revision:revision}),signal:controller.signal});
      if(request.current!==controller||controller.signal.aborted) return;
      const incoming=readCatalog(data);
      setRows(incoming);setRevision(data.lora_revision);dirty.current=false;
      setNotice('LoRA 清单已保存，无需重启；未自动生成或重载插件。');
    } catch(e) {
      if(request.current===controller&&!controller.signal.aborted) setError(`保存 LoRA 清单失败或版本冲突：${e instanceof Error?e.message:String(e)}。草稿已保留。请确认后重试；如需获取最新版本，请手动重新读取（会确认丢弃草稿）。`);
    } finally { if(request.current===controller) {request.current=null;setPending('');} }
  };
  const install=async(file:File)=>{
    if(!enabled||!loaded||request.current) return;
    if(!/\.safetensors$/.test(file.name)) {setError('仅可安装本地 .safetensors 文件。');return;}
    const controller=new AbortController();request.current=controller;
    setPending('install');setError('');setNotice('');
    try {
      const data=await api.request<{ok:boolean;file:string}>(`/image-loras/install?filename=${encodeURIComponent(file.name)}`,{method:'POST',body:file,headers:{'Content-Type':'application/octet-stream'},signal:controller.signal});
      if(request.current!==controller||controller.signal.aborted) return;
      if(data?.ok!==true||typeof data.file!=='string'||!data.file) throw Error('Invalid install response');
      setRows(previous=>[...previous,{...emptyRow(),file:data.file}]);dirty.current=true;
      setNotice('文件已安装，已新增草稿行；请补全 ID、兼容模型、触发词与画风描述，再单独保存清单。安装不等于注册或已验证兼容，未自动生成。');
    } catch(e) {
      if(request.current===controller&&!controller.signal.aborted) setError(`安装 LoRA 失败：${e instanceof Error?e.message:String(e)}。草稿已保留；请检查文件与插件状态。同名文件不可覆盖。`);
    } finally { if(request.current===controller) {request.current=null;setPending('');if(fileInput.current)fileInput.current.value='';} }
  };
  const cancel=()=>{
    request.current?.abort();request.current=null;setPending('');
    if(fileInput.current)fileInput.current.value='';
    setNotice('已取消安装请求，草稿已保留；服务端是否已写入文件请在重试前核实。');
  };

  return <div className="flex min-w-0 flex-col gap-4">
    {availability&&<p role="status">{availability} <a className="text-accent underline" href="#plugins">前往插件页</a></p>}
    <ImageGenerationSettings enabled={enabled} />
    <section className="flex min-w-0 flex-col gap-2" aria-label="LoRA 清单配置">
      <h2>本地 LoRA 清单与画风描述</h2>
      <p className="text-mute">清单独立保存，不修改基础生图配置或密钥。删除仅移除清单项，不删除物理权重文件；保存前会再次确认。</p>
      {pending==='load'&&<Loading what="读 LoRA 清单与插件状态" />}
      <fieldset disabled={!enabled||!loaded||!!pending} className="flex min-w-0 flex-col gap-3">
        {rows.map((row,index)=><div key={index} className="flex min-w-0 flex-col gap-2 border-b border-line py-3" role="group" aria-label={`LoRA 第 ${index+1} 项`}>
          <Field label="ID"><input aria-label={`LoRA ${index+1} ID`} value={row.id} onChange={e=>change(index,'id',e.target.value)} /></Field>
          <Field label="兼容模型"><select aria-label={`LoRA ${index+1} 兼容模型`} value={row.model} onChange={e=>change(index,'model',e.target.value)}><option value="">请选择</option><option value="moss">MOSS</option><option value="anima">Anima</option></select></Field>
          <Field label="相对文件路径"><input aria-label={`LoRA ${index+1} 相对文件路径`} value={row.file} onChange={e=>change(index,'file',e.target.value)} placeholder="loras/name.safetensors" /></Field>
          <Field label="触发词"><input aria-label={`LoRA ${index+1} 触发词`} value={row.trigger} onChange={e=>change(index,'trigger',e.target.value)} /></Field>
          <Field label="默认权重"><input aria-label={`LoRA ${index+1} 默认权重`} type="number" step="any" value={row.weight} onChange={e=>change(index,'weight',e.target.value)} /></Field>
          <Field label="画风 description"><textarea aria-label={`LoRA ${index+1} 画风 description`} rows={3} value={row.description} onChange={e=>change(index,'description',e.target.value)} /></Field>
          <Btn kind="danger" onClick={()=>{dirty.current=true;setRows(previous=>previous.filter((_,i)=>i!==index));setNotice('已从草稿移除，尚未保存；物理权重文件不会删除。');}}>删除此清单项</Btn>
        </div>)}
        <Btn onClick={()=>{dirty.current=true;setRows(previous=>[...previous,emptyRow()]);setNotice('');}}>新增清单项</Btn>
        <label className="flex flex-col gap-2">安装本地 LoRA 文件<input ref={fileInput} type="file" accept=".safetensors" disabled={!enabled||!loaded||!!pending} onChange={e=>{const file=e.target.files?.[0];if(file)void install(file);}} /></label>
        <p className="text-mute">只安装所选本地文件，不联网下载；同名文件拒绝覆盖。安装成功后新增草稿，不会自动保存清单或验证模型兼容性。</p>
      </fieldset>
      {pending==='install'&&<div role="status">正在安装… <Btn onClick={cancel}>取消安装</Btn></div>}
      {error&&<Err msg={error} />}
      {notice&&<p role="status">{notice}</p>}
      <div className="flex flex-wrap gap-2"><Btn disabled={!!pending} onClick={()=>void load()}>重新读取 LoRA 清单</Btn><Btn kind="primary" disabled={!enabled||!loaded||!!pending} onClick={()=>void save()}>{pending==='save'?'保存中…':'保存 LoRA 清单'}</Btn></div>
    </section>
  </div>;
}
