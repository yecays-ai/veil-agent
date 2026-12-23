(() => {
  const pick = id => document.getElementById(id);
  const dialog = pick('chat-search');
  const form = dialog.querySelector('form');
  const input = form.querySelector('input');
  const state = dialog.querySelector('[role=status]');
  const results = pick('chat-search-results');
  const more = pick('chat-search-more');
  const heading = pick('chat-search-heading');
  const ownerTabs=pick('chat-favorites-owner');
  let query = '', day = '', offset = 0, sequence = 0, owner = 'user';

  async function request(path, body) {
    const result = await window.veilDesktop.request('/api/chat/' + path, body);
    if (!result.ok) throw Error(result.data?.error || '聊天记录暂时读不到。');
    return result.data;
  }

  function openSearch(date = '') {
    query = ''; input.value = ''; day = date;
    dialog.classList.toggle('favorites-drawer',day==='favorites');
    if (!dialog.open) dialog.showModal();
    renderResults(false);
    if (!date) input.focus();
  }

  function renderText(node, string) {
    const needle = query.toLowerCase();
    const at = needle ? string.toLowerCase().indexOf(needle) : -1;
    const start = Math.max(0, at - 64);
    const snippet = string.slice(start, start + 180);
    if (at < 0 || at + needle.length > start + snippet.length) {
      node.textContent = snippet || '［非文字消息］';
      return;
    }
    const mark = document.createElement('mark');
    mark.textContent = string.slice(at, at + needle.length);
    node.append(start ? '…' : '', string.slice(start, at), mark, string.slice(at + needle.length, start + 180),
      string.length > start + 180 ? '…' : '');
  }

  function messageNode(item, hit, context) {
    const node = document.createElement(context ? 'article' : 'button');
    node.className = 'archive-message';
    if (!context) {
      node.type = 'button';
      node.onclick = () => openContext(item.id);
    }
    if (hit) node.classList.add('archive-hit');
    const label = document.createElement('small');
    const speaker = item.sender === 'user' ? '你' : document.querySelector('.topbar h1')?.textContent.trim() || '对方';
    const stamp = item.time ? new Date(item.time) : null;
    label.textContent = speaker + (stamp && Number.isFinite(+stamp) ? ' · ' + stamp.toLocaleString('zh-CN', {
      month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'
    }) : '') + (day === 'favorites' && !context ? ' · ' + (item.favorite && item.character_favorite ? '共同收藏' : item.favorite ? '你收藏的' : '对方收藏的') : '');
    const text = document.createElement('span');
    if (context) text.textContent = item.text || '［非文字消息］';
    else renderText(text, item.text);
    node.append(label, text);
    if(day==='favorites'&&owner==='character'&&item.character_favorite_reason){const why=document.createElement('p');why.className='archive-favorite-reason';why.textContent=item.character_favorite_reason;node.append(why)}
    return node;
  }

  async function renderResults(append) {
    const ticket = ++sequence;
    heading.textContent = day === 'favorites' ? '收藏' : day ? day + ' 的聊天' : '查找聊天记录';
    form.hidden = false; ownerTabs.hidden=day!=='favorites';
    if (!append) { offset = 0; results.replaceChildren(); }
    more.hidden = true;
    if (!query && !day) { state.textContent = '输入关键词，找回以前说过的话。'; return; }
    state.textContent = '正在找…';
    try {
      const params = new URLSearchParams({q:query,offset:String(offset)});
      if (day==='favorites'){params.set('favorites','1');params.set('favorite_owner',owner)}else if(day)params.set('day',day);
      const data = await request('search?' + params);
      if (ticket !== sequence) return;
      for (const item of data.items) results.append(messageNode(item, false, false));
      state.textContent = offset || data.items.length ? '' : (day==='favorites'?'还没有符合条件的收藏。':'没有找到匹配的聊天。');
      offset += data.items.length;
      more.hidden = !data.more;
    } catch (error) {
      if (ticket === sequence) state.textContent = error.message;
    }
  }

  async function openContext(id) {
    const ticket = ++sequence;
    heading.textContent = '这段聊天';
    state.textContent = '正在读取前后消息…';
    form.hidden = true; ownerTabs.hidden=true; more.hidden = true;
    results.replaceChildren();
    try {
      const data = await request('search?' + new URLSearchParams({id}));
      if (ticket !== sequence) return;
      const back = document.createElement('button');
      back.type = 'button'; back.textContent = '返回搜索结果';
      back.onclick = () => renderResults(false);
      results.append(back, ...data.items.map(item => messageNode(item, item.id === id, true)));
      state.textContent = '';
      results.querySelector('.archive-hit')?.scrollIntoView({block:'nearest'});
    } catch (error) {
      if (ticket === sequence) { state.textContent = error.message; form.hidden = false; }
    }
  }

  const calendar = pick('together-calendar');
  const todayDetail = pick('together-detail');
  const dateEditor = pick('together-date');
  const dateInput = dateEditor.querySelector('input');
  const status = pick('together-status');
  const oneDay = 86400000;

  function buildCalendar(data) {
    calendar.replaceChildren();
    const end = Date.parse(data.today);
    const weekday = (new Date(end).getUTCDay() + 6) % 7;
    const start = end - (51 * 7 + weekday) * oneDay;
    const row = document.createElement('div');
    row.className = 'together-grid';
    const active = Object.values(data.activity).filter(count => count > 0).sort((a,b) => a-b);
    const cuts = [.25, .5, .75].map(q => active[Math.floor((active.length - 1) * q)]);
    for (let time = start; time <= end; time += oneDay) {
      const date = new Date(time).toISOString().slice(0,10);
      const count = data.activity[date] || 0;
      const cell = document.createElement(count ? 'button' : 'span');
      cell.dataset.intensity = count ? 1 + cuts.filter(cut => count > cut).length : 0;
      cell.title = date + ' · ' + count + ' 条消息';
      if (count) {
        cell.type = 'button'; cell.setAttribute('aria-label',cell.title);
        cell.onclick = () => openSearch(date);
        cell.onfocus = () => { todayDetail.textContent = cell.title; };
      }
      row.append(cell);
    }
    calendar.append(row);
    calendar.scrollLeft = calendar.scrollWidth;
    todayDetail.textContent = '今天 · ' + (data.activity[data.today] || 0) + ' 条消息';
  }

  function renderKeepsakes(data) {
    const quote = pick('together-keepsake');
    const open = pick('together-quote-open');
    const next = pick('together-quote-next');
    const cards = data.keepsakes;
    let index = 0;
    const reveal = () => {
      const entry = cards[index];
      quote.textContent = entry?.text || '收藏一句喜欢的话，就能在这儿再遇见它。';
      open.hidden = !entry; next.hidden = cards.length < 2;
      open.onclick = () => {
        openSearch();
        openContext(entry.id);
      };
    };
    next.onclick = () => { index = (index + 1) % cards.length; reveal(); };
    reveal();

    const week = new Date(Date.parse(data.today) - 6 * oneDay).toISOString().slice(0,10);
    const best = Object.entries(data.activity).filter(([date]) => date >= week)
      .sort(([a, n], [b, m]) => m - n || b.localeCompare(a))[0];
    const ticket = pick('together-ticket-open');
    pick('together-ticket-day').textContent = best ? best[0].slice(5).replace('-', ' / ') : '还没出票';
    pick('together-ticket-count').textContent = best ? '近七天聊得最多 · ' + best[1] + ' 条' : '这七天还没有聊天';
    ticket.hidden = !best;
    ticket.onclick = () => openSearch(best[0]);
  }

  let togetherLoad = 0;
  async function loadTogether() {
    const seq = ++togetherLoad;
    try {
      const data = await request('together');
      if (seq !== togetherLoad) return;
      pick('together-days').textContent = data.days === null ? '从哪天开始？' : '在一起第 ' + data.days + ' 天';
      pick('together-streak').textContent = data.streak ? '火花 · ' + data.streak + ' 天' : '小火花';
      pick('together-lit').textContent = data.lit_today ? '今天的火花亮着' : '今天还没聊上';
      dateInput.value = data.since; dateInput.max = data.today;
      const badge = pick('phone-chat-streak');
      badge.hidden = !data.streak;
      badge.dataset.lit = String(data.lit_today);
      badge.title = '聊天火花 · 连续 ' + data.streak + ' 天';
      badge.setAttribute('aria-label', badge.title);
      pick('phone-chat-streak-count').textContent = data.streak;
      pick('home-first-day').textContent = data.since ? '初遇 ' + data.since.replaceAll('-', '.') : '初遇日期未设置';
      const weekStart = new Date(Date.parse(data.today) - 6 * oneDay).toISOString().slice(0,10);
      const weekMessages = Object.entries(data.activity).reduce((sum,[day,count]) => day >= weekStart && day <= data.today ? sum+count : sum,0);
      pick('home-week-messages').textContent = '这周聊了 ' + weekMessages.toLocaleString() + ' 条';
      buildCalendar(data);
      renderKeepsakes(data);
      status.textContent = '';
    } catch (error) { if (seq === togetherLoad) status.textContent = error.message; }
  }
  dateEditor.querySelector('form').onsubmit = async event => {
    event.preventDefault();
    try {
      await request('together', {since:dateInput.value});
      dateEditor.open = false;
      await loadTogether();
    } catch (error) { status.textContent = error.message; }
  };

  pick('chat-search-nav').onclick = () => openSearch();
  pick('favorites-filter').onclick = pick('chat-favorites-nav').onclick = () => openSearch('favorites');
  ownerTabs.onclick=event=>{const button=event.target.closest('[data-favorite-owner]');if(!button)return;owner=button.dataset.favoriteOwner;ownerTabs.querySelectorAll('button').forEach(tab=>tab.setAttribute('aria-pressed',String(tab===button)));renderResults(false)};
  dialog.querySelector('[data-close]').onclick = () => dialog.close();
  dialog.addEventListener('close', () => { sequence++; });
  form.onsubmit = event => { event.preventDefault(); query = input.value.trim(); if (day !== 'favorites') day = ''; renderResults(false); };
  more.onclick = () => renderResults(true);
  window.veilChatArchive = {loadTogether};
})();
