import { useEffect, useState } from "react";
import type { BuiltinAppId } from "../model/types";

export const POLAROID_CROP = { shape: "portrait", title: "调整拍立得", useOriginal: true } as const;
export type Slot = "wallpaper" | "polaroid" | `icon:${BuiltinAppId}`;
let database: Promise<IDBDatabase> | undefined;
function openAssets() {
  if (!database) {
    database = new Promise<IDBDatabase>((resolve, reject) => {
      const req = indexedDB.open("veil-appearance-images-v1", 1);
      req.onupgradeneeded = () => req.result.createObjectStore("assets", { keyPath: "id" });
      req.onsuccess = () => {
        const db = req.result;
        db.onversionchange = () => { db.close(); database = undefined; };
        resolve(db);
      };
      req.onerror = () => reject(req.error);
    }).catch(error => { database = undefined; throw error; });
  }
  return database;
}

export async function readAsset<T = string | null>(id: string) {
  const db = await openAssets();
  return new Promise<{ value?: T; blob?: Blob } | undefined>((resolve, reject) => {
    const req = db.transaction("assets").objectStore("assets").get(id);
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

export async function readPhoto(slot: Slot) {
  return (await readAsset("phone:" + slot))?.value ?? null;
}

export function imageSource(value: unknown): string | null {
  if (typeof value !== "string" || !value) return null;
  const data = /^data:image\/(png|jpeg|webp|gif);base64,([a-z0-9+/]+={0,2})$/i.exec(value);
  if (data && value.length <= 5_000_000) {
    try {
      const bytes = atob(data[2]);
      const valid = {
        png: bytes.startsWith("\x89PNG\r\n\x1a\n"),
        jpeg: bytes.startsWith("\xff\xd8"),
        webp: bytes.startsWith("RIFF") && bytes.slice(8, 12) === "WEBP",
        gif: bytes.startsWith("GIF87a") || bytes.startsWith("GIF89a"),
      };
      if (valid[data[1].toLowerCase() as keyof typeof valid]) return value;
    } catch {}
  }
  if (/^https?:\/\//i.test(value) && value.length <= 5000) {
    try {
      const url = new URL(value);
      if (url.hostname && !url.username && !url.password) return url.href;
    } catch {}
  }
  return null;
}

export function usePhonePhoto(slot: Slot) {
  const [photo, setPhoto] = useState<string | null>(null);
  const eventName = "veil:photo:" + slot;
  useEffect(() => {
    let loading = true;
    setPhoto(null);
    void readPhoto(slot).then(value => { if (loading) setPhoto(value); }).catch(() => {});
    const changed = (event: Event) => {
      loading = false;
      setPhoto((event as CustomEvent<string | null>).detail);
    };
    window.addEventListener(eventName, changed);
    return () => { loading = false; window.removeEventListener(eventName, changed); };
  }, [slot, eventName]);

  const save = (value: string | null) => savePhotos({ [slot]: value });
  return [photo, save] as const;
}

export async function readPresetList<T>() {
  return (await readAsset<T>("phone:theme-presets"))?.value;
}

export async function savePresetList<T>(presets: T) {
  return writeAssets({ "phone:theme-presets": presets });
}

export async function writeAssets(values: Record<string, unknown>, onlyMissing = false) {
  try {
    const db = await openAssets();
    await new Promise<void>((resolve, reject) => {
      const tx = db.transaction("assets", "readwrite");
      tx.oncomplete = () => resolve();
      tx.onabort = tx.onerror = () => reject(tx.error);
      const store = tx.objectStore("assets");
      for (const [id, value] of Object.entries(values)) {
        if (!onlyMissing) store.put({ id, value });
        else {
          const req = store.get(id);
          req.onsuccess = () => { if (!req.result) store.put({ id, value }); };
        }
      }
    });
  } catch {
    throw Error("图片未保存，请检查浏览器的可用存储空间后重试。");
  }
}

export async function savePhotos(photos: Partial<Record<Slot, string | null>>) {
  await writeAssets(Object.fromEntries(Object.entries(photos).map(([slot, value]) => ["phone:" + slot, value])));
  for (const [slot, value] of Object.entries(photos)) {
    window.dispatchEvent(new CustomEvent("veil:photo:" + slot, { detail: value }));
  }
}
