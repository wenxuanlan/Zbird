import { Field, Select } from './ui';

export type Reasoning = {
  mode: 'default' | 'openai' | 'deepseek' | 'gemini-level' | 'gemini-budget';
  effort: string;
  budget?: number | string;
};

export const REASONING_MODES = [
  { value: 'default', label: 'Default（服务商默认，不覆盖）' },
  { value: 'openai', label: 'OpenAI（手动声明支持）' },
  { value: 'deepseek', label: 'DeepSeek（手动声明支持）' },
  { value: 'gemini-level', label: 'Gemini level（手动声明支持）' },
  { value: 'gemini-budget', label: 'Gemini budget（手动声明支持）' },
];
export const REASONING_EFFORTS = {
  openai: ['minimal', 'low', 'medium', 'high', 'xhigh'],
  deepseek: ['off', 'low', 'high', 'max'],
  'gemini-level': ['minimal', 'low', 'medium', 'high'],
};

/** 旧记录及未知协议不启用覆盖；只携带当前协议的参数。 */
export function readReasoning(value?: Reasoning | null): Reasoning {
  if (!value || !REASONING_MODES.some(o => o.value === value.mode) || value.mode === 'default') return { mode: 'default', effort: '' };
  if (value.mode === 'gemini-budget') return { mode: value.mode, effort: '', budget: value.budget ?? '' };
  return { mode: value.mode, effort: value.effort || '' };
}

export function reasoningBody(value?: Reasoning): Reasoning {
  const v = readReasoning(value);
  if (v.mode === 'default') return v;
  if (v.mode === 'gemini-budget') {
    const budget = Number(v.budget);
    if (String(v.budget).trim() === '' || !Number.isSafeInteger(budget) || budget < -1) throw new Error('推理预算必须是 -1 或大于等于 0 的整数。');
    return { mode: v.mode, effort: '', budget };
  }
  if (!REASONING_EFFORTS[v.mode].includes(v.effort)) throw new Error('请为所选推理协议明确选择档位。');
  return v;
}

export function reasoningLabel(value?: Reasoning) {
  const v = readReasoning(value);
  return v.mode === 'default' ? 'Default（服务商默认，不覆盖）' : `${v.mode} · ${v.mode === 'gemini-budget' ? v.budget : v.effort || '未选择档位'}`;
}

export function ReasoningSettings({ value, onChange }: { value: Reasoning; onChange: (value: Reasoning) => void }) {
  return <div className="grid gap-2">
    <b className="font-normal">推理强度</b>
    <Field label="推理协议"><Select label="推理协议" value={value.mode} options={REASONING_MODES} onChange={mode => onChange(readReasoning({ mode: mode as Reasoning['mode'], effort: '' }))} /></Field>
    {value.mode === 'gemini-budget' ? <Field label="推理预算"><input aria-label="推理预算" className="min-w-0 flex-1" type="number" min={-1} step={1} value={value.budget ?? ''} onChange={e => onChange({ mode: 'gemini-budget', effort: '', budget: e.target.value })} /></Field> : value.mode !== 'default' ?
      <Field label="推理档位"><Select label="推理档位" value={value.effort} options={[{ value: '', label: '请选择（不自动选档）' }, ...REASONING_EFFORTS[value.mode].map(effort => ({ value: effort, label: effort }))]} onChange={effort => onChange({ mode: value.mode, effort })} /></Field> : null}
    <p className="text-[11px] text-mute">Default 不传推理覆盖参数，不等于关闭推理。高级协议由你手动声明支持，不按模型名猜能力，不保证所有模型可用；各档位依服务商支持。预算 -1 表示动态，0 表示关闭（仅支持时）。高档可能增加耗时、消耗原输出预算，不会扩大输出上限。修改模型或地址不会自动换档，请重新核对；选择历史方案会加载该方案已存推理设置。</p>
  </div>;
}
