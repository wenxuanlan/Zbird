/** 参数、分组、风险和来源都以管理端返回的工具注册快照为准。 */
import { useRef } from 'react';
import { Btn, Card, Input, Select, Tag } from '../components/ui';
import './ToolGuide.css';

type Parameter = {
  名字: string; 类型: string; 说明: string; 必填: boolean; 默认: unknown; 可选值?: string[]; 允许空串?: boolean;
};
type Definition = {
  名字: string; 说明: string; 短说明?: string; 来源?: string; 参数: Parameter[]; 危险: boolean;
};
export type Catalog = { 分组: Record<string, Definition[]> };
export type Tool = Definition & { 组: string };

// 这里只解释何时选哪种机制，不维护第二份工具或参数目录。
const uses = [
  { name: 'intentions', label: '意向', page: '#intentions', note: '想做一本花历。可先记下，设时间或语境才有相应线索。' },
  { name: 'observations', label: '观察', page: '#intentions', note: '等花期表变化。给意向的事件另存观察规则，试跑不算登记。' },
  { name: 'skills', label: '技能', page: '#skills', note: '下次还要筛花期。保存能复用的步骤，试跑和实际执行分开。' },
  { name: 'spaces', label: '作品', page: '#spaces', note: '保存能反复打开的离线花历。本地发布不等于外发或自动更新。' },
  { name: 'start_task', label: '任务', page: '#tasks', note: '已经答应交付花历。登记目标和下一步，跟进进度并核实交付。' },
  { name: 'learn_experience', label: '经验', note: '记下这次错过花期的原因。它是经历和教训，不会启动流程。' },
];

export function selectTool(name = '') {
  return { query: name, group: '', open: name };
}

// 不替人选枚举动作（其中可能有删除、发布、发送）。仅给必填字段的类型骨架。
function placeholder(type: string) {
  switch (type.toLowerCase()) {
    case 'array': return [];
    case 'object': return {};
    case 'int': case 'integer': case 'float': case 'number': return 0;
    case 'bool': case 'boolean': return false;
    default: return '';
  }
}
export function argumentTemplate(tool: Tool) {
  const entries = tool.参数.filter(p => p.必填).map(p => [p.名字, p.允许空串 ? null : placeholder(p.类型)]);
  return JSON.stringify(Object.fromEntries(entries), null, 2);
}

function provider(tool: Tool) {
  return !tool.来源 ? '来源未标注' : tool.来源 === '内置' ? '内置' : '插件 ' + tool.来源;
}

function matches(tool: Tool, query: string) {
  const use = tool.来源 === '内置' && uses.find(u => u.name === tool.名字);
  return [tool.名字, tool.组, provider(tool), tool.说明, use && use.label, tool.危险 && '危险',
    ...tool.参数.flatMap(p => [p.名字, p.类型, p.说明, p.必填 ? '必填' : '选填', ...(p.可选值 ?? [])]),
  ].some(value => typeof value === 'string' && value.toLowerCase().includes(query));
}

function DefinitionBody({ tool, busy, fill }: { tool: Tool; busy: boolean; fill: (tool: Tool) => void }) {
  return <div className="tool-definition">
    <p className="whitespace-pre-wrap">{tool.说明 || '暂无说明。'}</p>
    {!tool.参数.length ? <p>无需参数，传 <code>{'{}'}</code>。</p> :
      <dl>{tool.参数.map(p => <div key={p.名字}>
        <dt>
          <code>{p.名字}</code>
          <Tag>{p.类型}</Tag>
          <Tag tone={p.必填 ? 'warn' : 'plain'}>{p.必填 ? '必填' : '选填'}</Tag>
          {p.默认 != null && <span>默认：<code>{JSON.stringify(p.默认)}</code></span>}
        </dt>
        <dd>
          {p.说明 || '暂无参数说明。'}
          {!!p.可选值?.length && <div className="tool-options">可选值：
            {p.可选值.map(value => <code key={value}>{JSON.stringify(value)}</code>)}
          </div>}
        </dd>
      </div>)}</dl>}
    {!!tool.参数.length && <details>
      <summary className="text-leaf">查看参数模板（JSON，仅列必填字段）</summary>
      <pre className="mt-2 bg-ink-3 p-2 whitespace-pre-wrap">{argumentTemplate(tool)}</pre>
    </details>}
    <div className="tool-fill">
      <Btn disabled={busy} onClick={() => fill(tool)}>填入执行区</Btn>
      <span className="text-mute">替换执行区的工具名和参数，不执行。请修改占位值；null 须手动填写，明确清空才填空字符串。</span>
    </div>
  </div>;
}

type Filter = ReturnType<typeof selectTool>;
type Props = {
  tools: Tool[]; filter: Filter; change: (next: Filter) => void;
  busy: boolean; fill: (tool: Tool) => void; refresh: () => void;
};

export function ToolGuide({ tools, filter, change, busy, fill, refresh }: Props) {
  const index = useRef<HTMLDivElement>(null);
  const groups = [...new Set(tools.map(t => t.组))];
  const query = filter.query.trim().toLowerCase();
  const rows = tools.filter(t => !filter.group || t.组 === filter.group);
  const exact = query && rows.find(t => t.名字.toLowerCase() === query);
  const shown = exact ? [exact] : query ? rows.filter(t => matches(t, query)) : rows;
  const builtin = new Set(tools.filter(t => t.来源 === '内置').map(t => t.名字));
  function lookup(name: string) {
    change(selectTool(name));
    index.current?.focus({ preventScroll: true });
    index.current?.scrollIntoView({ block: 'start' });
  }
  return <div className="editorial-layout tool-guide">
    <div className="editorial-main" tabIndex={-1} ref={index}>
      <Card title="工具索引" extra={<>
        <span role="status">显示 {shown.length} / {tools.length} 件</span>
        <Btn onClick={refresh}>刷新目录</Btn>
      </>}>
        <div className="tool-filters">
          <Input label="搜索工具" type="search" placeholder="名称、说明、参数、可选值或插件"
            value={filter.query} onChange={query => change({ ...filter, query, open: '' })} />
          <Select label="工具分组" value={filter.group} onChange={group => change({ ...filter, group, open: '' })}
            options={[{ value: '', label: '全部分组' }, ...groups.map(value => ({ value, label: value }))]} />
          <Btn onClick={() => change(selectTool())}>清除筛选</Btn>
        </div>
        {!shown.length && <p className="text-mute">没有符合条件的工具。可清除筛选或刷新目录。</p>}
        <div className="tool-list">
          {shown.map(tool => {
            const open = tool.名字 === filter.open;
            return <section key={tool.名字}>
              <button type="button" className="tool-heading" aria-expanded={open}
                onClick={() => change({ ...filter, open: open ? '' : tool.名字 })}>
                <span aria-hidden="true">{open ? '▾' : '▸'}</span>
                <code>{tool.名字}</code>
                <span>{tool.短说明 || tool.说明}</span>
                <small>{tool.组} · {provider(tool)}</small>
                {tool.危险 && <Tag tone="bad">危险</Tag>}
              </button>
              {open && <DefinitionBody tool={tool} busy={busy} fill={fill} />}
            </section>;
          })}
        </div>
      </Card>
    </div>
    <aside className="editorial-aside">
      <Card title="用哪个工具？">
        <p className="text-mute">以花历为例，点用途查定义，点箭头去对应页面。</p>
        {uses.map(({ name, label, note, page }) => <section className="tool-use" key={name}>
          <div>
            <Btn disabled={!builtin.has(name)} onClick={() => lookup(name)}>{label}</Btn>
            {page && <a href={page}>打开{label}页 →</a>}
          </div>
          <p>{note}</p>
        </section>)}
      </Card>
    </aside>
  </div>;
}
