/** 目录、书签和页标题共用同一张表；这里不加载任何业务组件。 */
export const NAVIGATION = [
  { title: '相处', pages: [
    { key: 'private-chat', label: '私密对话', icon: 'chat' },
    { key: 'overview', label: '近况', icon: 'pulse' },
  ] },
  { title: '生活', pages: [
    { key: 'intentions', label: '想法与关注', icon: 'spark' },
    { key: 'spaces', label: '作品空间', icon: 'box' },
    { key: 'diary', label: '她的日记', icon: 'book' },
    { key: 'calendar', label: '日历', icon: 'calendar' },
    { key: 'timetable', label: '每周课表', icon: 'grid' },
    { key: 'self-notes', label: '自己的回忆', icon: 'history' },
    { key: 'surf-notes', label: '网上冲浪见闻', icon: 'globe' },
    { key: 'gallery', label: '图库', icon: 'photo' },
    { key: 'faces', label: '表情包库', icon: 'smile' },
  ] },
  { title: '记忆', pages: [
    { key: 'people', label: '人物账本', icon: 'people' },
    { key: 'owner', label: '主人', icon: 'user' },
    { key: 'corpus', label: '知识库', icon: 'books' },
    { key: 'temp-memory', label: '临时记忆', icon: 'clock' },
    { key: 'group-events', label: '群事件', icon: 'flag' },
    { key: 'turns', label: '对话流', icon: 'messages' },
    { key: 'context-links', label: '上下文联想', icon: 'search' },
  ] },
  { title: '工作', pages: [
    { key: 'tasks', label: '任务现场', icon: 'check' },
    { key: 'skills', label: '技能与方法', icon: 'pen' },
    { key: 'browser', label: '专属浏览器', icon: 'globe' },
  ] },
  { title: '管理', pages: [
    { key: 'settings', label: '设置', icon: 'settings',
      shortcut: { key: 'settings?section=models', label: '模型设置', icon: 'grid' } },
    { key: 'image-tool-config', label: '生图工具配置', icon: 'photo' },
    { key: 'tools', label: '工具', icon: 'tool' },
    { key: 'plugins', label: '插件 · 帮手', icon: 'puzzle' },
    { key: 'group-settings', label: '群聊配置', icon: 'people' },
    { key: 'backup', label: '备份 & 搬走', icon: 'box' },
    { key: 'power', label: '开关', icon: 'power' },
  ] },
  { title: '开发', pages: [
    { key: 'work-scene', label: '运行现场', icon: 'pulse' },
    { key: 'logs', label: '日志', icon: 'lines' },
    { key: 'raw-files', label: '原始文件', icon: 'file' },
  ] },
] as const;

export type PageKey = typeof NAVIGATION[number]['pages'][number]['key'];
export type Route = { page: PageKey; target?: string };

export function pageFromHash(hash: string): PageKey {
  const key = hash.slice(1).split('?')[0];
  if (key === 'impressions') return 'people';
  for (const group of NAVIGATION) {
    const item = group.pages.find(p => p.key === key);
    if (item) return item.key;
  }
  return 'overview';
}

export function routeFromHash(hash: string): Route {
  const page = pageFromHash(hash);
  if (!hash.includes('?')) return { page };
  const query = new URLSearchParams(hash.slice(hash.indexOf('?') + 1));
  if (page === 'intentions' || page === 'spaces') return { page, target: query.get('id') || undefined };
  if (page === 'settings') {
    const target = query.get('section');
    if (target === 'models' || target === 'runtime') return { page, target };
  }
  return { page };
}

/** 暮山灰原型的 24 × 24 线稿，两种主题共用。 */
export const icons = {
  chat: 'M4 20l1-5a8 8 0 0 1-2-5C3 5 7 3 12 3s9 3 9 8-4 8-9 8a11 11 0 0 1-4-1zM8 9h8M8 13h4',
  pulse: 'M2 12h5l3-8 4 16 3-8h5',
  spark: 'M10 4q-1 7-8 8 7 1 8 8 1-7 8-8-7-1-8-8zm8-2v6m-3-3h6m-2 11v4m-2-2h4',
  book: 'M5 6q0-3 3-3h11v15H8q-3 0-3 2zM5 20q0 2 3 2h11v-4M9 3v15m3-10h4',
  calendar: 'M5 5h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V7q0-2 2-2zm-2 5h18M8 3v4m8-4v4m-9 7h1m3 0h1m3 0h1M7 17h1m3 0h1',
  grid: 'M5 4h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V6q0-2 2-2zm-2 6h18M9 4v16m6-10v10M3 15h18',
  history: 'M3 10a9 9 0 1 1 2 8M3 5v5h5m4-3v5l4 2',
  globe: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0zM3 12h18m-9-9q-8 9 0 18 8-9 0-18z',
  photo: 'M5 4h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V6q0-2 2-2zM3 17l5-5 3 3 5-6 5 6M9 8a1 1 0 1 1-2 0 1 1 0 0 1 2 0z',
  smile: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0zM8 14q4 5 8 0M9 9v1m6-1v1',
  people: 'M13 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0zM2 20q0-5 7-5t7 5m0-16q6 4 0 8m2 3q4 1 4 5',
  user: 'M16 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0zM4 21q0-6 8-6t8 6',
  books: 'M3 4h4v16H3zM8 4h4v16H8zM14 6l4-1 4 14-4 1zM3 15h9',
  clock: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0zM12 6v6l4 2',
  flag: 'M5 21V4q4-2 8 0t7 0v10q-3 2-7 0t-8 0',
  messages: 'M4 4h11q2 0 2 2v6q0 2-2 2H7l-4 3V6q0-2 1-2zM8 18h9l4 3V10',
  check: 'M19 11v7q0 2-2 2H6q-2 0-2-2V6q0-2 2-2h9M9 11l3 3 9-10',
  pen: 'M3 21l5-1L21 7l-4-4L4 16zM14 6l4 4M4 16l4 4',
  settings: 'M4 6h9m4 0h3M4 12h2m4 0h10M4 18h8m4 0h4M17 6a2 2 0 1 1-4 0 2 2 0 0 1 4 0zM10 12a2 2 0 1 1-4 0 2 2 0 0 1 4 0zM16 18a2 2 0 1 1-4 0 2 2 0 0 1 4 0z',
  tool: 'M21 7a6 6 0 0 1-7 7l-7 7q-4 1-4-4l7-7a6 6 0 0 1 7-7l-4 4 4 4z',
  puzzle: 'M4 6h6a2.5 2.5 0 1 1 4 0h5v5a2.5 2.5 0 1 0 0 4v5h-5a2.5 2.5 0 1 0-4 0H4v-5a2.5 2.5 0 1 0 0-4z',
  box: 'M3 4h18v4H3zM5 8v12h14V8M10 12h4',
  power: 'M7 5a9 9 0 1 0 10 0M12 2v10',
  lines: 'M7 5h13M7 10h13M7 15h13M7 20h13M3 5h.3M3 10h.3M3 15h.3M3 20h.3',
  file: 'M5 3h9l5 5v13H5zM14 3v5h5M9 12h6m-6 4h6',
  search: 'M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0zM15 15l6 6',
  sun: 'M17 12a5 5 0 1 1-10 0 5 5 0 0 1 10 0zM12 2v2m0 16v2M2 12h2m16 0h2M5 5l1 1m12 12 1 1M5 19l1-1M18 6l1-1',
  moon: 'M21 14A9 9 0 0 1 10 3 9 9 0 1 0 21 14z',
  arrow: 'M9 6l6 6-6 6',
  down: 'M6 9l6 6 6-6',
  close: 'M6 6l12 12M6 18 18 6',
};
