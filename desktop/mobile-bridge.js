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
  const token = new URLSearchParams(location.search).get('t') || '';
  const request = async (path, body, timeoutMs = 30000) => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), Math.max(1000, Math.min(120000, timeoutMs)));
    try {
      const response = await fetch(path, {
        method: body ? 'POST' : 'GET',
        headers: { 'X-Token': token, ...(body ? { 'Content-Type': 'application/json' } : {}) },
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
  const no = () => Promise.resolve(false);
  const listen = () => {};
  const fileUrl = (kind, name, pattern) => {
    if (typeof name !== 'string' || name.includes('..') || !pattern.test(name))
      return Promise.reject(new Error('无效的文件名。'));
    return Promise.resolve(`/${kind}/${encodeURIComponent(name)}?t=${encodeURIComponent(token)}`);
  };
  const jpegBackground = async file => {
    if ((file.type && !file.type.startsWith('image/')) || file.size > 25 * 1024 * 1024)
      throw new Error('请选择小于 25 MB 的图片。');
    const url = URL.createObjectURL(file);
    const photo = new Image();
    try {
      await new Promise((resolve, reject) => {
        photo.onload = resolve;
        photo.onerror = () => reject(new Error('这张图片无法打开，请换一张。'));
        photo.src = url;
      });
    } finally { URL.revokeObjectURL(url); }
    const width = photo.naturalWidth, height = photo.naturalHeight;
    if (!width || !height || width * height > 40_000_000) throw new Error('图片尺寸过大。');
    const scale = Math.min(1, 2048 / Math.max(width, height));
    const canvas = document.createElement('canvas');
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
    const context = canvas.getContext('2d');
    context.fillStyle = '#fff';
    context.fillRect(0, 0, canvas.width, canvas.height);
    context.drawImage(photo, 0, 0, canvas.width, canvas.height);
    let blob;
    for (const quality of [.86, .72, .58, .44]) {
      blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', quality));
      if (blob && blob.size <= 5 * 1024 * 1024) break;
    }
    if (!blob || blob.size > 5 * 1024 * 1024) throw new Error('背景图片压缩后仍过大。');
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result));
      reader.onerror = () => reject(new Error('背景图片读取失败。'));
      reader.readAsDataURL(blob);
    });
  };
  const chooseBackground = () => new Promise((resolve, reject) => {
    const input = document.createElement('input');
    input.type = 'file';
    input.accept = 'image/*';
    input.style.cssText = 'position:fixed;left:-9999px';
    document.body.append(input);
    const done = (value, error) => { input.remove(); error ? reject(error) : resolve(value); };
    input.addEventListener('cancel', () => done(null), { once: true });
    input.onchange = async () => {
      const file = input.files?.[0];
      if (!file) { done(null); return; }
      try {
        const dataUrl = await jpegBackground(file);
        const result = await request('/api/mobile/background', { data: dataUrl.split(',')[1] }, 120000);
        if (!result.ok) throw new Error(result.data.error || '背景图片保存失败。');
        done({ name: file.name, dataUrl });
      } catch (error) { done(null, error); }
    };
    input.click();
  });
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
    chooseFolder: no, chooseBackground,
    clearBackground: async () => (await request('/api/mobile/background', { clear: true })).ok,
    getBackground: async () => (await request('/api/mobile/background')).data.dataUrl || null,
    // Mobile custom CSS uses the shared browser storage, not a desktop file.
    petSize: () => Promise.resolve(null), setPetSize: no,
    getVisualTheme: () => Promise.resolve(null), saveTheme: no,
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

  const viewport = window.visualViewport;
  if (viewport) {
    const root = document.documentElement;
    const log = document.getElementById('log');
    const iosStandalone = navigator.standalone === true;
    let frame = 0;
    const syncViewport = () => {
      if (frame) return;
      frame = requestAnimationFrame(() => {
        frame = 0;
        const keyboard = document.activeElement === draft && Math.abs(viewport.scale - 1) < .01
          && window.innerHeight - viewport.height > 100;
        const wasOpen = root.classList.contains('phone-keyboard-open');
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
            const alreadyInset = Math.abs(screen.width - window.innerWidth) <= 2 &&
              Math.abs(viewport.height - window.innerHeight) <= 2 && viewport.offsetTop <= 1 &&
              safeBottom > 0 && safeTop > safeBottom && Math.abs(reserved - safeTop) <= 2;
            root.style.setProperty('--phone-system-bottom', alreadyInset ? safeBottom + 'px' : '0px');
          }
        }
        root.classList.toggle('phone-keyboard-open', keyboard);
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
