/** 两项内置整理分别记录材料覆盖；手动整理不推进自动进度。 */
import { api } from '../lib/api';
import { Btn, Card, Err, Loading, useLoad } from './ui';

export const STUDY_CATEGORIES = ['档案', '记住', '事件', '知识', '说法'] as const;

const routineNames = { memory: '记忆整理', associations: '联想词整理' };
const states: Record<string, string> = { active: '进行中', paused: '已暂停', closed: '已结束' };
const results: Record<string, string> = {
  completed: '材料已覆盖', partial: '部分覆盖', skipped: '暂不整理', failed: '失败',
  unknown: '结果未知，待核实', running: '整理进行中', invalidated: '已失效',
};
type Routine = {
  id: string; routine: keyof typeof routineNames; title: string; state: string;
  next_due_ms: number | null; last_success_ms: number | null;
  last?: { status: string; ts_ms: number; remaining?: number; changes?: number; shared?: boolean };
};

type DailyStudyStatus = {
  ok: true;
  scope: 'daily_memory';
  hour: number | null;
  worker_enabled: boolean | null;
  learn_enabled: boolean | null;
  routine_blocked?: boolean;
  routines?: Routine[];
  first_day: string | null;
  attempt_day: string | null;
  coverage_start_ms: number | null;
  last_success_ms: number | null;
};

export function statusTime(value: unknown): string {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 && value <= 8640000000000000
    ? new Date(value).toLocaleString() : '未记录';
}

function nonnegativeInteger(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
}

export function studyCounts(value: unknown, fileOperations: unknown): string | null {
  if (!value || typeof value !== 'object') return null;
  const counts = value as Record<string, unknown>;
  const keys = STUDY_CATEGORIES;
  if (!keys.every((key) => key === '知识' ? counts[key] === null || nonnegativeInteger(counts[key]) : nonnegativeInteger(counts[key]))) return null;
  const labels = keys.map((key) => key === '知识' && counts[key] === null ? '知识新增未单独计数' : `${key} ${counts[key]}`);
  if (nonnegativeInteger(fileOperations)) labels.push(`文件写入成功 ${fileOperations} 次（不等于新增知识数）`);
  return labels.join(' · ');
}

function showDay(value: unknown) {
  return typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value) ? value : '未记录';
}

function RoutineLine({ row, enabled }: { row: Routine; enabled: boolean }) {
  const { last } = row;
  const scheduled = enabled && row.state === 'active';
  return <li className="space-y-1 border-t border-line py-2 wrap-anywhere">
    <div className="flex flex-wrap items-baseline justify-between gap-1">
      <a href={'#intentions?id=' + encodeURIComponent(row.id)}>
        {routineNames[row.routine]}{row.title && row.title !== routineNames[row.routine] && ' · ' + row.title} →
      </a>
      <span>{states[row.state] ?? '状态未知'}</span>
    </div>
    <p>{scheduled ? '下次计划' : '原定时间'}：{row.next_due_ms == null ? '未安排' : statusTime(row.next_due_ms)}</p>
    <p className="text-mute">最近覆盖截止：{statusTime(row.last_success_ms)}</p>
    {last ? <p className={last.status === 'failed' || last.status === 'unknown' ? 'text-warn' : ''}>
      最近记录：{statusTime(last.ts_ms)} · {results[last.status] ?? '结果未知'}
      {nonnegativeInteger(last.remaining) && ` · 剩余 ${last.remaining}`}
      {nonnegativeInteger(last.changes) && ` · 变更 ${last.changes}`}
      {last.shared && ' · 共享批次'}
    </p> : <p className="text-mute">暂无记录</p>}
  </li>;
}

export default function StudyStatusCard({ refreshKey = 0, onReload, action }: {
  refreshKey?: number;
  onReload?: () => void;
  action?: React.ReactNode;
}) {
  const status = useLoad(() => api.get<DailyStudyStatus | null>('/study/status'), [refreshKey]);
  const d = status.data;
  const switchesOn = d?.worker_enabled === true && d.learn_enabled === true;
  const disabled = [d?.worker_enabled === false && '署理已关闭', d?.learn_enabled === false && '每日学习已关闭'].filter(Boolean);
  const enabled = disabled.length ? '已关闭' : switchesOn ? '已开启' : '未知';
  const blocked = d?.routine_blocked && <p className="text-warn">自主活动静止或结果待核实，暂不调度。</p>;
  const hour = d?.hour;
  const localHour = typeof hour === 'number' && Number.isInteger(hour) && hour >= 0 && hour < 24
    ? `本地 ${String(hour).padStart(2, '0')}:00` : '时点未知';
  const routines = d?.routines;
  return <Card title={routines ? '内置整理事务' : '每日记忆整理'} extra={<>
    {action}<Btn onClick={() => { status.reload(); onReload?.(); }}>刷新状态</Btn>
  </>}>
    {status.loading ? <Loading what="读取每日整理状态" /> : status.err ? <Err msg={status.err} /> :
      d?.ok !== true || d.scope !== 'daily_memory' ? <Err msg="未收到可识别的每日整理状态。" /> :
      routines ? <div className="space-y-2 text-[13px]">
        <p>调度开关：{disabled.length ? disabled.join('、') : enabled} · 默认整点：{localHour}</p>
        {blocked}
        {routines.length ? <ul>{routines.map(row => <RoutineLine key={row.id} row={row}
          enabled={switchesOn && !d.routine_blocked} />)}</ul> : <p>暂无内置整理事务记录。</p>}
        <p className="text-mute">点击名称可分别改期或暂停。默认整点只影响未自行改期的事务。</p>
        <p className="text-mute">材料覆盖不代表有写入，是否整理、写什么由竹鸟决定。手动整理不推进自动截止点。</p>
      </div> :
      <div className="space-y-1 text-[13px]">
        <p>整理范围：{STUDY_CATEGORIES.join(' / ')}</p>
        <p>自动整理：{enabled} · {localHour}</p>
        {blocked}
        <p>首次记录日期：{showDay(d.first_day)}</p>
        <p>最近自动尝试的计划日：{showDay(d.attempt_day)}</p>
        <p>首次覆盖起点：{statusTime(d.coverage_start_ms)}</p>
        <p>最近成功的覆盖截止：{statusTime(d.last_success_ms)}</p>
        <p className="text-[12px] text-mute">截止点不是逐条处理统计。手动整理不推进自动截止点。</p>
      </div>}
  </Card>;
}
