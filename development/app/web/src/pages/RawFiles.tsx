/** 原始文件：json/jsonl/log 原文，整段覆盖保存。存之前自动 .bak-panel 备份（1.0 的安全垫，后端代做）。 */
import { useState } from 'react';
import { api,errText } from '../lib/api';
import { Area,Btn,Card,Confirm,Err,Loading,useLoad,useToast } from '../components/ui';
import { arr,bytes,pick,ts } from '../lib/format';

type Entry=Record<string,any>;

export default function RawFiles() {
  const toast=useToast();
  const [dir,setDir]=useState('data');
  const list=useLoad(() => api.get<Record<string,any>>(`/raw/list?dir=${encodeURIComponent(dir || '.')}`),[dir]);
  const [open,setOpen]=useState('');
  const file=useLoad(
    () => (open? api.get<Record<string,any>>(`/raw/file?path=${encodeURIComponent(open)}`):Promise.resolve(null)),
    [open],
  );
  const [draft,setDraft]=useState<{base:string; text:string}|null>(null);
  const [saving,setSaving]=useState<object | null>(null);
  const [failure,setFailure]=useState<{draft:object;message:string}|null>(null);
  const error = failure && failure.draft === draft ? failure.message : '';
  const matching = open && String(file.data?.['相对路径'] || '').replaceAll('\\','/') === open.replaceAll('\\','/');
  const loaded = matching && typeof file.data?.['原文']==='string' ? file.data['原文'] as string : null;
  const text = draft?.text ?? loaded ?? '';
  const dirty = !!draft;
  const conflict = dirty && loaded !== null && loaded !== draft.base;

  const 条目=arr<Entry>(list.data?.['目录']);
  const 根=String(list.data?.['根']||'');

  const loadFile=(rel: string) => {
    if (open===rel || saving || (dirty && !window.confirm('放弃未保存的原文，打开另一个文件？'))) return;
    setOpen(rel);
    setDraft(null);
    setFailure(null);
  };

  const 保存=async () => {
    if(!open || !draft || conflict || file.err || loaded===null) throw new Error('请核对当前文件');
    try {
      const got=await api.put<Record<string,any>>('/raw/file',{ 路径: open,原文: text });
      toast(`存好了。备份在 ${String(got['备份']||'.bak-panel')}`,'ok');
      // 关闭确认框后 PUT 仍可能在途。迟到回执不能清除下一份稿件或关掉它的确认框。
      setDraft(current => current === draft ? null : current);
      setFailure(current => current?.draft === draft ? null : current);
      list.reload();
      file.reload();
    } catch(e) {
      setFailure({draft, message:errText(e)});
      throw e;
    }
  };

  const 上层=() => {
    const parts=dir.split('/').filter(Boolean);
    parts.pop();
    setDir(parts.join('/'));
  };

  const 面包=dir? dir.split('/').map((p,i,a) => ({ 名: p,到: a.slice(0,i+1).join('/') })):[];

  return (
    <>
      <header className="chapter-intro">
        <p className="eyebrow">翠竹手札 · 原始文稿</p>
        <p>选择目录中的文件，再核对原文。保存为整段覆盖，不是逐项合并。</p>
      </header>
      <div className="editorial-layout">
        <div className="editorial-main">

          <Card
            title={open? `原文 · ${open}`:'原文'}
            extra={
              open? (
                <>
                  {dirty&&<span className="text-[11px] text-warn">改了没存</span>}
                  <Btn onClick={() => {
                    if (dirty && !window.confirm('放弃未保存的原文并重读？')) return;
                    setDraft(null); setFailure(null); file.reload();
                  }}>重读</Btn>
                  <Btn kind="primary" disabled={!!saving||!dirty||conflict||!!file.err||loaded===null} onClick={() => setSaving({})}>
                    存
                  </Btn>
                </>
              ):(
                <span className="text-mute">从目录索引点一个文件</span>
              )
            }
          >
            {!open? (
              <p className="py-6 text-center text-mute">json / jsonl / log / toml / py / ps1 都能看。存之前会自动留一份 .bak-panel。</p>
            ):file.err && !dirty? (
              <Err msg={file.err} />
            ):loaded===null? (
              <Loading what="读原文" />
            ):(
              <div className="flex flex-col gap-2">
                <p className="text-[11px] text-mute">
                  {String((file.data as Record<string,any>)?.['路径']||'')} · {bytes(pick(file.data as Record<string,any>,'多大'))}
                </p>
                <Area label={`原文 ${open}`} value={text} onChange={(v) => {
                  setFailure(null);
                  setDraft(v===loaded ? null : {base:draft?.base ?? loaded, text:v});
                }} rows={26} />
                {conflict && <Err msg="文件原文已变，草稿保留。可先复制草稿，再重读。" />}
                {(error || file.err) && <Err msg={error || file.err} />}
                <p className="text-[11px] text-mute">整段覆盖保存。改坏了怎么办：把同名 .bak-panel 文件改回原名就能回滚。</p>
              </div>
            )}
          </Card>

        </div>
        <aside className="editorial-aside">
          <section className="section-index">
            <h2>目录索引</h2>
            <Card
              title={dir? `浏览 · ${dir}`:'浏览 · 根目录'}
              extra={<Btn onClick={list.reload}>刷新</Btn>}
            >
              <div className="mb-2 flex flex-wrap gap-1 text-[11px]">
                <Btn className="!px-1.5 !py-px text-[11px]" onClick={() => setDir('')}>
                  根
                </Btn>
                {面包.map((b) => (
                  <Btn key={b.到} className="!px-1.5 !py-px text-[11px]" onClick={() => setDir(b.到)}>
                    {b.名}
                  </Btn>
                ))}
                {dir&&(
                  <Btn className="!px-1.5 !py-px text-[11px]" onClick={上层}>
                    ← 上一层
                  </Btn>
                )}
              </div>
              {list.loading? (
                <Loading what="列目录" />
              ):list.err? (
                <Err msg={list.err} />
              ):(
                <div className="flex max-h-[68vh] flex-col gap-0.5 overflow-auto text-[12px]">
                  <p className="mb-1 text-[11px] text-mute">{根}</p>
                  {条目.length? (
                    条目.map((f,i) => {
                      const rel=String(f['路径']||'').replaceAll('\\','/');
                      const 是目录=!!f['是目录'];
                      const 名=String(f['名字']||'');
                      return (
                        <button
                          key={i}
                          onClick={() => (是目录? setDir(rel):loadFile(rel))}
                          className={`border-0 bg-transparent px-1 py-0.5 text-left ${rel===open? 'bg-ink-3 text-leaf':'text-body hover:text-leaf'}`}
                        >
                          <span className="flex items-baseline gap-2">
                            <b className="min-w-0 flex-1 truncate font-normal">{名}</b>
                            {!是目录&&<span className="shrink-0 text-[10px] text-mute">{bytes(f['多大'])} · {ts(f['什么时候'])}</span>}
                          </span>
                        </button>
                      );
                    })
                  ):(
                    <p className="py-3 text-center text-mute">这层没有能看的文件。</p>
                  )}
                </div>
              )}
            </Card>
          </section>
        </aside>
      </div>
      {saving&&open&&(
        <Confirm
          question={`整段覆盖保存 ${open}？`}
          note="保存前会把当前版本另存为 .bak-panel，替换上次备份。"
          yesLabel="覆盖存"
          onClose={() => setSaving(current => current === saving ? null : current)}
          onYes={async () => {
            await 保存();
          }}
        />
      )}
    </>
  );
}
