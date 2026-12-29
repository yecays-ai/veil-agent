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
const ambient = (Object.keys(durations) as PetAction[]).filter(a => !["sit", "carry", "lift", "turn"].includes(a));

export function ChatPet() {
  const railRef = useRef<HTMLDivElement>(null);
  const petRef = useRef<HTMLButtonElement>(null);
  const imageRef = useRef<HTMLImageElement>(null);
  useEffect(() => {
    const rail = railRef.current!, pet = petRef.current!, image = imageRef.current!;
    const reduced = matchMedia("(prefers-reduced-motion: reduce)");
    let timer = 0, request = 0, disposed = false, mode: PetAction = "sit", bag: PetAction[] = [];
    let perch: HTMLElement | null = null;
    const fingers = new Map<number, PointerEvent>();
    let dragging = false, pressX = 0, pressY = 0, pinchDistance = 0, pinchSize = 0;
    const scroll = rail.closest("main")?.querySelector<HTMLElement>("[data-chat-scroll]");
    pet.dataset.pose = mode;
    const limit = () => Math.max(0, rail.clientWidth - pet.offsetWidth);
    const position = () => pet.getBoundingClientRect().left - rail.getBoundingClientRect().left;
    const place = (x: number, y?: number) => {
      pet.style.setProperty("--pet-x", Math.max(0, Math.min(limit(), x)) + "px");
      if (y !== undefined) pet.style.setProperty("--pet-y", y + "px");
    };
    const perchHeight = () => perch ? perch.getBoundingClientRect().top - rail.getBoundingClientRect().top : 0;
    const perchBounds = () => {
      const box = perch!.getBoundingClientRect(), origin = rail.getBoundingClientRect().left;
      return [box.left - origin - pet.offsetWidth / 2, box.right - origin - pet.offsetWidth / 2];
    };
    function play(action: PetAction) {
      if (mode === action) return;
      mode = action;
      pet.dataset.pose = action;
      image.src = url(action);
    }
    function still() {
      const x = position();
      pet.style.transition = "none";
      place(x);
      void pet.offsetWidth;
      return x;
    }
    function later(fn: () => void, ms: number) {
      clearTimeout(timer);
      timer = window.setTimeout(fn, ms);
    }
    function rest() {
      still();
      pet.classList.remove("left");
      play("sit");
      later(choose, perch ? 3500 + Math.random() * 3000 : 1800 + Math.random() * 1800);
    }
    async function perform(action: PetAction) {
      if (dragging) return;
      clearTimeout(timer);
      const id = ++request;
      const next = new Image();
      next.src = url(action);
      try { await next.decode(); } catch { if (!disposed && id === request) rest(); return; }
      if (disposed || id !== request) return;
      const x = still();
      pet.classList.remove("left");
      if (action === "walk" || action === "run") {
        const [left, right] = perch ? perchBounds() : [limit() * .14, limit() * .82];
        const to = Math.max(0, Math.min(limit(), x < (left + right) / 2 ? right : left));
        const speed = pet.offsetWidth * (action === "run" ? .393 * 48 / 28 : .31);
        const duration = Math.max(700, Math.abs(to - x) / speed * 1000);
        pet.classList.toggle("left", to < x);
        play(action);
        pet.style.transition = "translate " + duration + "ms linear";
        place(to);
        later(rest, duration);
      } else {
        play(action);
        later(rest, durations[action]);
      }
    }
    function choose() {
      if (reduced.matches || document.hidden) { later(choose, 2000); return; }
      if (perch) {
        if (perch.getBoundingClientRect().width > 45) void perform("walk");
        else later(choose, 4000);
        return;
      }
      if (!bag.length) {
        bag = [...ambient];
        for (let i = bag.length - 1; i > 0; i--) {
          const j = Math.floor(Math.random() * (i + 1));
          [bag[i], bag[j]] = [bag[j], bag[i]];
        }
      }
      void perform(bag.pop()!);
    }
    function drop() {
      perch = null;
      ++request;
      clearTimeout(timer);
      const x = still();
      play("fall");
      pet.style.transition = "translate 650ms cubic-bezier(.45,.05,.85,.6)";
      place(x, 0);
      later(rest, 700);
    }
    function syncPerch() {
      if (!perch || dragging) return;
      const box = perch.getBoundingClientRect(), view = scroll?.getBoundingClientRect();
      if (!perch.isConnected || !view || box.bottom <= view.top || box.top >= view.bottom) {
        drop();
        return;
      }
      pet.style.setProperty("--pet-y", perchHeight() + "px");
    }
    const down = (event: PointerEvent) => {
      if (event.button !== 0) return;
      event.preventDefault();
      pet.setPointerCapture(event.pointerId);
      fingers.set(event.pointerId, event);
      if (fingers.size === 1) {
        pressX = event.clientX; pressY = event.clientY;
        dragging = false; pinchDistance = 0;
      } else if (fingers.size === 2) {
        const [a, b] = [...fingers.values()];
        pinchDistance = Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY);
        pinchSize = pet.offsetWidth;
        dragging = true;
        ++request; clearTimeout(timer); still(); perch = null;
        play("lift");
      }
    };
    const move = (event: PointerEvent) => {
      if (!fingers.has(event.pointerId)) return;
      event.preventDefault();
      fingers.set(event.pointerId, event);
      if (!dragging && Math.hypot(event.clientX - pressX, event.clientY - pressY) < 5) return;
      if (!dragging) {
        dragging = true; ++request; clearTimeout(timer); still(); perch = null;
        pet.classList.remove("left"); play("lift");
      }
      const [a, b] = [...fingers.values()];
      if (b && pinchDistance > 0) {
        const distance = Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY);
        pet.style.setProperty("--pet-size", Math.round(Math.max(64, Math.min(200, pinchSize * distance / pinchDistance))) + "px");
      }
      const x = b ? (a.clientX + b.clientX) / 2 : a.clientX;
      const y = b ? (a.clientY + b.clientY) / 2 : a.clientY;
      const origin = rail.getBoundingClientRect();
      place(x - origin.left - pet.offsetWidth / 2, y - origin.top + pet.offsetHeight * .35);
    };
    const up = (event: PointerEvent) => {
      if (!fingers.delete(event.pointerId) || fingers.size) return;
      if (!dragging) { void perform("wave"); return; }
      dragging = false;
      if (event.type === "pointercancel") { drop(); return; }
      const view = scroll?.getBoundingClientRect();
      const bubble = [...(scroll?.querySelectorAll<HTMLElement>("[data-message-bubble]") || [])].filter(node => {
        const box = node.getBoundingClientRect();
        return view && box.bottom > view.top && box.top < view.bottom &&
          event.clientX >= box.left - 24 && event.clientX <= box.right + 24 &&
          event.clientY >= box.top - pet.offsetHeight * .65 && event.clientY <= box.bottom + 12;
      }).sort((a, b) => Math.abs(a.getBoundingClientRect().top - event.clientY) - Math.abs(b.getBoundingClientRect().top - event.clientY))[0];
      if (!bubble) { drop(); return; }
      perch = bubble;
      const [left, right] = perchBounds();
      const perchedX = Math.max(left, Math.min(right, event.clientX - rail.getBoundingClientRect().left - pet.offsetWidth / 2));
      play("sit");
      place(perchedX, perchHeight());
      later(choose, 4500);
    };
    const shared = (event: Event) => {
      const action = (event as CustomEvent<PetAction>).detail;
      if (Object.hasOwn(durations, action)) void perform(action);
    };
    const resize = new ResizeObserver(() => {
      still();
      syncPerch();
      if (!dragging && (mode === "walk" || mode === "run")) rest();
    });
    resize.observe(rail);
    place(limit() * .78);
    later(choose, 2600);
    window.addEventListener("veil:pet-action", shared);
    pet.addEventListener("pointerdown", down);
    pet.addEventListener("pointermove", move);
    pet.addEventListener("pointerup", up);
    pet.addEventListener("pointercancel", up);
    scroll?.addEventListener("scroll", syncPerch, { passive: true });
    return () => {
      disposed = true;
      clearTimeout(timer);
      resize.disconnect();
      window.removeEventListener("veil:pet-action", shared);
      pet.removeEventListener("pointerdown", down);
      pet.removeEventListener("pointermove", move);
      pet.removeEventListener("pointerup", up);
      pet.removeEventListener("pointercancel", up);
      scroll?.removeEventListener("scroll", syncPerch);
    };
  }, []);
  return (
    <div className="veil-chat-pet" ref={railRef}>
      <button type="button" ref={petRef} className="veil-chat-pet-body" aria-label="摸摸 Peter">
        <img ref={imageRef} src={url("sit")} alt="Peter 桌宠" draggable={false} />
      </button>
    </div>
  );
}
