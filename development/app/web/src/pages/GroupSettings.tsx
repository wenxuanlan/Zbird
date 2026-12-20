/** 逐群接收与参与倾向；不操作网关或旧历史。 */
import { useRef,useState } from 'react';
import { api,errText } from '../lib/api';
import { Btn,Card,Err,Loading,Tag,useLoad,useToast } from '../components/ui';

type Group = { id: string; name: string; receive_enabled: boolean; participation_enabled: boolean; participation_probability: number };
type Draft = { enabled: boolean; probability: string };
const validProbability=(value: string) => value.trim()!=='' && Number.isFinite(Number(value)) && Number(value)>=0 && Number(value)<=100;
type Groups = { ok: boolean; groups: Group[]; available: boolean; error: string };

export default function GroupSettings() {
  const toast=useToast();
  const saving=useRef(false);
  const [busy,setBusy]=useState('');
  const [drafts,setDrafts]=useState<Record<string,Draft>>({});
  const [refreshing,setRefreshing]=useState(false);
  const d=useLoad(async () => {
    setRefreshing(true);
    try {
      const got=await api.get<Groups>('/groups');
      if(got.ok!==true || typeof got.available!=='boolean' || !Array.isArray(got.groups) ||
        got.groups.some(g => !g || typeof g.id!=='string' || !g.id || typeof g.name!=='string' || typeof g.receive_enabled!=='boolean')) {
        throw new Error(got.error||'群列表返回无效，请刷新重试');
      }
      const groups=got.groups.map(g => ({...g,participation_enabled:g.participation_enabled===undefined? false:g.participation_enabled,participation_probability:g.participation_probability===undefined? 30:g.participation_probability}));
      if(groups.some(g => typeof g.participation_enabled!=='boolean' || typeof g.participation_probability!=='number' || !Number.isFinite(g.participation_probability) || g.participation_probability<0 || g.participation_probability>100)) {
        throw new Error('群列表返回无效，请刷新重试');
      }
      return {...got,groups};
    } finally {
      setRefreshing(false);
    }
  },[]);

  const toggle=async (group: Group) => {
    if(saving.current || refreshing || d.loading || d.err) return;
    saving.current=true;
    setBusy(group.id);
    try {
      const enabled=!group.receive_enabled;
      const got=await api.post<{ ok: boolean; id: string; receive_enabled: boolean; error?: string }>(`/groups/${encodeURIComponent(group.id)}`,{ receive_enabled: enabled });
      if(got.ok!==true || got.id!==group.id || got.receive_enabled!==enabled) throw new Error(got.error||'保存未确认，请刷新核对');
      toast(enabled? '已恢复接收；只接收新消息':'已关闭该群消息接收','ok');
      setRefreshing(true);
      d.reload();
    } catch(e) {
      toast(errText(e),'bad');
    } finally {
      saving.current=false;
      setBusy('');
    }
  };

  const draftFor=(group: Group): Draft => Object.prototype.hasOwnProperty.call(drafts,group.id)? drafts[group.id]:{enabled:group.participation_enabled,probability:String(group.participation_probability)};
  const saveParticipation=async (group: Group) => {
    if(saving.current || refreshing || d.loading || d.err) return;
    const draft=draftFor(group);
    if(!validProbability(draft.probability)) {
      toast('参与概率须为 0 到 100 的有限数字，不能为空','bad');
      return;
    }
    saving.current=true;
    setBusy(group.id);
    try {
      const probability=Number(draft.probability);
      const got=await api.post<{ ok: boolean; id: string; enabled: boolean; probability: number; error?: string }>(`/groups/${encodeURIComponent(group.id)}/participation`,{enabled:draft.enabled,probability});
      if(got.ok!==true || got.id!==group.id || got.enabled!==draft.enabled || got.probability!==probability) throw new Error(got.error||'保存未确认，请刷新核对');
      setDrafts(current => {const next={...current};delete next[group.id];return next;});
      toast('已保存参与倾向','ok');
      setRefreshing(true);
      d.reload();
    } catch(e) {
      toast(errText(e),'bad');
    } finally {
      saving.current=false;
      setBusy('');
    }
  };

  return (
    <>
      <header className="chapter-intro">
        <p className="eyebrow">翠竹手札 · 群聊配置</p>
        <p>关闭后，该群新消息不进聊天与记忆、不触发自动回复，包括 @、命令和戳一戳。不退群、不删除旧历史、不限制主动工具发送；已开始的处理不强行中断。恢复后接收新消息，不主动补收关闭期间消息。此设置不屏蔽网关本身的流量。</p>
        <p>参与倾向：每条消息独立抽签，合批任一通过后再以90%保留；仅提醒，是否回复由竹鸟自由判断。</p>
      </header>
      <Card title="逐群消息接收" extra={<Btn disabled={!!busy||refreshing||d.loading} onClick={d.reload}>{refreshing&&!d.loading? '刷新中…':'刷新'}</Btn>}>
        {d.loading && <Loading what="读群列表" />}
        {d.err && <Err msg={d.err} />}
        {d.data && <>
          {!d.data.available && <p role="alert" className="state-note state-error">网关群列表不可用：{d.data.error||'无法取得当前群列表'}。仍展示已有群配置，可管理接收与参与倾向；群名与列表可能不完整。</p>}
          {!d.data.groups.length && !d.loading && !d.err && <p className="state-note">{d.data.available? '当前没有群':'暂无已有群配置；网关群列表尚未取得'}</p>}
          <div className="flex flex-col gap-2">
            {d.data.groups.map(group => {
              const draft=draftFor(group);
              const disabled=!!busy||refreshing||d.loading||!!d.err;
              const label=`${group.name||'未命名群'}（群号 ${group.id}）`;
              return <div key={group.id} className="flex flex-wrap items-center gap-3 border-b border-line py-4">
              <b className="min-w-0 flex-1 font-normal">{group.name||'未命名群'}</b>
              <span className="text-mute">群号：{group.id}</span>
              <Tag tone={group.receive_enabled? 'ok':'warn'}>{group.receive_enabled? '接收中':'已关闭'}</Tag>
              <label className="flex items-center gap-2">
                <input type="checkbox" role="switch" aria-label={`${group.name||'未命名群'}（群号 ${group.id}）消息接收`} checked={group.receive_enabled} disabled={!!busy||refreshing||d.loading||!!d.err} onChange={() => void toggle(group)} />
                <span>{busy===group.id? '保存中…':group.receive_enabled? '关闭接收':'恢复接收'}</span>
              </label>
              <div className="flex w-full flex-wrap items-center gap-3">
                <label className="flex items-center gap-2">
                  <input type="checkbox" aria-label={`${label}参与倾向启用`} checked={draft.enabled} disabled={disabled} onChange={e => setDrafts(current => ({...current,[group.id]:{...draft,enabled:e.target.checked}}))} />
                  <span>参与倾向</span>
                </label>
                <label className="flex items-center gap-2">
                  <span>概率（%）</span>
                  <input type="number" min="0" max="100" step="any" required aria-label={`${label}参与概率（百分比）`} aria-invalid={!validProbability(draft.probability)} value={draft.probability} disabled={disabled} onChange={e => setDrafts(current => ({...current,[group.id]:{...draft,probability:e.target.value}}))} />
                </label>
                <Btn disabled={disabled||!validProbability(draft.probability)} onClick={() => void saveParticipation(group)}>保存参与倾向（{group.name||'未命名群'} · {group.id}）</Btn>
              </div>
            </div>;})}
          </div>
        </>}
      </Card>
    </>
  );
}
