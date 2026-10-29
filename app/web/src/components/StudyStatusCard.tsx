/** 整理状态：只读。旧全局标记、预留协调器快照与分页消化三种口径分开说，互不冒充成功。 */
import { api } from '../lib/api';
import { Btn, Card, Err, Loading, useLoad } from './ui';

type PersistentStudyStatus = {
  ok: boolean;
  scope: 'persistent';
  mode: 'persistent';
  status?: 'snapshot' | 'busy';
  store_rev?: number;
  retained_attempts?: number;
  phase_counts?: Record<string, number>;
  terminal_outcome_counts?: Record<string, number>;
  learn_enabled: boolean | null;
  planned_hours: number[] | null;
  planned_hour: number | null;
  last_auto_attempt_ms: number | null;
  message_cursor_ms: number | null;
};

type GlobalStudyStatus = {
  ok: true;
  scope: 'global';
  paged_available?: boolean;
  paged_enabled?: boolean;
  learn_enabled: boolean | null;
  planned_hours: number[] | null;
  planned_hour: number | null;
  last_auto_attempt_ms: number | null;
  message_cursor_ms: number | null;
};

type PagedStudyStatus = {
  ok: true;
  scope: 'paged';
  enabled: boolean;
  last_attempt_ms: number | null;
  last_success_ms: number | null;
  backlog_messages: number | null;
  backlog_chats: number | null;
  failed_chats: number | null;
  unknown_chats: number | null;
  last_failure_stage: string | null;
};

export type StudyStatus = GlobalStudyStatus | PersistentStudyStatus | PagedStudyStatus;

export function statusTime(value: unknown): string {
  if (typeof value !== 'number' || !Number.isSafeInteger(value) || value <= 0 || value > 8640000000000000) return '未知（无有效标记）';
  return new Date(value).toLocaleString();
}

/** 每日自动消化小时：null/坏数组=未知，[]=明确未安排，否则按整点列表显示。 */
function plannedHoursText(value: unknown): string {
  if (!Array.isArray(value)) return '未知';
  if (!value.length) return '明确未安排（不会自动消化）';
  if (!value.every((h) => typeof h === 'number' && Number.isInteger(h) && h >= 0 && h <= 23)) return '未知';
  return `每天 ${[...(value as number[])].sort((a, b) => a - b).map((h) => `${String(h).padStart(2, '0')}:00`).join('、')}`;
}

/** 只读计数：缺项、坏值一律未知，不拿 0 冒充。 */
function countText(value: unknown): string {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? String(value) : '未知';
}

function failureStageText(value: unknown): string {
  return typeof value === 'string' && value.trim() ? value : '无记录或未知（不表示没有失败）';
}

/** 兼容既有 global/persistent 响应；不合契约的响应显式失败，不静默猜。 */
function validStatus(got: StudyStatus | null): StudyStatus | null {
  if (!got) return null;
  if (got.scope === 'global' && got.ok === true) return got;
  if (got.scope === 'paged' && got.ok === true && typeof got.enabled === 'boolean') return got;
  if (got.scope === 'persistent' && got.mode === 'persistent' &&
      ((got.ok === true && got.status === 'snapshot') || (got.ok === false && got.status === 'busy'))) return got;
  throw new Error('整理状态响应无效');
}

function PagedStatus({ d }: { d: PagedStudyStatus }) {
  return (
    <div className="mt-2 flex flex-col gap-1 text-[13px]">
      <p>模式：分页消化（按会话各自游标，单轮每会话至多一页）</p>
      {d.enabled === true
        ? <p>分页机制：已启用</p>
        : <p>分页机制：未启用（enabled=false）——以下进度不能当作已恢复或已修好。</p>}
      <p>最近尝试：{statusTime(d.last_attempt_ms)}（尝试时间，不是成功时间）</p>
      <p>最近成功提交：{d.last_success_ms == null ? '未知（没有已确认成功的提交，不代表 0 次成功）' : statusTime(d.last_success_ms)}</p>
      <p>待处理积压：消息 {countText(d.backlog_messages)} 条 · 会话 {countText(d.backlog_chats)} 个</p>
      <p>失败会话 {countText(d.failed_chats)} 个：失败页不提交、不阻塞其它会话；待人工核验会话 {countText(d.unknown_chats)} 个：已停止这些会话的自动执行，须核验原批次回执，不要直接重试模型。</p>
      <p>最近失败阶段：{failureStageText(d.last_failure_stage)}</p>
      <p className="text-[12px] text-mute">缺失项显示未知，不显示 0 成功；成功时间是提交确认时间（返回后才采样，尤其待人工核验会话恢复不等于真实提交瞬间）。此处只读，不提供整理操作。</p>
    </div>
  );
}

function LegacyStatus({ d, persistent }: { d: GlobalStudyStatus | PersistentStudyStatus; persistent: boolean }) {
  if (persistent) {
    const p = d as PersistentStudyStatus;
    return (
      <div className="mt-2 flex flex-col gap-1 text-[13px]">
        <p>模式：持久协调（只读快照）</p>
        {p.status === 'busy' ? <p>协调器忙，当前状态未知；未读取旧全局标记。</p> : <>
          <p>存储版本：{p.store_rev ?? '未知'}；保留尝试数：{p.retained_attempts ?? '未知'}</p>
          <p>保留阶段计数：{JSON.stringify(p.phase_counts ?? null)}</p>
          <p>保留结算结果计数：{JSON.stringify(p.terminal_outcome_counts ?? null)}</p>
        </>}
        <p className="text-[12px] text-mute">学习开关、计划窗口、自动尝试时间及全局消息游标：未知。此处是保留记录汇总，不是成功时间、业务产物总数或全部历史。</p>
      </div>
    );
  }
  const g = d as GlobalStudyStatus;
  return (
    <div className="mt-2 flex flex-col gap-1 text-[13px]">
      {g.paged_available === true && (
        <p className="text-warn">
          {g.paged_enabled === true
            ? '新分页消化已标记启用，但状态仍走旧全局口径（响应不一致，请核对后端）。'
            : g.paged_enabled === false
              ? '新分页消化尚未激活（paged_enabled=false）：当前仍按旧全局模式运行；下面的旧标记不代表已修好，也不是成功时间。'
              : '响应标记分页消化可用，但缺少 paged_enabled，无法判断是否已激活：仍按旧全局口径显示；下面的旧标记不代表已修好，也不是成功时间。'}
        </p>
      )}
      <p>配置学习开关：{g.learn_enabled === true ? '开启' : g.learn_enabled === false ? '关闭' : '未知'}</p>
      <p>计划窗口（服务端本地时间）：{plannedHoursText(g.planned_hours)}；每个计划小时只在对应小时内做首次调度尝试，不承诺准点，仍受调度、开关及新消息等条件约束。</p>
      <p>最近自动尝试：{statusTime(g.last_auto_attempt_ms)}（非成功时间）</p>
      <p>全局消息处理位置：{statusTime(g.message_cursor_ms)}（消息游标，非完成时间，也不证明处理成功）</p>
      <p className="text-[12px] text-mute">缺失或无效标记显示未知；手动整理不会改变每日自动消化时点，也不一定更新自动尝试标记。此处不提供手动整理操作。</p>
    </div>
  );
}

/** 群事件页与主人页共用；refreshKey 变化或点刷新才重读，不做后台高频查询。 */
export default function StudyStatusCard({ refreshKey = 0, onReload }: { refreshKey?: number; onReload?: () => void }) {
  const status = useLoad(async () => validStatus(await api.get<StudyStatus | null>('/study/status')), [refreshKey]);
  const data = status.data;
  return (
    <Card title="整理状态 · 全局只读" extra={<Btn onClick={() => { status.reload(); onReload?.(); }}>刷新状态</Btn>}>
      <p className="text-[12px] text-mute">覆盖全局，不是主人专属。只读接口：不触发整理、不调模型、不做迁移；进入读一次，只在手动刷新时重读。</p>
      {status.loading ? <Loading what="读取整理状态" /> : status.err ? <Err msg={`整理状态读取失败：${status.err}（当前状态未知）`} /> : !data ? (
        <p className="text-mute">暂无整理状态，当前状态未知。</p>
      ) : data.scope === 'paged' ? <PagedStatus d={data} /> : <LegacyStatus d={data} persistent={data.scope === 'persistent'} />}
    </Card>
  );
}
