import { useEffect, useRef, type RefObject } from "react";
import { api } from "../liveChat";
import type { ChatMessage } from "../types/veil";
import { chatCovered } from "../mobileTransport";

export function useReadReceipts(scrollContainerRef: RefObject<HTMLDivElement | null>, messages: ChatMessage[]) {
  const viewed = useRef(new Set<string>());
  const syncNodes = useRef(() => {});
  const hasMessages = messages.length > 0;

  useEffect(() => {
    const el = scrollContainerRef.current;
    if (!el || !hasMessages) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const queued = new Set<string>();
    const observed = new WeakMap<Element, string>();
    let active = true;
    async function report(ids: string[]) {
      const body = { action: "read", message_ids: ids };
      // Already visible and unobserved. A transient failure gets one more attempt.
      for (let attempt = 0; attempt < 2; attempt++) {
        try {
          await api("/api/message/action", body);
          return;
        } catch (error) {
          const status = (error as { status?: number })?.status;
          if (attempt > 0 || (status !== 409 && status !== 503)) break;
          await new Promise((resolve) => setTimeout(resolve, 500));
          if (scrollContainerRef.current !== el) break;
        }
      }
      for (const id of ids) viewed.current.delete(id);
    }

    const flush = () => {
      timer = undefined;
      const ids = [...queued].slice(0, 100);
      ids.forEach((id) => queued.delete(id));
      if (ids.length) void report(ids);
      if (queued.size) timer = setTimeout(flush, 80);
    };
    const observer = new IntersectionObserver((entries) => {
      if (!active || document.hidden || !document.hasFocus() || chatCovered()) return;
      for (const { target, isIntersecting } of entries) {
        const id = (target as HTMLElement).dataset.readMessage;
        if (!id || !isIntersecting || viewed.current.has(id)) continue;
        viewed.current.add(id);
        queued.add(id);
        observer.unobserve(target);
        observed.delete(target);
      }
      if (queued.size && !timer) timer = setTimeout(flush, 80);
    }, { root: el });
    const observeNew = () => {
      el.querySelectorAll<HTMLElement>("[data-read-message]").forEach((node) => {
        const id = node.dataset.readMessage;
        if (!id || viewed.current.has(id) || observed.get(node) === id) return;
        observed.set(node, id);
        observer.observe(node);
      });
    };
    const refresh = () => {
      el.querySelectorAll<HTMLElement>("[data-read-message]").forEach((node) => {
        const id = node.dataset.readMessage;
        if (!id || viewed.current.has(id)) return;
        observed.set(node, id);
        observer.unobserve(node);
        observer.observe(node);
      });
    };
    syncNodes.current = observeNew;
    const overlays = new MutationObserver(() => {
      if (!chatCovered()) refresh();
    });
    overlays.observe(document.body, { childList: true });
    observeNew();
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      active = false;
      syncNodes.current = () => {};
      overlays.disconnect();
      observer.disconnect();
      clearTimeout(timer);
      queued.forEach((id) => viewed.current.delete(id));
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [scrollContainerRef, hasMessages]);

  useEffect(() => {
    syncNodes.current();
  }, [messages]);
}
