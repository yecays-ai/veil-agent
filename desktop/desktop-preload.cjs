'use strict';
const { contextBridge, ipcRenderer } = require('electron');

const subscribe = (channel, callback) => {
  const listener = (_event, ...args) => callback(...args);
  ipcRenderer.on(channel, listener);
  return () => ipcRenderer.removeListener(channel, listener);
};

contextBridge.exposeInMainWorld('veilDesktop', {
  request: (path, body, timeoutMs) => ipcRenderer.invoke('chat:request', path, body, timeoutMs),
  windowControl: action => ipcRenderer.invoke('window:control', action),
  onWindowMaximized: callback => subscribe('window:maximized', callback),
  copyText: text => ipcRenderer.invoke('chat:copy-text', text),
  mediaUrl: filename => ipcRenderer.invoke('chat:media-url', filename),
  stickerUrl: filename => ipcRenderer.invoke('chat:sticker-url', filename),
  attachmentText: id => ipcRenderer.invoke('chat:attachment-text', id),
  openAttachment: id => ipcRenderer.invoke('chat:open-attachment', id),
  saveTheme: theme => ipcRenderer.invoke('chat:save-theme', theme),
  getVisualTheme: () => ipcRenderer.invoke('chat:get-visual-theme'),
  onThemeChanged: callback => subscribe('theme:changed', callback),
  chooseCharacter: () => ipcRenderer.invoke('chat:choose-character'),
  getAvatar: () => ipcRenderer.invoke('chat:get-avatar'),
  saveAvatar: dataUrl => ipcRenderer.invoke('chat:save-avatar', dataUrl),
  clearAvatar: () => ipcRenderer.invoke('chat:clear-avatar'),
  onAvatarChanged: callback => subscribe('avatar:changed', callback),
  openMcpPage: url => ipcRenderer.invoke('chat:open-mcp-page', url),
  detachView: (view, point) => ipcRenderer.invoke('view:detach', view, point),
  mergeView: view => ipcRenderer.invoke('view:merge', view),
  focusView: (view, target) => ipcRenderer.invoke('view:focus', view, target),
  getPinned: view => ipcRenderer.invoke('view:get-pinned', view),
  setPinned: (view, pinned) => ipcRenderer.invoke('view:set-pinned', view, pinned),
  openLifeRecord: record => ipcRenderer.invoke('life:open-record', record),
  onOpenLifeRecord: callback => subscribe('desktop:open-life-record', callback),
  openInstruction: id => ipcRenderer.invoke('view:open-instruction', id),
  onOpenInstruction: callback => subscribe('desktop:open-instruction', callback),
  onShowActivity: callback => subscribe('desktop:show-activity', callback),
  onShowView: callback => subscribe('desktop:show-view', callback),
  onShowSettings: callback => subscribe('desktop:show-settings', callback),
  notifyApproval: item => ipcRenderer.invoke('approval:notify', item),
  onOpenApprovals: callback => subscribe('desktop:open-approvals', callback)
});
