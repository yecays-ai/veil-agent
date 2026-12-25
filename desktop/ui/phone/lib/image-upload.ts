import { useEffect, useState } from "react";
import type { BuiltinAppId } from "../model/types";

export const POLAROID_CROP = { shape: "portrait", title: "调整拍立得", useOriginal: true } as const;
export type Slot = "wallpaper" | "polaroid" | `icon:${BuiltinAppId}`;
const legacyKeys = {
  wallpaper: "veil.phone.desktop.wallpaper.v1",
  polaroid: "veil.phone.polaroid.photo.v1",
};

export function readLegacyTheme() {
  const raw = localStorage.getItem("companion-phone.appearance.v1");
  try { return raw ? JSON.parse(raw) : null; }
  catch { return null; } // A damaged v1 cache is not the current IndexedDB theme.
}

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

async function readAsset<T = string | null>(id: string) {
  const db = await openAssets();
  return new Promise<{ value?: T; blob?: Blob } | undefined>((resolve, reject) => {
    const req = db.transaction("assets").objectStore("assets").get(id);
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

export async function readPhoto(slot: Slot, fallback?: string) {
  // Each editable slot owns one row; replacing a photo never leaves an orphan blob.
  const saved = await readAsset("phone:" + slot);
  if (saved) return saved.value ?? null; // An explicitly cleared slot must not resurrect old photos.
  let source: unknown = fallback;
  if (slot === "wallpaper" || slot === "polaroid") {
    source = localStorage.getItem(legacyKeys[slot]);
    if (slot === "wallpaper" && source === null) {
      source = readLegacyTheme()?.current?.profile?.wallpaper?.source;
    }
  }
  return resolvePhoto(source);
}

export async function resolvePhoto(source: unknown) {
  if (typeof source !== "string" || !source) return null;
  if (/^(data:image\/(png|jpeg|webp|gif);base64,|https?:\/\/)/i.test(source)) return source;
  if (!/^appearance-asset:[a-f0-9]{64}$/.test(source)) return null;
  const blob = (await readAsset(source.slice(17)))?.blob;
  if (!blob) throw Error("旧主题图片未找到，无法完整恢复。");
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(blob);
  });
}

export function usePhonePhoto(slot: Slot, fallback?: string) {
  const [photo, setPhoto] = useState<string | null>(null);
  const eventName = "veil:photo:" + slot;
  useEffect(() => {
    let loading = true;
    setPhoto(null);
    void readPhoto(slot, fallback).then(value => { if (loading) setPhoto(value); }).catch(() => {});
    const changed = (event: Event) => {
      loading = false;
      setPhoto((event as CustomEvent<string | null>).detail);
    };
    window.addEventListener(eventName, changed);
    return () => { loading = false; window.removeEventListener(eventName, changed); };
  }, [slot, fallback, eventName]);

  const save = (value: string | null) => savePhotos({ [slot]: value });
  return [photo, save] as const;
}

export async function readPresetList<T>() {
  return (await readAsset<T>("phone:theme-presets"))?.value;
}

export async function savePresetList<T>(presets: T) {
  return writeAssets({ "phone:theme-presets": presets });
}

async function writeAssets(values: Record<string, unknown>) {
  try {
    const db = await openAssets();
    await new Promise<void>((resolve, reject) => {
      const tx = db.transaction("assets", "readwrite");
      tx.oncomplete = () => resolve();
      tx.onabort = tx.onerror = () => reject(tx.error);
      for (const [id, value] of Object.entries(values)) tx.objectStore("assets").put({ id, value });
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
