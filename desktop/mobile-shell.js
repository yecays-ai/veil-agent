/* Phone navigation, settings and live appearance. */
if (window.veilMobile) {
  const apps = document.getElementById('mobile-apps');
  const navigation = document.getElementById('mobile-navigation');
  const settings = document.getElementById('more-view');
  const settingsTabs = [...document.querySelectorAll('[data-settings-panel]')];
  const showSettings = panel => {
    const changed = settings.dataset.phoneSettings !== panel;
    settings.dataset.phoneSettings = panel;
    if (changed && document.body.dataset.currentPage === 'more') refreshDashboard();
    for (const button of settingsTabs) button.setAttribute('aria-pressed', String(button.dataset.settingsPanel === panel));
    settings.scrollTop = 0;
  };
  for (const button of settingsTabs) button.onclick = () => showSettings(button.dataset.settingsPanel);
  document.getElementById('phone-general-notifications').append(document.getElementById('phone-web-push'));
  document.getElementById('chat-preferences').append(document.getElementById('voice-style-block'));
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
