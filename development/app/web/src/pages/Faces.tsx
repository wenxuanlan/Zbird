/** 被动收图箱只读元数据；留选后进入正式表情包库。 */
import { useRef, useState } from 'react';
import { api, errText } from '../lib/api';
import { Btn, Confirm, EditDialog, Err, Input, Loading, Select, Stat, Tag, useLoad, useToast } from '../components/ui';
import { arr, num, pick, ts } from '../lib/format';

const 状态: Record<string, string> = { stock: '库存', used: '用过', drop: '淘汰' };
const 收图状态: Record<string, string> = { queued: '排队中', pending: '待挑选', kept: '已留选', declined: '未留选', failed: '失败' };
type PoolItem = { id: number; status: string; created_ms: number; updated_ms: number; summary: string; reason: string; error: string };

export default function Faces() {
  const toast = useToast();
  const [kw, setKw] = useState('');
  const [status, setStatus] = useState('');
  const list = useLoad(
    () => api.get<Record<string, any>>(`/faces?limit=300${status ? `&status=${status}` : ''}${kw ? `&keyword=${encodeURIComponent(kw)}` : ''}`),
    [kw, status],
  );
  const pool = useLoad(() => api.get<{ counts: Record<string, number>; items: PoolItem[] }>('/face-pool'));
  const collecting = useRef(false);
  const 刷新 = () => { list.reload(); pool.reload(); };
  const [edit, setEdit] = useState<Record<string, any> | null>(null);
  const [del, setDel] = useState<{ item: Record<string, any>; deleteFile: boolean } | null>(null);
  const [busy, setBusy] = useState('');

  const 列表 = arr<Record<string, any>>(list.data?.['列表']);
  const 统计 = (list.data?.['统计'] || {}) as Record<string, any>;

  const 挑 = async () => {
    if (collecting.current) return;
    collecting.current = true;
    setBusy('collect');
    try {
      const got = await api.tool<Record<string, any>>('collect_faces');
      toast(typeof got.text === 'string' && got.text.trim() ? got.text : '工具未返回说明，请刷新查看收图箱状态。', got.ok === false ? 'bad' : got.ok === true ? 'ok' : 'plain');
    } catch (e) {
      toast(errText(e), 'bad');
    } finally {
      collecting.current = false;
      setBusy('');
      刷新();
    }
  };

  return (
    <div className="botanical-page space-y-6">
      <header className="page-intro"><p className="page-kicker">EXPRESSIONS · 表情标本</p><h2>表情包库</h2><p className="text-mute">收到图片先进入独立收图箱，默认攒够 10 张自动挑选；手动 1 张也可挑。留选后才进入正式库。</p></header>
      <section aria-label="独立收图箱" className="space-y-3 border border-line p-4">
        <h3>收图箱</h3>
        <p className="text-sm text-mute">先收集，挑选后决定是否加入表情包库。</p>
        <div className="grid gap-3 sm:grid-cols-5">
          {Object.entries(收图状态).map(([key, label]) => <Stat key={key} label={label} value={pool.data ? num(pool.data.counts[key]) : '—'} />)}
        </div>
        {pool.loading ? <Loading what="读取收图箱" /> : pool.err ? <Err msg={pool.err} /> : arr<PoolItem>(pool.data?.items).length ? (
          <ul className="max-h-72 space-y-3 overflow-auto" tabIndex={0} aria-label="收图箱记录">
            {arr<PoolItem>(pool.data?.items).map(item => (
              <li key={item.id} className="space-y-1 border-t border-line pt-3 break-words">
                <p><span>#{item.id} </span><Tag tone={item.status === 'failed' ? 'bad' : 'plain'}>{收图状态[item.status] || item.status}</Tag></p>
                <p className="text-xs text-mute">收到 {ts(item.created_ms)} · 更新 {ts(item.updated_ms)}</p>
                {item.summary && <p className="text-sm">摘要：{item.summary}</p>}
                {item.reason && <p className="text-sm">原因：{item.reason}</p>}
                {item.error && <p className="text-sm text-bad">错误：{item.error}</p>}
              </li>
            ))}
          </ul>
        ) : <p className="text-sm text-mute">收图箱暂无记录，收到的新图片会先进入这里。</p>}
      </section>
      <div className="specimen-layout grid gap-6 lg:grid-cols-[230px_minmax(0,1fr)]">
        <aside className="specimen-sidebar space-y-5">
          <section aria-label="图版筛选" className="space-y-3"><h3>检索标本</h3>
            <div className="w-full">
              <Input label="检索标签与说明" value={kw} onChange={setKw} placeholder="按标签 / 说明搜…" />
            </div>
            <div className="w-full">
              <Select label="表情包状态" value={status} onChange={setStatus} options={[{ value: '', label: '全部状态' }, ...Object.entries(状态).map(([v, l]) => ({ value: v, label: l }))]} />
            </div>
            <Btn kind="primary" disabled={busy === 'collect'} onClick={() => void 挑()} title="让她挑选收图箱中待选图片，1 张也可挑">
              {busy === 'collect' ? '挑着…' : '让她现在去挑'}
            </Btn>
            <Btn onClick={刷新}>刷新</Btn>
          </section>
          <section aria-label="馆藏统计" className="space-y-2"><h3>馆藏记录</h3>
        {Object.entries(统计).slice(0, 4).map(([k, v]) => (
          <Stat key={k} label={k} value={num(v)} />
        ))}
          </section>
          <p className="border-t border-line pt-4 text-sm text-mute">只删记录会保留本地文件。连文件删除是独立操作，确认后不可撤销。</p>
        </aside>
        <section aria-label="表情图版" className="min-w-0">
          <header className="mb-4 flex flex-wrap items-baseline justify-between gap-2 border-b border-line pb-3"><h3>正式库存 · 标本图版</h3><span className="text-sm text-mute">本次检索 {num(列表.length)} 件</span></header>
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
          <p className="py-4 text-center text-mute">{kw || status ? '没有符合当前筛选的标本。可更换关键词或状态。' : '正式库里空着。收到图片后，可让她从收图箱挑选，留选后入库。'}</p>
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
            { key: 'status', label: '状态（stock=库存 / used=用过 / drop=淘汰）', value: String(edit['status'] ?? 'stock') },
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
