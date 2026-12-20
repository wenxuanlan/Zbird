/** 每日记忆整理的自动调度记录；手动整理和旧学习记录不计入。 */
import { api } from '../lib/api';
import { Btn, Card, Err, Loading, useLoad } from './ui';

export const STUDY_CATEGORIES = ['档案', '记住', '事件', '知识', '说法'] as const;

type DailyStudyStatus = {
  ok: true;
  scope: 'daily_memory';
  hour: number | null;
  worker_enabled: boolean | null;
  learn_enabled: boolean | null;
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

export default function StudyStatusCard({ refreshKey = 0, onReload, action }: {
  refreshKey?: number;
  onReload?: () => void;
  action?: React.ReactNode;
}) {
  const status = useLoad(() => api.get<DailyStudyStatus | null>('/study/status'), [refreshKey]);
  const d = status.data;
  const enabled = d?.worker_enabled === false || d?.learn_enabled === false ? '已关闭'
    : d?.worker_enabled === true && d?.learn_enabled === true ? '已开启' : '未知';
  const hour = d?.hour;
  return <Card title="每日记忆整理" extra={<>
    {action}<Btn onClick={() => { status.reload(); onReload?.(); }}>刷新状态</Btn>
  </>}>
    {status.loading ? <Loading what="读取每日整理状态" /> : status.err ? <Err msg={status.err} /> :
      d?.ok !== true || d.scope !== 'daily_memory' ? <Err msg="未收到可识别的每日整理状态。" /> :
      <div className="space-y-1 text-[13px]">
        <p>整理范围：{STUDY_CATEGORIES.join(' / ')}</p>
        <p>自动整理：{enabled} · {typeof hour === 'number' && Number.isInteger(hour) && hour >= 0 && hour < 24 ? `本地 ${String(hour).padStart(2, '0')}:00` : '时点未知'}</p>
        <p>首次记录日期：{showDay(d.first_day)}</p>
        <p>最近自动尝试的计划日：{showDay(d.attempt_day)}</p>
        <p>首次覆盖起点：{statusTime(d.coverage_start_ms)}</p>
        <p>最近成功的覆盖截止：{statusTime(d.last_success_ms)}</p>
        <p className="text-[12px] text-mute">截止点不是逐条处理统计。手动整理不推进自动截止点。</p>
      </div>}
  </Card>;
}
