/** 任务状态：她手上的持久任务与宿主命令的运行现场（只读，不批准、不取消、不重发）。 */
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { api, errText } from '../lib/api';
import { Btn, Card, Loading, Tag } from '../components/ui';
import { arr, cut, dur, num, ts } from '../lib/format';
import './TaskMonitor.css';

type Row = Record<string, any>;
export type Tone = 'ok' | 'bad' | 'warn' | 'plain';
export type Sel = { kind: 'task' | 'job'; id: string };

/** 轮询间隔：每轮读完再排下一轮，不在上一轮没回来时叠请求。 */
export const POLL_MS = 3000;
/** 详情只带最近这些步，页面也不假装更早的还在。 */
export const STEP_LIMIT = 100;

/** 选中项的唯一记号：种类 + 原 id（id 里允许有冒号）。 */
export function selKey(s: Sel | null): string {
  return s ? `${s.kind}:${s.id}` : '';
}

/** 持久任务的「在干」只是队列里没完成，不是真进程在跑。 */
export function taskOpen(status: unknown): boolean {
  return String(status ?? '') === '在干';
}

export function taskTone(status: unknown): Tone {
  if (taskOpen(status)) return 'warn';
  return String(status ?? '') === '干完了' ? 'ok' : 'plain';
}

/** 命令结束是否算成功：只认 exit_code = 0，别的退出码一律不绿灯。 */
export function jobOk(job: Row): boolean {
  const code = job?.['exit_code'];
  return code === 0 || code === '0';
}

export function jobTone(job: Row): Tone {
  if (job?.['running']) return 'warn';
  const s = String(job?.['status'] ?? '').toLowerCase();
  if (s === 'exitcode') return job['exit_code'] == null ? 'warn' : jobOk(job) ? 'ok' : 'bad';
  if (s === 'failed' || s === 'timeout' || s === 'cancelled') return 'bad';
  return 'plain';
}

/** 默认选没干完的 task；没有就看正在跑的 job；再退到首项（task 优先）。 */
export function defaultSel(tasks: Row[], jobs: Row[]): Sel | null {
  const open = tasks.find((t) => taskOpen(t?.['status']));
  if (open) return { kind: 'task', id: String(open['tid']) };
  const runningJob = jobs.find((j) => j?.['running']);
  if (runningJob) return { kind: 'job', id: String(runningJob['jid']) };
  if (tasks[0]) return { kind: 'task', id: String(tasks[0]['tid']) };
  if (jobs[0]) return { kind: 'job', id: String(jobs[0]['jid']) };
  return null;
}

/** 请求回来时，选中项是否还是发起这一拍的那一个（防旧响应盖新详情）。 */
export function stillWanted(requestKey: string, currentKey: string): boolean {
  return requestKey !== '' && requestKey === currentKey;
}

/** 后端详情最多带 100 步；拿任务总步数算「更早的多少步没调来」。 */
export function recentSteps(steps: Row[], total = steps.length): { shown: Row[]; hidden: number } {
  const shown = steps.slice(-STEP_LIMIT);
  return { shown, hidden: Math.max(0, total - shown.length) };
}

/** 后端太旧时 /task-monitor 会 404；要明确提示更新后端，而不是说「没有任务」。 */
export function missingEndpoint(msg: string): boolean {
  return /404|not found/i.test(msg);
}

function asText(v: unknown): string {
  if (v === null || v === undefined || v === '') return '';
  if (typeof v === 'string') return v;
  try {
    return JSON.stringify(v, null, 2);
  } catch {
    return String(v);
  }
}

function jobLabel(job: Row): string {
  if (job?.['running']) return 'running';
  const status = String(job?.['status'] ?? '');
  if (status) return status;
  return job?.['cleaned'] ? 'cleaned' : '—';
}

function StaleNote({ children }: { children: ReactNode }) {
  return <p className="task-monitor-notice" role="status">{children}</p>;
}

function TaskDetailView(props: { detail: Row | null; steps: Row[]; loading: boolean; err: string; missing: boolean }) {
  const { detail, steps, loading, err, missing } = props;
  if (!detail) {
    return (
      <Card title="任务详情">
        {loading ? <Loading what="读任务详情" /> : (
          <p className="text-mute">{missing ? '所选任务已经不在列表里了。' : err ? '这个任务的详情这次没读到。' : '从左边挑一个任务或命令。'}</p>
        )}
        {err && <StaleNote>{missingEndpoint(err) ? '后端还没有任务详情接口（404），更新后端后再试。' : `没读到详情：${err}`}</StaleNote>}
      </Card>
    );
  }
  const recent = recentSteps(steps, num(detail['steps']));
  return (
    <Card title={String(detail['goal'] || '任务详情')} extra={<Tag tone={taskTone(detail['status'])}>{String(detail['status'] ?? '—')}</Tag>}>
      {err && <StaleNote>这次没读到详情（{err}）；下面是上一次的数据，可能已过期，不是实时。</StaleNote>}
      {missing && <StaleNote>它已不在最新任务列表里；下面可能是最后一次读到的数据。</StaleNote>}
      <div className="task-monitor-facts">
        <span>tid</span><span>{String(detail['tid'] ?? '—')}</span>
        <span>步骤</span><span>{num(detail['steps'])}</span>
        <span>续</span><span>{num(detail['resumes'])} 次</span>
        <span>创建</span><span>{ts(detail['created_ms'])}</span>
        <span>更新</span><span>{ts(detail['updated_ms'])}</span>
      </div>
      {detail['next_step'] ? <p><b>下一步：</b>{String(detail['next_step'])}</p> : null}
      {detail['result'] ? <p><b>结果：</b>{String(detail['result'])}</p> : null}
      {detail['fail_reason'] ? <p className="text-bad"><b>为什么算了：</b>{String(detail['fail_reason'])}</p> : null}
      <p className="task-monitor-hint">
        「在干」是任务队列标记（未完成），不代表宿主此刻真有一个进程在跑这个任务；她可能还没被唤起。
      </p>
      <div className="task-monitor-section-title">步骤（时间顺序）</div>
      <p className="task-monitor-hint">步骤结果是服务端节选（每步最多保存 800 字符）；本页最多列最近 {STEP_LIMIT} 条。</p>
      {recent.hidden > 0 && (
        <p className="task-monitor-hint">更早的 {recent.hidden} 步没有调到本页。</p>
      )}
      {recent.shown.length === 0 ? (
        <p className="text-mute">还没有步骤记录。</p>
      ) : (
        recent.shown.map((s, i) => (
          <div className="task-monitor-step" key={`${String(s['n'] ?? '')}-${i}`}>
            <div className="flex flex-wrap items-center gap-2">
              <Tag tone={s['ok'] ? 'ok' : 'bad'}>第 {num(s['n'])} 步</Tag>
              <span className="text-mute">{String(s['tool'] ?? '—')}</span>
              <span className="text-mute">{ts(s['ts_ms'])}</span>
            </div>
            <pre className="task-monitor-output">{asText(s['result'])}</pre>
          </div>
        ))
      )}
    </Card>
  );
}

function JobDetailView({ job }: { job: Row }) {
  return (
    <Card
      title={String(job['title'] || '宿主命令')}
      extra={
        <>
          <Tag tone={jobTone(job)}>{jobLabel(job)}</Tag>
          {job['cleaned'] ? <Tag tone="plain">已清理</Tag> : job['cleanup_pending'] ? <Tag tone="warn">待清理</Tag> : null}
        </>
      }
    >
      <div className="task-monitor-facts">
        <span>jid</span><span>{String(job['jid'] ?? '—')}</span>
        <span>状态</span><span>{String(job['status'] ?? '—')}{job['running'] ? ' · running' : ''}</span>
        <span>起于</span><span>{ts(num(job['started_at']) * 1000)}</span>
        <span>止于</span><span>{ts(num(job['finished_at']) * 1000)}</span>
        <span>时长</span><span>{job['duration_s'] == null ? '—' : dur(job['duration_s'])}</span>
        <span>超时</span><span>{job['timeout_s'] == null ? '—' : dur(job['timeout_s'])}</span>
        <span>退出码</span><span>{job['exit_code'] == null ? '—' : String(job['exit_code'])}</span>
        <span>工作目录</span><span className="break-all">{String(job['cwd'] || '—')}</span>
      </div>
      {job['error'] ? (
        <>
          <div className="task-monitor-section-title">错误</div>
          <pre className="task-monitor-output is-bad">{asText(job['error'])}</pre>
        </>
      ) : null}
      <div className="task-monitor-section-title">输出尾部</div>
      <pre className="task-monitor-output">{asText(job['output_tail']) || '（没有留下输出）'}</pre>
      <p className="task-monitor-hint">
        输出只保留服务端截下的尾部（最多 64 KiB），不是完整日志；退出码 0 才算成功。
        命令记录保存在宿主内存里，服务重启后不保留。本页只读：不批准、不取消、不重发。
      </p>
    </Card>
  );
}

export default function TaskMonitor() {
  const [snap, setSnap] = useState<{ tasks: Row[]; cmd: Row | null; jobs: Row[] } | null>(null);
  const [listErr, setListErr] = useState('');
  const [lastOk, setLastOk] = useState(0);
  const [sel, setSel] = useState<Sel | null>(null);
  const [detailState, setDetailState] = useState<{ key: string; task: Row | null; steps: Row[]; err: string; loading: boolean } | null>(null);
  const [nonce, setNonce] = useState(0);

  const key = selKey(sel);
  const selRef = useRef(sel);
  selRef.current = sel;
  const keyRef = useRef(key);
  keyRef.current = key;

  // 列表轮询：读完这一拍再 setTimeout 排下一拍，避免请求重叠。
  useEffect(() => {
    let cancelled = false;
    let timer: number | undefined;
    const pull = async () => {
      if (cancelled) return;
      try {
        const d = await api.get<Row>('/task-monitor');
        if (cancelled) return;
        const tasks = arr<Row>(d['tasks']);
        const cmd = (d['commands'] || null) as Row | null;
        const jobs = arr<Row>(cmd?.['jobs']);
        setSnap({ tasks, cmd, jobs });
        setListErr('');
        setLastOk(Date.now());
        if (!selRef.current) {
          const first = defaultSel(tasks, jobs);
          if (first) setSel(first);
        }
      } catch (e) {
        if (!cancelled) setListErr(errText(e));
      } finally {
        if (!cancelled) timer = window.setTimeout(() => void pull(), POLL_MS);
      }
    };
    void pull();
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [nonce]);

  // 选中的任务换了：立刻丢掉上一个任务的步骤，免得张冠李戴。
  useEffect(() => {
    setDetailState({ key, task: null, steps: [], err: '', loading: sel?.kind === 'task' });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);

  // 选中任务的详情也每 3 秒读一次；旧选中项的响应回来时按 key 丢掉。
  useEffect(() => {
    if (!sel || sel.kind !== 'task') return;
    let cancelled = false;
    let timer: number | undefined;
    const want = sel;
    const wantKey = key;
    const pull = async () => {
      if (cancelled) return;
      try {
        const det = await api.get<Row>('/task-monitor/' + encodeURIComponent(want.id));
        if (cancelled || !stillWanted(wantKey, keyRef.current)) return;
        setDetailState({ key: wantKey, task: (det['task'] as Row) || null, steps: arr<Row>(det['steps']), err: '', loading: false });
      } catch (e) {
        if (!cancelled && stillWanted(wantKey, keyRef.current)) {
          setDetailState((prev) => ({
            key: wantKey,
            task: prev && prev.key === wantKey ? prev.task : null,
            steps: prev && prev.key === wantKey ? prev.steps : [],
            err: errText(e),
            loading: false,
          }));
        }
      } finally {
        if (!cancelled) {
          setDetailState((prev) => (prev && prev.key === wantKey ? { ...prev, loading: false } : prev));
          timer = window.setTimeout(() => void pull(), POLL_MS);
        }
      }
    };
    void pull();
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, nonce]);

  const tasks = snap?.tasks ?? [];
  const cmd = snap?.cmd ?? null;
  const jobs = snap?.jobs ?? [];
  const adOpen = cmd ? cmd['admission_open'] : undefined;
  const pending = num(cmd?.['pending']);
  const runningN = num(cmd?.['running']);
  const selectedMissing = !!sel && (sel.kind === 'task'
    ? !tasks.some((t) => String(t['tid']) === sel.id)
    : !jobs.some((j) => String(j['jid']) === sel.id));
  const job = sel?.kind === 'job' ? jobs.find((j) => String(j['jid']) === sel.id) || null : null;
  // 只认属于当前选中的详情；旧选中项的数据一夜之间变不成本项的数据。
  const current = detailState && detailState.key === key ? detailState : null;
  const currentLoading = current ? current.loading : sel?.kind === 'task';

  if (!snap && !listErr) {
    return (
      <>
        <header className="chapter-intro">
          <p className="eyebrow">翠竹手札 · 任务状态</p>
          <p>她手上的持久任务与宿主命令：左边按组选，右边按时间顺序看步骤和输出。本页只读。</p>
        </header>
        <Loading what="读任务状态" />
      </>
    );
  }

  return (
    <>
      <header className="chapter-intro">
        <p className="eyebrow">翠竹手札 · 任务状态</p>
        <p>
          她手上的持久任务与宿主命令：左边按组选，右边按时间顺序看步骤和输出。
          本页只读——不批准、不取消、不重发。每 3 秒自动读一拍。
        </p>
      </header>

      <div className="task-monitor-bar">
        <div className="flex flex-wrap items-center gap-2">
          <Tag tone={listErr ? 'bad' : 'ok'}>{listErr ? '连接失败' : '读到了'}</Tag>
          <Tag>持久任务 {tasks.length}</Tag>
          <Tag>宿主命令 {jobs.length}</Tag>
          <Tag tone={runningN > 0 ? 'warn' : 'plain'}>运行 {runningN}</Tag>
          <Tag tone={pending > 0 ? 'warn' : 'plain'}>待审批 {pending}</Tag>
          <Tag tone={adOpen === true ? 'ok' : 'plain'}>入场 {adOpen === true ? '开' : adOpen === false ? '关' : '—'}</Tag>
          <span className="text-[11px] text-mute">{lastOk ? `这一拍 ${ts(lastOk)}` : '还没读到'}</span>
        </div>
        <Btn onClick={() => setNonce((n) => n + 1)}>刷新</Btn>
      </div>

      {listErr && (
        snap ? (
          <StaleNote>
            这次没读到任务状态（{listErr}）；下面还是 {ts(lastOk)} 读到的数据，可能已过期，不是实时。
          </StaleNote>
        ) : (
          <p className="state-note state-error" role="alert">
            {missingEndpoint(listErr)
              ? '读不到 /task-monitor：后端还没有这个接口（404）。更新后端并重载服务后，再刷新本页。'
              : `读不到任务状态：${listErr}`}
          </p>
        )
      )}

      <div className="task-monitor-layout">
        <aside className="task-monitor-list" aria-label="任务与命令列表">
          <section className="task-monitor-group">
            <h2 className="task-monitor-group-title">持久任务 <span>{tasks.length}</span></h2>
            <p className="task-monitor-hint">「在干」= 队列里没干完，不代表此刻真有进程在跑。</p>
            {tasks.length ? (
              tasks.map((t) => {
                const tid = String(t['tid']);
                const on = sel?.kind === 'task' && sel.id === tid;
                return (
                  <button
                    key={`task:${tid}`}
                    type="button"
                    aria-pressed={on}
                    className={'task-monitor-item' + (on ? ' is-on' : '')}
                    onClick={() => setSel({ kind: 'task', id: tid })}
                  >
                    <span className="flex min-w-0 flex-wrap items-center gap-2">
                      <Tag tone={taskTone(t['status'])}>{String(t['status'] ?? '—')}</Tag>
                      <b className="min-w-0 flex-1 truncate">{String(t['goal'] || '（没写目标）')}</b>
                    </span>
                    <span className="task-monitor-meta">
                      第 {num(t['steps'])} 步 · 续 {num(t['resumes'])} 次 · 动于 {ts(t['updated_ms'])} · {tid}
                    </span>
                  </button>
                );
              })
            ) : (
              <p className="text-mute">没有在记的任务。</p>
            )}
          </section>

          <section className="task-monitor-group">
            <h2 className="task-monitor-group-title">宿主命令 <span>{jobs.length}</span></h2>
            <p className="task-monitor-hint">命令记录只在宿主内存里，服务重启后不保留。</p>
            {jobs.length ? (
              jobs.map((j) => {
                const jid = String(j['jid']);
                const on = sel?.kind === 'job' && sel.id === jid;
                return (
                  <button
                    key={`job:${jid}`}
                    type="button"
                    aria-pressed={on}
                    className={'task-monitor-item' + (on ? ' is-on' : '')}
                    onClick={() => setSel({ kind: 'job', id: jid })}
                  >
                    <span className="flex min-w-0 flex-wrap items-center gap-2">
                      <Tag tone={jobTone(j)}>{jobLabel(j)}</Tag>
                      <b className="min-w-0 flex-1 truncate">{String(j['title'] || jid)}</b>
                    </span>
                    <span className="task-monitor-meta">
                      {jid} · 起于 {ts(num(j['started_at']) * 1000)} · {j['duration_s'] == null ? '—' : dur(j['duration_s'])}
                      {j['error'] ? ` · ${cut(j['error'], 60)}` : ''}
                    </span>
                  </button>
                );
              })
            ) : (
              <p className="text-mute">没有内存里的命令记录。</p>
            )}
          </section>
        </aside>

        <section className="task-monitor-detail" aria-label="详情">
          {!sel ? (
            <Card title="详情">
              <p className="text-mute">现在还没有可看的任务或命令。任务由她接活后写入；命令记录只在宿主内存里。</p>
            </Card>
          ) : sel.kind === 'task' ? (
            <TaskDetailView
              detail={current?.task ?? null}
              steps={current?.steps ?? []}
              loading={currentLoading}
              err={current?.err ?? ''}
              missing={selectedMissing}
            />
          ) : job ? (
            <JobDetailView job={job} />
          ) : (
            <Card title="命令详情">
              <p className="text-mute">这条命令已经不在内存记录里了（可能被清理，或服务重启过）。</p>
            </Card>
          )}
        </section>
      </div>
    </>
  );
}
