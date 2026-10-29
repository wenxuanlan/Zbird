/** 表情包库：商城收来的 + 自己存的，带候选池。「让她现在去挑」按一下她就开挑。 */
import { useState } from 'react';
import { api, errText } from '../lib/api';
import { Btn, Confirm, EditDialog, Err, Input, Loading, Select, Stat, Tag, useLoad, useToast } from '../components/ui';
import { arr, cut, num, pick, ts } from '../lib/format';

const 状态: Record<string, string> = { stock: '候选', used: '用过', drop: '淘汰' };

export default function Faces() {
  const toast = useToast();
  const [kw, setKw] = useState('');
  const [status, setStatus] = useState('');
  const list = useLoad(
    () => api.get<Record<string, any>>(`/faces?limit=300${status ? `&status=${status}` : ''}${kw ? `&keyword=${encodeURIComponent(kw)}` : ''}`),
    [kw, status],
  );
  const [edit, setEdit] = useState<Record<string, any> | null>(null);
  const [del, setDel] = useState<{ item: Record<string, any>; deleteFile: boolean } | null>(null);
  const [busy, setBusy] = useState('');

  const 列表 = arr<Record<string, any>>(list.data?.['列表']);
  const 统计 = (list.data?.['统计'] || {}) as Record<string, any>;

  const 挑 = async () => {
    setBusy('collect');
    try {
      const got = await api.tool<Record<string, any>>('collect_faces');
      toast(`她挑完了：${cut(JSON.stringify(got), 120)}`, got['ok'] === false ? 'bad' : 'ok');
      list.reload();
    } catch (e) {
      toast(errText(e), 'bad');
    } finally {
      setBusy('');
    }
  };

  return (
    <div className="botanical-page space-y-6">
      <header className="page-intro"><p className="page-kicker">EXPRESSIONS · 表情标本</p><h2>表情包库</h2><p className="text-mute">候选、用过与淘汰分开检索；标签和说明帮助她挑选合适的表情。</p></header>
      <div className="specimen-layout grid gap-6 lg:grid-cols-[230px_minmax(0,1fr)]">
        <aside className="specimen-sidebar space-y-5">
          <section aria-label="图版筛选" className="space-y-3"><h3>检索标本</h3>
            <div className="w-full">
              <Input label="检索标签与说明" value={kw} onChange={setKw} placeholder="按标签 / 说明搜…" />
            </div>
            <div className="w-full">
              <Select label="表情包状态" value={status} onChange={setStatus} options={[{ value: '', label: '全部状态' }, ...Object.entries(状态).map(([v, l]) => ({ value: v, label: l }))]} />
            </div>
            <Btn kind="primary" disabled={busy === 'collect'} onClick={() => void 挑()} title="让她按心情去商城/网上挑一批新的">
              {busy === 'collect' ? '挑着…' : '让她现在去挑'}
            </Btn>
            <Btn onClick={list.reload}>刷新</Btn>
          </section>
          <section aria-label="馆藏统计" className="space-y-2"><h3>馆藏记录</h3>
        {Object.entries(统计).slice(0, 4).map(([k, v]) => (
          <Stat key={k} label={k} value={num(v)} />
        ))}
          </section>
          <p className="border-t border-line pt-4 text-sm text-mute">只删记录会保留本地文件。连文件删除是独立操作，确认后不可撤销。</p>
        </aside>
        <section aria-label="表情图版" className="min-w-0">
          <header className="mb-4 flex flex-wrap items-baseline justify-between gap-2 border-b border-line pb-3"><h3>标本图版</h3><span className="text-sm text-mute">本次检索 {num(列表.length)} 件</span></header>
        {list.loading ? (
          <Loading what="翻表情包" />
        ) : list.err ? (
          <Err msg={list.err} />
        ) : 列表.length ? (
          <div className="specimen-grid grid gap-5 sm:grid-cols-2 xl:grid-cols-3 max-h-[68vh] overflow-auto min-w-0 break-words pr-2" tabIndex={0} role="region" aria-label="表情标本图版，可上下滚动查看">
            {列表.map((f, i) => (
              <figure key={i} className="specimen-plate min-w-0 border border-line">
                <img src={`/api/zb/faces/${num(f['id'])}/file`} alt={String(pick(f, 'summary', 'tags') || `表情标本 #${num(f['id'])}`)} className="specimen-image h-44 w-full object-contain p-4" loading="lazy" />
                <figcaption className="specimen-caption space-y-3 border-t border-line p-4">
                 <p className="page-kicker">图版 #{num(f['id'])}</p>
                 <div className="flex flex-wrap items-center gap-2 text-xs text-mute">
                  <Tag tone={String(f['status']) === 'stock' ? 'leaf' : String(f['status']) === 'used' ? 'ok' : 'plain'}>{状态[String(f['status'])] || String(f['status'] || '—')}</Tag>
                  {pick(f, 'emotion') ? <Tag>{String(f['emotion'])}</Tag> : null}
                  <span className="flex-1" />
                  <span className="break-words">{String(pick(f, 'tags') || '未写标签')}</span>
                </div>
                {pick(f, 'summary') ? <p className="break-words text-sm">{String(f['summary'])}</p> : null}
                <p className="text-xs text-mute">{ts(pick<number>(f, 'ts_ms'))}</p>
                 <div className="specimen-actions flex flex-wrap gap-2 border-t border-line pt-3">
                  <Btn className="!px-1.5 !py-px text-[11px]" onClick={() => setEdit(f)}>
                    编辑标本
                  </Btn>
                  <Btn kind="danger" className="!px-1.5 !py-px text-[11px]" onClick={() => setDel({ item: f, deleteFile: false })}>
                    只删记录
                  </Btn>
                  <Btn kind="danger" className="!px-1.5 !py-px text-[11px]" onClick={() => setDel({ item: f, deleteFile: true })}>
                    连文件删…
                  </Btn>
                </div>
                </figcaption>
              </figure>
            ))}
          </div>
        ) : (
          <p className="py-4 text-center text-mute">{kw || status ? '没有符合当前筛选的标本。可更换关键词或状态。' : '库里空着。点「让她现在去挑」她就去商城搜一批。'}</p>
        )}
        </section>
      </div>

      {edit && (
        <EditDialog
          title={`改表情包 #${num(edit['id'])}`}
          onClose={() => setEdit(null)}
          onSave={async (v) => {
            const body: Record<string, unknown> = {};
            if (v.status && v.status !== String(edit['status'] ?? '')) body.status = v.status;
            if (v.tags !== String(edit['tags'] ?? '')) body.tags = v.tags;
            if (v.summary !== String(edit['summary'] ?? '')) body.summary = v.summary;
            if (!Object.keys(body).length) return;
            await api.patch(`/faces/${num(edit['id'])}`, body);
            toast('改好了', 'ok');
            list.reload();
          }}
          fields={[
            { key: 'status', label: '状态（stock=候选 / used=用过 / drop=淘汰）', value: String(edit['status'] ?? 'stock') },
            { key: 'tags', label: '标签（她按这个挑）', value: String(edit['tags'] ?? '') },
            { key: 'summary', label: '说明', value: String(edit['summary'] ?? ''), area: true, rows: 2 },
          ]}
        />
      )}

      {del && (
        <Confirm
          question={del.deleteFile ? '删除这张表情包的记录和本地文件？' : '只删除这张表情包的记录？'}
          note={del.deleteFile ? '将同时尝试删除本地文件，文件删除不可撤销。' : '本地文件保留，不会删除。'}
          yesLabel={del.deleteFile ? '确认连文件一起删' : '只删记录'}
          onClose={() => setDel(null)}
          onYes={async () => {
            await api.del(`/faces/${num(del.item['id'])}?delete_file=${del.deleteFile}`);
            toast(del.deleteFile ? '删除请求已完成（已请求清理文件）' : '记录已删，本地文件保留', 'ok');
            list.reload();
          }}
        />
      )}
    </div>
  );
}
