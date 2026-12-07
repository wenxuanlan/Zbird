/** 总览：她此刻什么样，一眼看完。 */
import { api, errText } from '../lib/api';
import { Btn, Card, Err, Loading, Tag, useLoad, useToast } from '../components/ui';
import { arr, bytes, cut, num, ts } from '../lib/format';
import FreeActivityTimeline from '../components/FreeActivityTimeline';
import InitialSetup from '../components/InitialSetup';
import { studyCounts } from '../components/StudyStatusCard';

export default function Overview() {
  const toast = useToast();
  const { data, err, loading, reload } = useLoad(() => api.get<Record<string, any>>('/overview'), []);
  const quality = useLoad(() => api.get<Record<string, any>>('/memory/quality'), []);
  const vec = useLoad(() => api.get<Record<string, any>>('/embedding/status'), []);
  const vecAll = num(vec.data?.['记忆总数']);
  const vecDone = num(vec.data?.['已嵌']);

  if (loading) return <Loading what="看她" />;
  if (err) return <Err msg={err} />;
  const d = data || {};
  const 部件 = arr<Record<string, any>>(d['部件']);
  const 今天 = (d['今天'] || {}) as Record<string, any>;
  const 账 = (d['账'] || {}) as Record<string, any>;
  const 模型 = (d['模型'] || {}) as Record<string, any>;
  const 活 = (d['手里的活'] || {}) as Record<string, any>;
  const 署理 = (d['她']?.['署理'] || {}) as Record<string, any>;
  const 最近 = arr<Record<string, any>>(d['最近']);

  const 快速 = async (路径: string, body?: unknown, 名字 = '') => {
    try {
      const got = await api.post<Record<string, any>>(路径, body);
      if (路径 === '/study/now') {
        const counts = studyCounts(got?.['分类新增'], got?.['文件写入成功']);
        if (got?.ok === true && counts) toast(`${名字}：${counts}`, 'ok');
        else toast(`${名字}：${String(got?.['为什么'] || '没有可确认的整理结果')}${counts ? `（已写入：${counts}）` : ''}`, 'bad');
      } else toast(`${名字}：${cut(JSON.stringify(got), 160)}`, 'ok');
      reload();
    } catch (e) {
      toast(errText(e), 'bad');
    }
  };

  return (
    <div className="overview-folio">
      <section className="overview-opening">
        <div className="overview-narrative">
          <span className="page-kicker">日常观察 / FIELD NOTES</span>
          <h2>记下相遇，<br />让记忆慢慢生长。</h2>
          <div className="overview-activity-body">
            <div className="overview-activity-copy">
              <p>今天收到 <strong>{num(今天['msgs_in'])}</strong> 条消息，她回应了 <strong>{num(今天['replies'])}</strong> 句。<br />手头还有 <a href="#tasks">{num(活['手头'])} 个正在推进的任务</a>。</p>
              <p className="text-mute">全部任务 {num(活['总数'])} · 已完成 {num((活['各状态'] || {})['干完了'])} · 完成率 {String(活['完成率'] || '—')}</p>
              <a className="folio-link" href="#turns">翻阅对话流 →</a>
            </div>
            <div className="overview-initial-setup">
              <InitialSetup />
              <FreeActivityTimeline />
            </div>
          </div>
        </div>
        <figure className="overview-illustration"><span aria-hidden="true" /><figcaption><i>Bambusoideae</i><br />翠竹 · 多年生的记忆</figcaption></figure>
      </section>
      <dl className="collection-counts"><div><dt>人物档案</dt><dd>{num(账['人物'])}<small> 位</small></dd></div><div><dt>印象收藏</dt><dd>{num(账['印象'])}<small> 条</small></dd></div><div><dt>日记手札</dt><dd>{num(账['日记'])}<small> 篇</small></dd></div><div><dt>知识与素材</dt><dd>{num(账['语料'])}<small> 语料 / {num(账['表情包'])} 表情</small></dd></div></dl>
      <div className="editorial-layout"><div className="editorial-main">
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
                <b className="font-normal text-body">{String(c['名字'])}</b>
                <Tag tone={c['在跑'] ? 'ok' : 'bad'}>{c['在跑'] ? '在跑' : '停着'}</Tag>
              </div>
              <div className="mt-1 text-[11px] text-mute">{cut(String(c['说明']), 34)}</div>
            </div>
          ))}
        </div>
        <hr className="bamboo my-4" />
        <div className="flex flex-wrap items-center gap-4 text-mute">
          <span>署理：{String(署理['署理开着'])} · tick {num(署理['扫一圈间隔秒'])} 秒 · 上一轮 {String(署理['上次扫'] || '—')}</span>
        </div>
      </Card>


        <Card title="最近说的话" extra={<Btn onClick={reload}>刷新</Btn>}>
          <div className="conversation-leaves max-h-[68vh] overflow-auto min-w-0 break-words pr-2" tabIndex={0} role="region" aria-label="最近说的话列表，可上下滚动查看">
            {最近.length ? (
              最近.map((m, i) => (
                <div key={i} className="conversation-leaf">
                  <span className="w-14 shrink-0 text-mute">{ts(m['ts_ms'])}</span>
                  <span className="w-24 shrink-0 truncate text-mute">{String(m['where_key'])}</span>
                  <span className={`w-24 shrink-0 truncate ${m['is_bot'] ? 'text-leaf' : ''}`}>
                    {m['is_bot'] ? '她' : String(m['who_name'] || '?')}
                    {m['is_master'] ? '（主人）' : ''}
                  </span>
                  <span className="min-w-0 flex-1">{cut(m['text'], 90)}</span>
                </div>
              ))
            ) : (
              <p className="text-mute">还没有消息。等 QQ 那边有人说话，这里就热闹了。</p>
            )}
          </div>
        </Card>

        </div><aside className="editorial-aside">
          <Card title="此刻旁注"><p>她（服务 + 署理）：<Tag tone={d['她']?.['在跑'] ? 'ok' : 'bad'}>{d['她']?.['在跑'] ? '在跑' : '没跑'}</Tag></p><p>上游请求：{模型['ok'] ? '上次通过 ' + (模型['ms'] ?? '?') + 'ms' : '上次未通过'}</p><p className="text-mute">{String(模型['model'] || '')}</p><p>库 {bytes(d['库']?.['size'])} · schema v{num(d['库']?.['schema_version'])}</p><p>工具 {num(d['工具箱']?.['工具数'])} · 向量 {vec.err ? '没开' : vecAll ? vecDone + '/' + vecAll : '—'}</p><p className="text-mute">{vec.data ? String(vec.data['模型'] || '') + ' · 待嵌 ' + num(vec.data['待嵌']) : 'config 里没配 [embedding]'}</p><a className="folio-link" href="#power">进入运行工作室 →</a><br /><a className="folio-link" href="#logs">查阅完整日志 →</a></Card>
          <Card title="记忆质量" extra={<Tag tone={num(quality.data?.['分']) >= 80 ? 'ok' : 'warn'}>{num(quality.data?.['分'])} 分</Tag>}>
            {quality.loading ? (
              <Loading what="算分" />
            ) : (
              <div className="flex flex-col gap-1 text-mute">
                <span>印象 {num(quality.data?.['印象'])} 条 · 重复 {num(quality.data?.['重复印象'])} 组</span>
                <span>占位名（还没问到真名）{num(quality.data?.['没名字的档案'])} 个</span>
                <span>短期记忆 {num(quality.data?.['短期'])} 条 · 过期 {num(quality.data?.['过期短期'])}</span>
                <span>长期记忆 {num(quality.data?.['长期'])} 条 · 一个月没露面 {num(quality.data?.['一个月没露面的'])} 人</span>
                <div className="mt-2 flex gap-2">
                  <Btn onClick={() => 快速('/memory/tidy', { 真的删: false }, '看看能收拾什么')}>看看能收拾什么</Btn>
                  <Btn
                    className="danger"
                    onClick={() => {
                      if (confirm('真的收拾？会删过期的短期记忆、清占位名、合并重复印象，还会删掉档案里的假人、清掉脏名字。')) {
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

          <Card title="今天的账">
            <div className="grid grid-cols-2 gap-x-3 gap-y-1 text-mute">
              <span>收到消息</span>
              <b className="font-normal text-body">{num(今天['msgs_in'])}</b>
              <span>她回话</span>
              <b className="font-normal text-body">{num(今天['replies'])}</b>
              <span>主动开口</span>
              <b className="font-normal text-body">{num(今天['proactive'])}</b>
              <span>发过表情包</span>
              <b className="font-normal text-body">{num(今天['faces'])}</b>
              <span>动了工具</span>
              <b className="font-normal text-body">{num(今天['tools'])}</b>
              <span>学到的</span>
              <b className="font-normal text-body">{num(今天['learnings'])}</b>
              <span>模型 token</span>
              <b className="font-normal text-body">{num(今天['tokens'])}</b>
            </div>
          </Card>
        </aside>
      </div>
    </div>
  );
}
