/* Phone navigation, settings and live appearance. */
if (window.veilMobile) {
  const apps = document.getElementById('mobile-apps');
  const navigation = document.getElementById('mobile-navigation');
  const settings = document.getElementById('more-view');
  const settingsTabs = [...document.querySelectorAll('[data-settings-panel]')];
  const showSettings = panel => {
    settings.dataset.phoneSettings = panel;
    for (const button of settingsTabs) button.setAttribute('aria-pressed', String(button.dataset.settingsPanel === panel));
    settings.scrollTop = 0;
  };
  for (const button of settingsTabs) button.onclick = () => showSettings(button.dataset.settingsPanel);
  document.getElementById('phone-general-notifications').append(document.getElementById('phone-web-push'));
  // Swap just the changed files. The chat, composer, and appearance stay mounted.
  const styles = [...document.querySelectorAll('link[rel="stylesheet"]')].flatMap(link => {
    const url = new URL(link.href);
    const name = url.pathname.match(/^\/mobile\/([\w.-]+\.css)$/)?.[1];
    return url.origin === location.origin && name ? [{ link, url, name }] : [];
  });
  let checkingStyles = false;
  const refreshStyles = async () => {
    if (document.hidden || checkingStyles || !styles.length) return;
    checkingStyles = true;
    try {
      const { ok, data } = await window.veilDesktop.request('/mobile/ui-styles.json', null, 4000);
      if (!ok) return;
      for (const style of styles) {
        const version = data[style.name];
        if (typeof version !== 'string' || style.version === version || style.pending) continue;
        const previous = style.link;
        const next = previous.cloneNode(false);
        style.url.searchParams.set('v', version);
        next.href = style.url.href;
        const timer = setTimeout(() => finish(false), 4000);
        const finish = loaded => {
          clearTimeout(timer);
          next.onload = next.onerror = null;
          style.pending = false;
          if (!loaded) { next.remove(); return; }
          previous.remove();
          style.link = next;
          style.version = version;
        };
        next.onload = () => finish(true);
        next.onerror = () => finish(false);
        style.pending = true;
        previous.after(next);
      }
    } finally { checkingStyles = false; }
  };
  document.addEventListener('visibilitychange', refreshStyles);
  setInterval(refreshStyles, 5000);
  refreshStyles();

  const closeApps = () => {
    document.documentElement.classList.remove('mobile-apps-open');
    apps.setAttribute('aria-expanded', 'false');
    const isChat = document.body.dataset.currentPage === 'chat';
    apps.setAttribute('aria-label', isChat ? '返回一起的日子' : '打开应用');
    if (isChat) apps.removeAttribute('aria-expanded');
  };
  apps.addEventListener('click', () => {
    if (document.body.dataset.currentPage === 'chat') {
      document.querySelector('#phone-tabs [data-page="together"]').click();
      return;
    }
    const open = document.documentElement.classList.toggle('mobile-apps-open');
    apps.setAttribute('aria-expanded', String(open));
    apps.setAttribute('aria-label', open ? '关闭应用' : '打开应用');
  });
  document.querySelectorAll('#mobile-navigation .nav-item, #phone-tabs button').forEach(button =>
    button.addEventListener('click', closeApps));
  document.getElementById('mobile-settings').addEventListener('click', () => {
    showSettings(document.body.dataset.currentPage === 'chat' ? 'chat' : 'general');
    navigation.querySelector('[data-page="more"]').click();
    closeApps();
  });
  new MutationObserver(closeApps).observe(document.body, { attributes: true, attributeFilter: ['data-current-page'] });
  closeApps();
  document.addEventListener('keydown', event => { if (event.key === 'Escape') closeApps(); });
}
