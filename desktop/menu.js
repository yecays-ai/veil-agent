'use strict';
document.querySelectorAll('[data-action]').forEach(button => button.addEventListener('click', () => window.veilMenu.action(button.dataset.action)));
window.veilMenu.onTheme((theme,name) => { document.title='VEIL · '+(name||'角色')+' 菜单';document.querySelector('#menu-character-name').textContent=name||'角色'; document.documentElement.dataset.theme = theme === 'dark' ? 'dark' : 'light'; });
