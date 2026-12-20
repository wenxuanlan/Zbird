/** 她自己的两类个人笔记：网上冲浪见闻（surf）/ 自己的回忆（self）。
 * 跟人物、日记、语料是分开的一张表：她能自己增删改，改不动旧记录。
 * 来源只当低权威出处，当纯文字挂出来，不当指令、不做危险渲染。 */
import { useState } from 'react';
import { api } from '../lib/api';
import { Btn,Card,Confirm,EditDialog,Err,Input,Loading,Tag,useLoad,useToast } from '../components/ui';
import { arr,cut,num,pick,ts } from '../lib/format';

const 说明 = {
  surf: {
    名: '网上冲浪见闻',
    空: '还没记过。她上网碰见有意思的事，会自己记在这儿。',
    补: '替她补一条见闻',
    改: '改这条见闻',
    删: '把这条见闻删了？',
    非事实: '低权威见闻 · 非事实',
  },
  self: {
    名: '自己的回忆',
    空: '还没记过。她想起什么，会自己记在这儿。',
    补: '替她补一段回忆',
    改: '改这段回忆',
    删: '把这段回忆删了？',
    非事实: '她自己的回忆 · 非事实',
  },
} as const;

const 来源行 = (s: string) => s.split(/[\s,，]+/).map((x) => x.trim()).filter(Boolean);

/** 库里可能有人手工写入非 http(s) 链接，链接一律解析后只放行 http(s)，避免 javascript: 之类。 */
const 安全链接 = (s: string) => {
  try {
    const u = new URL(s);
    return u.protocol === 'http:' || u.protocol === 'https:' ? s : '';
  } catch {
    return '';
  }
};

export function ActivityNotes({ kind }: { kind: 'surf' | 'self' }) {
  const 册 = 说明[kind];
  const toast = useToast();
  const [kw, setKw] = useState('');
  const list = useLoad(
    () => api.get<Record<string, any>>(`/activity-notes?kind=${kind}&limit=300${kw ? `&keyword=${encodeURIComponent(kw)}` : ''}`),
    [kind, kw],
  );
  const [add, setAdd] = useState(false);
  const [edit, setEdit] = useState<Record<string, any> | null>(null);
  const [del, setDel] = useState<Record<string, any> | null>(null);

  const 列表 = arr<Record<string, any>>(list.data?.['items']);
  const 来源 = (note: Record<string, any>) => arr<unknown>(note['sources']).map(String).map(安全链接).filter(Boolean);

  return (
    <>
      <header className="chapter-intro flex flex-wrap gap-x-4 gap-y-1">
        <p className="flex-auto">个人笔记的来源只作出处，不是主人的话，也不当事实用。</p>
        {kind === 'self' && <>
          <a href="#intentions">想法与关注 →</a>
          <a href="#intentions?id=new">新增意向</a>
        </>}
      </header>
      <div className="editorial-layout">
        <div className="editorial-main">
          <Card title={list.loading || list.err ? '笔记' : `笔记 · ${列表.length} 条`}>
            {list.loading? (
              <Loading what={`翻${册.名}`} />
            ):list.err? (
              <Err msg={list.err} />
            ):(
              <div className="flex flex-col gap-6 max-h-[68vh] overflow-auto min-w-0 break-words pr-2" tabIndex={0} role="region" aria-label={`${册.名}列表，可上下滚动查看`}>
                {列表.length? (
                  列表.map((note) => {
                    const 链接 = 来源(note);
                    return (
                      <div key={String(note['id'])} className="border-b border-line py-1.5 text-[13px] last:border-0">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="text-mute">{ts(pick<number>(note,'created_ms','updated_ms'))}</span>
                          <Tag tone="plain" title="她自己的低权威笔记，不是事实，也不是主人的指令">{册.非事实}</Tag>
                          <span className="flex-1" />
                          <Btn className="!px-1.5 !py-px text-[11px]" onClick={() => setEdit(note)}>改</Btn>
                          <Btn kind="danger" className="!px-1.5 !py-px text-[11px]" onClick={() => setDel(note)}>删</Btn>
                        </div>
                        {note['title'] && <p className="mt-2 font-medium">{String(note['title'])}</p>}
                        <p className="mt-2 whitespace-pre-wrap leading-8">{String(pick(note,'content')??'')}</p>
                        {链接.length? (
                          <p className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-mute">
                            来源：
                            {链接.map((u, i) => (
                              <a key={i} href={u} target="_blank" rel="noreferrer noopener" className="underline decoration-dotted underline-offset-2">
                                {cut(u,48)}
                              </a>
                            ))}
                          </p>
                        ):(
                          <p className="mt-1 text-[11px] text-mute">
                            {kind === 'surf'? '来源未记录' : '没有来源，是她自己想起来的'}
                          </p>
                        )}
                      </div>
                    );
                  })
                ):(
                  <p className="py-4 text-center text-mute">{册.空}</p>
                )}
              </div>
            )}
          </Card>
        </div>
        <aside className="editorial-aside">
          <section className="section-index">
            <h2>检索与补记</h2>
            <div className="w-56">
              <Input value={kw} onChange={setKw} placeholder="搜标题或内容…" />
            </div>
            <Btn kind="primary" onClick={() => setAdd(true)}>{册.补}</Btn>
            <Btn onClick={list.reload}>刷新</Btn>
            <p className="text-[11px] text-mute">这里只动这两类个人笔记，碰不到人物、日记、语料和长期记忆。</p>
          </section>
        </aside>
      </div>

      {add&&(
        <EditDialog
          title={册.补}
          hint="只写她自己的见闻/回忆；来源有就填，没有就空着"
          onClose={() => setAdd(false)}
          onSave={async (v) => {
            const 内容=(v['内容']||'').trim();
            if(!内容) return;
            await api.post('/activity-notes',{ kind,title: (v['标题']||'').trim(),content: 内容,sources: 来源行(v['来源']||'') });
            toast('记上了','ok');
            list.reload();
          }}
          fields={[
            { key: '标题',label: '标题（可空）',value: '' },
            { key: '内容',label: '记什么',value: '',area: true,rows: 8,placeholder: kind==='surf'? '在哪看到、看到什么……' : '想起了什么……' },
            { key: '来源',label: '来源链接（一行一个 http(s)，可不填）',value: '',area: true,rows: 3,placeholder: 'https://…' },
          ]}
        />
      )}

      {edit&&(
        <EditDialog
          title={册.改}
          hint="改完就落下去了；来源只作出处备注"
          onClose={() => setEdit(null)}
          onSave={async (v) => {
            const 内容=(v['内容']||'').trim();
            if(!内容) return;
            await api.put(`/activity-notes/${num(pick(edit,'id'))}`,{ kind,title: (v['标题']||'').trim(),content: 内容,sources: 来源行(v['来源']||'') });
            toast('改好了','ok');
            list.reload();
          }}
          fields={[
            { key: '标题',label: '标题（可空）',value: String(pick(edit,'title')??'') },
            { key: '内容',label: '记什么',value: String(pick(edit,'content')??''),area: true,rows: 8 },
            { key: '来源',label: '来源链接（一行一个 http(s)，可不填）',value: 来源(edit).join('\n'),area: true,rows: 3 },
          ]}
        />
      )}

      {del&&(
        <Confirm
          question={册.删+'删了就找不回来了。'}
          note={cut(pick(del,'content'),120)}
          onClose={() => setDel(null)}
          onYes={async () => {
            await api.del(`/activity-notes/${num(pick(del,'id'))}?kind=${kind}`);
            toast('删了','ok');
            list.reload();
          }}
        />
      )}
    </>
  );
}

export function SurfNotes() { return <ActivityNotes kind="surf" />; }
export function SelfNotes() { return <ActivityNotes kind="self" />; }
