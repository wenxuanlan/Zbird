/** 图库：照片、截图（表情包不在这儿，去表情包库）。能删记录，也能连文件一起删。 */
import { useEffect, useRef, useState } from 'react';
import { api } from '../lib/api';
import { Btn, Confirm, Err, Input, Loading, Modal, Stat, Tag, useLoad, useToast } from '../components/ui';
import { arr, cut, num, pick, ts } from '../lib/format';

export default function Gallery() {
  const toast = useToast();
  const [kw, setKw] = useState('');
  const list = useLoad(
    () => api.get<Record<string, any>>(`/gallery?limit=300${kw ? `&keyword=${encodeURIComponent(kw)}` : ''}`),
    [kw],
  );
  const [del, setDel] = useState<{ item: Record<string, any>; deleteFile: boolean } | null>(null);
  const [bigId, setBigId] = useState<number | null>(null);
  const [showMissing, setShowMissing] = useState(false);
  const reload = useRef(list.reload);
  reload.current = list.reload;
  useEffect(() => {
    const refresh = () => { if (document.visibilityState === 'visible') reload.current(); };
    window.addEventListener('focus', refresh);
    document.addEventListener('visibilitychange', refresh);
    return () => {
      window.removeEventListener('focus', refresh);
      document.removeEventListener('visibilitychange', refresh);
    };
  }, []);

  const records = arr<Record<string, any>>(list.data?.['列表']);
  const 列表 = records.filter(g => showMissing || g.exists !== false);
  const 统计 = (list.data?.['统计'] || {}) as Record<string, any>;
  const canView = (g: Record<string, any>) => g.exists !== false && g.file_state !== 'unavailable';
  const big = records.find(g => num(g.id) === bigId && canView(g));
  useEffect(() => {
    if (bigId !== null && !big) setBigId(null);
  }, [bigId, big]);
  const fileUrl = (g: Record<string, any>) => `/api/zb/gallery/${num(g.id)}/file${g.file_version ? `?v=${encodeURIComponent(String(g.file_version))}` : ''}`;

  return (
    <div className="botanical-page space-y-6">
      <header className="page-intro"><p className="page-kicker">PLATES · 影像标本</p><h2>图库</h2><p className="text-mute">照片与截图，按说明检索、逐张阅览。表情另藏于表情包库。</p></header>
      <div className="specimen-layout grid gap-6 lg:grid-cols-[230px_minmax(0,1fr)]">
        <aside className="specimen-sidebar space-y-5">
          <section aria-label="图版筛选" className="space-y-3"><h3>检索标本</h3>
            <div className="w-full">
              <Input label="检索图片说明" value={kw} onChange={setKw} placeholder="按说明搜…" />
            </div>
            <Btn onClick={list.reload}>刷新</Btn>
            <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={showMissing} onChange={e => setShowMissing(e.target.checked)} />查看缺失文件记录</label>
          </section>
          <section aria-label="馆藏统计" className="space-y-2"><h3>馆藏记录</h3>
        {['总数', '可用', '缺失', '不可访问', '占用'].filter(k => k in 统计).map(k => (
          <Stat key={k} label={k} value={k === '占用' ? String(统计[k]) : num(统计[k])} />
        ))}
          </section>
          <p className="border-t border-line pt-4 text-sm text-mute">只删记录会保留本地文件。连文件删除是独立操作，确认后不可撤销。统计反映现有文件状态与占用，不是数量或容量限制。</p>
        </aside>
        <section aria-label="图片图版" className="min-w-0">
          <header className="mb-4 flex flex-wrap items-baseline justify-between gap-2 border-b border-line pb-3"><h3>标本图版</h3><span className="text-sm text-mute">本次加载 {num(records.length)} 条记录 · 可用 {num(records.filter(g => g.exists === true).length)} 件 · 展示 {num(列表.length)} 条</span></header>
        {list.loading ? (
          <Loading what="翻图库" />
        ) : list.err ? (
          <Err msg={list.err} />
        ) : 列表.length ? (
          <div className="specimen-grid grid gap-5 sm:grid-cols-2 xl:grid-cols-3 max-h-[68vh] overflow-auto min-w-0 break-words pr-2" tabIndex={0} role="region" aria-label="图片标本图版，可上下滚动查看">
            {列表.map(g => (
              <figure key={g.id} className="specimen-plate min-w-0 border border-line">
                {canView(g) ? <button className="block w-full border-0 bg-transparent p-0" onClick={() => setBigId(num(g.id))} aria-label={`查看图片标本 #${num(g['id'])}：${String(pick(g, 'reason', 'note', '说明', 'desc') || '未写说明')}`} title="点开看大图">
                  <img src={fileUrl(g)} alt="" className="specimen-image h-52 w-full object-contain p-3" loading="lazy" />
                </button> : <p className="flex h-52 items-center justify-center p-3 text-mute">{g.exists === false ? '文件已不存在' : '文件暂不可访问'}</p>}
                <figcaption className="specimen-caption space-y-3 border-t border-line p-4">
                  <div className="flex items-center justify-between gap-2"><span className="page-kicker">图版 #{num(g['id'])}</span>
                  <Tag>{String(pick(g, 'kind', '类型') || '图')}</Tag></div>
                  <p className="break-words text-sm" title={String(pick(g, 'reason', 'note', '说明') || '')}>
                    {String(pick(g, 'reason', 'note', '说明', 'desc') || '未写说明')}
                  </p>
                  <p className="text-xs text-mute">{ts(pick<number>(g, 'ts_ms'))}</p>
                  <div className="specimen-actions flex flex-wrap gap-2 border-t border-line pt-3">
                  <Btn kind="danger" className="!px-1.5 !py-px text-[11px]" onClick={() => setDel({ item: g, deleteFile: false })}>
                    只删记录
                  </Btn>
                  {canView(g) && <Btn kind="danger" className="!px-1.5 !py-px text-[11px]" onClick={() => setDel({ item: g, deleteFile: true })}>
                    连文件删…
                  </Btn>}
                  </div>
                </figcaption>
              </figure>
            ))}
          </div>
        ) : (
          <p className="py-4 text-center text-mute">{records.length ? '本次加载的记录没有可展示文件，可查看缺失文件记录。' : '本次未加载到记录。'}</p>
        )}
        </section>
      </div>

      {big && (
        <Modal title="图片标本" onClose={() => setBigId(null)} width={960}>
          <img src={fileUrl(big)} alt={String(pick(big, 'reason', 'note', '说明', 'desc') || '图库图片')} className="mx-auto max-h-[65vh] max-w-full object-contain" />
          <p className="text-[12px] text-mute">
            {cut(pick(big, 'reason', 'note', '说明', 'desc'), 80) || '没写说明'} · {String(pick(big, 'file') || '')} · {ts(pick<number>(big, 'ts_ms'))}（Esc 或点外面关闭）
          </p>
        </Modal>
      )}

      {del && (
        <Confirm
          question={del.deleteFile ? '删除这条图的记录和本地文件？' : '只删除这条图的记录？'}
          note={`${cut(pick(del.item, 'reason', 'note', '说明', 'desc'), 60) || '没写说明'} — ${del.deleteFile ? '将同时尝试删除本地文件，文件删除不可撤销。' : '本地文件保留，不会删除。'}`}
          yesLabel={del.deleteFile ? '确认连文件一起删' : '只删记录'}
          onClose={() => setDel(null)}
          onYes={async () => {
            await api.del(`/gallery/${num(del.item['id'])}?delete_file=${del.deleteFile}`);
            toast(del.deleteFile ? '删除请求已完成（已请求清理文件）' : '记录已删，本地文件保留', 'ok');
            list.reload();
          }}
        />
      )}
    </div>
  );
}
