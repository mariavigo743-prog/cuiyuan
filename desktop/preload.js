/**
 * 淬渊 Cuiyuan 桌面版 — preload（安全桥）
 *
 * 通过 contextBridge 暴露最小权限 API 给前端。
 * 前端检测到 window.desktopApi 存在 → 进入桌面模式。
 */
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('desktopApi', {
  // 窗口控制（自定义标题栏）
  minimize: () => ipcRenderer.invoke('desktop:minimize'),
  maximize: () => ipcRenderer.invoke('desktop:maximize'),
  close: () => ipcRenderer.invoke('desktop:close'),
  isMaximized: () => ipcRenderer.invoke('desktop:isMaximized'),

  // 系统通知
  notify: (title, body) => ipcRenderer.invoke('desktop:notify', { title, body }),

  // 状态查询
  getBackendPort: () => ipcRenderer.invoke('desktop:getBackendPort'),
  isDesktop: () => ipcRenderer.invoke('desktop:isDesktop'),

  // 原生「选择文件夹」对话框（工作目录选择器）
  pickDirectory: () => ipcRenderer.invoke('desktop:pickDirectory'),
});
