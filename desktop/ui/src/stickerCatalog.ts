import { useSyncExternalStore } from "react";
import { api } from "./liveChat";
import type { StickerCatalog } from "./types/veil";

type StickerApiResult = {
  packs: { id: string; name: string; stickers: { id: string; name: string; file: string }[] }[];
  history?: Record<string, string>;
  pack?: { id: string };
  rows?: { name: string; url: string }[];
  failed?: { name: string; url: string }[];
  added?: number;
  skipped?: unknown[];
};

let cachedStickers: StickerCatalog = { packs: [], history: {} };
let stickerRev = 0;
const stickerListeners = new Set<() => void>();

const getStickerCatalog = () => cachedStickers;
function subscribeStickerCatalog(listener: () => void) {
  stickerListeners.add(listener);
  return () => {
    stickerListeners.delete(listener);
  };
}

export function useStickerCatalog() {
  return useSyncExternalStore(subscribeStickerCatalog, getStickerCatalog);
}

export async function fetchStickerCatalog(body?: Record<string, unknown>, upload = false) {
  const rev = ++stickerRev;
  const data = await api<StickerApiResult>(upload ? "/api/stickers/upload" : "/api/stickers", body);
  const packs = await Promise.all(
    data.packs.map(async (pack) => ({
      id: pack.id || pack.name,
      name: pack.name,
      stickers: await Promise.all(
        pack.stickers.map(async (sticker) => ({
          id: sticker.id,
          label: sticker.name,
          file: sticker.file,
          url: await window.veilDesktop.stickerUrl(sticker.file).catch(() => undefined),
          sendText: "[表情包：" + pack.name + "/" + sticker.name + "]",
        })),
      ),
    })),
  );
  if (rev === stickerRev) {
    cachedStickers = { packs, history: data.history || {} };
    stickerListeners.forEach((fn) => fn());
  }
  return data;
}
