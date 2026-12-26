/** 总览：她此刻什么样，一眼看完。 */
import { api, errText } from '../lib/api';
import { Btn, Card, Err, Loading, Tag, useLoad, useToast } from '../components/ui';
import { arr, bytes, cut, num, ts } from '../lib/format';
import FreeActivityTimeline from '../components/FreeActivityTimeline';
import InitialSetup from '../components/InitialSetup';
import { studyCounts } from '../components/StudyStatusCard';
import Focus from './Focus';

const facts = (entries: Record<string, unknown>) => Object.entries(entries)
  .filter(([, value]) => value != null).map(([name, value]) => name + ' ' + value).join(' · ');

const vectorKinds = [['memory', '普通记忆'], ['person', '人物片段'], ['knowledge', '知识片段']] as const;
const vectorStates = {
  enabled: ['已启用', 'ok'], disabled: ['已停用', undefined],
  restricted: ['受限', 'warn'], error: ['读取失败', 'bad'],
} as const;
type VectorCoverage = {
  state: keyof typeof vectorStates;
  total: number; indexed: number; pending: number; excluded: number; blocked: number;
};
type VectorStatus = {
  开了?: boolean; 模型?: string; 记忆总数?: number; 已嵌?: number; 待嵌?: number;
  short_days?: number;
  coverage?: Partial<Record<typeof vectorKinds[number][0], VectorCoverage>>;
};

const isCount = (n: unknown): n is number => typeof n === 'number' && Number.isSafeInteger(n) && n >= 0;

function VectorSummary({ data }: { data: VectorStatus }) {
  const model = typeof data.模型 === 'string' ? data.模型 : undefined;
  const all = isCount(data.记忆总数) ? data.记忆总数 : undefined;
  if (data.coverage === undefined && data.short_days === undefined) {
    const legacy = facts({
      向量: typeof data.开了 === 'boolean' ? data.开了 ? '已启用' : '已停用' : undefined,
      向量模型: model, 记忆总数: all,
      已嵌: isCount(data.已嵌) ? data.已嵌 : undefined,
      待嵌: isCount(data.待嵌) ? data.待嵌 : undefined,
    });
    return <p className="focus-meta break-all">{legacy ? '旧版统计 · ' + legacy : '向量状态不可用。'}</p>;
  }
  return <>
    <p className="break-all">向量模型 {model || '未知'}</p>
    <p className="focus-meta">记忆总数 {all ?? '未知'} · 长期不限 · 短期{isCount(data.short_days) ? `近 ${data.short_days} 天` : '范围未知'}</p>
    <ul className="obs-rows" aria-label="向量覆盖">
      {vectorKinds.map(([key, name]) => {
        const item = data.coverage?.[key];
        if (!item || !Object.hasOwn(vectorStates, item.state)) {
          return <li key={key}>{name} <span className="focus-meta">数据不可用</span></li>;
        }
        const { state, total, indexed, pending, excluded, blocked } = item;
        const [label, tone] = vectorStates[state];
        return <li key={key}>
          <div className="flex flex-wrap items-center gap-2">{name}<Tag tone={tone}>{label}</Tag></div>
          {state !== 'error' && <p className="focus-meta">
            {[total, indexed, pending, excluded, blocked].every(isCount) ? facts({
              范围内: total, 当前模型有效: indexed,
              [state === 'disabled' ? '重开后待补' : '待补']: pending,
              范围外: excluded || undefined, 未授权: blocked || undefined,
            }) : '数据不可用'}
          </p>}
        </li>;
      })}
    </ul>
  </>;
}

const eventStatus = { pending: '待看', claimed: '已领取', seen: '已见', unknown: '是否已见未知' };
const decision = { none: '暂不行动', continue: '继续', reschedule: '改期', close: '结束' };
const receipt = { confirmed: '发送已确认', partial: '部分发送', unknown: '发送未确认', not_sent: '未发送' };

type Continuity = {
  wake_enabled: boolean; total: number;
  items: {
    id: string; revision: number; title: string; state: 'active' | 'paused';
    report: 'each' | 'changes' | null; has_destination: boolean; has_conditions: boolean;
    next_due_ms: number | null; unbound: boolean; observation_paused: boolean; awaiting_first: boolean;
    running: boolean; last_success_ms: number | null;
    failed: boolean; previous_failure: boolean; failure_ms: number | null; error_code: string | null;
    last_event: {
      revision: number; due_ms: number; status: keyof typeof eventStatus; disposition: keyof typeof decision | '';
      receipt: keyof typeof receipt | null; receipt_ms: number | null;
    } | null;
  }[];
  usage: {
    ts_ms: number; requests: number | null; failed: number | null;
    input: number | null; cached: number | null; output: number | null;
  } | null;
};

function ContinuitySummary({ data }: { data: Continuity }) {
  const u = data.usage;
  return <>
    <div className="focus-row focus-meta">
      {!data.wake_enabled && <Tag tone="warn">意向唤醒已关闭</Tag>}
      {data.total ? `共 ${data.total} 条 · 故障优先，展示 ${data.items.length} 条` : '暂无约定或长期观察。'}
    </div>
    <ul className="obs-rows max-h-80 overflow-auto pr-2" tabIndex={0} aria-label="约定与观察状态">
      {data.items.map(item => {
        const event = item.last_event;
        return <li key={item.id}>
          <div className="flex flex-wrap items-center gap-2">
            <a className="break-all" href={'#intentions?id=' + encodeURIComponent(item.id)}>
              {item.title || '未命名 · ' + item.id.slice(0, 8)}
            </a>
            <Tag>{item.report ? item.report === 'each' ? '约定 · 每次检查' : '约定 · 有变化时' : '普通观察'}</Tag>
            {item.state === 'paused' && <Tag>意向已暂停</Tag>}
            {item.observation_paused && <Tag>观察已暂停</Tag>}
            {item.unbound && <Tag tone="warn">事件未绑定观察</Tag>}
            {item.report && !item.has_conditions && <Tag>未设条件</Tag>}
            {item.report && !item.has_destination && <Tag>未约定目的地</Tag>}
            {item.awaiting_first && <Tag>待首检</Tag>}
            {item.running && <Tag tone="leaf">检查中</Tag>}
          </div>
          {item.failed && <p className="text-bad">
            {item.previous_failure ? '上版观察失败' : '观察失败'}
            {item.error_code && ' · ' + item.error_code}{item.failure_ms != null && ' · ' + ts(item.failure_ms)}
          </p>}
          {(item.last_success_ms != null || item.next_due_ms != null) && <div className="focus-row focus-meta">
            {item.last_success_ms != null && <span>最近成功 {ts(item.last_success_ms)}</span>}
            {item.next_due_ms != null && <span>{data.wake_enabled ? '下次时间' : '原定时间'} {ts(item.next_due_ms)}</span>}
          </div>}
          {event && <p className="focus-meta">
            最近事件 {ts(event.due_ms)}{event.revision !== item.revision && '（旧版）'} · {eventStatus[event.status]}
            {event.disposition && ' · ' + decision[event.disposition]} · {' '}
            <span className={event.receipt && event.receipt !== 'confirmed' ? 'text-warn' : ''}>
              {event.receipt ? receipt[event.receipt] : '无发送回执'}
              {event.receipt_ms != null && ' ' + ts(event.receipt_ms)}
            </span>
          </p>}
        </li>;
      })}
    </ul>
    <p className="focus-meta mt-2">{u ? <>
      最近意向批次 {ts(u.ts_ms)} · 整次运行共享，并非单件用量<br />
      请求 {u.requests ?? '未知'} · 失败 {u.failed ?? '未知'} · 输入 {u.input ?? '未知'} · 缓存命中 {u.cached ?? '未知'} · 输出 {u.output ?? '未知'} token
    </> : '近五天没有可核对的意向批次，用量未知。'}</p>
  </>;
}

export default function Overview() {
  const toast = useToast();
  const { data, err, loading, reload } = useLoad(() => api.get<Record<string, any>>('/overview'), []);
  const quality = useLoad(() => api.get<Record<string, any>>('/memory/quality'), []);
  const vec = useLoad(() => api.get<VectorStatus>('/embedding/status'), []);
  const continuity = useLoad(() => api.get<Continuity>('/intentions/continuity'), []);

  const refresh = () => { reload(); quality.reload(); vec.reload(); continuity.reload(); };
  const d = data || {};
  const 部件 = arr<Record<string, any>>(d['部件']);
  const 今天 = (d['今天'] || {}) as Record<string, any>;
  const 账 = (d['账'] || {}) as Record<string, any>;
  const 模型 = (d['模型'] || {}) as Record<string, any>;
  const 活 = (d['手里的活'] || {}) as Record<string, any>;
  const 署理 = (d['她']?.['署理'] || {}) as Record<string, any>;
  const 最近 = arr<Record<string, any>>(d['最近']);
  const 今日细项 = facts({ 表情: 今天.faces, 工具: 今天.tools, 学到: 今天.learnings, token: 今天.tokens });
  const 任务统计 = facts({ 全部任务: 活['总数'], 已完成: 活['各状态']?.['干完了'], 完成率: 活['完成率'] });

  const 快速 = async (路径: string, body?: unknown, 名字 = '') => {
    try {
      const got = await api.post<Record<string, any>>(路径, body);
      if (路径 === '/study/now') {
        const counts = studyCounts(got?.['分类新增'], got?.['文件写入成功']);
        if (got?.ok === true && counts) toast(`${名字}：${counts}`, 'ok');
        else toast(`${名字}：${String(got?.['为什么'] || '没有可确认的整理结果')}${counts ? `（已写入：${counts}）` : ''}`, 'bad');
      } else toast(`${名字}：${cut(JSON.stringify(got), 160)}`, 'ok');
      refresh();
    } catch (e) {
      toast(errText(e), 'bad');
    }
  };

  return (
    <div className="focus-page">
      <div className="focus-layout">
        <div>
          <Focus onRefresh={refresh} />
          <Card title="约定与观察" extra={<>
            <a href="#intentions">想法与关注 →</a>
            <Btn onClick={continuity.reload}>刷新看板</Btn>
          </>}>
            {continuity.err ? <Err msg={continuity.err} /> : continuity.loading ? <Loading what="读约定和观察" /> :
              continuity.data ? <ContinuitySummary data={continuity.data} /> : <p>未返回看板数据。</p>}
          </Card>
        </div>
        <aside className="focus-today">
          <Card title="今天" extra={<a href="#tasks">任务现场 →</a>}>
            {loading ? <Loading what="读近况" /> : err ? <Err msg={err} /> : <>
              <p>{今天.msgs_in != null && 今天.replies != null
                ? `收到 ${今天.msgs_in} 条消息，回应 ${今天.replies} 句。`
                : facts({ 收到消息: 今天.msgs_in, 回应: 今天.replies }) || '暂无今日消息统计。'}</p>
              {今日细项 && <p className="focus-meta">{今日细项}</p>}
              {活['手头'] != null && <p className="mt-3">手头还有 <a href="#tasks">{活['手头']} 个任务</a>。</p>}
              {任务统计 && <p className="focus-meta">{任务统计}</p>}
            </>}
          </Card>
          <div className="overview-initial-setup">
            <InitialSetup />
            <FreeActivityTimeline />
          </div>
        </aside>
      </div>
      {!loading && !err && <div className="focus-layout">
        <div>
          <Card title="最近说的话" extra={<a href="#turns">翻阅对话流 →</a>}>
            <div className="focus-talk max-h-80 overflow-auto pr-2" tabIndex={0} role="region" aria-label="最近说的话列表，可上下滚动查看">
              {最近.length ? 最近.map((m, i) => (
                <div key={i}>
                  <div className="focus-row focus-meta">
                    <span>{ts(m.ts_ms)}</span>
                    <span>{String(m.where_key ?? '—')}</span>
                    <span className={m.is_bot ? 'text-leaf' : 'text-body'}>
                      {m.is_bot ? '她' : String(m.who_name || '?')}{m.is_master ? '（主人）' : ''}
                    </span>
                  </div>
                  <p>{cut(m.text, 90)}</p>
                </div>
              )) : <p className="text-mute">{Array.isArray(d['最近']) ? '还没有消息。' : '未返回近期消息。'}</p>}
            </div>
          </Card>
          <Card
            title="运行观察"
            extra={
              <>
                <Btn onClick={reload}>刷新</Btn>
                <Btn kind="primary" onClick={() => 快速('/tick', { 重活: true }, '署理走了一圈')}>
                  让署理现在走一圈
                </Btn>
                <Btn onClick={() => 快速('/study/now', {}, '手动整理')}>手动整理记忆</Btn>
              </>
            }
          >
            <div className="observation-list">
              {部件.map((c) => (
                <div key={String(c['部件'])} className="observation-item">
                  <div className="flex items-center justify-between">
                    <b className="font-normal text-body">{String(c['名字'] || c['部件'])}</b>
                    {c['在跑'] != null && <Tag tone={c['在跑'] ? 'ok' : 'bad'}>{c['在跑'] ? '在跑' : '停着'}</Tag>}
                  </div>
                  <div className="focus-meta">{cut(c['说明'], 34)}</div>
                </div>
              ))}
            </div>
            <hr className="bamboo my-4" />
            <div className="flex flex-wrap items-center gap-4 text-mute">
              <span>{facts({
                署理: 署理['署理开着'] == null ? undefined : 署理['署理开着'] ? '开启' : '关闭',
                间隔: 署理['扫一圈间隔秒'] != null ? 署理['扫一圈间隔秒'] + ' 秒' : undefined,
                上一轮: 署理['上次扫'],
              })}</span>
            </div>
          </Card>
        </div>
        <aside>
          {d['账'] && <Card title="记下的事">
            <p><a href="#people">人物档案</a> {账['人物']} 位 · 有名字 {账['有名字的人物']} 位</p>
            <p><a href="#diary">日记</a> {账['日记']} 篇 · <a href="#corpus">语料</a> {账['语料']} · <a href="#faces">表情</a> {账['表情包']}</p>
          </Card>}
          <Card title="记忆质量" extra={!quality.err && quality.data?.['分'] != null &&
            <Tag tone={num(quality.data['分']) >= 80 ? 'ok' : 'warn'}>{num(quality.data['分'])} 分</Tag>}>
            {quality.err ? <Err msg={quality.err} /> : quality.loading ? (
              <Loading what="算分" />
            ) : (
              <div className="flex flex-col gap-1 text-mute">
                {quality.data?.['分'] == null ? <span>暂无记忆质量统计。</span> : <>
                  <span>占位名（还没问到真名）{quality.data['没名字的档案']} 个</span>
                  <span>短期记忆 {quality.data['短期']} 条 · 过期 {quality.data['过期短期']}</span>
                  <span>长期记忆 {quality.data['长期']} 条 · 一个月没露面 {quality.data['一个月没露面的']} 人</span>
                </>}
                <div className="mt-2 flex flex-wrap gap-2">
                  <Btn onClick={() => 快速('/memory/tidy', { 真的删: false }, '看看能收拾什么')}>看看能收拾什么</Btn>
                  <Btn
                    kind="danger"
                    onClick={() => {
                      if (confirm(`真的收拾？会删过期的短期记忆、清占位名，还会删掉档案里的假人、清掉脏名字。`)) {
                        快速('/memory/tidy', { 真的删: true }, '收拾完了');
                      }
                    }}
                  >
                    真收拾
                  </Btn>
                </div>
              </div>
            )}
          </Card>

          <Card title="服务状态" extra={<><a href="#power">开关</a><a href="#logs">完整日志</a></>}>
            <p>服务：{d['她']?.['在跑'] == null ? '未知' : d['她']['在跑'] ? '在跑' : '没跑'}</p>
            <p>模型探测：{模型.ok == null ? '未知' : 模型.ok ? '上次通过' + (模型.ms != null ? ' ' + 模型.ms + ' ms' : '') : '上次未通过'}</p>
            <p className="focus-meta">{String(模型.model || '')}</p>
            {d['库'] && <p>库 {bytes(d['库'].size)} · schema v{d['库'].schema_version}</p>}
            {d['工具箱']?.['工具数'] != null && <p>工具 {d['工具箱']['工具数']}</p>}
            <hr className="bamboo my-3" />
            {vec.err ? <Err msg="向量状态读取失败。" /> : vec.loading ? <Loading what="读向量状态" /> :
              vec.data ? <VectorSummary data={vec.data} /> : <p className="focus-meta">向量状态不可用。</p>}
          </Card>
        </aside>
      </div>}
    </div>
  );
}
