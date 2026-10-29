/** 插件 · 本机 GPT-SoVITS 语音配置：只存地址、路径与文字，不合成、不上传、不发消息。 */
import { useEffect,useRef,useState } from 'react';
import { api } from '../lib/api';
import { Area,Btn,Err,Field,Input,Loading,Select } from '../components/ui';

const id='org.zhuniao.voice';
const path=`/plugin-settings/${encodeURIComponent(id)}`;
const DEFAULT_BASE='http://127.0.0.1:9880';
const LANGS=[{value:'zh',label:'中文'},{value:'en',label:'English'},{value:'ja',label:'日本語'},{value:'auto',label:'自动'}];
const LANG_VALUES=new Set(LANGS.map(x => x.value));
type Draft={base_url:string;ref_audio_path:string;prompt_text:string;prompt_lang:string;text_lang:string;speed:string};
type Settings={base_url:string;ref_audio_path:string;prompt_text:string;prompt_lang:string;text_lang:string;speed_factor:number};

// 只收本机 http 环回地址；远程主机、路径、凭据、查询、片段与控制字符一律拒绝。
function loopback(raw:string):string|null {
  if(/[\u0000-\u001F\u007F]/.test(raw)) return null;
  try {
    const url=new URL(raw.trim());
    const host=url.hostname.toLowerCase();
    if(url.protocol!=='http:'||url.username||url.password||url.search||url.hash) return null;
    if(host!=='localhost'&&host!=='127.0.0.1'&&host!=='[::1]') return null;
    if(url.pathname&&url.pathname!=='/') return null;
    return url.origin;
  } catch { return null; }
}
function wavPath(value:string):boolean {
  return /^(?:[A-Za-z]:[\\/]|\\\\|\/)/.test(value)&&/\.wav$/i.test(value);
}
function valid(data:Settings):boolean {
  return !!data
    &&typeof data.base_url==='string'&&typeof data.ref_audio_path==='string'&&typeof data.prompt_text==='string'
    &&LANG_VALUES.has(data.prompt_lang)&&LANG_VALUES.has(data.text_lang)
    &&typeof data.speed_factor==='number'&&Number.isFinite(data.speed_factor)
    &&data.speed_factor>=0.5&&data.speed_factor<=2;
}

export function VoiceSettings({enabled,busy=false}:{enabled:boolean;busy?:boolean}) {
  const [draft,setDraft]=useState<Draft>({base_url:DEFAULT_BASE,ref_audio_path:'',prompt_text:'',prompt_lang:'zh',text_lang:'zh',speed:'1'});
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
      if(!valid(data)) throw new Error('Invalid settings');
      setDraft(prev => ({...prev,
        base_url:dirty.current.has('base_url')?prev.base_url:data.base_url,
        ref_audio_path:dirty.current.has('ref_audio_path')?prev.ref_audio_path:data.ref_audio_path,
        prompt_text:dirty.current.has('prompt_text')?prev.prompt_text:data.prompt_text,
        prompt_lang:dirty.current.has('prompt_lang')?prev.prompt_lang:data.prompt_lang,
        text_lang:dirty.current.has('text_lang')?prev.text_lang:data.text_lang,
        speed:dirty.current.has('speed')?prev.speed:String(data.speed_factor),
      }));
      setLoaded(true);
    }).catch(() => {
      if(request.current===controller&&!controller.signal.aborted) setError('读取语音配置失败，请重试。草稿已保留。');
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
    const base_url=loopback(draft.base_url);
    const ref_audio_path=draft.ref_audio_path.trim();
    const speed_factor=Number(draft.speed);
    if(!base_url) { setError('Base URL 仅允许 http://127.0.0.1 或 http://localhost 本机地址（可带端口，不含路径、凭据、查询或片段）。'); return; }
    if(!LANG_VALUES.has(draft.prompt_lang)||!LANG_VALUES.has(draft.text_lang)) { setError('请选择有效语言：中文、English、日本語或自动。'); return; }
    if(!Number.isFinite(speed_factor)||speed_factor<0.5||speed_factor>2) { setError('语速倍数需为 0.5 到 2 之间的数字。'); return; }
    if(ref_audio_path&&!wavPath(ref_audio_path)) { setError('参考音频需填写本机绝对 .wav 路径（如 D:\\voice\\ref.wav）。'); return; }
    const body={base_url,ref_audio_path,prompt_text:draft.prompt_text,prompt_lang:draft.prompt_lang,text_lang:draft.text_lang,speed_factor};
    const controller=new AbortController();
    request.current=controller;
    setPending('save'); setError(''); setNotice('');
    try {
      await api.request(path,{method:'POST',body:JSON.stringify(body),signal:controller.signal});
      if(request.current!==controller||controller.signal.aborted) return;
      setDraft({base_url,ref_audio_path,prompt_text:draft.prompt_text,prompt_lang:draft.prompt_lang,text_lang:draft.text_lang,speed:String(speed_factor)});
      dirty.current.clear();
      setNotice('配置已保存；未测试合成，也未发送 QQ 语音。');
    } catch {
      if(request.current===controller&&!controller.signal.aborted) setError('保存语音配置失败，草稿已保留；请确认后重试。');
    } finally {
      if(request.current===controller) { request.current=null; setPending(''); }
    }
  };

  if(!enabled) return <p className="mt-3 text-mute">先「装上」此插件，再配置本机语音服务。</p>;
  if(busy) return <p role="status" className="mt-3 text-mute">正在切换插件状态，请稍候再配置。</p>;
  return (
    <section className="mt-3 flex flex-col gap-2" aria-label="本机语音合成配置">
      <b className="font-normal">本机语音合成配置（GPT-SoVITS）</b>
      <p className="text-mute">插件调用另行安装并启动、且已加载目标权重的本机 GPT-SoVITS api_v2；不自动切换权重，也不降级为其它音色。参考音频必须是你有权使用、文字稿准确无误的本机 .wav 文件。此处只保存配置，不上传文件、不测试合成、不发送 QQ 语音。插件提供 send_voice 工具由模型按需选用，不会把所有回复强制转成语音，也没有概率或时段限制。</p>
      {pending==='load'&&<Loading what="读语音配置" />}
      <fieldset disabled={pending==='save'} className="flex min-w-0 flex-col gap-2">
        <Field label="Base URL"><Input label="Base URL" value={draft.base_url} onChange={v => change('base_url',v)} placeholder="http://127.0.0.1:9880" /></Field>
        <p className="text-[11px] text-mute">仅允许 http://127.0.0.1 或 http://localhost 本机地址（可带端口）；不允许远程主机，也不接受路径、凭据、查询或片段。</p>
        <Field label="参考音频"><Input label="参考音频" value={draft.ref_audio_path} onChange={v => change('ref_audio_path',v)} placeholder="D:\\voice\\音色参考.wav" /></Field>
        <p className="text-[11px] text-mute">填写本机 GPT-SoVITS 服务进程可读取的绝对 .wav 路径；只保存路径，不上传音频。</p>
        <Field label="参考音频文字"><Area rows={3} label="参考音频文字" value={draft.prompt_text} onChange={v => change('prompt_text',v)} placeholder="逐字填写参考音频实际说出的内容" /></Field>
        <p className="text-[11px] text-mute">文字必须与参考音频逐字一致，且你对音频有合法使用权；不准确会明显影响音色与发音。</p>
        <Field label="参考音频语言"><Select label="参考音频语言" value={draft.prompt_lang} onChange={v => change('prompt_lang',v)} options={LANGS} /></Field>
        <Field label="合成语言"><Select label="合成语言" value={draft.text_lang} onChange={v => change('text_lang',v)} options={LANGS} /></Field>
        <p className="text-[11px] text-mute">auto 交给服务自动判断，可能误判；中英日混合文本建议按主要语言选择。</p>
        <Field label="语速倍数"><input className="min-w-0 flex-1" type="number" min="0.5" max="2" step="0.05" inputMode="decimal" aria-label="语速倍数" value={draft.speed} onChange={e => change('speed',e.target.value)} /></Field>
        <p className="text-[11px] text-mute">0.5–2 之间的数字，1 为原速；只传给合成接口。</p>
      </fieldset>
      {error&&<Err msg={error} />}
      {notice&&<p role="status">{notice}</p>}
      <div className="flex flex-wrap gap-2">
        <Btn disabled={!!pending} onClick={() => setTick(n => n+1)}>重新读取配置</Btn>
        <Btn kind="primary" disabled={!!pending||!loaded} onClick={() => void save()}>{pending==='save'?'保存中…':'保存语音配置'}</Btn>
      </div>
      <p className="text-[11px] text-mute">保存只写入配置，不调用 GPT-SoVITS、不生成语音、不产生费用；插件启用/停用请使用上方插件卡片。</p>
    </section>
  );
}
