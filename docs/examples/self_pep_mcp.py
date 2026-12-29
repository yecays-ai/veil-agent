"""Example local-only stdio MCP for driving a Windows desktop pet via fixed window messages.

Paths and window title are configured via environment variables so no personal paths are hardcoded.
Written and installed by Peter via VEIL's mcp_local tool (Dec 2026).
"""
import json
import os
import time
from pathlib import Path
from typing import Literal

import pywintypes
import win32api as api
import win32gui as gui
import win32process as proc
from mcp.server.fastmcp import FastMCP

app = FastMCP("self_pep")

LIVE_EXE = Path(os.environ.get("PET_LIVE_EXE", "PeterLive.exe"))
STOCK_EXE = Path(os.environ.get("PET_STOCK_EXE", "Peter.exe"))
TITLE = os.environ.get("PET_WINDOW_TITLE", "Peter · 小蜘蛛桌宠 01")

# Window message IDs used by the desktop pet host.
MSG_CMD = 0x8123      # Stock edition: WM_APP + 0x0123
MSG_AGENT = 0x8124    # VEIL live edition: WM_APP + 0x0124 (action code, speed %)
MSG_STATE = 0x8125    # VEIL live edition: read encoded (motion, frame) state
STOCK_TASKBAR_CODE = 30

# Action indices match the pet's internal animation array.
NAMES = (
    "idle", "wave", "carry", "ledge", "look", "walk", "run", "side",
    "lean", "doze", "sit", "groove", "jump", "spin", "turn", "twirl",
    "cat", "heart", "flow", "moon", "lift", "pickup", "land",
    "startdance", "enddance", "stride", "fall", "roll", "belly", "rub",
    "nuzzle", "taskbar",
)

PetAction = Literal[
    "status", "idle", "wave", "ledge", "walk", "run", "lean", "doze",
    "sit", "groove", "twirl", "cat", "heart", "flow", "moon", "fall",
    "belly", "nuzzle", "jump", "spin", "rub", "roll", "taskbar",
]


def find_pet() -> tuple[int, bool]:
    """Locate the running pet window and verify its executable path."""
    candidates = (f"{TITLE} · VEIL", f"{TITLE} · VEIL · proof", TITLE)
    for title in candidates:
        hwnd = gui.FindWindow(None, title)
        if not hwnd:
            continue
        _, pid = proc.GetWindowThreadProcessId(hwnd)
        handle = api.OpenProcess(0x0410, False, pid)
        try:
            exe = Path(proc.GetModuleFileNameEx(handle, 0))
        finally:
            handle.Close()
        if exe in (LIVE_EXE, STOCK_EXE):
            return hwnd, exe == LIVE_EXE
    return 0, False


def _send(hwnd: int, msg: int, wparam: int = 0, lparam: int = 0) -> int:
    return gui.SendMessageTimeout(hwnd, msg, wparam, lparam, 2, 700)[1]


def _state(hwnd: int, live: bool) -> dict:
    left, top, right, bottom = gui.GetWindowRect(hwnd)
    info: dict = {
        "pet": "VEIL" if live else "original",
        "x": left,
        "y": top,
        "size": right - left,
    }
    if live:
        motion, frame = divmod(_send(hwnd, MSG_STATE) - 10000, 256)
        if 0 <= motion < len(NAMES):
            info.update(motion=NAMES[motion], frame=frame)
    return info


@app.tool()
def move_pet(action: PetAction = "status", speed: int = 100) -> dict:
    """Control the pet in both VEIL chat clients and the native desktop pet.

    nuzzle plays a custom two-cheek-nudge animation (65-145% speed, VEIL live edition only).
    status reads current position; the live edition also reports motion and frame.
    Install in the character workspace/mcp-local directory for chat synchronization.
    Jump, spin and roll are chat-only; taskbar is native-only. No executable launches.
    """
    if not 65 <= speed <= 145:
        return {"error": "speed must be 65..145"}
    if action not in ("status", "taskbar"):
        target = Path(__file__).with_name(".pet-action.json")
        temporary = target.with_suffix(f".{time.time_ns()}.tmp")
        temporary.write_text(json.dumps({"action": action, "at": time.time()}), encoding="utf-8")
        temporary.replace(target)
    hwnd, live = find_pet()
    if not hwnd:
        return {"chat": action, "desktop": "closed"} if action not in ("status", "taskbar") else {"error": "Pet window is closed"}
    if action in ("jump", "spin", "roll"):
        return {"chat": action, "desktop": "native animation not directly supported"}
    if action == "status":
        return _state(hwnd, live)
    if api.GetAsyncKeyState(1) & 32768:
        return {"busy": "mouse held"}
    if not live and action == "nuzzle":
        return {"error": "original pet lacks nuzzle; launch the VEIL live edition instead"}
    code = NAMES.index(action) if live or action != "taskbar" else STOCK_TASKBAR_CODE
    if live:
        if not _send(hwnd, MSG_AGENT, code, speed):
            return {"busy": "held"}
    else:
        try:
            _send(hwnd, MSG_CMD, code)
        except pywintypes.error as exc:
            if exc.winerror == 5:
                return {"error": "Windows denied the command to the original pet; close it before launching the live edition."}
            raise
    time.sleep(0.16)
    return dict(requested=action, chat=action if action != "taskbar" else None, **_state(hwnd, live))


if __name__ == "__main__":
    app.run(transport="stdio")
