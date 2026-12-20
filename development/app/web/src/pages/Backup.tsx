/** 备份 & 搬走：把她的记忆打包带走（轻装/全量/整库），搬家到新机器就原样搬回来。 */
import { useRef,useState } from 'react';
import { api,errText } from '../lib/api';
import { Btn,Card,Confirm,Err,Loading,useLoad,useToast } from '../components/ui';
import { cut,num } from '../lib/format';

export default function Backup() {
  const toast=useToast();
  const restoreInput=useRef<HTMLInputElement>(null);
  const [pending,setPending]=useState<{ name: string; body: Record<string,any> }|null>(null);
  const [busy,setBusy]=useState(false);
  const info=useLoad(() => api.get<Record<string,any>>('/system'),[]);

  const [zipInfo,setZipInfo]=useState('先检查离线入口是否已启用');
  const [zipPending,setZipPending]=useState<{ id: string; target: string; manifest: unknown }|null>(null);
  const zipInput=useRef<HTMLInputElement>(null);
  const zipRequest=async (path: string,body?: File) => {
    const res=await fetch(`/api/zb/backup/zip/${path}`,{
      method: 'POST',cache: 'no-store',body,
      headers: { 'x-zb-token': localStorage.getItem('zb_token')||'',...(body? { 'Content-Type': 'application/zip' }:{}) },
    });
    if(!res.ok) {
      const error=await res.json();
      throw new Error(String(error.detail||error['为什么']||`HTTP ${res.status}`));
    }
    return res;
  };
  const zipAction=async (action: () => Promise<void>) => {
    setBusy(true);
    try { await action(); } catch(e) { toast(errText(e),'bad'); } finally { setBusy(false); }
  };

  const pack=async (scope: '轻'|'全') => {
    try {
      const data=await api.get(`/backup?scope=${encodeURIComponent(scope)}`);
      const url=URL.createObjectURL(new Blob([JSON.stringify(data)],{type:'application/json'}));
      const link=document.createElement('a'); link.href=url; link.download='zhuniao-backup.json'; link.click();
      window.setTimeout(() => URL.revokeObjectURL(url),60000);
      toast('已请求保存 JSON，请核对下载结果','ok');
    } catch(e) { toast(errText(e),'bad'); }
  };

  const 选好了=async (f: File|null) => {
    if(!f) return;
    try {
      const text=await f.text();
      const body=JSON.parse(text) as Record<string,any>;
      const inner=body['竹鸟备份'] as Record<string,any>|undefined;
      if(!inner||typeof inner!=='object') {
        toast('这不是竹鸟的备份包（得有「竹鸟备份」这一层）','bad');
        return;
      }
      const 账: string[]=Object.entries(inner)
        .filter(([k,v]) => Array.isArray(v)&&k!=='版本'&&k!=='时间')
        .map(([k,v]) => `${k} ${num((v as unknown[]).length)}`);
      setPending({ name: f.name,body });
      toast(`已读取，待服务端校验：${String(inner['轻重']||'?')}包 · ${cut(账.join('，'),160)}`,'ok');
    } catch(e) {
      toast(`读不进来：${errText(e)}`,'bad');
    }
  };

  const 搬回=async () => {
    if(!pending) return;
    setBusy(true);
    try {
      const got=await api.post<Record<string,any>>('/backup/restore',pending.body);
      toast(`搬回来了。${got['原样存到']? `恢复前 JSON 快照位置：${String(got['原样存到'])}。`:'未返回恢复前 JSON 快照位置。'}快照不能直接覆盖数据库，回退需另行核验处理。`,'ok');
      setPending(null);
    } catch(e) {
      toast(errText(e),'bad');
    } finally {
      setBusy(false);
    }
  };

  const 库=(info.data?.['库']||{}) as Record<string,any>;
  const 表=(库?.['tables']||{}) as Record<string,any>;

  return (
    <>
      <header className="chapter-intro">
        <p className="eyebrow">翠竹手札 · 迁移与备份</p>
        <p>一 · 选择导出范围；二 · 检查备份；三 · 核对目标后恢复。ZIP 与旧 JSON 是两条不同路径。</p>
      </header>
      <div className="editorial-layout">
        <div className="editorial-main">
          <Card title="路径一 · 离线完整 ZIP">
            <p className="mb-3 text-[12px] text-mute">先由管理员停止源写入或提供一致的离线副本，在项目根目录用 python app/zhuniao2/zhuniao/migration_bundle.py export --spec source.json --output export.zip 创建包（输入说明见 python app/zhuniao2/zhuniao/migration_bundle.py --help）；不能对热运行资源宣称整体原子备份。默认省略凭据，但历史文本仍可能含秘密，请私人保存。配置管理令牌，并将 ZB_BACKUP_STAGING_ROOT 指向运行目录之外的独立普通目录，把 export.zip 放入该目录后可下载。此页面不读取浏览器指定的服务器路径。</p>
            <p className="mb-3 text-[12px] text-mute">{zipInfo}</p>
            <div className="flex flex-wrap gap-2">
              <Btn disabled={busy} onClick={() => void zipAction(async () => {
                const got=await (await zipRequest('status')).json();
                setZipInfo(`离线入口：${got.staging}；上传上限 256 MiB。恢复仅创建新根，不自动切换、覆盖或重放历史。`);
              })}>检查离线入口</Btn>
              <Btn disabled={busy} onClick={() => void zipAction(async () => {
                const blob=await (await zipRequest('download')).blob();
                const url=URL.createObjectURL(blob);
                const link=document.createElement('a'); link.href=url; link.download='zhuniao-offline.zip'; link.click();
                window.setTimeout(() => URL.revokeObjectURL(url),60000);
                toast('已请求保存校验后的离线 ZIP，请核对浏览器下载结果','ok');
              })}>下载离线 export.zip</Btn>
              <Btn disabled={busy} onClick={() => zipInput.current?.click()}>上传 ZIP 并检查</Btn>
              <input ref={zipInput} type="file" accept=".zip,application/zip" className="hidden" onChange={(e) => {
                const file=e.target.files?.[0]; e.target.value='';
                if(!file) return;
                setZipPending(null);
                if(file.size>256*1024*1024) { toast('ZIP 超过 256 MiB','bad'); return; }
                void zipAction(async () => {
                  const got=await (await zipRequest('inspect',file)).json();
                  setZipPending({ id: got.id,target: got.target,manifest: got.manifest });
                });
              }} />
            </div>
            {zipPending&&<div className="mt-3 text-[12px]">
              <p>已检查；尚未恢复。新根：{zipPending.target}</p>
              <details><summary>查看范围、排除项与需重配项</summary><pre className="max-h-64 overflow-auto whitespace-pre-wrap">{JSON.stringify(zipPending.manifest,null,2)}</pre></details>
              <p className="my-2 text-mute">只恢复到这个尚不存在的新目录，不覆盖现实例、不迁移 schema、不启服务、不重放任务。成功后人工核验并重新配置凭据；切换运行实例需另行授权。响应丢失请先检查新根，勿盲重试。上传文件会留在离线目录供管理员清理。</p>
              <Btn disabled={busy} onClick={() => void zipAction(async () => {
                const got=await (await zipRequest(`restore/${zipPending.id}`)).json();
                setZipInfo(`已发布新根：${got.root}。需重配：${JSON.stringify(got.requires_reconfiguration??[])}。现实例未切换。`);
                setZipPending(null);
                toast('已恢复到独立新根；现实例和已有历史未覆盖','ok');
              })}>确认仅恢复到上述新根</Btn>
            </div>}
          </Card>
          <Card title="路径二 · 旧 JSON / 单库">
            <p className="mb-3 text-[12px] text-mute">
              JSON 覆盖人物基本资料、日记、临时记忆、群事件、语料、消息（messages）、轮次（turns）。轻装仅将 messages、turns 各限制为按时间倒序最近 300 条。
              两种 JSON 都不含人物档案正文和修订历史。要保留它们，请下载数据库一致性快照。
              数据库下载为 SQLite 一致性快照（含已提交 WAL 数据），不是数据库原文件直传。两类下载都不包含外部素材和配置，不是完整迁移包；不建议直接覆盖现有数据库，迁移需另行核验。
            </p>
            <div className="flex flex-wrap gap-2">
              <Btn kind="primary" onClick={() => pack('轻')}>
                下载轻装包
              </Btn>
              <Btn onClick={() => pack('全')}>下载全量包</Btn>
              <a href="/api/zb/backup/db" download>
                <Btn>下载数据库一致性快照</Btn>
              </a>
            </div>
            <div className="mt-3 flex flex-wrap gap-2">
              <input ref={restoreInput} type="file" accept=".json,application/json" className="hidden" onChange={(e) => void 选好了(e.target.files?.[0]??null)} />
              <Btn disabled={busy} onClick={() => restoreInput.current?.click()}>
                选一个备份包搬回来…
              </Btn>
            </div>
          </Card>

        </div>
        <aside className="editorial-aside">
          <Card title="恢复前必读 · 风险与边界">
            <ul className="flex list-disc flex-col gap-1 pl-5 text-[12px] text-mute">
              <li>写入前保存八张表的 JSON 快照，期间持有数据库写锁，可能阻塞其他写入。快照不是完整撤销包，直接导入不能撤销新增记录或其他关联变化，也不能直接覆盖数据库；回退需另行核验处理。</li>
              <li>需要「竹鸟备份」这一层；零有效记录的包会被拒绝，非法记录会导致整包拒绝，不会跳过坏行继续恢复。文件已读取不代表服务端校验通过。</li>
              <li>记录在单个 SQLite 事务中按 INSERT OR REPLACE 合并，可能覆盖同键记录；提交前失败会回滚未提交事务。提交后响应丢失或客户端报错不能证明未写入，请先核验结果，不要盲目重试。</li>
            </ul>
            {info.err&&<Err msg={info.err} />}
            {info.loading? (
              <Loading what="看家底" />
            ):(
              <p className="mt-2 text-[11px] text-mute">
                数据库现在：{String(库?.['file']??info.data?.['路径']?.['数据库']??'—')}
                {Object.keys(表).length? ` · ${Object.keys(表).length} 张表`:''}
              </p>
            )}
          </Card>

        </aside>
      </div>
      {pending&&(
        <Confirm
          question={`把「${pending.name}」搬回她的记忆里？`}
          note="确认后将校验整包并合并记录，可能覆盖现有同键数据。写前八表 JSON 不是完整撤销包，不能撤销新增记录或其他关联变化；生成期间持有写锁。未提交事务失败会回滚，但提交后响应丢失不代表未写入，请勿盲目重试。"
          yesLabel="搬回来"
          onClose={() => setPending(null)}
          onYes={async () => {
            await 搬回();
          }}
        />
      )}
    </>
  );
}
