self.addEventListener('push', event => {
  const data = event.data.json();
  event.waitUntil(self.registration.showNotification(data.title, {
    body: data.body,
    data: { approval: data.kind === 'approval', approvalId: data.approval },
    icon: '/mobile/assets/pep.png'
  }));
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  event.waitUntil((async () => {
    const cached = await (await caches.open('veil-phone-push')).match('/mobile/push-launch');
    if (!cached) return;
    const url = new URL(await cached.text());
    if (url.origin !== self.location.origin || url.pathname !== '/mobile/') return;
    const { approval, approvalId } = event.notification.data || {};
    const target = /^(?:[a-f0-9]{12}|live-\d+)$/.test(approvalId) ? '=' + approvalId : '';
    url.hash = approval ? 'push-approval' + target : 'push-chat';
    const pages = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const page = pages.find(client => new URL(client.url).pathname === '/mobile/');
    if (page) {
      const opened = await page.navigate(url.href);
      if (opened) return opened.focus();
    }
    return self.clients.openWindow(url.href);
  })());
});
