/** 向量记忆（embedding）配置：普通字段复用设置页的 Row；密钥只写不回显，单独保存、显式清除。 */
import { useRef, useState, type ReactNode } from 'react';
import { Btn, Card, Field, Input } from '../components/ui';

/** GET 回的是掩码：只用来判断「存没存」，绝不塞进输入框，也不回传。 */
export const EMBEDDING_ROWS = [
  'embedding_enabled',
  'person_embedding_enabled',
  'embedding_provider',
  'embedding_base_url',
  'embedding_model',
  'embedding_min_sim',
  'embedding_weight',
  'embedding_batch',
  'embedding_account',
];

export function EmbeddingSettings({ 配置, 改了, renderRow, onSaveSecret }: {
  配置: Record<string, any>;
  改了: string[];
  renderRow: (k: string, v: unknown, 改过: boolean) => ReactNode;
  onSaveSecret: (值: string, 清空: boolean) => Promise<boolean>;
}) {
  const [草稿, set草稿] = useState('');
  const [错误, set错误] = useState('');
  const [提示, set提示] = useState('');
  const [忙, set忙] = useState(false);
  // 同步锁：同一帧连点也只发一次（useState 还没重新渲染时挡不住）。
  const pending = useRef(false);
  const 已存 = String(配置['embedding_key'] ?? '').trim() !== '';
  const 提交 = async (清空: boolean) => {
    if (pending.current || (!清空 && !草稿.trim())) return;
    pending.current = true;
    set忙(true);
    set错误('');
    set提示('');
    let ok = false;
    try {
      ok = await onSaveSecret(清空 ? '' : 草稿, 清空);
    } catch {
      // 统一成一句固定提示：后端正文可能带密钥或内部细节，一个字都不回显。
      ok = false;
    } finally {
      pending.current = false;
      set忙(false);
    }
    if (ok) {
      set草稿('');
      set提示(清空 ? '密钥已清除；向量记忆会按配置停用' : '密钥已保存；本页不再显示任何密钥内容');
    } else {
      set错误('密钥没保存成功：草稿还在输入框里，可以重试（错误正文不回显）');
    }
  };
  return (
    <Card title="向量记忆（embedding）" extra={<span className="text-mute">默认折叠；密钥只写不回显</span>}>
      <details className="group/embedding">
        <summary className="cursor-pointer list-none rounded py-1 focus-visible:outline focus-visible:outline-2 [&::-webkit-details-marker]:hidden">
          <span className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-leaf">语义召回：通道、模型与密钥</span>
            <span className="shrink-0 text-[12px] text-mute">
              {已存 ? '密钥已存（不回显）' : '密钥未存'} ·
              <span className="group-open/embedding:hidden">展开</span>
              <span className="hidden group-open/embedding:inline">收起</span>
            </span>
          </span>
        </summary>
        <div className="mt-2 grid gap-2">
          <p className="text-mute">
            通道只有两个值：cloudflare（填 Cloudflare 账户 ID + API 令牌，模型名形如 @cf/qwen/qwen3-embedding-0.6b）或 openai（填 OpenAI 兼容的根地址 + 该地址的密钥，模型名如 bge-m3）。开关打开、密钥非空，并且 cloudflare 有账户 ID 或 openai 有根地址时，向量记忆才真正启用；缺任何一项都等于没开，不会退化成纯本地向量。
          </p>
          <p className="text-warn">
            开启向量记忆后，系统会分批将符合条件的历史普通记忆和知识片段发送到配置的向量服务，检索时也会发送查询。
            发送前不按关键词或号码过滤，可能包含私人内容，服务商可能按用量计费。
          </p>
          {EMBEDDING_ROWS.filter((k) => k in 配置).map((k) => {
            const row = renderRow(k, 配置[k], 改了.includes(k));
            if (k !== 'person_embedding_enabled') return row;
            return (
              <div key={k} className="border-l-2 border-leaf-2 pl-3">
                <p className="text-mute">
                  人物档案向量索引默认关闭。启用此项和向量记忆后，档案片段及查询会发送到下方配置的同一向量服务，
                  可能包括详细住址和联系方式。关闭此项仍可在本地检索人物档案。
                </p>
                {row}
              </div>
            );
          })}
          <Field label="API 令牌 / 密钥" hint="只写不回显：留空不修改已存密钥；保存成功后本页输入清空">
            <Input
              type="password"
              value={草稿}
              onChange={set草稿}
              disabled={忙}
              placeholder={已存 ? '已存密钥（不回显）；填新的才覆盖' : '贴上密钥'}
            />
          </Field>
          <div className="flex flex-wrap gap-2">
            <Btn kind="primary" disabled={忙 || !草稿.trim()} onClick={() => void 提交(false)}>
              {忙 ? '保存中…' : '保存密钥'}
            </Btn>
            <Btn
              disabled={忙 || !已存}
              onClick={() => {
                if (!window.confirm('清除已存的向量通道密钥？清完向量记忆会停用，直到重新填。')) return;
                void 提交(true);
              }}
            >
              清除已存密钥
            </Btn>
          </div>
          {错误 ? <p role="alert" className="text-bad">{错误}</p> : null}
          {提示 ? <p role="status" className="text-leaf">{提示}</p> : null}
        </div>
      </details>
    </Card>
  );
}
