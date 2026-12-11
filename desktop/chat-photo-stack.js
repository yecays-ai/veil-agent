/*
Vendored from https://github.com/TheSAAADSalmon/chat-photo-stack at cd66bba03382d6bed8d856b3d5fafc85a21cced4

MIT License

Copyright (c) 2026 TheSAAADSalmon

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
*/
/*!
 * chat-photo-stack — a pile of photos for chat bubbles.
 * Swipe through the pile; tap "expand" and the photos slide out into a column.
 * MIT License.
 */

/**
 * @typedef {Object} StackImage
 * @property {string} src            Image URL.
 * @property {number} [width]        Natural width (lets the expanded column reserve space before the image loads).
 * @property {number} [height]       Natural height.
 * @property {string} [alt]          Alt text.
 *
 * @typedef {Object} StackOptions
 * @property {StackImage[]} images
 * @property {"left"|"right"} [side="left"]   Which side of the chat the bubble sits on.
 *   "left" (received): the expand button goes to the right of the photos. "right" (sent): to the left.
 * @property {number} [minCount=3]             Fewer images than this are not stacked, just shown in a column.
 * @property {(count:number)=>string} [expandLabel]   Default: n => `展开 ${n}`.
 * @property {string} [collapseLabel]          Default: "收起".
 * @property {(index:number, image:StackImage, event:MouseEvent)=>void} [onPhotoClick]
 *   Tapping the top photo (without swiping), or any photo in the column.
 * @property {(open:boolean)=>void} [onToggle]
 * @property {number} [start=0]                Which photo starts on top.
 */

const CARD_W = 168, CARD_H = 216, CARD_LEFT = 16, CARD_TOP = 6;   // keep in sync with the CSS variables' defaults
const BOX_MAX_W = 200, BOX_MAX_H = 240, BOX_MIN = 72;           // expanded column: each photo at its own aspect ratio

/* Where each card sits in the pile: the one on top is "0"; ones you've swiped past pile up on the left
   (l1 right behind, l2 further, l3+ hidden behind l2), ones still to come on the right. [x offset px, degrees, scale] */
const PILE = {
  "0": [0, 0, 1],
  r1: [13, 3, .95], r2: [22, 5, .9], r3: [22, 5, .86],
  l1: [-13, -3, .95], l2: [-22, -5, .9], l3: [-22, -5, .86],
};
/* Dragging: the top card shrinks and slides to the edge while your finger moves SWAP_PX; then the next card covers it;
   keep going TUCK_PX more and it tucks into its pile while the next one moves to the middle. One continuous path. */
const SWAP_PX = 110, TUCK_PX = 90, EDGE = [105, 5, .9];
const DECIDE_PX = 2, FLICK_SPEED = 0.35, FLICK_MIN_PX = 20, FLICK_WINDOW_MS = 100;
// Collapse: fast start, soft landing. Expand: gentler start so the photos don't fly out.
const CLOSE_MS = 440, CLOSE_EASE = "cubic-bezier(.25,.8,.25,1)";
const OPEN_MS = 440, OPEN_EASE = "cubic-bezier(.4,0,.2,1)";

/* Every transform is written as translate → rotate → scale, everywhere (pile, drag, expand/collapse),
   so the browser can interpolate the angle smoothly between any two states. */
function pose3(tx, ty, angle, scale){
  return `translate(${tx.toFixed(2)}px, ${ty.toFixed(2)}px) rotate(${angle.toFixed(3)}deg) scale(${scale.toFixed(4)})`;
}
function pileTransform(pos){ const [tx, angle, scale] = PILE[pos] || PILE["0"]; return pose3(tx, 0, angle, scale); }
function placeOf(index, current, count){
  const d = index - current;
  const pos = d === 0 ? "0" : `${d < 0 ? "l" : "r"}${Math.min(Math.abs(d), 3)}`;
  return { pos, z: (count - Math.abs(d)) * 2 };
}
function clampIndex(i, count){ return Math.max(0, Math.min(count - 1, Math.round(i) || 0)); }
/** Expanded-column box for one photo: its own aspect ratio inside BOX_MAX_W × BOX_MAX_H; very long / flat ones are cropped at BOX_MIN. */
function boxSize(w, h){
  if (!(w > 0 && h > 0)) return { w: CARD_W, h: CARD_H };
  const s = Math.min(BOX_MAX_W / w, BOX_MAX_H / h);
  return { w: Math.max(BOX_MIN, Math.round(w * s)), h: Math.max(BOX_MIN, Math.round(h * s)) };
}

/**
 * Turn `root` into a photo stack.
 * @param {HTMLElement} root
 * @param {StackOptions} options
 * @returns {{ open():void, close():void, toggle():void, isOpen():boolean, show(index:number):void, destroy():void }}
 */
function createPhotoStack(root, options){
  const images = (options && options.images || []).filter((im) => im && im.src);
  const side = options.side === "right" ? "right" : "left";
  const minCount = Math.max(2, options.minCount || 3);
  const expandLabel = options.expandLabel || ((n) => `展开 ${n}`);
  const collapseLabel = options.collapseLabel || "收起";
  const count = images.length;
  let open = count < minCount;          // too few to stack: just a column, no button
  const stackable = count >= minCount;
  let current = clampIndex(options.start || 0, count);
  let busy = false;
  const cleanups = [];
  const listen = (el, type, fn, opts) => { el.addEventListener(type, fn, opts); cleanups.push(() => el.removeEventListener(type, fn, opts)); };

  root.classList.add("cps");
  root.dataset.side = side;

  // One <img> per photo, made once and moved between layouts — a fresh <img> would have to decode again and flash blank.
  const sizes = images.map((im) => ({ w: im.width || 0, h: im.height || 0 }));
  const imgs = images.map((im, i) => {
    const img = document.createElement("img");
    img.className = "cps-img";
    img.decoding = "async";
    img.draggable = false;
    img.alt = im.alt || "";
    img.src = im.src;
    if (!(sizes[i].w && sizes[i].h)){
      img.addEventListener("load", () => {
        sizes[i] = { w: img.naturalWidth, h: img.naturalHeight };
        if (open && !busy) render();
      }, { once: true });
    }
    return img;
  });

  const photoButton = (i, sized) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "cps-photo";
    button.dataset.index = String(i);
    button.setAttribute("aria-label", images[i].alt || `第 ${i + 1} 张图`);
    if (sized){ const b = boxSize(sizes[i].w, sizes[i].h); button.style.width = `${b.w}px`; button.style.height = `${b.h}px`; }
    button.appendChild(imgs[i]);
    return button;
  };
  const toggleButton = () => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "cps-toggle";
    button.textContent = open ? collapseLabel : expandLabel(count);
    button.setAttribute("aria-expanded", open ? "true" : "false");
    return button;
  };

  /* ── draw the current state ── */
  let cardsEl = null;
  function render(){
    root.textContent = "";
    root.classList.toggle("cps-open", open);
    cardsEl = null;
    if (open){
      images.forEach((_, i) => {
        const item = document.createElement("div");
        item.className = "cps-item";
        item.appendChild(photoButton(i, true));
        if (i === 0 && stackable) item.appendChild(toggleButton());
        root.appendChild(item);
      });
      return;
    }
    cardsEl = document.createElement("div");
    cardsEl.className = "cps-cards";
    cardsEl.setAttribute("aria-label", `${count} 张图，左右拨动翻看`);
    images.forEach((_, i) => {
      const card = document.createElement("div");
      card.className = "cps-card";
      const { pos, z } = placeOf(i, current, count);
      card.dataset.pos = pos;
      card.style.zIndex = String(z);
      card.style.transform = pileTransform(pos);
      card.appendChild(photoButton(i, false));
      cardsEl.appendChild(card);
    });
    root.appendChild(cardsEl);
    root.appendChild(toggleButton());
  }
  function relayout(held){
    if (!cardsEl) return;
    const cards = Array.from(cardsEl.children);
    cards.forEach((card, i) => {
      const { pos, z } = placeOf(i, current, count);
      card.dataset.pos = pos;
      card.style.zIndex = String(z);
      if (card !== held) card.style.transform = pileTransform(pos);
    });
  }

  /* ── expand / collapse ──
     Remember where every photo and the button are, switch layouts, put everything back where it was, then let go:
     photos slide to their new places, the height grows / shrinks so content below is pushed smoothly, the button rides along. */
  function posesNow(){
    if (open) return Array.from(root.querySelectorAll(".cps-item > .cps-photo")).map((el) => {
      const r = el.getBoundingClientRect(); return { cx: r.left + r.width / 2, top: r.top, width: r.width, height: r.height, angle: 0 };
    });
    const box = cardsEl.getBoundingClientRect();
    const cx = box.left + CARD_LEFT + CARD_W / 2, top = box.top + CARD_TOP;
    return Array.from(cardsEl.children).map((card) => {
      const [tx, angle, scale] = PILE[card.dataset.pos || "0"] || PILE["0"];
      return { cx: cx + tx, top: top + CARD_H / 2 - CARD_H * scale / 2, width: CARD_W * scale, height: CARD_H * scale, angle };
    });
  }
  function setOpen(next){
    if (!stackable || next === open || busy) return;
    const reduce = typeof matchMedia === "function" && matchMedia("(prefers-reduced-motion: reduce)").matches;
    const oldToggle = root.querySelector(".cps-toggle");
    const t = oldToggle && oldToggle.getBoundingClientRect();
    const from = { poses: posesNow(), height: root.getBoundingClientRect().height,
      chip: t ? { text: oldToggle.textContent, width: t.width, left: t.left, right: t.right, cy: t.top + t.height / 2 } : null };
    open = next;
    render();
    if (typeof options.onToggle === "function") options.onToggle(open);
    if (reduce) return;
    busy = true;
    play(from, () => { busy = false; });
  }
  function play(from, done){
    const targets = open ? Array.from(root.querySelectorAll(".cps-item > .cps-photo")) : Array.from(cardsEl.children);
    const ms = open ? OPEN_MS : CLOSE_MS, ease = open ? OPEN_EASE : CLOSE_EASE;
    const newHeight = root.getBoundingClientRect().height;
    const runs = [];
    targets.forEach((el, i) => {
      const start = from.poses[i];
      if (!start) return;
      // The frame itself changes shape on the way (a tall pile card becomes a wide photo and back) instead of
      // switching aspect ratio in the first frame — the picture inside is object-fit: cover, so the crop eases too.
      const startW = start.width, startH = start.height;
      const a = start.angle * Math.PI / 180, cos = Math.cos(a), sin = Math.sin(a);
      const rotated = (x, y) => [cos * x - sin * y, sin * x + cos * y];
      if (open){
        const item = el.parentElement;
        const r = el.getBoundingClientRect();
        // hold the column still while this photo changes size inside its slot
        item.style.width = `${r.width}px`; item.style.height = `${r.height}px`;
        item.style.zIndex = String(targets.length - i);   // later photos come out from behind the first
        // pinned to the edge the column hugs, so it comes straight down that side
        const right = side === "right";
        const ox = right ? r.right : r.left, oy = r.top;
        const [vx, vy] = rotated((right ? -1 : 1) * startW / 2, startH / 2);
        const tx = start.cx - ox - vx, ty = start.top + startH / 2 - oy - vy;
        el.style.transformOrigin = right ? "100% 0" : "0 0";
        runs.push(el.animate([
          { width: `${startW}px`, height: `${startH}px`, transform: pose3(tx, ty, start.angle, 1) },
          { width: `${r.width}px`, height: `${r.height}px`, transform: pose3(0, 0, 0, 1) },
        ], { duration: ms, easing: ease }));
      } else {
        const box = cardsEl.getBoundingClientRect();
        // the card's layout box is CARD_W × CARD_H at (CARD_LEFT, CARD_TOP); at the start it is the column photo's size there
        const cx0 = box.left + CARD_LEFT + startW / 2, cy0 = box.top + CARD_TOP + startH / 2;
        el.style.transition = "none";
        runs.push(el.animate([
          { width: `${startW}px`, height: `${startH}px`, transform: pose3(start.cx - cx0, start.top + startH / 2 - cy0, 0, 1) },
          { width: `${CARD_W}px`, height: `${CARD_H}px`, transform: pileTransform(el.dataset.pos || "0") },
        ], { duration: ms, easing: ease }));
      }
    });
    root.style.height = `${from.height}px`;
    void root.offsetHeight;
    const toggle = root.querySelector(".cps-toggle");
    if (toggle && from.chip) slideToggle(toggle, from.chip, ms, ease);
    root.style.transition = `height ${ms}ms ${ease}`;
    root.style.height = `${newHeight}px`;
    setTimeout(() => {
      targets.forEach((el) => {
        el.style.transition = ""; el.style.transformOrigin = "";
        if (open){ const item = el.parentElement; item.style.width = ""; item.style.height = ""; item.style.zIndex = ""; }
      });
      root.style.transition = ""; root.style.height = "";
      done();
    }, ms + 40);
  }
  /* The button: slides from where it was to where it is now, with the photos. The label switches at once and only the
     width eases from old to new; the text stays centred in the pill (CSS) so it never pokes out to one side. */
  function slideToggle(button, old, ms, ease){
    const r = button.getBoundingClientRect();
    const dx = side === "right" ? old.right - r.right : old.left - r.left;   // anchor on the edge that hugs the photo
    const dy = old.cy - (r.top + r.height / 2);
    if (button.animate && (Math.abs(dx) > .5 || Math.abs(dy) > .5)){
      button.animate([{ translate: `${dx}px ${dy}px` }, { translate: "0 0" }], { duration: ms, easing: ease });
    }
    if (old.text === button.textContent) return;
    const width = r.width;
    button.style.width = `${old.width}px`;
    void button.offsetWidth;
    button.style.transition = `width ${ms}ms ease`;
    button.style.width = `${width}px`;
    setTimeout(() => { button.style.width = ""; button.style.transition = ""; }, ms + 40);
  }

  /* ── swiping the pile ── */
  function followDrag(next, held, finger){
    const cards = Array.from(cardsEl.children);
    const dir = finger < 0 ? -1 : 1, d = Math.abs(finger);
    const mix = (a, b, t) => pose3(a[0] + (b[0] - a[0]) * t, 0, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t);
    const pileOf = (i, at) => PILE[placeOf(i, at, count).pos] || PILE["0"];
    const edge = [dir * EDGE[0], dir * EDGE[1], EDGE[2]];
    const covered = next >= 0 && d >= SWAP_PX;
    const t1 = Math.min(1, d / SWAP_PX);
    const t2 = covered ? Math.min(1, (d - SWAP_PX) / TUCK_PX) : 0;
    cards.forEach((card, i) => {
      card.classList.add("cps-dragging");
      if (card === held){
        if (next < 0){   // nothing more this way: a little resistance, no swap
          const shown = Math.max(-40, Math.min(40, finger / 3));
          card.style.transform = pose3(shown, 0, shown / 22, 1);
        } else card.style.transform = covered ? mix(edge, pileOf(i, next), t2) : mix(PILE["0"], edge, t1);
        card.style.zIndex = String(covered ? placeOf(i, next, count).z : count * 2 + 1);
        return;
      }
      const p = covered ? null : pileOf(i, current);
      card.style.transform = covered ? mix(pileOf(i, current), pileOf(i, next), t2) : pose3(p[0], 0, p[1], p[2]);
      // the card about to come up sits just under the one in your hand, so that's what shows through
      card.style.zIndex = String(!covered && i === next ? count * 2 : placeOf(i, covered ? next : current, count).z);
    });
    return covered;
  }
  let startX = 0, startY = 0, dx = 0, mode = "", top = null, swapped = false, swapTo = -1, swallowClick = false, trail = [];
  const target = () => { const n = current + (dx < 0 ? 1 : -1); return n >= 0 && n < count ? n : -1; };
  function begin(x, y){
    if (open || !cardsEl || busy) { top = null; return; }
    startX = x; startY = y; dx = 0; mode = ""; swapped = false; swapTo = -1;
    top = cardsEl.querySelector('.cps-card[data-pos="0"]');
    trail = [{ x, t: performance.now() }];
  }
  /** returns true when this move belongs to the swipe (the caller then stops the page from scrolling) */
  function move(x, y){
    if (!top || mode === "scroll") return false;
    const mx = x - startX, my = y - startY;
    if (!mode){
      // decide as early as possible, biased towards swiping (within ~55° of horizontal)
      if (Math.abs(mx) < DECIDE_PX && Math.abs(my) < DECIDE_PX) return false;
      if (Math.abs(mx) >= Math.abs(my) * 0.7) mode = "drag"; else { mode = "scroll"; return false; }
    }
    dx = mx;
    const now = performance.now();
    trail.push({ x, t: now });
    while (trail.length > 2 && now - trail[0].t > FLICK_WINDOW_MS) trail.shift();
    const next = target();
    swapped = followDrag(next, top, dx);
    swapTo = swapped ? next : -1;
    return true;
  }
  function end(cancelled){
    const card = top; top = null;
    if (mode !== "drag" || !card) return;
    if (cancelled) swapped = false;
    swallowClick = true;
    setTimeout(() => { swallowClick = false; }, 350);
    cardsEl.querySelectorAll(".cps-dragging").forEach((el) => el.classList.remove("cps-dragging"));
    // a quick flick counts too, even if it didn't reach the swap line
    if (!swapped && !cancelled && Math.abs(dx) >= FLICK_MIN_PX){
      const a = trail[0], b = trail[trail.length - 1];
      const speed = b && a && b.t > a.t ? (b.x - a.x) / (b.t - a.t) : 0;
      const next = current + (dx < 0 ? 1 : -1);
      if (Math.abs(speed) >= FLICK_SPEED && Math.sign(speed) === Math.sign(dx) && next >= 0 && next < count){ swapped = true; swapTo = next; }
    }
    if (swapped && swapTo >= 0) current = swapTo;
    relayout(null);
  }
  // Touch: the only way to claim the very first move before the browser starts scrolling. Mouse: pointer events.
  let finger = -1, pointer = -1;
  listen(root, "touchstart", (e) => {
    if (finger !== -1 || e.touches.length !== 1 || !e.target.closest(".cps-cards")) return;
    const t = e.touches[0]; finger = t.identifier; begin(t.clientX, t.clientY);
  }, { passive: true });
  listen(root, "touchmove", (e) => {
    const t = Array.from(e.touches).find((it) => it.identifier === finger);
    if (t && move(t.clientX, t.clientY) && e.cancelable) e.preventDefault();
  }, { passive: false });
  listen(root, "touchend", (e) => {
    if (!Array.from(e.changedTouches).some((it) => it.identifier === finger)) return;
    finger = -1; end(false);
  }, { passive: true });
  listen(root, "touchcancel", () => { finger = -1; end(true); }, { passive: true });
  listen(root, "pointerdown", (e) => {
    if (e.pointerType !== "mouse" || e.button !== 0 || pointer !== -1 || !e.target.closest(".cps-cards")) return;
    pointer = e.pointerId; begin(e.clientX, e.clientY);
  });
  listen(root, "pointermove", (e) => {
    if (e.pointerId !== pointer) return;
    if (move(e.clientX, e.clientY) && mode === "drag"){ try { root.setPointerCapture(pointer); } catch (_) {} }
  });
  listen(root, "pointerup", (e) => { if (e.pointerId === pointer){ pointer = -1; end(false); } });
  listen(root, "pointercancel", (e) => { if (e.pointerId === pointer){ pointer = -1; end(true); } });
  listen(root, "dragstart", (e) => e.preventDefault());
  listen(root, "click", (e) => {
    if (swallowClick){ e.preventDefault(); e.stopPropagation(); return; }   // the click a swipe leaves behind
    const toggle = e.target.closest(".cps-toggle");
    if (toggle){ setOpen(!open); return; }
    const photo = e.target.closest(".cps-photo");
    if (!photo) return;
    if (!open && photo.parentElement.dataset.pos !== "0") return;
    const i = Number(photo.dataset.index);
    if (typeof options.onPhotoClick === "function") options.onPhotoClick(i, images[i], e);
  }, true);

  render();
  return {
    open: () => setOpen(true),
    close: () => setOpen(false),
    toggle: () => setOpen(!open),
    isOpen: () => open,
    show(index){ if (!open){ current = clampIndex(index, count); relayout(null); } },
    destroy(){
      cleanups.forEach((fn) => fn());
      root.textContent = "";
      root.classList.remove("cps", "cps-open");
      delete root.dataset.side;
    },
  };
}


window.veilCreatePhotoStack = createPhotoStack;
