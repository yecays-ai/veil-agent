// Port of the original VEIL rectangularCropGeometry / ImageCropDialog.
window.chooseWallpaperCrop = async function (source, { width, height, label = '壁纸' }, save) {
  const dialog = document.getElementById('wallpaper-crop');
  const frame = dialog.querySelector('.wallpaper-crop-frame');
  const image = frame.querySelector('img'), zoom = dialog.querySelector('input');
  const submit = dialog.querySelector('[type=submit]'), cancel = dialog.querySelector('[data-cancel]');
  const error = dialog.querySelector('[role=alert]');
  dialog.querySelector('h2').textContent = '调整' + label;
  image.alt = label + '裁剪预览';
  submit.textContent = '保存' + label;
  image.src = source;
  try { await image.decode(); }
  catch { image.removeAttribute('src'); throw new Error('这张图片打不开，请换一张。'); }

  if (!image.naturalWidth || !image.naturalHeight || image.naturalWidth * image.naturalHeight > 40_000_000) {
    image.removeAttribute('src');
    throw new Error('图片尺寸过大，请换一张。');
  }
  const ratio = width / height;
  const maxWidth = Math.min(440, window.innerWidth - 64);
  const maxHeight = Math.max(80, window.innerHeight - 230);
  const w = Math.min(maxWidth, maxHeight * ratio), h = w / ratio;
  frame.style.width = w + 'px';
  frame.style.height = h + 'px';
  const iw = image.naturalWidth, ih = image.naturalHeight;
  let x = 0, y = 0, scale, drag;
  zoom.value = '1';
  function render() {
    scale = Math.max(w / iw, h / ih) * Number(zoom.value);
    const limitX = Math.max(0, (iw * scale - w) / 2);
    const limitY = Math.max(0, (ih * scale - h) / 2);
    x = Math.max(-limitX, Math.min(limitX, x));
    y = Math.max(-limitY, Math.min(limitY, y));
    image.style.width = iw * scale + 'px';
    image.style.height = ih * scale + 'px';
    image.style.transform = 'translate(-50%, -50%) translate(' + x + 'px,' + y + 'px)';
  }
  return new Promise(resolve => {
    const events = new AbortController(), opts = { signal: events.signal };
    function finish(value) {
      events.abort();
      dialog.close();
      image.removeAttribute('src');
      resolve(value);
    }
    cancel.addEventListener('click', () => finish(null), opts);
    dialog.addEventListener('cancel', event => { event.preventDefault(); if (!submit.disabled) finish(null); }, opts);
    zoom.addEventListener('input', render, opts);
    frame.addEventListener('pointerdown', event => {
      if (!event.isPrimary || event.button !== 0 || submit.disabled) return;
      frame.setPointerCapture(event.pointerId);
      drag = { id: event.pointerId, x: x - event.clientX, y: y - event.clientY };
    }, opts);
    frame.addEventListener('pointermove', event => {
      if (drag?.id !== event.pointerId || submit.disabled) return;
      x = drag.x + event.clientX; y = drag.y + event.clientY; render();
    }, opts);
    frame.addEventListener('lostpointercapture', () => { drag = null; }, opts);
    dialog.querySelector('form').addEventListener('submit', async event => {
      event.preventDefault();
      for (const control of [submit, cancel, zoom]) control.disabled = true;
      error.hidden = true;
      try {
        const canvas = document.createElement('canvas');
        const density = Math.min(2048 / Math.max(w, h), 1 / scale);
        canvas.width = Math.max(1, Math.round(w * density));
        canvas.height = Math.max(1, Math.round(h * density));
        const context = canvas.getContext('2d');
        context.fillStyle = '#fff';
        context.fillRect(0, 0, canvas.width, canvas.height);
        context.drawImage(image, (iw - w / scale) / 2 - x / scale, (ih - h / scale) / 2 - y / scale,
          w / scale, h / scale, 0, 0, canvas.width, canvas.height);
        let dataUrl;
        for (const quality of [.88, .74, .60, .46]) {
          dataUrl = canvas.toDataURL('image/jpeg', quality);
          if (dataUrl.length <= 6_990_000) break;
        }
        if (dataUrl.length > 6_990_000) throw new Error('图片压缩后仍过大，请裁小一点。');
        await save(dataUrl);
        finish(dataUrl);
      } catch (reason) {
        error.textContent = reason.message || label + '没有保存，请重试。';
        error.hidden = false;
      } finally {
        for (const control of [submit, cancel, zoom]) control.disabled = false;
      }
    }, opts);
    error.hidden = true;
    render();
    dialog.showModal();
  });
};
