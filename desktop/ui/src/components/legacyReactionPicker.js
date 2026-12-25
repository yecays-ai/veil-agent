import '../constants/legacyEmoji.js';
  const graphemes = Intl.Segmenter && new Intl.Segmenter(undefined, {granularity: 'grapheme'});
  const splitEmoji = text => graphemes ? Array.from(graphemes.segment(text), item => item.segment) : Array.from(text);
  const isOneEmoji = text => splitEmoji(text).length === 1 && [...text].length <= 16
    && /[\p{Extended_Pictographic}\p{Regional_Indicator}\u20e3]/u.test(text);

  export function openReactionPicker(node, choose) {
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
