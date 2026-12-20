/** 界面只做一件事：调 /api/zb/*，拿数据回来画。所有后端接口都从这儿走。 */

export type Json = Record<string, unknown>;

export function token(): string {
  // Desktop authorization is injected by its isolated main-process session.
  if (window.zhuniao) return '';
  try { return localStorage.getItem('zb_token') || ''; }
  catch { return ''; }
}

async function sendJson<T>(path: string, init?: RequestInit): Promise<T> {
  const value = token();
  const res = await fetch(path, {
    ...init,
    headers: {
      'Content-Type': 'application/json; charset=utf-8',
      ...(value ? { 'x-zb-token': value } : {}),
      ...(init?.headers || {}),
    },
  });
  const text = await res.text();
  let data: unknown = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    throw new Error(`服务返回的不是 JSON（HTTP ${res.status}）`);
  }
  if (!res.ok) {
    const msg = (data as Json | null)?.['detail'] ?? (data as Json | null)?.['错误'];
    if (typeof msg === 'string' && msg.trim()) throw new Error(msg);
    // FastAPI 校验信息中可能含原始 input，不能拼进错误提示。
    const hint = res.status === 422 ? '请检查必填项和输入格式'
      : res.status === 409 ? '版本冲突，请重读后再编辑' : '请求未成功';
    throw new Error(`${hint}（HTTP ${res.status}）`);
  }
  return data as T;
}

function req<T = Json>(path: string, init?: RequestInit): Promise<T> {
  return sendJson<T>(`/api/zb${path}`, init);
}

export const api = {
  request: req,
  get: <T = Json>(path: string) => req<T>(path),
  post: <T = Json>(path: string, body?: unknown) => req<T>(path, { method: 'POST', body: JSON.stringify(body ?? {}) }),
  patch: <T = Json>(path: string, body?: unknown) => req<T>(path, { method: 'PATCH', body: JSON.stringify(body ?? {}) }),
  del: <T = Json>(path: string) => req<T>(path, { method: 'DELETE' }),
  put: <T = Json>(path: string, body?: unknown) => req<T>(path, { method: 'PUT', body: JSON.stringify(body ?? {}) }),
  /** 调她自己的一个工具（走工具登记处，跟她在 QQ 里用的是同一套）。 */
  tool: <T = Json>(名字: string, 参数: Json = {}) => req<T>('/tool', { method: 'POST', body: JSON.stringify({ 名字, 参数 }) }),
};

/** 平铺接口（/api/xxx，不在 /api/zb 下）：健康检查、日志、工具、以她身份说一句、让她答一句。 */
export const legacy = {
  post: <T = Json>(path: string, body?: unknown) => sendJson<T>(path, { method: 'POST', body: JSON.stringify(body ?? {}) }),
};

export function errText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}
