'use strict';
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('veilDesktop', {
  request: (path, body, timeoutMs) => ipcRenderer.invoke('chat:request', path, body, timeoutMs),
  windowControl: action => ipcRenderer.invoke('window:control', action),
  onWindowMaximized: callback => {
    const listener = (_event, maximized) => callback(maximized);
    ipcRenderer.on('window:maximized', listener);
    return () => ipcRenderer.removeListener('window:maximized', listener);
  },
  reconnect: () => ipcRenderer.invoke('chat:reconnect'),
  copyText: text => ipcRenderer.invoke('chat:copy-text', text),
  mediaUrl: filename => ipcRenderer.invoke('chat:media-url', filename),
  stickerUrl: filename => ipcRenderer.invoke('chat:sticker-url', filename),
  attachmentText: id => ipcRenderer.invoke('chat:attachment-text', id),
  openAttachment: id => ipcRenderer.invoke('chat:open-attachment', id),
  saveTheme: theme => ipcRenderer.invoke('chat:save-theme', theme),
  getVisualTheme: () => ipcRenderer.invoke('chat:get-visual-theme'),
  onThemeChanged: callback => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on('theme:changed', listener);
    return () => ipcRenderer.removeListener('theme:changed', listener);
  },
  getAvatar: () => ipcRenderer.invoke('chat:get-avatar'),
  saveAvatar: dataUrl => ipcRenderer.invoke('chat:save-avatar', dataUrl),
  clearAvatar: () => ipcRenderer.invoke('chat:clear-avatar'),
  onAvatarChanged: callback => {
    const listener = (_event, dataUrl) => callback(dataUrl);
    ipcRenderer.on('avatar:changed', listener);
    return () => ipcRenderer.removeListener('avatar:changed', listener);
  },
  collapse: () => ipcRenderer.send('desktop:collapse'),
  expand: () => ipcRenderer.send('desktop:expand'),
  openMcpPage: url => ipcRenderer.invoke('chat:open-mcp-page', url),
  detachView: (view, point) => ipcRenderer.invoke('view:detach', view, point),
  mergeView: view => ipcRenderer.invoke('view:merge', view),
  focusView: (view, target) => ipcRenderer.invoke('view:focus', view, target),
  getPinned: view => ipcRenderer.invoke('view:get-pinned', view),
  setPinned: (view, pinned) => ipcRenderer.invoke('view:set-pinned', view, pinned),
  onPinnedState: callback => ipcRenderer.on('view:pinned-state', (_event, pinned) => callback(pinned)),
  openLifeRecord: id => ipcRenderer.invoke('life:open-record', id),
  onOpenLifeRecord: callback => ipcRenderer.on('desktop:open-life-record', (_event, id) => callback(id)),
  openInstruction: id => ipcRenderer.invoke('view:open-instruction', id),
  onOpenInstruction: callback => ipcRenderer.on('desktop:open-instruction', (_event, id) => callback(id)),
  detachedViews: () => ipcRenderer.invoke('view:states'),
  onDetachedViews: callback => ipcRenderer.on('view:states', (_event, views) => callback(views)),
  onShowActivity: callback => ipcRenderer.on('desktop:show-activity', () => callback()),
  onShowView: callback => ipcRenderer.on('desktop:show-view', (_event, view, target) => callback(view, target)),
  onShowSettings: callback => ipcRenderer.on('desktop:show-settings', () => callback()),
  openApprovals: () => ipcRenderer.invoke('approval:open'),
  notifyApproval: item => ipcRenderer.invoke('approval:notify', item),
  onOpenApprovals: callback => ipcRenderer.on('desktop:open-approvals', () => callback())
});
