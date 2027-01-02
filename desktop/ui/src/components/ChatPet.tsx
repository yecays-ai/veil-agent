import { useEffect, useRef } from "react";

const durations = {
  jump: 2000, spin: 2000, groove: 6000, nuzzle: 1250, wave: 5000, walk: 1000, run: 583,
  sit: 3000, ledge: 4000, lean: 3000, doze: 4000, idle: 5000, look: 2438, carry: 2000,
  lift: 3000, side: 2000, turn: 333, twirl: 4000, cat: 4000, heart: 4000, flow: 4000,
  moon: 4000, fall: 2417, roll: 708, belly: 2000, rub: 1000,
} as const;
type PetAction = keyof typeof durations;
const files = import.meta.glob<string>("../assets/pet/*.webp", { eager: true, query: "?url", import: "default" });
const url = (action: PetAction) => files["../assets/pet/pet-" + action + (action === "walk" || action === "run" ? "-front" : "") + "-48fps.webp"];
const shows: PetAction[] = ["groove", "twirl", "heart", "moon", "flow", "cat", "spin", "jump", "roll", "nuzzle"];
const ambient: PetAction[] = ["walk", "run", "look", "side", "lean", "doze", "idle", "ledge", "rub", "belly", "wave", ...shows];

export function ChatPet({ name }: { name: string }) {
  const railRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const railNode = railRef.current;
    const petNode = railNode?.querySelector("button");
    const imageNode = petNode?.querySelector("img");
    const scrollNode = railNode?.closest("main")?.querySelector<HTMLElement>("[data-chat-scroll]");
    if (!railNode || !petNode || !imageNode || !scrollNode) return;
    const rail = railNode, pet = petNode, image = imageNode, scroll = scrollNode;
    const reduced = matchMedia("(prefers-reduced-motion: reduce)");
    const fingers = new Map<number, PointerEvent>();
    let timer = 0, request = 0, lastTap = -Infinity, dragging = false;
    let perch: HTMLElement | null = null, motion: Animation | undefined;
    let gripX = 0, gripY = 0, pinch = 0, size = 0, pressX = 0, pressY = 0;
    const limit = () => Math.max(0, rail.clientWidth - pet.offsetWidth);
    const position = () => pet.getBoundingClientRect().left - rail.getBoundingClientRect().left;
    const place = (x: number, y?: number) => {
      pet.style.setProperty("--pet-x", Math.max(0, Math.min(limit(), x)) + "px");
      if (y !== undefined) pet.style.setProperty("--pet-y", y + "px");
    };
    function stop() {
      ++request;
      clearTimeout(timer);
      if (motion) place(position());
      motion?.cancel();
      motion = undefined;
    }
    function play(action: PetAction, left = false) {
      pet.classList.toggle("left", left);
      pet.dataset.pose = action;
      image.src = url(action);
    }
    function rest() {
      motion = undefined;
      play("sit");
      timer = window.setTimeout(choose, 600 + Math.random() * 900);
    }
    const pick = (pool: PetAction[]) => pool[Math.floor(Math.random() * pool.length)];
    function choose() {
      if (document.hidden || reduced.matches || dragging) return;
      const action = pick(Math.random() < .35 ? shows : ambient);
      void perform(perch && perch.offsetWidth < 45 && ["walk", "run"].includes(action) ? "look" : action);
    }
    async function perform(action: PetAction) {
      if (dragging) return;
      stop();
      const id = request;
      const next = new Image();
      next.src = url(action);
      try { await next.decode(); } catch { if (id === request) rest(); return; }
      if (id !== request) return;
      if (action === "walk" || action === "run") {
        const x = position(), box = perch?.getBoundingClientRect();
        const origin = rail.getBoundingClientRect().left + pet.offsetWidth / 2;
        const left = box ? box.left - origin : limit() * .14;
        const right = box ? box.right - origin : limit() * .82;
        const stride = pet.offsetWidth * (action === "run" ? .674 : .31);
        const target = x < (left + right) / 2 ? Math.min(limit(), right) : Math.max(0, left);
        const dx = Math.sign(target - x) * Math.min(Math.abs(target - x), stride * 3);
        play(action, dx < 0);
        place(x + dx);
        // Only animate the horizontal offset. Scroll updates the anchor independently.
        motion = pet.animate([{ transform: `translateX(${-dx}px)` }, { transform: "translateX(0)" }],
          { composite: "add", duration: Math.max(400, Math.abs(dx) / stride * 1000) });
        motion.onfinish = rest;
      } else {
        play(action);
        const chain = action !== "sit" && Math.random() < .35;
        timer = window.setTimeout(() => chain && !document.hidden && !reduced.matches ? choose() : rest(), durations[action]);
      }
    }
    function land(bubble: HTMLElement | null) {
      const before = pet.getBoundingClientRect(), origin = rail.getBoundingClientRect();
      stop();
      perch = bubble;
      const box = bubble?.getBoundingClientRect();
      const center = before.left + before.width / 2;
      const x = box ? Math.max(box.left, Math.min(box.right, center)) : center;
      play(box ? "sit" : "fall");
      place(x - origin.left - before.width / 2, box ? box.top - origin.top : 0);
      const after = pet.getBoundingClientRect(), dy = before.top - after.top;
      const duration = box ? 160 : Math.max(160, Math.min(620, Math.sqrt(Math.abs(dy)) * 24));
      motion = pet.animate([
        { transform: `translate(${before.left - after.left}px,${dy}px)`, easing: box ? "ease-out" : "ease-in" },
        { transform: "translateY(0)", offset: .8 },
        { transform: `translateY(${box ? 0 : -Math.min(6, Math.abs(dy) / 15)}px)`, offset: .9 },
        { transform: "translateY(0)" },
      ], { composite: "add", duration: reduced.matches ? 0 : duration });
      motion.onfinish = rest;
    }
    function syncPerch() {
      if (!perch) return;
      const box = perch.getBoundingClientRect(), view = scroll.getBoundingClientRect();
      if (!perch.isConnected || box.bottom <= view.top || box.top >= view.bottom) land(null);
      else pet.style.setProperty("--pet-y", box.top - rail.getBoundingClientRect().top + "px");
    }
    function grip(a: PointerEvent, b = a) {
      const box = pet.getBoundingClientRect();
      size = box.width;
      pinch = Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY);
      pressX = (a.clientX + b.clientX) / 2;
      pressY = (a.clientY + b.clientY) / 2;
      gripX = (pressX - box.left) / size;
      gripY = (pressY - box.top) / size;
    }
    function down(event: PointerEvent) {
      if (event.button !== 0 || fingers.size >= 2) return;
      event.preventDefault();
      pet.setPointerCapture(event.pointerId);
      fingers.set(event.pointerId, event);
      const [a, b] = fingers.values();
      grip(a, b);
      if (b) move(event);
    }
    function move(event: PointerEvent) {
      if (!fingers.has(event.pointerId)) return;
      fingers.set(event.pointerId, event);
      const [a, b] = fingers.values();
      if (!dragging) {
        if (!b && Math.hypot(a.clientX - pressX, a.clientY - pressY) < 5) return;
        dragging = true;
        lastTap = -Infinity;
        stop();
        perch = null;
        play("lift");
      }
      if (!b && !reduced.matches && !image.getAnimations().length && Math.abs(event.movementX) > 3) {
        const tilt = -Math.sign(event.movementX) * 8;
        image.animate({ rotate: ["0deg", tilt + "deg", "0deg"] }, { duration: 240, easing: "ease-out" });
      }
      const x = b ? (a.clientX + b.clientX) / 2 : a.clientX;
      const y = b ? (a.clientY + b.clientY) / 2 : a.clientY;
      const origin = rail.getBoundingClientRect();
      const scale = b && pinch ? Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY) / pinch : 1;
      const width = Math.max(64, Math.min(200, size * scale));
      if (b) pet.style.setProperty("--pet-size", width + "px");
      place(x - origin.left - gripX * width, y - origin.top + (.86875 - gripY) * width);
    }
    function up(event: PointerEvent) {
      if (!fingers.delete(event.pointerId)) return;
      const [remaining] = fingers.values();
      if (remaining) return grip(remaining);
      if (!dragging) {
        if (event.type === "pointercancel") return;
        const double = event.timeStamp - lastTap <= 330;
        lastTap = double ? -Infinity : event.timeStamp;
        void perform(double ? pick(shows) : "wave");
        return;
      }
      dragging = false;
      if (event.type === "pointercancel") return land(null);
      const view = scroll.getBoundingClientRect(), height = pet.offsetHeight;
      let nearest = null, distance = Infinity;
      for (const node of scroll.querySelectorAll<HTMLElement>("[data-message-bubble]")) {
        const box = node.getBoundingClientRect(), dy = event.clientY - box.top;
        if (box.bottom > view.top && box.top < view.bottom && Math.abs(dy) < distance &&
            event.clientX >= box.left - 24 && event.clientX <= box.right + 24 &&
            dy >= -height * .65 && event.clientY <= box.bottom + 12) {
          nearest = node;
          distance = Math.abs(dy);
        }
      }
      land(nearest);
    }
    const resize = new ResizeObserver(() => {
      if (!dragging && !motion) place(position());
      syncPerch();
    });
    resize.observe(scroll);
    place(limit() * .78);
    rest();
    const listeners = new AbortController();
    const { signal } = listeners;
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden && !dragging && pet.dataset.pose === "sit" && !motion) choose();
    }, { signal });
    window.addEventListener("veil:pet-action", event => {
      const action = (event as CustomEvent<PetAction>).detail;
      if (Object.hasOwn(durations, action)) void perform(action);
    }, { signal });
    pet.addEventListener("pointerdown", down, { signal });
    pet.addEventListener("pointermove", move, { signal });
    pet.addEventListener("pointerup", up, { signal });
    pet.addEventListener("pointercancel", up, { signal });
    scroll.addEventListener("scroll", syncPerch, { signal, passive: true });
    return () => {
      stop();
      resize.disconnect();
      listeners.abort();
    };
  }, []);
  return (
    <div className="veil-chat-pet" ref={railRef}>
      <button type="button" className="veil-chat-pet-body" aria-label={`摸摸 ${name}，双击表演`}>
        <img src={url("sit")} alt="" draggable={false} />
      </button>
    </div>
  );
}
