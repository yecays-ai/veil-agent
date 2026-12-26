import { useEffect, useRef, type RefObject } from "react";
import { api } from "../liveChat";
import type { ChatMessage } from "../types/veil";

export function useReadReceipts(scrollContainerRef: RefObject<HTMLDivElement | null>, messages: ChatMessage[]) {
  const viewed = useRef(new Set<string>());

  useEffect(() => {
    const el = scrollContainerRef.current;
    if (!el) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const queued = new Set<string>();
    let active = true;
    const flush = () => {
      timer = undefined;
      const ids = [...queued].slice(0, 100);
      ids.forEach((id) => queued.delete(id));
      if (ids.length) {
        void api("/api/message/action", { action: "read", message_ids: ids }).catch(() => {
          for (const id of ids) viewed.current.delete(id);
        });
      }
      if (queued.size) timer = setTimeout(flush, 80);
    };
    const observer = new IntersectionObserver((entries) => {
      if (!active) return;
      for (const { target, isIntersecting } of entries) {
        const id = (target as HTMLElement).dataset.readMessage;
        if (!id || !isIntersecting || document.hidden || !document.hasFocus() || viewed.current.has(id)) continue;
        viewed.current.add(id);
        queued.add(id);
        observer.unobserve(target);
      }
      if (queued.size && !timer) timer = setTimeout(flush, 80);
    }, { root: el });
    const refresh = () => {
      el.querySelectorAll("[data-read-message]").forEach((node) => {
        observer.unobserve(node);
        observer.observe(node);
      });
    };
    refresh();
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      active = false;
      observer.disconnect();
      clearTimeout(timer);
      queued.forEach((id) => viewed.current.delete(id));
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [messages, scrollContainerRef]);
}
