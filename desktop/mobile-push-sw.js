self.addEventListener('install', event => event.waitUntil(self.skipWaiting()));
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));

self.addEventListener('push', event => {
  let data;
  try { data = event.data?.json(); } catch { data = null; }
  if (!data || typeof data.title !== 'string') data = { title: '新通知' };
  event.waitUntil(self.registration.showNotification(data.title, {
    body: data.body,
    data: { approval: data.kind === 'approval', approvalId: data.approval },
    icon: '/mobile/assets/notification-icon'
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
    const route = approval ? 'approval' + target : 'chat';
    url.searchParams.set('from_push', route);
    const pages = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const page = pages.find(client => new URL(client.url).pathname === '/mobile/');
    if (page) {
      // An existing iOS home-screen window can be refocused without applying a fragment navigation.
      page.postMessage({ type: 'veil-push-open', route });
      const opened = await page.navigate(url.href).catch(() => null);
      return (opened || page).focus();
    }
    return self.clients.openWindow(url.href);
  })());
});
