/** 界面只做一件事：调 /api/zb/*，拿数据回来画。所有后端接口都从这儿走。 */

export type Json = Record<string, unknown>;

export function token(): string {
  // Desktop authorization is injected by its isolated main-process session.
  return window.zhuniao ? '' : localStorage.getItem('zb_token') || '';
}

async function req<T = Json>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`/api/zb${path}`, {
    ...init,
    headers: {
      'Content-Type': 'application/json; charset=utf-8',
      ...(token() ? { 'x-zb-token': token() } : {}),
      ...(init?.headers || {}),
    },
  });
  const text = await res.text();
  let data: unknown = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    throw new Error(`后端返回的不是 JSON（${res.status}）：${text.slice(0, 200)}`);
  }
  if (!res.ok) {
    const msg = (data as Json | null)?.['detail'] ?? (data as Json | null)?.['错误'] ?? `HTTP ${res.status}`;
    throw new Error(String(msg));
  }
  return data as T;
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
  post: async <T = Json>(path: string, body?: unknown): Promise<T> => {
    const res = await fetch(path, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json; charset=utf-8',
        ...(token() ? { 'x-zb-token': token() } : {}),
      },
      body: JSON.stringify(body ?? {}),
    });
    const text = await res.text();
    const data = text ? JSON.parse(text) : null;
    if (!res.ok) throw new Error(String((data as Json | null)?.['detail'] ?? `HTTP ${res.status}`));
    return data as T;
  },
};

export function errText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}
