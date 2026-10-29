import { useEffect,useRef,useState } from 'react';
import { api } from '../lib/api';
import { Btn,Err,Field,Input,Loading } from '../components/ui';

const id='org.zhuniao.image-generation';
const path=`/plugin-settings/${encodeURIComponent(id)}`;
type Draft={base_url:string;model:string;api_key:string;clear_api_key:boolean};
type Settings={base_url:string;model:string;has_api_key:boolean};

export function ImageGenerationSettings({enabled,busy=false}:{enabled:boolean;busy?:boolean}) {
  const [draft,setDraft]=useState<Draft>({base_url:'',model:'gpt-image-2',api_key:'',clear_api_key:false});
  const [hasKey,setHasKey]=useState(false);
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
      if(!data||typeof data.base_url!=='string'||typeof data.model!=='string'||typeof data.has_api_key!=='boolean') throw new Error('Invalid settings');
      setDraft(prev => ({...prev,
        base_url:dirty.current.has('base_url')?prev.base_url:data.base_url,
        model:dirty.current.has('model')?prev.model:(data.model||'gpt-image-2'),
      }));
      setHasKey(data.has_api_key);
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
    const base_url=draft.base_url.trim(),model=draft.model.trim();
    try {
      const url=new URL(base_url);
      if(!['https:','http:'].includes(url.protocol)||url.username||url.password||url.search||url.hash||!model) throw new Error('Invalid input');
    } catch { setError('请填写有效的 HTTP(S) Base URL（不含凭据、查询或片段）和模型名。'); return; }
    const body={base_url,model,...(draft.clear_api_key?{clear_api_key:true}:draft.api_key.trim()?{api_key:draft.api_key.trim()}: {})};
    const controller=new AbortController();
    request.current=controller;
    setPending('save'); setError(''); setNotice('');
    try {
      await api.request(path,{method:'POST',body:JSON.stringify(body),signal:controller.signal});
      if(request.current!==controller||controller.signal.aborted) return;
      setHasKey(draft.clear_api_key?false:!!draft.api_key.trim()||hasKey);
      setDraft({base_url,model,api_key:'',clear_api_key:false});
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
      <p className="text-mute">此配置仅供本插件使用，不共享 DSH 生图配置。支持文本生图与参考图；参考图可用图库编号或本轮 QQ 图片预览（最多两张可选，每次使用一张），需要中转站支持 /images/edits。不会自动上传全部记忆。你在 QQ 私聊要求绘图时，模型可用现有 send_image 发回当前私聊。</p>
      {pending==='load'&&<Loading what="读生图配置" />}
      <fieldset disabled={pending==='save'} className="flex min-w-0 flex-col gap-2">
        <Field label="Base URL"><Input value={draft.base_url} onChange={v => change('base_url',v)} placeholder="https://host/v1" /></Field>
        <p className="text-[11px] text-mute">填写如 https://host/v1，调用时会追加 /images/generations。建议 HTTPS；HTTP 会明文传输密钥。密钥仅保存在本机配置，不回显。</p>
        <Field label="模型"><Input value={draft.model} onChange={v => change('model',v)} placeholder="gpt-image-2" /></Field>
        <p className="text-[11px] text-mute">默认 gpt-image-2，可按中转站支持的模型名称修改。</p>
        <Field label="API 密钥"><input className="min-w-0 flex-1" type="password" autoComplete="new-password" value={draft.api_key} disabled={draft.clear_api_key} onChange={e => change('api_key',e.target.value)} placeholder="留空保留已有密钥" /></Field>
        <p className="text-[11px] text-mute">{loaded?(hasKey?'已有密钥（不回显）':'尚未保存密钥'):'密钥状态未读取'}；留空不更改，保存成功后清空密码输入。</p>
        <label className="flex items-center gap-2"><input type="checkbox" checked={draft.clear_api_key} onChange={e => change('clear_api_key',e.target.checked)} />明确清除已保存的密钥</label>
      </fieldset>
      {error&&<Err msg={error} />}
      {notice&&<p role="status">{notice}</p>}
      <div className="flex flex-wrap gap-2">
        <Btn disabled={!!pending} onClick={() => setTick(n => n+1)}>重新读取配置</Btn>
        <Btn kind="primary" disabled={!!pending||!loaded} onClick={() => void save()}>{pending==='save'?'保存中…':'保存生图配置'}</Btn>
      </div>
      <p className="text-[11px] text-mute">保存仅更新配置，不调用生图接口，不产生生图费用；此处不提供付费测试按钮。</p>
    </section>
  );
}
