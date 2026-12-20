/**
 * 桌面软件里才有的那几样。
 *
 * 界面同一份，浏览器里也能开——所以这里要先问一句「我在软件里吗」：
 * 在软件里（Electron 的 preload 注入了 window.zhuniao）才显示「退出软件」这类按钮，
 * 浏览器里连这个对象都不存在，按钮也就不出现，不会点了没反应。
 */
export type ZbDesktop = {
  在软件里: true;
  版本: () => Promise<string>;
  位置: () => Promise<{ root: string; base: string; logs: string; version: string }>;
  打开日志文件夹: () => Promise<string>;
  一键启动: () => Promise<unknown>;
  一键关闭: () => Promise<unknown>;
  /** 退出软件 = 关窗口 + 撤托盘 + 停竹鸟后端；失败时 ok:false 且软件不退出。 */
  退出: () => Promise<{ ok: boolean; error?: string }>;
  /** 打开/聚焦私密对话小窗。旧壳没有这条通道，调用前先判存在。 */
  打开私密对话?: () => Promise<void>;
};

declare global {
  interface Window {
    zhuniao?: ZbDesktop;
  }
}

export const 桌面: ZbDesktop | undefined = typeof window === 'undefined' ? undefined : window.zhuniao;
export const 在软件里 = !!桌面?.在软件里;
