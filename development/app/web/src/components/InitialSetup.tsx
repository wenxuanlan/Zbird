/** 用户主动打开；两步各自保存，不写浏览器身份或完成标记。 */
import { useEffect, useRef, useState } from 'react';
import { api, errText } from '../lib/api';
import { ModelProfiles } from '../pages/ModelProfiles';
import { Btn, Err, Field, Input, Modal } from './ui';
import './InitialSetup.css';

type Setup = {
  ok: boolean;
  owner: { uid: string; name: string; registered: boolean };
  bot_name: string;
  model: { configured: boolean; key_saved: boolean };
};

export function ownerInputError(uid: string, name: string): string {
  if (uid !== uid.trim() || !/^[1-9][0-9]{4,11}$/.test(uid)) return 'QQ 号须为非零开头的 5–12 位 ASCII 数字。';
  if (!name.trim() || [...name.trim()].length > 80 || /\p{C}/u.test(name)) return '姓名不能为空，最多 80 个字符，不能含控制字符。';
  return '';
}

const pluginId = 'org.zhuniao.initial-setup';
const settingsPath = `/plugin-settings/${pluginId}`;

export default function InitialSetup() {
  const [enabled, setEnabled] = useState(false);
  useEffect(() => {
    let live = true, revision = 0;
    const refresh = async () => {
      const current = ++revision;
      try {
        const got = await api.get<{ 插件: { id: string; 开着: boolean; 出错?: string }[] }>('/plugins');
        if (live && current === revision) setEnabled(got.插件.some(p => p.id === pluginId && p.开着 === true && !p.出错));
      } catch {
        if (live && current === revision) setEnabled(false);
      }
    };
    const channel = typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel('zb-plugins-changed');
    if (channel) channel.onmessage = refresh;
    window.addEventListener('zb-plugins-changed', refresh);
    window.addEventListener('focus', refresh);
    void refresh();
    return () => {
      live = false;
      channel?.close();
      window.removeEventListener('zb-plugins-changed', refresh);
      window.removeEventListener('focus', refresh);
    };
  }, []);
  return enabled ? <SetupDialog /> : null;
}

function SetupDialog() {
  const [open, setOpen] = useState(false);
  const [data, setData] = useState<Setup | null>(null);
  const [uid, setUid] = useState('');
  const [name, setName] = useState('');
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [needsRead, setNeedsRead] = useState(true);
  const [error, setError] = useState('');
  const [note, setNote] = useState('');
  const pending = useRef(false);

  const readActual = async () => {
    const got = await api.get<Setup>(settingsPath);
    if (!got?.ok || typeof got.owner?.uid !== 'string' || typeof got.owner?.name !== 'string'
      || typeof got.owner?.registered !== 'boolean' || typeof got.model?.configured !== 'boolean'
      || typeof got.model?.key_saved !== 'boolean') throw new Error('初次指引状态格式不正确，不能确认当前身份。');
    setData(got);
    // 默认 UID 不是用户的确认：只有后端实际登记过的身份才回填。
    setUid(got.owner.registered ? got.owner.uid : '');
    setName(got.owner.registered ? got.owner.name : '');
    setConfirmed(false);
    setNeedsRead(false);
    return got;
  };

  const reload = async () => {
    if (pending.current) return;
    pending.current = true;
    setBusy(true);
    setNeedsRead(true);
    setConfirmed(false);
    setError('');
    setNote('');
    try {
      await readActual();
      setNote('已重新读取实际状态；模型与主人分别核验，不代表全部配置完成。');
    } catch (e) {
      setError(`读取失败：${errText(e)}。不会自动重试，请重新读取核验。`);
    } finally {
      pending.current = false;
      setBusy(false);
    }
  };

  const save = async () => {
    if (pending.current || needsRead || !data) return;
    const invalid = ownerInputError(uid, name);
    if (invalid || !confirmed) {
      setError(invalid || '请先明确勾选身份确认。');
      return;
    }
    pending.current = true;
    setBusy(true);
    setError('');
    setNote('');
    setConfirmed(false);
    setNeedsRead(true);
    try {
      const result = await api.post<Setup>(settingsPath, { uid, name: name.trim(), expected_uid: data.owner.uid, confirm: true });
      if (!result?.ok) throw new Error('服务端未确认保存');
      const actual = await readActual();
      setNote(actual.owner.registered
        ? `已重读核验当前有效主人：${actual.owner.name}（QQ ${actual.owner.uid}）。请以此实际身份为准；模型步骤独立保存。`
        : '已重读，但后端未登记主人。请核对状态，不应视为保存完成。');
    } catch (e) {
      setError(`保存失败或结果尚未核验：${errText(e)}。请求可能已经生效，不会自动重试；请先重新读取核验，再决定是否重新确认保存。`);
    } finally {
      pending.current = false;
      setBusy(false);
    }
  };

  return <>
    <div className="initial-setup-entry">
      <Btn kind="primary" onClick={() => { setOpen(true); void reload(); }}>初次指引</Btn>
      <span>模型 API · 主人身份，可随时重新打开；可在「插件 · 帮手」停用</span>
    </div>
    {open && <Modal title="初次指引" width={900} onClose={() => setOpen(false)}>
      <div className="initial-setup-content">
        <p>以下是两个独立保存步骤，不会一起提交或一起回滚。关闭窗口不会撤销已保存的设置；未保存的模型草稿会丢弃。</p>
        <p className="text-mute">沿用现有管理鉴权。此指引不会自动接管账户、开启自主活动或扩大权限，也不会自动测试上游网络。</p>
        <section aria-label="第一步：模型 API">
          <h3>1 · 模型 API（独立保存）</h3>
          <p>添加服务商，选择或手动输入模型 ID，然后点「保存并使用」启用。也可以从已保存的服务商中选择模型。</p>
          <ModelProfiles />
        </section>
        <section aria-label="第二步：主人身份">
          <h3>2 · 主人 QQ 号与姓名（独立保存）</h3>
          <p className="text-mute">已有档案的称呼可能优先于此次输入姓名；保存后以重新读取的实际称呼为准。</p>
          <Btn disabled={busy} onClick={() => void reload()}>{busy ? '正在读取或保存…' : '重新读取核验'}</Btn>
          {data && !needsRead ? <div role="status">
            <p>{data.owner.registered ? `当前有效主人：${data.owner.name}（QQ ${data.owner.uid}）。重新确认会更换主人，不转移历史。` : '尚未登记主人：默认 QQ 号不代表你已确认，请填写本人 QQ 号与姓名。'}</p>
            <p className="text-mute">最近读取的模型状态：{data.model.configured ? '已配置' : '未配置'}；密钥{data.model.key_saved ? '已存（不回显）' : '未存（无密钥接口可正常使用）'}。保存模型后可重新读取核验。</p>
          </div> : <p role="status">{busy ? '正在核验，请稍候。' : '当前有效身份待核验；请先重新读取。'}</p>}
          <fieldset disabled={busy || needsRead} className="grid gap-3 mt-3">
            <Field label="本人 QQ 号"><Input label="本人 QQ 号" value={uid} onChange={v => { setUid(v); setConfirmed(false); }} placeholder="填写本人 QQ，5–12 位数字" /></Field>
            <Field label="姓名"><Input label="主人姓名" value={name} onChange={v => { setName(v); setConfirmed(false); }} placeholder="希望她怎样称呼你" /></Field>
            <label className="flex items-center gap-2"><input type="checkbox" checked={confirmed} onChange={e => setConfirmed(e.target.checked)} />我确认将以上 QQ 号与姓名登记为主人；已有主人会被更换，历史不转移。</label>
            <Btn kind="primary" disabled={busy || needsRead || !confirmed || !!ownerInputError(uid, name)} onClick={() => void save()}>确认并保存主人</Btn>
            {ownerInputError(uid, name) && <p className="text-mute">{ownerInputError(uid, name)}</p>}
          </fieldset>
          {error && <Err msg={error} />}
          {note && <p role="status" className="text-leaf">{note}</p>}
        </section>
        <p className="text-mute">可选：关闭指引后进入 <a href="#settings" onClick={() => setOpen(false)}>设置（QQ 接入、运行权限等）</a>。仅提供入口，不会自动改变设置。</p>
      </div>
    </Modal>}
  </>;
}
