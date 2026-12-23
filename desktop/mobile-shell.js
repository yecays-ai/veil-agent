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
  const setApps = open => {
    document.documentElement.classList.toggle('mobile-apps-open', open);
    apps.setAttribute('aria-expanded', String(open));
    apps.setAttribute('aria-label', open ? '关闭应用' : '返回应用首页');
    if (open) document.activeElement?.blur();
  };
  const closeApps = () => setApps(false);
  const openApps = () => setApps(true);
  apps.addEventListener('click', () => setApps(!document.documentElement.classList.contains('mobile-apps-open')));
  document.getElementById('chat-search-nav').addEventListener('click', closeApps);
  document.getElementById('mobile-settings').addEventListener('click', () => {
    showSettings(document.body.dataset.currentPage === 'chat' && !document.documentElement.classList.contains('mobile-apps-open') ? 'chat' : 'general');
    navigation.querySelector('[data-page="more"]').click();
    closeApps();
  });
  Object.assign(window.veilMobile,{closeApps,openApps});
  closeApps();
  document.addEventListener('keydown', event => { if (event.key === 'Escape') closeApps(); });
}
