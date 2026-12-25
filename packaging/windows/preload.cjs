'use strict';
const { contextBridge, ipcRenderer } = require('electron');
if (process.isMainFrame) {
  contextBridge.exposeInMainWorld('zhuniao', {
    在软件里: true,
    版本: async () => (await ipcRenderer.invoke('info')).version,
    位置: () => ipcRenderer.invoke('info'),
    打开日志文件夹: () => ipcRenderer.invoke('logs'),
    打开私密对话: () => ipcRenderer.invoke('chat'),
    一键启动: async () => ({ ok: true, text: '桌面服务已启动；外部组件请单独管理' }),
    一键关闭: () => ipcRenderer.invoke('exit'),
    退出: () => ipcRenderer.invoke('exit'),
  });
}
