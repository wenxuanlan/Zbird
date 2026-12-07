/** 竹鸟植物学馆藏：十九页保留原名与路由，按五个章节重新编排。 */
import { useEffect, useState } from 'react';
import { api } from './lib/api';
import { 桌面, 在软件里 } from './lib/desktop';
import { PageBoundary, Tag, ToastHost, useToast } from './components/ui';
import Owner from './pages/Owner';
import Overview from './pages/Overview';
import { Calendar, WeeklyTimetable } from './pages/Planner';
import WorkScene from './pages/WorkScene';
import Tasks from './pages/Tasks';
import PrivateChat from './pages/PrivateChat';
import People from './pages/People';
import Impressions from './pages/Impressions';
import Diary from './pages/Diary';
import { SelfNotes, SurfNotes } from './pages/ActivityNotes';
import Turns from './pages/Turns';
import TempMemory from './pages/TempMemory';
import GroupEvents from './pages/GroupEvents';
import Gallery from './pages/Gallery';
import Faces from './pages/Faces';
import ImageToolConfig from './pages/ImageToolConfig';
import Corpus from './pages/Corpus';
import Logs from './pages/Logs';
import RawFiles from './pages/RawFiles';
import Backup from './pages/Backup';
import Tools from './pages/Tools';
import Plugins from './pages/Plugins';
import Power from './pages/Power';
import GroupSettings from './pages/GroupSettings';
import Settings from './pages/Settings';

type PageKey =
  | 'owner' | 'overview' | 'calendar' | 'timetable' | 'work-scene' | 'tasks' | 'private-chat' | 'people' | 'impressions' | 'diary' | 'surf-notes' | 'self-notes' | 'turns' | 'temp-memory'
  | 'group-events' | 'gallery' | 'faces' | 'image-tool-config' | 'corpus' | 'logs' | 'raw-files' | 'backup'
  | 'tools' | 'plugins' | 'power' | 'group-settings' | 'settings';

/** 记忆页注册表保留原名与页码；展示顺序由 CHAPTERS 组织。 */
const MEMORY_PAGES: { key: PageKey; label: string; comp: () => React.ReactElement }[] = [
  { key: 'owner', label: '主人', comp: Owner },
  { key: 'overview', label: '总览', comp: Overview },
  { key: 'calendar', label: '日历', comp: Calendar },
  { key: 'timetable', label: '每周课表', comp: WeeklyTimetable },
  { key: 'work-scene', label: '运行现场', comp: WorkScene },
  { key: 'tasks', label: '任务现场', comp: Tasks },
  { key: 'private-chat', label: '私密对话', comp: PrivateChat },
  { key: 'people', label: '人物账本', comp: People },
  { key: 'impressions', label: '印象 & 承诺', comp: Impressions },
  { key: 'diary', label: '她的日记', comp: Diary },
  { key: 'surf-notes', label: '网上冲浪见闻', comp: SurfNotes },
  { key: 'self-notes', label: '自己的回忆', comp: SelfNotes },
  { key: 'turns', label: '对话流', comp: Turns },
  { key: 'temp-memory', label: '临时记忆', comp: TempMemory },
  { key: 'group-events', label: '群事件', comp: GroupEvents },
  { key: 'gallery', label: '图库', comp: Gallery },
  { key: 'faces', label: '表情包库', comp: Faces },
  { key: 'image-tool-config', label: '生图工具配置', comp: ImageToolConfig },
  { key: 'corpus', label: '知识库', comp: Corpus },
  { key: 'logs', label: '日志', comp: Logs },
  { key: 'raw-files', label: '原始文件', comp: RawFiles },
  { key: 'backup', label: '备份 & 搬走', comp: Backup },
];

/** 软件自己的页签（v2 桌面软件的控制面，不属于「她的记忆」）。 */
const SOFTWARE_PAGES: { key: PageKey; label: string; comp: () => React.ReactElement }[] = [
  { key: 'tools', label: '工具', comp: Tools },
  { key: 'plugins', label: '插件 · 帮手', comp: Plugins },
  { key: 'power', label: '开关', comp: Power },
  { key: 'group-settings', label: '群聊配置', comp: GroupSettings },
  { key: 'settings', label: '设置', comp: Settings },
];

type Theme = 'light' | 'dark';
// 在 React 首次绘制前应用；存储受限时仍可在本次会话切换。
function initialTheme(): Theme {
  try {
    const saved = localStorage.getItem('zb_theme');
    if (saved === 'light' || saved === 'dark') return saved;
  } catch { /* 浏览器可能禁用存储。 */ }
  return window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}
const CHAPTERS: { title: string; latin: string; pages: PageKey[] }[] = [
  { title: '手札概览', latin: 'Prologue', pages: ['overview', 'calendar', 'timetable', 'work-scene', 'tasks', 'private-chat'] },
  { title: '人物档案', latin: 'Portraits', pages: ['owner', 'people', 'impressions'] },
  { title: '记忆收藏', latin: 'Memoria', pages: ['diary', 'surf-notes', 'self-notes', 'turns', 'temp-memory', 'group-events', 'corpus'] },
  { title: '素材图版', latin: 'Specimens', pages: ['gallery', 'faces', 'image-tool-config'] },
  { title: '工作室', latin: 'Atelier', pages: ['logs', 'raw-files', 'backup', 'tools', 'plugins', 'power', 'group-settings', 'settings'] },
];
const bootTheme = initialTheme();
if (typeof document !== 'undefined') document.documentElement.dataset.theme = bootTheme;

function TopBar({ onGoPower, theme, onTheme }: { onGoPower: () => void; theme: Theme; onTheme: () => void }) {
  const [head, setHead] = useState<{ 她在: boolean; 模型: boolean; 网关: boolean; 署理: string; 部件: number; 部件总: number } | null>(null);
  const toast = useToast();
  // 退出失败要当场说清楚：软件和后端都还在，别让人以为已经退了。
  const quitDesktop = async () => {
    try {
      const r = await 桌面?.退出();
      if (r && r.ok === false) toast('没能退出：' + (r.error || '后端状态不明，软件保持运行'), 'bad');
    } catch (e) {
      toast('没能退出：' + String((e as Error)?.message || e), 'bad');
    }
  };

  const pull = () => {
    api
      .get<Record<string, any>>('/overview')
      .then((d) => {
        // 已退役的本地代理 / 帮手接线员：旧后端仍可能返回，计数前先剔除，免得顶栏多算两个。
        const 退役 = ['proxy', 'relay'];
        const 部件 = ((d['部件'] || []) as { 部件?: string; 在跑: boolean }[]).filter((c) => !退役.includes(String(c['部件'])));
        setHead({
          她在: !!d?.['她']?.['在跑'],
          // 模型只认体检结果 ok；端口开着不等于模型在应答，端口关着也不等于模型不通。
          模型: !!d?.['模型']?.['ok'],
          网关: !!(d?.['端口']?.['3001'] || d?.['端口']?.['3000']),
          署理: String(d?.['她']?.['署理']?.['署理开着'] ?? '—'),
          部件: 部件.filter((c) => c['在跑']).length,
          部件总: 部件.length,
        });
      })
      .catch(() => setHead(null));
  };

  useEffect(() => {
    pull();
    const t = setInterval(pull, 15000);
    return () => clearInterval(t);
  }, []);

  return (
    <div className="workbench-bar">
      <div className="status-strip" aria-label="运行状态">
      <span className="specimen-label">此刻 · 运行观察</span>
      {head ? (
        <>
          <Tag tone={head.她在 ? 'ok' : 'bad'}>{head.她在 ? '她在跑' : '她没跑'}</Tag>
          {/* 模型：只看 /overview 的 模型.ok；端口通不通都不代表模型能不能应答 */}
          <Tag
            tone={head.模型 ? 'ok' : 'warn'}
            title="短探测只发一条最小消息：超时、排队或只回思考链都会让它失败，不能证明这个模型不能聊天；实际能不能用看运行现场的真实请求。"
          >
            {head.模型 ? '模型探测成功' : '模型探测未通过'}
          </Tag>
          <Tag tone={head.网关 ? 'ok' : 'bad'}>QQ 网关{head.网关 ? '通' : '不通'}</Tag>
          <Tag tone={head.署理 === 'True' || head.署理 === 'true' ? 'ok' : 'warn'}>署理{head.署理}</Tag>
          <Tag tone={head.部件总 > 0 && head.部件 >= head.部件总 ? 'ok' : 'warn'}>部件 {head.部件}/{head.部件总}</Tag>
        </>
      ) : (
        <Tag tone="bad">连不上服务</Tag>
      )}
      {在软件里 && <Tag tone="ok">软件</Tag>}
      </div>
      <div className="action-strip" aria-label="运行操作">
      <button className="theme-toggle" onClick={onTheme} aria-label={`切换到${theme === 'light' ? '竹墨夜色' : '植物学纸本'}`} title="主题只影响界面，不改变运行状态">
        <span aria-hidden="true">{theme === 'light' ? '◐' : '☼'}</span> {theme === 'light' ? '竹墨夜色' : '植物学纸本'}
      </button>
      <button onClick={onGoPower}>运行工作室 →</button>
      {在软件里 && (
        <button
          title="退出桌面软件：关闭窗口与托盘，并停掉竹鸟后端服务（QQ 网关继续留着）。失败会留在软件里报原因"
          onClick={() => void quitDesktop()}
        >
          退出软件
        </button>
      )}
      </div>
    </div>
  );
}

function App() {
  const ALL = [...MEMORY_PAGES, ...SOFTWARE_PAGES];
  const [theme, setTheme] = useState<Theme>(bootTheme);
  const [navOpen, setNavOpen] = useState(false);
  const toggleTheme = () => {
    const next = theme === 'light' ? 'dark' : 'light';
    document.documentElement.dataset.theme = next;
    setTheme(next);
    try { localStorage.setItem('zb_theme', next); } catch { /* 会话内仍然生效。 */ }
  };
  useEffect(() => {
    const onStorage = (event: StorageEvent) => {
      if (event.key !== 'zb_theme' || (event.newValue !== 'light' && event.newValue !== 'dark')) return;
      try { if (event.storageArea !== localStorage) return; } catch { return; }
      document.documentElement.dataset.theme = event.newValue;
      setTheme(event.newValue);
    };
    window.addEventListener('storage', onStorage);
    return () => window.removeEventListener('storage', onStorage);
  }, []);
  const [page, setPage] = useState<PageKey>(() => (location.hash.replace('#', '') as PageKey) || 'overview');

  useEffect(() => {
    const onHash = () => setPage((location.hash.replace('#', '') as PageKey) || 'overview');
    window.addEventListener('hashchange', onHash);
    return () => window.removeEventListener('hashchange', onHash);
  }, []);

  // 桌面小窗：只渲染私密对话本身，不套整套导航与顶栏。
  const standalone = new URLSearchParams(location.search).get('private-chat') === '1' && location.hash === '#private-chat';
  if (standalone) {
    return (
      <ToastHost>
        <div className="private-chat-standalone botanical-shell">
          <button type="button" className="theme-toggle" onClick={toggleTheme} aria-label={`切换到${theme === 'light' ? '竹墨夜色' : '植物学纸本'}`} title="主题与主窗共享，只影响界面">
            <span aria-hidden="true">{theme === 'light' ? '◐' : '☼'}</span> {theme === 'light' ? '竹墨夜色' : '植物学纸本'}
          </button>
          <PrivateChat compact />
        </div>
      </ToastHost>
    );
  }

  const go = (k: PageKey) => {
    location.hash = k;
    setPage(k);
  };

  const current = ALL.find((p) => p.key === page) || ALL[1];
  const Cur = current.comp;
  const chapter = CHAPTERS.find((c) => c.pages.includes(current.key))!;
  const number = String(ALL.indexOf(current) + 1).padStart(2, '0');

  const tabBtn = (p: { key: PageKey; label: string }) => (
    <a key={p.key} href={`#${p.key}`} onClick={() => setNavOpen(false)}
      aria-current={current.key === p.key ? 'page' : undefined} className="nav-entry">
      <span className="nav-number" aria-hidden="true">{String(ALL.findIndex((item) => item.key === p.key) + 1).padStart(2, '0')}</span>
      {p.label}
    </a>
  );

  return (
    <ToastHost>
      <a className="skip-link" href="#workspace" onClick={(e) => { e.preventDefault(); document.getElementById('workspace')?.focus(); }}>跳到页面内容</a>
      <div className={`botanical-shell ${current.key === 'work-scene' ? 'work-scene-shell' : ''}`}>
        <header className="collection-header">
          <div className="collection-masthead">
            <a className="archive-brand" href="#overview"><span className="brand-mark" aria-hidden="true" /><span><b>竹鸟 · 翠竹手札</b><i>Bambusoideae / A living archive</i></span></a>
            <span className="collection-imprint">本机珍藏<br />记忆 · 人物 · 日常观察</span>
            <button className="nav-toggle" aria-expanded={navOpen} aria-controls="archive-nav" onClick={() => setNavOpen(!navOpen)}>章节目录 {navOpen ? '−' : '+'}</button>
          </div>
          <nav id="archive-nav" className={
            'chapter-navigation archive-nav ' + (navOpen ? 'is-open' : '')
          } aria-label="馆藏章节">
            {CHAPTERS.map((c, i) => <a key={c.title} href={
              '#' + (c === chapter ? current.key : c.pages[0])
            } aria-current={c === chapter ? 'true' : undefined} onClick={() => setNavOpen(false)}><span className="nav-number">0{i + 1}</span><span>{c.title}<i>{c.latin}</i></span></a>)}
          </nav>
          <TopBar onGoPower={() => go('power')} theme={theme} onTheme={toggleTheme} />
        </header>
        <div className="workbench">
          <nav className="section-index" aria-label={chapter.title + '页目'}><span className="specimen-label">{chapter.title} / 索引</span>{chapter.pages.map((key) => tabBtn(ALL.find((p) => p.key === key)!))}</nav>
          <main id="workspace" tabIndex={-1} className="workspace">
            <div className="page-frontispiece">
              <div><div className="specimen-label">{chapter.latin} / 第 {number} 页</div><h1>{current.label}</h1></div>
              <div className="folio-stamp" aria-hidden="true">竹鸟手札<span>FOLIO {number}</span></div>
            </div>
            <div className="page-content" data-page={current.key}><PageBoundary key={current.key}><Cur /></PageBoundary></div>
          </main>
          <footer className="collection-footer"><i>Bambusoideae</i><span>翠竹手札 · 本地运行</span><a href="#power">运行与开关 →</a></footer>
        </div>
      </div>
    </ToastHost>
  );
}

export default App;
