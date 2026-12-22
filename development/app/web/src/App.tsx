import { Activity, useEffect, useLayoutEffect, useRef, useState, type MouseEvent } from 'react';
import { flushSync } from 'react-dom';
import { icons, NAVIGATION, routeFromHash, type PageKey } from './navigation';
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
import { Intentions } from './pages/Intentions';
import Skills from './pages/Skills';
import Browser from './pages/Browser';
import Spaces from './pages/Spaces';
import ContextLinks from './pages/ContextLinks';

const views = {
  overview: Overview, calendar: Calendar, timetable: WeeklyTimetable,
  diary: Diary, 'self-notes': SelfNotes, 'surf-notes': SurfNotes, gallery: Gallery, faces: Faces,
  people: People, owner: Owner, corpus: Corpus, 'temp-memory': TempMemory, 'group-events': GroupEvents, turns: Turns,
  tasks: Tasks, skills: Skills, browser: Browser, tools: Tools, plugins: Plugins, 'group-settings': GroupSettings,
  backup: Backup, power: Power, 'work-scene': WorkScene, logs: Logs, 'raw-files': RawFiles,
  'context-links': ContextLinks,
};

// 普通页离开时断开副作用，保留 DOM、表单和滚动。三处常驻页不打断写入或停录清理。
function pageBody(key: PageKey, active: boolean, target?: string) {
  if (key === 'private-chat') return <PrivateChat active={active} />;
  if (key === 'settings') return <Settings target={target} />;
  if (key === 'image-tool-config') return <ImageToolConfig />;
  const mode = active ? 'visible' : 'hidden';
  if (key === 'intentions') return <Activity mode={mode}><Intentions target={target} /></Activity>;
  if (key === 'spaces') return <Activity mode={mode}><Spaces active={active} target={target} /></Activity>;
  const View = views[key];
  return <Activity mode={mode}><View /></Activity>;
}

function Icon({ name }: { name: keyof typeof icons }) {
  return <svg className="shell-icon" aria-hidden="true" viewBox="0 0 24 24"><path d={icons[name]} /></svg>;
}

type Theme = 'light' | 'dark';
// 在 React 首次绘制前应用；存储受限时仍可在本次会话切换。
function initialTheme(): Theme {
  try {
    const saved = localStorage.getItem('zb_theme');
    if (saved === 'light' || saved === 'dark') return saved;
  } catch { /* 浏览器可能禁用存储。 */ }
  return window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}
const bootTheme = initialTheme();
if (typeof document !== 'undefined') document.documentElement.dataset.theme = bootTheme;

type Entry = { key: string; label: string; icon: keyof typeof icons };

function Directory({ page, theme, onTheme, open, close }: {
  page: PageKey; theme: Theme; onTheme: () => void; open: boolean; close: () => void;
}) {
  const [filter, setFilter] = useState('');
  const query = filter.trim().toLowerCase();
  const nav = useRef<HTMLElement>(null);
  const search = useRef<HTMLInputElement>(null);
  const groups = NAVIGATION.map(group => ({
    title: group.title,
    pages: group.pages.flatMap<Entry>(p => 'shortcut' in p ? [p, p.shortcut] : [p])
      .filter(p => [group.title, p.key, p.label].some(text => text.includes(query))),
  })).filter(group => group.pages.length);

  useLayoutEffect(() => {
    if (open) search.current?.focus();
    nav.current?.querySelector('[aria-current="page"]')?.scrollIntoView({ block: 'nearest' });
  }, [page, open]);
  return (
    <aside id="shell-sidebar" className={'shell-sidebar' + (open ? ' is-open' : '')}
      onKeyDown={e => {
        if (e.key !== 'Escape') return;
        e.preventDefault();
        if (filter) { setFilter(''); search.current?.focus(); }
        else if (open) close();
      }}>
      <div className="shell-brand">
        <a href="#overview"><span className="brand-mark" aria-hidden="true" /><b>竹鸟</b><small>翠竹手札</small></a>
        <button type="button" className="nav-toggle" aria-label="关闭目录" onClick={close}><Icon name="close" /></button>
      </div>
      <label className="shell-filter">
        <Icon name="search" />
        <input ref={search} type="search" value={filter} placeholder="过滤入口" aria-label="过滤入口"
          onChange={e => setFilter(e.target.value)}
          onKeyDown={e => {
            if (e.key === 'Enter' && !e.nativeEvent.isComposing) nav.current?.querySelector('a')?.click();
          }} />
      </label>
      <nav className="shell-directory" aria-label="页面目录" ref={nav}>
        {groups.map(group => (
          <section key={group.title}>
            <h2>{group.title}</h2>
            {group.pages.map(p => (
              <a key={p.key} href={`#${p.key}`} aria-current={page === p.key ? 'page' : undefined} onClick={() => setFilter('')}>
                <Icon name={p.icon} />{p.label}
              </a>
            ))}
          </section>
        ))}
        {!groups.length && <p role="status">没有匹配的入口</p>}
      </nav>
      <div className="shell-theme" role="group" aria-label="外观">
        <button type="button" aria-pressed={theme === 'light'} onClick={() => theme !== 'light' && onTheme()} title="植物学纸本">
          <Icon name="sun" />日间
        </button>
        <button type="button" aria-pressed={theme === 'dark'} onClick={() => theme !== 'dark' && onTheme()} title="暮山灰">
          <Icon name="moon" />夜间
        </button>
      </div>
    </aside>
  );
}

function TopBar({ page }: { page: PageKey }) {
  const [open, setOpen] = useState(false);
  const toggle = useRef<HTMLButtonElement>(null);
  useEffect(() => setOpen(false), [page]);
  const [head, setHead] = useState<{ 她在: boolean; 模型: boolean; 网关: boolean; 署理: boolean | null; 部件: number; 部件总: number } | null>();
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
        const worker = d?.['她']?.['署理']?.['署理开着'];
        setHead({
          她在: !!d?.['她']?.['在跑'],
          // 模型只认体检结果 ok；端口开着不等于模型在应答，端口关着也不等于模型不通。
          模型: !!d?.['模型']?.['ok'],
          网关: !!(d?.['端口']?.['3001'] || d?.['端口']?.['3000']),
          署理: typeof worker === 'boolean' ? worker : null,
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
    <div className="shell-status" onBlur={e => {
      if (!e.currentTarget.contains(e.relatedTarget)) setOpen(false);
    }} onKeyDown={e => {
      if (e.key === 'Escape' && open) { setOpen(false); toggle.current?.focus(); }
    }}>
      <button ref={toggle} className="status-toggle" aria-expanded={open} aria-controls="status-panel"
        onClick={() => setOpen(!open)}>状态 <Icon name="down" /></button>
      <div className={'status-panel' + (open ? ' is-open' : '')} id="status-panel">
        <div className="status-strip" aria-label="运行状态">
          {head === undefined ? <Tag>正在读取状态…</Tag> : head ? (
            <>
              <Tag tone={head.她在 ? 'ok' : 'bad'}>{head.她在 ? '她在跑' : '她没跑'}</Tag>
              {/* 模型：只看 /overview 的 模型.ok；端口通不通都不代表模型能不能应答 */}
              <a href="#settings?section=models"><Tag
                tone={head.模型 ? 'ok' : 'warn'}
                title="短探测只发一条最小消息：超时、排队或只回思考链都会让它失败，不能证明这个模型不能聊天；实际能不能用看运行现场的真实请求。"
              >
                {head.模型 ? '模型探测成功' : '模型探测未通过'}
              </Tag></a>
              <Tag tone={head.网关 ? 'ok' : 'bad'}>QQ 网关{head.网关 ? '通' : '不通'}</Tag>
              <Tag tone={head.署理 ? 'ok' : 'warn'}>
                {head.署理 == null ? '署理状态未知' : head.署理 ? '署理运行中' : '署理未运行'}
              </Tag>
              <Tag tone={head.部件总 > 0 && head.部件 >= head.部件总 ? 'ok' : 'warn'}>部件 {head.部件}/{head.部件总}</Tag>
            </>
          ) : (
            <Tag tone="bad">连不上服务</Tag>
          )}
          {在软件里 && <Tag tone="ok">软件</Tag>}
        </div>
        <div className="action-strip" aria-label="运行操作">
          <a href="#power"><Icon name="power" />开关</a>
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
    </div>
  );
}

function focusWorkspace() {
  document.getElementById('workspace')?.focus({ preventScroll: true });
}

/** 仅在长页显示；打开目录时再收集实际可见的章节，不把列表项或弹窗当章节。 */
function PageIndex() {
  const menu = useRef<HTMLDetailsElement>(null);
  const [long, setLong] = useState(false);
  const [headings, setHeadings] = useState<HTMLElement[]>([]);
  useEffect(() => {
    const page = document.querySelector<HTMLElement>('.page-content[data-page]');
    if (!page) return;
    const measure = () => setLong(page.scrollHeight > page.clientHeight + 24);
    const size = new ResizeObserver(measure);
    const observe = () => {
      size.disconnect();
      size.observe(page);
      for (const child of page.children) size.observe(child);
      measure();
    };
    // 首次读取完成时 Loading 会被页身替换。
    const change = new MutationObserver(observe);
    change.observe(page, { childList: true });
    observe();
    return () => { size.disconnect(); change.disconnect(); };
  }, []);

  if (!long) return null;
  const page = () => document.querySelector<HTMLElement>('.page-content[data-page]');
  const jump = (heading?: HTMLElement) => {
    if (menu.current) menu.current.open = false;
    const active = page();
    if (!active) return;
    if (!heading || !active.contains(heading)) {
      active.scrollTop = 0;
      focusWorkspace();
      return;
    }
    if (!heading.hasAttribute('tabindex')) heading.tabIndex = -1;
    heading.focus({ preventScroll: true });
    heading.scrollIntoView({ block: 'start' });
  };
  return (
    <details className="shell-locator" ref={menu} onToggle={e => {
      if (!e.currentTarget.open) return;
      const items = page()?.querySelectorAll<HTMLElement>('h2, h3') || [];
      setHeadings([...items].filter(h => h.getClientRects().length && h.textContent?.trim()
        && !h.closest('dialog, nav, [hidden], [aria-hidden="true"], details:not([open]), button, li, tr, [role="listitem"]')));
    }} onBlur={e => {
      if (!e.currentTarget.contains(e.relatedTarget)) e.currentTarget.open = false;
    }} onKeyDown={e => {
      if (e.key === 'Escape') {
        e.currentTarget.open = false;
        e.currentTarget.querySelector('summary')?.focus();
      }
    }}>
      <summary aria-label="本页定位"><Icon name="lines" /><span>定位</span></summary>
      <div>
        <button onClick={() => jump()}>回到页首</button>
        {headings.map((heading, i) => <button key={i} onClick={() => jump(heading)}>{heading.textContent}</button>)}
      </div>
    </details>
  );
}

function App() {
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

  const [route, setRoute] = useState(() => routeFromHash(location.hash));
  const [visited, setVisited] = useState<PageKey[]>(() => [route.page]);
  const previous = useRef(route);
  const toggle = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    const onHash = () => {
      setNavOpen(false);
      if (location.hash === '#workspace') {
        setRoute(current => ({ ...current }));
        return;
      }
      const next = routeFromHash(location.hash);
      setVisited(keys => keys.includes(next.page) ? keys : [...keys, next.page]);
      setRoute(next);
    };
    window.addEventListener('hashchange', onHash);
    return () => window.removeEventListener('hashchange', onHash);
  }, []);
  useLayoutEffect(() => {
    if (previous.current !== route) focusWorkspace();
    previous.current = route;
  }, [route]);
  useEffect(() => {
    if (!navOpen) return;
    const wide = window.matchMedia('(min-width: 901px)');
    const done = () => { if (wide.matches) setNavOpen(false); };
    wide.addEventListener('change', done);
    return () => wide.removeEventListener('change', done);
  }, [navOpen]);

  // 桌面小窗：只渲染私密对话本身，不套整套导航与顶栏。
  const standalone = new URLSearchParams(location.search).get('private-chat') === '1' && location.hash === '#private-chat';
  if (standalone) {
    return (
      <ToastHost>
        <div className="private-chat-standalone botanical-shell">
          <button type="button" className="theme-toggle" onClick={toggleTheme} aria-label={`切换到${theme === 'light' ? '暮山灰' : '植物学纸本'}`} title="主题与主窗共享，只影响界面">
            <span aria-hidden="true">{theme === 'light' ? '◐' : '☼'}</span> {theme === 'light' ? '暮山灰' : '植物学纸本'}
          </button>
          <PrivateChat compact />
        </div>
      </ToastHost>
    );
  }

  const closeNav = () => {
    flushSync(() => setNavOpen(false));
    toggle.current?.focus({ preventScroll: true });
  };
  const repeatLink = (e: MouseEvent) => {
    if (e.defaultPrevented || e.button || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const link = (e.target as Element).closest<HTMLAnchorElement>('a[href^="#"]');
    if (!link?.hash || link.hash !== location.hash || link.target) return;
    // 同址点击不会触发 hashchange。先释放旧定位，再传同一个 target，不重挂草稿。
    e.preventDefault();
    const next = routeFromHash(link.hash);
    if (next.target) flushSync(() => setRoute({ page: next.page }));
    setNavOpen(false);
    setRoute(next);
  };
  const { page, target } = route;
  const group = NAVIGATION.find(g => g.pages.some(p => p.key === page))!;
  const current = group.pages.find(p => p.key === page)!;

  return (
    <ToastHost>
      <a hidden={navOpen} className="skip-link" href="#workspace" onClick={e => { e.preventDefault(); focusWorkspace(); }}>跳到页面内容</a>
      <div className="botanical-shell shell-layout" onClick={repeatLink}>
        <Directory page={page} theme={theme} onTheme={toggleTheme} open={navOpen} close={closeNav} />
        {navOpen && <button type="button" className="drawer-dismiss" aria-label="收起目录" tabIndex={-1} onClick={closeNav} />}
        <div className="shell-desk" inert={navOpen}>
          <header className="shell-bar">
            <button type="button" ref={toggle} className="nav-toggle" aria-expanded={navOpen} aria-controls="shell-sidebar"
              onClick={() => setNavOpen(true)} aria-label="打开目录"><Icon name="lines" /></button>
            <span className="shell-group">{group.title}<Icon name="arrow" /></span>
            <h1 id="page-title">{current.label}</h1>
            {page !== 'private-chat' && <PageIndex key={page} />}
            <TopBar page={page} />
          </header>
          <main id="workspace" className="workspace" tabIndex={-1} aria-labelledby="page-title">
            {visited.map(key => {
              const active = key === page;
              return (
                <div key={key} className="page-content" data-page={active ? key : undefined} hidden={!active}>
                  <PageBoundary>{pageBody(key, active, active ? target : undefined)}</PageBoundary>
                </div>
              );
            })}
          </main>
        </div>
      </div>
    </ToastHost>
  );
}

export default App;
