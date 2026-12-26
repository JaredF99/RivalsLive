"""Shared Windows integration helpers and custom dark-mode tkinter widgets."""

from __future__ import annotations

import ctypes
import math
import sys
import tkinter as tk
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageTk

from .constants import COLORS

APP_USER_MODEL_ID = "RivalsLive.Desktop.App.1"


def set_button_colors(
    btn: tk.Button,
    bg: str,
    fg: str,
    hover_bg: str,
    hover_fg: Optional[str] = None,
    active_bg: Optional[str] = None,
    active_fg: Optional[str] = None,
) -> None:
    """Configure a tk.Button's resting, hover, and pressed colors safely across state toggles."""
    h_fg = fg if hover_fg is None else hover_fg
    a_bg = hover_bg if active_bg is None else active_bg
    a_fg = h_fg if active_fg is None else active_fg
    btn._hover_style = (bg, fg, hover_bg, h_fg)  # type: ignore[attr-defined]
    hovered = bool(getattr(btn, "_is_hovered", False))
    btn.configure(
        bg=hover_bg if hovered else bg,
        fg=h_fg if hovered else fg,
        activebackground=a_bg,
        activeforeground=a_fg,
    )
    if not getattr(btn, "_hover_bound", False):
        btn._hover_bound = True  # type: ignore[attr-defined]
        btn._is_hovered = False  # type: ignore[attr-defined]

        def _on_enter(_e: tk.Event) -> None:  # type: ignore[type-arg]
            btn._is_hovered = True  # type: ignore[attr-defined]
            _bg, _fg, hbg, hfg = btn._hover_style  # type: ignore[attr-defined]
            btn.configure(bg=hbg, fg=hfg)

        def _on_leave(_e: tk.Event) -> None:  # type: ignore[type-arg]
            btn._is_hovered = False  # type: ignore[attr-defined]
            nbg, nfg, _hbg, _hfg = btn._hover_style  # type: ignore[attr-defined]
            btn.configure(bg=nbg, fg=nfg)

        btn.bind("<Enter>", _on_enter, add="+")
        btn.bind("<Leave>", _on_leave, add="+")


def set_windows_app_id(app_id: str = APP_USER_MODEL_ID) -> None:
    """Register an explicit AppUserModelID before Tk init so the Windows taskbar uses our icon."""
    if sys.platform != "win32":
        return
    try:
        shell32 = ctypes.windll.shell32
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def enable_windows_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def enable_dark_titlebar(window: tk.Misc, force_repaint: bool = False) -> None:
    if sys.platform != "win32":
        return
    try:
        window.update_idletasks()
        user32 = ctypes.windll.user32
        dwmapi = ctypes.windll.dwmapi
        hwnd = user32.GetParent(window.winfo_id())
        if not hwnd:
            hwnd = window.winfo_id()

        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20 (Win11 / Win10 2004+), fallback 19
        dark_val = ctypes.c_int(1)
        for attr in (20, 19):
            res = dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(dark_val), ctypes.sizeof(dark_val)
            )
            if res == 0:
                break

        # DWMWA_CAPTION_COLOR = 35 (Win11+): match header #12161F as COLORREF (0x00BBGGRR)
        caption_color = ctypes.c_int(0x001F1612)
        dwmapi.DwmSetWindowAttribute(
            hwnd, 35, ctypes.byref(caption_color), ctypes.sizeof(caption_color)
        )

        # Force immediate non-client frame refresh so title bar is dark before any move/resize
        SWP_NOSIZE = 0x0001
        SWP_NOMOVE = 0x0002
        SWP_NOZORDER = 0x0004
        SWP_NOACTIVATE = 0x0010
        SWP_FRAMECHANGED = 0x0020
        user32.SetWindowPos(
            hwnd,
            0,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
        if force_repaint:
            WM_NCACTIVATE = 0x0086
            user32.SendMessageW(hwnd, WM_NCACTIVATE, 0, 0)
            user32.SendMessageW(hwnd, WM_NCACTIVATE, 1, 0)
            RDW_INVALIDATE = 0x0001
            RDW_FRAME = 0x0400
            RDW_UPDATENOW = 0x0100
            user32.RedrawWindow(hwnd, None, None, RDW_INVALIDATE | RDW_FRAME | RDW_UPDATENOW)
    except Exception:
        pass


def apply_window_icon(
    window: tk.Misc,
    ico_path: Optional[Path],
    png_path: Optional[Path] = None,
    is_root: bool = False,
) -> List[int]:
    """Apply the app icon to both the title bar and Windows taskbar.

    Returns any Win32 HICON handles allocated via LoadImageW so callers can destroy them on close.
    """
    handles: List[int] = []

    if ico_path is not None and ico_path.is_file():
        try:
            if is_root:
                window.iconbitmap(default=str(ico_path))  # type: ignore[attr-defined]
            else:
                window.iconbitmap(str(ico_path))  # type: ignore[attr-defined]
        except Exception:
            pass

    if png_path is not None and png_path.is_file() and (sys.platform != "win32" or ico_path is None or not ico_path.is_file()):
        try:
            pil_img = Image.open(png_path).convert("RGBA")
            photo = ImageTk.PhotoImage(pil_img)
            window.iconphoto(is_root, photo)  # type: ignore[attr-defined]
            window._app_icon_photo_ref = photo  # type: ignore[attr-defined]
        except Exception:
            pass

    if sys.platform == "win32" and ico_path is not None and ico_path.is_file():
        try:
            from ctypes import wintypes

            window.update_idletasks()
            user32 = ctypes.windll.user32
            user32.GetParent.argtypes = [wintypes.HWND]
            user32.GetParent.restype = wintypes.HWND
            user32.GetSystemMetrics.argtypes = [ctypes.c_int]
            user32.GetSystemMetrics.restype = ctypes.c_int
            user32.LoadImageW.argtypes = [
                wintypes.HINSTANCE,
                wintypes.LPCWSTR,
                wintypes.UINT,
                ctypes.c_int,
                ctypes.c_int,
                wintypes.UINT,
            ]
            user32.LoadImageW.restype = wintypes.HANDLE
            user32.SendMessageW.argtypes = [
                wintypes.HWND,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPARAM,
            ]
            user32.SendMessageW.restype = ctypes.c_ssize_t

            hwnd = user32.GetParent(window.winfo_id())
            if not hwnd:
                hwnd = window.winfo_id()

            IMAGE_ICON = 1
            LR_LOADFROMFILE = 0x0010
            WM_SETICON = 0x0080
            ICON_SMALL = 0
            ICON_BIG = 1
            SM_CXICON = 11
            SM_CYICON = 12
            SM_CXSMICON = 49
            SM_CYSMICON = 50

            sm_w = max(16, int(user32.GetSystemMetrics(SM_CXSMICON) or 16))
            sm_h = max(16, int(user32.GetSystemMetrics(SM_CYSMICON) or 16))
            big_w = max(32, int(user32.GetSystemMetrics(SM_CXICON) or 32))
            big_h = max(32, int(user32.GetSystemMetrics(SM_CYICON) or 32))

            hicon_small = user32.LoadImageW(None, str(ico_path), IMAGE_ICON, sm_w, sm_h, LR_LOADFROMFILE)
            hicon_big = user32.LoadImageW(None, str(ico_path), IMAGE_ICON, big_w, big_h, LR_LOADFROMFILE)

            if hicon_small:
                user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, hicon_small)
                handles.append(int(hicon_small))
            if hicon_big:
                user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, hicon_big)
                handles.append(int(hicon_big))
        except Exception:
            pass

    return handles


def destroy_win32_icons(handles: List[int]) -> None:
    if sys.platform != "win32" or not handles:
        return
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.DestroyIcon.argtypes = [wintypes.HANDLE]
        user32.DestroyIcon.restype = wintypes.BOOL
        for h in handles:
            if h:
                user32.DestroyIcon(h)
    except Exception:
        pass
    handles.clear()


def render_cog_icon(size: int = 16, color: str = "#9CA3AF") -> ImageTk.PhotoImage:
    """Render an anti-aliased 8-tooth gear icon using 4x supersampling via Pillow."""
    hex_c = color.lstrip("#")
    rgb = tuple(int(hex_c[i : i + 2], 16) for i in (0, 2, 4))
    rgba = (rgb[0], rgb[1], rgb[2], 255)

    scale = 4
    s = max(12, size) * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    cx = s / 2.0
    cy = s / 2.0
    outer_r = s * 0.45
    ring_r = s * 0.33
    inner_r = s * 0.145
    num_teeth = 8

    # Build polygon tracing gear teeth cleanly
    pts: List[Tuple[float, float]] = []
    step = (2.0 * math.pi) / num_teeth
    for i in range(num_teeth):
        a0 = i * step
        a1 = a0 + step * 0.16
        a2 = a0 + step * 0.34
        a3 = a0 + step * 0.50
        a4 = a0 + step * 0.84
        pts.append((cx + ring_r * math.cos(a0), cy + ring_r * math.sin(a0)))
        pts.append((cx + outer_r * math.cos(a1), cy + outer_r * math.sin(a1)))
        pts.append((cx + outer_r * math.cos(a2), cy + outer_r * math.sin(a2)))
        pts.append((cx + ring_r * math.cos(a3), cy + ring_r * math.sin(a3)))
        pts.append((cx + ring_r * math.cos(a4), cy + ring_r * math.sin(a4)))

    draw.polygon(pts, fill=rgba)
    draw.ellipse((cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r), fill=rgba)
    draw.ellipse((cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r), fill=(0, 0, 0, 0))

    final = img.resize((size, size), Image.Resampling.LANCZOS)
    return ImageTk.PhotoImage(final)


class CustomScrollbar(tk.Canvas):
    """Sleek dark-themed rounded vertical scrollbar that never shifts sibling layout width."""

    def __init__(
        self,
        parent: tk.Widget,
        command: Callable[..., object],
        width: int = 12,
        bg: str = COLORS["bg"],
    ) -> None:
        super().__init__(
            parent,
            width=width,
            bg=bg,
            highlightthickness=0,
            bd=0,
            takefocus=0,
        )
        self._command = command
        self._lo: float = 0.0
        self._hi: float = 1.0
        self._hover: bool = False
        self._dragging: bool = False
        self._drag_offset: float = 0.0
        self._thumb_y0: float = 0.0
        self._thumb_y1: float = 0.0

        self.bind("<Configure>", lambda _e: self._redraw())
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Motion>", self._on_motion)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)

    @property
    def scrollable(self) -> bool:
        return (self._hi - self._lo) < 0.998

    def set(self, lo: object, hi: object) -> None:
        try:
            new_lo = max(0.0, min(1.0, float(lo)))
            new_hi = max(0.0, min(1.0, float(hi)))
        except (TypeError, ValueError):
            return
        if abs(new_lo - self._lo) < 1e-4 and abs(new_hi - self._hi) < 1e-4:
            return
        self._lo = new_lo
        self._hi = new_hi
        self._redraw()

    def _redraw(self) -> None:
        self.delete("all")
        w = max(8, self.winfo_width())
        h = self.winfo_height()
        if h <= 16 or not self.scrollable:
            self._thumb_y0 = 0.0
            self._thumb_y1 = 0.0
            return

        pad_x = 3
        pad_y = 4
        track_h = max(1, h - 2 * pad_y)
        span = max(0.0, self._hi - self._lo)
        thumb_h = max(34.0, span * track_h)
        travel = max(1.0, track_h - thumb_h)
        max_lo = max(1e-6, 1.0 - span)
        frac = min(1.0, max(0.0, self._lo / max_lo))

        y0 = pad_y + frac * travel
        y1 = y0 + thumb_h
        self._thumb_y0 = y0
        self._thumb_y1 = y1

        x0 = pad_x
        x1 = w - pad_x
        r = max(2.0, (x1 - x0) / 2.0)

        # Subtle track line
        self.create_rectangle(x0 + 1, pad_y, x1 - 1, h - pad_y, fill="#141822", outline="")

        fill = "#5A6C94" if self._dragging else ("#3F4B66" if self._hover else "#2A3245")
        # Rounded pill thumb
        self.create_oval(x0, y0, x1, y0 + 2 * r, fill=fill, outline="")
        self.create_oval(x0, y1 - 2 * r, x1, y1, fill=fill, outline="")
        if y1 - y0 > 2 * r:
            self.create_rectangle(x0, y0 + r, x1, y1 - r, fill=fill, outline="")

    def _on_enter(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        self._on_motion(event)

    def _on_leave(self, _event: tk.Event) -> None:  # type: ignore[type-arg]
        if self._hover and not self._dragging:
            self._hover = False
            self._redraw()

    def _on_motion(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        if not self.scrollable:
            return
        over = self._thumb_y0 <= event.y <= self._thumb_y1
        if over != self._hover:
            self._hover = over
            self._redraw()

    def _on_press(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        if not self.scrollable:
            return
        if self._thumb_y0 <= event.y <= self._thumb_y1:
            self._dragging = True
            self._drag_offset = event.y - self._thumb_y0
            self._redraw()
        else:
            thumb_h = max(34.0, self._thumb_y1 - self._thumb_y0)
            self._dragging = True
            self._drag_offset = thumb_h / 2.0
            self._move_to_pointer(event.y)
            self._redraw()

    def _on_drag(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        if self._dragging and self.scrollable:
            self._move_to_pointer(event.y)

    def _on_release(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        if self._dragging:
            self._dragging = False
            self._hover = self._thumb_y0 <= event.y <= self._thumb_y1
            self._redraw()

    def _move_to_pointer(self, pointer_y: float) -> None:
        h = self.winfo_height()
        pad_y = 4
        track_h = max(1.0, h - 2 * pad_y)
        span = max(0.0, self._hi - self._lo)
        thumb_h = max(34.0, span * track_h)
        travel = max(1.0, track_h - thumb_h)
        target_y0 = max(pad_y, min(pad_y + travel, pointer_y - self._drag_offset))
        frac = (target_y0 - pad_y) / travel
        max_lo = max(0.0, 1.0 - span)
        self._command("moveto", frac * max_lo)


class DarkSlider(tk.Canvas):
    """Sleek dark-themed horizontal slider matching the Rivals Live aesthetic."""

    def __init__(
        self,
        parent: tk.Widget,
        min_val: float,
        max_val: float,
        value: float,
        step: float = 1.0,
        accent: str = COLORS["blue"],
        bg: str = COLORS["surface"],
        width: int = 220,
        height: int = 26,
        on_change: Optional[Callable[[float], None]] = None,
    ) -> None:
        super().__init__(
            parent,
            width=width,
            height=height,
            bg=bg,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
            takefocus=1,
        )
        self._min = float(min_val)
        self._max = float(max_val)
        self._step = max(1e-6, float(step))
        self._accent = accent
        self._on_change = on_change
        self._value = self._snap(value)
        self._hover = False
        self._dragging = False

        self.bind("<Configure>", lambda _e: self._redraw())
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Left>", lambda _e: self._nudge(-self._step))
        self.bind("<Right>", lambda _e: self._nudge(self._step))

    @property
    def value(self) -> float:
        return self._value

    def set(self, value: float, notify: bool = False) -> None:
        snapped = self._snap(value)
        if abs(snapped - self._value) < 1e-6:
            self._redraw()
            return
        self._value = snapped
        self._redraw()
        if notify and self._on_change is not None:
            self._on_change(self._value)

    def _snap(self, raw: float) -> float:
        clamped = max(self._min, min(self._max, float(raw)))
        steps = round((clamped - self._min) / self._step)
        snapped = self._min + steps * self._step
        return round(max(self._min, min(self._max, snapped)), 4)

    def _set_hover(self, over: bool) -> None:
        if over != self._hover:
            self._hover = over
            self._redraw()

    def _nudge(self, delta: float) -> None:
        self.set(self._value + delta, notify=True)

    def _x_to_val(self, x: float) -> float:
        w = max(40, self.winfo_width())
        pad = 10.0
        span = max(1.0, w - 2 * pad)
        frac = max(0.0, min(1.0, (x - pad) / span))
        return self._min + frac * (self._max - self._min)

    def _on_press(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        self.focus_set()
        self._dragging = True
        self.set(self._x_to_val(event.x), notify=True)

    def _on_drag(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        if self._dragging:
            self.set(self._x_to_val(event.x), notify=True)

    def _on_release(self, _event: tk.Event) -> None:  # type: ignore[type-arg]
        if self._dragging:
            self._dragging = False
            self._redraw()

    def _redraw(self) -> None:
        self.delete("all")
        w = max(40, self.winfo_width())
        h = max(18, self.winfo_height())
        cy = h / 2.0
        pad = 10.0
        track_x0 = pad
        track_x1 = w - pad
        track_h = 4.0

        span = max(1e-6, self._max - self._min)
        frac = max(0.0, min(1.0, (self._value - self._min) / span))
        knob_x = track_x0 + frac * (track_x1 - track_x0)

        # Background track
        self.create_rectangle(
            track_x0, cy - track_h / 2, track_x1, cy + track_h / 2,
            fill="#252C3D", outline="",
        )
        # Filled active track
        if knob_x > track_x0 + 1:
            self.create_rectangle(
                track_x0, cy - track_h / 2, knob_x, cy + track_h / 2,
                fill=self._accent, outline="",
            )

        # Thumb glow on hover/drag
        if self._dragging or self._hover:
            gr = 10.0 if self._dragging else 9.0
            self.create_oval(
                knob_x - gr, cy - gr, knob_x + gr, cy + gr,
                fill="#2D374D", outline="",
            )

        # Thumb circle
        r = 6.5 if self._dragging else 6.0
        knob_fill = "#FFFFFF" if self._dragging else COLORS["text_primary"]
        self.create_oval(
            knob_x - r, cy - r, knob_x + r, cy + r,
            fill=knob_fill, outline=self._accent, width=2,
        )
