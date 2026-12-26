import { useEffect, useRef, useState, type RefObject } from "react";
import { api } from "../liveChat";
import type { ChatMessage } from "../types/veil";
import { errorMessage } from "./uiPrimitives";

export function isBubbleTranslationText(text: string) {
  const prose = text
    .replace(/\x60{3}[\s\S]*?(?:\x60{3}|$)|\x60[^\x60\n]+\x60|https?:\/\/[^\s<>\x60\u3000-\u303f\uff00-\uffef]*[^\s<>\x60\u3000-\u303f\uff00-\uffef.,!?;:)]/g, " ")
    .normalize("NFKC");
  return /[\u3400-\u9fff]/.test(prose) ? /[A-Za-z]{2,}/.test(prose) : /[A-Za-z]/.test(prose);
}

type Translation = { text: string; failed?: boolean };

export function useBubbleTranslations(
  root: RefObject<HTMLDivElement | null>,
  messages: ChatMessage[],
  enabled: boolean,
) {
  const cache = useRef(new Map<string, Translation>());
  const inFlight = useRef(new Set<string>());
  const [, refresh] = useState(0);
  const pending = useRef(new Set<string>());

  useEffect(() => {
    if (!enabled) return;
    const results = cache.current;
    const previousSize = results.size;
    for (const [text, result] of results) {
      if (result.failed) results.delete(text);
    }
    if (results.size !== previousSize) refresh((n) => n + 1);
  }, [enabled]);

  useEffect(() => {
    const el = root.current;
    if (!enabled || !el) return;
    // Requests can outlive a render. Keep one concurrency limit across message updates.
    const queue = pending.current;
    let active = true;

    async function translate(text: string) {
      inFlight.current.add(text);
      try {
        const result = await api<{ translation?: string; error?: string }>("/api/chat/translate", { text });
        cache.current.set(text, {
          text: result.translation || result.error || "翻译失败",
          failed: !result.translation,
        });
      } catch (e) {
        cache.current.set(text, { text: errorMessage(e, "翻译失败"), failed: true });
      } finally {
        inFlight.current.delete(text);
        refresh((n) => n + 1);
        drain();
      }
    }

    function drain() {
      for (const text of queue) {
        if (inFlight.current.size >= 3) break;
        queue.delete(text);
        void translate(text);
      }
    }

    const visible = new IntersectionObserver((entries) => {
      if (!active) return;
      for (const { target, isIntersecting } of entries) {
        if (!isIntersecting) continue;
        visible.unobserve(target);
        const text = (target as HTMLElement).dataset.translationText;
        if (!text || cache.current.has(text) || inFlight.current.has(text)) continue;
        if (Array.from(text).length > 3000) {
          cache.current.set(text, { text: "这条太长，未翻译（最多 3000 字）。" });
          refresh((n) => n + 1);
        } else {
          queue.add(text);
        }
      }
      drain();
    }, { root: el });
    el.querySelectorAll("[data-translation-text]").forEach((node) => visible.observe(node));
    return () => {
      active = false;
      visible.disconnect();
      queue.clear();
    };
  }, [enabled, messages, root]);

  return cache.current;
}
