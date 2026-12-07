/** 印象 & 承诺：她对每个人记下的看法，和说好了要做的事。分开看，能加能删。 */
import { useRef, useState } from 'react';
import { api, errText } from '../lib/api';
import { Area,Btn,Card,Confirm,Err,Field,Input,Loading,Modal,Select,Tag,useLoad,useToast } from '../components/ui';
import { arr,cut,num,pick,ts } from '../lib/format';
import { PROFILE_SECTIONS } from '../lib/profileSections';

function AddImpression({ kind, onClose, onSaved }: { kind: '印象'|'承诺'; onClose: () => void; onSaved: () => void }) {
  const [content, setContent] = useState('');
  const [who, setWho] = useState('');
  const [section, setSection] = useState<string>(kind === '承诺' ? '待回应与约定' : '');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const running = useRef(false);
  const close = () => { if (!running.current) onClose(); };
  const save = async () => {
    if (running.current) return;
    if (!PROFILE_SECTIONS.some(title => title === section)) { setError('请选择七栏目之一'); return; }
    if (!content.trim()) { setError('请填写内容'); return; }
    running.current = true; setBusy(true); setError('');
    try {
      const result = await api.post('/impressions', { 内容: content.trim(), 谁: who, 类型: kind, 栏目: section });
      if (result?.ok !== true) throw new Error('后台未确认保存成功，请重试');
      onSaved();
      onClose();
    } catch (e) { setError(errText(e)); }
    finally { running.current = false; setBusy(false); }
  };
  return <Modal title={`记一条${kind}`} onClose={close} width={620}>
    <form className="flex flex-col gap-3" onSubmit={(e) => { e.preventDefault(); void save(); }} onKeyDown={(e) => { if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); void save(); } }}>
      <p className="text-[12px] text-mute">{kind === '承诺' ? '「说好了要做的事」她会一直惦记' : '她对人的看法，一条一句'}</p>
      <fieldset disabled={busy} className="flex flex-col gap-3">
        <Field label="栏目"><Select label="栏目" value={section} onChange={setSection} options={[{ value: '', label: '请选择栏目' }, ...PROFILE_SECTIONS.map(title => ({ value: title, label: title }))]} /></Field>
        <Field label="写一句"><Area label="写一句" value={content} onChange={setContent} rows={3} placeholder="一句话，写具体点" /></Field>
        <Field label="记在谁名下"><Input label="记在谁名下" value={who} onChange={setWho} placeholder="留空 = 记在主人名下；填 uid 更准" /></Field>
      </fieldset>
      {error && <Err msg={`存不上：${error}`} />}
      <div className="flex justify-end gap-2">
        <button type="button" disabled={busy} onClick={close}>取消</button>
        <button type="submit" className="primary" disabled={busy || !content.trim() || !PROFILE_SECTIONS.some(title => title === section)}>{busy ? '存着…' : '存（Ctrl+Enter）'}</button>
      </div>
    </form>
  </Modal>;
}

export default function Impressions() {
  const toast=useToast();
  const [kw,setKw]=useState('');
  const list=useLoad(() => api.get<Record<string,any>>(`/impressions?limit=500${kw? `&keyword=${encodeURIComponent(kw)}`:''}`),[kw]);
  const [add,setAdd]=useState<'印象'|'承诺'|null>(null);
  const [del,setDel]=useState<Record<string,any>|null>(null);

  const 全部=arr<Record<string,any>>(list.data?.['列表']);
  const 印象=全部.filter((m) => String(pick(m,'kind','类型')||'印象')!=='承诺');
  const 承诺=全部.filter((m) => String(pick(m,'kind','类型')||'印象')==='承诺');

  const 行=(m: Record<string,any>) => (
    <div className="flex items-start gap-2 border-b border-line py-1 text-[13px] last:border-0">
      <span className="w-20 shrink-0 truncate text-mute" title={String(pick(m,'nickname','who')||'')}>
        {String(pick(m,'nickname','who')||'某人')}
      </span>
      <span className="min-w-0 flex-1 whitespace-pre-wrap">{cut(pick(m,'content','内容'),160)}</span>
      <span className="shrink-0 text-[11px] text-mute">{ts(pick<number>(m,'ts_ms'))}</span>
      <Btn kind="danger" className="!px-1.5 !py-px text-[11px]" onClick={() => setDel(m)}>
        删
      </Btn>
    </div>
  );

  return (
    <>
      <header className="chapter-intro">
        <p className="eyebrow">翠竹手札 · 印象与承诺</p>
        <p>将对人的看法与答应的事分开归档；划掉一条，就是让她忘记这件事。</p>
      </header>
      <div className="editorial-layout">
        <div className="editorial-main">

          <div className="flex flex-col gap-6">
            <Card title={`印象（${印象.length}）`}>
              <div className="flex max-h-[56vh] flex-col overflow-auto">
                {印象.length? 印象.map(行):<p className="py-4 text-center text-mute">还没有印象。</p>}
              </div>
            </Card>
            <Card title={`承诺（${承诺.length}）`} extra={承诺.length? <Tag tone="leaf">说好的要认账</Tag>:undefined}>
              <div className="flex max-h-[56vh] flex-col overflow-auto">
                {承诺.length? 承诺.map(行):<p className="py-4 text-center text-mute">还没有承诺。</p>}
              </div>
            </Card>
          </div>

        </div>
        <aside className="editorial-aside">
          <Card
            title={`印象 & 承诺（${num(list.data?.['列表']?.length)} 条）`}
            extra={
              <>
                <div className="w-56">
                  <Input value={kw} onChange={setKw} placeholder="按内容 / 人搜…" />
                </div>
                <Btn onClick={() => setAdd('印象')}>记印象</Btn>
                <Btn onClick={() => setAdd('承诺')}>记承诺</Btn>
                <Btn onClick={list.reload}>刷新</Btn>
              </>
            }
          >
            {list.loading? (
              <Loading what="翻印象" />
            ):list.err? (
              <Err msg={list.err} />
            ):(
              <p className="text-[12px] text-mute">印象 = 她对人的看法；承诺 = 说好了要做的事。都是一条一行，删了她就忘了。</p>
            )}
          </Card>
        </aside>
      </div>
      {add&&(
        <AddImpression key={add} kind={add} onClose={() => setAdd(null)} onSaved={() => { toast('记下了','ok'); list.reload(); }} />
      )}

      {del&&(
        <Confirm
          question="把这条划掉？删了她就忘了这事。"
          note={cut(pick(del,'content','内容'),120)}
          onClose={() => setDel(null)}
          onYes={async () => {
            await api.del(`/impressions/${num(pick(del,'id'))}`);
            toast('划掉了','ok');
            list.reload();
          }}
        />
      )}
    </>
  );
}
