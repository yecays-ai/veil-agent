// Unified bidirectional interaction awareness UI: mirrored reactions, character favorites, voice receipts, draft cancel.
(function () {
  const QUICK_EMOJIS = ['❤️', '😂', '🥺', '😡', '👍', '🫂'];
  const reportedPartial = new Set();
  const reportedTranscript = new Set();
  let hadDraft = false;
  let draftSentRecently = false;
  let cancelTimer = null;

  function parseReactions(node) {
    try {
      const parsed = JSON.parse(node.dataset.reactions || '{}');
      return parsed && typeof parsed === 'object' ? parsed : {};
    } catch (_) {
      return {};
    }
  }

  async function sendReaction(messageId, emoji) {
    if (!messageId || typeof api !== 'function') return;
    try {
      const response = await api('/api/message/action', { action: 'react', message_id: messageId, emoji: emoji || '' });
      const data = await response.json();
      if (!response.ok || !data.ok) throw new Error(data.error || data.message || '表情回应失败');
      const node = typeof findMessageBubble === 'function' ? findMessageBubble(messageId) : null;
      if (node && data.reactions) renderReactions(node, data.reactions);
    } catch (err) {
      if (typeof notify === 'function') notify(err.message || '表情回应失败', 'error');
    }
  }

  function renderReactions(node, reactions) {
    if (!node) return;
    const clean = {};
    if (reactions && typeof reactions === 'object') {
      for (const actor of ['user', 'character']) {
        if (typeof reactions[actor] === 'string' && reactions[actor].trim()) {
          clean[actor] = reactions[actor].trim();
        }
      }
    }
    node.dataset.reactions = JSON.stringify(clean);
    let tray = node.querySelector(':scope > .msg-reactions');
    const entries = Object.entries(clean);
    if (!entries.length || node.classList.contains('recalled')) {
      if (tray) tray.remove();
      node.classList.remove('has-reactions');
      return;
    }
    if (!tray) {
      tray = document.createElement('div');
      tray.className = 'msg-reactions';
      node.appendChild(tray);
    }
    node.classList.add('has-reactions');
    const grouped = new Map();
    for (const [actor, emoji] of entries) {
      if (!grouped.has(emoji)) grouped.set(emoji, []);
      grouped.get(emoji).push(actor);
    }
    const charLabel = typeof characterName === 'function' ? characterName() : '对方';
    tray.replaceChildren();
    for (const [emoji, actors] of grouped.entries()) {
      const pill = document.createElement('button');
      pill.type = 'button';
      pill.className = 'msg-reaction-pill' + (actors.includes('user') ? ' is-mine' : '');
      const who = actors.map(a => (a === 'user' ? '你' : charLabel)).join('、');
      pill.title = `${who} 贴了 ${emoji}`;
      pill.setAttribute('aria-label', pill.title);
      const glyph = document.createElement('span');
      glyph.className = 'msg-reaction-emoji';
      glyph.textContent = emoji;
      pill.appendChild(glyph);
      // Only show count when > 1; a single reaction looks like a subtle sticker.
      if (actors.length > 1) {
        const count = document.createElement('span');
        count.className = 'msg-reaction-count';
        count.textContent = String(actors.length);
        pill.appendChild(count);
      }
      pill.onclick = ev => {
        ev.stopPropagation();
        const mid = node.dataset.messageId;
        if (!mid) return;
        const next = actors.includes('user') ? '' : emoji;
        void sendReaction(mid, next);
      };
      tray.appendChild(pill);
    }
  }

  function updateCharacterFavorite(node, fav) {
    if (!node) return;
    const on = fav === true;
    node.dataset.characterFavorite = String(on);
    node.classList.toggle('is-character-favorite', on);
    let badge = node.querySelector(':scope > .msg-char-favorite');
    if (on && !badge) {
      badge = document.createElement('span');
      badge.className = 'msg-char-favorite';
      const label = (typeof characterName === 'function' ? characterName() : '对方') + '收藏了这条消息';
      badge.title = label;
      badge.setAttribute('aria-label', label);
      badge.innerHTML = typeof window.veilIcon === 'function' ? window.veilIcon('heart', 12) : '♥';
      node.appendChild(badge);
    } else if (!on && badge) {
      badge.remove();
    }
  }

  function watchMenuPosition(log, node, selected, menu, closeMenu, reactionBar) {
    const position = () => {
      if (!node.isConnected) return closeMenu();
      const area = log.getBoundingClientRect(), bubble = node.getBoundingClientRect();
      const width = menu.offsetWidth, height = menu.offsetHeight, margin = 8, gap = 9;
      if (reactionBar) {
        positionPhoneReactionMenu(area, bubble, selected, menu, reactionBar, closeMenu);
        return;
      }
      const visibleTop = Math.max(area.top,bubble.top);
      selected.style.left = bubble.left + 'px';
      selected.style.top = visibleTop + 'px';
      selected.style.width = bubble.width + 'px';
      selected.style.maxHeight = Math.max(0,Math.min(bubble.bottom,area.bottom)-visibleTop) + 'px';
      const left = Math.max(area.left+margin,Math.min((bubble.left+bubble.right-width)/2,area.right-margin-width));
      const below = area.bottom-margin-(bubble.bottom+gap), above = bubble.top-gap-area.top-margin;
      const available = Math.max(0,area.bottom-area.top-2*margin);
      const panelHeight = Math.min(height,available);
      const top = height<=below || (height>above && below>=above) ? bubble.bottom+gap : bubble.top-gap-panelHeight;
      menu.style.maxHeight = available + 'px';
      menu.style.overflowY = 'auto';
      menu.style.left = left + 'px';
      menu.style.top = Math.max(area.top+margin,Math.min(top,area.bottom-margin-panelHeight)) + 'px';
    };
    const viewport = window.visualViewport;
    window.addEventListener('resize',position);
    window.addEventListener('scroll',position,true);
    viewport?.addEventListener('resize',position);
    viewport?.addEventListener('scroll',position);
    position();
    return () => {
      window.removeEventListener('resize',position);
      window.removeEventListener('scroll',position,true);
      viewport?.removeEventListener('resize',position);
      viewport?.removeEventListener('scroll',position);
    };
  }

  function positionPhoneReactionMenu(area, bubble, selected, menu, bar, closeMenu) {
    const margin = 8, gap = 8, safeTop = area.top + margin, safeBottom = area.bottom - margin;
    if (bar.style.top && (bubble.bottom <= area.top || bubble.top >= area.bottom)) return closeMenu();

    const align = (width, rightAligned) => Math.max(area.left + margin,
      Math.min(rightAligned ? bubble.right - width : bubble.left, area.right - margin - width));
    const rightAligned = selected.classList.contains('user');
    const minTop = safeTop + bar.offsetHeight + gap;
    // Keep room for the lower actions even when the selected message fills the screen.
    const usable = Math.max(0, safeBottom - minTop - gap);
    const menuHeight = Math.min(menu.scrollHeight + 2, Math.max(usable * .38, usable - bubble.height));
    const bubbleRoom = Math.max(0, safeBottom - minTop - menuHeight - gap);
    const height = Math.min(bubble.height, bubbleRoom);
    const top = Math.max(minTop, Math.min(bubble.top, safeBottom - menuHeight - gap - height));
    selected.style.left = bubble.left + 'px';
    selected.style.top = top + 'px';
    selected.style.width = bubble.width + 'px';
    selected.style.maxHeight = height + 'px';
    selected.style.overflow = height < bubble.height ? 'hidden' : 'visible';
    bar.style.left = align(bar.offsetWidth, rightAligned) + 'px';
    bar.style.top = (top - gap - bar.offsetHeight) + 'px';
    menu.style.left = align(menu.offsetWidth, rightAligned) + 'px';
    menu.style.top = (top + height + gap) + 'px';
    menu.style.maxHeight = Math.max(0, menuHeight) + 'px';
    menu.style.overflowY = 'auto';
  }

  function buildReactionBar(node, closeMenu, mobile = false) {
    const mid = node?.dataset?.messageId;
    if (!mid) return null;
    const mine = parseReactions(node).user || '';
    const bar = document.createElement('div');
    bar.className = 'chat-reaction-bar';
    bar.setAttribute('role', 'group');
    bar.setAttribute('aria-label', '快速表情回应');

    const appendButtons = list => {
      for (const emoji of list) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'chat-reaction-choice' + (mine === emoji ? ' active' : '');
        btn.textContent = emoji;
        btn.setAttribute('aria-label', mine === emoji ? `取消 ${emoji}` : `贴上 ${emoji}`);
        btn.onclick = ev => {
          ev.stopPropagation();
          if (typeof closeMenu === 'function') closeMenu();
          void sendReaction(mid, mine === emoji ? '' : emoji);
        };
        bar.appendChild(btn);
      }
    };

    appendButtons(QUICK_EMOJIS);
    const more = document.createElement('button');
    more.type = 'button';
    more.className = 'chat-reaction-choice chat-reaction-more';
    if (mobile) more.innerHTML = window.veilIcon('smile', 21);
    else more.textContent = '➕';
    more.setAttribute('aria-label', '更多表情');
    more.onclick = ev => {
      ev.stopPropagation();
      closeMenu();
      openReactionPicker(node, emoji => sendReaction(mid, mine === emoji ? '' : emoji));
    };
    bar.appendChild(more);
    return bar;
  }

  const graphemes = Intl.Segmenter && new Intl.Segmenter(undefined, {granularity: 'grapheme'});
  const splitEmoji = text => graphemes ? Array.from(graphemes.segment(text), item => item.segment) : Array.from(text);
  const isOneEmoji = text => splitEmoji(text).length === 1 && [...text].length <= 16
    && /[\p{Extended_Pictographic}\p{Regional_Indicator}\u20e3]/u.test(text);

  function openReactionPicker(node, choose) {
    const dialog = document.createElement('dialog');
    dialog.className = 'chat-emoji-picker';
    dialog.setAttribute('aria-label', '选择表情回应');
    const controls = document.createElement('header');
    const category = document.createElement('select');
    category.setAttribute('aria-label', '表情分类');
    const close = document.createElement('button');
    close.type = 'button'; close.textContent = '关闭';
    close.onclick = () => dialog.close();
    controls.append(category, close);
    const grid = document.createElement('div');
    grid.className = 'chat-emoji-grid';
    const custom = document.createElement('form');
    const input = document.createElement('input');
    input.placeholder = '也可以用键盘选一个 emoji';
    input.setAttribute('aria-label', input.placeholder);
    input.required = true;
    const submit = document.createElement('button');
    submit.textContent = '贴上';
    custom.append(input, submit);
    const apply = emoji => {
      dialog.close();
      void choose(emoji);
    };
    custom.onsubmit = event => {
      event.preventDefault();
      const emoji = input.value.trim();
      if (!isOneEmoji(emoji)) {
        input.setCustomValidity('请选择一个 emoji');
        input.reportValidity();
        return;
      }
      apply(emoji);
    };
    input.oninput = () => input.setCustomValidity('');
    const groups = window.VEIL_EMOJI;
    groups.forEach(([label], index) => category.add(new Option(label, String(index))));
    const render = () => {
      grid.replaceChildren(...groups[Number(category.value)][1].map(([emoji, label]) => {
        const button = document.createElement('button');
        button.type = 'button'; button.textContent = emoji;
        button.setAttribute('aria-label', label); button.onclick = () => apply(emoji);
        return button;
      }));
      grid.scrollTop = 0;
    };
    category.onchange = render;
    dialog.addEventListener('close', () => { dialog.remove(); node.focus({preventScroll:true}); }, {once:true});
    dialog.append(controls, grid, custom);
    document.body.append(dialog);
    render();
    dialog.showModal();
  }

  async function reportVoiceState(messageId, state) {
    if (!messageId || typeof api !== 'function') return;
    if (state === 'played_partial') {
      if (reportedPartial.has(messageId)) return;
      reportedPartial.add(messageId);
    } else if (state === 'transcript_viewed') {
      if (reportedTranscript.has(messageId)) return;
      reportedTranscript.add(messageId);
    }
    try {
      const response = await api('/api/message/action', { action: 'voice_state', message_id: messageId, state });
      if (!response.ok) throw new Error('Voice receipt not saved');
    } catch (_) {
      if (state === 'played_partial') reportedPartial.delete(messageId);
      if (state === 'transcript_viewed') reportedTranscript.delete(messageId);
    }
  }

  function markDraftSent() {
    draftSentRecently = true;
    hadDraft = false;
    if (cancelTimer) {
      clearTimeout(cancelTimer);
      cancelTimer = null;
    }
    setTimeout(() => { draftSentRecently = false; }, 1500);
  }

  function trackDraftInput(inputEl) {
    if (!inputEl || inputEl.dataset.cancelTracked) return;
    inputEl.dataset.cancelTracked = '1';
    inputEl.addEventListener('input', () => {
      const hasText = inputEl.value.trim().length > 0;
      if (hasText) {
        hadDraft = true;
        if (cancelTimer) {
          clearTimeout(cancelTimer);
          cancelTimer = null;
        }
        return;
      }
      if (hadDraft && !draftSentRecently) {
        hadDraft = false;
        if (cancelTimer) clearTimeout(cancelTimer);
        cancelTimer = setTimeout(() => {
          cancelTimer = null;
          if (!inputEl.value.trim() && !draftSentRecently && typeof api === 'function') {
            const payload = { composing: false, cancelled: true };
            if (typeof composingClientId === 'string' && composingClientId) payload.client_id = composingClientId;
            api('/api/composing', payload).catch(() => {});
          }
        }, 1200);
      }
    });
  }

  function handleInteractionNotice(e) {
    if (e && e.kind === 'interaction_notice' && e.text && typeof notify === 'function') {
      notify(e.text, 'notice', e.id);
      return true;
    }
    return false;
  }

  function applyMessageUpdate(e, helpers) {
    const node = helpers.findMessageBubble(e.message_id);
    if (!node) return;
    if (e.edited === true && typeof e.text === 'string') {
      const head = node.querySelector(':scope > .msg-assistant-head');
      node.dataset.messageText = e.text;
      node.replaceChildren();
      node.classList.remove('sticker-msg');
      if (!helpers.stickerBubble(node, e.text)) node.innerHTML = helpers.render(e.text);
      if (head) node.prepend(head);
      helpers.updateFavoriteBadge(node, node.dataset.favorite === 'true');
      updateCharacterFavorite(node, node.dataset.characterFavorite === 'true');
      renderReactions(node, parseReactions(node));
      helpers.drawMessageQuote(node);
      if (!e.virtual_card) helpers.queueBubbleTranslation(node, e.text);
      helpers.refreshMessageQuotes(e.message_id, e.text);
    }
    if (e.virtual_card) {
      if (typeof e.text === 'string' && e.text) node.dataset.messageText = e.text;
      helpers.renderVirtualCard(node, e.virtual_card);
    }
    if (typeof e.favorite === 'boolean') helpers.updateFavoriteBadge(node, e.favorite);
    if (typeof e.character_favorite === 'boolean') updateCharacterFavorite(node, e.character_favorite);
    if (e.reactions && typeof e.reactions === 'object') renderReactions(node, e.reactions);
  }

  const ACTIVITY_KEY = 'veil-show-interaction-activity';
  const activityToggle = document.getElementById?.('show-interaction-activity');
  if (activityToggle) {
    const setActivityVisibility = enabled => {
      activityToggle.checked = enabled;
      document.documentElement.classList.toggle('show-interaction-activity', enabled);
    };
    let initial = false;
    try { initial = localStorage.getItem(ACTIVITY_KEY) === 'true'; } catch (_) {}
    setActivityVisibility(initial);
    activityToggle.addEventListener('change', () => {
      const enabled = activityToggle.checked;
      try { localStorage.setItem(ACTIVITY_KEY, String(enabled)); } catch (_) {}
      setActivityVisibility(enabled);
    });
    window.addEventListener?.('storage', event => {
      if (event.key === ACTIVITY_KEY) setActivityVisibility(event.newValue === 'true');
    });
  }

  function activityLine(event) {
    const row = document.createElement('p');
    row.className = 'chat-interaction-activity';
    const icon = document.createElement('span');
    icon.className = 'chat-interaction-icon';
    icon.setAttribute('aria-hidden', 'true');
    icon.innerHTML = typeof window.veilIcon === 'function' ? window.veilIcon('info', 14) : 'i';
    const time = document.createElement('time');
    const stamp = new Date(event.time);
    if (Number.isFinite(stamp.getTime())) {
      time.dateTime = event.time;
      const date = stamp.toDateString() === new Date().toDateString() ? {} : { month: 'numeric', day: 'numeric' };
      time.textContent = stamp.toLocaleString([], { ...date, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
    }
    const detail = document.createElement('span');
    const text = document.createElement('span');
    text.textContent = event.text;
    detail.className = 'chat-interaction-pill';
    detail.append(icon, text);
    row.append(time, detail);
    return row;
  }

  window.veilInteractions = {
    splitEmoji, isOneEmoji,
    activityLine,
    applyMessageUpdate,
    renderReactions,
    updateCharacterFavorite,
    buildReactionBar,
    watchMenuPosition,
    sendReaction,
    reportVoiceState,
    markDraftSent,
    trackDraftInput,
    handleInteractionNotice,
  };
})();
