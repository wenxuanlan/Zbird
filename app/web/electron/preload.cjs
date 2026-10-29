/**
 * 竹鸟 2.0 桌面软件 —— 预加载脚本
 *
 * 只做一件事：把「软件能做的事」用一个小窗口递给界面（window.zhuniao）。
 * 界面里没有它也能跑（还是同一份网页），有它才能调托盘那几样：看日志、一键开、一键关、真退出。
 * 故意不开 nodeIntegration：界面代码碰不到文件系统，只有下面这几个约好的接口。
 */
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('zhuniao', {
  在软件里: true,
  版本: () => ipcRenderer.invoke('zb:info').then((x) => x.version),
  位置: () => ipcRenderer.invoke('zb:info'),
  打开日志文件夹: () => ipcRenderer.invoke('zb:open-logs'),
  一键启动: () => ipcRenderer.invoke('zb:start-all'),
  一键关闭: () => ipcRenderer.invoke('zb:stop-all'),
  退出: () => ipcRenderer.invoke('zb:quit'),
  // 主窗打开/聚焦私密对话小窗；小窗自己调也只是把自己提到前面。旧壳没这条通道，界面要能忍。
  打开私密对话: () => ipcRenderer.invoke('zb:private-chat-open').then(() => undefined),
});
