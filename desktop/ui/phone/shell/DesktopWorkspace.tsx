import { useEffect, useRef, useState } from "react";
import { Check, Minus, Plus } from "lucide-react";
import { APP_REGISTRY, isFolderId } from "../model/apps";
import {
  GRID_COLS,
  GRID_ROWS,
  PAGE_MAX,
  WIDGET_SPAN,
  WIDGETS,
  type BuiltinAppId,
  type DesktopState,
  type FolderId,
  type LivePhoneSummary,
  type TileId,
  type WidgetInstance,
} from "../model/types";
import {
  mergeIconsIntoFolder,
  moveIconToCell,
  moveIconToDock,
  moveWidgetToCell,
} from "../model/layoutStore";
import { AppIconGraphic } from "./AppIconGraphic";
import { WidgetCard } from "../widgets/WidgetCard";

interface DesktopWorkspaceProps {
  state: DesktopState;
  summary: LivePhoneSummary;
  currentPage: number;
  editMode: boolean;
  onChangePage: (page: number) => void;
  onChangeEditMode: (edit: boolean) => void;
  onUpdateState: (updater: (prev: DesktopState) => DesktopState) => void;
  onOpenApp: (appId: BuiltinAppId) => void;
  onOpenFolder: (folderId: FolderId) => void;
  onOpenWidgetPicker: () => void;
}

type DragItem =
  | { kind: "icon"; id: TileId; fromDock: boolean }
  | { kind: "widget"; id: string; widget: WidgetInstance };

interface ActiveDrag {
  item: DragItem;
  x: number;
  y: number;
  mergeTargetId: TileId | null;
  overDock: boolean;
}

export function DesktopWorkspace(props: DesktopWorkspaceProps) {
  const { state, currentPage, editMode, onChangePage, onUpdateState } = props;
  const viewportRef = useRef<HTMLDivElement>(null);
  const pageRefs = useRef<(HTMLElement | null)[]>([]);
  const dockRef = useRef<HTMLDivElement>(null);

  const [swipeOffset, setSwipeOffset] = useState(0);
  const swipeRef = useRef<{
    pointerId: number;
    startX: number;
    startY: number;
    dragging: boolean;
  } | null>(null);

  const [activeDrag, setActiveDrag] = useState<ActiveDrag | null>(null);
  const dragRef = useRef<{
    pointerId: number;
    item: DragItem;
    startX: number;
    startY: number;
    started: boolean;
    longPressTimer: number | null;
    edgeFlipTimer: number | null;
  } | null>(null);
  const suppressClickRef = useRef(false);

  const latestRef = useRef({ state, currentPage, editMode });
  latestRef.current = { state, currentPage, editMode };

  const computeDropTarget = (clientX: number, clientY: number, item: DragItem) => {
    const { currentPage: page, state: cur } = latestRef.current;

    const dockEl = dockRef.current;
    if (item.kind === "icon" && !isFolderId(item.id) && dockEl) {
      const rect = dockEl.getBoundingClientRect();
      if (
        clientX >= rect.left - 12 &&
        clientX <= rect.right + 12 &&
        clientY >= rect.top - 16 &&
        clientY <= rect.bottom + 24
      ) {
        const ratio = (clientX - rect.left) / Math.max(1, rect.width);
        const index = Math.round(ratio * cur.dock.length);
        return { overDock: true, dockIndex: index, cell: null, mergeTargetId: null };
      }
    }

    const pageEl = pageRefs.current[page];
    if (!pageEl) return { overDock: false, dockIndex: 0, cell: null, mergeTargetId: null };

    const rect = pageEl.getBoundingClientRect();
    const padX = 20;
    const innerW = Math.max(1, rect.width - padX * 2);
    const innerH = Math.max(1, rect.height - 14);
    const relX = (clientX - (rect.left + padX)) / innerW;
    const relY = (clientY - (rect.top + 6)) / innerH;

    const col = Math.max(1, Math.min(GRID_COLS, Math.floor(relX * GRID_COLS) + 1));
    const row = Math.max(1, Math.min(GRID_ROWS, Math.floor(relY * GRID_ROWS) + 1));

    let mergeTargetId: TileId | null = null;
    if (item.kind === "icon" && !isFolderId(item.id)) {
      const hitIcon = cur.icons.find(
        (i) => i.page === page && i.row === row && i.col === col && i.id !== item.id,
      );
      if (hitIcon) {
        const cellCenterX = rect.left + padX + ((col - 0.5) / GRID_COLS) * innerW;
        const cellCenterY = rect.top + 6 + ((row - 0.5) / GRID_ROWS) * innerH;
        const dist = Math.hypot(clientX - cellCenterX, clientY - cellCenterY);
        if (dist < 24) {
          mergeTargetId = hitIcon.id;
        }
      }
    }

    return { overDock: false, dockIndex: 0, cell: { page, row, col }, mergeTargetId };
  };

  const clearTimers = () => {
    const d = dragRef.current;
    if (!d) return;
    if (d.longPressTimer !== null) { window.clearTimeout(d.longPressTimer); d.longPressTimer = null; }
    if (d.edgeFlipTimer !== null) { window.clearTimeout(d.edgeFlipTimer); d.edgeFlipTimer = null; }
  };

  useEffect(() => {
    const handlePointerMove = (e: PointerEvent) => {
      const d = dragRef.current;
      if (!d || e.pointerId !== d.pointerId) return;

      const dx = e.clientX - d.startX;
      const dy = e.clientY - d.startY;
      const dist = Math.hypot(dx, dy);

      if (!d.started) {
        if (latestRef.current.editMode && dist > 6) {
          clearTimers();
          d.started = true;
          suppressClickRef.current = true;
        } else if (!latestRef.current.editMode && dist > 10) {
          clearTimers();
          dragRef.current = null;
          return;
        } else {
          return;
        }
      }

      e.preventDefault();
      const target = computeDropTarget(e.clientX, e.clientY, d.item);
      setActiveDrag({
        item: d.item,
        x: e.clientX,
        y: e.clientY,
        mergeTargetId: target.mergeTargetId,
        overDock: target.overDock,
      });

      const vp = viewportRef.current?.getBoundingClientRect();
      if (vp) {
        const nearLeft = e.clientX < vp.left + 28 && latestRef.current.currentPage > 0;
        const nearRight =
          e.clientX > vp.right - 28 &&
          latestRef.current.currentPage < latestRef.current.state.pageCount;
        if (nearLeft || nearRight) {
          if (d.edgeFlipTimer === null) {
            d.edgeFlipTimer = window.setTimeout(() => {
              d.edgeFlipTimer = null;
              const { currentPage: p, state: cur } = latestRef.current;
              if (nearLeft && p > 0) {
                onChangePage(p - 1);
              } else if (nearRight) {
                if (p + 1 >= cur.pageCount) {
                  if (cur.pageCount >= PAGE_MAX) return;
                  onUpdateState((prev) => ({ ...prev, pageCount: prev.pageCount + 1 }));
                }
                onChangePage(p + 1);
              }
            }, 460);
          }
        } else if (d.edgeFlipTimer !== null) {
          window.clearTimeout(d.edgeFlipTimer);
          d.edgeFlipTimer = null;
        }
      }
    };

    const handlePointerUp = (e: PointerEvent) => {
      const d = dragRef.current;
      if (!d || e.pointerId !== d.pointerId) return;
      clearTimers();

      if (d.started && e.type !== "pointercancel") {
        const target = computeDropTarget(e.clientX, e.clientY, d.item);
        if (d.item.kind === "icon") {
          const { id, fromDock } = d.item;
          if (target.overDock) {
            onUpdateState((prev) => moveIconToDock(prev, id, target.dockIndex));
          } else if (target.mergeTargetId && !isFolderId(id)) {
            onUpdateState((prev) =>
              mergeIconsIntoFolder(prev, id, fromDock, target.mergeTargetId!),
            );
          } else if (target.cell) {
            const { page, row, col } = target.cell;
            onUpdateState((prev) => moveIconToCell(prev, id, fromDock, page, row, col));
          }
        } else if (d.item.kind === "widget" && target.cell) {
          const { page, row, col } = target.cell;
          const [rSpan, cSpan] = WIDGET_SPAN[d.item.widget.size];
          const anchorRow = row - Math.floor(rSpan / 2);
          const anchorCol = col - Math.floor(cSpan / 2);
          onUpdateState((prev) => moveWidgetToCell(prev, d.item.id, page, anchorRow, anchorCol));
        }

      }
      if (d.started) {
        setActiveDrag(null);
        window.setTimeout(() => {
          suppressClickRef.current = false;
        }, 120);
      }

      dragRef.current = null;
    };

    const sub = new AbortController();
    window.addEventListener("pointermove", handlePointerMove, { passive: false, signal: sub.signal });
    window.addEventListener("pointerup", handlePointerUp, { signal: sub.signal });
    window.addEventListener("pointercancel", handlePointerUp, { signal: sub.signal });
    return () => {
      clearTimers();
      sub.abort();
    };
  }, [onChangePage, onUpdateState]);

  const startItemPointerDown = (e: React.PointerEvent, item: DragItem) => {
    if (e.button !== 0) return;
    dragRef.current = {
      pointerId: e.pointerId,
      item,
      startX: e.clientX,
      startY: e.clientY,
      started: false,
      longPressTimer: null,
      edgeFlipTimer: null,
    };

    if (!editMode) {
      dragRef.current.longPressTimer = window.setTimeout(() => {
        const d = dragRef.current;
        if (!d) return;
        d.longPressTimer = null;
        d.started = true;
        suppressClickRef.current = true;
        props.onChangeEditMode(true);
        if (navigator.vibrate) navigator.vibrate(14);
        setActiveDrag({
          item: d.item,
          x: d.startX,
          y: d.startY,
          mergeTargetId: null,
          overDock: false,
        });
      }, 380);
    }
  };

  const handlePagerPointerDown = (e: React.PointerEvent) => {
    if (activeDrag) return;
    if (currentPage === 0 && e.clientX < 18 && !editMode) return;
    swipeRef.current = {
      pointerId: e.pointerId,
      startX: e.clientX,
      startY: e.clientY,
      dragging: false,
    };
  };

  const handlePagerPointerMove = (e: React.PointerEvent) => {
    const s = swipeRef.current;
    if (!s || e.pointerId !== s.pointerId || activeDrag) return;
    if (dragRef.current && (editMode || dragRef.current.started)) return;

    const dx = e.clientX - s.startX;
    const dy = e.clientY - s.startY;
    if (!s.dragging && Math.abs(dx) > 12 && Math.abs(dx) > Math.abs(dy)) {
      s.dragging = true;
      clearTimers();
      dragRef.current = null;
    }
    if (s.dragging) {
      const atLeftEdge = currentPage === 0 && dx > 0;
      const atRightEdge = currentPage >= state.pageCount - 1 && dx < 0;
      setSwipeOffset(atLeftEdge || atRightEdge ? dx * 0.28 : dx);
    }
  };

  const handlePagerPointerUp = (e: React.PointerEvent) => {
    const s = swipeRef.current;
    if (!s || e.pointerId !== s.pointerId) return;
    if (s.dragging && e.type !== "pointercancel") {
      const width = viewportRef.current?.clientWidth || 360;
      const threshold = width * 0.18;
      if (swipeOffset < -threshold && currentPage < state.pageCount - 1) {
        onChangePage(currentPage + 1);
      } else if (swipeOffset > threshold && currentPage > 0) {
        onChangePage(currentPage - 1);
      }
      suppressClickRef.current = true;
      window.setTimeout(() => {
        suppressClickRef.current = false;
      }, 80);
    }
    setSwipeOffset(0);
    swipeRef.current = null;
  };

  const renderTileVisual = (tileId: TileId, inDock = false) => {
    if (isFolderId(tileId)) {
      const folder = state.folders[tileId];
      const preview = folder?.apps.slice(0, 4) ?? [];
      return (
        <>
          <div className="app-icon-box">
            <div className="folder-mini-grid grid gap-1">
              {preview.map((appId) => (
                <AppIconGraphic key={appId} id={appId} mini source={state.iconImages?.[appId]} />
              ))}
            </div>
          </div>
          {!inDock && <span className="app-icon-label">{folder?.name ?? "文件夹"}</span>}
        </>
      );
    }

    return (
      <>
        <AppIconGraphic id={tileId} source={state.iconImages?.[tileId]} />
        {!inDock && <span className="app-icon-label">{APP_REGISTRY[tileId].name}</span>}
      </>
    );
  };

  const pages = Array.from({ length: state.pageCount }, (_, i) => i);
  const renderRemoveBtn = (label: string, onRemove: () => void) => (
    <button
      type="button"
      className="widget-remove-btn"
      aria-label={label}
      onPointerDown={(e) => e.stopPropagation()}
      onClick={(e) => { e.stopPropagation(); onRemove(); }}
    >
      <Minus size={12} />
    </button>
  );
  const activateOnKey = (event: React.KeyboardEvent<HTMLElement>) => {
    if (event.target === event.currentTarget && (event.key === "Enter" || event.key === " ")) {
      event.preventDefault();
      event.currentTarget.click();
    }
  };
  const renderAppTile = (id: TileId, fromDock: boolean, gridStyle?: React.CSSProperties) => {
    const isSource = activeDrag?.item.kind === "icon" && activeDrag.item.id === id;
    const isMergeTarget = !fromDock && activeDrag?.mergeTargetId === id;
    const folder = isFolderId(id);
    return (
      <div
        key={id}
        data-app-id={id}
        role={!editMode || folder ? "button" : undefined}
        tabIndex={!editMode || folder ? 0 : undefined}
        aria-label={folder ? state.folders[id]?.name : APP_REGISTRY[id].name}
        onKeyDown={activateOnKey}
        className={`app-tile ${isSource ? "is-dragging-source" : ""} ${isMergeTarget ? "is-merge-target" : ""}`}
        style={gridStyle}
        onPointerDown={(e) => startItemPointerDown(e, { kind: "icon", id, fromDock })}
        onClick={() => {
          if (suppressClickRef.current) return;
          if (folder) props.onOpenFolder(id);
          else if (!editMode) props.onOpenApp(id);
        }}
      >
        {editMode && !folder && renderRemoveBtn(
          fromDock ? `移除 Dock 中的 ${APP_REGISTRY[id].name}` : `移除 ${APP_REGISTRY[id].name}`,
          () => onUpdateState((prev) => fromDock
            ? { ...prev, dock: prev.dock.filter((x) => x !== id) }
            : { ...prev, icons: prev.icons.filter((i) => i.id !== id) }),
        )}
        {renderTileVisual(id, fromDock)}
      </div>
    );
  };

  return (
    <>
      {editMode && (
        <div className="edit-topbar absolute left-4 right-4 z-45 flex items-center justify-between pointer-events-none">
          <button type="button" className="edit-pill-btn" onClick={props.onOpenWidgetPicker}>
            <Plus size={14} /><span>小组件与风格</span>
          </button>
          <button type="button" className="edit-pill-btn" onClick={() => props.onChangeEditMode(false)}>
            <Check size={14} /><span>完成</span>
          </button>
        </div>
      )}

      <main className={`desktop-workspace relative z-1 flex-auto min-h-0 flex flex-col overflow-hidden ${editMode ? "is-edit" : ""}`} style={{ touchAction: "none" }}>
        <div
          ref={viewportRef}
          className="flex-auto min-h-0 w-full overflow-hidden relative"
          onPointerDown={handlePagerPointerDown}
          onPointerMove={handlePagerPointerMove}
          onPointerUp={handlePagerPointerUp}
          onPointerCancel={handlePagerPointerUp}
        >
          <div
            className="flex h-full w-full will-change-transform"
            style={{
              transform: `translate3d(calc(${-currentPage * 100}% + ${swipeOffset}px), 0, 0)`,
              transition: swipeOffset !== 0 ? "none" : "transform 0.34s cubic-bezier(0.22, 1, 0.36, 1)",
            }}
          >
            {pages.map((pageIndex) => (
              <section
                key={pageIndex}
                ref={(el) => { pageRefs.current[pageIndex] = el; }}
                className="desktop-page size-full grid grid-cols-4 grid-rows-6 gap-x-3.5 gap-y-2.5 items-center justify-items-center relative"
                aria-label={`桌面第 ${pageIndex + 1} 页`}
                inert={pageIndex !== currentPage}
              >
                {state.widgets.filter((w) => w.page === pageIndex).map((widget) => {
                  const [rSpan, cSpan] = WIDGET_SPAN[widget.size];
                  const isSource = activeDrag?.item.kind === "widget" && activeDrag.item.id === widget.id;
                  const entry = WIDGETS.find(item => item.kind === widget.kind);
                  const opens = entry && "opens" in entry ? entry.opens : null;
                  return (
                    <div
                      key={widget.id}
                      role={!editMode && opens ? "button" : undefined}
                      tabIndex={!editMode && opens ? 0 : undefined}
                      aria-label={opens ? entry?.title : undefined}
                      onKeyDown={opens ? activateOnKey : undefined}
                      className={`widget-tile relative size-full flex items-stretch justify-stretch cursor-pointer ${isSource ? "is-dragging-source" : ""}`}
                      style={{ gridRow: `${widget.row} / span ${rSpan}`, gridColumn: `${widget.col} / span ${cSpan}` }}
                      onPointerDown={(e) => startItemPointerDown(e, { kind: "widget", id: widget.id, widget })}
                      onClick={() => {
                        if (suppressClickRef.current || editMode) return;
                        if (opens) props.onOpenApp(opens);
                      }}
                    >
                      {editMode && renderRemoveBtn("移除小组件", () => onUpdateState(prev => ({
                        ...prev,
                        widgets: prev.widgets.filter(item => item.id !== widget.id),
                      })))}
                      <WidgetCard kind={widget.kind} summary={props.summary} />
                    </div>
                  );
                })}
                {state.icons.filter(icon => icon.page === pageIndex).map(icon =>
                  renderAppTile(icon.id, false, { gridRow: icon.row, gridColumn: icon.col })
                )}
              </section>
            ))}
          </div>
        </div>

        <div className="page-dots inline-flex items-center justify-center gap-[7px] py-[5px] px-[11px] z-5">
          {pages.map((p) => (
            <button
              key={p} type="button"
              className={`page-dot appearance-none border-0 p-0 size-1.5 bg-ink-faint cursor-pointer ${p === currentPage ? "active" : ""}`}
              onClick={() => onChangePage(p)}
              aria-label={`切换到第 ${p + 1} 页`}
            />
          ))}
        </div>
      </main>

      <footer className={`dock-wrap relative z-15 shrink-0 flex justify-center ${editMode ? "is-edit" : ""}`}>
        <div ref={dockRef} className={`dock-bar grid gap-4 items-center justify-center min-h-20.5 py-3 px-4.5 border border-border ${activeDrag?.overDock ? "is-drop-active" : ""}`}>
          {state.dock.map((appId) => renderAppTile(appId, true))}
        </div>
      </footer>

      {activeDrag && (
        <div
          className="drag-ghost fixed z-9999 pointer-events-none"
          style={{
            left: activeDrag.x,
            top: activeDrag.y,
            width: activeDrag.item.kind === "widget" ? 148 : 66,
            height: activeDrag.item.kind === "widget" ? 110 : 78,
          }}
        >
          {activeDrag.item.kind === "icon" ? (
            <div className="app-tile">{renderTileVisual(activeDrag.item.id)}</div>
          ) : (
            <WidgetCard kind={activeDrag.item.widget.kind} summary={props.summary} />
          )}
        </div>
      )}
    </>
  );
}
