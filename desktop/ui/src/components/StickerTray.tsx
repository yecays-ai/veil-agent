import { useEffect, useState } from "react";
import { GripVertical } from "lucide-react";
import { StickerImage } from "./ChatRichCards";
import type { StickerPayload } from "../types/veil";
import { fetchStickerCatalog, useStickerCatalog } from "../stickerCatalog";
import { api } from "../liveChat";
import { encodeFile } from "../useChatDelivery";
import { errorMessage, useAsyncTask } from "./uiPrimitives";

async function upload(file: File, pack: string) {
  const name = file.name.replace(/\.[^.]+$/, "").slice(0, 10) || "表情";
  return fetchStickerCatalog({ pack, name, data: await encodeFile(file) }, true);
}

const BTN = "px-2.5 py-1.5 rounded-xl text-xs cursor-pointer disabled:opacity-40";
const INPUT = "veil-card-strong min-w-0 rounded-xl p-2 text-xs";

export function StickerTray({ send }: { send: (sticker: StickerPayload) => void }) {
  const { packs } = useStickerCatalog();
  const [packId, setPackId] = useState("");
  const [manage, setManage] = useState(false);
  const [newName, setNewName] = useState("");
  const [links, setLinks] = useState("");
  const [status, setStatus] = useState("");
  const [pendingDelete, setPendingDelete] = useState("");
  const [dropTarget, setDropTarget] = useState("");
  const { busy, error, run } = useAsyncTask(true);
  const pack = packs.find((p) => p.id === packId) || packs[0];

  useEffect(() => {
    void fetchStickerCatalog().catch((e) => setStatus(errorMessage(e)));
  }, []);

  const exec = async (fn: () => Promise<void>) => {
    setStatus("");
    return (await run(async () => { await fn(); return true; })) === true;
  };
  const write = (body: Record<string, unknown>) =>
    exec(async () => {
      const r = await fetchStickerCatalog(body);
      if (r.pack) { setPackId(r.pack.id); setNewName(""); }
      setPendingDelete("");
    });
  const movePack = (id: string, targetId: string) => {
    if (id !== targetId) void write({ action: "move_pack", id, target_id: targetId });
  };
  const dragTarget = (e: React.PointerEvent<HTMLSpanElement>) => {
    const target = document.elementFromPoint(e.clientX, e.clientY)?.closest<HTMLElement>("[data-pack-id]");
    return target && e.currentTarget.closest("[role=tablist]")?.contains(target) ? target.dataset.packId || "" : "";
  };
  const rename = (target: HTMLInputElement, original: string, action: "rename" | "rename_pack", id: string) => {
    const name = target.value.trim();
    if (!name || name === original) return void (target.value = original);
    void write({ action, id, name }).then((ok) => { if (!ok) target.value = original; });
  };
  const remove = (action: "delete" | "delete_pack", id: string) => {
    const key = `${action}:${id}`;
    if (pendingDelete !== key) return setPendingDelete(key);
    void write({ action, id });
  };
  const importLinks = () =>
    exec(async () => {
      if (!pack || !links.trim()) return;
      const { rows, skipped: invalid } = await api<{ rows: { name: string; url: string }[]; skipped: string[] }>(
        "/api/stickers", { action: "parse", text: links },
      );
      const skipped = invalid.length;
      if (!rows.length) return setStatus(skipped ? `${skipped} 行无法识别` : "没有可导入的链接");
      let done = 0, added = 0, err = "";
      const failed: { name: string; url: string }[] = [];
      try {
        for (; done < rows.length; done += 10) {
          setStatus(`下载 ${Math.min(done + 10, rows.length)}/${rows.length}`);
          const result = await fetchStickerCatalog({ action: "add_links", pack: pack.id, rows: rows.slice(done, done + 10) });
          added += result.added || 0;
          failed.push(...(result.failed || []));
        }
      } catch (e) {
        err = errorMessage(e);
      } finally {
        const remaining = [...failed, ...rows.slice(done)];
        setLinks(remaining.map((r) => `${r.name}：${r.url}`).join("\n"));
        setStatus(`${err ? "中途出错：" + err + "。" : ""}添加 ${added} 张${remaining.length ? `，${remaining.length} 张待重试` : ""}${skipped ? `，${skipped} 行跳过` : ""}`);
      }
    });

  const notice = error || status || (pendingDelete && "删除后，旧聊天中的图片也将不可用。");
  return (
    <div className="flex-1 flex flex-col min-h-0 gap-1.5">
      <div className="flex gap-1.5 items-center shrink-0">
        <div className={`flex gap-1 veil-scroll flex-1 ${manage ? "flex-wrap max-h-28 overflow-y-auto" : "overflow-x-auto"}`} role="tablist">
          {packs.map((p) => (
            <button
              key={p.id}
              type="button"
              role="tab"
              aria-selected={p.id === pack?.id}
              data-pack-id={p.id}
              className={BTN + " whitespace-nowrap inline-flex items-center gap-1"}
              style={{
                background: p.id === pack?.id ? "var(--veil-accent-soft)" : "transparent",
                outline: dropTarget === p.id ? "1px solid var(--veil-accent)" : undefined,
              }}
              disabled={busy}
              onClick={() => { setPackId(p.id); setPendingDelete(""); }}
            >
              {manage && <span data-pack-grip className="touch-none select-none cursor-grab active:cursor-grabbing" aria-hidden="true"
                onPointerDown={(e) => { if (e.isPrimary && e.button === 0) e.currentTarget.setPointerCapture(e.pointerId); }}
                onPointerMove={(e) => { if (e.isPrimary && e.currentTarget.hasPointerCapture(e.pointerId)) setDropTarget(dragTarget(e)); }}
                onPointerUp={(e) => {
                  if (!e.isPrimary || !e.currentTarget.hasPointerCapture(e.pointerId)) return;
                  const target = dragTarget(e);
                  if (target) movePack(p.id, target);
                }}
                onLostPointerCapture={(e) => { if (e.isPrimary) setDropTarget(""); }}
              ><GripVertical className="w-4 h-4" /></span>}
              {p.name}
            </button>
          ))}
        </div>
        <button type="button" className={`veil-card-strong ${BTN}`} disabled={busy} onClick={() => { setManage((v) => !v); setPendingDelete(""); }}>
          {manage ? "完成" : "管理"}
        </button>
      </div>

      <div className="flex-1 min-h-0 overflow-y-auto veil-scroll space-y-2">
        {manage && (
          <div className="space-y-1.5">
            {packs.length > 1 && <div className="flex items-center justify-between gap-2 text-xs text-ink-muted">
              <span>拖动手柄排序</span>
              {pack && pack.id !== packs[0]?.id && <button type="button" className={BTN} disabled={busy} onClick={() => movePack(pack.id, packs[0].id)}>移到最前</button>}
            </div>}
            <div className="flex gap-2">
              <input value={newName} onChange={(e) => setNewName(e.target.value)} maxLength={10} placeholder="新图集" className={`${INPUT} flex-1`} />
              <button className={BTN} disabled={busy || !newName.trim()} onClick={() => void write({ action: "add_pack", name: newName })}>新建</button>
            </div>
            {pack && (
              <>
                <div className="flex gap-2">
                  <input
                    key={pack.id + pack.name}
                    defaultValue={pack.name}
                    maxLength={10}
                    aria-label="图集名称"
                    className={`${INPUT} flex-1`}
                    disabled={busy}
                    onKeyDown={(e) => { if (e.key === "Enter") e.currentTarget.blur(); }}
                    onBlur={(e) => rename(e.currentTarget, pack.name, "rename_pack", pack.id)}
                  />
                  <button className={BTN + " text-danger"} disabled={busy} onClick={() => remove("delete_pack", pack.id)}>
                    {pendingDelete === `delete_pack:${pack.id}` ? `确认删除 ${pack.stickers.length} 张？` : "删除图集"}
                  </button>
                </div>
                <div className="flex gap-2">
                  <textarea value={links} onChange={(e) => setLinks(e.target.value)} placeholder="表情名：图片链接" rows={2} className={`${INPUT} flex-1`} />
                  <button className={BTN} disabled={busy || !links.trim()} onClick={() => void importLinks()}>导入链接</button>
                </div>
                <label className={`veil-card-strong ${BTN} inline-block`}>
                  导入图片
                  <input
                    type="file"
                    multiple
                    accept="image/*"
                    className="sr-only"
                    disabled={busy}
                    onChange={(e) => {
                      const files = Array.from(e.target.files || []);
                      e.target.value = "";
                      void exec(async () => {
                        let ok = 0;
                        const failed: string[] = [];
                        for (const file of files) {
                          try {
                            if (file.size > 2 * 1024 * 1024) throw Error("超过 2MB");
                            await upload(file, pack.id);
                            ok++;
                          } catch {
                            failed.push(file.name);
                          }
                        }
                        setStatus(`导入 ${ok} 张${failed.length ? "，失败：" + failed.join("、") : ""}`);
                      });
                    }}
                  />
                </label>
              </>
            )}
          </div>
        )}

        <div className="grid grid-cols-4 sm:grid-cols-6 gap-1.5">
          {pack?.stickers.map((sticker) =>
            manage ? (
              <div key={sticker.id} className="veil-card-strong relative rounded-xl p-1.5 min-w-0">
                <StickerImage key={sticker.file} sticker={sticker} className="w-12 h-12 mx-auto object-contain" />
                <input
                  key={sticker.id + sticker.label}
                  defaultValue={sticker.label}
                  maxLength={10}
                  aria-label={`修改 ${sticker.label}`}
                  className="w-full text-xs bg-transparent text-center"
                  disabled={busy}
                  onKeyDown={(e) => { if (e.key === "Enter") e.currentTarget.blur(); }}
                  onBlur={(e) => rename(e.currentTarget, sticker.label, "rename", sticker.id)}
                />
                <button
                  className="absolute top-1 right-1 text-xs cursor-pointer text-danger"
                  disabled={busy}
                  aria-label={`${pendingDelete === `delete:${sticker.id}` ? "确认删除" : "删除"} ${sticker.label}`}
                  onClick={() => remove("delete", sticker.id)}
                >
                  {pendingDelete === `delete:${sticker.id}` ? "确定？" : "×"}
                </button>
              </div>
            ) : (
              <button key={sticker.id} type="button" onClick={() => send(sticker)} className="flex flex-col items-center gap-1 p-1.5 rounded-xl cursor-pointer" title={sticker.label}>
                <StickerImage key={sticker.file} sticker={sticker} className="w-14 h-14 object-contain" />
                <span className="text-[11px] truncate max-w-full text-ink-muted">{sticker.label}</span>
              </button>
            ),
          )}
        </div>
        {!notice && !pack?.stickers.length && <p className="text-xs text-center py-3 text-ink-muted">还没有表情包</p>}
      </div>
      {notice && <p role="status" className="text-xs shrink-0 text-ink-muted">{notice}</p>}
    </div>
  );
}
