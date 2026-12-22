
/* Peter page. Loads and saves the persona, background, learned context and Lan's persona. */
(function () {
  var $p = function (id) { return document.getElementById(id); };
  var state = null, dirty = new Set(), revisions = {}, queue = Promise.resolve();
  function cardNode(card) {
    var name = (card === 'ongoing' || card === 'relationship')
      ? 'learned' : card;
    return document.querySelector('[data-peter-card="' + name + '"]');
  }
  function token(text) {
    if (!text) return 0;
    var ascii = 0;
    for (let i = 0; i < text.length; i++) if (text.charCodeAt(i) < 128) ascii++;
    return Math.ceil(ascii / 4 + (text.length - ascii));
  }
  function count(el, text, limit) {
    if (!el) return;
    text = text || '';
    var bytes = new TextEncoder().encode(text).length;
    el.textContent = text.length + ' 字符 · ' + bytes + ' 字节 · 约 ' + token(text) + ' tokens' + (limit ? ' / ' + limit + ' 字节' : '');
  }
  function shortTime(value) {
    if (!value) return '';
    var date = new Date(value);
    if (isNaN(date.getTime())) return String(value);
    return (date.getMonth() + 1) + '月' + date.getDate() + '日 ' + String(date.getHours()).padStart(2, '0') + ':' + String(date.getMinutes()).padStart(2, '0');
  }
  function showError(message) {
    var box = $p('peter-learned-error');
    if (!box) return;
    box.hidden = !message;
    box.textContent = message || '';
  }
  function mark(card) {
    dirty.add(card);
    revisions[card] = (revisions[card] || 0) + 1;
    var node = cardNode(card);
    if (node) node.classList.add('peter-dirty');
  }
  function unmark(card) {
    if (dirty.has(card)) return;
    var node = cardNode(card);
    if (node) node.classList.remove('peter-dirty');
  }
  async function request(body) {
    var result = await window.veilDesktop.request('/api/peter-page', body, 30000);
    if (!result.ok) {
      var message = result.data && result.data.error ? result.data.error : '保存失败（' + result.status + '）';
      throw new Error(message);
    }
    return result.data;
  }
  function fillVersions(select, versions) {
    if (!select) return;
    select.replaceChildren(new Option('历史版本', ''));
    var list = versions || [];
    for (let i = 0; i < list.length; i++) select.append(new Option(shortTime(list[i].time), list[i].name));
  }
  const collections = {
    ongoing: {open: item => ['active', 'uncertain'].includes(item.status),
      placeholder: '现在还没过去的事…', empty: '还没有进行中的事。', status: 'active', meta: ongoingMeta,
      statuses: [['active', '进行中'], ['uncertain', '尚不确定'], ['completed', '已完成']]},
    relationship: {open: item => item.status !== 'outdated',
      placeholder: '现在成立的关系共识、边界或习惯…', empty: '还没有当前有效的记录。', status: 'confirmed', meta: relationshipMeta,
      statuses: [['confirmed', '已确认'], ['uncertain', '还没确认'], ['outdated', '已不再适用']]},
  };
  function action(label, run) {
    const button = veilElement('button', '', label);
    button.type = 'button';
    button.onclick = () => run(button);
    return button;
  }
  function itemRow(card, item, closed, meta) {
    const row = veilElement('div', 'peter-ongoing-item' + (closed ? ' peter-done-item' : ''));
    const body = veilElement(closed ? 'p' : 'textarea', closed ? 'peter-done-text' : '', closed ? item.text || '' : undefined);
    if (!closed) {
      body.value = item.text || '';
      body.placeholder = collections[card].placeholder;
      body.oninput = () => { item.text = body.value; mark(card); };
    }
    meta.append(action('删除', button => removeItem(card, item, button)));
    row.append(body, meta);
    return row;
  }
  function renderItems(card) {
    const box = $p('peter-' + card), learned = state?.learned;
    if (!box || !learned) return;
    const rule = collections[card], items = (learned[card] ||= {updated_at: ''}).items || [];
    const current = items.filter(rule.open);
    box.replaceChildren(...current.map(item => itemRow(card, item, false, rule.meta(item))));
    if (!current.length) box.append(veilElement('p', 'muted', rule.empty));
    $p('peter-' + card + '-count').textContent = current.length + ' 条';
    const ongoing = card === 'ongoing';
    const older = items.filter(item => item.status === (ongoing ? 'completed' : 'outdated'));
    const past = ongoing ? $p('peter-ongoing-done-list') : box;
    if (ongoing) {
      $p('peter-ongoing-done').hidden = !older.length;
      $p('peter-ongoing-done-count').textContent = older.length ? `${older.length} 条` : '';
      past.replaceChildren();
    }
    for (const item of older) {
      const meta = ongoing ? veilElement('div', 'peter-ongoing-meta') : rule.meta(item);
      if (ongoing) meta.append(veilElement('span', '', item.completed_at ? `已完成 ${shortTime(item.completed_at)}` : '已完成'),
        action('重开', async () => {
          const completed = item.completed_at;
          item.status = 'active';
          delete item.completed_at;
          renderItems(card);
          mark(card);
          if (await save(card) === false) {
            item.status = 'completed';
            item.completed_at = completed;
            renderItems(card);
          }
        }));
      past.append(itemRow(card, item, true, meta));
    }
    if (!ongoing && older.length) box.append(veilElement('p', 'muted',
      `以前成立、现在不再适用 ${older.length} 条（只留作经过，不再带给他）`));
  }
  function statusSelect(card, item) {
    const status = veilElement('select'), rule = collections[card];
    status.replaceChildren(...rule.statuses.map(([value, label]) => new Option(label, value)));
    status.setAttribute('aria-label', '状态');
    status.value = item.status || rule.status;
    status.onchange = () => {
      item.status = status.value;
      mark(card);
      if (card === 'relationship') renderItems(card);
    };
    return status;
  }
  function ongoingMeta(item) {
    const meta = veilElement('div', 'peter-ongoing-meta');
    const sources = veilElement('input');
    sources.value = (item.sources || []).join(', ');
    sources.placeholder = '来源 chat:…, memory:…';
    sources.oninput = () => {
      item.sources = sources.value.split(',').map(source => source.trim()).filter(Boolean);
      mark('ongoing');
    };
    meta.append(statusSelect('ongoing', item), sources);
    return meta;
  }
  function relationshipMeta(item) {
    const meta = veilElement('div', 'peter-ongoing-meta');
    const status = statusSelect('relationship', item);
    var source = document.createElement('span');
    source.textContent = ({ lan: '你确认的', evidence: '有来源可查', peter: '他自己的理解（未确认）' })[item.source] || '';
    if (item.sources && item.sources.length) source.title = '来源：' + item.sources.join('、');
    if (item.stale_ref) {
      var staleTag = document.createElement('span');
      staleTag.className = 'muted';
      staleTag.textContent = ' · 部分引用失效';
      if (item.missing_refs && item.missing_refs.length) staleTag.title = '失效引用：' + item.missing_refs.join(', ');
      source.append(staleTag);
    }
    var lockBtn = document.createElement('button');
    lockBtn.type = 'button';
    lockBtn.textContent = item.locked ? '已锁定（解锁）' : '锁定';
    lockBtn.onclick = async function () {
      item.locked = !item.locked;
      mark('relationship');
      renderItems('relationship');
      await save('relationship');
    };
    meta.append(status, source, lockBtn);
    if (item.status === 'uncertain') {
      var confirmBtn = document.createElement('button');
      confirmBtn.type = 'button';
      confirmBtn.textContent = '确认生效';
      confirmBtn.onclick = async function () {
        confirmBtn.disabled = true;
        try {
          await save('relationship', true, item.id);
        } finally {
          confirmBtn.disabled = false;
        }
      };
      meta.append(confirmBtn);
    } else if (item.status === 'confirmed' && item.stale_ref) {
      var warning = document.createElement('small');
      warning.className = 'muted';
      warning.textContent = '原引用已失效或不完整，不能直接重新确认。请核对内容，更新正文后保存。';
      meta.append(warning);
    }
    if (item.status === 'outdated') {
      var restoreBtn = document.createElement('button');
      restoreBtn.type = 'button';
      restoreBtn.textContent = '恢复为当前';
      restoreBtn.onclick = async function () {
        restoreBtn.disabled = true;
        try {
          var updated = await request({
            action: 'restore_relationship',
            id: item.id,
            expected_updated_at: state.learned.relationship.updated_at,
          });
          render(updated);
          $p('peter-status').textContent = '已恢复';
        } catch (err) {
          showError(err.message);
          restoreBtn.disabled = false;
        }
      };
      meta.append(restoreBtn);
    }
    return meta;
  }
  async function removeItem(card, item, button) {
    if (!button.dataset.armed) {
      button.dataset.armed = '1';
      button.textContent = '再点一次删除';
      setTimeout(() => { delete button.dataset.armed; button.textContent = '删除'; }, 4000);
      return;
    }
    const items = state.learned[card].items, oldIndex = items.indexOf(item), wasDirty = dirty.has(card);
    if (oldIndex < 0) return;
    items.splice(oldIndex, 1);
    mark(card);
    renderItems(card);
    const removedAt = revisions[card];
    if (await save(card) === false) {
      const live = state.learned[card].items;
      if (!live.some(row => row.id === item.id)) live.splice(oldIndex, 0, item);
      if (!wasDirty && revisions[card] === removedAt) dirty.delete(card);
      renderItems(card);
      await load();
      showError('这条没能删除。先核对原来的记录，再重试。');
    }
  }
  function addItem(card) {
    if (!state?.learned?.available) return;
    const block = state.learned[card] ||= {updated_at: ''};
    (block.items ||= []).push({id: 'new-' + (window.crypto?.randomUUID?.() || Math.random().toString(36).slice(2)),
      text: '', status: collections[card].status, ...(card === 'relationship' ? {source: 'user'} : {sources: []})});
    mark(card);
    renderItems(card);
  }
  function renderCounts() {
    for (const field of ['persona', 'background', 'user']) {
      const id = 'peter-' + field;
      $p(id + '-count').textContent = Array.from($p(id).value).length + ' 字';
    }
    var budgets = state?.learned?.budgets;
    var used = budgets?.used_bytes ?? state?.learned?.used_bytes;
    var max = budgets?.max_bytes ?? state?.learned?.max_bytes;
    var sections = Object.entries(budgets?.sections || {}).map(function ([name, item]) {
      return name + ' ' + item.used_bytes + '/' + item.max_bytes + 'B';
    });
    $p('peter-learned-total').textContent = max && used != null
      ? sections.join(' · ') + '（合计 ' + used + ' / ' + max + ' 字节）' : '预算暂无数据';
    var bar = $p('peter-budget-bar');
    if (bar) bar.style.width = Math.min(100, max ? used / max * 100 : 0) + '%';
  }
  function render(data, savedCard, paint = true) {
    const pending = dirty, previous = state;
    for (const card of Object.keys(collections)) {
      const local = previous?.learned?.[card], server = data.learned?.[card];
      if (pending.has(card) && local && data.learned) {
        data.learned[card] = card === savedCard && server ? {...local, updated_at: server.updated_at} : local;
      }
    }
    state = data;
    if (!paint) return;
    var p = data.persona, b = data.background, u = data.user_persona, l = data.learned;
    if (!pending.has('persona')) $p('peter-persona').value = p.text || '';
    count($p('peter-persona-count'), p.text || '', null);
    $p('peter-persona-saved').textContent = p.mtime ? ('保存于 ' + shortTime(p.mtime)) : '每次请求都带';
    fillVersions($p('peter-persona-versions'), p.versions);
    if (!pending.has('background')) $p('peter-background').value = b.text || '';
    count($p('peter-background-count'), b.text || '', null);
    $p('peter-background-saved').textContent = (b.mtime ? ('保存于 ' + shortTime(b.mtime) + ' · ') : '') + '本轮最多带 3 段 / 1,500 字符';
    fillVersions($p('peter-background-versions'), b.versions);
    if (u) {
      if (!pending.has('user')) $p('peter-user').value = u.text || '';
      count($p('peter-user-count'), u.text || '', u.max_bytes);
      $p('peter-user-saved').textContent = (u.mtime ? ('保存于 ' + shortTime(u.mtime) + ' · ') : '') + (u.bytes ? (u.bytes + ' / ' + u.max_bytes + ' 字节') : '');
    }
    if (l && l.available) {
      showError('');
      for (const card of Object.keys(collections)) {
        $p('peter-' + card + '-saved').textContent = shortTime(l[card]?.updated_at);
        if (!pending.has(card)) renderItems(card);
      }
      renderCounts();
    } else {
      showError((l && l.error) || 'Learned Context 暂不可用。');
    }
    var ref = data.identity_reference;
    if (ref && $p('peter-ref-desc')) {
      if (!pending.has('identity_reference')) $p('peter-ref-desc').value = ref.description || '';
      if ($p('peter-ref-saved')) $p('peter-ref-saved').textContent = shortTime(ref.updated_at);
      var prev = $p('peter-ref-preview'), rm = $p('peter-ref-remove');
      if (prev) { prev.hidden = !ref.has_image; prev.src = ref.has_image ? (ref.data_uri || '') : ''; }
      if (rm) rm.hidden = !ref.has_image;
    }
    var nodes = document.querySelectorAll('.peter-card');
    for (let i = 0; i < nodes.length; i++) nodes[i].classList.remove('peter-dirty');
    pending.forEach(function (card) {
      var node = cardNode(card);
      if (node) node.classList.add('peter-dirty');
    });
  }
  function enqueue(job) {
    var next = queue.then(job, job);
    queue = next.then(function () {}, function () {});
    return next;
  }
  function load() { return enqueue(doLoad); }
  function save(card, renderPage, confirmId) {
    const drafts = dirty;
    return enqueue(() => drafts === dirty ? doSave(card, renderPage, confirmId) : undefined);
  }
  async function doLoad() {
    $p('peter-status').textContent = '读取中…';
    try {
      var data = await request({ action: 'load' });
      render(data);
      $p('peter-status').textContent = '已读取';
      return true;
    } catch (error) {
      $p('peter-status').textContent = '';
      showError(error.message);
      return false;
    }
  }
  function payload(card) {
    if (card === 'persona') return { action: 'save_persona', text: $p('peter-persona').value };
    if (card === 'background') return { action: 'save_background', text: $p('peter-background').value };
    if (card === 'user') return { action: 'save_user_persona', text: $p('peter-user').value };
    if (card === 'identity_reference') return { action: 'save_identity_reference', description: $p('peter-ref-desc').value };
    if (Object.hasOwn(collections, card)) {
      const {items = [], updated_at} = state.learned[card];
      return {action: 'save_' + card, items: items.filter(item => item.text?.trim()), expected_updated_at: updated_at};
    }
    return null;
  }
  async function doSave(card, renderPage, confirmId) {
    var body = payload(card);
    if (!body) return false;
    if (confirmId) {
      var target = body.items.find(item => item.id === confirmId);
      if (!target || target.status !== 'uncertain') {
        showError('这条关系已变更，未确认。请重新查看。');
        return false;
      }
      // Leave the on-screen state untouched until the server accepts the write.
      body.items[body.items.indexOf(target)] = { ...target, status: 'confirmed' };
    }
    var revision = revisions[card] || 0;
    $p('peter-status').textContent = '保存中…';
    try {
      var data = await request(body);
      // Only drop the "unsaved" mark if nothing changed while the request was in flight.
      if ((revisions[card] || 0) === revision) {
        dirty.delete(card);
        unmark(card);
      }
      const local = confirmId && dirty.has(card) && state.learned[card].items;
      const index = local ? local.findIndex(item => item.id === confirmId && item.status === 'uncertain') : -1;
      const accepted = index >= 0 && data.learned[card].items.find(item => item.id === confirmId);
      if (accepted) local[index] = {...accepted, text: local[index].text, locked: local[index].locked};
      render(data, card, renderPage !== false);
      if (accepted) renderItems(card);
      $p('peter-status').textContent = '已保存 · ' + new Date().toLocaleTimeString();
      return true;
    } catch (error) {
      $p('peter-status').textContent = '';
      showError(error.message);
      return false;
    }
  }
  async function saveAll() {
    var cards = Array.from(dirty);
    for (let i = 0; i < cards.length; i++) {
      if (!await save(cards[i], false)) return false;
    }
    if (state) render(state);
    return !dirty.size;
  }
  window.peterPageDirty = function () { return dirty.size > 0; };
  window.peterLeaveGuard = function () {
    return new Promise(function (resolve) {
      if (!dirty.size) return resolve('discard');
      const cancel=veilElement('button','','取消'), discard=veilElement('button','','不保存');
      const saveBtn=veilElement('button','','保存');
      const close=openChatDialog({title:'还没保存', content:[veilElement('p','','这次改动要保存吗？')],
        buttons:[cancel,discard,saveBtn], initialFocus:saveBtn, cancelButton:cancel, buttonClass:'tool-row',
        dismissLabel:'取消', onCancel:()=>resolve('cancel')});
      discard.onclick=()=>{dirty=new Set();close();resolve('discard')};
      saveBtn.onclick=async()=>{saveBtn.disabled=true;const ok=await saveAll();close();resolve(ok?'discard':'cancel')};
    });
  };
  window.peterLoadPage = load;
  function bind() {
    var pairs = [
      ['persona', 'peter-persona', 'peter-persona-save'],
      ['background', 'peter-background', 'peter-background-save'],
      ['user', 'peter-user', 'peter-user-save'],
      ['identity_reference', 'peter-ref-desc', 'peter-ref-save']
    ];
    pairs.forEach(function (pair) {
      var node = $p(pair[1]), action = $p(pair[2]);
      if (node) node.oninput = function () { mark(pair[0]); renderCounts(); };
      if (action) action.onclick = function () { save(pair[0]); };
    });
    $p('peter-learned-open').onclick = () => window.veilWorkspace?.go('brain-cognition');
    for (const card of Object.keys(collections)) {
      $p('peter-' + card + '-save').onclick = () => save(card);
      $p('peter-' + card + '-add').onclick = () => addItem(card);
    }
    if ($p('peter-ref-file')) {
      $p('peter-ref-file').onchange = function (ev) {
        var file = ev.target.files && ev.target.files[0];
        if (!file) return;
        var reader = new FileReader();
        reader.onload = async function () {
          try {
            var sentDesc = $p('peter-ref-desc').value;
            var data = await request({ action: 'save_identity_reference', description: sentDesc, image_data_uri: String(reader.result || '') });
            if ($p('peter-ref-desc').value === sentDesc) { dirty.delete('identity_reference'); unmark('identity_reference'); }
            render(data);
            $p('peter-status').textContent = '参考图已保存 · ' + new Date().toLocaleTimeString();
          } catch (error) { showError(error.message); }
          ev.target.value = '';
        };
        reader.readAsDataURL(file);
      };
    }
    if ($p('peter-ref-remove')) {
      $p('peter-ref-remove').onclick = async function () {
        try {
          var sentDesc = $p('peter-ref-desc').value;
          var data = await request({ action: 'save_identity_reference', description: sentDesc, remove_image: true });
          if ($p('peter-ref-desc').value === sentDesc) { dirty.delete('identity_reference'); unmark('identity_reference'); }
          render(data);
          $p('peter-status').textContent = '参考图已移除 · ' + new Date().toLocaleTimeString();
        } catch (error) { showError(error.message); }
      };
    }
    $p('peter-persona-restore').onclick = function () { restore('persona', 'peter-persona-versions'); };
    $p('peter-background-restore').onclick = function () { restore('background', 'peter-background-versions'); };
    window.addEventListener('beforeunload', function (event) {
      if (!dirty.size) return;
      event.preventDefault();
      event.returnValue = '';
    });
  }
  async function restore(section, selectId) {
    var select = $p(selectId);
    var version = select && select.value;
    if (!version) { alert('先选一个历史版本。'); return; }
    if (!confirm('恢复这个历史版本？当前内容会先备份。')) return;
    try {
      var data = await request({ action: 'restore', section: section, version: version });
      render(data);
      $p('peter-status').textContent = '已恢复 · ' + new Date().toLocaleTimeString();
    } catch (error) {
      showError(error.message);
    }
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', bind);
  else bind();
})();
