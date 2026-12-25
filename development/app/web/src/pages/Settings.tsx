/** 设置：她是谁（人格只有一套）、规矩、开不开口（安静模式=说话闸）、自由活动、模型、配置项。 */
import { useEffect, useRef, useState } from 'react';
import { api, errText } from '../lib/api';
import { Btn, Card, Err, Field, Input, Loading, Stat, Switch, Tabs, Tag, useLoad, useToast } from '../components/ui';
import { arr, cut, num, ts } from '../lib/format';
import { serializeWindows, windowsFromJson, windowsJson, windowsProblem } from '../lib/daily-windows';
import { ModelProfiles } from './ModelProfiles';
import { EmbeddingSettings } from './EmbeddingSettings';
import ContextLinks from './ContextLinks';

type 设置 = Record<string, any>;

export default function Settings({ target }: { target?: string } = {}) {
  const toast = useToast();
  const d = useSettingsLoad();
  const [tab, setTab] = useState('脾气');
  const requested = target === 'models' ? '模型与配置' : target === 'runtime' ? '运行设置' : '';
  const [chapter, setChapter] = useState<string>(requested || '人格手稿');
  const [runtimeVisited, setRuntimeVisited] = useState(target === 'runtime');
  const settingsRoot = useRef<HTMLDivElement>(null);
  const openChapter = (name: string) => {
    if (name === '运行设置') setRuntimeVisited(true);
    setChapter(name);
    const page = settingsRoot.current?.closest('.page-content');
    if (page) page.scrollTop = 0;
  };
  useEffect(() => {
    // 切走时壳不传 target；这不是重置章节的请求。
    if (requested) openChapter(requested);
  }, [requested]);
  const [configGroup, setConfigGroup] = useState('身份');
  const 四 = (d.data?.['人格四字段'] || {}) as Record<string, unknown>;
  const 人格 = usePersonaDraft({
    personality: String(四['personality'] || ''),
    behavior_style: String(四['behavior_style'] || ''),
    reply_style: String(四['reply_style'] || ''),
    fallback: String(四['fallback'] || ''),
    规矩: String(d.data?.['规矩'] || ''),
    自言: String(d.data?.['自言'] || ''),
  }, d.data);
  const 人格四字段 = 人格.value;
  const { 规矩 } = 人格.value;
  const 脏 = 人格.dirty;
  const [新规矩, set新规矩] = useState('');
  const 名单 = useLoad(() => api.get<设置>('/mutes'), []);
  const [屏, set屏] = useState({ 会话: '', 谁: '', 备注: '' });
  const 委托 = useLoad(() => api.get<设置>('/commissions'), []);

  const 加屏蔽 = async () => {
    if (!屏.会话.trim()) {
      toast('先填会话：group:群号 或 private:QQ号', 'bad');
      return;
    }
    try {
      const got = await api.post<设置>('/mutes', 屏);
      toast(String(got['说明'] || '加上了'), 'ok');
      set屏({ 会话: '', 谁: '', 备注: '' });
      名单.reload();
    } catch (e) {
      toast(errText(e), 'bad');
    }
  };

  const 撤屏蔽 = async (id: number) => {
    try {
      await api.del(`/mutes/${id}`);
      toast('撤掉了', 'ok');
      名单.reload();
    } catch (e) {
      toast(errText(e), 'bad');
    }
  };

  const 存 = async (body: 设置): Promise<boolean> => {
    d.beginSave();
    try {
      const got = await api.put<设置>('/settings', body);
      toast(`改好了：${arr<string>(got['改了']).join('、') || '（没变）'}`, 'ok');
      return true;
    } catch (e) {
      // 预算冲突要留在对应输入行，不能只闪一条 toast 再被通用保存失败覆盖。
      if (body.竹鸟配置?.llm_max_tokens !== undefined) throw Error(errText(e) + ' 草稿已保留。');
      toast(errText(e), 'bad');
      return false;
    } finally {
      d.endSave();
    }
  };

  /** 向量通道密钥单独保存：不走 存()，失败时只给固定提示，避免把后端正文（可能带密钥或内部细节）弹出来。 */
  const 存密钥 = async (值: string, 清空: boolean): Promise<boolean> => {
    d.beginSave();
    try {
      await api.put<设置>('/settings', { 竹鸟配置: { embedding_key: 值 } });
      toast(清空 ? '向量通道密钥已清除（向量记忆会按配置停用）' : '向量通道密钥已保存（不回显）', 'ok');
      return true;
    } catch {
      toast('密钥没保存成功：输入框里的草稿还在，可以重试（错误正文不回显）', 'bad');
      return false;
    } finally {
      d.endSave();
    }
  };

  if (d.loading) return <Loading what="读设置" />;
  if (d.err && !d.data)
    return (
      <>
        <Err msg={d.err} />
        <Card title="读不到设置">
          <p>设置没能从服务端读出来。页面不会用任何已保存的凭据代为授权或兜底；先确认竹鸟服务在跑，再重试。</p>
          <p className="text-mute">模型地址与密钥在「模型接口方案」里保存；旧的模型代理凭据设置已退役，这里不再接受填写，也不会自动迁移。</p>
          <Btn onClick={d.reload}>重试读取</Btn>
        </Card>
      </>
    );
  const s = d.data || {};
  const 闸 = (s['说话闸'] || {}) as 设置;
  const 模型 = (s['模型'] || {}) as 设置;
  const 配置 = (s['竹鸟配置'] || {}) as 设置;
  const 默认 = (s['默认值'] || {}) as 设置;
  const 主人的规矩 = arr<设置>(s['主人的规矩']);

  const 改了 = Object.keys(配置).filter((k) => JSON.stringify(配置[k]) !== JSON.stringify(默认[k]));

  return (
    <div className="settings-desk" ref={settingsRoot}>
      <nav aria-label="设置章节" className="settings-nav">
        {['人格手稿', '说话与自由活动', '边界与名单', '委托审批', '模型与配置', '运行设置'].map((name, index) => (
          <button type="button" key={name} aria-current={chapter === name ? 'page' : undefined}
            aria-controls={`settings-chapter-${index}`} onClick={() => openChapter(name)}>
            {name}
            {index === 0 && 脏 && <span aria-label="人格手稿有未保存改动" title="人格手稿有未保存改动"> ·</span>}
          </button>
        ))}
      </nav>
      {d.err ? <Err msg={d.err} /> : null}
      <div className="chapter-workspace min-w-0">
          <section id="settings-chapter-0" aria-label="人格手稿" hidden={chapter !== '人格手稿'} className="chapter-panel space-y-6">
<Card
        title="她是谁（人格·只有这一套）"
        extra={
          <>
            <Tag tone={脏 ? 'warn' : 'plain'}>{脏 ? '还没存' : '已同步'}</Tag>
            {脏 ? (
              <Btn
                kind="primary"
                disabled={人格.saving}
                onClick={() => 人格.save(存)}
              >
                {人格.saving ? '保存中…' : '存下来'}
              </Btn>
            ) : null}
            <Btn
              disabled={人格.saving}
              onClick={人格.reset}
            >
              撤回改动
            </Btn>
          </>
        }
      >
        {人格.error ? <Err msg={人格.error} /> : null}
        {人格.conflict ? <p className="text-warn">服务端已更新：{人格.conflicts.join("、")}；保留了这些字段的草稿，保存将覆盖相应字段，或撤回改动以同步。</p> : null}
        <Tabs value={tab} onChange={setTab} tabs={[{ key: '脾气', label: '人格（四字段）' }, { key: '规矩', label: '规矩（红线）' }, { key: '自言', label: '自言' }, { key: '联想词索引', label: '联想词索引' }]} />
        <div className="mt-2">
          {tab === '脾气' ? (
            <div className="space-y-3">
              {(
                [
                  ['personality', '她是谁（人格）', '身份、性格底色、主人在最前——她眼里谁最重要写在第一句'],
                  ['behavior_style', '她怎么做事（行为风格）', '脾气、表情包习惯、边界、别人劝不动的守卫都归这'],
                  ['reply_style', '她怎么说话（回复风格）', '语气、节奏、口头禅、打字长短'],
                  ['fallback', '备用风格（场合切换）', '某些场合换的一套说法；不用就留空'],
                ] as const
              ).map(([key, title, hint]) => (
                <div key={key}>
                  <div className="mb-1 flex items-baseline gap-2">
                    <span className="text-leaf">{title}</span>
                    <span className="text-mute text-xs">{hint}</span>
                  </div>
                  <textarea
                    aria-label={title} value={人格四字段[key] || ''}
                    onChange={(e) => {
                      人格.change(key, e.target.value);
                    }}
                    rows={key === 'personality' ? 8 : 6}
                    className="w-full resize-y border border-line bg-ink-3 px-2 py-1 font-mono outline-none focus:border-leaf"
                  />
                </div>
              ))}
            </div>
          ) : tab === '规矩' ? (
            <textarea
              aria-label="规矩" value={规矩}
              onChange={(e) => {
                人格.change('规矩', e.target.value);
              }}
              rows={20}
              className="w-full resize-y border border-line bg-ink-3 px-2 py-1 font-mono outline-none focus:border-leaf"
            />
          ) : tab === '联想词索引' ? (
            <ContextLinks mode="index" />
          ) : (
            <div className="space-y-3">
              <p className="text-mute">自言是程序独立保存的风格文件副本，仅作额外风格参考，不替换人格四字段或规矩。可直接编辑或清空；按改动字段保存，只改这里不会改人格四字段或规矩。</p>
              <textarea
                aria-label="自言全文" value={人格.value.自言}
                onChange={e => 人格.change('自言', e.target.value)}
                placeholder="暂无自言"
                rows={20}
                className="w-full resize-y border border-line bg-ink-3 px-2 py-1 font-mono outline-none focus:border-leaf"
              />
              {!人格.value.自言 ? <p className="text-mute">暂无自言</p> : null}
            </div>
          )}
        </div>
        <p className="text-mute">四栏按 MaiBot 人格的写法分开管：改哪栏存哪栏（其余不动），存完下一句话就按新的来。规矩与自言也按各自改动保存；联想词索引由你和竹鸟通过联想词工具维护。</p>
      </Card>
          </section>
          <section id="settings-chapter-1" aria-label="说话与自由活动" hidden={chapter !== '说话与自由活动'} className="chapter-panel space-y-6">
<Card
        title="她开不开口"
        extra={
          <>
            <Tag tone={闸['安静模式'] ? 'warn' : 'ok'}>{闸['安静模式'] ? '安静模式（她不出声）' : '正常说话'}</Tag>
            <Btn onClick={d.reload}>刷新</Btn>
          </>
        }
      >
        <div className="flex flex-wrap items-center gap-6">
          <label className="flex items-center gap-2">
            <BooleanSetting
              value={!!闸['安静模式']}
              serverVersion={d.data}
              onSave={(v) => 存({ 说话闸: v })}
              labels={['安静', '说话']}
            />
            <span className="text-mute">安静模式（配置项 mute_replies：她一个字都发不出去）</span>
          </label>
        </div>
        <p className="mt-2 text-mute">
          安静模式=配置项 mute_replies，发送前在 loop 里硬拦（工具/主动/界面都拦），下一句就管住。QQ 上不上线的总闸在「开关」页的「QQ 网关」。
        </p>
      </Card>
<Card title="说话与自由活动的细项" extra={<span className="text-mute">改哪项存哪项；同一项只在这里出现一次</span>}>
          <ConfigGroups
            组们={说话与活动组}
            配置={配置}
            改了={改了}
            serverVersion={d.data}
            group={configGroup}
            onGroup={setConfigGroup}
            onSave={(k, v) => 存({ 竹鸟配置: { [k]: v } })}
          />
      </Card>
          </section>
          <section id="settings-chapter-2" aria-label="边界与名单" hidden={chapter !== '边界与名单'} className="chapter-panel space-y-6">
<Card title="你在界面上给她立的规矩" extra={<span className="text-mute">写进库，她每轮都会看到</span>}>
        <div className="flex gap-2">
          <input
            aria-label="新增规矩" value={新规矩}
            onChange={(e) => set新规矩(e.target.value)}
            placeholder="比如：晚上十二点以后别在群里说话"
            className="min-w-0 flex-1 border border-line bg-ink-3 px-2 py-1 outline-none focus:border-leaf"
          />
          <Btn
            kind="primary"
            onClick={async () => {
              if (!新规矩.trim()) return;
              try {
                await api.post('/settings/rule', { 规矩: 新规矩 });
                toast('记下了', 'ok');
                set新规矩('');
                d.reload();
              } catch (e) {
                toast(errText(e), 'bad');
              }
            }}
          >
            立一条
          </Btn>
        </div>
        <div className="mt-2 max-h-[68vh] overflow-auto min-w-0 break-words pr-2" tabIndex={0} role="region" aria-label="界面规矩列表，可上下滚动查看">
          {主人的规矩.length ? (
            主人的规矩.map((r) => (
              <div key={String(r['id'])} className="flex flex-wrap items-center gap-2 border-b border-line py-1 last:border-0">
                <span className="w-16 shrink-0 text-mute">{String(r['kind'] || '')}</span>
                <span className="min-w-0 flex-1">{String(r['rule'])}</span>
                <span className="text-mute">{String(r['source'] || '')}</span>
                <Btn
                  kind="danger"
                  onClick={async () => {
                    try {
                      await api.del(`/settings/rule/${r['id']}`);
                      toast('停了', 'ok');
                      d.reload();
                    } catch (e) {
                      toast(errText(e), 'bad');
                    }
                  }}
                >
                  撤
                </Btn>
              </div>
            ))
          ) : (
            <p className="text-mute">还没立过。上面写一条试试。</p>
          )}
        </div>
      </Card>
<Card
        title="屏蔽名单（她不接谁的话）"
        extra={<span className="text-mute">只在她这边生效：消息照常记着，她不回</span>}
      >
        <div className="flex flex-wrap gap-2">
          <input
            aria-label="屏蔽会话" value={屏.会话}
            onChange={(e) => set屏((p) => ({ ...p, 会话: e.target.value }))}
            placeholder="group:群号 或 private:QQ号"
            className="min-w-0 flex-1 border border-line bg-ink-3 px-2 py-1 outline-none focus:border-leaf"
          />
          <input
            aria-label="屏蔽对象 QQ号" value={屏.谁}
            onChange={(e) => set屏((p) => ({ ...p, 谁: e.target.value }))}
            placeholder="只挡某个人的 QQ 号（留空=整段会话）"
            className="min-w-0 flex-1 border border-line bg-ink-3 px-2 py-1 outline-none focus:border-leaf"
          />
          <input
            aria-label="屏蔽备注" value={屏.备注}
            onChange={(e) => set屏((p) => ({ ...p, 备注: e.target.value }))}
            placeholder="备注（为什么）"
            className="w-40 border border-line bg-ink-3 px-2 py-1 outline-none focus:border-leaf"
          />
          <Btn kind="primary" onClick={加屏蔽}>
            加进名单
          </Btn>
          <Btn onClick={() => 名单.reload()}>刷新</Btn>
        </div>
        <p className="text-mute">
          QQ 协议层没有「拉黑」接口，删好友/禁言/踢人也不在她手里（红线）——所以屏蔽落在她自己这一侧：那个人说话她照常记得，但
          <b>不回、也不主动搭话</b>。整段会话留空「谁」就行。
        </p>
        <div className="mt-1 max-h-[68vh] overflow-auto min-w-0 break-words pr-2" tabIndex={0} role="region" aria-label="屏蔽名单列表，可上下滚动查看">
          {arr<设置>(名单.data?.['列表']).length ? (
            arr<设置>(名单.data?.['列表']).map((r) => (
              <div key={String(r['id'])} className="flex flex-wrap items-center gap-2 border-b border-line py-1 last:border-0">
                <span className="w-10 shrink-0 text-mute">#{String(r['id'])}</span>
                <span className="w-44 shrink-0 font-mono">{String(r['会话'])}</span>
                <span className="w-32 shrink-0 font-mono">{String(r['谁'])}</span>
                <span className="min-w-0 flex-1">{String(r['备注'])}</span>
                <span className="shrink-0 text-mute">{String(r['时间'])}</span>
                <Btn kind="danger" onClick={() => 撤屏蔽(Number(r['id']))}>
                  撤
                </Btn>
              </div>
            ))
          ) : (
            <p className="text-mute">名单是空的。</p>
          )}
        </div>
      </Card>
          </section>
          <section id="settings-chapter-3" aria-label="委托审批" hidden={chapter !== '委托审批'} className="chapter-panel space-y-6">
<Card
        title="别人托她办的活（大活等她问你）"
        extra={
          <span className="text-mute">
            后面还有 <b>{String(委托.data?.['统计']?.['待批'] ?? 0)}</b> 件等拍板
          </span>
        }
      >
        <p className="text-mute">
          别人（不是主人）托她办事：顺手的小活她自己办；要写东西/做项目/查资料写长文这类大活，她会先记在这里并
          去私聊问你。审批只认主人本人在 QQ 私聊里的原话：在 QQ 主人私聊发送「同意 编号」或「拒绝 编号」。
          这里只列出待批的给你看，页面不会代你批，也不认网页上的身份。
        </p>
        <div className="mt-1 max-h-[68vh] overflow-auto min-w-0 break-words pr-2" tabIndex={0} role="region" aria-label="待批委托列表，可上下滚动查看">
          {arr<设置>(委托.data?.['待批']).length ? (
            arr<设置>(委托.data?.['待批']).map((r) => (
              <div key={String(r['id'])} className="border-b border-line py-2 last:border-0">
                <div className="flex items-center gap-2">
                  <span className="w-12 shrink-0 text-mute">#{String(r['id'])}</span>
                  <span className="w-32 shrink-0 truncate">{String(r['who_name'] || r['who_id'])}</span>
                  <span className="w-40 shrink-0 font-mono text-mute">{String(r['where_key'])}</span>
                  <span className="min-w-0 flex-1">{String(r['ask'])}</span>
                  <span className="shrink-0 text-mute">{String(r['时间'])}</span>
                  <span className="shrink-0 text-[11px] text-mute">QQ 私聊回「同意 {String(r['id'])}」或「拒绝 {String(r['id'])}」</span>
                </div>
                <div className="pl-14 text-[11px] text-mute">
                  {String(r['kind'])} · {String(r['reason'] || '要花点工夫')}
                </div>
              </div>
            ))
          ) : (
            <p className="text-mute">现在没有等拍板的委托。</p>
          )}
        </div>
      </Card>
          </section>
          <section id="settings-chapter-4" aria-label="模型与配置" hidden={chapter !== '模型与配置'} className="chapter-panel space-y-6">
<ModelProfiles
        检测={
          <>
            <div className="grid grid-cols-2 gap-2">
              <Stat label="上次结果" value={模型['ok'] ? `通 ${num(模型['ms'])}ms` : '不通'} />
              <Stat label="刚试的一句" value={cut(模型['reply'], 60)} />
            </div>
            <p className="text-mute">上次检测结果，不代表切换后的方案已验证；可点击「测一下」重新检测。</p>
            {模型['error'] ? <div className="text-bad">{String(模型['error'])}</div> : null}
            <div className="flex flex-wrap gap-2">
              <Btn
                onClick={async () => {
                  try {
                    const got = await api.get<Record<string, any>>('/models/test');
                    const m = (got?.['模型'] || {}) as 设置;
                    toast(
                      m['ok'] ? `通了 ${num(m['ms'])}ms，她回：${cut(m['reply'], 40)}` : `不通：${String(m['error'] || '')}`,
                      m['ok'] ? 'ok' : 'bad',
                    );
                  } catch (e) {
                    toast(errText(e), 'bad');
                  }
                }}
              >
                测一下
              </Btn>
              <Btn
                onClick={async () => {
                  try {
                    const got = await api.post<设置>('/tool', { 名字: 'self_check', 参数: { deep: false } });
                    toast(cut(JSON.stringify(got), 200), 'ok');
                  } catch (e) {
                    toast(errText(e), 'bad');
                  }
                }}
              >
                自检
              </Btn>
            </div>
          </>
        }
      />
<Card title={`配置项（改过 ${改了.length} 个）`} extra={<span className="text-mute">白名单里的键能改；存进 {String(s['配置文件'] || '')}</span>}>
          <ConfigGroups
            组们={通用配置组}
            配置={配置}
            改了={改了}
            serverVersion={d.data}
            group={configGroup}
            onGroup={setConfigGroup}
            onSave={(k, v) => 存({ 竹鸟配置: { [k]: v } })}
          />
      </Card>
<EmbeddingSettings
        配置={配置}
        改了={改了}
        onSaveSecret={存密钥}
        renderRow={(k, v, 改过) => <Row key={k} k={k} v={v} serverVersion={d.data} 改过={改过} onSave={(x) => 存({ 竹鸟配置: { [k]: x } })} />}
      />
          </section>
          <section id="settings-chapter-5" aria-label="运行设置" hidden={chapter !== '运行设置'} className="chapter-panel space-y-6">
            {(chapter === '运行设置' || runtimeVisited) && <RuntimeSettings />}
          </section>
      </div>
    </div>
  );
}

type RuntimeAction = 'window' | 'archive-preference' | 'archive' | 'clear' | 'confirm-unknown';

const budgetRoute = (live: 设置 | null) => live?.capacity?.route_id as string | undefined;
const manualText = (value: unknown) => Number.isInteger(value) && Number(value) >= 0 ? String(value) : '';

/** 写入前使用同一门控与请求构造；不接受会话授权或目标执行参数。 */
export function runtimeRequest(action: RuntimeAction, value: string, live: 设置 | null, context: 设置 | null): { path: string; body: 设置 } | null {
  if (action === 'window' && live && /^\d+$/.test(value) && Number(value) <= 100000000) {
    const route = budgetRoute(live);
    return { path: '/work-scene/context-window', body: { window: Number(value), ...(route ? { expected_route: route } : {}) } };
  }
  if (action === 'archive-preference' && context && /^\d+$/.test(value) && Number(value) >= 2 && Number(value) <= 200)
    return { path: '/work-scene/context/archive-preference', body: { keep_last: Number(value) } };
  if (action === 'archive' && context && Number.isSafeInteger(context.revision) && context.revision >= 0 && /^\d+$/.test(value) && Number(value) >= 2 && Number(value) <= 200)
    return { path: '/work-scene/context/archive', body: { expected_revision: context.revision, keep_last: Number(value), summary: '' } };
  if (action === 'clear' && context && Number.isSafeInteger(context.revision) && context.revision >= 0
    && Number.isSafeInteger(context.message_count) && (context.message_count > 0 || context.has_summary === true))
    return { path: '/work-scene/context/clear', body: { expected_revision: context.revision, confirm: true } };
  if (action === 'confirm-unknown' && live?.activity?.autonomy?.phase === 'unknown')
    return { path: '/free-activity/confirm-unknown', body: { confirm: true } };
  return null;
}

export function runtimeError(error: unknown): string {
  const text = errText(error);
  return `${text}${/版本冲突|revision|409/i.test(text) ? '；请手动刷新并核对最新上下文后再操作。' : '；请核对实际状态后再操作。'}失败不会自动重试。`;
}

export function RuntimeSettings() {
  const [live, setLive] = useState<设置 | null>(null);
  const [permission, setPermission] = useState<设置 | null>(null);
  const [context, setContext] = useState<设置 | null>(null);
  const [subagents, setSubagents] = useState<设置[] | null>(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(false);
  const [updated, setUpdated] = useState(0);
  const [windowInput, setWindowInput] = useState('');
  const [windowError, setWindowError] = useState('');
  // null 代表没有草稿；旧端未提供路由时，草稿仍要与未编辑状态区分。
  const [draftRoute, setDraftRoute] = useState<{ id?: string } | null>(null);
  const [keepLast, setKeepLast] = useState('');
  const keepLastDirty = useRef(false);
  const pending = useRef(false);
  const mounted = useRef(false);
  const read = async () => {
    const results = await Promise.allSettled([
      api.get<设置>('/work-scene/status'), api.get<设置>('/work-scene/permissions'),
      api.get<设置>('/work-scene/context?overview=true'), api.get<设置>('/subagents'),
    ]);
    if (!mounted.current) return;
    const value = (i: number) => results[i].status === 'fulfilled' ? results[i].value : null;
    setLive(value(0)); setPermission(value(1)); setContext(value(2));
    const savedKeep = value(2)?.archive_keep_last;
    if (!keepLastDirty.current) setKeepLast(Number.isInteger(savedKeep) && savedKeep >= 2 && savedKeep <= 200 ? String(savedKeep) : '');
    const manual = value(0)?.capacity?.manual_window;
    if (!draftRoute) setWindowInput(manualText(manual));
    setSubagents(value(3) ? arr<设置>(value(3)?.['活']) : null);
    const paths = ['全局状态', '权限', '共享上下文', '子代理'];
    setError(results.flatMap((r, i) => r.status === 'rejected' ? [`${paths[i]}读取失败：${errText(r.reason)}`] : []).join('；'));
    setUpdated(Date.now());
    return { live: value(0), context: value(2) };
  };
  const refresh = async () => {
    if (pending.current) return;
    pending.current = true; setBusy(true);
    try { if ((await read())?.live) setWindowError(''); }
    finally { pending.current = false; if (mounted.current) setBusy(false); }
  };
  useEffect(() => {
    mounted.current = true;
    void refresh();
    return () => { mounted.current = false; };
  }, []);
  const routeChanged = !!live && !!draftRoute && draftRoute.id !== budgetRoute(live);
  const request = (action: RuntimeAction, value = '') =>
    action === 'window' && routeChanged ? null : runtimeRequest(action, value, live, context);
  const write = async (action: RuntimeAction, value = '') => {
    if (pending.current) return;
    const req = request(action, value);
    if (!req) return;
    if (action === 'clear' && !window.confirm(
      `清空模型当前的 ${context?.message_count} 条上下文记录和摘要？\n\n本次不归档，清空后无法撤销。聊天记录、长期记忆、任务和已有归档都会保留。`
    )) return;
    if (action === 'window' && !draftRoute) setDraftRoute({ id: budgetRoute(live) });
    if (action === 'window') setWindowError('');
    pending.current = true; setBusy(true); setNotice(''); setError('');
    try {
      if (action === 'archive') req.body.operation_id = crypto.randomUUID();
      const result = await api.post<设置>(req.path, req.body);
      if (!mounted.current) return;
      if (action === 'clear') {
        if (result.revision !== req.body.expected_revision + 1 || result.message_count !== 0)
          throw new Error('清空回执不完整，请刷新运行设置核对');
        const latest = (await read())?.context;
        if (!mounted.current) return;
        if (!latest || !Number.isSafeInteger(latest.revision) || latest.revision < result.revision
          || (latest.revision === result.revision && (latest.message_count !== 0 || latest.has_summary)))
          throw new Error('已收到清空回执，但无法核对最新状态，请刷新运行设置');
        setNotice(latest.revision === result.revision ? '已清空模型当前上下文。新请求仍会加载人格和工具。'
          : '已清空，随后上下文又有更新。未清除新内容。');
        return;
      }
      if (action === 'window') {
        if (result.manual_window !== Number(value) || result.route_id !== req.body.expected_route)
          throw new Error('窗口写入响应未确认原路由和所选值，请手动刷新核对');
      }
      if (action === 'archive-preference') {
        if (result.archive_keep_last !== Number(value)) throw new Error('归档偏好写入响应未确认所选值，请刷新核对');
        keepLastDirty.current = false;
        setKeepLast(String(result.archive_keep_last));
      }
      const archive = action === 'archive' ? arr<设置>(result.archives).find(a => a.id === result.archive_id) : null;
      if (action === 'archive' && (!archive || !Number.isInteger(result.revision) || !Array.isArray(result.messages))) throw new Error('归档响应不完整，请刷新核对实际结果');
      setNotice({ 'archive-preference': '归档偏好已保存，正在重读确认；不会执行归档。', window: `服务端已保存 ${result.manual_window === 0 ? '0（自动）' : result.manual_window + ' tokens'}；正在重读当前路由，不能扩大服务端上限。`, archive: `已归档 ${archive?.count} 条，当前保留 ${result.messages?.length} 条（含 system / 完整工具组），revision ${result.revision}。旧原文保留可恢复；未自动恢复自主活动。`, 'confirm-unknown': '已清除 unknown 异常锁定并清空自主目标，保持静止；不会重放任务。确认后可显式恢复自主活动，由竹鸟自行决定目标。' }[action]);
      const current = await read();
      if (mounted.current && (action === 'window' || action === 'archive-preference')) {
        const actual = action === 'window' ? current?.live?.capacity?.manual_window : current?.context?.archive_keep_last;
        const expected = Number(value);
        if (action === 'window' && budgetRoute(current?.live ?? null) !== req.body.expected_route) {
          setNotice('');
          setError('重读时未能确认原路由，已保留窗口预算草稿。请手动刷新核对，不会自动重试。');
        } else if (actual !== expected) {
          setNotice('');
          setError(`写入响应已确认所选值，但重读${actual == null ? '未取得实际值' : `实际值为 ${actual}`}，与所选 ${expected} 未能确认一致。请核对当前路由/上下文状态；不会自动重试。`);
        } else if (action === 'archive-preference') setNotice(`已重读确认归档偏好 ${actual} 条；服务重启后保留，不改变自动整理策略。`);
        else if (action === 'window') {
          setDraftRoute(null);
          setWindowInput(String(actual));
          setNotice(`已重读确认手动预算 ${actual === 0 ? '0（自动）' : actual + ' tokens'}；有效窗口以当前路由为准，不能扩大服务端上限。`);
        }
      }
    } catch (e) {
      if (mounted.current) {
        if (action === 'window') setWindowError(errText(e) + ' 窗口草稿已保留，请点击「刷新运行设置」核对。失败不会自动重试。');
        else setError(runtimeError(e));
        // 写结果未知或冲突时先关闭对应入口；必须手动刷新核对，不能沿用旧快照重试。
        if (action === 'archive' || action === 'archive-preference' || action === 'clear') setContext(null);
        else setLive(null);
      }
    } finally { pending.current = false; if (mounted.current) setBusy(false); }
  };
  const activity = live?.activity ?? {}, capacity = live?.capacity ?? {}, metrics = live?.metrics ?? {};
  const metric = (value: unknown, digits = 0) => typeof value === 'number' && Number.isFinite(value) ? value.toFixed(digits) : '未知';
  const recentArchives = arr<设置>(context?.archives).slice(-5).reverse();
  const policy = typeof capacity.hint_percent === 'number' && typeof capacity.target_percent === 'number'
    ? `估算占用达到 ${capacity.hint_percent}% 时提示，不强制整理。按需回收以约 ${capacity.target_percent}% 为目标，按完整消息组取整。`
    : '当前后端未返回整理阈值。';
  const states: Record<string, string> = { stopping: '停止中', still: '自主已静止', running: '自主运行中', waiting: '等待' };
  return <>
    <p className="text-mute">全局共享设置，不代表某个工作或会话。进入时读取一次；可手动刷新，写成功后重读。{updated ? `最近读取 ${ts(updated)}` : '尚未读到状态'}</p>
    <div className="flex flex-wrap items-center gap-3">
      <Btn disabled={busy} onClick={() => void refresh()}>{busy ? '处理中…' : '刷新运行设置'}</Btn>
      <span>当前上下文 {metric(context?.message_count)} 条</span>
      <Btn kind="danger" disabled={busy || !request('clear')} onClick={() => void write('clear')}>清空当前上下文</Btn>
    </div>
    <p className="text-mute">清空不留摘要，不影响聊天记录、长期记忆、任务和已有归档。正在处理的请求不会被中断，请在本轮结束后操作。</p>
    {error && <Err msg={error} />}{notice && <p role="status">{notice}</p>}
    <Card title="全局自主状态 / 共享上下文">
      <p>{states[activity.autonomous_state] ?? '自主状态未知'} · 目标：{activity.autonomy?.goal || '未提供'} · 阶段：{activity.autonomy?.phase ?? '未知'}</p>
      <p>自主线程 {metric(activity.autonomous_threads)} · 后台命令 {metric(live?.background_commands)}；静止不会取消已有命令或子代理。</p>
      <p>全局最近子代理记录（最多 12 条，非完整实时清单）：{subagents ? subagents.map(s => `${s.jid}：${s['状态'] || '未知'}`).join('；') || '暂无记录' : '未知'}</p>
      <p>模型 {capacity.model || '未知'} · 窗口 {metric(capacity.window)} tokens · 来源 {capacity.source || '未知'} · 更新 {capacity.updated_ms ? ts(capacity.updated_ms) : '未提供'}</p>
      <p>输入估算 {metric(metrics.input_estimate)} · 输出预留 {metric(metrics.output_reserve)} · 上下文估算占比 {typeof metrics.occupancy === 'number' ? metric(metrics.occupancy * 100, 1) + '%' : '未知'}</p>
      <p>API 实际输入 {metric(metrics.input_tokens_actual)} · 实际输出 {metric(metrics.output_tokens_actual)} · 用量来源 {metrics.usage_source ?? '未知'}</p>
      <p>模型请求平均输出速度 {metric(metrics.model_request_tok_s, 1)} tok/s · 整轮平均输出速度 {metric(metrics.round_tok_s, 1)} tok/s · 耗时快照 {metric(metrics.running === true && typeof metrics.started_ms === 'number' ? Math.max(0, (updated - metrics.started_ms) / 1000) : metrics.elapsed_s, 1)} 秒</p>
      <p className="text-mute">请求平均速度＝API 输出 / 模型请求耗时，非纯流式生成速度；整轮速度含工具与等待时间。未提供的指标显示未知；样本 {metrics.run_id ?? '未知'}，更新 {metrics.updated_ms ? ts(metrics.updated_ms) : '未知'}。</p>
      {activity.autonomy?.phase === 'unknown' && <><p>请先人工核对中断前执行结果。清除异常锁定会清空自主目标、保持静止，不会重放任务；确认后可显式恢复自主活动，由竹鸟自行决定目标。</p><Btn disabled={busy || !request('confirm-unknown')} onClick={() => { if (window.confirm('已人工核对中断前执行结果？清除 unknown 会清空自主目标并保持静止，不会重放任务。确认后可显式恢复自主活动，由竹鸟自行决定目标。')) void write('confirm-unknown'); }}>清除 unknown（已核对结果）</Btn></>}
    </Card>
    <Card title="模型窗口预算 / 上下文归档">
      <p>当前路由已保存手动预算：{Number.isInteger(capacity.manual_window) ? capacity.manual_window === 0 ? '0（自动）' : `${capacity.manual_window} tokens` : '未知，请刷新核对'}；有效窗口：{metric(capacity.window)} tokens。</p>
      <Field label="手动窗口预算草稿" hint="tokens，0 表示自动选择有效窗口，不是未保存；点击应用才写入，仅当前模型与端点">
        <Input value={windowInput} onChange={v => {
          if (!draftRoute) setDraftRoute({ id: budgetRoute(live) });
          setWindowInput(v);
        }} disabled={busy || !live || routeChanged} />
      </Field>
      {routeChanged && <>
        <p role="alert" className="text-warn">模型或端点已切换，旧草稿不会应用到当前路由。</p>
        <Btn disabled={busy} onClick={() => {
          setDraftRoute(null);
          setWindowInput(manualText(capacity.manual_window));
          setNotice('');
        }}>放弃旧草稿，按当前路由重新编辑</Btn>
      </>}
      <Btn disabled={busy || !request('window', windowInput)} onClick={() => void write('window', windowInput)}>应用窗口预算</Btn>
      {windowError && <Err msg={windowError} />}
      <p>{policy} 模型可以主动指定需要腾出的量。估算含工具、图片、余量和输出预留，超过有效窗口仍会拦截。</p>
      <p className="text-mute">当前路由输出上限：{capacity.output_limit ? metric(capacity.output_limit) : '上游未确认'}。最近请求：输入实报 {metric(metrics.input_actual)}，其中缓存 {metric(metrics.cached_actual)}，预算提示 {metrics.hint_in_request == null ? '未知' : metrics.hint_in_request ? '已加入' : '未加入'}。</p>
      {!!recentArchives.length && <details className="text-sm">
        <summary>近期归档 · 最近 {recentArchives.length} 笔</summary>
        {recentArchives.map(entry => {
          const b = entry.budget;
          const label = entry.reason === 'before_restore' ? '恢复前留存'
            : b?.trigger === 'manual' ? '手动归档' : b?.trigger === 'after_hint' ? '提示后整理'
              : b?.trigger === 'model' ? '模型主动整理' : '旧记录';
          return <div key={entry.id} className="mt-2 border-t border-line pt-2">
            <p>{entry.created_ms ? ts(entry.created_ms) : ''} · {label} · 移出 {metric(entry.count)} 条</p>
            {b?.window != null || b?.trigger === 'after_hint' || b?.trigger === 'model' ? <>
              <p>总量估算 {metric(b.total_estimate)} → {metric(b.remaining_estimate)} / {metric(b.window)} · 输出预留 {metric(b.output_reserve)}</p>
              <p>输入实报 {metric(b.input_actual)} → {metric(b.next_input_actual)} · 其中缓存 {metric(b.cached_actual)} → {metric(b.next_cached_actual)}</p>
            </> : null}
          </div>;
        })}
        <p className="text-mute">实报对比同一来源的前后两次请求。新材料、切换工具也会改变用量；未知不等于零。</p>
      </details>}
      <p>手动归档按条数整理共享历史，不受上述阈值限制，可能移出其他窗口和视频的记录。原文可查回，不会自动恢复自主活动。共享上下文 revision：{context?.revision ?? '未知'}。</p>
      <Field label="本次归档保留最近消息" hint="2–200 条。点击保存偏好后服务重启仍保留；归档按钮使用当前草稿。不是自动整理策略，也不改变模型容量。system 消息和完整工具组保留，实际条数可能更多。"><Input value={keepLast} onChange={v => { keepLastDirty.current = true; setKeepLast(v); }} disabled={busy} /></Field>
      <Btn disabled={busy || !request('archive-preference', keepLast)} onClick={() => void write('archive-preference', keepLast)}>保存归档偏好</Btn>
      <Btn disabled={busy || !request('archive', keepLast)} onClick={() => void write('archive', keepLast)}>归档旧内容（原文保留可恢复）</Btn>
    </Card>
    <Card title="全局权限边界">
      <p>实际权限：{permission?.all_tools_open === true ? '全部工具统一开放' : '未知'} · 工作区：{permission?.workspace ?? '未知'}</p>
      <p className="text-mute">文件工具仍通过受控工作区 API 操作，保留路径、链接、文件校验和撤销取消检查。文件边界：{permission?.file_boundary ?? '未知'}。</p>
      <p className="text-mute">命令按当前 Windows 账户权限运行，不提供命令沙箱；命令后端：{permission?.command_backend ?? '未知'}。更改工作区会使文件操作的旧执行上下文失效；正在运行的命令须另行取消。</p>
    </Card>
  </>;
}

export const DEFAULTS_ORDER: Record<string, string[]> = {
  身份: ['bot_name', 'master_name', 'master_id', 'bot_id'],
  界面: ['webapi_host', 'webapi_port', 'service_port'],
  说话: ['humanize_enabled', 'typing_ms_per_char', 'typing_min_ms', 'typing_max_ms', 'split_reply_enabled', 'split_max_parts', 'send_min_gap_ms', 'send_rate_private', 'send_rate_group', 'private_reply_debounce_s', 'private_backlog_merge_enabled', 'private_backlog_merge_threshold'],
  记忆: ['short_term_limit', 'short_term_hours', 'recall_limit', 'auto_recall_enabled', 'auto_recall_limit', 'auto_recall_skip_messages', 'recall_halflife_hours', 'heuristic_recall_enabled', 'heuristic_impression', 'heuristic_recall_limit', 'db_busy_timeout_ms'],
  向量记忆: ['embedding_enabled', 'person_embedding_enabled', 'embedding_provider', 'embedding_base_url', 'embedding_model', 'embedding_min_sim', 'embedding_weight', 'embedding_batch', 'embedding_account'],
  表情包: ['face_enabled', 'face_score_threshold'],
  活: ['task_max_open', 'task_max_steps', 'task_step_timeout_s', 'task_max_rounds', 'task_max_resumes', 'task_resume_min_idle_min', 'task_aging_days', 'task_tool_rounds'],
  自由活动: ['intention_wake_enabled', 'observation_urls', 'free_activity_enabled', 'free_activity_windows', 'free_activity_timezone', 'free_activity_temporary_max_minutes', 'free_activity_step_pause_s', 'free_activity_wrap_timeout_s', 'free_activity_failure_rest_s'],
  署理: ['worker_enabled', 'worker_tick_s'],
  模型: ['llm_max_tokens', 'llm_temperature', 'llm_timeout_s'],
  上网: ['search_engine', 'filebox_max_mb'],
  手机: ['phone_enabled', 'phone_adb_path', 'phone_serial'],
  追番: ['anime_enabled', 'anime_push_hour', 'anime_source'],
  每日记忆整理: ['learn_enabled', 'impression_study_hour'],
  QQ: ['qq_enabled', 'qq_http_port', 'qq_ws_port', 'llbot_http'],
  日志: ['log_level', 'log_keep_days', 'timezone'],
  工作区: ['workspace_dir'],
};

/** 配置项的中文说人话翻译（键名照旧保留，说明只是旁注）。 */
const 说明: Record<string, string> = {
  // 身份
  bot_name: '她的名字（群里自称、写记忆时用）',
  master_name: '主人的名字（判定「主人说话」用）',
  master_id: '主人的 QQ 号（身份核验与既有授权使用；是否参与回复由主模型自主决定）',
  bot_id: '她自己的 QQ 号（空=启动时从网关取）',
  // 界面
  webapi_host: '界面服务监听地址（127.0.0.1=只给本机）',
  webapi_port: '界面（Web API）端口',
  service_port: '竹鸟服务自己的端口（界面后端，默认 7712）',
  // 说话
  humanize_enabled: '打字延迟开关（拆句由 split_reply_enabled 单独控制）',
  typing_ms_per_char: '打字速度，毫秒/字（越大越慢）',
  typing_min_ms: '打字延迟下限（毫秒）',
  typing_max_ms: '打字延迟上限（毫秒）',
  split_reply_enabled: '旧自动回复拆分（不影响 send_message）',
  split_max_parts: '旧自动回复最多拆几段（不限制主动发言）',
  send_min_gap_ms: '同一会话两条消息最少隔多久（毫秒）',
  send_rate_private: '私聊每分钟最多发几条',
  send_rate_group: '群聊每分钟最多发几条',
  private_reply_debounce_s: '私聊尾沿等待（秒）：她等你把话说完再回；持续发消息会一直顺延，安静这么久才处理同一批；0=关闭尾沿等待及原尾沿合并，独立积压合并开关仍有效',
  private_backlog_merge_enabled: '私聊积压合并开关（默认关）：独立于尾沿等待，积压消息超过私聊阈值时合并处理',
  private_backlog_merge_threshold: '私聊积压合并阈值（非负整数）：超过才合并；3 表示 4 条起合并',
  // 记忆
  short_term_limit: '短期记忆每会话保留几条',
  short_term_hours: '短期记忆保留多少小时',
  recall_limit: '其他召回使用的长期记忆条数上限；间隔自动主召回另用 auto_recall_limit',
  auto_recall_enabled: '间隔自动召回开关（默认开）：关闭时连同该轮自然拉起补充一起关闭；不影响主动记忆工具或向量索引',
  auto_recall_limit: '一次自动主召回候选条数上限（正整数，无上限，默认 7）；自然拉起条数另设，实际注入仍受现有字数预算限制',
  auto_recall_skip_messages: '自动记忆检索跳过条数（非负整数）：每次检索后跳过这么多条新消息；0=每条都检索',
  recall_halflife_hours: '召回打分的半衰期（小时，越大记得越久）',
  heuristic_recall_enabled: '自然拉起总开关（用印象去搜记忆）',
  heuristic_impression: '是否让模型先把局面写成印象（关=用原话搜）',
  heuristic_recall_limit: '自然拉起一次最多想起几条',
  db_busy_timeout_ms: '数据库忙时最多等多久（毫秒）',
  // 向量记忆
  embedding_enabled: '语义向量召回开关',
  person_embedding_enabled: '允许发送人物档案片段以建立向量索引',
  embedding_provider: '向量通道（cloudflare / openai 兼容）',
  embedding_base_url: 'openai 兼容通道的接口根地址',
  embedding_model: '向量模型名',
  embedding_min_sim: '相似度低于这条线不算「想起」',
  embedding_weight: '语义项在召回打分里的权重',
  embedding_batch: '一次请求最多嵌几条',
  embedding_account: 'Cloudflare 账户 ID（通道=cloudflare 时必填，会拼进 /accounts/{ID}/ai/run；它不是密钥；openai 兼容通道留空）',
  // 表情包
  face_enabled: '发表情包开关',
  face_score_threshold: '表情打分阈值（10 分制，过线才用）',
  // 活
  task_max_open: '同时最多挂几件活',
  task_max_steps: '一件活最多推几步',
  task_step_timeout_s: '一步最多允许多少秒',
  task_max_rounds: '一件活最多重来几轮',
  task_max_resumes: '掉线后最多自动续做几次',
  task_resume_min_idle_min: '她闲多少分钟才去续做没干完的活',
  task_aging_days: '活放多少天算过期',
  task_tool_rounds: '一步里最多几轮工具调用',
  // 署理
  worker_enabled: '后台署理开关（每日记忆整理、备份、维护；任务由统一工作 Runtime 执行）',
  worker_tick_s: '后台署理扫一圈的间隔（秒）',
  // 模型
  llm_max_tokens: '一次回复最多多少 token',
  llm_temperature: '发散度（0 稳 / 1 飘）',
  llm_timeout_s: '等模型回复最多多少秒',
  // 上网
  search_engine: '搜索用哪个引擎',
  filebox_max_mb: '文件盒最大占用（MB）',
  // 手机
  phone_enabled: '手机（ADB）工具开关',
  phone_adb_path: 'adb.exe 的路径（空=自动找）',
  phone_serial: '手机序列号（连多台时才填）',
  // 追番
  anime_enabled: '追番提醒开关',
  anime_push_hour: '每天几点推番（整点）',
  anime_source: '番剧数据源地址',
  // 学习
  learn_enabled: '每日学习开关（记忆与联想词整理）',
  impression_study_hour: '两项整理的默认整点（本机 0–23 时）',
  // QQ
  qq_enabled: 'QQ 直连开关',
  qq_http_port: 'OneBot/SnowLuma 的 HTTP 端口（发消息用）',
  qq_ws_port: 'OneBot/SnowLuma 的 WS 端口（收消息用）',
  llbot_http: 'OneBot/SnowLuma 的 HTTP 地址（实际共享收发用，不是只读兜底）',
  // 日志
  log_level: '日志级别（DEBUG / INFO / WARNING）',
  log_keep_days: '日志保留多少天',
  timezone: '时区',
  // 工作区
  workspace_dir: '所有工具的新下载与默认文件操作根目录（换盘或换目录都改这里）；各工具子目录会自动创建；修改只影响之后的操作，不会自动迁移或删除旧文件',
  // 自由活动
  intention_wake_enabled: '普通意向唤醒（不控制内置整理；默认关，自约到期或事件发生可在活动时段外想起，不自动发消息）',
  observation_urls: '允许持续观察的公开 HTTPS 地址',
  free_activity_enabled: '自由活动时段开关（默认关；开了才会到点自己活动）',
  free_activity_windows: '每天的自由活动时段（可多段；结束早于开始=跨夜；空=不安排固定时段）',
  free_activity_start: '旧单段键：只在后端还没有 windows 时显示（读取时会折算成上面的时段）',
  free_activity_end: '旧单段键：只在后端还没有 windows 时显示（等于开始时间=不安排固定时段）',
  free_activity_timezone: '自由活动按哪个时区算时间（例：Asia/Shanghai）',
  free_activity_temporary_max_minutes: '主人临时授权时单次最长多少分钟（上限，不会累加）',
  free_activity_step_pause_s: '两小轮之间歇几秒（别把设备占死）',
  free_activity_wrap_timeout_s: '到点收尾最多花多少秒',
  free_activity_failure_rest_s: '连续失败后休息多少秒（避免空烧模型）',
};

function BooleanSetting({ value, serverVersion, onSave, labels = ['开', '关'] }: {
  value: boolean; serverVersion: unknown; onSave: (value: boolean) => Promise<boolean>; labels?: [string, string];
}) {
  const draft = useSettingsDraft(value, serverVersion);
  return <span className="inline-flex items-center gap-2">
    <Switch on={draft.value} disabled={draft.saving} labels={labels} onChange={(next) => {
      draft.change(next);
      void draft.save(onSave);
    }} />
    {draft.dirty ? <Btn disabled={draft.saving} onClick={() => draft.save(onSave)}>{draft.saving ? '保存中…' : '重试保存'}</Btn> : null}
    {draft.dirty ? <Btn disabled={draft.saving} onClick={draft.reset}>撤回改动</Btn> : null}
    {draft.error ? <span className="text-bad">{draft.error}</span> : null}
    {draft.conflict ? <span className="text-warn">服务端已更新，草稿保留</span> : null}
  </span>;
}

export function Row({ k, v, serverVersion, 改过, onSave }: { k: string; v: unknown; serverVersion: unknown; 改过: boolean; onSave: (v: unknown) => Promise<boolean> }) {
  const urls = k === 'observation_urls' && Array.isArray(v);
  const draft = useSettingsDraft(urls ? v.join('\n') : String(v ?? ''), serverVersion);
  const { value: val, dirty } = draft;
  const 类型 = typeof v;
  return (
    <div className="flex flex-wrap items-center gap-2 border-b border-line py-1 last:border-0">
      <span className="w-full shrink-0 truncate sm:w-64" title={`${k} — ${说明[k] || '（暂无说明）'}`}>
        <span className="font-mono text-mute">
          {k}
          {改过 ? ' *' : ''}
        </span>
        <span className="block truncate text-[11px] text-leaf/80">{说明[k] || ''}</span>
      </span>
      {类型 === 'boolean' ? (
        <BooleanSetting value={v as boolean} serverVersion={serverVersion} onSave={onSave} />
      ) : (
        <>
          {urls ? <div className="min-w-48 flex-1">
            <textarea aria-label={说明[k]} rows={3} value={val} spellCheck={false}
              onChange={e => draft.change(e.target.value)}
              className="w-full border border-line bg-ink-3 px-2 py-1 font-mono focus:border-leaf" />
            <p className="text-mute">每行一个完整地址，不填密钥或登录链接。留空不访问外部来源。保存地址本身不会创建关注。</p>
          </div> : <input
            aria-label={说明[k] || k} value={val}
            aria-describedby={k === 'llm_max_tokens' ? 'output-budget-hint' : undefined}
            inputMode={k === 'impression_study_hour' || k === 'llm_max_tokens' ? 'numeric' : undefined}
            onChange={(e) => {
              draft.change(e.target.value);
            }}
            className="min-w-32 flex-1 border border-line bg-ink-3 px-2 py-0.5 font-mono outline-none focus:border-leaf"
          />}
          {dirty ? (
            <Btn
              disabled={draft.saving}
              onClick={() => draft.save(async (value) => {
                let out: unknown = value;
                if (k === 'llm_max_tokens' && (!/^\d+$/.test(value.trim()) || !Number.isSafeInteger(Number(value)) || Number(value) < 1))
                  throw Error('输出预算须为正整数。');
                if (类型 === 'number') out = Number(value);
                if (Array.isArray(v)) out = value.split(urls ? '\n' : ',').map((x) => x.trim()).filter(Boolean);
                if (k === 'impression_study_hour') {
                   const hour = value.trim();
                   if (!/^\d{1,2}$/.test(hour) || Number(hour) > 23) throw new Error('请输入 0–23 的整数小时');
                   out = Number(hour);
                 }
                return onSave(out);
              })}
            >
              {draft.saving ? '保存中…' : '存'}
            </Btn>
          ) : null}
        </>
      )}
      <span className="w-24 shrink-0 text-right text-[11px] text-mute">{类型}</span>
      {k === 'llm_max_tokens' && <p id="output-budget-hint" className="w-full text-[13px] text-mute">
        输出预算会占用模型窗口，也用于单次请求的输出上限，不会每次都生成这么多。主会话通常至少按 2400 预留，已知上游上限更小时按上限。长工具参数和推理也需要空间。可在<a href="#settings?section=runtime">运行设置</a>核对有效窗口。
      </p>}
      {draft.error ? <span role="alert" className="w-full text-bad wrap-anywhere">{draft.error}</span> : null}
      {draft.conflict ? <span className="text-warn">服务端已更新，草稿保留</span> : null}
    </div>
  );
}

/** 配置分组归属：说话/自由活动跟「说话与自由活动」同章，其余组留在「模型与配置」；向量记忆单独折叠，不再混进通用配置。 */
const 说话与活动组 = ['说话', '自由活动'];
const 通用配置组 = Object.keys(DEFAULTS_ORDER).filter((组) => 组 !== '向量记忆' && !说话与活动组.includes(组));

/** 配置分组面板：nav + 当前组的行。同一个键只在一个章节挂一次，由调用方决定挂哪几组。 */
function ConfigGroups({ 组们, 配置, 改了, serverVersion, group, onGroup, onSave }: {
  组们: string[];
  配置: 设置;
  改了: string[];
  serverVersion: unknown;
  group: string;
  onGroup: (g: string) => void;
  onSave: (k: string, v: unknown) => Promise<boolean>;
}) {
  const present = 组们.filter((组) => DEFAULTS_ORDER[组].some((k) => k in 配置));
  const active = present.includes(group) ? group : present[0];
  return (
    <>
      <nav aria-label="配置分组" className="mb-4 flex flex-wrap gap-2">
        {present.map((组) => <button type="button" key={组} aria-pressed={active === 组} className="border border-line px-3 py-2 text-left" onClick={() => onGroup(组)}>{组}</button>)}
      </nav>
      <div>
        {组们.map((组) => {
          const keys = DEFAULTS_ORDER[组].filter((k) => k in 配置);
          // 旧后端没有 windows 键：退回旧单段两行，绝不往旧 API 塞它不认识的键。
          if (组 === '自由活动' && !('free_activity_windows' in 配置)) {
            keys.push(...['free_activity_start', 'free_activity_end'].filter((k) => k in 配置));
          }
          if (!keys.length) return null;
          return (
            <div key={组} hidden={active !== 组} className="mb-2">
              <div className="text-leaf">{组}</div>
              {(组 === '每日记忆整理' || 组 === '署理') && <p className="my-2 text-[13px] leading-6 text-mute">
                署理和每日学习都开启时，记忆整理与联想词整理才会自动调度，不依赖普通意向唤醒。
                默认整点只影响未自行改期的事务。可在<a href="#intentions">想法与关注</a>分别改期、暂停或结束，
                在<a href="#corpus">知识库</a>查看整理进度。是否写入由竹鸟决定。
              </p>}
              {组 === '表情包' && <p className="text-[12px] text-mute">后台自动看图参数（face_look_gap_min / face_look_per_turn）已退役，不再展示；旧配置里的值仍可读取，不会自动删除或迁移。</p>}
              {keys.map((k) => (k === 'free_activity_windows'
                ? <DailyWindowsSetting key={k} v={配置[k]} serverVersion={serverVersion} 改过={改了.includes(k)} onSave={(v) => onSave(k, v)} />
                : <Row key={k} k={k} v={配置[k]} serverVersion={serverVersion} 改过={改了.includes(k)} onSave={(v) => onSave(k, v)} />
              ))}
            </div>
          );
        })}
      </div>
    </>
  );
}

/** 每日自由活动时段：多段可增删，整张表一次保存。
 *
 * 草稿用 JSON 字符串：服务端每次给一个新数组，字符串不变就不会被当成「改过」，
 * 保存时再解析回数组；空表存成 []（= 不安排固定时段），绝不回退默认。
 */
function DailyWindowsSetting({ v, serverVersion, 改过, onSave }: {
  v: unknown; serverVersion: unknown; 改过: boolean; onSave: (v: unknown) => Promise<boolean>;
}) {
  const draft = useSettingsDraft(windowsJson(v), serverVersion);
  const rows = windowsFromJson(draft.value);
  const problem = windowsProblem(rows);
  const 整表 = (next: { start: string; end: string }[]) => draft.change(windowsJson(serializeWindows(next)));
  const 改一行 = (index: number, next: { start: string; end: string }) =>
    整表(rows.map((row, i) => (i === index ? next : row)));
  const 跨夜 = rows.some((row) => row.start > row.end);
  return (
    <div className="border-b border-line py-2 last:border-0">
      <div className="flex flex-wrap items-center gap-2">
        <span className="w-full shrink-0 truncate sm:w-64" title={`free_activity_windows — ${说明.free_activity_windows}`}>
          <span className="font-mono text-mute">free_activity_windows{改过 ? ' *' : ''}</span>
          <span className="block truncate text-[11px] text-leaf/80">{说明.free_activity_windows}</span>
        </span>
        <Btn disabled={draft.saving} onClick={() => 整表([...rows, { start: '09:00', end: '10:00' }])}>添加时段</Btn>
        <span className="w-24 shrink-0 text-right text-[11px] text-mute">时段</span>
      </div>
      {rows.length === 0 ? <p className="mt-1 text-[11px] text-mute">未安排固定时段，仍可临时授权。</p> : null}
      {rows.map((row, index) => (
        <div key={index} className="mt-1 flex flex-wrap items-center gap-2">
          <input
            required type="time" step={60}
            aria-label={`第 ${index + 1} 段开始时间`} title={`第 ${index + 1} 段开始时间（HH:MM）`}
            value={row.start}
            onChange={(e) => 改一行(index, { ...row, start: e.target.value })}
            className="min-w-24 border border-line bg-ink-3 px-2 py-0.5 font-mono outline-none focus:border-leaf"
          />
          <span className="text-mute">到</span>
          <input
            required type="time" step={60}
            aria-label={`第 ${index + 1} 段结束时间`} title={`第 ${index + 1} 段结束时间（HH:MM；早于开始=跨夜）`}
            value={row.end}
            onChange={(e) => 改一行(index, { ...row, end: e.target.value })}
            className="min-w-24 border border-line bg-ink-3 px-2 py-0.5 font-mono outline-none focus:border-leaf"
          />
          <button
            type="button" aria-label={`删除第 ${index + 1} 段`} title={`删除第 ${index + 1} 段`}
            disabled={draft.saving}
            onClick={() => 整表(rows.filter((_, i) => i !== index))}
            className="border border-line px-2 py-0.5 text-mute"
          >
            删除第 {index + 1} 段
          </button>
        </div>
      ))}
      {跨夜 ? <p className="mt-1 text-[11px] text-leaf/80">有段结束时间早于开始时间，按跨夜算（例如 22:00-01:00 到次日 01:00）。</p> : null}
      <p className="mt-1 text-[11px] text-leaf/80">多段各自生效；重叠或相接的段会并成一段（取较晚结束），不会重复开一次活动。</p>
      {problem ? <p className="text-bad">{problem}</p> : null}
      {draft.dirty ? (
        <div className="mt-1 flex flex-wrap items-center gap-2">
          <Btn
            kind="primary" disabled={draft.saving || Boolean(problem)}
            onClick={() => draft.save(async (value) => onSave(serializeWindows(windowsFromJson(value))))}
          >
            {draft.saving ? '保存中…' : '存整张表'}
          </Btn>
          <Btn disabled={draft.saving} onClick={draft.reset}>撤回改动</Btn>
        </div>
      ) : null}
      {draft.error ? <span className="text-bad">{draft.error}</span> : null}
      {draft.conflict ? <span className="text-warn">服务端已更新，草稿保留</span> : null}
    </div>
  );
}

/** 设置页专用读取代次：PUT 开始即废弃旧 GET，写入期间不发布快照。 */
function useSettingsLoad() {
  const [data, setData] = useState<设置 | null>(null);
  const [err, setErr] = useState('');
  const [loading, setLoading] = useState(true);
  const [tick, setTick] = useState(0);
  const requests = useRef({ generation: 0, writes: 0 });
  const reload = () => {
    requests.current.generation++;
    setTick((t) => t + 1);
  };
  useEffect(() => {
    if (requests.current.writes) return;
    const generation = ++requests.current.generation;
    let alive = true;
    api.get<设置>('/settings').then((got) => {
      if (alive && generation === requests.current.generation) {
        setData(got);
        setErr('');
      }
    }).catch((e) => {
      if (alive && generation === requests.current.generation) setErr(errText(e));
    }).finally(() => {
      if (alive && generation === requests.current.generation) setLoading(false);
    });
    return () => { alive = false; };
  }, [tick]);
  return {
    data, err, loading, reload,
    beginSave: () => {
      requests.current.writes++;
      requests.current.generation++;
    },
    endSave: () => {
      requests.current.writes--;
      if (!requests.current.writes) reload();
    },
  };
}

/** 本页草稿：服务端快照独立同步；请求只确认提交时的编辑版本。 */
function useSettingsDraft<T>(server: T, serverVersion: unknown) {
  const [value, setValue] = useState(server);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [conflict, setConflict] = useState(false);
  const current = useRef({ value: server, dirty: false, saving: false, revision: 0 });
  const snapshot = useRef(server);
  const acceptedVersion = useRef(serverVersion);
  useEffect(() => {
    acceptedVersion.current = serverVersion;
    if (current.current.dirty || current.current.saving) {
      if (!Object.is(server, snapshot.current)) setConflict(!Object.is(server, current.current.value));
    } else {
      current.current.value = server;
      setValue(server);
      setConflict(false);
    }
    snapshot.current = server;
    // Accepted GET identity also covers normalization back to an earlier value.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [serverVersion]);
  const change = (next: T) => {
    current.current.value = next;
    current.current.dirty = current.current.saving || !Object.is(next, snapshot.current);
    current.current.revision++;
    setValue(next);
    setDirty(current.current.dirty);
    if (Object.is(next, snapshot.current)) setConflict(false);
  };
  const reset = () => {
    if (current.current.saving) return;
    current.current.revision++;
    current.current.dirty = false;
    current.current.value = snapshot.current;
    setValue(snapshot.current);
    setDirty(false);
    setError('');
    setConflict(false);
  };
  const save = async (submit: (value: T) => Promise<boolean>) => {
    if (current.current.saving) return;
    const revision = current.current.revision;
    const submitted = current.current.value;
    const version = acceptedVersion.current;
    current.current.saving = true;
    setSaving(true);
    setError('');
    try {
      if (!await submit(submitted)) {
        setError('保存失败，草稿已保留，请重试');
        return;
      }
      // PUT does not return the canonical value. Until GET arrives, the
      // acknowledged submission is the rollback baseline, not the old snapshot.
      if (acceptedVersion.current === version) snapshot.current = submitted;
      if (current.current.revision === revision) {
        current.current.dirty = false;
        current.current.value = snapshot.current;
        setValue(snapshot.current);
        setDirty(false);
        setConflict(false);
      }
    } catch (e) {
      setError(errText(e));
    } finally {
      current.current.saving = false;
      setSaving(false);
    }
  };
  return { value, dirty, saving, error, conflict, change, reset, save };
}


const PERSONA_FIELDS = ['personality', 'behavior_style', 'reply_style', 'fallback', '规矩', '自言'] as const;
type PersonaField = typeof PERSONA_FIELDS[number];
type PersonaValues = Record<PersonaField, string>;
const PERSONA_LABELS: Record<PersonaField, string> = {
  personality: '人格', behavior_style: '行为风格', reply_style: '回复风格', fallback: '备用风格', 规矩: '规矩', 自言: '自言',
};
type PersonaDraftField = { snapshot: string; value: string; dirty: boolean; conflict: boolean; revision: number };

/** Independent leaves; revision is local edit identity, not a server CAS token. */
function usePersonaDraft(server: PersonaValues, serverVersion: unknown) {
  const fields = useRef(Object.fromEntries(PERSONA_FIELDS.map((key) => [key, {
    snapshot: server[key], value: server[key], dirty: false, conflict: false, revision: 0,
  }])) as Record<PersonaField, PersonaDraftField>);
  const pending = useRef(false);
  const [, redraw] = useState(0);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const refresh = () => redraw((n) => n + 1);
  useEffect(() => {
    for (const key of PERSONA_FIELDS) {
      const field = fields.current[key];
      const incoming = server[key];
      if (!field.dirty) {
        field.value = incoming;
        field.conflict = false;
      } else if (incoming !== field.snapshot) {
        field.conflict = incoming !== field.value;
      }
      field.snapshot = incoming;
    }
    refresh();
    // The accepted GET identity matters even when its values equal an earlier GET
    // (e.g. backend normalization back to the old value after a successful PUT).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [serverVersion]);
  const change = (key: PersonaField, value: string) => {
    const field = fields.current[key];
    field.revision++;
    field.value = value;
    field.dirty = pending.current || value !== field.snapshot;
    if (!field.dirty || value === field.snapshot) field.conflict = false;
    refresh();
  };
  const reset = () => {
    if (pending.current) return;
    for (const field of Object.values(fields.current)) {
      field.revision++;
      field.value = field.snapshot;
      field.dirty = false;
      field.conflict = false;
    }
    setError('');
    refresh();
  };
  const save = async (submit: (body: 设置) => Promise<boolean>) => {
    if (pending.current) return;
    const frozen = PERSONA_FIELDS.filter((key) => fields.current[key].dirty)
      .map((key) => ({ key, value: fields.current[key].value, revision: fields.current[key].revision }));
    if (!frozen.length) return;
    const body: 设置 = {};
    for (const { key, value } of frozen) {
      if (key === '规矩' || key === '自言') body[key] = value;
      else (body.人格四字段 ||= {})[key] = value;
    }
    pending.current = true;
    setSaving(true);
    setError('');
    try {
      if (!await submit(body)) {
        setError('保存失败，草稿已保留，请重试');
        return;
      }
      for (const { key, value, revision } of frozen) {
        const field = fields.current[key];
        // PUT has no canonical values; use the acknowledged value until fresh GET.
        field.snapshot = value;
        field.conflict = false;
        if (field.revision === revision) field.dirty = false;
      }
    } catch (e) {
      setError(errText(e));
    } finally {
      pending.current = false;
      setSaving(false);
      refresh();
    }
  };
  const value = Object.fromEntries(PERSONA_FIELDS.map((key) => [key, fields.current[key].value])) as PersonaValues;
  const conflicts = PERSONA_FIELDS.filter((key) => fields.current[key].conflict).map((key) => PERSONA_LABELS[key]);
  return { value, dirty: PERSONA_FIELDS.some((key) => fields.current[key].dirty), saving, error,
    conflict: conflicts.length > 0, conflicts, change, reset, save };
}
