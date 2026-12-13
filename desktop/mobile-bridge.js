// Browser transport for the existing desktop page. Electron keeps its preload bridge.
if (!window.veilDesktop) {
  document.documentElement.classList.add('mobile');
  if (window.isSecureContext && typeof navigator.mediaDevices?.getUserMedia === 'function' && typeof MediaRecorder !== 'undefined') {
    document.documentElement.classList.add('mobile-voice');
  }
  window.veilMobile = {
    bindMessageActions(node, open) {
      let press = null;
      const cancel = () => { press = null; };
      node.addEventListener('contextmenu', cancel); // Let the OS handle text selection.
      node.addEventListener('pointerdown', event => {
        press = event.isPrimary && event.button === 0
          ? { x: event.clientX, y: event.clientY, at: Date.now() } : null;
      });
      node.addEventListener('pointermove', event => {
        if (press && Math.hypot(event.clientX - press.x, event.clientY - press.y) > 12) cancel();
      });
      node.addEventListener('pointercancel', cancel);
      node.addEventListener('click', event => {
        const tap = press && Date.now() - press.at < 450;
        cancel();
        if ((!tap && event.detail !== 0) || event.defaultPrevented || window.getSelection()?.isCollapsed === false ||
            event.target.closest?.('button,a,img.msg-image,input,textarea,select,summary,audio,video,[role="button"],[contenteditable="true"]')) return;
        open(event);
      });
    }
  };
  const themePills = document.querySelector('.topbar .theme-pills');
  document.querySelector('[data-phone-theme-pills]').replaceWith(themePills.cloneNode(true));
  const token = new URLSearchParams(location.search).get('t') || '';
  const request = async (path, body, timeoutMs = 30000) => {
    const controller = new AbortController();
    if (path === '/api/brain/consolidation/run' || path === '/api/brain/health/scan') timeoutMs = 120000;
    const timer = setTimeout(() => controller.abort(), Math.max(1000, Math.min(120000, timeoutMs)));
    try {
      const binding = window.veilMobile.pushBinding;
      const view = binding && path.startsWith('/api/events?')
        ? {'X-Veil-Phone-View': binding + (document.visibilityState === 'visible' && document.body.dataset.currentPage === 'chat' ? ':chat' : ':other')}
        : {};
      const response = await fetch(path, {
        method: body ? 'POST' : 'GET',
        headers: { 'X-Token': token, ...view, ...(body ? { 'Content-Type': 'application/json' } : {}) },
        body: body ? JSON.stringify(body) : undefined,
        signal: controller.signal,
        cache: 'no-store',
        credentials: 'omit',
        redirect: 'error'
      });
      return { ok: response.ok, status: response.status, data: await response.json().catch(() => ({})) };
    } catch (error) {
      return { ok: false, status: 0, data: { error: error.message || '连接中断。' } };
    } finally { clearTimeout(timer); }
  };
  const servicePages = new Map([
    ['galatea_garden', ['打开花园', 'https://galatea.abysslumina.com/']],
  ]);
  window.veilMobile.appendMCPView = (service, actions) => {
    const page = servicePages.get(service.id);
    if (page) {
      const link = document.createElement('a');
      [link.textContent, link.href] = page;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      actions.append(link);
    } else if (service.managed === 'nowhere') {
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = '查看旅程地图';
      button.onclick = openNowhere;
      actions.append(button);
    } else return false;
    return true;
  };
  async function openNowhere() {
    const panel = document.createElement('dialog');
    panel.className = 'phone-attachment-preview';
    panel.setAttribute('aria-label', '乌有乡旅程');
    const close = document.createElement('button');
    close.type = 'button';
    close.textContent = '关闭';
    close.onclick = () => panel.close();
    const content = document.createElement('section');
    content.style.overflow = 'auto';
    const line = (tag, message) => {
      const node = document.createElement(tag);
      node.textContent = message;
      content.append(node);
      return node;
    };
    const summary = line('p', '正在读取乌有乡旅程…');
    panel.append(close, content);
    panel.addEventListener('close', () => panel.remove(), { once: true });
    document.body.append(panel);
    panel.showModal();
    const result = await request('/api/mobile/nowhere');
    if (!panel.open) return;
    if (!result.ok) {
      summary.textContent = '现在读不到旅程。确认乌有乡已连上，再打开看看。';
      return;
    }
    const state = result.data.state || {};
    const path = Array.isArray(state.path) ? state.path : [];
    const points = path.map(({lat, lon}) => [lon, lat])
      .filter(([lon, lat]) => Number.isFinite(lon) && Number.isFinite(lat));
    const coords = Array.isArray(state.pos) ? state.pos : [];
    summary.textContent = coords.length === 2 && coords.every(Number.isFinite)
      ? '当前位置：' + coords.map(n => n.toFixed(3)).join('，') : '还没有当前位置。';
    if (points.length > 1) {
      const ns = 'http://www.w3.org/2000/svg';
      const map = document.createElementNS(ns, 'svg');
      map.setAttribute('viewBox', '-180 -90 360 180');
      map.setAttribute('role', 'img');
      map.setAttribute('aria-label', '本次旅程的经纬度路线');
      const route = document.createElementNS(ns, 'polyline');
      route.setAttribute('points', points.map(([lon, lat]) => lon + ',' + (-lat)).join(' '));
      route.setAttribute('fill', 'none');
      route.setAttribute('stroke', 'currentColor');
      map.append(route);
      content.append(map);
    }
    if (state.last_text) line('p', state.last_text);
    line('h3', '明信片');
    const postcards = Array.isArray(result.data.postcards) ? result.data.postcards : [];
    if (!postcards.length) line('p', '还没有明信片。');
    for (const card of postcards) {
      if (card.stamp?.place) line('h4', card.stamp.place);
      if (card.text) line('p', card.text);
    }
  }
  const no = () => Promise.resolve(false);
  const listen = () => {};
  const fileUrl = (kind, name, pattern) => {
    if (typeof name !== 'string' || name.includes('..') || !pattern.test(name))
      return Promise.reject(new Error('无效的文件名。'));
    return Promise.resolve(`/${kind}/${encodeURIComponent(name)}?t=${encodeURIComponent(token)}`);
  };
  const chooseBackground = () => new Promise(resolve => {
    const input = document.createElement('input');
    input.type = 'file';
    input.accept = 'image/*';
    input.hidden = true;
    document.body.append(input);
    const done = file => { input.remove(); resolve(file ? { name: file.name, file } : null); };
    input.addEventListener('cancel', () => done(null), { once: true });
    input.onchange = () => done(input.files?.[0]);
    input.click();
  });
  const saveBackground = async dataUrl => {
    const result = await request('/api/mobile/background', { data: dataUrl.split(',')[1] }, 120000);
    if (!result.ok) throw new Error(result.data.error || '背景图片保存失败。');
  };
  window.veilDesktop = {
    request, reconnect: () => location.reload(),
    mediaUrl: name => fileUrl('media', name, /^[A-Za-z0-9_.-]{1,180}$/),
    stickerUrl: name => fileUrl('sticker', name, /^[0-9a-f]{32}\.(png|jpg|gif|webp|svg)$/),
    attachmentText: async id => {
      if (!/^[0-9a-f]{32}$/.test(id)) throw new Error('无效的附件。');
      const result = await request(`/api/attachment-text?id=${id}`);
      if (!result.ok) throw new Error(result.data.error || '附件无法读取。');
      return result.data.text;
    },
    copyText: text => {
      if (navigator.clipboard?.writeText) return navigator.clipboard.writeText(text);
      const input = document.createElement('textarea');
      input.value = text;
      input.style.cssText = 'position:fixed;left:-9999px';
      document.body.append(input);
      input.focus(); input.select();
      const copied = document.execCommand('copy');
      input.remove();
      return copied ? Promise.resolve() : Promise.reject(new Error('复制失败'));
    },
    detachedViews: () => Promise.resolve([]), onDetachedViews: listen,
    onShowActivity: listen, onShowView: listen, onShowSettings: listen,
    onOpenLifeRecord: listen, onOpenInstruction: listen, onOpenApprovals: listen,
    onThemeChanged: listen, onAvatarChanged: listen, onCustomCssChanged: listen,
    focusView: no, detachView: no, mergeView: no, collapse: no, expand: no,
    chooseFolder: no, chooseBackground, saveBackground,
    clearBackground: async () => (await request('/api/mobile/background', { clear: true })).ok,
    getBackground: async () => (await request('/api/mobile/background')).data.dataUrl || null,
    // Mobile custom CSS uses the shared browser storage, not a desktop file.
    petSize: () => Promise.resolve(null), setPetSize: no,
    getVisualTheme: async () => ({visualTheme: localStorage.getItem('veil-mobile-visual-theme')}),
    saveTheme: async visualTheme => localStorage.setItem('veil-mobile-visual-theme', visualTheme),
    getAvatar: () => Promise.resolve(''), saveAvatar: no, clearAvatar: no,
    openNowhere: no, openMaintenance: no,
    openAttachment: async (id, filename) => {
      if (!/^[0-9a-f]{32}$/.test(id) || filename !== id + '.html')
        throw new Error('无效的网页附件');
      const panel = document.createElement('dialog');
      panel.className = 'phone-attachment-preview';
      panel.setAttribute('aria-label', '网页附件预览');
      const close = document.createElement('button');
      close.type = 'button';
      close.textContent = '关闭预览';
      close.addEventListener('click', () => panel.close());
      const page = document.createElement('iframe');
      page.title = '网页附件';
      page.setAttribute('sandbox', 'allow-scripts');
      page.referrerPolicy = 'no-referrer';
      page.src = '/mobile-preview/' + filename + '?t=' + encodeURIComponent(token);
      panel.append(close, page);
      panel.addEventListener('close', () => panel.remove(), { once: true });
      document.body.append(panel);
      panel.showModal();
    },
    openLifeRecord: no, openInstruction: no, getPinned: no, setPinned: no,
    onPinnedState: listen, openApprovals: no, notifyApproval: no
  };
  const draft = document.getElementById('box');
  const send = document.getElementById('send');
  // Keep the input focused during the tap, before WebKit can dismiss the keyboard.
  // The existing click handler still owns sending, including keyboard/VoiceOver activation.
  const keepDraftFocus = event => {
    if (event.button === 0 && document.activeElement === draft) event.preventDefault();
  };
  send.addEventListener('pointerdown', keepDraftFocus);
  send.addEventListener('mousedown', keepDraftFocus);

  // Focus is synchronous; the iPhone keyboard geometry can arrive a few frames later.
  let dismissedKeyboard = false;
  window.veilMobile.isEditingDraft = () => document.activeElement === draft && !dismissedKeyboard;
  const composerVisibilityChanged = () => window.dispatchEvent(new Event('veil:composer-visibility'));
  const resumeDraft = () => {
    dismissedKeyboard = false;
    composerVisibilityChanged();
  };
  draft.addEventListener('focus', resumeDraft);
  draft.addEventListener('pointerdown', resumeDraft);
  draft.addEventListener('input', resumeDraft);
  draft.addEventListener('blur', composerVisibilityChanged);

  const log = document.getElementById('log');
  const timeColumn = document.getElementById('col');
  let timeSwipe = null;
  log.addEventListener('pointerdown', event => {
    if (!event.isPrimary || event.pointerType === 'mouse' || event.clientX < 22) return;
    timeSwipe = { id: event.pointerId, x: event.clientX, y: event.clientY, dragging: false };
  });
  log.addEventListener('pointermove', event => {
    if (timeSwipe?.id !== event.pointerId) return;
    const left = timeSwipe.x - event.clientX;
    const vertical = Math.abs(timeSwipe.y - event.clientY);
    if (!timeSwipe.dragging) {
      if (Math.max(Math.abs(left), vertical) < 7) return;
      if (left <= vertical * 1.25) { timeSwipe = null; return; }
      log.classList.add('dragging-message-times');
      const right = timeColumn.getBoundingClientRect().right;
      for (const bubble of timeColumn.querySelectorAll('.msg[data-clock]')) {
        bubble.style.setProperty('--message-clock-gap', (right - bubble.getBoundingClientRect().right) + 'px');
      }
      timeSwipe.dragging = true;
      log.setPointerCapture(event.pointerId);
    }
    const travel = Math.max(0, left - 7);
    const stretch = Math.max(0, travel - 44);
    const shift = Math.min(44, travel) + 12 * stretch / (stretch + 32);
    log.style.setProperty('--message-clock-shift', shift + 'px');
    log.style.setProperty('--message-clock-opacity', Math.min(1, travel / 30));
  });
  function finishTimeSwipe(event) {
    if (timeSwipe?.id !== event.pointerId) return;
    if (timeSwipe.dragging) {
      log.classList.remove('dragging-message-times');
      log.style.removeProperty('--message-clock-shift');
      log.style.removeProperty('--message-clock-opacity');
    }
    timeSwipe = null;
  }
  window.addEventListener('pointerup', finishTimeSwipe);
  window.addEventListener('pointercancel', finishTimeSwipe);

  const viewport = window.visualViewport;
  if (viewport) {
    const root = document.documentElement;
    const iosStandalone = navigator.standalone === true;
    root.classList.toggle("phone-standalone", iosStandalone);
    let frame = 0, layoutWidth = window.innerWidth, restingHeight = window.innerHeight;
    const syncViewport = () => {
      if (frame) return;
      frame = requestAnimationFrame(() => {
        frame = 0;
        if (Math.abs(window.innerWidth - layoutWidth) > 60) {
          layoutWidth = window.innerWidth;
          restingHeight = window.innerHeight;
        }
        restingHeight = Math.max(restingHeight, window.innerHeight);
        const focused = document.activeElement === draft;
        const atNormalScale = Math.abs(viewport.scale - 1) < .01;
        const keyboard = focused && atNormalScale && restingHeight - viewport.height > 100;
        const wasOpen = root.classList.contains('phone-keyboard-open');
        if (keyboard) dismissedKeyboard = false;
        else if (wasOpen && focused && atNormalScale) dismissedKeyboard = true;
        const followingBottom = log && log.clientHeight > 0 &&
          log.scrollHeight - log.scrollTop - log.clientHeight < 80;
        if (keyboard) {
          root.style.setProperty('--phone-viewport-height', Math.round(viewport.height) + 'px');
          root.style.setProperty('--phone-viewport-top', Math.round(Math.max(0, viewport.offsetTop)) + 'px');
        } else {
          root.style.removeProperty('--phone-viewport-height');
          root.style.removeProperty('--phone-viewport-top');
          if (iosStandalone && Math.abs(viewport.scale - 1) < .01) {
            // WebKit #313800: some Home Screen apps already have an OS-drawn bottom strip.
            const style = getComputedStyle(root);
            const safeTop = parseFloat(style.getPropertyValue('--phone-safe-top'));
            const safeBottom = parseFloat(style.getPropertyValue('--phone-safe-bottom'));
            const reserved = screen.height - window.innerHeight;
            const shellAlreadyCovers = document.body.getBoundingClientRect().height >= screen.height - 2;
            const alreadyInset = !shellAlreadyCovers && Math.abs(screen.width - window.innerWidth) <= 2 &&
              Math.abs(viewport.height - window.innerHeight) <= 2 && viewport.offsetTop <= 1 &&
              safeBottom > 0 && safeTop > safeBottom && Math.abs(reserved - safeTop) <= 2;
            root.style.setProperty('--phone-system-bottom', alreadyInset ? safeBottom + 'px' : '0px');
          }
        }
        root.classList.toggle('phone-keyboard-open', keyboard);
        if (wasOpen !== keyboard) composerVisibilityChanged();
        if (wasOpen && !keyboard && window.scrollY) window.scrollTo(0, 0);
        // Keep the last bubble by the composer when resizing, but never pull someone out of older messages.
        if (followingBottom && (wasOpen || keyboard)) log.scrollTop = log.scrollHeight;
      });
    };
    viewport.addEventListener('resize', syncViewport);
    viewport.addEventListener('scroll', syncViewport, {passive: true});
    draft.addEventListener('focus', syncViewport);
    draft.addEventListener('blur', syncViewport);
    syncViewport();
  }

  const apps = document.getElementById('mobile-apps');
  const navigation = document.getElementById('mobile-navigation');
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
      const { ok, data } = await request('/mobile/ui-styles.json', null, 4000);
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

  const avatar = document.querySelector('#avatar-change img.peter-avatar');
  const headerAvatar = document.querySelector('.mobile-header-avatar');
  const syncAvatar = () => { headerAvatar.src = avatar.getAttribute('src') || 'assets/pep.png'; };
  new MutationObserver(syncAvatar).observe(avatar, { attributes: true, attributeFilter: ['src'] });
  syncAvatar();
  const closeApps = () => {
    document.documentElement.classList.remove('mobile-apps-open');
    apps.setAttribute('aria-expanded', 'false');
    apps.setAttribute('aria-label', '打开应用');
  };
  apps.addEventListener('click', () => {
    const open = document.documentElement.classList.toggle('mobile-apps-open');
    apps.setAttribute('aria-expanded', String(open));
    apps.setAttribute('aria-label', open ? '关闭应用' : '打开应用');
  });
  navigation.querySelectorAll('.nav-item').forEach(button => button.addEventListener('click', closeApps));
  document.getElementById('mobile-settings').addEventListener('click', () => {
    navigation.querySelector('[data-page="more"]').click();
    closeApps();
  });
  document.addEventListener('keydown', event => { if (event.key === 'Escape') closeApps(); });
}

if (document.documentElement.classList.contains('mobile')) {
  const panel = document.querySelector('#phone-web-push');
  const toggle = document.querySelector('#phone-push-toggle');
  const status = document.querySelector('#phone-push-status');
  const openPushRoute = route => {
    if (typeof route !== 'string') return;
    const approval = route.match(/^approval(?:=([a-f0-9]{12}|live-\d+))?$/);
    if (approval) window.veilApprovalsNotify?.openChat(approval[1]);
    else if (route === 'chat') (window.veilSetPage || window.setPage)?.('chat');
  };
  const openFromNotification = () => {
    const url = new URL(location.href);
    const route = url.searchParams.get('from_push') || url.hash.replace(/^#push-/, '');
    if (!route) return;
    openPushRoute(route);
    url.searchParams.delete('from_push');
    if (url.hash.startsWith('#push-')) url.hash = '';
    history.replaceState(null, '', url.pathname + url.search + url.hash);
  };
  addEventListener('DOMContentLoaded', openFromNotification, { once: true });
  addEventListener('hashchange', openFromNotification);
  navigator.serviceWorker?.addEventListener('message', event => {
    if (event.data?.type === 'veil-push-open') openPushRoute(event.data.route);
  });
  if (panel) {
    const showStatus = message => {
      status.textContent = message;
      status.hidden = !message;
    };
    panel.hidden = false;
    const changeIcon = document.querySelector('#phone-icon-change');
    const iconStatus = document.querySelector('#phone-icon-status');
    if (changeIcon) changeIcon.onclick = async () => {
      changeIcon.disabled = true;
      let url;
      try {
        const selected = await window.veilDesktop.chooseBackground();
        if (!selected) return;
        url = URL.createObjectURL(selected.file);
        const saved = await window.chooseWallpaperCrop(url, {width: 1, height: 1, label: '图标'}, async dataUrl => {
          const result = await window.veilDesktop.request('/api/mobile/notification-icon', {data: dataUrl.split(',')[1]});
          if (!result.ok) throw new Error('图标没保存，请重试。');
        });
        if (saved) {
          iconStatus.textContent = '图标已保存。要换主屏幕图标，请回 Safari 重新添加。';
          iconStatus.hidden = false;
        }
      } catch (error) {
        iconStatus.textContent = error.message;
        iconStatus.hidden = false;
      } finally {
        if (url) URL.revokeObjectURL(url);
        changeIcon.disabled = false;
      }
    };
    toggle.disabled = true;
    if (!isSecureContext || !('serviceWorker' in navigator) || !('PushManager' in window)) {
      showStatus('请用受信任的 HTTPS 手机入口。');
    } else if (!matchMedia('(display-mode: standalone)').matches && !navigator.standalone) {
      showStatus('请从 iPhone 主屏幕上的网页图标进入，再开启通知。');
    } else {
      (async () => {
        const api = window.veilDesktop.request;
        const setup = await api('/api/mobile/push');
        if (!setup.ok) throw new Error(setup.data.error || '读不到网页通知设置。');
        await navigator.serviceWorker.register('/mobile/mobile-push-sw.js');
        const registration = await navigator.serviceWorker.ready;
        const encoded = setup.data.public_key.replace(/-/g, '+').replace(/_/g, '/');
        const key = Uint8Array.from(atob(encoded.padEnd(Math.ceil(encoded.length / 4) * 4, '=')), c => c.charCodeAt(0));
        let subscription = await registration.pushManager.getSubscription();
        const applicationKey = subscription?.options.applicationServerKey;
        const storedKey = applicationKey && new Uint8Array(applicationKey);
        if (subscription && (!setup.data.subscribed || !storedKey || storedKey.length !== key.length ||
            !storedKey.every((value, index) => value === key[index]))) {
          await subscription.unsubscribe();
          subscription = null;
        }
        const localBinding = subscription
          ? Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(subscription.endpoint))),
            value => value.toString(16).padStart(2, '0')).join('')
          : null;
        let enabled = Boolean(localBinding && localBinding === setup.data.binding && Notification.permission === 'granted');
        if (setup.data.subscribed && !enabled) showStatus('这台手机未接收通知，可在这里开启。');
        const rememberLaunch = async () => {
          const launch = new URL('/mobile/', location.origin);
          launch.searchParams.set('t', new URLSearchParams(location.search).get('t') || '');
          await (await caches.open('veil-phone-push')).put('/mobile/push-launch', new Response(launch.href));
        };
        if (enabled) await rememberLaunch();
        if (window.veilMobile) window.veilMobile.pushBinding = enabled ? localBinding : null;
        const render = () => {
          toggle.disabled = false;
          toggle.checked = enabled;
        };
        toggle.onchange = async () => {
          toggle.disabled = true;
          try {
            if (!enabled) {
              if (Notification.permission !== 'granted' && await Notification.requestPermission() !== 'granted')
                throw new Error('没有获得通知权限。');
              subscription ||= await registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
              await rememberLaunch();
            }
            const next = await api('/api/mobile/push', { subscription: enabled ? null : subscription.toJSON() });
            if (!next.ok) throw new Error(next.data.error || '通知设置没保存。');
            enabled = !enabled;
            if (window.veilMobile) window.veilMobile.pushBinding = enabled ? next.data.binding : null;
            if (!enabled) {
              await caches.delete('veil-phone-push');
              await subscription?.unsubscribe();
              subscription = null;
            }
            showStatus('');
          } catch (error) {
            showStatus(Notification.permission === 'denied'
              ? 'iPhone 未允许通知，请到系统设置打开。' : error.message);
          } finally { render(); }
        };
        render();
      })().catch(error => { showStatus(error.message); });
    }
  }
}
