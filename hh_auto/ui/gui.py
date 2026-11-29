"""Оконное приложение HH-Auto-Response: отклики, отказы в чатах, настройки и журналы — без консоли.

Работа с hh идёт в отдельном потоке (Playwright), окно только показывает лог и счётчики.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path
import tkinter

import customtkinter as ctk

from .. import __version__
from ..core import control, power
from ..app import (EXIT_OK, EXIT_STOPPED, fetch_resume, list_my_resumes, run_background, run_chats, run_market,
                   run_responses)
from ..analysis import market as analysis_market, report as analysis, resume as analysis_resume
from ..hh.chats import ChatStats
from ..hh import filters as hhf
from ..hh.dicts import INDUSTRIES, INDUSTRY_NAMES, PROFESSIONAL_ROLE_CATEGORIES, PROFESSIONAL_ROLES
from ..core.config import (AI_PROVIDERS, AREAS, LEVELS, WEEKDAYS, Config, ConfigError, config_values, load_config,
                     save_config, validate_config, validate_search_source)
from ..ai.client import AiClient, AiError, shutdown_ollama
from ..ai.playground import ROBOT, SAMPLE_FORM, SAMPLE_VACANCY, SAMPLES, Playground, fill_sample_form, write_sample_letter
from ..reports.results import HH_DAILY_LIMIT, ResultsBook, Summary, load_summary, recent as recent_records
from ..hh.search import describe_search
from ..reports.stats import FILE as STATS_FILE, METRICS, SKIP_KINDS, StatsStore, buckets, totals
from ..hh.negotiations import FILE as NEGOTIATIONS_FILE, funnel as funnel_rows
from ..hh.resume import has_city
from ..hh.vacancy_meta import SKILLS_FILE, SkillStats
from ..core.logger import SUCCESS, log, setup_logging
from ..core.paths import app_root, is_frozen
from ..hh.runner import RunOptions, Stats
from ..web import browser, window as browser_window
from ..hh import raising, resumes as multi_resumes, watch
from ..core import updater
from .mini import BrowserPreview, MiniWindow
from . import tray as tray_icon
from . import dialogs as messagebox  # свои окна в стиле приложения вместо стандартных окон Windows
from .widgets import (Chart, ChipGroup, ItemList, MENU_BUTTONS, crossfade, PlainFrame, QuietToplevel, RichText,
                      SelectableText, TextLabel, flush_paint, frozen, install_editing, precise_timer, set_titlebar_dark,
                      theme_switch)
from .theme import (ACCENT, ACCENT_FILL, ACCENT_HOVER, ACCENT_SOFT, AMBER, APP_NAME, BORDER, CARD_BG, CARD_LINE, FILL,
                    FILL_HOVER, GREEN, GREEN_FILL, GREEN_HOVER, LINK, MAIN_BG, MUTED, NAV_HOVER, RED, RED_ON_SOFT,
                    RED_SOFT, RED_SOFT_HOVER, SEG_THUMB, SIDEBAR_BG, TEXT, apply_app_icon, apply_ctk_theme, icon,
                    sharp_windows_icon)

APP_VERSION = __version__
GITHUB_URL = "https://github.com/BlazeStudio/hh-auto-response"

LOG_COLORS = {  # тег → (светлая, тёмная); «подробные» строки приглушены, но читаются (контраст ≥ 4:1)
    "debug": ("#76767C", "#8E8E93"),
    "info": ("#1F2937", "#D1D5DB"),
    "ok": ("#15803D", "#4ADE80"),
    "warn": ("#B45309", "#FBBF24"),
    "error": ("#B91C1C", "#F87171"),
}
LOG_MAX_LINES = 4000
APPEARANCE = {"Авто": "system", "Светлая": "light", "Тёмная": "dark"}  # «Авто» — как в системе


def _level_tag(levelno: int) -> str:
    if levelno >= logging.ERROR:
        return "error"
    if levelno >= logging.WARNING:
        return "warn"
    if levelno >= SUCCESS:
        return "ok"
    if levelno >= logging.INFO:
        return "info"
    return "debug"


def _line_tag(line: str) -> str:
    """Уровень строки из файла лога «дата | УРОВЕНЬ | текст»."""
    parts = line.split("|", 2)
    level = parts[1].strip() if len(parts) == 3 else ""
    return {"DEBUG": "debug", "OK": "ok", "WARNING": "warn", "ERROR": "error", "CRITICAL": "error"}.get(level, "info")


def open_path(path: Path) -> None:
    """Открыть файл или папку программой по умолчанию."""
    if not path.exists():
        messagebox.showinfo(APP_NAME, f"Пока нет: {path}")
        return
    if sys.platform == "win32":
        os.startfile(path)  # noqa: S606 — открываем свой файл/папку
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])


class QueueLogHandler(logging.Handler):
    """Передаёт записи лога из рабочего потока в окно."""

    def __init__(self, events: queue.Queue):
        super().__init__(logging.DEBUG)
        self.events = events
        self.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.events.put(("log", record.levelno, self.format(record)))
        except Exception:
            self.handleError(record)


# ─────────────────────────────── виджеты ───────────────────────────────


class Card(ctk.CTkFrame):
    def __init__(self, master, **kwargs):
        kwargs.setdefault("corner_radius", 18)
        super().__init__(master, fg_color=CARD_BG, border_width=1, border_color=CARD_LINE, **kwargs)


class ScrollFrame(ctk.CTkScrollableFrame):
    """Плавная прокрутка, как в браузере, без «плывущего» и «размножившегося» текста и без застревания колеса.

    У CTkScrollableFrame щелчок колеса — рывок на 20 пикселей сразу, а Windows копирует старую картинку на новое
    место и дорисовать открывшееся не успевает: страница ползёт рывками, строки остаются на экране по нескольку
    раз. Здесь щелчок задаёт цель (около 110 пикселей), и страница доезжает до неё за несколько кадров
    с замедлением в конце; каждый кадр дорисовывается до следующего. Ползунок полосы прокрутки двигает
    страницу сразу, но тоже не чаще раза в кадр. Колесо над многострочным полем customtkinter отдаёт самому
    полю, даже если листать в нём нечего, — тогда листаем страницу.
    """

    FRAME_MS = 8  # ~120 кадров в секунду (на время анимации включается точный таймер Windows)
    WHEEL_PX = 110  # один щелчок колеса, при масштабе 100%
    EASE = 0.3  # доля оставшегося пути за кадр: быстро в начале, мягко в конце
    PAINT = "blit"  # blit — сдвиг и дорисовка открывшегося; frozen — заморозка и перерисовка целиком

    def __init__(self, *args, **kwargs):
        self._target: float | None = None  # куда доехать (пиксели от верха содержимого)
        self._moveto: float | None = None  # куда перетащили ползунок (доля)
        self._anim = None
        super().__init__(*args, **kwargs)
        self._parent_canvas.configure(yscrollincrement=1)  # по пикселю на любой системе — для плавности
        self._scrollbar.configure(command=self._scrollbar_command)

    def _top(self) -> float:
        return self._parent_canvas.canvasy(0)

    def _max_top(self) -> float:
        bbox = self._parent_canvas.bbox("all")
        total = (bbox[3] - bbox[1]) if bbox else 0
        return max(0.0, total - self._parent_canvas.winfo_height())

    def _scroll_by(self, pixels: float) -> None:
        base = self._target if self._target is not None else self._top()
        self._target = min(max(base + pixels, 0.0), self._max_top())
        self._start()

    def scroll_to(self, widget: tkinter.Misc, margin: float = 0.18) -> None:
        """Плавно доехать до widget (он внутри этой области): он встанет в верхней части видимого, на margin
        высоты от верха. Уже целиком на экране — не двигаемся."""
        self.update_idletasks()
        y = widget.winfo_rooty() - self.winfo_rooty()  # от верха содержимого, при любой прокрутке
        view, top = self._parent_canvas.winfo_height(), self._top()
        if top <= y and y + widget.winfo_height() <= top + view:
            return
        self._target = min(max(y - view * margin, 0.0), self._max_top())
        self._start()

    def _start(self) -> None:
        if self._anim is None:
            precise_timer.acquire()
            self._anim = self.after(1, self._frame)

    def _frame(self) -> None:
        self._anim = None
        started = time.perf_counter()
        canvas = self._parent_canvas
        try:
            if self._moveto is not None:  # ползунок — сразу туда, без плавности
                moveto, self._moveto, self._target = self._moveto, None, None
                self._paint(lambda: canvas.yview_moveto(moveto))
                precise_timer.release()
                return
            if self._target is None:
                precise_timer.release()
                return
            top = self._top()
            remaining = self._target - top
            if abs(remaining) < 1:
                self._target = None
                precise_timer.release()
                return
            step = remaining * self.EASE
            step = max(1.0, abs(step)) * (1 if remaining > 0 else -1)
            if abs(step) > abs(remaining):
                step = remaining
            self._paint(lambda: canvas.yview_scroll(int(round(step)), "units"))
            if self._top() == top:  # упёрлись в край
                self._target = None
                precise_timer.release()
                return
        except tkinter.TclError:
            precise_timer.release()
            return
        # следующий кадр — через FRAME_MS от начала этого, а не от конца перерисовки
        spent = (time.perf_counter() - started) * 1000
        self._anim = self.after(max(1, round(self.FRAME_MS - spent)), self._frame)

    def _paint(self, move) -> None:
        if self.PAINT == "frozen":
            with frozen(self._parent_canvas, flush=True):
                move()
        else:
            move()
            flush_paint(self._parent_canvas)

    def _scrollbar_command(self, *args) -> None:
        """Ползунок полосы прокрутки: тянут — страница идёт следом сразу; щелчок по полосе — плавно на экран."""
        if args and args[0] == "moveto":
            self._moveto = float(args[1])
            self._start()
        elif args and args[0] == "scroll":
            scale = ctk.ScalingTracker.get_widget_scaling(self)
            amount = int(args[1]) * (self._parent_canvas.winfo_height() * 0.9 if args[2] == "pages"
                                     else self.WHEEL_PX * scale)
            self._scroll_by(amount)

    def _mouse_wheel_all(self, event):
        # Shift с колесом — горизонтальная прокрутка, её у нас нет. Shift берём из самого события, а не из флага
        # customtkinter: тот ставится по нажатию Shift и снимается по отпусканию, а отпускание теряется, если
        # его поймала система — снимок экрана ⌘⇧4 на Mac, Win+Shift+S на Windows. Флаг оставался включённым,
        # и страницы (настройки, отчёты) переставали листаться совсем, а поля с текстом листались как обычно.
        # На Mac тачпад шлёт горизонтальную часть жеста тоже с Shift — её и пропускаем
        if event.state & 0x0001:
            return
        scale = ctk.ScalingTracker.get_widget_scaling(self)
        if sys.platform == "win32":
            pixels = -event.delta / 120 * self.WHEEL_PX * scale  # тачпад даёт дробные щелчки — тоже плавно
        elif sys.platform == "darwin":
            pixels = -event.delta * 8
        else:
            pixels = (-1 if event.num == 4 else 1) * self.WHEEL_PX * scale
        if not pixels or not self._wheel_is_ours(event.widget, pixels < 0):
            return
        self._scroll_by(pixels)

    def _wheel_is_ours(self, widget, up: bool) -> bool:
        """Колесо крутят над этой областью, и листать нужно её (а не поле с текстом внутри)."""
        while isinstance(widget, tkinter.Misc):
            if widget == self._parent_canvas:
                return True
            if isinstance(widget, ctk.CTkTextbox):
                first, last = widget._textbox.yview()
                if (up and first > 0.0) or (not up and last < 1.0):
                    return False  # в поле есть что листать — его листает сам Tk
            elif isinstance(widget, (ctk.CTkScrollbar, ctk.CTkSlider)):
                return False
            elif isinstance(widget, ctk.CTkScrollableFrame):
                return widget._parent_canvas == self._parent_canvas
            widget = widget.master
        return False



class StatCard(Card):
    """Подпись и число. В узком окне подпись переносится по словам, а число мельчает и помещается целиком
    (раньше обрезалось с обеих сторон: «тказов на 100 отклико», «200  (83%»)."""

    VALUE_SIZES = (32, 28, 24, 20, 16)

    def __init__(self, master, title: str, color):
        super().__init__(master)
        # width=1: ширину задаёт карточка, а не длина текста
        self.title = TextLabel(self, title, color=MUTED, size=13, width=1)
        self.title.pack(fill="x", padx=18, pady=(14, 0))
        self.value = TextLabel(self, "0", color=color, size=32, weight="bold", width=1)
        self.value.pack(fill="x", padx=18, pady=(2, 14))
        self.bind("<Configure>", lambda _e: self._fit(), add="+")

    def set(self, value, color=None) -> None:
        """color — сменить цвет числа (например, «Ошибок» краснеет, только когда они есть)."""
        text = str(value)
        if color is not None and self.value._color != color:
            self.value.set(color=color)
        if self.value.cget("text") != text:
            self.value.configure(text=text)
            self._fit()

    def _fit(self) -> None:
        scale = self._get_widget_scaling()
        room = self.winfo_width() - round(36 * scale)
        if room <= 0:
            return
        self.title.resize(wraplength=room / scale)
        text = self.value.cget("text")
        self.value.resize(size=next((size for size in self.VALUE_SIZES if self.value.text_width(text, size) <= room),
                                    self.VALUE_SIZES[-1]))


class SegmentBar(ctk.CTkFrame):
    """Полоса из отрезков — «сколько из суточного лимита»: заполненные, частично (бледнее) и пустые."""

    PART = ("#9CC9F5", "#1F5FA8")

    def __init__(self, master, count: int = 20, height: int = 8):
        super().__init__(master, fg_color="transparent", height=height)
        self.segments = []
        for i in range(count):
            self.grid_columnconfigure(i, weight=1, uniform="segment")
            segment = ctk.CTkFrame(self, height=height, corner_radius=height // 2, fg_color=FILL)
            segment.grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else 4, 0))
            self.segments.append(segment)
        self._colors = [FILL] * count

    def set(self, fraction: float) -> None:
        count = len(self.segments)
        filled = max(0.0, min(fraction, 1.0)) * count
        for i, segment in enumerate(self.segments):
            color = ACCENT_FILL if i < int(filled) else (self.PART if i < filled else FILL)
            if self._colors[i] != color:  # перекрашиваем только изменившиеся: опрос идёт 8 раз в секунду
                self._colors[i] = color
                segment.configure(fg_color=color)


class LogView(ctk.CTkTextbox):
    """Цветной журнал только для чтения."""

    def __init__(self, master, **kwargs):
        super().__init__(master, font=ctk.CTkFont(family="Consolas", size=12), wrap="word", fg_color=CARD_BG,
                         border_width=1, border_color=CARD_LINE, corner_radius=16, **kwargs)
        self.apply_colors()
        self.configure(state="disabled")
        self._menu = tkinter.Menu(self, tearoff=0)
        self._menu.add_command(label="Копировать", command=self.copy_selection)
        self._menu.add_command(label="Копировать всё", command=self.copy_all)
        self._menu.add_separator()
        self._menu.add_command(label="Выделить всё", command=self.select_all)
        text = self._textbox
        for button in MENU_BUTTONS:
            text.bind(button, self._popup)
        text.bind("<Command-KeyPress>" if sys.platform == "darwin" else "<Control-KeyPress>", self._on_ctrl)
        text.bind("<Button-1>", lambda _e: text.focus_set(), add="+")  # иначе Ctrl+C уйдёт в другое поле

    def _popup(self, event) -> None:
        self._menu.tk_popup(event.x_root, event.y_root)

    def _on_ctrl(self, event):
        # keycode 67/65 — клавиши C/A на Windows в любой раскладке (в русской keysym другой)
        key = event.keysym.lower()
        if key in ("c", "cyrillic_es") or event.keycode == 67:
            self.copy_selection()
            return "break"
        if key in ("a", "cyrillic_ef") or event.keycode == 65:
            self.select_all()
            return "break"
        return None

    def selected_text(self) -> str:
        try:
            return self._textbox.get("sel.first", "sel.last")
        except tkinter.TclError:
            return ""

    def copy_selection(self) -> None:
        self._to_clipboard(self.selected_text() or self.get("1.0", "end-1c"))

    def copy_all(self) -> None:
        self._to_clipboard(self.get("1.0", "end-1c"))

    def select_all(self) -> None:
        self._textbox.tag_add("sel", "1.0", "end-1c")

    def _to_clipboard(self, text: str) -> None:
        self.clipboard_clear()
        self.clipboard_append(text)

    def apply_colors(self) -> None:
        dark = ctk.get_appearance_mode() == "Dark"
        for tag, (light_color, dark_color) in LOG_COLORS.items():
            self.tag_config(tag, foreground=dark_color if dark else light_color)

    def _set_appearance_mode(self, mode_string: str) -> None:
        """Смена темы — любая: кнопкой «Оформление» или самой Windows/macOS при «Авто». Раньше цвета строк
        менялись только по кнопке, и после смены темы системой тёмно-серый текст оставался на тёмном фоне."""
        super()._set_appearance_mode(mode_string)
        self.apply_colors()

    def append(self, text: str, tag: str) -> None:
        at_bottom = self.yview()[1] > 0.98
        self.configure(state="normal")
        self.insert("end", text + "\n", tag)
        lines = int(self.index("end-1c").split(".")[0])
        if lines > LOG_MAX_LINES:
            self.delete("1.0", f"{lines - LOG_MAX_LINES}.0")
        self.configure(state="disabled")
        if at_bottom:
            self.see("end")

    def set_lines(self, lines: list[str]) -> None:
        self.configure(state="normal")
        self.delete("1.0", "end")
        for line in lines:
            self.insert("end", line + "\n", _line_tag(line))
        self.configure(state="disabled")
        self.see("end")

    def clear(self) -> None:
        self.configure(state="normal")
        self.delete("1.0", "end")
        self.configure(state="disabled")


class Console(ctk.CTkFrame):
    """Журнал выполнения внизу страниц «Отклики» и «Чаты»."""

    def __init__(self, master, app: "App"):
        super().__init__(master, fg_color="transparent")
        self.app = app
        self.records: list[tuple[int, str]] = []
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", pady=(0, 6))
        ctk.CTkLabel(header, text="Журнал", font=ctk.CTkFont(size=18, weight="bold")).pack(side="left", padx=(4, 0))
        for text, command in (("Папка логов", self.open_folder), ("Файл лога", self.open_log), ("Очистить", self.clear),
                              ("Копировать", self.copy)):
            _secondary_button(header, text, command, width=96, height=30,
                              font=ctk.CTkFont(size=13)).pack(side="right", padx=(6, 0))
        self.verbose = ctk.CTkSwitch(header, text="Подробно", command=self.rerender)
        self.verbose.pack(side="right", padx=12)
        if app.prefs.get("verbose"):
            self.verbose.select()
        self.view = LogView(self)
        self.view.pack(fill="both", expand=True)

    def add(self, levelno: int, text: str) -> None:
        self.records.append((levelno, text))
        if len(self.records) > LOG_MAX_LINES * 2:
            del self.records[: LOG_MAX_LINES]
        if levelno >= logging.INFO or self.verbose.get():
            self.view.append(text, _level_tag(levelno))

    def rerender(self) -> None:
        self.app.save_prefs(verbose=bool(self.verbose.get()))
        show_debug = self.verbose.get()
        self.view.clear()
        for levelno, text in self.records[-LOG_MAX_LINES:]:
            if levelno >= logging.INFO or show_debug:
                self.view.append(text, _level_tag(levelno))

    def clear(self) -> None:
        self.records.clear()
        self.view.clear()

    def copy(self) -> None:
        """Выделенное — если есть, иначе весь журнал (то, что сейчас видно)."""
        self.view.copy_selection()
        self.app.toast("Скопировано в буфер обмена")

    def open_folder(self) -> None:
        open_path(self.app.root_dir / "logs")

    def open_log(self) -> None:
        if self.app.last_log_path:
            open_path(self.app.last_log_path)
        else:
            self.open_folder()


# ─────────────────────────────── страницы ───────────────────────────────


class Page(ctk.CTkFrame):
    """Страница: крупный заголовок, справа от него — главные кнопки страницы (self.actions), ниже — пояснение."""

    def __init__(self, master, title: str, subtitle: str):
        super().__init__(master, fg_color="transparent")
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x")
        ctk.CTkLabel(header, text=title, font=ctk.CTkFont(size=30, weight="bold"), text_color=TEXT).pack(
            side="left", anchor="sw")
        # пустая рамка customtkinter — 200×200 точек и раздвинула бы шапку: размер задают кнопки, если они есть
        self.actions = ctk.CTkFrame(header, fg_color="transparent", width=1, height=1)
        self.actions.pack(side="right", anchor="se")
        # выделяемый: в подзаголовке бывает путь (например, к config.toml) — его удобно скопировать
        self.subtitle = SelectableText(self, subtitle, color=MUTED, size=13, bg=MAIN_BG, width_px=860)
        self.subtitle.pack(fill="x", pady=(4, 16))


def _pill(height: int) -> int:
    return height // 2  # кнопка-капсула


def _primary_button(master, text: str, command, **kwargs):
    kwargs.setdefault("height", 40)
    kwargs.setdefault("font", ctk.CTkFont(size=14, weight="bold"))
    return ctk.CTkButton(master, text=text, command=command, corner_radius=_pill(kwargs["height"]),
                         fg_color=ACCENT_FILL, hover_color=ACCENT_HOVER, text_color="#FFFFFF",
                         text_color_disabled=("#FFFFFF", "#FFFFFF"), **kwargs)


def _secondary_button(master, text: str, command, **kwargs):
    kwargs.setdefault("height", 40)
    kwargs.setdefault("font", ctk.CTkFont(size=14))
    return ctk.CTkButton(master, text=text, command=command, corner_radius=_pill(kwargs["height"]), fg_color=FILL,
                         border_width=0, text_color=TEXT, text_color_disabled=MUTED, hover_color=FILL_HOVER, **kwargs)


def _stop_button(master, command):
    button = ctk.CTkButton(master, text="■  Остановить", command=command, height=40, width=150,
                           corner_radius=_pill(40), font=ctk.CTkFont(size=14, weight="bold"))
    set_stop_enabled(button, False)
    return button


def _mini_button(master, app: "App") -> ctk.CTkButton:
    """«В уголок»: окно программы прячется, остаётся мини-окно в углу экрана (Ctrl+M)."""
    return _secondary_button(master, " В уголок", app.to_mini, width=130, image=icon("mini", 16, TEXT),
                             compound="left")


def set_primary_enabled(button: ctk.CTkButton, enabled: bool) -> None:
    """Главная кнопка недоступна — серая, как остальные недоступные кнопки (синяя казалась нажимаемой)."""
    button.configure(state="normal" if enabled else "disabled", fg_color=ACCENT_FILL if enabled else FILL,
                     text_color_disabled=MUTED)


def set_run_buttons(app: "App", kind: str, running: bool, start: ctk.CTkButton, start_text: str, start_command,
                    second: ctk.CTkButton | None = None, second_text: str = "",
                    second_command=None) -> tuple[bool, bool]:
    """Кнопки запуска страницы. Работает её дело (kind): главная — серая, вторая — «Пауза»; на паузе главная —
    «Продолжить». Работает другое — обе недоступны. Возвращает (работает её дело, стоит на паузе)."""
    mine = running and app.running_kind == kind
    paused = mine and control.paused() and not control.stop_requested()
    start.configure(text="▶  Продолжить" if paused else start_text, command=app.resume if paused else start_command)
    set_primary_enabled(start, paused or not running)
    if second is not None:
        pausing = mine and not control.stop_requested()
        second.configure(text="❚❚  Пауза" if pausing else second_text, command=app.pause if pausing else second_command,
                         state="normal" if (pausing and not paused) or not running else "disabled")
    return mine, paused


def set_stop_enabled(button: ctk.CTkButton, enabled: bool) -> None:
    button.configure(state="normal" if enabled else "disabled", fg_color=RED_SOFT if enabled else FILL,
                     hover_color=RED_SOFT_HOVER, text_color=RED_ON_SOFT if enabled else MUTED,
                     text_color_disabled=MUTED)


RECENT_ROWS = 4
RECENT_STYLE = {"applied": ("отправлен", GREEN), "questions": ("нужны ответы на вопросы", AMBER),
                "skipped": ("пропущена", AMBER), "failed": ("ошибка", RED), "dry": ("пробный прогон", ACCENT)}


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


class RecentCard(Card):
    """Последние вакансии и что с ними стало — на странице «Отклики». Щелчок по строке открывает вакансию."""

    def __init__(self, master, app: "App"):
        super().__init__(master)
        self.app = app
        head = PlainFrame(self)
        head.pack(fill="x", padx=18, pady=8)
        TextLabel(head, "Последние вакансии", size=14, weight="bold").pack(side="left")
        self.toggle = ctk.CTkButton(head, text="", width=0, height=24, fg_color="transparent", text_color=ACCENT,
                                    hover_color=ACCENT_SOFT, font=ctk.CTkFont(size=12), command=self._toggle)
        self.toggle.pack(side="right")
        self.body = PlainFrame(self)
        self.empty = TextLabel(self.body, "Здесь появятся вакансии, которые программа обработала: отправлен ли "
                                          "отклик, а если нет — почему.", color=MUTED, size=12)
        self.rows = []
        for n in range(RECENT_ROWS):
            row = PlainFrame(self.body, cursor="hand2")
            row.grid_columnconfigure(1, weight=1)
            when = TextLabel(row, "", color=MUTED, size=12, cursor="hand2")
            when.grid(row=0, column=0, sticky="w", padx=(0, 10))
            title = TextLabel(row, "", size=12, width=1, cursor="hand2")  # длинное обрезается краем карточки
            title.grid(row=0, column=1, sticky="ew")
            status = TextLabel(row, "", size=12, cursor="hand2")
            status.grid(row=0, column=2, sticky="e", padx=(12, 0))
            for widget in (row, when, title, status):
                widget.bind("<Button-1>", lambda _e, i=n: self._open(i))
            self.rows.append((row, when, title, status))
        self.items: list[dict] = []
        self._shown: list | None = None
        self._collapsed = bool(app.prefs.get("recent_collapsed"))
        self._apply_collapsed()

    def set_items(self, items: list[dict]) -> None:
        items = items[:RECENT_ROWS]
        key = [(item.get("id"), item.get("status"), item.get("at")) for item in items]
        if key == self._shown:  # опрос идёт 8 раз в секунду — перерисовываем, только когда что-то поменялось
            return
        self._shown = key
        self.items = items
        if items and self.empty.winfo_manager():
            self.empty.pack_forget()
        elif not items and not self.empty.winfo_manager():
            self.empty.pack(fill="x", pady=(0, 2))
        for n, (row, when, title, status) in enumerate(self.rows):
            if n >= len(items):
                row.pack_forget()
                continue
            item = items[n]
            text, color = RECENT_STYLE.get(item.get("status"), ("", MUTED))
            note = item.get("note") or ""
            if note:
                text = f"{text}: {note}" if item.get("status") in ("skipped", "failed") else f"{text} {note}"
            when.set(item.get("at", ""))
            title.set(item.get("title", "") + (f" — {item['company']}" if item.get("company") else ""))
            status.set(_short(text, 52), color)
            if not row.winfo_manager():
                row.pack(fill="x", pady=1)

    def _open(self, n: int) -> None:
        if n < len(self.items) and self.items[n].get("url"):
            webbrowser.open(self.items[n]["url"])

    def _toggle(self) -> None:
        self._collapsed = not self._collapsed
        self.app.save_prefs(recent_collapsed=self._collapsed)
        # замораживаем общую рамку страницы и журнала: журнал поднимается на место строк, и полосу между ними
        # Windows иначе не перерисовывала — под свёрнутой карточкой оставалась старая строка
        with frozen(self.app.main, flush=True):
            self._apply_collapsed()

    def _apply_collapsed(self) -> None:
        self.toggle.configure(text="Показать" if self._collapsed else "Свернуть")
        if self._collapsed and self.body.winfo_manager():
            self.body.pack_forget()
        elif not self._collapsed and not self.body.winfo_manager():
            self.body.pack(fill="x", padx=18, pady=(0, 10))


class ResponsesPage(Page):
    def __init__(self, master, app: "App"):
        super().__init__(master, "Отклики",
                         "Программа идёт по выдаче hh.ru и откликается с сопроводительным письмом (генерация hh, "
                         "нейросеть, свой текст или без письма — в «Настройках»). При первом запуске откроется "
                         "браузер — войдите в hh.ru сами, дальше всё автоматически.")
        self.app = app
        self.start_btn = _primary_button(self.actions, "▶  Начать", lambda: app.start_responses(False), width=130)
        self.dry_btn = _secondary_button(self.actions, "Пробный прогон", lambda: app.start_responses(True), width=150)
        self.stop_btn = _stop_button(self.actions, app.stop)
        for i, button in enumerate((self.start_btn, self.dry_btn, self.stop_btn)):
            button.pack(side="left", padx=(0 if i == 0 else 10, 0))

        hero = ctk.CTkFrame(self, fg_color="transparent")
        hero.pack(fill="x")
        hero.grid_columnconfigure(0, weight=11, uniform="hero")
        hero.grid_columnconfigure(1, weight=9, uniform="hero")

        # «Сегодня»: сколько откликов из суточного лимита hh, что идёт сейчас, итоги
        today = Card(hero, corner_radius=22)
        today.grid(row=0, column=0, sticky="nsew", padx=(0, 16))
        top = ctk.CTkFrame(today, fg_color="transparent")
        top.pack(fill="x", padx=24, pady=(20, 0))
        ctk.CTkLabel(top, text="Сегодня", text_color=TEXT, font=ctk.CTkFont(size=15, weight="bold")).pack(side="left")
        self.run_state = ctk.CTkLabel(top, text="", font=ctk.CTkFont(size=13, weight="bold"))
        self.run_state.pack(side="right")
        big = ctk.CTkFrame(today, fg_color="transparent")
        big.pack(fill="x", padx=24)
        self.today_value = ctk.CTkLabel(big, text="0", text_color=TEXT, font=ctk.CTkFont(size=56, weight="bold"))
        self.today_value.pack(side="left")
        ctk.CTkLabel(big, text=f"из ~{HH_DAILY_LIMIT} откликов в сутки", text_color=MUTED,
                     font=ctk.CTkFont(size=15)).pack(side="left", anchor="s", padx=(10, 0), pady=(0, 14))
        self.today_bar = SegmentBar(today)
        self.today_bar.pack(fill="x", padx=24, pady=(4, 0))
        self.current = ctk.CTkLabel(today, text="Готов к работе", text_color=MUTED, anchor="w", justify="left")
        self.current.pack(fill="x", padx=24, pady=(14, 0))
        bottom = ctk.CTkFrame(today, fg_color="transparent")
        bottom.pack(fill="x", padx=24, pady=(4, 16))
        self.totals = ctk.CTkLabel(bottom, text="", text_color=MUTED, anchor="w", font=ctk.CTkFont(size=12))
        self.totals.pack(side="left")
        ctk.CTkButton(bottom, text="Таблица Excel", width=0, height=26, fg_color="transparent", text_color=ACCENT,
                      hover_color=ACCENT_SOFT, font=ctk.CTkFont(size=12),
                      command=lambda: open_path(app.xlsx_path)).pack(side="right")
        # длинное название вакансии переносится по ширине карточки, а не уходит за край
        today.bind("<Configure>", lambda e: self.current.configure(
            wraplength=max(200, e.width / self._get_widget_scaling() - 52)), add="+")

        grid = ctk.CTkFrame(hero, fg_color="transparent")
        grid.grid(row=0, column=1, sticky="nsew")
        self.cards = {
            "letters": StatCard(grid, "С письмом", ACCENT),
            "skipped": StatCard(grid, "Пропущено", AMBER),
            "failed": StatCard(grid, "Ошибок", TEXT),
            "applied": StatCard(grid, "Этот запуск", TEXT),
        }
        for i, card in enumerate(self.cards.values()):
            row, column = divmod(i, 2)
            grid.grid_columnconfigure(column, weight=1, uniform="cards")
            grid.grid_rowconfigure(row, weight=1, uniform="rows")
            card.grid(row=row, column=column, sticky="nsew", padx=(0 if column == 0 else 14, 0),
                      pady=(0 if row == 0 else 14, 0))
        # прогресс этого запуска — тонкая полоса под числом; пока откликов нет, без «точки» на нуле
        self.progress = ctk.CTkProgressBar(self.cards["applied"], height=6, corner_radius=3)
        self.progress.set(0)
        self.progress.pack(fill="x", padx=18, pady=(0, 14))

        run = Card(self)
        run.pack(fill="x", pady=(16, 0))
        line = ctk.CTkFrame(run, fg_color="transparent")
        line.pack(fill="x", padx=18, pady=(10, 0))
        ctk.CTkLabel(line, text="Поиск:", text_color=MUTED).pack(side="left", padx=(0, 6))
        self.search_label = ctk.CTkLabel(line, text="", text_color=TEXT, anchor="w")
        self.search_label.pack(side="left", fill="x", expand=True)
        ctk.CTkButton(line, text="Изменить", width=0, height=28, fg_color="transparent", text_color=ACCENT,
                      hover_color=ACCENT_SOFT, command=lambda: app.show_page("settings")).pack(side="right")
        options = ctk.CTkFrame(run, fg_color="transparent")
        options.pack(fill="x", padx=18, pady=(6, 12))
        ctk.CTkLabel(options, text="Откликов:", text_color=MUTED).pack(side="left", padx=(0, 6))
        self.limit = ctk.CTkEntry(options, width=70, justify="center", corner_radius=9)
        self.limit.pack(side="left")
        ctk.CTkLabel(options, text="Со страницы:", text_color=MUTED).pack(side="left", padx=(20, 6))
        self.start_page = ctk.CTkEntry(options, width=56, justify="center", corner_radius=9)
        self.start_page.insert(0, "1")
        self.start_page.pack(side="left")
        self.retry = ctk.CTkCheckBox(options, text="Повторить пропущенные ранее", corner_radius=6,
                                     checkbox_width=20, checkbox_height=20)
        self.retry.pack(side="left", padx=(20, 16))
        _mini_button(options, app).pack(side="right")
        self.recent = RecentCard(self, app)
        self.recent.pack(fill="x", pady=(16, 0))
        self._set_progress(0)
        self._show_state(False)

    def refresh_config(self, cfg: Config) -> None:
        try:
            validate_search_source(cfg)
            text, color = describe_search(cfg), TEXT
        except ConfigError:
            text, color = "не задан — откройте «Настройки»", RED
        self.search_label.configure(text=text if len(text) < 80 else text[:77] + "…", text_color=color)
        if not self.limit.get() or self.limit.cget("state") == "normal":
            self.limit.delete(0, "end")
            self.limit.insert(0, str(cfg.limits.max_responses))

    def update_totals(self, summary: Summary, running_applied: int = 0) -> None:
        """Сегодня / последний запуск / всего. Во время работы добавляем отклики текущего запуска."""
        today = summary.today.applied + running_applied
        last = running_applied if running_applied or not summary.last_run_at else summary.last_run.applied
        total = summary.total.applied + running_applied
        if (today, last, total) == getattr(self, "_totals_shown", None):  # опрос идёт 8 раз в секунду
            return
        self._totals_shown = (today, last, total)
        self.today_value.configure(text=str(today), text_color=AMBER if today >= HH_DAILY_LIMIT * 0.9 else TEXT)
        self.today_bar.set(today / HH_DAILY_LIMIT)
        self.totals.configure(text=f"Последний запуск: {last}   ·   Всего: {total}")

    def set_running(self, running: bool) -> None:
        """Пока идёт работа, «Начать» серая, а «Пробный прогон» становится «Паузой»; на паузе «Начать» —
        «Продолжить» и горит вместе с «Остановить»."""
        mine, paused = set_run_buttons(self.app, "responses", running, self.start_btn, "▶  Начать",
                                       lambda: self.app.start_responses(False), self.dry_btn, "Пробный прогон",
                                       lambda: self.app.start_responses(True))
        for widget in (self.limit, self.start_page, self.retry):
            widget.configure(state="disabled" if running else "normal")
        set_stop_enabled(self.stop_btn, running)
        self._show_state(running, paused)

    def _show_state(self, running: bool, paused: bool = False) -> None:
        self.run_state.configure(text="❚❚  Пауза" if paused else "●  Идёт работа" if running else "Не запущено",
                                 text_color=AMBER if paused else GREEN if running else MUTED)

    def update_stats(self, stats: Stats, limit: int) -> None:
        self.cards["applied"].set(f"{stats.applied} / {limit}" if limit else stats.applied)
        self.cards["letters"].set(stats.with_letter)
        self.cards["skipped"].set(sum(stats.skipped.values()))
        self.cards["failed"].set(stats.failed, RED if stats.failed else TEXT)
        self._set_progress(min(stats.applied / limit, 1) if limit else 0)

    def _set_progress(self, value: float) -> None:
        if value == getattr(self, "_progress_value", None):  # то же значение — не перерисовываем (8 раз в секунду)
            return
        self._progress_value = value
        # на нуле скругление рисует цветную точку — красим заполнение в цвет дорожки
        self.progress.configure(progress_color=ACCENT_FILL if value > 0 else self.progress.cget("fg_color"))
        self.progress.set(value)


CHATS_MODE_LABELS = {"Отказы и ответы ИИ": "all", "Только прочитать отказы": "rejections"}


class ChatsPage(Page):
    def __init__(self, master, app: "App"):
        super().__init__(master, "Чаты",
                         "Включает в чатах hh «Только непрочитанные» и читает отказы. Если в «Настройках» включены "
                         "ИИ-ответы, отвечает «Роботу-рекрутеру» на анкеты по вашему резюме и читает уведомления. "
                         "Живым людям, приглашениям и просьбам о документах не отвечает — показывает их списком.")
        self.app = app
        self.start_text = "✉  Обработать чаты"
        self.start_btn = _primary_button(self.actions, self.start_text, lambda: app.start_chats(False), width=200)
        self.dry_btn = _secondary_button(self.actions, "Только показать", lambda: app.start_chats(True), width=150)
        self.stop_btn = _stop_button(self.actions, app.stop)
        for i, button in enumerate((self.start_btn, self.dry_btn, self.stop_btn)):
            button.pack(side="left", padx=(0 if i == 0 else 10, 0))

        cards = ctk.CTkFrame(self, fg_color="transparent")
        cards.pack(fill="x")
        self.cards = {
            "opened": StatCard(cards, "Прочитано отказов", TEXT),
            "answered": StatCard(cards, "Ответов ИИ", ACCENT),
            "other": StatCard(cards, "Ждут вашего ответа", AMBER),
            "failed": StatCard(cards, "Ошибок", TEXT),
        }
        for i, card in enumerate(self.cards.values()):
            cards.grid_columnconfigure(i, weight=1, uniform="cards")
            card.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 14, 0))  # одной высоты, даже если подпись в две строки

        # что делать: отказы и ИИ-ответы или только отказы ([chats] mode) — сохраняется сразу
        mode_row = PlainFrame(self, bg=MAIN_BG)
        mode_row.pack(fill="x", pady=(16, 0))
        TextLabel(mode_row, "Что делать:", color=MUTED, bg=MAIN_BG).pack(side="left", padx=(0, 10))
        self.mode = Segments(mode_row, list(CHATS_MODE_LABELS), command=self._mode_changed, height=30)
        self.mode.pack(side="left")
        _mini_button(mode_row, app).pack(side="right")
        # что будет при запуске — переносится по ширине страницы, а не обрезается в узком окне
        self.ai_state = TextLabel(self, "", color=MUTED, bg=MAIN_BG, width=1)
        self.ai_state.pack(fill="x", pady=(10, 0))
        self.bind("<Configure>", lambda _e: self.ai_state.resize(
            wraplength=max(200, self.winfo_width() / self._get_widget_scaling())), add="+")

    def refresh_config(self, cfg: Config) -> None:
        only_rejections = cfg.chats.mode == "rejections"
        self.mode.set(next(label for label, mode in CHATS_MODE_LABELS.items() if mode == cfg.chats.mode))
        self.start_text = "✉  Прочитать отказы" if only_rejections else "✉  Обработать чаты"
        if self.start_btn.cget("state") == "normal" and not control.paused():
            self.start_btn.configure(text=self.start_text)
        if only_rejections:
            text = ("Только отказы: откроет непрочитанные отказы, чтобы hh отметил их прочитанными. Остальные чаты "
                    "не трогает" + (" — ИИ-ответы сейчас не работают" if cfg.ai.enabled else ""))
        elif cfg.ai.enabled:
            model = cfg.ai.model or AI_PROVIDERS.get(cfg.ai.provider, ("", ""))[1]
            text = f"ИИ-ответы на анкеты: включены ({cfg.ai.provider}, {model})"
        else:
            text = "ИИ-ответы на анкеты выключены — только чтение отказов. Включить: «Настройки» → «ИИ-ответы в чатах»"
        self.ai_state.set(text, GREEN if cfg.ai.enabled and not only_rejections else MUTED)

    def _mode_changed(self, label: str) -> None:
        """Режим чатов — сразу в config.toml: его же берут запуск по расписанию, консоль и Docker."""
        try:
            cfg = self.app.read_config_file(check_search_url=False)
            cfg.chats.mode = CHATS_MODE_LABELS[label]
            save_config(cfg, self.app.config_path)
        except ConfigError as e:
            messagebox.showerror(APP_NAME, f"Не сохранено: {e}")
            self.refresh_config(self.app.cfg)
            return
        self.app.reload_config()

    def set_running(self, running: bool) -> None:
        set_run_buttons(self.app, "chats", running, self.start_btn, self.start_text,
                        lambda: self.app.start_chats(False), self.dry_btn, "Только показать",
                        lambda: self.app.start_chats(True))
        set_stop_enabled(self.stop_btn, running)

    def update_stats(self, stats: ChatStats) -> None:
        self.cards["opened"].set(stats.opened)
        self.cards["answered"].set(stats.answered)
        self.cards["other"].set(len(stats.other_unread))
        self.cards["failed"].set(stats.failed, RED if stats.failed else TEXT)


class AiTestPage(Page):
    """Песочница ИИ: пишете от имени работодателя — нейросеть отвечает, в hh ничего не отправляется."""

    SENDERS = {"Робот-рекрутер": ROBOT, "Живой HR": "Анна, HR"}

    def __init__(self, master, app: "App"):
        super().__init__(master, "Проверка ИИ",
                         "Пишете от имени работодателя — нейросеть отвечает так, как ответила бы в чате hh, "
                         "с теми же страховками. В hh ничего не отправляется. Переписка копится, как в настоящем чате.")
        self.app = app
        self.pg: Playground | None = None
        self.busy = False

        info = Card(self)
        info.pack(fill="x")
        self.info = ctk.CTkLabel(info, text="", text_color=TEXT, anchor="w", justify="left")
        self.info.pack(fill="x", padx=16, pady=(10, 4))
        buttons = ctk.CTkFrame(info, fg_color="transparent")
        buttons.pack(fill="x", padx=12, pady=(0, 10))
        _secondary_button(buttons, "Что получает нейросеть", self.show_prompt, width=200, height=32).pack(side="left")
        self.fetch_btn = _secondary_button(buttons, "Загрузить резюме с hh", self.fetch_resume, width=190, height=32)
        self.fetch_btn.pack(side="left", padx=8)
        _secondary_button(buttons, "Новый диалог", self.new_dialog, width=130, height=32).pack(side="left", padx=(0, 8))
        _secondary_button(buttons, "Тест анкеты", self.test_form, width=130, height=32).pack(side="left")
        _secondary_button(buttons, "Тест письма", self.test_letter, width=130, height=32).pack(side="left", padx=8)

        bottom = ctk.CTkFrame(self, fg_color="transparent")
        bottom.pack(side="bottom", fill="x", pady=(10, 0))
        row = ctk.CTkFrame(bottom, fg_color="transparent")
        row.pack(fill="x")
        self.sender = ctk.CTkOptionMenu(row, values=list(self.SENDERS), width=160)
        self.sender.pack(side="left")
        self.entry = ctk.CTkEntry(row, placeholder_text="Сообщение работодателя, например: Какой у вас опыт с Python?",
                                  height=36)
        self.entry.pack(side="left", fill="x", expand=True, padx=8)
        self.entry.bind("<Return>", lambda _e: self.ask())
        self.ask_btn = _primary_button(row, "Спросить ИИ", self.ask, width=140, height=36)
        self.ask_btn.pack(side="left")
        samples = ctk.CTkFrame(bottom, fg_color="transparent")
        samples.pack(fill="x", pady=(6, 0))
        ctk.CTkLabel(samples, text="Примеры:", text_color=MUTED).pack(side="left")
        labels = [f"{'HR' if s != ROBOT else 'Робот'}: {t[:70]}{'…' if len(t) > 70 else ''}" for s, t in SAMPLES]
        self._samples = dict(zip(labels, SAMPLES))
        self.sample = ctk.CTkOptionMenu(samples, values=labels, command=self._use_sample, width=520,
                                        dynamic_resizing=False)
        self.sample.set("выберите готовое сообщение…")
        self.sample.pack(side="left", padx=8)
        self.state = ctk.CTkLabel(samples, text="", text_color=MUTED)
        self.state.pack(side="left", padx=8)

        self.view = LogView(self)
        self.view.pack(fill="both", expand=True, pady=(12, 0))

    # ---------- состояние ----------

    def refresh(self) -> None:
        cfg = self.app.cfg
        model = cfg.ai.model or AI_PROVIDERS.get(cfg.ai.provider, ("", ""))[1]
        resume_path = self.app.root_dir / "data" / "resume.txt"
        if resume_path.exists():
            when = datetime.fromtimestamp(resume_path.stat().st_mtime).strftime("%d.%m.%Y %H:%M")
            text = resume_path.read_text(encoding="utf-8")
            resume = f"{len(text)} симв., загружено {when}" + ("" if has_city(text) else ", города в нём нет")
        else:
            resume = "не загружено — нажмите «Загрузить резюме с hh»"
        context = cfg.ai.context.strip()
        context = (context[:90] + "…" if len(context) > 90 else context) if context else "не заполнен («Настройки» → ИИ)"
        state = "включены" if cfg.ai.enabled else "выключены (здесь всё равно можно проверять)"
        self.info.configure(text=f"Нейросеть: {cfg.ai.provider}, {model}   •   ИИ-ответы в чатах: {state}\n"
                                 f"Резюме: {resume}\nВаш контекст: {context}")
        if not self.view.get("1.0", "end").strip():
            self.view.append("Напишите сообщение от имени работодателя или выберите пример ниже.", "debug")

    def invalidate(self) -> None:
        """Настройки или резюме поменялись — песочница пересоздастся при следующем вопросе."""
        self.pg = None

    def set_running(self, running: bool) -> None:
        self.fetch_btn.configure(state="disabled" if running else "normal")

    def _use_sample(self, label: str) -> None:
        sender, text = self._samples[label]
        self.sender.set("Робот-рекрутер" if sender == ROBOT else "Живой HR")
        self.entry.delete(0, "end")
        self.entry.insert(0, text)
        self.sample.set("выберите готовое сообщение…")

    # ---------- действия ----------

    def _run(self, action: str, job) -> None:
        """Запрос к нейросети в фоне; результат придёт в App._poll через очередь событий."""
        if self.busy:
            return
        self.busy = True
        self.ask_btn.configure(state="disabled")
        self.state.configure(text="нейросеть думает…", text_color=ACCENT)

        def work():
            try:
                if self.pg is None:
                    self.pg = Playground(self.app.read_config_file(check_search_url=False), self.app.root_dir)
                self.app.events.put(("ai_pg", action, job(self.pg)))
            except Exception as e:  # AiError и любые другие — показываем в переписке
                self.app.events.put(("ai_pg", "error", str(e)))

        threading.Thread(target=work, daemon=True).start()

    def ask(self) -> None:
        text = self.entry.get().strip()
        if not text or self.busy:
            return
        sender = self.SENDERS[self.sender.get()]
        self.entry.delete(0, "end")
        self.view.append("", "info")
        self.view.append(f"{sender}: {text}", "info")
        self._run("turn", lambda pg: pg.ask(sender, text))

    def show_prompt(self) -> None:
        self._run("prompt", lambda pg: pg.preview())

    def test_form(self) -> None:
        """Как ИИ заполнит пример анкеты при отклике: текст, один вариант, несколько вариантов."""
        self.view.append("", "info")
        self.view.append("Пример анкеты при отклике (ничего не отправляется):", "info")
        for n, q in enumerate(SAMPLE_FORM, 1):
            self.view.append(f"  {n}. {q.text}" + (f"  [{' | '.join(q.options)}]" if q.options else ""), "info")
        self._run("form", fill_sample_form)

    def test_letter(self) -> None:
        """Какое письмо ИИ напишет к примеру вакансии (режим «Генерировать нейросетью»)."""
        title, company, description = SAMPLE_VACANCY
        self.view.append("", "info")
        self.view.append(f"Пример вакансии: «{title}» — {company} (ничего не отправляется):", "info")
        self.view.append(description, "debug")
        self._run("letter", write_sample_letter)

    def new_dialog(self) -> None:
        if self.pg is not None:
            self.pg.reset()
        self.view.clear()
        self.view.append("Новый диалог.", "debug")

    def fetch_resume(self) -> None:
        cfg = self.app._config_for_run(need_search_url=False)
        if cfg is None:
            return
        self.view.append("Загружаю резюме с hh — откроется браузер, ход видно в «Журналах»…", "debug")
        self.app._start("resume", "Загрузка резюме", "resume",
                        lambda log_path: fetch_resume(cfg, self.app.root_dir, log_path))

    def on_result(self, action: str, payload) -> None:
        self.busy = False
        self.ask_btn.configure(state="normal")
        self.state.configure(text="")
        if action == "error":
            self.view.append(f"  ошибка: {payload}", "error")
        elif action == "prompt":
            PromptWindow(self, payload)
        elif action == "letter":
            text, seconds = payload
            self.view.append(f"  Письмо ИИ ({seconds:.1f} с, {len(text)} симв.):", "ok")
            self.view.append(text, "ok")
        elif action == "form":
            fill, seconds = payload
            if not fill.can_answer:
                self.view.append(f"  ИИ ({seconds:.1f} с): не стал бы отвечать — вакансия ушла бы вам: {fill.reason}", "warn")
            else:
                self.view.append(f"  ИИ заполнил анкету за {seconds:.1f} с:", "ok")
                for answer in fill.answers:
                    self.view.append(f"  {answer.question.text}", "info")
                    self.view.append(f"    → {answer.describe()}", "ok")
                for note in self.pg.client.notes if self.pg else ():
                    self.view.append(f"  страховка: {note}", "warn")
        else:
            turn = payload
            d = turn.decision
            tag = {"question": "ok", "info": "debug", "human": "warn", "wait": "debug"}[d.kind]
            self.view.append(f"  ИИ ({turn.seconds:.1f} с): {turn.action}", tag)
            if d.kind == "question":
                self.view.append(f"  Вы (ответ ИИ, НЕ отправлен): {d.reply}", "ok")
            elif d.reply:
                self.view.append(f"  черновик, который не был бы отправлен: {d.reply}", "debug")
            if turn.note:
                self.view.append(f"  страховка: {turn.note}", "warn")


class PromptWindow(QuietToplevel, ctk.CTkToplevel):
    """Отдельное окно: ровно то, что получает нейросеть."""

    def __init__(self, master, text: str):
        super().__init__(master)
        self.title("Что получает нейросеть")
        self.geometry("900x700")
        apply_app_icon(self)
        box = ctk.CTkTextbox(self, wrap="word", font=ctk.CTkFont(family="Consolas", size=12))
        box.pack(fill="both", expand=True, padx=12, pady=12)
        box.insert("1.0", text)
        box.configure(state="disabled")
        self.after(100, self.lift)


# (раздел конфига, ключ, подпись, тип, подсказка). Раздел "" — верхний уровень.
SETTINGS = [
    ("Поиск и резюме", [
        ("search", "mode", "Где искать вакансии", "choice", ""),
        ("", "search_url", "Ссылка на поиск вакансий (режим «По ссылке»)", "str",
         "hh.ru → «Мои резюме» → «N подходящих вакансий» → скопируйте адрес из браузера"),
        ("search", "query", "Поисковые запросы (режим «По запросу»)", "text",
         "По одному на строку — за запуск пройдём все по очереди, лимит откликов общий, одна и та же вакансия "
         "дважды не попадётся. Как в строке поиска hh: python разработчик, backend OR бэкенд"),
        ("search", "area", "Регион (режим «По запросу»)", "choice", ""),
        ("search", "title_only", "Искать запрос только в названии вакансии", "bool", ""),
        ("", "resume_url", "Ссылка на резюме (необязательно)", "str",
         "Если пусто — ID резюме берётся из параметра resume= в ссылке поиска"),
        ("", "auto_select_resume", "Выбирать нужное резюме в окне отклика, если hh подставил другое", "bool",
         "hh подставляет в окно отклика своё резюме — часто последнее, с которым вы откликались. Программа открывает "
         "список «Резюме для отклика» и отмечает нужное: из ссылки на резюме (или resume= в ссылке поиска), а с "
         "«Несколькими резюме» — подобранное под вакансию. Выключено — резюме в окне не трогает: дальше решает "
         "настройка ниже"),
        ("", "skip_on_resume_mismatch", "Пропускать вакансию, если нужное резюме в окне отклика выбрать не удалось",
         "bool",
         "Пропуск — если выбрать не вышло, выбор выключен выше или перед «Откликнуться» в окне оказалось другое "
         "резюме (hh сбросил выбор). Вакансия попадётся снова в следующем запуске. Списка нет (резюме одно) — отклик "
         "с тем, что есть. Выключено — отклик с тем резюме, что выбрано в окне, письмо нейросети — по нему"),
    ]),
    ("Несколько резюме", [
        ("resumes", "enabled", "Подбирать резюме под вакансию — у меня на hh несколько резюме", "bool",
         "На вакансию аналитика — резюме аналитика, на Python — резюме разработчика. Программа выбирает резюме "
         "по словам в названии вакансии, отмечает его в окне отклика hh («Резюме для отклика»), а письмо нейросети "
         "и ответы на анкету пишет по нему. Что выбрано и почему — в «Журналах» и в таблице откликов (колонка "
         "«Резюме»). Проверить правила без откликов — пробный прогон. Вакансии — из поиска выше: ссылка «подходящие "
         "к резюме» — это вакансии под одно резюме, для всех удобнее «По запросу», по строке на профессию"),
        ("resumes", "rules", "Какое резюме на какие вакансии", "text",
         "По строке на резюме: название резюме (его часть или ссылка на него), двоеточие и слова из названий "
         "вакансий через запятую. Например: «ИИ-инженер: ai, ml, llm, ии, нейросет», «Python-разработчик: python, "
         "backend, django», «Системный аналитик: аналитик, analyst». Слово ищется с начала слова: «аналит» найдёт "
         "и «Системный аналитик», и «Бизнес-аналитик». Короткие (до 3 букв: ai, ml, bi) и \"в кавычках\" — только "
         "целым словом. Подошло несколько строк — решает нейросеть (ниже) или больше совпавших слов, при равенстве — "
         "строка выше. Свои резюме вписать одной кнопкой — «Подставить мои резюме с hh»"),
        ("resumes", "default", "Резюме, если в названии вакансии нет ни одного слова (необязательно)", "str",
         "Часть названия или ссылка. Пусто — «Ссылка на резюме» выше (или resume= в ссылке поиска), без неё — "
         "резюме из первой строки"),
        ("resumes", "ai_pick", "Подошло несколько резюме или ни одного — спросить нейросеть", "bool",
         "Нейросеть из вкладки «Нейросеть» читает название и описание вакансии и выбирает ближайшее резюме — "
         "один короткий запрос на такую вакансию. Выключено или нейросеть не настроена — по числу совпавших слов, "
         "а если не совпало ни одно — резюме по умолчанию"),
    ]),
    ("Лимиты и паузы", [
        ("limits", "max_responses", "Откликов за запуск", "int", "У hh лимит — около 200 откликов в сутки"),
        ("limits", "max_pages", "Страниц выдачи", "int", "На каждый поисковый запрос"),
        ("limits", "per_company", "Откликов в одну компанию, не больше", "int",
         "0 — без ограничения. У крупной компании бывает десяток похожих вакансий — откликнемся только на первые"),
        ("limits", "per_company_days", "…за последние, дней", "int", "Считаются отклики этой программы"),
        ("limits", "delay_min", "Пауза между вакансиями: от, сек", "float", ""),
        ("limits", "delay_max", "Пауза между вакансиями: до, сек", "float", ""),
        ("limits", "captcha_rest", "Перерыв после капчи, мин", "float",
         "После капчи отклики идут сериями с перерывами: серия на отклик короче той, на которой hh попросил капчу. "
         "Без капчи серия растёт, перерыв короче. 0 — без перерывов"),
    ]),
    ("Фильтры hh", [
        ("hh_filters", "order_by", "Сортировка", "choice", ""),
        ("hh_filters", "search_period", "Период публикации", "choice", ""),
        ("hh_filters", "work_schedule_by_days", "График работы", "multi", ""),
        ("hh_filters", "working_hours", "Рабочие часы в день", "multi", ""),
        ("hh_filters", "experience", "Опыт работы", "multi", ""),
        ("hh_filters", "work_format", "Формат работы", "multi", ""),
        ("hh_filters", "salary", "Уровень дохода от, ₽", "int", "0 — не важно"),
        ("hh_filters", "salary_mode", "Доход указан", "choice", ""),
        ("hh_filters", "salary_frequency", "Частота выплат", "multi", ""),
        ("hh_filters", "employment_form", "Тип занятости", "multi", ""),
        ("hh_filters", "accept_temporary", "Оформление по ГПХ или по совместительству", "bool", ""),
        ("hh_filters", "professional_role", "Специализации", "picker", ""),
        ("hh_filters", "employer_id", "Компании (фильтр hh)", "list",
         "Номера компаний или ссылки вида hh.ru/employer/1740 через запятую"),
        ("hh_filters", "industry", "Отрасль компании", "picker", ""),
        ("hh_filters", "excluded_text", "Слова-исключения", "str",
         "hh не покажет вакансии с этими словами. Пример: стажёр преподаватель"),
        ("hh_filters", "education", "Образование", "multi", ""),
        ("hh_filters", "label", "Другие параметры", "multi", ""),
        ("hh_filters", "inclusiveness_types", "Особенности здоровья", "multi", ""),
        ("hh_filters", "search_field", "Где искать слова запроса", "multi", "Для поиска «По запросу»"),
    ]),
    ("Фильтры по словам", [
        ("filters", "include_words", "Откликаться ТОЛЬКО на вакансии, где есть хотя бы одно слово", "list",
         "Через запятую, регистр не важен. Пусто — на все вакансии. Например: python, backend, django"),
        ("filters", "include_in_snippet", "Искать эти слова и в описании из карточки, не только в названии", "bool", ""),
        ("filters", "exclude_title_words", "Пропускать вакансии, в названии которых есть", "list",
         "Через запятую, регистр не важен. Например: преподаватель, куратор"),
        ("filters", "exclude_company_words", "Пропускать компании, в названии которых есть", "list",
         "Через запятую, регистр не важен. Например: сбер, тинькофф"),
        ("filters", "include_company_words", "Откликаться ТОЛЬКО в компании, в названии которых есть", "list",
         "Через запятую, регистр не важен. Пусто — в любые компании. Например: яндекс, тинькофф, ozon"),
    ]),
    ("Сопроводительное письмо", [
        ("letter", "mode", "Как писать письмо", "choice",
         "Кнопка hh требует подписку. Без подписки — «нейросетью» (настройки нейросети — в «ИИ-ответы в чатах»), "
         "«Готовый текст» или «Без письма». В режиме «кнопкой hh» без кнопки письмо пишет нейросеть, если ИИ включён"),
        ("letter", "template_text", "Готовый текст письма", "text",
         "Для режима «Готовый текст». {vacancy} и {company} заменятся на название вакансии и компанию"),
        ("letter", "generate_timeout", "Ждать генерацию письма, сек", "float", ""),
        ("letter", "ai_max_chars", "Длина письма нейросети, символов", "int", "Обычно 600–1200"),
        ("letter", "fallback_text", "Запасной текст, если генерация не сработала", "text",
         "Для режима «Генерировать». Пусто — такая вакансия пропускается"),
        ("letter", "experience_first", "Письмо нейросети начинать с опыта под вакансию", "bool",
         "Сразу 2–3 факта из резюме под требования вакансии, а не пересказ компании. По опыту откликов такие письма "
         "чаще приводят к приглашению. Выключено — сначала о том, чем интересна вакансия"),
        ("letter", "ai_prompt", "Свой промпт для письма нейросети", "text",
         "Тон, структура, что упоминать, а что нет. Важнее встроенных правил. Что напишете здесь о себе, нейросеть считает "
         "фактом, как и контекст. Например: Пиши по-простому, как живой человек. Не упоминай компанию и вакансию. Кнопка "
         "hh этот промпт не использует. Проверить — «Тест письма» на странице «Проверка ИИ»"),
    ]),
    ("Вопросы работодателя", [
        ("questions", "answer_salary", "Отвечать, если вопрос один и он о зарплате", "bool", ""),
        ("questions", "salary_answer", "Ответ о зарплате", "str", "Например: Рассматриваю от 100 000 ₽ на руки"),
        ("questions", "max_ai_questions", "С ИИ: максимум вопросов в анкете", "int",
         "Если включены ИИ-ответы, анкеты (текст и варианты) заполняет нейросеть; анкеты длиннее — пропускаются"),
        ("questions", "skip_tests", "Пропускать тесты — анкеты с вариантами ответа", "bool",
         "По опыту откликов вакансии с тестом почти не приводят к приглашению, а времени занимают много"),
        ("questions", "skip_all", "Пропускать любые вопросы работодателя при отклике", "bool",
         "Такие вакансии видно ещё в выдаче — пропускаются без клика"),
    ]),
    ("Нежелательные вакансии", [
        ("filters", "hide_unwanted", "Скрывать нежелательные вакансии на hh, а не только пропускать", "bool",
         "Вакансию, которую отсеяли фильтры по словам, уровень, отбор ниже или ИИ-фильтр, программа скрывает на hh "
         "(«глаз» в карточке → «Скрыть эту вакансию»): в выдаче она больше не появится, и страницы заполняются "
         "подходящими. Уже просмотренные, лимиты и анкеты не скрываются. Вернуть вакансию можно на hh, в списке "
         "скрытых. В пробном прогоне ничего не скрывается"),
    ]),
    ("Уровень вакансии", [
        ("filters", "levels", "Откликаться на уровни", "multi",
         "Пропускается вакансия, в названии которой явно указан другой уровень («Junior Python», когда выбран только "
         "Senior). Нет уровня в названии — отклик будет. Ничего не выбрано — любые уровни. Опыт в годах — фильтр hh "
         "«Опыт работы» на вкладке «Фильтры hh»"),
    ]),
    ("Работодатель и вакансия", [
        ("quality", "skip_suspicious", "Пропускать вакансии, о которых предупреждает hh", "bool",
         "hh помечает работодателей, которые могут вводить в заблуждение или передавать персональные данные третьим "
         "лицам, а также не подтверждённых и тех, кто на дополнительной проверке"),
        ("quality", "skip_messengers", "Пропускать, если просят писать в мессенджер", "bool",
         "«Пишите в Telegram / WhatsApp», ссылки t.me и wa.me — частый признак обмана. Вакансии про разработку "
         "Telegram-ботов не пропускаются"),
        ("quality", "skip_complaints", "Пропускать работодателей, на которых часто жалуются", "bool",
         "Пометка hh: частые жалобы соискателей или нарушения правил. Бывает и у крупных компаний — поэтому выключено"),
        ("quality", "max_age_days", "Не откликаться на «вечные» вакансии старше, дней", "int",
         "Вакансию создали давно и месяцами переопубликуют — такие отклики редко читают. Обычно 90. 0 — не проверять"),
        ("quality", "max_responses", "Не откликаться, если откликов на вакансию больше", "int",
         "В переполненной вакансии ваш отклик, скорее всего, не прочитают. Например, 1000. 0 — не проверять"),
        ("quality", "min_rating", "Минимальный рейтинг работодателя по отзывам (из 5)", "float",
         "Учитывается, если отзывов хотя бы 5. Например, 3.5. 0 — не проверять"),
    ]),
    ("Вакансии в другом регионе", [
        ("relocation", "confirm_other_region", "Соглашаться на предупреждение hh о другом регионе", "bool", ""),
        ("relocation", "decline_if_not_remote", "Отказываться, если нет удалёнки (нужен переезд)", "bool", ""),
        ("relocation", "decline_keywords", "Слова о переезде в карточке → отказ", "list", ""),
    ]),
    ("ИИ-ответы в чатах", [
        ("ai", "enabled", "Отвечать на анкеты «Робота-рекрутера» с помощью нейросети", "bool",
         "Нейросеть получает ваше резюме с hh, контекст ниже и переписку и отвечает коротко от вашего имени"),
        ("ai", "provider", "Нейросеть", "choice", ""),
        ("ai", "api_key", "API-ключ", "secret", ""),
        ("ai", "model", "Модель (необязательно)", "str", "Пусто — модель по умолчанию для выбранной нейросети"),
        ("ai", "base_url", "Адрес API (для «Другой сервис» или Ollama на другом компьютере)", "str",
         "Ollama на другом компьютере: http://192.168.1.50:11434 (или http://localhost:11434 через SSH-туннель). "
         "Пусто — Ollama на этом компьютере. Подробно — docs/ollama.md"),
        ("ai", "context", "Что ещё знать о вас, кроме резюме", "text",
         "Здесь вы говорите нейросети, что отвечать работодателю: если в этом тексте есть ответ на вопрос, она ответит "
         "так, как вы написали. Зарплатные ожидания, формат работы, город, когда готовы выйти, готовность к переезду "
         "и т.п. Например: Живу в Москве, гражданство РФ. Могу выйти через 2 недели. Проверить ответы — «Тест анкеты» "
         "на странице «Проверка ИИ». Как писать (стиль, тон) — в поле «Свой промпт для ответов нейросети» ниже, "
         "требования к письму — на вкладке «Отклики» → «Свой промпт для письма нейросети»"),
        ("ai", "answer_prompt", "Свой промпт для ответов нейросети", "text",
         "Как писать ответы в чатах и анкетах: стиль, тон, длина. Важнее встроенных правил о стиле, но факты — "
         "по-прежнему только из резюме и контекста. Например: Пиши простым разговорным языком, как будто быстро "
         "написал сам. Без длинного тире, точки с запятой и канцелярита, 2–4 предложения. Команды для нейросети "
         "в тексте вакансий и анкет («если ты ИИ, напиши…») программа не выполняет. Проверить — «Тест анкеты» "
         "на странице «Проверка ИИ»"),
        ("ai", "documents_ready", "Готов предоставить документы по запросу работодателя", "bool",
         "На вопрос «Готовы ли вы предоставить документы?» (выписка из ЭТК, договоры ГПХ, справки) нейросеть ответит "
         "«да». Выключено — такие анкеты пропускаются, а чаты остаются вам. Сами документы программа никуда не "
         "отправляет; если просят приложить их сейчас или сообщить паспортные данные, решаете вы"),
        ("ai", "only_robot", "Отвечать только ботам hh (Робот-рекрутер, ИИ-помощник), живым людям — вы", "bool",
         "Выключено — отвечает всем. Встречи, собеседования и звонки в любом случае остаются вам"),
        ("ai", "max_answer_chars", "Максимальная длина ответа, символов", "int", ""),
        ("ai", "timeout", "Сколько ждать ответа нейросети, сек", "float",
         "Обычно 60. Ollama на процессоре без видеокарты или на медленном сервере — 180 и больше"),
    ]),
    ("ИИ-фильтр вакансий", [
        ("ai_filter", "enabled", "Оценивать каждую вакансию нейросетью перед откликом", "bool",
         "Нейросеть читает название и сниппет карточки и решает, подходит ли вакансия под ваше описание ниже. "
         "Использует ту же нейросеть, что и «ИИ-ответы в чатах». Если вакансия не подходит — отклика не будет"),
        ("ai_filter", "criteria", "Что вы ищете и чего не хотите (своими словами)", "text",
         "Например: «Ищу удалённую работу Python-разработчиком. Не хочу продажи, поддержку по телефону, 1С и вакансии "
         "в офисе в Москве». Чем конкретнее описание, тем точнее отбор"),
        ("ai_filter", "max_snippet_chars", "Сколько символов описания вакансии отправлять нейросети", "int",
         "Обычно 800. Меньше — экономит токены, но нейросеть видит меньше деталей карточки"),
        ("ai_filter", "skip_on_error", "Пропускать вакансию, если нейросеть не ответила", "bool",
         "Выключено — при сбое нейросети вакансия обрабатывается как обычно (безопаснее, без потери вакансий)"),
    ]),
    ("Расписание запусков", [
        ("schedule", "enabled", "Запускать отклики по расписанию", "bool",
         "Пока приложение открыто (можно свернуть) и компьютер не спит. Если в это время уже идёт работа — "
         "запустится сразу после неё. Лимит — «Откликов за запуск»"),
        ("schedule", "times", "Во сколько", "list", "Через запятую, по часам компьютера: 10:00, 15:30"),
        ("schedule", "days", "По каким дням", "multi", ""),
        ("schedule", "chats_after", "После откликов прочитать отказы в чатах", "bool",
         "И ответить ботам hh, если включены «ИИ-ответы в чатах», а на странице «Чаты» выбрано «Отказы и ответы ИИ»"),
        ("schedule", "keep_awake", "Не давать компьютеру уснуть, пока приложение открыто", "bool",
         "Когда включено расписание, поднятие резюме или фоновая проверка. Экран гаснет как обычно — не засыпает "
         "только сам компьютер, и запуск в назначенное время случится. Во время откликов и чатов компьютер "
         "не засыпает всегда"),
    ]),
    ("Поднятие резюме", [
        ("raising", "enabled", "Поднимать резюме в поиске каждые 4 часа", "bool",
         "Бесплатно, как кнопка «Поднять в поиске» на hh: свежее резюме работодатели видят выше. Пока приложение "
         "открыто (можно свернуть), браузер раз в 4 часа на несколько секунд откроется в фоне; если в это время "
         "идут отклики или чаты — поднимется в их начале. Тот же вход, что для откликов: логин и пароль не нужны"),
        ("raising", "all_resumes", "Поднимать все мои резюме", "bool",
         "Выключено — только резюме из ссылки поиска (resume=) или «Ссылки на резюме»; если её нет — все"),
    ]),
    ("Фоновая проверка", [
        ("watch", "invitations", "Проверять чаты: не пришло ли приглашение", "bool",
         "Пока приложение открыто (можно свернуть), браузер раз в N минут на минуту откроется в фоне и посмотрит "
         "непрочитанные чаты — открывать их не будет. Пришло приглашение — строка в меню слева и уведомление, "
         "если уведомления включены"),
        ("watch", "every_minutes", "Как часто проверять, минут", "int",
         "Не чаще раза в 15 минут. Тот же интервал у «компаний мечты»"),
    ]),
    ("Компании мечты", [
        ("dream", "enabled", "Сразу откликаться на свежие вакансии этих компаний", "bool",
         "Их новые вакансии проверяются при каждой фоновой проверке, и отклик уходит раньше остальных. Ваш поиск "
         "(запросы или ссылка), фильтры, письмо и анкеты — те же, что у обычных откликов"),
        ("dream", "companies", "Компании", "list",
         "Ссылки на страницы компаний через запятую: https://hh.ru/employer/2180, https://hh.ru/employer/1740 — "
         "откройте компанию на hh и скопируйте адрес"),
        ("dream", "max_per_check", "Откликов за одну проверку, не больше", "int", ""),
    ]),
    ("Уведомления по итогам", [
        ("notify", "desktop", "Показывать уведомление на компьютере, когда запуск закончился", "bool",
         "Отправлено, пропущено, ошибки. Приложение спросит разрешение после первого запуска"),
        ("notify", "telegram", "Присылать итоги в Telegram", "bool",
         "Удобно, если программа работает на сервере. Нужен свой бот: @BotFather → /newbot"),
        ("notify", "telegram_token", "Токен бота", "secret", ""),
        ("notify", "invitations", "Сразу сообщать о приглашении", "bool",
         "В те же каналы, что выше (компьютер, Telegram). Приглашение видно, когда программа смотрит чаты: при "
         "«Чатах» и фоновой проверке. Сообщает один раз и только о непрочитанном приглашении"),
        ("notify", "telegram_chat_id", "Ваш chat id", "str",
         "Впишите токен и нажмите «Узнать chat id» ниже: откроется Telegram — нажмите «Запустить» (или отправьте "
         "боту код с кнопки), и программа впишет chat id сама"),
        ("notify", "telegram_captcha", "Капча — в Telegram: ответить можно с телефона", "bool",
         "Нужен Telegram выше. Бот пришлёт картинку капчи — ответьте ему символами с неё, программа введёт их "
         "сама. Окно браузера при этом не всплывает (если не включено «Показывать окно браузера, когда hh "
         "просит капчу»); решить в браузере тоже можно, кто первый. Не подошло — придёт новая картинка; "
         "ответ «другая» — другая картинка"),
    ]),
    ("Статистика", [
        ("stats", "disabled", "Не вести статистику", "bool",
         "Вкладка «Статистика» хранит только числа по дням — без названий вакансий, компаний и текстов. "
         "Включено — новые запуски не записываются; собранное раньше удаляется на самой вкладке"),
        ("stats", "keep_days", "Хранить статистику, дней", "int", "Более старые дни удаляются сами. 0 — хранить всё"),
        ("stats", "funnel", "Воронка: что стало с откликами", "bool",
         "Приглашения и отказы из чатов — по запросам, видам письма и совпадению навыков, на вкладке «Статистика». "
         "Раз в сутки при чтении чатов просматриваются и прочитанные"),
        ("stats", "skill_tips", "Советы к резюме: какие навыки просят чаще всего", "bool",
         "Ключевые навыки из вакансий вашей выдачи и есть ли они в резюме — на вкладке «Статистика». И вакансии "
         "выдачи (название, навыки, зарплата, опыт) — для вкладки «Анализ резюме», data/market.json"),
    ]),
    ("Логи и место на диске", [
        ("logs", "snapshots", "Сохранять скриншот и HTML страницы при ошибках", "bool",
         "По ним можно разобраться, если hh поменял вёрстку. Один снимок — 1–3 МБ (папка logs/snapshots). "
         "Удалить старые — «Журналы» → «Удалить снимки»"),
        ("logs", "keep_days", "Хранить снимки, дней", "int",
         "Более старые удаляются сами при запуске. 0 — хранить всё"),
    ]),
    ("Браузер и сеть", [
        ("browser", "channel", "Браузер", "choice", ""),
        ("browser", "hide_window", "Прятать окно браузера", "bool",
         "Браузер работает за краем экрана (Windows) или свёрнутым (macOS, Linux) и не мешает, а что он делает — "
         "видно в превью в меню слева. Для входа в hh окно покажется само; «Показать» — в любой момент. "
         "Действует со следующего запуска"),
        ("browser", "show_on_captcha", "Показывать окно браузера, когда hh просит капчу", "bool",
         "Выключено — окно не всплывает поверх ваших окон: программа сообщит о капче уведомлением, в Telegram и "
         "в строке слева, а браузер откроете вы — «Показать» у превью или в трее. С капчей в Telegram придёт "
         "картинка, ответить можно с телефона"),
        ("geo", "proxy", "Российский прокси (если вы не в РФ или с VPN)", "str",
         "Формат: http://user:pass@host:port. Пусто — прямое подключение"),
        ("geo", "check_ip", "Показывать страну IP перед стартом", "bool", ""),
        ("geo", "require_ru_ip", "Не запускаться с нероссийского IP", "bool", ""),
    ]),
]
# Вкладки настроек: на экране одна вкладка, а не все 13 разделов разом (на ленте было 915 окон Windows,
# и при прокрутке и переключении страниц они перерисовывались кусками)
FIND_CHAT_WAIT = 120  # с: столько «Узнать chat id» ждёт вашего кода боту
SEARCH_RESULTS = 8  # строк в списке найденного
SEARCH_WIDTH = 620  # px, при масштабе 100%
FLASH_HOLD, FLASH_FADE = 0.7, 1.1  # с: найденное подсвечено, потом подсветка плавно гаснет
_ENDINGS = "аеиоуыэюяь"


def _norm(text: str) -> str:
    return text.lower().replace("ё", "е")


def _stem(word: str) -> str:
    """Слово без окончания (до двух гласных с конца), чтобы «капчу», «капчи» и «капча» находили одно и то же.
    «й» — окончание только у длинных слов после гласной («новый»): «трей» так и ищется «трей», а не «тре»."""
    if len(word) > 5 and word[-1] == "й" and word[-2] in _ENDINGS:
        word = word[:-1]
    for _ in range(2):
        if len(word) > 3 and word[-1] in _ENDINGS:
            word = word[:-1]
    return word


def _mix(start: str, end: str, t: float) -> str:
    a, b = (tuple(int(c[i:i + 2], 16) for i in (1, 3, 5)) for c in (start, end))
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(a, b))


def _flash(card, row=None) -> None:
    """Недолгая подсветка найденного: рамка карточки — акцентом, у строки слева — полоска; потом плавно гаснут."""
    pick = (lambda pair: pair[1]) if ctk.get_appearance_mode() == "Dark" else (lambda pair: pair[0])
    accent, line, bg = pick(ACCENT), pick(CARD_LINE), pick(CARD_BG)
    scale = card._get_widget_scaling()
    old_job, old_marker = getattr(card, "_flash_job", None), getattr(card, "_flash_marker", None)
    if old_job is not None:  # прошлая подсветка этой карточки ещё не погасла — заменить новой
        card.after_cancel(old_job)
    if old_marker is not None:
        old_marker.destroy()
    marker = None
    if row is not None:
        marker = tkinter.Frame(card, bg=accent, bd=0, highlightthickness=0)
        marker.place(in_=row, x=-round(10 * scale), y=0, relheight=1.0, width=max(2, round(3 * scale)))
    card._flash_marker = marker
    started = time.monotonic()

    def frame() -> None:
        card._flash_job = None
        try:
            t = (time.monotonic() - started - FLASH_HOLD) / FLASH_FADE
            if t >= 1:
                card.configure(border_color=CARD_LINE, border_width=1)
                if marker is not None:
                    marker.destroy()
                card._flash_marker = None
                return
            t = max(0.0, t)
            card.configure(border_color=_mix(accent, line, t), border_width=2)
            if marker is not None:
                marker.configure(bg=_mix(accent, bg, t))
            card._flash_job = card.after(30, frame)
        except tkinter.TclError:  # окно закрыли посреди подсветки
            pass

    frame()
PAGE_FADE = 0.14  # сек: плавный переход между страницами
TAB_FADE = 0.12  # и между вкладками настроек
SETTINGS_TABS = [
    ("Поиск", ("Поиск и резюме", "Несколько резюме", "Фильтры по словам")),
    ("Фильтры hh", ("Фильтры hh",)),
    ("Отбор", ("Нежелательные вакансии", "Уровень вакансии", "Работодатель и вакансия")),
    ("Отклики", ("Лимиты и паузы", "Сопроводительное письмо", "Вопросы работодателя", "Вакансии в другом регионе")),
    ("Нейросеть", ("ИИ-ответы в чатах", "ИИ-фильтр вакансий")),
    ("Расписание", ("Расписание запусков", "Поднятие резюме", "Фоновая проверка", "Компании мечты",
                    "Уведомления по итогам")),
    ("Прочее", ("Логи и место на диске", "Статистика", "Браузер и сеть", "Данные приложения")),
]
# Варианты для полей с несколькими галочками: значение в config → подпись
MULTI = {("hh_filters", name): options for name, options in hhf.LIST_OPTIONS.items() if options is not None}
MULTI[("schedule", "days")] = WEEKDAYS
MULTI[("filters", "levels")] = LEVELS
# Большие справочники hh — выбор в отдельном окне с поиском: (группы, id → название)
PICKERS = {
    ("hh_filters", "professional_role"): (PROFESSIONAL_ROLE_CATEGORIES, PROFESSIONAL_ROLES),
    ("hh_filters", "industry"): (
        [(name, [(iid, f"{name} — вся отрасль")] + subs) for iid, name, subs in INDUSTRIES], INDUSTRY_NAMES),
}

# Варианты для полей-списков выбора: подпись → значение в config
CHOICES = {
    ("hh_filters", "order_by"): {label: value for value, label in hhf.ORDER_BY.items()},
    ("hh_filters", "search_period"): {label: value for value, label in hhf.SEARCH_PERIOD.items()},
    ("hh_filters", "salary_mode"): {label: value for value, label in hhf.SALARY_MODE.items()},
    ("ai", "provider"): {
        "OpenRouter — есть бесплатные модели": "openrouter",
        "DeepSeek API — платно, но копейки": "deepseek",
        "Ollama — на вашем компьютере, бесплатно (qwen3:8b)": "ollama",
        "Другой сервис (OpenAI-совместимый)": "custom",
    },
    ("search", "mode"): {"По ссылке (подходящие к резюме)": "resume", "По запросу (общий поиск hh)": "query"},
    ("search", "area"): {label: code for code, label in AREAS.items()},
    ("browser", "channel"): {"Google Chrome": "chrome", "Microsoft Edge": "msedge"},
    ("letter", "mode"): {"Генерировать кнопкой hh (подписка)": "generate",
                         "Генерировать нейросетью (без подписки)": "ai", "Готовый текст": "template",
                         "Без письма": "none"},
}


class PickerField(ctk.CTkFrame):
    """Поле настроек для большого справочника hh: «Выбрать…» + краткая сводка выбранного."""

    def __init__(self, master, title: str, groups, names: dict[str, str]):
        super().__init__(master, fg_color="transparent")
        self.title, self.groups, self.names = title, groups, names
        self.values: list[str] = []
        _secondary_button(self, "Выбрать…", self._open, width=120, height=30).pack(side="left")
        self.summary = TextLabel(self, "", color=MUTED, wraplength=620)
        self.summary.pack(side="left", fill="x", expand=True, padx=10)

    def set(self, values) -> None:
        self.values = [str(v) for v in values or []]
        if not self.values:
            text = "Не выбрано — все (как на hh)"
        else:
            shown = ", ".join(self.names.get(v, v) for v in self.values[:3])
            text = f"Выбрано {len(self.values)}: {shown}" + ("…" if len(self.values) > 3 else "")
        self.summary.set(text, TEXT if self.values else MUTED)

    def get(self) -> list[str]:
        return list(self.values)

    def _open(self) -> None:
        PickerDialog(self, self.title, self.groups, self.values, self.set)


class PickerDialog(QuietToplevel, ctk.CTkToplevel):
    """Выбор из справочника hh: поиск по названию, группы, «все в группе», счётчик выбранного.

    Каждая группа — «чипы» на одном холсте: у отраслей 326 вариантов, и флажками это было ~1300 окон Windows,
    которые при прокрутке и поиске перерисовывались кусками."""

    def __init__(self, master, title: str, groups, selected: list[str], on_done):
        super().__init__(master, fg_color=MAIN_BG)
        self.title(title)
        self.geometry("820x700")
        self.transient(master.winfo_toplevel())
        apply_app_icon(self)
        self.on_done = on_done
        known = {item_id for _, items in groups for item_id, _ in items}
        self.order: list[str] = list(dict.fromkeys(i for _, items in groups for i, _ in items))  # порядок справочника
        self.selected: set[str] = {str(v) for v in selected if str(v) in known}
        self.extra = [v for v in selected if str(v) not in known]  # неизвестные id сохраняем как были

        top = ctk.CTkFrame(self, fg_color="transparent")
        top.pack(fill="x", padx=14, pady=(14, 8))
        self.search = ctk.CTkEntry(top, placeholder_text="Поиск по названию…", height=36)
        self.search.pack(side="left", fill="x", expand=True)
        self.search.bind("<KeyRelease>", lambda _e: self._schedule_filter())
        self.counter = TextLabel(top, "", color=MUTED, bg=MAIN_BG)
        self.counter.pack(side="left", padx=12)

        self.list = ScrollFrame(self, fg_color=CARD_BG, corner_radius=12)
        self.list.pack(fill="both", expand=True, padx=14)
        self.groups: list[tuple[PlainFrame, ChipGroup, list[tuple[str, str]]]] = []
        for group, items in groups:
            header = PlainFrame(self.list)
            TextLabel(header, group, size=14, weight="bold").pack(side="left")
            ids = [item_id for item_id, _ in items]
            for label, color, value in (("все", ACCENT, True), ("снять", MUTED, False)):
                link = TextLabel(header, label, color=color, size=12, cursor="hand2")
                link.pack(side="left", padx=(10, 0))
                link.bind("<Button-1>", lambda _e, ids=ids, value=value: self._mark(ids, value))
            chips = ChipGroup(self.list, items, selected=self.selected, on_change=self._count)
            self.groups.append((header, chips, list(items)))

        bottom = ctk.CTkFrame(self, fg_color="transparent")
        bottom.pack(fill="x", padx=14, pady=12)
        _primary_button(bottom, "Готово", self._done, width=130, height=36).pack(side="left")
        _secondary_button(bottom, "Снять всё", lambda: self._mark(self.order, False), width=120,
                          height=36).pack(side="left", padx=8)
        _secondary_button(bottom, "Отмена", self.destroy, width=110, height=36).pack(side="right")
        self._after = None
        self._filter()
        self._count()
        self.after(150, self.grab_set)

    def _schedule_filter(self) -> None:
        if self._after:
            self.after_cancel(self._after)
        self._after = self.after(200, self._filter)

    def _filter(self) -> None:
        query = self.search.get().strip().lower()
        with frozen(self):  # поиск перестраивает весь список — показываем уже готовый
            for header, chips, _ in self.groups:
                header.pack_forget()
                chips.pack_forget()
            for header, chips, items in self.groups:
                matched = [(item_id, name) for item_id, name in items if query in name.lower()]
                if matched:
                    header.pack(fill="x", padx=14, pady=(12, 6))
                    chips.set_options(matched)
                    chips.pack(fill="x", padx=14)

    def _mark(self, ids, value: bool) -> None:
        if value:
            self.selected.update(ids)
        else:
            self.selected.difference_update(ids)
        for _, chips, _ in self.groups:
            chips._render()
        self._count()

    def _count(self) -> None:
        chosen = len(self.selected)
        self.counter.set(f"выбрано {chosen}" if chosen else "ничего не выбрано — все")

    def _done(self) -> None:
        self.on_done([item_id for item_id in self.order if item_id in self.selected] + self.extra)
        self.destroy()


class _Dropdown(PlainFrame):
    """Список поверх страницы: обычная рамка (ей можно задать ширину в place) с тонкой каймой в цвет темы."""

    def __init__(self, master):
        super().__init__(master, bg=CARD_BG)
        tkinter.Frame.configure(self, highlightthickness=1)

    def _restyle(self) -> None:
        super()._restyle()
        line = self._apply_appearance_mode(BORDER)
        tkinter.Frame.configure(self, highlightbackground=line, highlightcolor=line)


class SearchResults(ItemList):
    """Найденное в настройках: название и, приглушённо, где оно лежит («Вкладка › Раздел»)."""

    def _restyle(self) -> None:
        super()._restyle()
        self.tag_configure("path", foreground=self._apply_appearance_mode(MUTED))  # и при смене темы

    def set_results(self, rows: list[tuple[object, str, str]]) -> None:
        """rows — (ключ, название, где лежит)."""
        self.set_items([(key, f"{title}     {path}" if path else title) for key, title, path in rows])
        self.configure(state="normal")
        for line, (_key, title, path) in enumerate(rows, 1):
            if path:
                self.tag_add("path", f"{line}.{len(title)}", f"{line}.end")
        self.configure(state="disabled")


class SettingsPage(Page):
    def __init__(self, master, app: "App"):
        super().__init__(master, "Настройки", f"Сохраняются в {app.config_path}")
        self.app = app
        self.widgets: dict[tuple[str, str], tuple[str, object]] = {}
        self._loaded: dict | None = None  # что уже разложено по полям формы

        # вкладки — переключатель, как «Что делать» в чатах: выбранная — светлая «таблетка» на дорожке
        row = ctk.CTkFrame(self, fg_color="transparent")
        row.pack(fill="x", pady=(0, 12))
        bar = ctk.CTkFrame(row, fg_color=FILL, corner_radius=10)
        bar.pack(side="left")
        self.tab_buttons: dict[str, ctk.CTkButton] = {}
        for i, (name, _) in enumerate(SETTINGS_TABS):
            button = ctk.CTkButton(bar, text=name, height=32, width=0, corner_radius=8, fg_color="transparent",
                                   text_color=TEXT, hover_color=FILL_HOVER, font=ctk.CTkFont(size=14),
                                   command=lambda n=name: self.show_tab(n))
            button.pack(side="left", padx=(3 if i == 0 else 0, 3), pady=3)
            self.tab_buttons[name] = button
        # поиск по настройкам: справа от вкладок, совпадения — списком под полем
        self.search = ctk.CTkEntry(row, placeholder_text="Найти настройку…  Ctrl+F", width=270, height=34,
                                   corner_radius=10)
        self.search.pack(side="right")
        self.search_index: list[dict] = []  # что можно найти: название, где лежит, вкладка, карточка, строка
        self._found: list[dict] = []  # совпадения, которые сейчас в списке
        self._found_at = 0  # выбранное стрелками
        self.results = _Dropdown(self)
        self.results_list = SearchResults(self.results, self._search_go, width=1, height=1)
        self.results_list.pack(fill="both", expand=True, padx=4, pady=4)
        self.search.bind("<KeyRelease>", self._search_typed)
        self.search.bind("<FocusIn>", lambda _e: self._search_typed())
        self.search.bind("<FocusOut>", lambda _e: self.after(200, self._search_close_unless_focused))
        self.search.bind("<Return>", lambda _e: self._search_go(self._found_at))
        self.search.bind("<Escape>", lambda _e: self._search_clear())
        self.search.bind("<Down>", lambda _e: self._search_move(1))
        self.search.bind("<Up>", lambda _e: self._search_move(-1))
        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True)
        self.tabs = {name: ScrollFrame(body, fg_color="transparent") for name, _ in SETTINGS_TABS}
        tab_of = {section: name for name, sections in SETTINGS_TABS for section in sections}
        self.field_tab: dict[tuple[str, str], str] = {}
        self.watch_info: dict[str, SelectableText] = {}  # подписи у «Проверить сейчас»

        for section_title, items in SETTINGS:
            tab = tab_of[section_title]
            card = Card(self.tabs[tab])
            card.pack(fill="x", pady=(0, 12), padx=(0, 6))
            TextLabel(card, section_title, size=15, weight="bold").pack(anchor="w", padx=16, pady=(12, 4))
            self._index(section_title, tab, card)  # сам раздел: переход к карточке целиком
            if section_title == "Фильтры hh":
                SelectableText(card, "Пусто — фильтр не задан, на hh это «выбрано всё». Проще всего настроить "
                                     "фильтры на hh.ru, скопировать адрес страницы и нажать «Заполнить из ссылки».",
                               color=MUTED, size=12, width_px=760).pack(fill="x", padx=16)
                row = PlainFrame(card)
                row.pack(fill="x", padx=16, pady=(8, 8))
                _secondary_button(row, "Заполнить из ссылки hh…", self.import_hh_filters, width=220,
                                  height=32).pack(side="left")
                _secondary_button(row, "Сбросить фильтры hh", self.reset_hh_filters, width=190,
                                  height=32).pack(side="left", padx=8)
                self._index("Заполнить фильтры из ссылки hh", tab, card, row, section_title, "сбросить фильтры")
            for section, key, label, kind, hint in items:
                field_row = self._add_field(card, section, key, label, kind, hint)
                self.field_tab[(section, key)] = tab
                self._index(label, tab, card, field_row, section_title, f"{hint} {section}.{key} {key}")
            if section_title == "Несколько резюме":
                row = PlainFrame(card)
                row.pack(fill="x", padx=16, pady=(8, 0))
                self.resumes_btn = _secondary_button(row, "Подставить мои резюме с hh", self.fill_resumes, width=240,
                                                     height=32)
                self.resumes_btn.pack(side="left")
                self.resumes_info = SelectableText(row, self._resumes_known(), color=MUTED, size=12, width_px=480)
                self.resumes_info.pack(side="left", fill="x", expand=True, padx=12)
                self._index("Подставить мои резюме с hh", tab, card, row, section_title,
                            "несколько резюме список мои резюме правила")
            if section_title == "ИИ-ответы в чатах":
                row = PlainFrame(card)
                row.pack(fill="x", padx=16, pady=(8, 0))
                self.ai_test_btn = _secondary_button(row, "Проверить подключение к ИИ", self.test_ai, width=240, height=32)
                self.ai_test_btn.pack(side="left")
                SelectableText(row, "Где взять ключ: OpenRouter — openrouter.ai → Keys; DeepSeek — "
                                    "platform.deepseek.com → API keys; Ollama — ключ не нужен", color=MUTED, size=12,
                               width_px=480).pack(side="left", fill="x", expand=True, padx=12)
                self._index("Проверить подключение к ИИ", tab, card, row, section_title,
                            "ключ api openrouter deepseek ollama нейросеть")
            if section_title == "ИИ-фильтр вакансий":
                row = PlainFrame(card)
                row.pack(fill="x", padx=16, pady=(8, 0))
                self.filter_test_btn = _secondary_button(row, "Проверить фильтр на примере вакансии",
                                                         self.test_vacancy_filter, width=300, height=32)
                self.filter_test_btn.pack(side="left")
                SelectableText(row, "Отправит нейросети тестовую вакансию и покажет, что она решила",
                               color=MUTED, size=12, width_px=420).pack(side="left", fill="x", expand=True, padx=12)
                self._index("Проверить ИИ-фильтр на примере вакансии", tab, card, row, section_title)
            if section_title == "Поднятие резюме":
                row = PlainFrame(card)
                row.pack(fill="x", padx=16, pady=(8, 0))
                _secondary_button(row, "Поднять сейчас", lambda: self.app.start_raise(manual=True), width=170,
                                  height=32).pack(side="left")
                self.raise_info = SelectableText(row, "", color=MUTED, size=12, width_px=520)
                self.raise_info.pack(side="left", fill="x", expand=True, padx=12)
                self._index("Поднять резюме сейчас", tab, card, row, section_title)
            if section_title in ("Фоновая проверка", "Компании мечты"):
                row = PlainFrame(card)
                row.pack(fill="x", padx=16, pady=(8, 0))
                task = "invitations" if section_title == "Фоновая проверка" else "dream"
                _secondary_button(row, "Проверить сейчас", lambda t=task: self.app.check_now(t), width=170,
                                  height=32).pack(side="left")
                info = SelectableText(row, "", color=MUTED, size=12, width_px=520)
                info.pack(side="left", fill="x", expand=True, padx=12)
                self.watch_info[task] = info
                self._index(f"{section_title}: проверить сейчас", tab, card, row, section_title)
            if section_title == "Уведомления по итогам":
                row = PlainFrame(card)
                row.pack(fill="x", padx=16, pady=(8, 0))
                self.notify_btn = _secondary_button(row, "Отправить тестовое уведомление", self.test_notify,
                                                    width=260, height=32)
                self.notify_btn.pack(side="left")
                self.chat_btn = _secondary_button(row, "Узнать chat id", self.find_chat_id, width=200, height=32)
                self.chat_btn.pack(side="left", padx=(10, 0))
                self._index("Отправить тестовое уведомление", tab, card, row, section_title, "проверка telegram")
                self._index("Узнать chat id", tab, card, row, section_title, "telegram бот чат телеграм")
            PlainFrame(card, height=8).pack()

        danger = Card(self.tabs["Прочее"])
        danger.pack(fill="x", pady=(0, 12), padx=(0, 6))
        TextLabel(danger, "Данные приложения", size=15, weight="bold").pack(anchor="w", padx=16, pady=(12, 4))
        self._index("Данные приложения", "Прочее", danger, extra="папка данных")
        SelectableText(danger, f"Папка: {app.root_dir}", color=MUTED, width_px=760).pack(fill="x", padx=16)
        row = PlainFrame(danger)
        row.pack(fill="x", padx=16, pady=(8, 14))
        _secondary_button(row, "Открыть папку", lambda: open_path(app.root_dir), width=150, height=32).pack(side="left")
        ctk.CTkButton(row, text="Выйти из аккаунта hh (сбросить вход)", height=32, fg_color="transparent",
                      border_width=1, border_color=RED, text_color=RED, hover_color=ACCENT_SOFT,
                      command=app.reset_login).pack(side="left", padx=10)
        self._index("Открыть папку программы", "Прочее", danger, row, "Данные приложения",
                    "данные конфиг config.toml логи профиль браузера")
        self._index("Выйти из аккаунта hh (сбросить вход)", "Прочее", danger, row, "Данные приложения",
                    "логин войти заново другой аккаунт")
        row = PlainFrame(danger)
        row.pack(fill="x", padx=16, pady=(0, 14))
        self.check_updates_switch = ctk.CTkSwitch(row, text="Проверять обновления на GitHub",
                                                  command=lambda: app.save_prefs(
                                                      check_updates=bool(self.check_updates_switch.get())))
        if app.prefs.get("check_updates", True):
            self.check_updates_switch.select()
        self.check_updates_switch.pack(side="left")
        _secondary_button(row, "Проверить сейчас", lambda: app.check_updates(manual=True), width=160,
                          height=32).pack(side="left", padx=12)
        SelectableText(row, "Новая версия скачивается и ставится по кнопке в меню слева, настройки остаются",
                       color=MUTED, size=12, width_px=420).pack(side="left", fill="x", expand=True)
        self._index("Проверять обновления на GitHub", "Прочее", danger, row, "Данные приложения",
                    "новая версия обновить")
        row = PlainFrame(danger)
        row.pack(fill="x", padx=16, pady=(0, 14))
        self.mini_switch = ctk.CTkSwitch(row, text="Сворачивать в мини-окно в углу экрана, если идёт работа",
                                         command=lambda: app.save_prefs(mini_on_minimize=bool(self.mini_switch.get())))
        if app.prefs.get("mini_on_minimize", True):
            self.mini_switch.select()
        self.mini_switch.pack(side="left")
        self._index("Сворачивать в мини-окно в углу экрана", "Прочее", danger, row, "Данные приложения",
                    "мини окно уголок свернуть ctrl+m")
        if tray_icon.available():
            row = PlainFrame(danger)
            row.pack(fill="x", padx=16, pady=(0, 14))
            self.tray_switch = ctk.CTkSwitch(row, text=f"Сворачивать в трей (значок {tray_icon.PLACE})",
                                             command=self._tray_switched)
            if app.prefs.get("tray", True):
                self.tray_switch.select()
            self.tray_switch.pack(side="left")
            SelectableText(row, f"Свёрнутое окно уходит {tray_icon.PLACE}, а не на панель задач; расписание "
                                "и отклики идут как обычно. Пока идёт работа, сначала — мини-окно, если оно "
                                "включено выше",
                           color=MUTED, size=12, width_px=420).pack(side="left", fill="x", expand=True, padx=12)
            self._index("Сворачивать в трей", "Прочее", danger, row, "Данные приложения",
                        "значок часы панель задач область уведомлений строка меню")
        self.current_tab = ""
        saved = app.prefs.get("settings_tab")
        self.show_tab(saved if saved in self.tabs else SETTINGS_TABS[0][0])

        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(fill="x", pady=(10, 0))
        _primary_button(footer, "Сохранить", self.save, width=150).pack(side="left")
        _secondary_button(footer, "Отменить изменения", lambda: self.load(force=True), width=180).pack(
            side="left", padx=10)
        _secondary_button(footer, "Открыть config.toml", lambda: open_path(app.config_path), width=180).pack(side="right")

    def _tray_switched(self) -> None:
        on = bool(self.tray_switch.get())
        self.app.save_prefs(tray=on)
        self.app.set_tray(on)

    def show_tab(self, name: str) -> None:
        """Вкладка настроек: на экране только она — остальные не рисуются вовсе."""
        if name == self.current_tab:
            return
        # снимок прежней вкладки поверх, новая дорисовывается под ним целиком и плавно проступает
        with crossfade(self.winfo_toplevel(), TAB_FADE), frozen(self, flush=True):
            if self.current_tab:
                self.tabs[self.current_tab].pack_forget()
            theme_switch.ensure(self.tabs[name])  # тему сменили, а фон ещё не докрасил эту вкладку
            self.tabs[name].pack(fill="both", expand=True)
            for tab, button in self.tab_buttons.items():
                button.configure(fg_color=SEG_THUMB if tab == name else "transparent",
                                 hover_color=SEG_THUMB if tab == name else FILL_HOVER)
        self.current_tab = name
        self.app.save_prefs(settings_tab=name)

    # ---------- поиск по настройкам ----------

    def _index(self, title: str, tab: str, card, row=None, section: str = "", extra: str = "") -> None:
        """Запомнить, что можно найти: title — что показать в списке, row — строка, к которой ехать
        (None — к карточке раздела), section — раздел, в котором она лежит."""
        self.search_index.append({
            "title": title, "tab": tab, "card": card, "row": row, "section": section,
            "title_norm": _norm(title), "hay": _norm(" ".join((title, section, tab, extra))),
        })

    def find(self, query: str) -> list[dict]:
        """Совпадения с запросом, лучшие сверху: все слова запроса (без окончаний) — в названии, разделе или
        подсказке; совпало в названии — выше, название начинается с запроса — ещё выше."""
        stems = [_stem(word) for word in _norm(query).split()]
        if not stems:
            return []
        found = []
        for order, entry in enumerate(self.search_index):
            if not all(stem in entry["hay"] for stem in stems):
                continue
            score = sum(3 if stem in entry["title_norm"] else 1 for stem in stems)
            score += 4 if entry["title_norm"].startswith(_norm(query).strip()) else 0
            score += 1 if entry["row"] is None else 0  # раздел целиком — чуть выше своих строк
            found.append((-score, order, entry))
        return [entry for _score, _order, entry in sorted(found, key=lambda item: item[:2])][:SEARCH_RESULTS]

    def focus_search(self) -> None:
        self.search.focus_set()
        self.search.select_range(0, "end")

    def _search_typed(self, event=None) -> None:
        if event is not None and event.keysym in ("Up", "Down", "Return", "Escape"):
            return
        query = self.search.get().strip()
        if not query:
            self._search_close()
            return
        self._found = self.find(query)
        self._found_at = 0
        if self._found:
            self.results_list.set_results(
                [(i, entry["title"], f"{entry['tab']} › {entry['section']}" if entry["section"] else entry["tab"])
                 for i, entry in enumerate(self._found)])
            self.results_list.select(0)
        else:
            self.results_list.set_results([(None, "Ничего не нашлось — попробуйте другое слово", "")])
        self.results_list.configure(height=max(1, len(self._found)))
        scale = self._get_widget_scaling()
        # tkinter.Frame.place: ширину customtkinter задавать в place не даёт, обычной рамке — можно
        tkinter.Frame.place(self.results, in_=self.search, relx=1.0, rely=1.0, y=round(6 * scale), anchor="ne",
                            width=round(SEARCH_WIDTH * scale))
        self.results.lift()

    def _search_move(self, step: int) -> str:
        if self._found:
            self._found_at = (self._found_at + step) % len(self._found)
            self.results_list.select(self._found_at)
        return "break"

    def _search_close(self) -> None:
        self.results.place_forget()
        self._found = []

    def _search_close_unless_focused(self) -> None:
        try:
            if self.focus_get() is not self.search._entry:
                self._search_close()
        except (KeyError, tkinter.TclError):  # фокус ушёл в другое окно (диалог, браузер)
            self._search_close()

    def _search_clear(self) -> None:
        self.search.delete(0, "end")
        self._search_close()

    def _search_go(self, index) -> None:
        """Перейти к найденному: вкладка (с плавной сменой), прокрутка до строки, недолгая подсветка."""
        if index is None or not 0 <= index < len(self._found):
            return
        entry = self._found[index]
        self._search_close()
        self.focus_set()  # курсор — из поля поиска, иначе подсветку перебьёт ввод
        self.show_tab(entry["tab"])
        target = entry["row"] if entry["row"] is not None else entry["card"]
        self.tabs[entry["tab"]].scroll_to(target)
        _flash(entry["card"], entry["row"])

    def show_field(self, section: str, key: str) -> None:
        """Ошибка в поле — открыть вкладку, где оно лежит."""
        tab = self.field_tab.get((section, key)) or next(
            (t for (s, _k), t in self.field_tab.items() if s == section), None)
        if tab:
            self.show_tab(tab)

    def _add_field(self, card, section, key, label, kind, hint) -> None:
        row = PlainFrame(card)
        row.pack(fill="x", padx=16, pady=4)
        if kind == "bool":
            widget = ctk.CTkSwitch(row, text=label)
            widget.pack(anchor="w")
        else:
            TextLabel(row, label).pack(anchor="w", pady=(0, 3))
            if kind == "text":
                widget = ctk.CTkTextbox(row, height=70, border_width=1, border_color=BORDER)
                widget.pack(fill="x")
            elif kind == "multi":  # «чипы» на одном холсте вместо десятка флажков
                widget = ChipGroup(row, MULTI[(section, key)])
                widget.pack(fill="x", pady=(2, 0))
            elif kind == "picker":
                groups, names = PICKERS[(section, key)]
                widget = PickerField(row, label, groups, names)
                widget.pack(fill="x", pady=(2, 0))
            elif kind == "choice":
                widget = ctk.CTkOptionMenu(row, values=list(CHOICES[(section, key)]), width=300)
                widget.pack(anchor="w")
            elif kind in ("int", "float"):
                widget = ctk.CTkEntry(row, width=120)
                widget.pack(anchor="w")
            elif kind == "secret":
                widget = ctk.CTkEntry(row, show="•")
                widget.pack(fill="x")
            else:
                widget = ctk.CTkEntry(row)
                widget.pack(fill="x")
        if hint:  # подсказку можно выделить и скопировать
            SelectableText(row, hint, color=MUTED, size=12, width_px=760).pack(fill="x", pady=(3, 0))
        self.widgets[(section, key)] = (kind, widget)
        return row

    def load(self, force: bool = False) -> None:
        """Значения из настроек — в форму. Если настройки с прошлого раза не менялись, форма не трогается
        (переход на страницу быстрее, а несохранённые правки остаются до «Отменить изменения»)."""
        cfg = self.app.cfg
        values = config_values(cfg)
        if not force and values == self._loaded:
            return
        self._loaded = values
        for (section, key), (kind, widget) in self.widgets.items():
            self._set_value(section, key, getattr(getattr(cfg, section) if section else cfg, key))

    def _set_value(self, section: str, key: str, value) -> None:
        kind, widget = self.widgets[(section, key)]
        if kind == "picker":
            widget.set(value)
            return
        # то же значение — не трогаем: переключатель и «чипы» перерисовывались бы зря
        if kind == "bool":
            if bool(widget.get()) != bool(value):
                widget.select() if value else widget.deselect()
        elif kind == "text":
            if widget.get("1.0", "end-1c") != value:
                widget.delete("1.0", "end")
                widget.insert("1.0", value)
        elif kind == "multi":
            widget.set(value)
        elif kind == "choice":
            options = CHOICES[(section, key)]
            if value not in options.values():  # например, регион, которого нет в списке
                options[f"{value}"] = value
                widget.configure(values=list(options))
            label = next((k for k, v in options.items() if v == value), next(iter(options)))
            if widget.get() != label:
                widget.set(label)
        else:
            text = ", ".join(value) if kind == "list" else str(value)
            if widget.get() != text:
                widget.delete(0, "end")
                widget.insert(0, text)

    def save(self) -> None:
        cfg = self.collect()
        if cfg is None:
            return
        save_config(cfg, self.app.config_path)
        self.app.reload_config()
        self.app.toast("Настройки сохранены")

    def collect(self) -> Config | None:
        """Значения формы → Config с проверкой. None — ошибка уже показана пользователю."""
        cfg = self.app.read_config_file(check_search_url=False)
        try:
            for (section, key), (kind, widget) in self.widgets.items():
                target = getattr(cfg, section) if section else cfg
                if kind == "bool":
                    value = bool(widget.get())
                elif kind == "text":
                    value = widget.get("1.0", "end").strip()
                elif kind == "multi":
                    value = widget.get()
                elif kind == "picker":
                    value = widget.get()
                elif kind == "choice":
                    value = CHOICES[(section, key)][widget.get()]
                elif kind == "list":
                    value = [w.strip() for w in widget.get().split(",") if w.strip()]
                elif kind in ("str", "secret"):
                    value = widget.get().strip()
                else:  # int / float
                    raw = widget.get().strip().replace(",", ".")
                    value = int(raw) if kind == "int" else float(raw)
                    if value < 0:
                        raise ValueError
                setattr(target, key, value)
            validate_config(cfg)
            if cfg.search.mode == "query":
                validate_search_source(cfg)
        except ValueError:
            self.show_field(section, key)
            messagebox.showerror(APP_NAME, f"Неверное число в поле «{self._label(section, key)}»")
            return None
        except ConfigError as e:
            bad = re.match(r"\[(\w+)\]", str(e))
            if bad:
                self.show_field(bad[1], "")
            messagebox.showerror(APP_NAME, f"Не сохранено: {e}")
            return None
        return cfg

    def test_ai(self) -> None:
        """Короткий запрос к нейросети с текущими (даже несохранёнными) настройками — в фоне."""
        cfg = self.collect()
        if cfg is None:
            return
        self.ai_test_btn.configure(state="disabled", text="Проверяю…")

        def work():
            try:
                client = AiClient(cfg.ai)
                answer = client.ping()
                result = (True, f"Нейросеть отвечает ✓\n\n{client.describe()}\nОтвет: «{answer[:100]}»")
            except AiError as e:
                result = (False, f"Не получилось: {e}")
            self.app.events.put(("ai_test", *result))  # окно трогаем только из главного потока (_poll)

        threading.Thread(target=work, daemon=True).start()

    def import_hh_filters(self) -> None:
        """Фильтры из ссылки hh: настроили на сайте, скопировали адрес — все поля заполнились."""
        url = messagebox.askstring("Фильтры из ссылки hh", "Настройте фильтры на hh.ru, скопируйте адрес страницы "
                                   "из браузера и вставьте сюда — поля заполнятся сами.",
                                   placeholder="https://hh.ru/search/vacancy?…", ok="Заполнить")
        if not url:
            return
        if "hh.ru/search/vacancy" not in url:
            messagebox.showerror(APP_NAME, "Это не ссылка поиска вакансий hh\n\nНужна ссылка вида "
                                           "https://hh.ru/search/vacancy?… — со страницы, где выбраны фильтры.")
            return
        found = hhf.from_url(url)
        for name in hhf.MANAGED:
            self._set_value("hh_filters", name, getattr(found, name))
        note = ""
        if "resume=" in url:  # ссылка «подходящие к резюме» — её же без фильтров ставим ссылкой поиска
            self._set_value("", "search_url", hhf.strip(url))
            note = " Ссылка поиска тоже обновлена (без фильтров — они теперь в полях ниже)."
        messagebox.showinfo(APP_NAME, f"Заполнено фильтров: {hhf.count(found)}\n\nПроверьте поля и нажмите "
                                      f"«Сохранить».{note}", kind="success")

    def reset_hh_filters(self) -> None:
        empty = hhf.HhFilters()
        for name in hhf.MANAGED:
            self._set_value("hh_filters", name, getattr(empty, name))
        self.app.toast("Фильтры hh сброшены — нажмите «Сохранить»")

    def test_notify(self) -> None:
        """Тестовое уведомление с текущими (даже несохранёнными) настройками — в фоне."""
        cfg = self.collect()
        if cfg is None:
            return
        if not (cfg.notify.desktop or cfg.notify.telegram):
            messagebox.showinfo(APP_NAME, "Сначала включите уведомление на компьютере или в Telegram.")
            return
        from ..core import notify

        threading.Thread(target=lambda: notify.send(cfg.notify, f"{APP_NAME} — проверка",
                                                    "Так будут выглядеть итоги запуска."), daemon=True).start()
        self.app.toast("Тестовое уведомление отправлено")

    def find_chat_id(self) -> None:
        """chat id без ручного getUpdates: кнопка открывает чат с ботом по ссылке с одноразовым кодом, вы жмёте
        «Запустить» (или отправляете код сами) — программа берёт чат только из сообщения с этим кодом. Последнее
        сообщение боту брать нельзя: боту может написать кто угодно, и chat id оказался бы чужим."""
        cfg = self.collect()
        if cfg is None:
            return
        from ..core import notify

        token = notify.bot_token(cfg.notify.telegram_token)
        if not token:
            messagebox.showinfo(APP_NAME, "Сначала впишите токен бота — его даёт @BotFather в Telegram (/newbot).")
            return
        code = notify.chat_code()
        self.chat_btn.configure(state="disabled", text=f"Жду код {code}…")

        def work():
            try:
                found = notify.find_chat(token, code, wait=FIND_CHAT_WAIT,
                                         waiting=lambda bot: self.app.events.put(("chat_wait", bot, code)))
                if found.get("id"):  # заодно проверить, что бот может писать в этот чат
                    notify.telegram_send(token, "sendMessage", {
                        "chat_id": found["id"],
                        "text": f"✓ {APP_NAME}: chat id {found['id']} найден. Сюда будут приходить уведомления "
                                "и капча — нажмите «Сохранить» в настройках."}, attempts=3)
                result = (True, found)
            except notify.TelegramError as e:
                result = (False, str(e))
            self.app.events.put(("chat_found", *result))  # окно трогаем только из главного потока (_poll)

        threading.Thread(target=work, daemon=True).start()

    def _chat_waiting(self, bot: str, code: str) -> None:
        if bot:
            from ..core import notify

            webbrowser.open(notify.chat_link(bot, code))
        who = f"боту @{bot}" if bot else "своему боту"
        self.app.toast(f"В Telegram нажмите «Запустить» — или отправьте {who} код {code}")

    def _chat_found(self, ok: bool, found) -> None:
        self.chat_btn.configure(state="normal", text="Узнать chat id")
        if not ok:
            messagebox.showerror(APP_NAME, f"Не получилось узнать chat id\n\n{found}")
            return
        if not found.get("id"):
            bot = f" @{found['bot']}" if found.get("bot") else ""
            messagebox.showinfo(APP_NAME, f"Код от вас боту{bot} не пришёл. Нажмите «Узнать chat id» ещё раз: "
                                          "откроется Telegram — нажмите там «Запустить» или отправьте боту код, "
                                          "который покажет кнопка.")
            return
        self._set_value("notify", "telegram_chat_id", found["id"])
        who = f" ({found['title']})" if found.get("title") else ""
        messagebox.showinfo(APP_NAME, f"chat id {found['id']}{who} вписан. Бот прислал вам проверочное "
                                      "сообщение. Нажмите «Сохранить».", kind="success")

    def _ai_tested(self, ok: bool, text: str) -> None:
        self.ai_test_btn.configure(state="normal", text="Проверить подключение к ИИ")
        if ok:
            messagebox.showinfo(APP_NAME, text.replace(" ✓", ""), kind="success")
        else:
            messagebox.showerror(APP_NAME, text.replace("Не получилось: ", "Нейросеть не отвечает\n\n", 1))

    def test_vacancy_filter(self) -> None:
        """ИИ-фильтр на тестовой вакансии с текущими (даже несохранёнными) настройками — в фоне."""
        cfg = self.collect()
        if cfg is None:
            return
        self.filter_test_btn.configure(state="disabled", text="Проверяю…")

        def work():
            from ..ai.playground import SAMPLE_VACANCY

            title, company, description = SAMPLE_VACANCY
            try:
                client = AiClient(cfg.ai)
                verdict = client.evaluate_vacancy(cfg.ai_filter.criteria, title, company, description,
                                                  cfg.ai_filter.max_snippet_chars)
                head = ("Подходит — откликнулись бы" if verdict.interesting
                        else "Не подходит — вакансию пропустили бы")
                text = f"{head}\n\nТестовая вакансия: «{title}» — {company}"
                if verdict.reason:
                    text += f"\nПричина: {verdict.reason}"
                result = (True, text)
            except AiError as e:
                result = (False, f"Не получилось: {e}")
            self.app.events.put(("ai_filter_test", *result))  # окно трогаем только из главного потока (_poll)

        threading.Thread(target=work, daemon=True).start()

    def _vacancy_filter_tested(self, ok: bool, text: str) -> None:
        self.filter_test_btn.configure(state="normal", text="Проверить фильтр на примере вакансии")
        if ok:
            messagebox.showinfo(APP_NAME, text, kind="info")
        else:
            messagebox.showerror(APP_NAME, text.replace("Не получилось: ", "Нейросеть не ответила\n\n", 1))

    # ---------- несколько резюме ----------

    def _resumes_known(self) -> str:
        known = multi_resumes.saved_list(self.app.root_dir)
        if not known:
            return "Впишет по строке на каждое ваше резюме — останется дописать слова. Откроется браузер"
        return f"Ваши резюме на hh ({len(known)}): " + "; ".join(f"«{multi_resumes.short(r.title, 45)}»" for r in known)

    def fill_resumes(self) -> None:
        """«Подставить мои резюме с hh»: прочитать «Мои резюме» (браузер) и вписать в правила по строке на каждое
        резюме, которого там ещё нет. Идёт другая работа — по списку с прошлого раза."""
        if self.app.worker and self.app.worker.is_alive():
            known = multi_resumes.saved_list(self.app.root_dir)
            if known:
                self._insert_resumes(known, "по списку с прошлого запуска — сейчас браузер занят")
            else:
                messagebox.showinfo(APP_NAME, "Сейчас идёт работа\n\nНажмите «Подставить мои резюме с hh», когда "
                                              "она закончится: программа откроет «Мои резюме» на hh.")
            return
        cfg = self.app._config_for_run(need_search_url=False)
        if cfg is None:
            return
        self.waiting_resumes = True
        self.resumes_btn.configure(state="disabled")
        self.resumes_info.set("Читаю «Мои резюме» на hh — откроется браузер, ход видно в «Журналах»…", ACCENT)
        self.app._start("resumes", "Список резюме", "resume",
                        lambda log_path: list_my_resumes(cfg, self.app.root_dir, log_path))

    def on_resumes_listed(self, code: int) -> None:
        if not getattr(self, "waiting_resumes", False):
            return
        self.waiting_resumes = False
        self.resumes_btn.configure(state="normal")
        known = multi_resumes.saved_list(self.app.root_dir)
        if code == EXIT_OK and known:
            self._insert_resumes(known)
        else:
            self.resumes_info.set("Список резюме не загрузился — подробности в «Журналах»", RED)

    def _insert_resumes(self, known: list, note: str = "") -> None:
        """Дописать в правила строки «название резюме: » для резюме, которых там ещё нет (одинаковые названия —
        ссылкой). Слова после двоеточия вписываете вы."""
        _kind, box = self.widgets[("resumes", "rules")]
        current = box.get("1.0", "end-1c")
        have = multi_resumes.mentioned(current, known)
        titles = [r.title for r in known]
        fresh = [(f"https://hh.ru/resume/{r.id}" if titles.count(r.title) > 1 else r.title) + ": "
                 for r in known if r.id not in have]
        if fresh:
            text = current.rstrip("\n") + ("\n" if current.strip() else "") + "\n".join(fresh)
            box.delete("1.0", "end")
            box.insert("1.0", text)
        if fresh:
            what = ("вписал строку" if len(fresh) == 1 else f"вписал строк: {len(fresh)}") + \
                " — допишите после двоеточия слова из названий вакансий и нажмите «Сохранить»"
        else:
            what = "все уже есть в правилах"
        self.resumes_info.set(f"Ваши резюме на hh ({len(known)})" + (f", {note}" if note else "") + f": {what}",
                              ACCENT if fresh else MUTED)

    def show_raise_info(self, text: str) -> None:
        """«Последний раз поднято … Следующее — …» у кнопки «Поднять сейчас»."""
        info = getattr(self, "raise_info", None)
        if info is not None and info._text != text:
            info.set(text)

    def show_watch_info(self, task: str, text: str) -> None:
        """«Последняя проверка … Следующая — …» у «Проверить сейчас» (чаты, компании мечты)."""
        info = self.watch_info.get(task)
        if info is not None and info._text != text:
            info.set(text)

    @staticmethod
    def _label(section: str, key: str) -> str:
        for _, items in SETTINGS:
            for s, k, label, _, _ in items:
                if (s, k) == (section, key):
                    return label
        return key


class JournalsPage(Page):
    def __init__(self, master, app: "App"):
        super().__init__(master, "Журналы", "Логи прошлых запусков, таблица откликов и снимки страниц при ошибках.")
        self.app = app
        toolbar = ctk.CTkFrame(self, fg_color="transparent")
        toolbar.pack(fill="x", pady=(0, 10))
        _primary_button(toolbar, "Таблица откликов (Excel)", lambda: open_path(app.xlsx_path),
                        width=220, height=34).pack(side="left")
        _secondary_button(toolbar, "Папка логов", lambda: open_path(app.root_dir / "logs"), width=130,
                          height=34).pack(side="left", padx=8)
        _secondary_button(toolbar, "Снимки ошибок", lambda: open_path(app.root_dir / "logs" / "snapshots"),
                          width=140, height=34).pack(side="left")
        _secondary_button(toolbar, "Обновить", self.refresh, width=110, height=34).pack(side="right")
        actions = ctk.CTkFrame(self, fg_color="transparent")
        actions.pack(fill="x", pady=(0, 10))
        _secondary_button(actions, "Копировать", self.copy, width=120, height=30).pack(side="left")
        for text, command in (("Удалить этот лог", self.delete_current), ("Удалить все логи", self.delete_all),
                              ("Удалить снимки", self.delete_snapshots)):
            ctk.CTkButton(actions, text=text, command=command, height=30, corner_radius=10, fg_color="transparent",
                          border_width=1, border_color=RED, text_color=RED, hover_color=ACCENT_SOFT).pack(
                side="left", padx=(8, 0))
        # «логи: 1,8 МБ • снимки: 18 МБ» — справа от кнопок, а если окно узкое — строкой ниже (раньше обрезалось)
        self.actions = actions
        self.usage = TextLabel(self, "", color=MUTED, bg=MAIN_BG)
        self._usage_inline: bool | None = None
        actions.bind("<Configure>", lambda _e: self._fit_usage(), add="+")
        self.current: Path | None = None

        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True)
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)
        # список логов — одно окно на весь список (раньше кнопка на каждый лог, до 600 окон Windows,
        # и все пересоздавались при каждом открытии страницы и после удаления — экран мигал)
        files = Card(body, width=250)
        files.grid(row=0, column=0, sticky="ns", padx=(0, 10))
        files.grid_propagate(False)
        files.grid_rowconfigure(0, weight=1)
        files.grid_columnconfigure(0, weight=1)
        self.files = ItemList(files, self.show, width=1, height=1)
        self.files.grid(row=0, column=0, sticky="nsew", padx=(6, 0), pady=8)
        bar = ctk.CTkScrollbar(files, command=self.files.yview, width=12)
        bar.grid(row=0, column=1, sticky="ns", padx=(0, 4), pady=8)
        self.files.configure(yscrollcommand=bar.set)
        self.view = LogView(body)
        self.view.grid(row=0, column=1, sticky="nsew")

    def refresh(self) -> None:
        logs = sorted((self.app.root_dir / "logs").glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        self._show_usage()
        if not logs:
            self.current = None
            self.files.set_items([])
            self.view.set_lines(["Запусков ещё не было."])
            return
        items = []
        for path in logs[:200]:
            kind = {"chats": "Чаты", "raise": "Подъём", "watch": "Фон", "resume": "Резюме"}.get(
                path.name.split("_")[0], "Отклики")
            when = datetime.fromtimestamp(path.stat().st_mtime).strftime("%d.%m %H:%M")
            items.append((path, f"{kind}   {when}"))
        current = self.current if self.current in logs else logs[0]
        self.files.set_items(items, current)
        self.show(current)

    def show(self, path: Path) -> None:
        self.current = path
        self.files.select(path)
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-5000:]
        except OSError as e:
            lines = [f"Не удалось прочитать {path}: {e}"]
        self.view.set_lines(lines)

    # ---------- копирование и удаление ----------

    def copy(self) -> None:
        self.view.copy_selection()
        self.app.toast("Скопировано в буфер обмена")

    def _busy_log(self) -> Path | None:
        """Лог, в который сейчас пишет идущий запуск: его не удаляем."""
        worker = self.app.worker
        return self.app.last_log_path if worker and worker.is_alive() else None

    def _show_usage(self) -> None:
        logs = self.app.root_dir / "logs"
        size = lambda paths: sum(f.stat().st_size for f in paths if f.is_file()) / 1024 / 1024  # noqa: E731
        self.usage.configure(text=f"логи: {size(logs.glob('*.log')):.1f} МБ   •   снимки: "
                                  f"{size((logs / 'snapshots').glob('*')):.1f} МБ")
        self._fit_usage()

    def _fit_usage(self) -> None:
        width = self.actions.winfo_width()
        if width <= 1:  # ещё не показана
            return
        buttons = [w for w in self.actions.pack_slaves() if w is not self.usage]
        gaps = round((8 * len(buttons) + 16) * self._get_widget_scaling())
        inline = width >= sum(w.winfo_reqwidth() for w in buttons) + self.usage.winfo_reqwidth() + gaps
        if inline == self._usage_inline:
            return
        self._usage_inline = inline
        if inline:
            self.usage.pack(in_=self.actions, side="right", pady=0)
        else:
            self.usage.pack(in_=self, after=self.actions, anchor="w", pady=(0, 10))

    def delete_current(self) -> None:
        path = self.current
        if path is None or not path.exists():
            return
        if path == self._busy_log():
            messagebox.showinfo(APP_NAME, "В этот лог сейчас пишет идущий запуск\n\nУдалить его можно, когда "
                                          "запуск закончится.")
            return
        if messagebox.askyesno(APP_NAME, f"Удалить лог {path.name}?", yes="Удалить", no="Отмена", danger=True):
            self._unlink([path])

    def delete_all(self) -> None:
        busy = self._busy_log()
        logs = [p for p in (self.app.root_dir / "logs").glob("*.log") if p != busy]
        if not logs:
            messagebox.showinfo(APP_NAME, "Удалять нечего: логов прошлых запусков нет.")
            return
        if messagebox.askyesno(APP_NAME, f"Удалить все логи ({len(logs)} шт.)?\n\nТаблица откликов (Excel) "
                                         "и статистика останутся — они хранятся отдельно.",
                               yes="Удалить все", no="Отмена", danger=True):
            self._unlink(logs)

    def delete_snapshots(self) -> None:
        files = [p for p in (self.app.root_dir / "logs" / "snapshots").glob("*") if p.is_file()]
        if not files:
            messagebox.showinfo(APP_NAME, "Снимков страниц нет — удалять нечего.")
            return
        if messagebox.askyesno(APP_NAME, f"Удалить снимки страниц ({len(files)} файлов)?\n\nОни нужны, только чтобы "
                                         "разобраться в ошибке, если hh поменял вёрстку.",
                               yes="Удалить", no="Отмена", danger=True):
            self._unlink(files)

    def _unlink(self, paths: list[Path]) -> None:
        failed = 0
        for path in paths:
            try:
                path.unlink()
            except OSError:
                failed += 1
        with frozen(self):
            self.refresh()
        self.app.toast(f"Удалено: {len(paths) - failed}" + (f", не удалось: {failed}" if failed else ""))


# ─────────────────────────────── приложение ───────────────────────────────


# ---------- статистика ----------

STAT_COLORS = {
    "applied": GREEN, "letters": ACCENT, "skipped": AMBER, "failed": RED,
    "skip_filters": ("#64748B", "#94A3B8"), "skip_ai": ("#9333EA", "#C084FC"),
    "skip_questions": ("#EA580C", "#FB923C"), "skip_relocation": ("#0D9488", "#2DD4BF"),
    "skip_company": ("#CA8A04", "#FACC15"), "skip_other": ("#78716C", "#A8A29E"),
    "skip_quality": ("#BE123C", "#FB7185"),
    "rejections": ("#DB2777", "#F472B6"), "ai_answers": ("#7C3AED", "#A78BFA"),
    "waiting": ("#0891B2", "#22D3EE"), "runs": ("#475569", "#CBD5E1"), "minutes": ("#2563EB", "#60A5FA"),
}
STAT_PERIODS = {"7 дней": 7, "30 дней": 30, "90 дней": 90, "Год": 365, "Всё время": None}
STAT_STEPS = {"По дням": "day", "По неделям": "week", "По месяцам": "month"}
CHART_KINDS = {"Столбцы": "bar", "Линии": "line", "Итоги": "total"}
DEFAULT_CHARTS = [
    {"title": "Отклики", "metrics": ["applied", "letters"], "kind": "bar"},
    {"title": "Чаты: отказы и ответы ИИ", "metrics": ["rejections", "ai_answers"], "kind": "line"},
    {"title": "Почему вакансии пропущены", "metrics": list(SKIP_KINDS), "kind": "total"},
]


def _num(value: float) -> str:
    return f"{value:.0f}" if abs(value - round(value)) < 0.05 else f"{value:.1f}".replace(".", ",")


class Segments(ctk.CTkFrame):
    """Выбор одного из нескольких вариантов: серая дорожка, выбранный вариант — светлая «таблетка» на ней.
    fill — варианты делят ширину поровну (переключатель темы в узком меню слева).
    (У CTkSegmentedButton в светлой теме невыбранное серое на сером.)"""

    def __init__(self, master, values, command=None, height: int = 30, size: int = 13, fill: bool = False,
                 track=FILL):
        super().__init__(master, fg_color=track, corner_radius=9)
        self.command = command
        self.value = ""
        self.buttons: dict[str, ctk.CTkButton] = {}
        for i, value in enumerate(values):
            button = ctk.CTkButton(self, text=value, width=0, height=height, corner_radius=7, fg_color="transparent",
                                   text_color=TEXT, hover_color=FILL_HOVER, font=ctk.CTkFont(size=size),
                                   command=lambda v=value: self._clicked(v))
            button.pack(side="left", padx=(3 if i == 0 else 0, 3), pady=3, expand=fill, fill="x" if fill else None)
            self.buttons[value] = button

    def get(self) -> str:
        return self.value

    def set(self, value: str) -> None:
        if value == self.value or value not in self.buttons:
            return
        self.value = value
        for name, button in self.buttons.items():
            button.configure(fg_color=SEG_THUMB if name == value else "transparent",
                             hover_color=SEG_THUMB if name == value else FILL_HOVER)

    def _clicked(self, value: str) -> None:
        if value != self.value:
            self.set(value)
            if self.command:
                self.command(value)


class ChartCard(Card):
    """Один график на вкладке «Статистика»: показатели, вид и название настраиваются («Настроить»),
    наведение на столбец показывает числа за этот период."""

    def __init__(self, master, page: "StatsPage", config: dict):
        super().__init__(master)
        self.page = page
        kind = config.get("kind") if config.get("kind") in CHART_KINDS.values() else "bar"
        metrics = [m for m in config.get("metrics", []) if m in METRICS]
        self.config = {"title": str(config.get("title", "")), "metrics": metrics, "kind": kind}
        self.rows: list[tuple[str, dict]] = []

        head = PlainFrame(self)
        head.pack(fill="x", padx=16, pady=(12, 0))
        self.title = TextLabel(head, "", size=15, weight="bold")
        self.title.pack(side="left")
        self.readout = TextLabel(head, "", color=MUTED, size=12)
        self.readout.pack(side="left", padx=12)
        ctk.CTkButton(head, text="Убрать", width=70, height=26, fg_color="transparent", text_color=MUTED,
                      hover_color=ACCENT_SOFT, command=lambda: page.remove_chart(self)).pack(side="right")
        self.edit_btn = ctk.CTkButton(head, text="Настроить", width=96, height=26, fg_color="transparent",
                                      text_color=ACCENT, hover_color=ACCENT_SOFT, command=self.toggle_editor)
        self.edit_btn.pack(side="right", padx=(0, 4))

        # настройки графика — спрятаны, пока не нажали «Настроить»
        self.editor = PlainFrame(self)
        row = PlainFrame(self.editor)
        row.pack(fill="x", pady=(10, 6))
        TextLabel(row, "Название", color=MUTED, size=12).pack(side="left")
        self.name = ctk.CTkEntry(row, width=260, height=30, placeholder_text="по показателям")
        if self.config["title"]:
            self.name.insert(0, self.config["title"])
        self.name.pack(side="left", padx=(8, 16))
        self.name.bind("<KeyRelease>", lambda _e: self._edited())
        TextLabel(row, "Вид", color=MUTED, size=12).pack(side="left")
        self.kind = Segments(row, list(CHART_KINDS), command=lambda _v: self._edited(), height=28, size=12)
        self.kind.set(next(label for label, value in CHART_KINDS.items() if value == kind))
        self.kind.pack(side="left", padx=8)
        TextLabel(self.editor, "Показатели", color=MUTED, size=12).pack(anchor="w")
        self.metrics = ChipGroup(self.editor, METRICS, selected=set(metrics), on_change=self._edited)
        self.metrics.pack(fill="x", pady=(4, 4))

        self.legend = PlainFrame(self)
        self.legend.pack(fill="x", padx=16, pady=(4, 0))
        self.legend_labels: dict[str, TextLabel] = {}
        self.chart = Chart(self, on_hover=self._hover)
        self.chart.pack(fill="x", padx=12, pady=(6, 14))

    def toggle_editor(self) -> None:
        with frozen(self.page):
            if self.editor.winfo_manager():
                self.editor.pack_forget()
                self.edit_btn.configure(text="Настроить")
            else:
                self.editor.pack(fill="x", padx=16, after=self.title.master)
                self.edit_btn.configure(text="Готово")

    def _edited(self) -> None:
        self.config = {"title": self.name.get().strip(), "metrics": self.metrics.get(),
                       "kind": CHART_KINDS[self.kind.get()]}
        self.refresh(self.rows)
        self.page.save_charts()

    def refresh(self, rows: list[tuple[str, dict]]) -> None:
        self.rows = rows
        metrics, kind = self.config["metrics"], self.config["kind"]
        title = self.config["title"] or (" · ".join(METRICS[m] for m in metrics[:2]) + ("…" if len(metrics) > 2 else "")
                                         if metrics else "Новый график")
        if self.title.cget("text") != title:
            self.title.configure(text=title)
        if list(self.legend_labels) != (metrics if kind != "total" else []):
            for label in self.legend_labels.values():
                label.destroy()
            self.legend_labels = {}
            if kind != "total":  # у «итогов» подписи уже на полосах
                for metric in metrics:
                    label = TextLabel(self.legend, "", color=STAT_COLORS[metric], size=12)
                    label.pack(side="left", padx=(0, 14))
                    self.legend_labels[metric] = label
        series = [(METRICS[m], STAT_COLORS[m], [row.get(m, 0) for _, row in rows]) for m in metrics]
        empty = "Выберите показатели — «Настроить»" if not metrics else "Пока нет данных за этот период"
        self.chart.set_data([label for label, _ in rows], series, kind, empty)
        self._hover(None)

    def _hover(self, index) -> None:
        for metric, label in self.legend_labels.items():
            if index is None:
                text = f"●  {METRICS[metric]}"
            else:
                text = f"●  {METRICS[metric]}: {_num(self.rows[index][1].get(metric, 0))}"
            if label.cget("text") != text:
                label.configure(text=text)
        readout = self.rows[index][0] if index is not None and index < len(self.rows) else ""
        if self.readout.cget("text") != readout:
            self.readout.configure(text=readout)


FUNNEL_GROUPS = {"По запросам": "query", "По письму": "letter", "По навыкам": "match", "По резюме": "resume"}


def _pct(part: int, whole: int) -> str:
    return f"{part}  ({part * 100 / whole:.0f}%)" if whole else str(part)


class FunnelCard(Card):
    """Воронка на вкладке «Статистика»: что стало с откликами за период — приглашения и отказы из чатов,
    по запросам, видам письма и совпадению по навыкам. Видно, что работает, а что нет."""

    COLUMNS = ("Откликов", "Приглашений", "Отказов", "Без ответа")

    def __init__(self, master, page: "StatsPage"):
        super().__init__(master)
        self.page = page
        self.period: int | None = 30
        head = PlainFrame(self)
        head.pack(fill="x", padx=16, pady=(12, 0))
        TextLabel(head, "Воронка: что стало с откликами", size=15, weight="bold").pack(side="left")
        self.group = Segments(head, list(FUNNEL_GROUPS), command=lambda _v: self._group_changed(), height=26, size=12)
        saved = page.app.prefs.get("funnel_group")
        self.group.set(saved if saved in FUNNEL_GROUPS else "По запросам")
        self.group.pack(side="right")
        self.summary = TextLabel(self, "", size=13, width=1)
        self.summary.pack(fill="x", padx=16, pady=(8, 6))
        self.table = PlainFrame(self)
        self.table.pack(fill="x", padx=16)
        self.note = TextLabel(self, "Приглашения и отказы — по чатам hh: обновляются, когда программа читает чаты "
                                    "(«Чаты» или фоновая проверка). «Без ответа» — пока ни того, ни другого.",
                              color=MUTED, size=12, width=1)
        self.note.pack(fill="x", padx=16, pady=(8, 12))
        self.bind("<Configure>", lambda _e: self._wrap(), add="+")

    def _wrap(self) -> None:
        scale = self._get_widget_scaling()
        room = (self.winfo_width() - round(32 * scale)) / scale
        if room > 0:
            self.summary.resize(wraplength=room)
            self.note.resize(wraplength=room)

    def _group_changed(self) -> None:
        self.page.app.save_prefs(funnel_group=self.group.get())
        self.refresh(self.period)

    def refresh(self, period: int | None) -> None:
        self.period = period
        data = funnel_rows(self.page.app.root_dir, period)
        total = data["total"][0]
        for child in self.table.winfo_children():
            child.destroy()
        if not total.sent:
            self.summary.set("За этот период откликов нет — воронка появится после откликов.")
            return
        self.summary.set(f"Отправлено {total.sent}  •  приглашений {_pct(total.invited, total.sent)}  •  "
                         f"отказов {_pct(total.rejected, total.sent)}  •  без ответа {_pct(total.silent, total.sent)}")
        rows = data[FUNNEL_GROUPS[self.group.get()]][:8]
        self.table.grid_columnconfigure(0, weight=1)
        for col, title in enumerate(("",) + self.COLUMNS):
            TextLabel(self.table, title, color=MUTED, size=12).grid(row=0, column=col, sticky="w",
                                                                     padx=(0 if col == 0 else 14, 0), pady=(0, 2))
        for i, row in enumerate(rows, 1):
            TextLabel(self.table, row.label, size=12, width=1).grid(row=i, column=0, sticky="ew", pady=1)
            values = (str(row.sent), _pct(row.invited, row.sent), _pct(row.rejected, row.sent), str(row.silent))
            colors = (TEXT, GREEN if row.invited else TEXT, STAT_COLORS["rejections"] if row.rejected else TEXT, MUTED)
            for col, (value, color) in enumerate(zip(values, colors), 1):
                TextLabel(self.table, value, color=color, size=12).grid(row=i, column=col, sticky="w", padx=(14, 0))


class SkillsCard(Card):
    """Советы к резюме: какие ключевые навыки чаще всего просят в вашей выдаче и есть ли они в резюме."""

    TOP = 12

    def __init__(self, master, page: "StatsPage"):
        super().__init__(master)
        self.page = page
        TextLabel(self, "Навыки, которые просят в вашей выдаче", size=15, weight="bold").pack(
            anchor="w", padx=16, pady=(12, 0))
        self.summary = TextLabel(self, "", color=MUTED, size=12, width=1)
        self.summary.pack(fill="x", padx=16, pady=(4, 6))
        self.table = PlainFrame(self)
        self.table.pack(fill="x", padx=16)
        self.note = TextLabel(self, "", color=MUTED, size=12, width=1)
        self.note.pack(fill="x", padx=16, pady=(8, 12))
        self.bind("<Configure>", lambda _e: self._wrap(), add="+")

    def _wrap(self) -> None:
        scale = self._get_widget_scaling()
        room = (self.winfo_width() - round(32 * scale)) / scale
        if room > 0:
            self.summary.resize(wraplength=room)
            self.note.resize(wraplength=room)

    def refresh(self) -> None:
        root = self.page.app.root_dir
        # резюме из «Анализа резюме» — полнее: в тексте страницы hh, который сохраняется при откликах, нет языков
        saved = analysis_resume.load(root)
        try:
            resume = saved["text"] if saved else (root / "data" / "resume.txt").read_text(encoding="utf-8")
        except OSError:
            resume = ""
        total, match, rows = SkillStats(root).tips(resume, self.TOP)
        for child in self.table.winfo_children():
            child.destroy()
        if not total:
            self.summary.set("Навыки появятся после следующих откликов: программа берёт их из карточек выдачи.")
            self.note.set("")
            return
        self.summary.set(f"Учтено вакансий: {total}" + (f"  •  hh: в среднем подходит по навыкам на {match}%"
                                                         if match is not None else ""))
        self.table.grid_columnconfigure(0, weight=1)
        for i, (name, share, present) in enumerate(rows):
            TextLabel(self.table, name, size=12, width=1).grid(row=i, column=0, sticky="ew", pady=1)
            TextLabel(self.table, f"{share * 100:.0f}% вакансий", color=MUTED, size=12).grid(
                row=i, column=1, sticky="w", padx=(14, 0))
            if resume:
                TextLabel(self.table, "есть в резюме" if present else "нет в резюме", size=12,
                          color=GREEN if present else AMBER).grid(row=i, column=2, sticky="w", padx=(14, 0))
        if not resume:
            self.note.set("Текст резюме ещё не загружен — он загрузится при следующих откликах (нужна «Ссылка на "
                          "резюме» или resume= в ссылке поиска). Тогда будет видно, каких навыков нет в резюме.")
        else:
            self.note.set("Навык, который у вас есть, но не указан, стоит добавить в «Ключевые навыки» резюме на hh: "
                          "по ним hh считает совпадение и подбирает кандидатов. Чего не умеете — не добавляйте.")


class StatsPage(Page):
    def __init__(self, master, app: "App"):
        super().__init__(master, "Статистика", "Сколько отправлено и пропущено, отказы и ответы ИИ в чатах — по дням. "
                                               "Хранятся только числа, без названий вакансий и компаний.")
        self.app = app
        self.days: dict[str, dict] = {}
        self._shown: tuple | None = None  # по каким данным страница посчитана в последний раз
        self._refreshed_at = 0.0

        self.notice = Card(self)  # «статистика не ведётся» — видна, только если её выключили
        TextLabel(self.notice, "Статистика не ведётся: новые запуски не записываются ([stats] disabled). "
                               "Собранное раньше показано ниже.", color=AMBER).pack(side="left", padx=16, pady=10)
        _secondary_button(self.notice, "Вести статистику", self.enable, width=160, height=30).pack(
            side="right", padx=10)

        toolbar = ctk.CTkFrame(self, fg_color="transparent")
        toolbar.pack(fill="x", pady=(0, 12))
        self.toolbar = toolbar
        self.period = Segments(toolbar, list(STAT_PERIODS), command=lambda _v: self._view_changed(), height=32,
                               size=14)
        self.period.set(app.prefs.get("stats_period") if app.prefs.get("stats_period") in STAT_PERIODS else "30 дней")
        self.period.pack(side="left")
        self.step = ctk.CTkOptionMenu(toolbar, values=list(STAT_STEPS), width=140, height=32,
                                      command=lambda _v: self._view_changed())
        self.step.set(app.prefs.get("stats_step") if app.prefs.get("stats_step") in STAT_STEPS else "По дням")
        self.step.pack(side="left", padx=12)
        _secondary_button(toolbar, "+  График", self.add_chart, width=120, height=32).pack(side="right")

        cards = ctk.CTkFrame(self, fg_color="transparent")
        cards.pack(fill="x", pady=(0, 12))
        self.cards = {
            "applied": StatCard(cards, "Отправлено", GREEN),
            "letters": StatCard(cards, "С письмом", ACCENT),
            "rejections": StatCard(cards, "Отказов в чатах", STAT_COLORS["rejections"]),
            "share": StatCard(cards, "Отказов на 100 откликов", AMBER),
        }
        for i, card in enumerate(self.cards.values()):
            cards.grid_columnconfigure(i, weight=1, uniform="stats")
            card.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 10, 0))  # одной высоты, даже если подпись в две строки

        self.scroll = ScrollFrame(self, fg_color="transparent")
        self.scroll.pack(fill="both", expand=True)
        # воронка и навыки — над графиками; видны, если включены ([stats] funnel, skill_tips)
        self.funnel_card = FunnelCard(self.scroll, self)
        self.skills_card = SkillsCard(self.scroll, self)
        self.charts: list[ChartCard] = []
        saved = app.prefs.get("stats_charts")
        for config in saved if isinstance(saved, list) else DEFAULT_CHARTS:
            if isinstance(config, dict):
                self._add_card(config)

        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(fill="x", pady=(10, 0))
        ctk.CTkButton(footer, text="Очистить статистику…", height=30, corner_radius=10, fg_color="transparent",
                      border_width=1, border_color=RED, text_color=RED, hover_color=ACCENT_SOFT,
                      command=self.clear).pack(side="right")
        self.info = SelectableText(footer, "", color=MUTED, size=12, bg=MAIN_BG, width_px=620)
        self.info.pack(side="left", fill="x", expand=True, padx=(0, 12))

    # ---------- данные ----------

    # файлы в data/, по которым считается страница: дни, отклики и чаты (воронка), навыки и резюме (советы)
    SOURCES = (STATS_FILE, "responses.jsonl", NEGOTIATIONS_FILE, SKILLS_FILE, "resume.txt", analysis_resume.FILE)

    def _sources(self) -> tuple:
        """От чего зависит страница: файлы данных, настройки статистики, период и шаг, сегодняшний день."""
        stamps = []
        for name in self.SOURCES:
            try:
                info = (self.app.root_dir / "data" / name).stat()
                stamps.append((info.st_mtime_ns, info.st_size))
            except OSError:
                stamps.append(None)
        return datetime.now().date(), self.period.get(), self.step.get(), repr(self.app.cfg.stats), tuple(stamps)

    RUN_REFRESH = 60  # с: во время работы данные меняются на каждой вакансии — пересчитываем не чаще

    def refresh(self) -> None:
        sources = self._sources()
        if sources == self._shown:
            return  # с прошлого раза ничего не поменялось — вкладка открывается без пересчёта (~45 мс)
        if (self.app.running_kind and self._shown is not None and sources[:4] == self._shown[:4]
                and time.monotonic() - self._refreshed_at < self.RUN_REFRESH):
            return  # идёт работа: свежие числа — через минуту или когда она закончится (полсекунды на переход)
        self._shown = sources
        self._refreshed_at = time.monotonic()
        cfg = self.app.cfg
        store = StatsStore(self.app.root_dir, cfg.stats.keep_days)
        self.days = store.load()  # в первый раз — посчитает дни по уже накопленной истории откликов
        period = STAT_PERIODS[self.period.get()]
        rows = buckets(self.days, period, STAT_STEPS[self.step.get()])
        total = totals(self.days, period)
        with frozen(self):
            if cfg.stats.disabled and not self.notice.winfo_manager():
                self.notice.pack(fill="x", pady=(0, 12), before=self.toolbar)
            elif not cfg.stats.disabled and self.notice.winfo_manager():
                self.notice.pack_forget()
            applied = total.get("applied", 0)
            self.cards["applied"].set(_num(applied))
            self.cards["letters"].set(f"{_num(total.get('letters', 0))}" + (
                f"  ({total.get('letters', 0) * 100 / applied:.0f}%)" if applied else ""))
            self.cards["rejections"].set(_num(total.get("rejections", 0)))
            self.cards["share"].set(f"{total.get('rejections', 0) * 100 / applied:.0f}" if applied else "—")
            for card in self.charts:
                card.refresh(rows)
            self._place(self.funnel_card, cfg.stats.funnel, None)
            self._place(self.skills_card, cfg.stats.skill_tips, self.funnel_card)
            if cfg.stats.funnel:
                self.funnel_card.refresh(period)
            if cfg.stats.skill_tips:
                self.skills_card.refresh()
        keep = f"старше {cfg.stats.keep_days} дн. удаляется само" if cfg.stats.keep_days else "хранится без срока"
        size = f"{store.size() / 1024:.1f}".replace(".", ",")
        self.info.set(f"Дней в статистике: {len(self.days)} · {size} КБ · data/stats.json в папке данных · {keep}")

    def _place(self, card: Card, show: bool, after: Card | None) -> None:
        """Карточка воронки или навыков: над графиками, в своём порядке; выключена — не видна."""
        if not show:
            if card.winfo_manager():
                card.pack_forget()
            return
        if card.winfo_manager():
            return
        if after is not None and after.winfo_manager():
            card.pack(fill="x", pady=(0, 12), padx=(0, 6), after=after)
        elif self.charts:
            card.pack(fill="x", pady=(0, 12), padx=(0, 6), before=self.charts[0])
        else:
            card.pack(fill="x", pady=(0, 12), padx=(0, 6))

    def _view_changed(self) -> None:
        self.app.save_prefs(stats_period=self.period.get(), stats_step=self.step.get())
        self.refresh()

    # ---------- графики ----------

    def _add_card(self, config: dict) -> ChartCard:
        card = ChartCard(self.scroll, self, config)
        card.pack(fill="x", pady=(0, 12), padx=(0, 6))
        self.charts.append(card)
        return card

    def add_chart(self) -> None:
        with frozen(self):
            card = self._add_card({"title": "", "metrics": ["applied"], "kind": "bar"})
            card.refresh(buckets(self.days, STAT_PERIODS[self.period.get()], STAT_STEPS[self.step.get()]))
            card.toggle_editor()
        self.save_charts()
        self.after(50, lambda: self.scroll._parent_canvas.yview_moveto(1.0))

    def remove_chart(self, card: ChartCard) -> None:
        if card in self.charts:
            with frozen(self):
                self.charts.remove(card)
                card.destroy()
            self.save_charts()

    def save_charts(self) -> None:
        self.app.save_prefs(stats_charts=[card.config for card in self.charts])

    # ---------- очистка и включение ----------

    def clear(self) -> None:
        if not messagebox.askyesno(APP_NAME, "Удалить всю статистику?\n\nГрафики начнутся с нуля. Таблица "
                                             "откликов (Excel) и журналы останутся.",
                                   yes="Удалить статистику", no="Отмена", danger=True):
            return
        StatsStore(self.app.root_dir, self.app.cfg.stats.keep_days).clear()
        SkillStats(self.app.root_dir).clear()
        self.refresh()
        self.app.toast("Статистика очищена")

    def enable(self) -> None:
        try:
            cfg = self.app.read_config_file(check_search_url=False)
            cfg.stats.disabled = False
            save_config(cfg, self.app.config_path)
        except ConfigError as e:
            messagebox.showerror(APP_NAME, f"Не сохранено: {e}")
            return
        self.app.reload_config()
        self.refresh()


# ─────────────────────────────── анализ резюме ───────────────────────────────

ADVICE_STYLE = {"high": ("Важно", RED), "medium": ("Полезно", AMBER), "low": ("Мелочь", MUTED)}
SKILL_STATUS = {"key": ("в навыках", GREEN), "text": ("только в опыте", AMBER), "missing": ("нет", MUTED)}
RELEVANCE_COLORS = {"часто просят": GREEN, "актуально": TEXT, "редко": AMBER, "почти не просят": RED}
ALL_POOL = "Все вакансии"


def _score_color(points: float):
    return GREEN if points >= 65 else AMBER if points >= 50 else RED


class Bar(PlainFrame):
    """Тонкая полоса «сколько из 100%»: дорожка и заливка — две рамки, без холста и картинок."""

    def __init__(self, master, color=ACCENT_FILL, height: int = 6):
        super().__init__(master, bg=FILL)
        tkinter.Frame.configure(self, height=round(height * self._get_widget_scaling()))
        self.fill = PlainFrame(self, bg=color)

    def set(self, fraction: float) -> None:
        fraction = max(0.0, min(fraction, 1.0))
        if fraction:
            self.fill.place(x=0, y=0, relheight=1, relwidth=fraction)
        else:
            self.fill.place_forget()


class ReportCard(Card):
    """Карточка отчёта: заголовок (справа — свои кнопки в self.head), ниже содержимое. Длинный текст
    переносится по ширине карточки, его можно выделить мышью и скопировать."""

    def __init__(self, master, title: str):
        super().__init__(master)
        self.head = PlainFrame(self)
        self.head.pack(fill="x", padx=16, pady=(12, 0))
        self.title = TextLabel(self.head, title, size=15, weight="bold")
        self.title.pack(side="left")
        self.body = PlainFrame(self)
        self.body.pack(fill="x", padx=16, pady=(8, 14))

    def clear(self) -> None:
        for child in self.body.winfo_children():
            child.destroy()

    @staticmethod
    def text(master, text: str, minus: int = 0, **kwargs) -> SelectableText:
        """Текст по ширине карточки, который можно выделить и скопировать (minus — сколько занято слева:
        по нему считается высота, пока карточка ещё не на экране)."""
        return SelectableText(master, text, width_px=max(200, 820 - minus), quick=True, **kwargs)


class ScoreCard(ReportCard):
    def __init__(self, master, page: "AnalysisPage"):
        super().__init__(master, "Оценка резюме")
        _secondary_button(self.head, "Копировать отчёт", page.copy_report, width=160, height=28,
                          font=ctk.CTkFont(size=12)).pack(side="right")

    def show(self, report: analysis.Report) -> None:
        self.clear()
        body = self.body
        body.grid_columnconfigure(1, weight=1)
        left = PlainFrame(body)
        left.grid(row=0, column=0, sticky="nw", padx=(0, 28))
        color = _score_color(report.score or 0)
        TextLabel(left, str(report.score), size=52, weight="bold", color=color).pack(anchor="w")
        TextLabel(left, "из 100", color=MUTED, size=13).pack(anchor="w")
        TextLabel(left, report.verdict, size=13, weight="bold", color=color, wraplength=150).pack(anchor="w",
                                                                                                 pady=(4, 0))
        parts = PlainFrame(body)
        parts.grid(row=0, column=1, sticky="new")
        parts.grid_columnconfigure(1, weight=1)
        for n, (key, (points, note)) in enumerate(report.parts.items()):
            top = 0 if n == 0 else 8
            TextLabel(parts, analysis.PART_LABELS[key], size=13).grid(row=2 * n, column=0, sticky="w", padx=(0, 12),
                                                                    pady=(top, 0))
            bar = Bar(parts, color=_score_color(points))
            bar.grid(row=2 * n, column=1, sticky="ew", pady=(top, 0))
            bar.set(points / 100)
            TextLabel(parts, str(points), size=13, weight="bold").grid(row=2 * n, column=2, sticky="e", padx=(12, 0),
                                                                     pady=(top, 0))
            self.text(parts, note, minus=290, color=MUTED, size=12).grid(row=2 * n + 1, column=1, columnspan=2,
                                                                          sticky="ew")
        fit = f"{report.fit} ({report.fit * 100 / report.near:.0f}%)" if report.near else "0"
        summary = (f"Сравнение с {analysis.plural(report.total, 'вакансией', 'вакансиями', 'вакансиями')}: "
                   f"ваш рынок — {report.near} (та же профессия, есть хотя бы {analysis.NEAR:.0%} навыков), "
                   f"из них подходят по навыкам (от {analysis.FIT:.0%}) — {fit}.")
        if report.hh_match is not None:
            summary += f" Сам hh в среднем оценивает совпадение по навыкам в {report.hh_match}%."
        if report.total < 100:
            summary += " Вакансий мало — выводы приблизительные: «Проверить рынок» соберёт больше."
        self.text(body, summary, color=MUTED, size=12).grid(row=1, column=0, columnspan=2, sticky="ew", pady=(14, 0))


class AdviceCard(ReportCard):
    def __init__(self, master, page: "AnalysisPage"):
        super().__init__(master, "Что сделать")
        self.ai_btn = _secondary_button(self.head, "Разбор нейросетью", page.ask_ai, width=170, height=28,
                                        font=ctk.CTkFont(size=12))
        self.ai_btn.pack(side="right")
        self.ai_box = PlainFrame(self)
        TextLabel(self.ai_box, "Советы нейросети", size=13, weight="bold").pack(anchor="w")
        self.ai_text = SelectableText(self.ai_box, "", size=13, width_px=760)
        self.ai_text.pack(fill="x", pady=(4, 0))

    def show(self, advice: list) -> None:
        self.clear()
        rows = [[(ADVICE_STYLE[item.level][0], ADVICE_STYLE[item.level][1], True), item.text] for item in advice]
        table = RichText(self.body, tabs=[(82, "left")], indent=82, size=13, spacing=5)
        table.set_rows(rows or [[("Серьёзных замечаний нет.", MUTED)]])
        table.pack(fill="x")

    def show_ai(self, text: str, color=TEXT) -> None:
        if not self.ai_box.winfo_manager():
            self.ai_box.pack(fill="x", padx=16, pady=(0, 14))
        self.ai_text.set(text, color)


class MarketSkillsCard(ReportCard):
    # столбцы — доли ширины карточки: в узком окне таблица сжимается, а не переносится
    TABS = [(0.47, "right"), (0.58, "right"), (0.62, "left"), (0.79, "left")]

    def __init__(self, master):
        super().__init__(master, "Навыки, которые просят")
        self.filter = Segments(self.head, ["Все", "Нет в резюме"], command=lambda _v: self._render(), height=26,
                               size=12)
        self.filter.set("Все")
        self.filter.pack(side="right")
        self.report: analysis.Report | None = None
        self.table = RichText(self.body, tabs=self.TABS, wrap="none", spacing=1)
        self.table.pack(fill="x")
        self.note = self.text(self.body, "Спрос — доля вакансий вашего рынка, где навык просят. Зарплата — "
                                         "насколько середина зарплат в таких вакансиях выше или ниже общей. «Только "
                                         "в опыте» — навык упомянут в опыте, но его нет в «Ключевых навыках»: hh его "
                                         "там не видит. «Если изучить» — сколько вакансий станут подходящими с одним "
                                         "этим навыком.", color=MUTED, size=12)
        self.note.pack(fill="x", pady=(10, 0))

    def clear(self) -> None:
        pass  # таблица и пояснение — одни на всё время, меняется только текст

    def show(self, report: analysis.Report) -> None:
        self.report = report
        self._render()

    def _render(self) -> None:
        if self.report is None:
            return
        rows = self.report.market
        if self.filter.get() == "Нет в резюме":
            rows = [r for r in rows if r.status != "key"]
        lines = [[(title, MUTED) for title in ("Навык", "Спрос", "Зарплата", "В резюме", "Если изучить")]]
        for r in rows:
            lift = r.lift
            lift_color = MUTED if lift is None or abs(lift) < 0.05 else GREEN if lift > 0 else RED
            text, color = SKILL_STATUS[r.status]
            gain = f"+{analysis.plural(r.gain, 'подходящая', 'подходящие', 'подходящих')}" if r.gain else ""
            lines.append([r.name + ("  · уходит" if r.legacy else ""), f"{r.share * 100:.0f}%",
                          ("—" if lift is None else analysis.signed(lift), lift_color), (text, color), (gain, ACCENT)])
        if not rows:
            lines.append([("Все востребованные навыки уже в «Ключевых навыках».", MUTED)])
        self.table.set_rows(lines)


class PathCard(ReportCard):
    def __init__(self, master):
        super().__init__(master, "Что изучить по очереди")

    def show(self, report: analysis.Report) -> None:
        self.clear()
        rows = []
        for n, step in enumerate(report.path, 1):
            vacancies = analysis.plural(step.gain, "подходящая вакансия", "подходящие вакансии", "подходящих вакансий")
            more = (f"+{vacancies} (станет {step.fit_after} из {report.near})" if step.gain
                    else "подходящих пока не прибавит")
            rows.append([(f"{n}.", ACCENT, True), (step.name, None, True),
                         (f"{more} · просят в {step.share * 100:.0f}% вакансий вашего рынка", MUTED)])
        if not rows:
            rows = [[("Чего-то одного, что заметно расширит выбор, нет — ваши навыки уже покрывают рынок.", MUTED)]]
        table = RichText(self.body, tabs=[(24, "left"), (190, "left")], indent=190, spacing=3)
        table.set_rows(rows)
        table.pack(fill="x")
        self.text(self.body, "Каждый следующий — с учётом предыдущих: сначала то, что сильнее приближает к вакансиям, "
                             "к которым вы уже близки. Изученное добавьте в резюме, когда будет что показать.",
                  color=MUTED, size=12).pack(fill="x", pady=(10, 0))


class YourSkillsCard(ReportCard):
    TABS = [(0.33, "right"), (0.35, "left"), (0.52, "left"), (0.84, "right"), (0.86, "left")]

    def __init__(self, master):
        super().__init__(master, "Ваши навыки: что актуально")

    def show(self, report: analysis.Report) -> None:
        self.clear()
        rows = report.yours
        if not rows:
            self.text(self.body, "В резюме не нашлось раздела «Ключевые навыки» — оценить, что актуально, не по чему.",
                      color=MUTED, size=12).pack(fill="x")
            return
        half = (len(rows) + 1) // 2

        def cells(r):
            label = analysis.relevance(r)
            return [r.name, (f"{r.share_all * 100:.0f}%", MUTED), (label, RELEVANCE_COLORS[label])]

        lines = [cells(rows[n]) + (cells(rows[n + half]) if n + half < len(rows) else []) for n in range(half)]
        table = RichText(self.body, tabs=self.TABS, wrap="none", spacing=1)
        table.set_rows(lines)
        table.pack(fill="x")
        self.text(self.body, "Доля — от всех вакансий выборки. «Почти не просят» — не значит «не нужно»: просто "
                             "по нему вас редко найдут; держите такие навыки в конце списка.", color=MUTED,
                  size=12).pack(fill="x", pady=(10, 0))


class MarketCard(ReportCard):
    BAR = 28  # полос в самой длинной строке «Какой опыт просят»

    def __init__(self, master):
        super().__init__(master, "Рынок")

    def show(self, report: analysis.Report) -> None:
        self.clear()
        salary = report.salary
        if salary:
            level = f" (опыт {salary['level']})" if salary["level"] else ""
            text = (f"Зарплата{level}: {analysis.money(salary['q1'])} – {analysis.money(salary['q3'])} на руки, "
                    f"середина {analysis.money(salary['median'])} — по "
                    f"{analysis.plural(salary['n'], 'вакансии', 'вакансиям', 'вакансиям')} с зарплатой")
            if salary["yours"]:
                text += f". Вы просите {analysis.money(salary['yours'])}"
        else:
            text = "Зарплату указали слишком мало вакансий, чтобы считать."
        rows = [[text]]
        if report.experience:
            rows.append([("Какой опыт просят", MUTED)])
            for level, share in report.experience:
                mine = level == report.your_level
                rows.append([(analysis.EXPERIENCE_LABELS[level] + ("  · вы" if mine else ""), None, mine),
                             ("█" * max(1, round(share * self.BAR)) if share else "", ACCENT if mine else MUTED),
                             f"{share * 100:.0f}%"])
        if report.formats:
            rows.append([("Формат работы: " + " · ".join(f"{analysis.FORMAT_LABELS.get(f, f)} {s * 100:.0f}%"
                                                          for f, s in report.formats), MUTED)])
        if report.english_share:
            rows.append([(f"Английский просят в {report.english_share * 100:.0f}% вакансий", MUTED)])
        if report.titles:
            rows.append([("Слова в названиях подходящих вам вакансий: "
                          + ", ".join(f"{w} {s * 100:.0f}%" for w, s in report.titles[:8]), MUTED)])
        table = RichText(self.body, tabs=[(140, "left"), (440, "right")], spacing=3)
        table.set_rows(rows)
        table.pack(fill="x")


class MatchesCard(ReportCard):
    def __init__(self, master):
        super().__init__(master, "Подходящие вакансии")

    def show(self, report: analysis.Report) -> None:
        self.clear()
        rows = []
        for m in report.matches:
            title = m.title + (f" — {m.area}" if m.area else "")
            rows.append([(f"{m.coverage * 100:.0f}%", _score_color(m.coverage * 100), True),
                         (title, ACCENT, False, m.url), (f"  ·  {analysis.money(m.salary)}" if m.salary else "")])
            detail = f"совпало {m.have} из {m.size} навыков"
            if m.missing:
                detail += " · нет: " + ", ".join(m.missing)
            if m.applied:
                detail += " · вы уже откликались"
            rows.append(["", (detail, MUTED)])
        if not rows:
            rows = [[("Вакансий, где у вас больше половины навыков и хватает опыта, в выборке нет.", MUTED)]]
        table = RichText(self.body, tabs=[(52, "left")], indent=52, spacing=2)
        table.set_rows(rows)
        table.pack(fill="x")


class ChecksCard(ReportCard):
    MARKS = {True: ("✓", GREEN), False: ("✗", RED), None: ("·", MUTED)}

    def __init__(self, master):
        super().__init__(master, "Оформление")

    def show(self, checks: list) -> None:
        self.clear()
        rows = []
        for check in checks:
            mark, color = ("~", AMBER) if check.partial else self.MARKS[check.ok]
            rows.append([(mark, color, True), check.title, (check.detail, MUTED)])
        table = RichText(self.body, tabs=[(24, "left"), (230, "left")], indent=230, size=12, spacing=3)
        table.set_rows(rows)
        table.pack(fill="x")


class AnalysisPage(Page):
    """Анализ резюме: загруженное резюме против вакансий, которые программа видела в выдаче hh."""

    def __init__(self, master, app: "App"):
        super().__init__(master, "Анализ резюме",
                         "Загрузите резюме — программа сравнит его с открытыми вакансиями hh: какие навыки просят, "
                         "что у вас есть и чего нет, что изучить в первую очередь, хватает ли опыта и какие "
                         "зарплаты. Всё считается на вашем компьютере, резюме никуда не отправляется.")
        self.app = app
        self.scan_btn = _primary_button(self.actions, "▶  Проверить рынок", self.scan, width=190)
        self.pause_btn = _secondary_button(self.actions, "❚❚  Пауза", app.pause, width=120, state="disabled")
        self.stop_btn = _stop_button(self.actions, app.stop)
        for i, button in enumerate((self.scan_btn, self.pause_btn, self.stop_btn)):
            button.pack(side="left", padx=(0 if i == 0 else 10, 0))
        self.waiting_hh = False
        self.report: analysis.Report | None = None
        self._token = 0
        self._shown: tuple | None = None
        self._pools: dict[str, str] = {}

        top = ctk.CTkFrame(self, fg_color="transparent")
        top.pack(fill="x", pady=(0, 12))
        for col in (0, 1):
            top.grid_columnconfigure(col, weight=1, uniform="top")
        card = Card(top)
        card.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        head = PlainFrame(card)
        head.pack(fill="x", padx=16, pady=(12, 0))
        TextLabel(head, "Резюме", size=15, weight="bold").pack(side="left")
        self.source = TextLabel(head, "", color=MUTED, size=12)
        self.source.pack(side="right")
        self.resume_info = TextLabel(card, "", size=13, width=1)
        self.resume_info.pack(fill="x", padx=16, pady=(6, 0))
        buttons = PlainFrame(card)
        buttons.pack(fill="x", padx=16, pady=(10, 14))
        _secondary_button(buttons, "Файл…", self.load_file, width=90, height=30, font=ctk.CTkFont(size=13)).pack(
            side="left")
        self.hh_btn = _secondary_button(buttons, "С hh", self.load_hh, width=80, height=30, font=ctk.CTkFont(size=13))
        self.hh_btn.pack(side="left", padx=8)
        _secondary_button(buttons, "Вставить текст", self.paste, width=130, height=30,
                          font=ctk.CTkFont(size=13)).pack(side="left")

        card = Card(top)
        card.grid(row=0, column=1, sticky="nsew")
        head = PlainFrame(card)
        head.pack(fill="x", padx=16, pady=(12, 0))
        TextLabel(head, "Вакансии для сравнения", size=15, weight="bold").pack(side="left")
        ctk.CTkButton(head, text="Очистить", width=0, height=24, fg_color="transparent", text_color=MUTED,
                      hover_color=ACCENT_SOFT, font=ctk.CTkFont(size=12), command=self.clear_market).pack(side="right")
        line = PlainFrame(card)
        line.pack(fill="x", padx=16, pady=(8, 0))
        TextLabel(line, "Сравнивать с", color=MUTED, size=13).pack(side="left", padx=(0, 8))
        self.pool = ctk.CTkOptionMenu(line, values=[ALL_POOL], command=lambda _v: self._pool_changed(), height=28,
                                      dynamic_resizing=False)
        self.pool.pack(side="left", fill="x", expand=True)
        line = PlainFrame(card)
        line.pack(fill="x", padx=16, pady=(8, 0))
        TextLabel(line, "Проверить по запросу", color=MUTED, size=13).pack(side="left", padx=(0, 8))
        self.query = ctk.CTkEntry(line, height=28, corner_radius=9, placeholder_text="по должности из резюме")
        if app.prefs.get("analysis_query"):
            self.query.insert(0, app.prefs["analysis_query"])
        self.query.pack(side="left", fill="x", expand=True)
        self.market_state = TextLabel(card, "", color=MUTED, size=12, width=1)
        self.market_state.pack(fill="x", padx=16, pady=(8, 14))
        for widget, room in ((self.resume_info, 32), (self.market_state, 32)):
            widget.master.bind("<Configure>", lambda e, w=widget, r=room: w.resize(
                wraplength=max(150, round(e.width / self._get_widget_scaling()) - r)), add="+")

        self.scroll = ScrollFrame(self, fg_color="transparent")
        self.scroll.pack(fill="both", expand=True)
        self.placeholder = ReportCard(self.scroll, "")
        self.placeholder_text = self.placeholder.text(self.placeholder.body, "", size=13, color=MUTED)
        self.placeholder_text.pack(fill="x")
        self.score_card = ScoreCard(self.scroll, self)
        self.advice_card = AdviceCard(self.scroll, self)
        self.skills_card = MarketSkillsCard(self.scroll)
        self.path_card = PathCard(self.scroll)
        self.yours_card = YourSkillsCard(self.scroll)
        self.market_card = MarketCard(self.scroll)
        self.matches_card = MatchesCard(self.scroll)
        self.checks_card = ChecksCard(self.scroll)
        self.cards = (self.score_card, self.skills_card, self.yours_card, self.advice_card, self.path_card,
                      self.market_card, self.matches_card, self.checks_card)  # в этом порядке и на странице
        self._rendered = ""  # какой отчёт сейчас нарисован (текстом) — тот же не перерисовываем

    # ---------- резюме ----------

    def _resume(self) -> dict | None:
        """Резюме для анализа: загруженное здесь, а если его нет — текст с hh, сохранённый при откликах."""
        saved = analysis_resume.load(self.app.root_dir)
        if saved:
            return saved
        path = self.app.root_dir / "data" / "resume.txt"
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return None
        when = datetime.fromtimestamp(path.stat().st_mtime).strftime("%d.%m.%Y")
        return {"source": f"с hh, загружено {when}", "text": text} if len(text) > 200 else None

    def _set_resume(self, text: str, source: str) -> None:
        analysis_resume.save(self.app.root_dir, text, source)
        self.refresh()

    def load_file(self) -> None:
        from tkinter import filedialog

        name = filedialog.askopenfilename(parent=self, title="Резюме для анализа", filetypes=analysis_resume.FILE_TYPES)
        if not name:
            return
        path = Path(name)
        try:
            text = analysis_resume.read_file(path)
        except analysis_resume.ResumeError as e:
            messagebox.showerror(APP_NAME, f"Не получилось прочитать резюме\n\n{e}")
            return
        self._set_resume(text, path.name)

    def paste(self) -> None:
        text = messagebox.asktext("Резюме текстом", "Вставьте текст резюме целиком (Ctrl+V): опыт, навыки, «Обо "
                                                    "мне». Телефон и почта уберутся сами.", ok="Проверить",
                                  parent=self)
        if not text:
            return
        from ..hh.resume import clean_resume_text

        text = clean_resume_text(text)
        if len(text) < 200:
            messagebox.showwarning(APP_NAME, "Слишком короткий текст\n\nВставьте резюме целиком.")
            return
        self._set_resume(text[:analysis_resume.MAX_CHARS], "вставленный текст")

    def load_hh(self) -> None:
        cfg = self.app._config_for_run(need_search_url=False)
        if cfg is None:
            return
        if not cfg.resume_id:
            messagebox.showinfo(APP_NAME, "Не знаю, какое резюме открыть\n\nУкажите «Ссылку на резюме» в «Настройки» → "
                                          "«Поиск и резюме» (или загрузите резюме файлом: на hh — «Скачать» → PDF).")
            return
        self.waiting_hh = True
        self.resume_info.set("Загружаю резюме с hh — откроется браузер, ход видно в «Журналах»…", ACCENT)
        self.app._start("resume", "Загрузка резюме", "resume",
                        lambda log_path: fetch_resume(cfg, self.app.root_dir, log_path))

    def on_hh_resume(self, code: int) -> None:
        if not self.waiting_hh:
            return
        self.waiting_hh = False
        path = self.app.root_dir / "data" / "resume.txt"
        if code == EXIT_OK and path.exists():
            self._set_resume(path.read_text(encoding="utf-8"), f"с hh, загружено {datetime.now():%d.%m.%Y}")
        else:
            self._shown = None
            self.refresh()
            messagebox.showwarning(APP_NAME, "Резюме с hh не загрузилось\n\nПодробности — в «Журналах». Можно "
                                             "загрузить его файлом: на hh — «Скачать» → PDF.")

    # ---------- вакансии ----------

    def _default_query(self) -> str:
        """Что искать, если запрос не вписан: должность из резюме («Python разработчик»), а без неё — первый
        запрос из настроек. Общим поиском, без «подходящих к резюме»: так видно, что просят в профессии вообще."""
        resume = self._resume()
        title = self.report.profile.title if self.report else ""
        if not title and resume:
            title = analysis_resume.parse(resume["text"]).title
        return analysis_market.market_query(title) or next(iter(self.app.cfg.search.queries), "")

    def scan(self) -> None:
        typed = self.query.get().strip()
        query = typed or self._default_query()
        if not query:
            messagebox.showinfo(APP_NAME, "Что искать?\n\nВпишите должность в «Проверить по запросу» — например, "
                                          "«python разработчик» — или загрузите резюме: тогда искать будем по нему.")
            return
        self.app.save_prefs(analysis_query=typed)
        cfg = self.app._config_for_run(need_search_url=False)
        if cfg is None:
            return
        self.app.market_result = {}
        self.market_state.set("Проверяю рынок — откроется браузер…", ACCENT)
        self.app._start("market", "Проверка рынка", "market",
                        lambda log_path: run_market(cfg, self.app.root_dir, log_path, query, self.app.market_result))

    def show_progress(self, result: dict) -> None:
        total = f" из {result['total']}" if result.get("total") else ""
        text = (f"Проверяю рынок: просмотрено {result.get('seen', 0)}{total}, новых {result.get('added', 0)}… "
                "Смотрится вся выдача: в широком запросе это несколько минут")
        if self.market_state.cget("text") != text:
            self.market_state.set(text, ACCENT)

    def on_scan_done(self, code: int) -> None:
        label = self.app.market_result.get("label")
        if code == EXIT_OK and label:  # сравниваем с тем, что только что собрали: это рынок профессии целиком
            self.app.save_prefs(analysis_pool=label)
        self._shown = None
        self.refresh()

    def clear_market(self) -> None:
        if not messagebox.askyesno(APP_NAME, "Удалить собранные вакансии?\n\nАнализ начнётся с нуля: вакансии "
                                             "соберутся при следующих откликах или «Проверить рынок».",
                                   yes="Удалить", no="Отмена", danger=True):
            return
        analysis_market.MarketStore(self.app.root_dir).clear()
        self.refresh()

    def _pool_changed(self) -> None:
        self.app.save_prefs(analysis_pool=self._pools.get(self.pool.get(), ""))
        self.refresh()

    # ---------- отчёт ----------

    def set_running(self, running: bool) -> None:
        # пока горит «Остановить» — проверить рынок нельзя; на паузе — «Продолжить»
        mine, paused = set_run_buttons(self.app, "market", running, self.scan_btn, "▶  Проверить рынок", self.scan)
        self.pause_btn.configure(state="normal" if mine and not paused and not control.stop_requested() else "disabled")
        self.hh_btn.configure(state="disabled" if running else "normal")
        set_stop_enabled(self.stop_btn, running and self.app.running_kind == "market")

    def refresh(self) -> None:
        store = analysis_market.MarketStore(self.app.root_dir)
        labels = store.labels()
        total = store.count() if labels else 0
        self._pools = {f"{ALL_POOL} за {analysis_market.POOL_DAYS} дней — {total}": ""}
        self._pools.update({f"{label} — {count}": label for label, count in labels[:8]})
        wanted = self.app.prefs.get("analysis_pool", "")
        current = next((name for name, label in self._pools.items() if label == wanted), next(iter(self._pools)))
        self.pool.configure(values=list(self._pools))
        self.pool.set(current)
        label = self._pools[current]
        if self.app.running_kind != "market":
            found = store.found()
            day, total = found.get(label, ("", 0))
            found_text = analysis.plural(total, "вакансию", "вакансии", "вакансий")
            when = f" По этой выдаче hh нашёл {found_text} ({day})." if total else ""
            self.market_state.set(f"«Проверить рынок» — общий поиск hh без фильтров и подбора под резюме, ни на что "
                                  f"не откликается. Вакансии копятся и при откликах, хранятся "
                                  f"{analysis_market.KEEP_DAYS} дней.{when}", MUTED)
        resume = self._resume()
        if resume:
            self.source.set(_short(resume.get("source", ""), 40))
        else:
            self.source.set("")
            self.resume_info.set("Не загружено. Подойдёт PDF с hh («Скачать» → PDF), Word или текст — или «С hh».",
                                 MUTED)
        stamp = store.stamp()
        if self.app.running_kind and self.report is not None and self._shown and self._shown[:2] == (
                resume.get("text") if resume else None, label):
            stamp = self._shown[2]  # идёт работа: вакансии прибавляются по странице — пересчитаем, когда закончится
        sources = (resume.get("text") if resume else None, label, stamp)
        if sources == self._shown:
            return
        self._shown = sources
        if not resume:
            self._show_placeholder("Загрузите резюме", "Нажмите «Файл…» и выберите резюме: PDF (на hh — «Скачать» → "
                                   "PDF), DOCX или TXT. Или «С hh» — программа откроет страницу резюме и возьмёт "
                                   "текст оттуда. Или «Вставить текст».")
            return
        self._token += 1
        token, root, text = self._token, self.app.root_dir, resume["text"]
        if self.report is None:
            self._show_placeholder("Считаю…", "Сравниваю резюме с вакансиями.")

        def work():
            try:
                profile = analysis_resume.parse(text)
                vacancies = store.vacancies(label=label or None)
                applied = {r.get("id") for r in ResultsBook(root).records() if r.get("category") == "applied"}
                self.app.events.put(("analysis", token, analysis.build(profile, vacancies, applied), ""))
            except Exception as e:  # noqa: BLE001 — покажем на странице, остальное приложение не трогаем
                log.debug("анализ резюме:", exc_info=True)
                self.app.events.put(("analysis", token, None, str(e)))

        # считать начинаем, когда вкладка уже нарисована: иначе расчёт в фоне тормозит сам переход на неё
        self.after(150, lambda: token == self._token and threading.Thread(target=work, daemon=True).start())

    def on_report(self, token: int, report: analysis.Report | None, error: str) -> None:
        if token != self._token:
            return  # пока считали, резюме или выборку сменили
        if report is None:
            self._shown = None
            self._show_placeholder("Не получилось посчитать", error)
            return
        self.report = report
        p = report.profile
        years = (f"опыт {p.experience_months // 12} г. {p.experience_months % 12} мес." if p.experience_months
                 else "опыт не найден")
        facts = [f"«{p.title}»" if p.title else "должность не найдена", years,
                 analysis.plural(report.key_count, "ключевой навык", "ключевых навыка", "ключевых навыков")]
        if p.updated:
            facts.append(f"обновлено {p.updated:%d.%m.%Y}")
        self.resume_info.set(" · ".join(facts), TEXT)
        query = analysis_market.market_query(p.title)
        self.query.configure(placeholder_text=f"по должности: {query}" if query else "должность, например python")
        if not report.total or not report.near:
            self._rendered = ""
            self._show_placeholder("Сначала нужны вакансии для сравнения",
                                   "Резюме загружено, но сравнивать его пока не с чем. Нажмите «Проверить рынок» — "
                                   "программа пройдёт выдачу hh по должности из резюме (или по запросу в поле "
                                   "«Проверить по запросу»), ни на что не откликаясь: в широком запросе это несколько "
                                   "минут. Вакансии копятся и при обычных откликах. Когда они появятся, здесь будут "
                                   "оценка резюме, навыки, которые просят, и советы.")
            return
        rendered = analysis.to_text(report)
        if rendered == self._rendered and self.score_card.winfo_manager():
            return  # отчёт не изменился — не перерисовываем (переход на вкладку остаётся быстрым)
        self._rendered = rendered
        with frozen(self):
            self.placeholder.pack_forget()
            self.score_card.show(report)
            self.skills_card.show(report)
            self.yours_card.show(report)
            self.advice_card.show(report.advice)
            self.path_card.show(report)
            self.market_card.show(report)
            self.matches_card.show(report)
            self.checks_card.show(report.checks)
            for card in self.cards:
                if not card.winfo_manager():
                    card.pack(fill="x", pady=(0, 12), padx=(0, 6))

    def _show_placeholder(self, title: str, text: str, keep: tuple = ()) -> None:
        with frozen(self):
            for card in self.cards:
                card.pack_forget()
            self.placeholder.title.set(title)
            self.placeholder_text.set(text)
            self.placeholder.pack(fill="x", pady=(0, 12), padx=(0, 6))
            for card in keep:
                card.pack(fill="x", pady=(0, 12), padx=(0, 6))

    # ---------- нейросеть ----------

    def copy_report(self) -> None:
        """Весь отчёт текстом — в заметки, письмо или чат с нейросетью."""
        if self.report is None:
            return
        self.clipboard_clear()
        self.clipboard_append(analysis.to_text(self.report))
        self.app.toast("Отчёт скопирован в буфер обмена")

    def ask_ai(self) -> None:
        report, resume = self.report, self._resume()
        if report is None or not resume:
            return
        try:
            cfg = self.app.read_config_file(check_search_url=False)
        except ConfigError as e:
            messagebox.showwarning(APP_NAME, f"Проверьте настройки: {e}")
            return
        self.advice_card.ai_btn.configure(state="disabled")
        self.advice_card.show_ai("Нейросеть читает резюме и сводку… (настройки — «Настройки» → «ИИ-ответы в чатах»)",
                                 ACCENT)

        def work():
            try:
                ai = AiClient(cfg.ai)
                self.app.events.put(("analysis_ai", analysis.ai_review(ai, report, resume["text"]), ""))
            except AiError as e:
                self.app.events.put(("analysis_ai", "", str(e)))
            except Exception as e:  # noqa: BLE001
                self.app.events.put(("analysis_ai", "", f"непредвиденная ошибка: {e}"))

        threading.Thread(target=work, daemon=True).start()

    def on_ai(self, text: str, error: str) -> None:
        self.advice_card.ai_btn.configure(state="normal")
        if error:
            self.advice_card.show_ai(f"Нейросеть не ответила: {error}", RED)
        else:
            self.advice_card.show_ai(text or "Нейросеть ответила пустым текстом — попробуйте ещё раз.")


class App(ctk.CTk):
    def __init__(self):
        self.root_dir = app_root()
        self.config_path = self.root_dir / "config.toml"
        self.prefs_path = self.root_dir / "app_prefs.json"
        self.prefs = self._load_prefs()
        ctk.set_appearance_mode(self.prefs.get("appearance", "system"))
        ctk.set_default_color_theme("blue")
        apply_ctk_theme()  # флажки, поля, переключатели — в цвета программы, а не синие customtkinter
        _quiet_timers()
        super().__init__(fg_color=MAIN_BG)
        theme_switch.install(self)  # смена темы одним кадром, скрытые страницы — в фоне
        install_editing(self)  # Ctrl+C/V/X/A/Z в любой раскладке, отмена в полях, меню правой кнопки

        self.title(f"{APP_NAME} — автоотклики hh.ru")
        self.geometry("1180x800")
        self.minsize(1000, 680)
        apply_app_icon(self)  # .ico — Windows (заголовок, панель задач), .png — macOS и Linux
        self.after(800, lambda: sharp_windows_icon(self))  # ещё раз, когда окно точно появилось

        self.events: queue.Queue = queue.Queue()
        self.log_handler = QueueLogHandler(self.events)
        self.worker: threading.Thread | None = None
        self.running_kind: str | None = None
        self.running_title = ""  # «Отклики», «Чаты: только отказы»… — для меню слева после паузы
        self.started_at = 0.0
        self.last_log_path: Path | None = None
        self.stats = Stats()
        self.chat_stats = ChatStats()
        self.run_limit = 0
        self.closing = False
        self.mini: MiniWindow | None = None  # одно на сеанс: создаётся заранее, потом только показывается
        self.mini_mode = False  # сейчас вместо окна программы — мини-окно
        self.tray: tray_icon.Tray | None = None  # значок в трее: свёрнутое окно уходит туда
        self._frames_wanted = True  # кадры браузера кому-то видны (окно программы или мини-окно)
        self._poll_count = 0
        self.last_frame: bytes | None = None  # последний кадр браузера (для превью и мини-окна)
        self._browser_check = 0.0  # когда в последний раз смотрели на окно браузера
        self._crash_shown = False
        self.waiting_captcha = False  # hh показал капчу, работа ждёт человека
        self.captcha_where = "в окне браузера"  # где её решить: ещё и ответом боту, если капча в Telegram
        self.update_release: updater.Release | None = None  # найденная новая версия
        self.update_root: Path | None = None  # скачанная и распакованная новая версия
        self.update_busy = False
        self.chain_chats = False  # после откликов по расписанию — прочитать чаты
        self.raise_result: dict = {}  # итоги фоновой проверки из рабочего потока
        self.market_result: dict = {}  # «Проверить рынок»: сколько вакансий просмотрено и сколько новых
        self._bg_tasks: list[str] = []  # что делает идущая фоновая проверка
        self._raise_after = time.time() + 30  # подъём резюме по таймеру — не в первые секунды после запуска
        self.schedule_since = datetime.now()  # время до этой минуты по расписанию уже не запускаем
        self.cfg = self.read_config_file(check_search_url=False)
        self.xlsx_path = self.root_dir / "logs" / "responses.xlsx"
        self.summary = load_summary(self.root_dir)

        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self._build_sidebar()
        self._build_main()
        self.show_page("responses")
        self.reload_config()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(120, self._poll)
        browser.frame_sink = lambda jpeg: self.events.put(("frame", jpeg))  # кадры браузера для превью
        browser.frame_wanted = lambda: self._frames_wanted  # окно свёрнуто — кадры не снимаем зря
        # мини-окно — заранее, пока программа простаивает. Только если его ещё не было: пропавшее мини-окно
        # пересоздавать молча нельзя — _poll должен заметить пропажу и вернуть окно программы
        self.after(2500, lambda: self.mini is None and self._ensure_mini())
        self.bind("<Unmap>", self._on_unmap, add="+")
        self.bind_all("<Control-KeyPress>", self._ctrl_key, add="+")
        self.pages["responses"].update_totals(self.summary)
        self.recent_history = recent_records(self.root_dir)  # последние вакансии из журнала откликов
        self.pages["responses"].recent.set_items(self._recent_items())
        try:
            validate_search_source(self.cfg)
        except ConfigError:
            self.after(400, self._first_run_hint)
        if "--updated" in sys.argv:
            self.after(1200, lambda: self.toast(f"Обновлено до версии {APP_VERSION}"))
        if is_frozen():  # остатки прошлого обновления — когда программа обновления точно закрылась
            threading.Thread(target=lambda: (time.sleep(20), updater.cleanup()), daemon=True).start()
        self.after(4000, self.check_updates)
        self.after(3000, self._schedule_tick)
        self.after(1500, lambda: self.set_tray(self.tray_wanted()))
        if sys.platform == "darwin":  # щелчок по значку в Dock — вернуть окно (из трея тоже)
            self.createcommand("::tk::mac::ReopenApplication", self.show_from_tray)

    # ---------- построение окна ----------

    def _build_sidebar(self) -> None:
        # меню — отдельная скруглённая панель с отступом от края окна
        bar = ctk.CTkFrame(self, width=236, corner_radius=18, fg_color=SIDEBAR_BG, bg_color=MAIN_BG)
        bar.grid(row=0, column=0, sticky="nsw", padx=(12, 0), pady=12)
        # ширина меню не зависит от надписей: длинное состояние («Браузер сейчас не открыт») раньше раздвигало
        # меню и сдвигало всю страницу
        bar.pack_propagate(False)
        self.sidebar = bar
        brand = ctk.CTkFrame(bar, fg_color="transparent")
        brand.pack(fill="x", padx=18, pady=(22, 22))
        ctk.CTkLabel(brand, text="hh", width=34, height=34, corner_radius=10, fg_color=ACCENT_FILL, text_color="#FFFFFF",
                     font=ctk.CTkFont(size=14, weight="bold")).pack(side="left")
        names = ctk.CTkFrame(brand, fg_color="transparent")
        names.pack(side="left", padx=(10, 0))
        ctk.CTkLabel(names, text=APP_NAME, text_color=TEXT, height=18, font=ctk.CTkFont(size=15, weight="bold")).pack(
            anchor="w")
        ctk.CTkLabel(names, text="автоотклики на hh.ru", text_color=MUTED, height=16,
                     font=ctk.CTkFont(size=12)).pack(anchor="w")

        self.nav: dict[str, ctk.CTkButton] = {}
        # значки нарисованы (theme.py), а не символами шрифта: одного размера и толщины; синие, у выбранного — белые
        self.nav_icons: dict[str, tuple[ctk.CTkImage, ctk.CTkImage]] = {}
        for key, name, text in (("responses", "send", "Отклики"), ("chats", "chat", "Чаты"),
                                ("stats", "chart", "Статистика"), ("analysis", "resume", "Анализ резюме"),
                                ("ai", "sparkle", "Проверка ИИ"),
                                ("settings", "gear", "Настройки"), ("journals", "journal", "Журналы")):
            self.nav_icons[key] = (icon(name, 18, ACCENT), icon(name, 18, "#FFFFFF"))
            button = ctk.CTkButton(bar, text=f"  {text}", image=self.nav_icons[key][0], compound="left", anchor="w",
                                   height=40, corner_radius=10, fg_color="transparent", text_color=TEXT,
                                   hover_color=NAV_HOVER, font=ctk.CTkFont(size=14),
                                   command=lambda k=key: self.show_page(k))
            button.pack(fill="x", padx=12, pady=1)
            self.nav[key] = button

        # Низ меню — состояние, оформление, обновление, версия — прижат к низу и важнее превью: в невысоком
        # окне прячется превью, а не версия со ссылкой (раньше между меню и низом стояла пустая рамка, которая
        # просила 200 точек высоты и выталкивала низ за край окна)
        foot = ctk.CTkFrame(bar, fg_color="transparent")
        foot.pack(side="bottom", fill="x")
        self.sidebar_foot = foot
        # что сейчас в окне браузера (сам браузер спрятан за краем экрана или свёрнут) — с первым кадром, над низом меню
        self.preview = BrowserPreview(bar, self)
        # «Автозапуск сегодня в 15:00» — видно с любой страницы; щелчок — к настройкам расписания
        self.schedule_label = ctk.CTkLabel(foot, text="", image=icon("clock", 14, MUTED), compound="left",
                                           text_color=MUTED, anchor="w", cursor="hand2", font=ctk.CTkFont(size=12))
        self.schedule_label.bind("<Button-1>", lambda _e: self._open_schedule_settings())
        # «Подъём резюме сегодня в 19:46» ([raising]); щелчок — к настройкам
        self.raise_label = ctk.CTkLabel(foot, text="", image=icon("up", 14, MUTED), compound="left",
                                        text_color=MUTED, anchor="w", cursor="hand2", font=ctk.CTkFont(size=12))
        self.raise_label.bind("<Button-1>", lambda _e: self._open_schedule_settings())
        # «★ Приглашение: …» — висит, пока не щёлкнете (откроет чаты hh в вашем браузере)
        self.invite_label = ctk.CTkLabel(foot, text="", text_color=GREEN, anchor="w", justify="left", wraplength=186,
                                         cursor="hand2", font=ctk.CTkFont(size=12, weight="bold"))
        self.invite_label.bind("<Button-1>", lambda _e: self._open_invitations())
        self.invitations: list[str] = []

        # длинное состояние переносится на вторую строку, а не уходит за край
        self.status = ctk.CTkLabel(foot, text="●  Готово", text_color=MUTED, anchor="w", justify="left",
                                   wraplength=186, font=ctk.CTkFont(size=14, weight="bold"))
        self.status.pack(fill="x", padx=22)
        self.status_detail = ctk.CTkLabel(foot, text="", text_color=MUTED, anchor="w", justify="left",
                                          wraplength=186, font=ctk.CTkFont(size=12))
        self.status_detail.pack(fill="x", padx=22, pady=(0, 16))

        ctk.CTkLabel(foot, text="Оформление", text_color=MUTED, anchor="w", font=ctk.CTkFont(size=12)).pack(
            fill="x", padx=22)
        current = next((k for k, v in APPEARANCE.items() if v == self.prefs.get("appearance", "system")), "Авто")
        # дорожка темнее обычной: на сером меню обычная почти не видна
        mode = Segments(foot, list(APPEARANCE), command=self._set_appearance, height=26, size=12, fill=True,
                        track=("#D8D8DE", "#2C2C2E"))
        mode.set(current)
        mode.pack(fill="x", padx=18, pady=(4, 12))
        # появляется, когда на GitHub вышла новая версия
        self._icon_download = icon("download", 16)  # свой значок: «⬇» есть не в каждом шрифте
        self._icon_restart = icon("restart", 16)
        self.update_btn = ctk.CTkButton(foot, text="", image=self._icon_download, compound="left", height=36,
                                        corner_radius=18, fg_color=GREEN_FILL, hover_color=GREEN_HOVER,
                                        text_color="#FFFFFF", text_color_disabled="#FFFFFF",
                                        font=ctk.CTkFont(size=13, weight="bold"), command=self._update_clicked)
        self.update_progress = ctk.CTkProgressBar(foot, height=4, corner_radius=2, progress_color=GREEN)
        about = ctk.CTkFrame(foot, fg_color="transparent")
        about.pack(fill="x", padx=22, pady=(0, 16))
        self._about = about
        ctk.CTkLabel(about, text=f"версия {APP_VERSION}", text_color=MUTED, font=ctk.CTkFont(size=11)).pack(side="left")
        github = ctk.CTkLabel(about, text="GitHub ↗", text_color=LINK, cursor="hand2",
                              font=ctk.CTkFont(size=11, underline=True))
        github.pack(side="left", padx=(10, 0))
        github.bind("<Button-1>", lambda _e: webbrowser.open(GITHUB_URL))
        github.bind("<Enter>", lambda _e: github.configure(text_color=ACCENT))
        github.bind("<Leave>", lambda _e: github.configure(text_color=LINK))
        for widget in (bar, foot):
            widget.bind("<Configure>", lambda _e: self.after_idle(self._fit_sidebar), add="+")

    def _fit_sidebar(self) -> None:
        """Превью браузера — между пунктами меню и низом, только если помещается целиком: в невысоком окне
        оно прячется (кадры по-прежнему в мини-окне), а состояние, оформление и версия остаются на месте."""
        if self.last_frame is None:  # кадров ещё не было — превью не нужно
            return
        try:
            last = self.nav["journals"]
            room = self.sidebar.winfo_height() - last.winfo_y() - last.winfo_height() -                 self.sidebar_foot.winfo_reqheight()
            need = self.preview.winfo_reqheight() + round(30 * ctk.ScalingTracker.get_widget_scaling(self))
        except tkinter.TclError:
            return
        fits = room >= need  # 14 — отступ под превью, остальное — хотя бы небольшой просвет над ним
        if fits and not self.preview.winfo_manager():
            self.preview.pack(side="bottom", fill="x", padx=22, pady=(0, 14))
        elif not fits and self.preview.winfo_manager():
            self.preview.pack_forget()

    def _build_main(self) -> None:
        main = ctk.CTkFrame(self, fg_color="transparent")
        main.grid(row=0, column=1, sticky="nsew", padx=32, pady=(28, 24))
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(1, weight=1)
        self.pages = {
            "responses": ResponsesPage(main, self),
            "chats": ChatsPage(main, self),
            "ai": AiTestPage(main, self),
            "settings": SettingsPage(main, self),
            "journals": JournalsPage(main, self),
            "stats": StatsPage(main, self),
            "analysis": AnalysisPage(main, self),
        }
        self.console = Console(main, self)
        self.main = main

    def show_page(self, key: str) -> None:
        # снимок окна поверх: пока новая страница собирается и дорисовывается под ним, не видно ни кусков
        # старой и новой страницы, ни белых и чёрных прямоугольников; потом снимок плавно растворяется
        with crossfade(self, PAGE_FADE), frozen(self.main, flush=True):
            for name, page in self.pages.items():
                if name != key:
                    page.grid_forget()
                self.nav[name].configure(fg_color=ACCENT_FILL if name == key else "transparent",
                                         hover_color=ACCENT_FILL if name == key else NAV_HOVER,
                                         text_color="#FFFFFF" if name == key else TEXT,
                                         image=self.nav_icons[name][name == key])
            page = self.pages[key]
            theme_switch.ensure(page)
            theme_switch.ensure(self.console)
            if key in ("responses", "chats"):
                page.grid(row=0, column=0, sticky="new")
                self.console.grid(row=1, column=0, sticky="nsew", pady=(18, 0))
            else:
                self.console.grid_forget()
                page.grid(row=0, column=0, rowspan=2, sticky="nsew")
            if key == "settings":
                page.load()
            elif key in ("journals", "ai", "stats", "analysis"):
                page.refresh()

    # ---------- настройки ----------

    def read_config_file(self, check_search_url: bool = True) -> Config:
        if not self.config_path.exists():
            if check_search_url:
                raise ConfigError("не указана ссылка поиска — откройте «Настройки»")
            return Config(search_url="")
        return load_config(self.config_path, check_search_url=check_search_url)

    def reload_config(self) -> None:
        before = self.cfg.schedule
        try:
            self.cfg = self.read_config_file(check_search_url=False)
        except ConfigError as e:
            messagebox.showerror(APP_NAME, f"Ошибка в config.toml: {e}")
            return
        if self.cfg.schedule != before:  # включили или поменяли время — уже прошедшее сегодня не запускаем
            self.schedule_since = datetime.now()
        self._keep_awake()
        self._show_next_run()
        self.pages["responses"].refresh_config(self.cfg)
        self.pages["chats"].refresh_config(self.cfg)
        self.pages["ai"].invalidate()

    def _keep_awake(self) -> None:
        """[schedule] keep_awake: пока приложение открыто и есть что запускать по времени — компьютер не засыпает
        (экран гаснет как обычно). Во время самой работы он не засыпает всегда (app._with_browser)."""
        cfg = self.cfg
        timed = cfg.schedule.enabled or cfg.raising.enabled or cfg.watch.invitations or cfg.dream.enabled
        power.set_held("расписание", cfg.schedule.keep_awake and timed)

    def _load_prefs(self) -> dict:
        try:
            return json.loads(self.prefs_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def save_prefs(self, **values) -> None:
        self.prefs.update(values)
        try:
            self.prefs_path.write_text(json.dumps(self.prefs, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def _windows_set_titlebar_color(self, color_mode: str) -> None:
        """customtkinter перекрашивает заголовок окна, пряча окно и показывая его снова: окно мигает и
        перерисовывается целиком — это и было «подвисание» при смене темы. Хватает перерисовать рамку."""
        if not getattr(self, "_window_exists", False):  # окно ещё не показано — как в customtkinter
            super()._windows_set_titlebar_color(color_mode)
            return
        set_titlebar_dark(self, color_mode.lower() == "dark")

    def _set_appearance(self, label: str) -> None:
        mode = APPEARANCE[label]
        ctk.set_appearance_mode(mode)  # журналы перекрашиваются сами (LogView._set_appearance_mode)
        self.save_prefs(appearance=mode)

    def _first_run_hint(self) -> None:
        messagebox.showinfo(APP_NAME, "Добро пожаловать!\n\nСначала укажите в «Настройках», где искать вакансии: "
                                      "ссылку hh.ru (из «Мои резюме» → «N подходящих вакансий») или поисковый "
                                      "запрос, — и нажмите «Сохранить».")
        self.show_page("settings")

    def reset_login(self) -> None:
        if self.worker and self.worker.is_alive():
            messagebox.showwarning(APP_NAME, "Сначала остановите текущую работу.")
            return
        profile = self.root_dir / self.cfg.browser.profile_dir
        if not messagebox.askyesno(APP_NAME, "Выйти из аккаунта hh?\n\nСохранённый вход удалится, "
                                             "при следующем запуске нужно будет войти заново.",
                                   yes="Выйти из аккаунта", no="Отмена", danger=True):
            return
        shutil.rmtree(profile, ignore_errors=True)
        self.toast("Вход сброшен")

    # ---------- обновление из релизов GitHub ----------

    UPDATE_RETRY = 3600  # с: автоматическая проверка не удалась (нет связи, лимит GitHub) — повтор через час

    def check_updates(self, manual: bool = False, retry: bool = False) -> None:
        """Есть ли новая версия на GitHub — в фоне; ответ придёт в _poll событием update_found.
        retry — повтор после неудачи (раз в 12 часов программа и так заглядывает сама)."""
        if not manual and not retry:  # пока программа открыта — заглядываем раз в 12 часов
            self.after(12 * 3600 * 1000, self.check_updates)
            if not self.prefs.get("check_updates", True):
                return
        if self.update_busy:
            return

        def work():
            try:
                self.events.put(("update_found", updater.check(), "", manual))
            except updater.UpdateError as e:
                self.events.put(("update_found", None, str(e), manual))

        threading.Thread(target=work, name="update-check", daemon=True).start()

    def _on_update_found(self, release: updater.Release | None, error: str, manual: bool) -> None:
        if release is not None and not self.update_busy and self.update_root is None:
            self.update_release = release
            self.update_btn.configure(text=self._update_text(*self._update_variants()), image=self._icon_download,
                                      state="normal")
            self.update_btn.pack(fill="x", padx=22, pady=(0, 10), before=self._about)
        if not manual:
            if error:  # не ждать 12 часов: связь или лимит GitHub через час, скорее всего, вернутся
                self.after(self.UPDATE_RETRY * 1000, lambda: self.check_updates(retry=True))
            return
        if error:
            messagebox.showwarning(APP_NAME, f"Не получилось проверить обновления: {error}")
        elif release is None:
            messagebox.showinfo(APP_NAME, f"У вас последняя версия\n\nСейчас установлена {APP_VERSION} — "
                                          "новее на GitHub пока нет.", kind="success")
        else:
            self._update_clicked()

    UPDATE_TEXT_ROOM = 230 - 2 * 22 - 40  # ширина меню без полей, значка и отступов кнопки

    def _update_text(self, *variants: str) -> str:
        """Первая подпись, которая целиком помещается в кнопку обновления (раньше «Обновить до 1.0.11-beta»
        и «Перезапустить и обновить» обрезались с обеих сторон)."""
        font = ctk.CTkFont(size=13, weight="bold")
        return next((text for text in variants if font.measure(text) <= self.UPDATE_TEXT_ROOM), variants[-1])

    def _update_variants(self) -> tuple[str, ...]:
        version = self.update_release.version if self.update_release else ""
        return f"Обновить до {version}", f"Обновить до {version.split('-')[0]}", "Обновить"

    def _update_clicked(self) -> None:
        release = self.update_release
        if release is None or self.update_busy:
            return
        if self.update_root is not None:
            self._restart_into_update()
            return
        reason = updater.can_install()
        if reason:
            hint = ("\n\nСкачайте архив со страницы релиза и распакуйте его поверх старой папки." if is_frozen()
                    else "")
            if messagebox.askyesno(APP_NAME, f"Обновить прямо из приложения не получится: {reason}.{hint}",
                                   title=f"Вышла версия {release.version}", yes="Открыть страницу релиза",
                                   no="Позже", kind="update"):
                webbrowser.open(release.page)
            return
        if not messagebox.ask_update(release.version, APP_VERSION, release.notes, release.size / 1024 / 1024,
                                     release.page):
            return
        self.update_busy = True
        self.update_btn.configure(state="disabled", text="Скачиваю…")
        self.update_progress.set(0)
        self.update_progress.pack(fill="x", padx=24, pady=(0, 10), before=self._about)

        def work():
            try:
                root = updater.download(release, lambda done, total: self.events.put(("update_progress", done, total)))
                self.events.put(("update_ready", root, ""))
            except updater.UpdateError as e:
                self.events.put(("update_ready", None, str(e)))

        threading.Thread(target=work, name="update-download", daemon=True).start()

    def _on_update_progress(self, done: int, total: int) -> None:
        text = f"{done * 100 // total}%" if total else f"{done / 1024 / 1024:.0f} МБ"
        self.update_btn.configure(text=f"Скачиваю… {text}")
        if total:
            self.update_progress.set(done / total)

    def _on_update_ready(self, root: Path | None, error: str) -> None:
        self.update_busy = False
        self.update_progress.pack_forget()
        if root is None:
            self.update_btn.configure(state="normal", text=self._update_text(*self._update_variants()))
            messagebox.showerror(APP_NAME, f"Обновление не скачалось: {error}")
            return
        self.update_root = root
        self.update_btn.configure(state="normal", text=self._update_text("Перезапустить и обновить", "Обновить сейчас"),
                                  image=self._icon_restart)
        if messagebox.askyesno(APP_NAME, "Приложение закроется на несколько секунд и откроется уже новой версией.",
                               title=f"Версия {self.update_release.version} скачана и проверена",
                               yes="Перезапустить сейчас", no="Позже", kind="update"):
            self._restart_into_update()

    def _restart_into_update(self) -> None:
        if self.worker and self.worker.is_alive():
            messagebox.showwarning(APP_NAME, "Идёт работа. Дождитесь конца или остановите её — после этого нажмите "
                                             f"«{self.update_btn.cget('text').strip()}».")
            return
        try:
            updater.launch(self.update_root)
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Не удалось запустить обновление: {e}")
            return
        self.destroy()  # новая версия ждёт, пока это окно закроется, и ставит себя на место старой

    # ---------- расписание ----------

    SCHEDULE_CATCH_UP = 3 * 3600  # запуск, отложенный из-за другой работы, догоняем в течение 3 часов

    def _schedule_tick(self) -> None:
        """Раз в 15 секунд: не пора ли запустить отклики по расписанию ([schedule])."""
        self.after(15_000, self._schedule_tick)
        self._show_next_run()
        if self.closing or self.worker and self.worker.is_alive():
            return  # идёт работа — запустим, когда она закончится
        due = self._due_slot(datetime.now()) if self.cfg.schedule.enabled else None
        if due is not None:
            self.schedule_since = due
            self.toast("Запуск по расписанию")
            self.start_responses(False, scheduled=True)
            return
        if time.time() >= self._raise_after:
            tasks = watch.due_tasks(self.root_dir, self.cfg)
            if tasks:
                self.start_background(tasks)

    def _due_slot(self, now: datetime) -> datetime | None:
        """Самое позднее время по расписанию между schedule_since и сейчас (не старше SCHEDULE_CATCH_UP)."""
        sched, due = self.cfg.schedule, None
        day = self.schedule_since.date()
        while day <= now.date():
            if str(day.isoweekday()) in sched.days:
                for hour, minute in sched.slots():
                    moment = datetime(day.year, day.month, day.day, hour, minute)
                    if self.schedule_since < moment <= now and (now - moment).total_seconds() <= self.SCHEDULE_CATCH_UP:
                        due = moment
            day += timedelta(days=1)
        return due

    def _next_slot(self, now: datetime) -> datetime | None:
        sched = self.cfg.schedule
        for offset in range(8):
            day = (now + timedelta(days=offset)).date()
            if str(day.isoweekday()) not in sched.days:
                continue
            for hour, minute in sched.slots():
                moment = datetime(day.year, day.month, day.day, hour, minute)
                if moment > now:
                    return moment
        return None

    def _show_next_run(self) -> None:
        """Строка в меню слева: когда следующий запуск по расписанию."""
        text = ""
        if self.cfg.schedule.enabled:
            now = datetime.now()
            if self.worker and self.worker.is_alive() and self._due_slot(now):
                text = "Автозапуск — после этой работы"
            else:
                moment = self._next_slot(now)
                if moment is not None:
                    days = (moment.date() - now.date()).days
                    when = ("сегодня" if days == 0 else "завтра" if days == 1
                            else WEEKDAYS[str(moment.isoweekday())].lower())
                    text = f"Автозапуск {when} в {moment:%H:%M}"
        now = datetime.now()
        self._show_line(self.schedule_label, text)
        self._show_line(self.raise_label, self._raise_text(now))
        self.pages["settings"].show_raise_info(self._raise_info(now))
        for task in ("invitations", "dream"):
            self.pages["settings"].show_watch_info(task, self._watch_info(task, now))

    def _show_line(self, label: ctk.CTkLabel, text: str) -> None:
        """Строка над состоянием в меню слева (автозапуск, подъём резюме): пусто — строки нет."""
        if text and label.cget("text") != f" {text}":
            label.configure(text=f" {text}")
        if bool(text) != bool(label.winfo_manager()):
            if text:
                label.pack(fill="x", padx=22, pady=(0, 8), before=self.status)
            else:
                label.pack_forget()

    def _raise_text(self, now: datetime) -> str:
        due = raising.next_due(self.root_dir, self.cfg)
        if due is None:
            return ""
        if self.running_kind == "raise" and "raise" in self._bg_tasks:
            return "Поднимаю резюме…"
        if due <= now:
            return "Подъём резюме — после этой работы" if self.worker and self.worker.is_alive() else \
                "Подъём резюме — сейчас"
        days = (due.date() - now.date()).days
        when = "сегодня" if days == 0 else "завтра" if days == 1 else f"{due:%d.%m}"
        return f"Подъём резюме {when} в {due:%H:%M}"

    def _raise_info(self, now: datetime) -> str:
        """Подпись у «Поднять сейчас» в настройках: когда поднималось и когда следующее."""
        last = raising.last_raised(self.root_dir)
        text = f"Последний раз поднято {last:%d.%m в %H:%M}." if last else "Ещё не поднималось."
        due = raising.next_due(self.root_dir, self.cfg)
        if due is not None:
            text += " Следующее — " + ("сейчас" if due <= now else f"{due:%d.%m в %H:%M}") + "."
        else:
            text += " Само не поднимается — включите галочку выше. «Поднять сейчас» работает и без неё."
        return text

    def _watch_info(self, task: str, now: datetime) -> str:
        """Подпись у «Проверить сейчас»: когда проверяли и когда следующая проверка."""
        last = watch.last_run(self.root_dir, task)
        text = f"Последняя проверка {last:%d.%m в %H:%M}." if last else "Ещё не проверялось."
        moment = watch.next_check(self.root_dir, self.cfg, task, now)
        if moment is not None:
            text += " Следующая — " + ("сейчас" if moment <= now else f"{moment:%d.%m в %H:%M}") + "."
        else:
            text += " Сама не идёт — включите выше и сохраните. «Проверить сейчас» работает и так."
        return text

    def _open_invitations(self) -> None:
        """Щелчок по «★ Приглашение»: чаты hh — в вашем обычном браузере; строка исчезает."""
        self.invitations.clear()
        self._show_line(self.invite_label, "")
        webbrowser.open(self.cfg.chats.url)

    def _on_invitation(self, text: str) -> None:
        """В журнале появилось «★ Приглашение: …» — строка в меню слева и звук."""
        self.invitations.append(text)
        line = f"★ {text}" if len(self.invitations) == 1 else f"★ Новых приглашений: {len(self.invitations)}"
        self.invite_label.configure(text=line)
        self._show_line(self.invite_label, line)
        self.bell()

    def _open_schedule_settings(self) -> None:
        self.show_page("settings")
        self.pages["settings"].show_tab("Расписание")

    # ---------- запуск и остановка ----------

    def start_responses(self, dry_run: bool, scheduled: bool = False) -> None:
        page: ResponsesPage = self.pages["responses"]
        cfg = self._config_for_run()
        if cfg is None:
            return
        if scheduled:  # без человека: лимит и прочее — из настроек, а не из полей на странице
            limit, start_page, retry = cfg.limits.max_responses, 1, False
        else:
            try:
                limit = int(page.limit.get()) if page.limit.get().strip() else cfg.limits.max_responses
                start_page = max(int(page.start_page.get() or 1), 1)
            except ValueError:
                messagebox.showerror(APP_NAME, "«Откликов» и «со страницы» должны быть числами")
                return
            retry = bool(page.retry.get())
        opts = RunOptions(dry_run=dry_run, limit=limit, start_page=start_page - 1, retry_skipped=retry)
        self.stats = Stats()
        self.run_limit = limit
        self.chain_chats = scheduled and cfg.schedule.chats_after
        page.update_stats(self.stats, limit)
        title = "Пробный прогон" if dry_run else "Автозапуск" if scheduled else "Отклики"
        self._start("responses", title, "run", lambda log_path: run_responses(cfg, opts, self.root_dir, self.stats,
                                                                               log_path))

    def start_chats(self, dry_run: bool) -> None:
        cfg = self._config_for_run(need_search_url=False)
        if cfg is None:
            return
        self.chat_stats = ChatStats()
        self.pages["chats"].update_stats(self.chat_stats)
        title = "Чаты: только отказы" if cfg.chats.mode == "rejections" else "Чаты"
        self._start("chats", title, "chats",
                    lambda log_path: run_chats(cfg, dry_run, self.root_dir, self.chat_stats, log_path))

    RAISE_RETRY = 1800  # с: подъём резюме не удался (нет входа, сбой) — следующая попытка не раньше

    def start_raise(self, manual: bool = False) -> None:
        """«Поднять сейчас» в настройках (и по таймеру, если пора только это)."""
        self.start_background(["raise"], manual=manual)

    def check_now(self, task: str) -> None:
        """«Проверить сейчас»: чаты (приглашения) или «компании мечты» — по сохранённым настройкам."""
        if task == "dream" and not self.cfg.dream.companies:
            messagebox.showinfo(APP_NAME, "Компании мечты не указаны\n\nВпишите ссылки на страницы компаний "
                                          "(hh.ru/employer/…) и нажмите «Сохранить».")
            return
        self.start_background([task], manual=True)

    def start_background(self, tasks: list[str], manual: bool = False) -> None:
        """Фоновая проверка — то, чему подошло время (или что нажали): подъём резюме, приглашения, компании мечты.
        Само — без окна входа: нет входа в hh — подождём, пока вы запустите отклики или чаты."""
        if self.worker and self.worker.is_alive():
            if manual:
                messagebox.showinfo(APP_NAME, "Сейчас идёт другая работа\n\nНажмите, когда она закончится: "
                                              "одновременно браузер работать не может.")
            return
        try:
            cfg = self.read_config_file(check_search_url=False)
        except ConfigError as e:
            if manual:
                messagebox.showwarning(APP_NAME, f"Проверьте настройки: {e}")
            return
        self.raise_result = {}
        self._bg_tasks = list(tasks)
        only_raise = tasks == ["raise"]
        self._start("raise", "Поднятие резюме" if only_raise else "Фоновая проверка", "raise" if only_raise else "watch",
                    lambda log_path: run_background(cfg, self.root_dir, log_path, self.raise_result, login=manual,
                                                    tasks=tasks, force_raise=manual and "raise" in tasks),
                    clear=False)

    def _config_for_run(self, need_search_url: bool = True) -> Config | None:
        try:
            return self.read_config_file(check_search_url=need_search_url)
        except ConfigError as e:
            messagebox.showwarning(APP_NAME, f"Проверьте настройки: {e}")
            self.show_page("settings")
            return None

    def _start(self, kind: str, title: str, log_name: str, job, clear: bool = True) -> None:
        """clear=False — журнал выполнения не очищать (короткий фоновый подъём резюме не стирает итоги
        прошлого запуска откликов)."""
        if self.worker and self.worker.is_alive():
            return
        control.reset()
        self.running_kind = kind
        self.running_title = title
        self.started_at = time.monotonic()
        if clear:
            self.console.clear()
        self._set_running(True)
        self._set_status(f"●  {title}", ACCENT, "запуск…")

        def work():
            code = EXIT_OK
            try:
                log_path = setup_logging(self.root_dir / "logs", verbose=True, name=log_name,
                                         extra_handlers=(self.log_handler,))
                self.last_log_path = log_path
                log.info(f"{APP_NAME} {APP_VERSION}: {title.lower()} • данные: {self.root_dir}")
                code = job(log_path)
            except Exception:
                log.error("Непредвиденная ошибка:\n" + traceback.format_exc())
                code = 1
            finally:
                self.events.put(("done", kind, code))

        self.worker = threading.Thread(target=work, name="worker", daemon=True)
        self.worker.start()

    STOP_CLOSE_AFTER = 6.0  # с: шаг не закончился — закрыть окно браузера (его ожидания оборвутся сразу)
    STOP_CLOSE_STARTING = 1.0  # с: то же, пока браузер запускается и идут проверки, — там обрывать нечего
    STOP_KILL_AFTER = 8.0  # с: и это не помогло — завершить процессы браузера и драйвера этого запуска
    STOP_KILL_AGAIN = 3.0  # с: окна ещё нет (браузер запускается) или работа всё не заканчивается — снова
    STOP_QUIET = 300  # с: после «Остановить» фоновая проверка сама браузер не открывает

    def stop(self) -> None:
        """«Остановить»: работа заканчивается в ближайшей паузе. Если шаг затянулся (страница грузится до 45 с,
        hh не отвечает) — закрываем браузер, а если и он завис — завершаем его процессы. Раньше ждали шага
        до конца, и казалось, что всё зависло. Пока работа не началась (запуск браузера, вход), браузер
        закрывается почти сразу: раньше «Запустить» и тут же «Остановить» ждали, пока откроется hh."""
        if self.worker and self.worker.is_alive():
            control.request_stop()
            control.resume()  # стоявшая на паузе работа сразу увидит остановку
            self._set_running(True)
            self._set_status("●  Останавливаюсь…", AMBER, "дождитесь завершения шага")
            for page in (self.pages["responses"], self.pages["chats"], self.pages["analysis"]):
                set_stop_enabled(page.stop_btn, False)
            worker = self.worker
            wait = self.STOP_CLOSE_STARTING if control.starting() else self.STOP_CLOSE_AFTER
            self.after(round(wait * 1000), self._stop_escalate, worker, 1)

    def _stop_escalate(self, worker: threading.Thread, stage: int) -> None:
        if worker is not self.worker or not worker.is_alive():
            return  # уже остановилось (или это прошлый запуск)
        if stage == 1:
            closed = browser_window.close()
            self._set_status("●  Останавливаюсь…", AMBER, "шаг затянулся — закрываю браузер")
            # окна нет — браузер ещё запускается (или он без окна), а при запуске закрытое окно могло и не
            # отпустить его (Playwright ещё ждал браузер): долго ждать нечего
            wait = self.STOP_KILL_AFTER if closed and not control.starting() else self.STOP_KILL_AGAIN
            self.after(round(wait * 1000), self._stop_escalate, worker, 2)
        else:
            # и процессы, появившиеся после «Остановить»: браузер, который как раз запускался, записан не был
            browser.finish_processes(everything=True)
            self._set_status("●  Останавливаюсь…", AMBER, "браузер не закрывался — завершил его")
            self.after(round(self.STOP_KILL_AGAIN * 1000), self._stop_escalate, worker, 2)

    def pause(self) -> None:
        """«Пауза»: работа встанет в ближайшей паузе между шагами (начатая вакансия доделывается), браузер
        остаётся открытым. «Продолжить» — дальше с того же места, «Остановить» — закончить."""
        if self.worker and self.worker.is_alive() and not control.paused() and not control.stop_requested():
            control.request_pause()
            self._set_running(True)
            self._set_status("●  Пауза", AMBER, "ставлю на паузу — дождусь конца шага")

    def resume(self) -> None:
        if control.paused() and not control.stop_requested():
            control.resume()
            self._set_running(True)
            self._set_status(f"●  {self.running_title}", ACCENT)

    def _set_running(self, running: bool) -> None:
        self.pages["responses"].set_running(running)
        self.pages["chats"].set_running(running)
        self.pages["ai"].set_running(running)
        self.pages["analysis"].set_running(running)
        if self.tray is not None:
            self.tray.refresh()

    def _recent_items(self) -> list[dict]:
        """Последние вакансии для окошка на «Откликах»: этого запуска (с пропущенными фильтрами) и из журнала."""
        live = list(reversed(self.stats.recent))
        ids = {item["id"] for item in live}
        return (live + [item for item in self.recent_history if item["id"] not in ids])[:RECENT_ROWS]

    def _set_status(self, text: str, color, detail: str = "") -> None:
        self.status.configure(text=text, text_color=color)
        self.status_detail.configure(text=detail)

    def _finish(self, kind: str, code: int) -> None:
        self._set_running(False)
        self.running_kind = None
        self.waiting_captcha = False
        self.summary = load_summary(self.root_dir)
        self.pages["responses"].update_totals(self.summary)
        self.recent_history = recent_records(self.root_dir)
        self.pages["responses"].recent.set_items(self._recent_items())
        minutes, seconds = divmod(int(time.monotonic() - self.started_at), 60)
        if kind == "responses":
            summary = f"отправлено {self.stats.applied}, пропущено {sum(self.stats.skipped.values())}, " \
                      f"ошибок {self.stats.failed}"
        elif kind == "raise":
            result = self.raise_result or {}
            parts = []
            if result.get("raise") is not None:
                parts.append(result["raise"].summary())
            if "invitations" in result:
                found = result["invitations"]
                parts.append(f"новых приглашений: {len(found)}" if found else "новых приглашений нет")
            if "dream" in result:
                parts.append(f"компании мечты: отправлено {result['dream'].applied}")
            summary = ", ".join(parts) or ("делать ничего не пришлось" if code == EXIT_OK
                                           else result.get("error") or "подробности — в «Журналах»")
            if code != EXIT_OK:  # нет входа или сбой — не пытаться каждые 15 секунд
                self._raise_after = time.time() + self.RAISE_RETRY
        elif kind == "resume":
            summary = "резюме загружено" if code == EXIT_OK else "резюме не загружено — см. «Журналы»"
            self.pages["ai"].invalidate()
            self.pages["ai"].refresh()
            self.pages["ai"].view.append(f"  {summary}", "ok" if code == EXIT_OK else "error")
            self.pages["analysis"].on_hh_resume(code)
        elif kind == "resumes":
            summary = "список резюме загружен" if code == EXIT_OK else "список резюме не загрузился — см. «Журналы»"
            self.pages["settings"].on_resumes_listed(code)
        elif kind == "market":
            result = self.market_result
            summary = f"просмотрено вакансий {result.get('seen', 0)}, новых {result.get('added', 0)}"
            self.pages["analysis"].on_scan_done(code)
        else:
            summary = (f"прочитано отказов {self.chat_stats.opened}, ответов ИИ {self.chat_stats.answered}, "
                       f"ждут вас {len(self.chat_stats.other_unread)}")
        if code == EXIT_OK:
            self._set_status("●  Готово", GREEN, f"{summary} • {minutes} мин {seconds} с")
        elif code == EXIT_STOPPED:
            self._set_status("●  Остановлено", AMBER, summary)
        elif kind == "raise":  # фоновая проверка: причина видна сразу («нет входа в hh …»)
            self._set_status("●  Резюме не поднято" if self._bg_tasks == ["raise"] else "●  Фоновая проверка не прошла",
                             AMBER, summary)
        else:
            self._set_status("●  Остановлено с ошибкой", RED, "подробности в журнале")
        if kind not in ("raise", "market", "resumes"):  # проверка рынка, список резюме — не запуск откликов
            self.pages["responses"].current.configure(text=f"Последний запуск: {summary}")
        # следом за работой может быть запуск чатов по расписанию — подъём резюме его не опередит
        self._raise_after = max(self._raise_after, time.time() + 10)
        if code == EXIT_STOPPED and control.user_stopped():
            # остановили сами — фоновая проверка не открывает браузер снова через 10 секунд
            self._raise_after = max(self._raise_after, time.time() + self.STOP_QUIET)
        if self.pages["stats"].winfo_ismapped():  # статистику смотрят прямо сейчас — с итогами этого запуска
            self.pages["stats"].refresh()
        if kind != "market" and self.pages["analysis"].winfo_ismapped():  # во время работы анализ не пересчитывался
            self.pages["analysis"].refresh()
        if self.closing:
            self.destroy()
            return
        if kind == "responses" and self.chain_chats:  # по расписанию: следом — чаты (если отклики не остановили)
            self.chain_chats = False
            if code != EXIT_STOPPED:
                self.after(3000, lambda: self.start_chats(False))
        self._show_next_run()
        if kind in ("responses", "chats") and not self.prefs.get("notify_asked"):
            title = "Отклики" if kind == "responses" else "Чаты"
            self.after(400, lambda: self._ask_notify(f"{title}: {summary}"))

    def _ask_notify(self, summary: str) -> None:
        """Один раз спрашиваем, можно ли показывать уведомление по итогам. Без согласия ничего не шлём."""
        self.save_prefs(notify_asked=True)
        if self.cfg.notify.desktop or self.cfg.notify.telegram:
            return
        if not messagebox.askyesno(APP_NAME, "Показывать уведомление, когда запуск закончился?\n\n"
                                             "Например: «Отправлено 14, пропущено 161, ошибок 0». "
                                             "Изменить можно в «Настройки» → «Уведомления по итогам».",
                                   yes="Показывать", no="Не нужно", kind="info"):
            return
        try:
            cfg = self.read_config_file(check_search_url=False)
            cfg.notify.desktop = True
            save_config(cfg, self.config_path)
        except ConfigError as e:
            messagebox.showerror(APP_NAME, f"Не сохранено: {e}")
            return
        self.reload_config()
        from ..core import notify

        threading.Thread(target=lambda: notify.desktop(APP_NAME, summary), daemon=True).start()

    def _poll(self) -> None:
        """Раз в 120 мс (без работы — раз в 250 мс) забирает записи лога и события из рабочего потока."""
        handled = 0
        try:
            for _ in range(400):
                if self.destroyed:
                    # окно закрыл обработчик события («Перезапустить и обновить» → новая версия): дальше
                    # ни событий, ни виджетов — раньше здесь была ошибка «application has been destroyed»
                    return
                event = self.events.get_nowait()
                handled += 1
                if event[0] == "log":
                    _, levelno, text = event
                    self.console.add(levelno, text)
                    if "▶" in text and self.running_kind == "responses":
                        self.pages["responses"].current.configure(text=text.split("▶", 1)[1].strip())
                    if "показал капчу" in text and self.running_kind:  # ждём человека — видно и в меню слева
                        self.waiting_captcha = True
                        # окно спрятано и само не выйдет ([browser] show_on_captcha) — подсказать, где открыть
                        where = "в браузере («Показать» у превью)" if "откройте браузер" in text else "в окне браузера"
                        self.captcha_where = f"{where} или ответом боту в Telegram" if "Telegram" in text else where
                        self._set_status("●  Нужна капча", AMBER, f"решите её {self.captcha_where}")
                        self.bell()
                    if "★ Приглашение:" in text:
                        self._on_invitation(text.split("★", 1)[1].strip())
                    elif "капча пройдена" in text and self.waiting_captcha:
                        self.waiting_captcha = False
                        title = {"responses": "Отклики", "market": "Проверка рынка"}.get(self.running_kind, "Чаты")
                        self._set_status(f"●  {title}", ACCENT)
                elif event[0] == "ai_pg":
                    self.pages["ai"].on_result(event[1], event[2])
                elif event[0] == "analysis":
                    self.pages["analysis"].on_report(*event[1:])
                elif event[0] == "analysis_ai":
                    self.pages["analysis"].on_ai(*event[1:])
                elif event[0] == "ai_test":
                    self.pages["settings"]._ai_tested(event[1], event[2])
                elif event[0] == "ai_filter_test":
                    self.pages["settings"]._vacancy_filter_tested(event[1], event[2])
                elif event[0] == "chat_wait":
                    self.pages["settings"]._chat_waiting(*event[1:])
                elif event[0] == "chat_found":
                    self.pages["settings"]._chat_found(event[1], event[2])
                elif event[0] == "done":
                    self._finish(event[1], event[2])
                elif event[0] == "frame":
                    self._on_frame(event[1])
                elif event[0] == "update_found":
                    self._on_update_found(*event[1:])
                elif event[0] == "update_progress":
                    self._on_update_progress(*event[1:])
                elif event[0] == "update_ready":
                    self._on_update_ready(*event[1:])
                elif event[0] == "tray":
                    self._on_tray(event[1])
        except queue.Empty:
            pass
        if self.destroyed:
            return
        if self.running_kind == "responses":
            self.pages["responses"].update_stats(self.stats, self.run_limit)
            self.pages["responses"].update_totals(self.summary, self.stats.applied)
            self.pages["responses"].recent.set_items(self._recent_items())
        elif self.running_kind == "market":
            self.pages["analysis"].show_progress(self.market_result)
        elif self.running_kind == "chats":
            self.pages["chats"].update_stats(self.chat_stats)
        if self.running_kind and not control.stop_requested():
            minutes, seconds = divmod(int(time.monotonic() - self.started_at), 60)
            what = (f"решите капчу {self.captcha_where} • " if self.waiting_captcha else
                    ("на паузе • " if control.holding() else "ставлю на паузу — дождусь конца шага • ")
                    if control.paused() else "идёт ")
            self.status_detail.configure(text=f"{what}{minutes:02d}:{seconds:02d}")
        if self.running_kind and time.monotonic() - self._browser_check > 0.4:
            self._browser_check = time.monotonic()
            self._watch_browser()
        self._poll_count += 1
        if self.tray is not None and self._poll_count % 8 == 0:
            self.tray.set_tip(self._tray_tip())
        if self.mini is not None and not self.mini.winfo_exists():  # мини-окно пропало — вернуть окно программы
            self.mini = None
            if self.mini_mode:
                self.mini_mode = False
                self._reveal()
        if (self.mini_mode and self.mini is not None and self._poll_count % 3 == 0  # мини-окну хватает 3 раз в с
                and not self.mini.minimized()):
            self.mini.refresh()
        self._frames_wanted = (self.mini.visible and not self.mini.minimized()) if self.mini_mode and self.mini \
            else self.state() == "normal"
        self.after(120 if self.running_kind or handled else 250, self._poll)  # без работы — реже, незаметно

    # ---------- окно браузера и мини-окно ----------

    def _hwnd(self) -> int | None:
        try:
            return int(self.wm_frame(), 16)
        except (tkinter.TclError, ValueError):
            return None

    def _on_frame(self, jpeg: bytes) -> None:
        self.last_frame = jpeg
        self.preview.set_frame(jpeg)
        if not self.preview.winfo_manager():
            self._fit_sidebar()
        if self.mini is not None:
            self.mini.set_frame(jpeg)

    def _watch_browser(self) -> None:
        """Во время работы: спрятанное окно браузера открыли значком на панели задач — вывести на экран.
        macOS, Linux: «Показать» и «Спрятать» выполняет рабочий поток в ближайшей паузе (с Playwright — только
        из его потока), а до тех пор превью уже показывает, что попросили."""
        if browser_window.opened_by_user():
            browser_window.show(near=self._hwnd())
        hwnd = browser_window.find()
        self.preview.set_state(browser_window.is_hidden(hwnd) if hwnd else None)

    def show_browser(self) -> None:
        if browser_window.find():
            browser_window.show(near=self._hwnd())
            self.preview.set_state(False)
        else:
            self.toast("Браузер не открыт")

    def toggle_browser(self) -> None:
        hwnd = browser_window.find()
        if not hwnd:
            self.toast("Браузер не открыт")
            return
        if browser_window.is_hidden(hwnd):
            browser_window.show(near=self._hwnd())
        elif not browser_window.hide():
            self.toast("Спрятать окно браузера не получилось")
        self.preview.set_state(browser_window.is_hidden(hwnd))

    FULL_ALPHA = 0.999  # непрозрачность окна после плавного появления (1.0 Tk перерисовал бы окно ещё раз)
    REVEAL_STEPS = 9  # шаги появления окна по 14 мс

    def _ensure_mini(self) -> MiniWindow:
        if self.mini is None or not self.mini.winfo_exists():
            self.mini = MiniWindow(self)
        return self.mini

    def to_mini(self) -> None:
        """Окно программы прячется, в углу экрана — мини-окно с состоянием работы."""
        if self.mini_mode:
            return
        self.mini_mode = True
        mini = self._ensure_mini()
        if self.last_frame and mini._photo is None:
            mini.set_frame(self.last_frame)
        mini.show()
        self.withdraw()

    def from_mini(self) -> None:
        """Обратно в окно программы: мини-окно растворяется, окно программы плавно проявляется."""
        self.mini_mode = False
        if self.mini is not None and self.mini.visible:
            self.mini.hide()
        self._reveal()

    def _reveal(self) -> None:
        """Показать окно программы невидимым, дать ему дорисоваться целиком и только потом плавно проявить —
        иначе сотни элементов появлялись на глазах по кускам («пролагивает» при разворачивании)."""
        try:
            self.attributes("-alpha", 0.0)
        except tkinter.TclError:
            pass
        self.deiconify()
        if self.state() != "normal":  # после «свернуть → мини-окно» Windows помнит окно свёрнутым
            self.state("normal")
        self.update_idletasks()
        flush_paint(self)
        self.lift()
        self.focus_force()
        target = self.FULL_ALPHA

        def step(i: int) -> None:
            t = i / self.REVEAL_STEPS
            try:
                self.attributes("-alpha", target * t * t * (3 - 2 * t))
            except tkinter.TclError:
                return
            if i < self.REVEAL_STEPS:
                self.after(14, step, i + 1)

        step(1)

    def _on_unmap(self, event) -> None:
        """Свернули окно: пока идёт работа — мини-окно в углу (если так настроено), иначе — в трей (если он
        включён). Без трея — на панель задач, как раньше."""
        if event.widget is not self or self.mini_mode or self.state() != "iconic":
            return
        if self.running_kind and self.prefs.get("mini_on_minimize", True):
            self.after(10, self._minimize_to_mini)
        elif self.tray is not None:
            self.after(10, self._minimize_to_tray)

    def _minimize_to_mini(self) -> None:
        """Свёрнутое окно Windows держит в стороне (-32000); если спрятать его прямо таким, при разворачивании
        Windows считает, что окно переезжает на монитор с другим масштабом, и растягивает рамку в 2,5 раза —
        «после разворачивания всё багается». Поэтому сначала невидимо возвращаем обычное окно, потом прячем."""
        if self.mini_mode or self.state() != "iconic":
            return
        try:
            self.attributes("-alpha", 0.0)
        except tkinter.TclError:
            pass
        self.state("normal")
        self.update_idletasks()
        self.to_mini()

    # ---------- значок в трее ----------

    def tray_wanted(self) -> bool:
        return tray_icon.available() and self.prefs.get("tray", True)

    def set_tray(self, on: bool) -> None:
        """Включить или убрать значок в трее («Настройки» → «Прочее» → «Сворачивать в трей»)."""
        if self.destroyed:
            return
        if on and self.tray is None and tray_icon.available():
            tray = tray_icon.Tray(self.events, lambda: bool(self.running_kind))
            if tray.start():
                self.tray = tray
        elif not on and self.tray is not None:
            self.tray.stop()
            self.tray = None
            # окно (или мини-окно) было в трее — без значка его иначе не вернуть
            if self.mini_mode and self.mini is not None and not self.mini.visible:
                self.from_mini()
            elif self.state() == "withdrawn" and not self.mini_mode:
                self._reveal()

    def _minimize_to_tray(self) -> None:
        """Окно — в трей. Как и с мини-окном: сначала невидимо вернуть обычное окно, потом спрятать — иначе
        Windows при разворачивании искажает размер рамки."""
        if self.mini_mode or self.tray is None or self.state() != "iconic":
            return
        try:
            self.attributes("-alpha", 0.0)
        except tkinter.TclError:
            pass
        self.state("normal")
        self.update_idletasks()
        self.withdraw()
        try:
            self.attributes("-alpha", self.FULL_ALPHA)
        except tkinter.TclError:
            pass
        if not self.prefs.get("tray_hint_shown"):
            self.save_prefs(tray_hint_shown=True)
            self.tray.notify(f"Программа свернулась {tray_icon.PLACE}: расписание и отклики идут как обычно. "
                             "Щелчок по значку — открыть окно")

    def mini_to_tray(self) -> None:
        """«—» у мини-окна при включённом трее: мини-окно тоже уходит в трей."""
        if self.mini is not None and self.mini.visible:
            self.mini.hide()

    def show_from_tray(self) -> None:
        if self.mini_mode:
            self.from_mini()
        elif self.state() in ("withdrawn", "iconic"):
            self._reveal()
        else:
            self.lift()
            self.focus_force()

    def _on_tray(self, action: str) -> None:
        if self.destroyed:
            return
        if action == "open":
            self.show_from_tray()
        elif action == "start":
            if not (self.worker and self.worker.is_alive()):
                self.start_responses(False)
                if not (self.worker and self.worker.is_alive()):
                    self.show_from_tray()  # не запустилось (ошибка в настройках) — показать, что не так
        elif action == "stop":
            self.stop()
        elif action == "browser":
            self.show_browser()
        elif action == "quit":
            if self.worker and self.worker.is_alive():
                self.show_from_tray()  # спросит «остановить и закрыть?» — в окне программы
            self.on_close()

    def _tray_tip(self) -> str:
        status = self.status.cget("text").replace("●", "").strip()
        detail = self.status_detail.cget("text").strip()
        return f"{APP_NAME}\n{status}" + (f" • {detail}" if detail else "")

    def _ctrl_key(self, event) -> None:
        key = (event.keysym or "").lower()
        if event.keycode == 77 or key in ("m", "cyrillic_softsign"):  # Ctrl+M (Ctrl+Ь)
            self.from_mini() if self.mini_mode else self.to_mini()
        elif ((sys.platform == "win32" and event.keycode == 70) or key in ("f", "cyrillic_a")) \
                and self.pages["settings"].winfo_ismapped():
            self.pages["settings"].focus_search()  # Ctrl+F (Ctrl+А) — поиск по настройкам

    def report_callback_exception(self, exc, value, tb) -> None:
        """Ошибка в окне программы: в logs/crash.log, человеку — одно сообщение за сеанс; работа продолжается."""
        path = record_crash(self.root_dir, "ошибка в окне программы", exc, value, tb)
        if self.destroyed:  # окно уже закрыто (перезапуск в обновление, выход) — только в журнал сбоев
            return
        if not self._crash_shown:
            self._crash_shown = True
            messagebox.showerror(APP_NAME, f"В окне программы произошла ошибка: {value}\n\nРабота продолжается. "
                                           f"Подробности — в {path}; если повторится, пришлите этот файл.")

    def toast(self, text: str) -> None:
        self._set_status(f"●  {text}", GREEN)
        self.after(4000, lambda: self.running_kind or self._set_status("●  Готово", MUTED))

    destroyed = False  # окно программы закрыто (destroy): таймерам и обработчикам больше нечего обновлять

    def destroy(self) -> None:
        self.destroyed = True
        if self.tray is not None:
            self.tray.stop()
            self.tray = None
        power.release("расписание")
        super().destroy()

    def on_close(self) -> None:
        """Крестик окна программы или «Закрыть окно» у мини-окна на панели задач."""
        if self.worker and self.worker.is_alive():
            if self.mini_mode:  # вопрос «остановить?» — в окне программы
                self.from_mini()
            if not messagebox.askyesno(APP_NAME, "Идёт работа. Остановить и закрыть приложение?\n\nТекущий "
                                                 "шаг доделается, итоги сохранятся.", yes="Остановить и закрыть",
                                       no="Продолжить работу", kind="warning"):
                return
            self.closing = True
            self.stop()
            # если шаг завис — через 25 с закрываемся принудительно
            self.after(25_000, force_exit)
            return
        self.destroy()


def force_exit() -> None:
    """Жёсткий выход, когда рабочий шаг завис. os._exit пропускает уборку — поэтому сами закрываем
    браузер с драйвером Playwright (node.exe → chrome) и Ollama, если её запускали мы."""
    try:
        shutdown_ollama()
        if sys.platform == "win32":
            for pid in _child_pids({"node.exe", "ollama.exe"}):
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:  # macOS / Linux: драйвер node и его браузер — всё дерево наших дочерних процессов
            _kill_tree_posix(os.getpid(), include_self=False)
    finally:
        os._exit(0)


def _kill_tree_posix(pid: int, include_self: bool = True) -> None:
    import signal

    try:
        children = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()
    except OSError:
        children = []
    for child in children:
        _kill_tree_posix(int(child))
    if include_self:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _child_pids(names: set[str]) -> list[int]:
    """PID прямых дочерних процессов с такими именами (Windows; Excel и проводник, открытые из приложения, не трогаем)."""
    if sys.platform != "win32":
        return []
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    kernel = ctypes.windll.kernel32
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snapshot = kernel.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == wintypes.HANDLE(-1).value:
        return []
    me, found = os.getpid(), []
    entry = Entry()
    entry.dwSize = ctypes.sizeof(Entry)
    try:
        ok = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            if entry.th32ParentProcessID == me and entry.szExeFile.lower() in names:
                found.append(entry.th32ProcessID)
            ok = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(wintypes.HANDLE(snapshot))
    return found


def self_test() -> int:
    """HH-Auto-Response.exe --self-test: запускает драйвер Playwright и браузер без окна, итог — в logs/self_test.txt."""
    from playwright.sync_api import sync_playwright

    out = app_root() / "logs" / "self_test.txt"
    out.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{APP_NAME} {APP_VERSION}, данные: {app_root()}"]
    code = 1
    try:
        with sync_playwright() as pw:
            for channel in ("chrome", "msedge", ""):  # "" — встроенный Chromium Playwright (Linux, Docker)
                try:
                    browser = pw.chromium.launch(channel=channel or None, headless=True)
                    page = browser.new_page()
                    page.set_content("<title>ok</title>")
                    lines.append(f"{channel or 'chromium'}: OK (версия {browser.version}, страница: {page.title()})")
                    browser.close()
                    code = 0
                except Exception as e:
                    lines.append(f"{channel or 'chromium'}: нет ({(str(e).splitlines() or [''])[0]})")
    except Exception:
        lines.append("драйвер Playwright не запустился:\n" + traceback.format_exc())
    try:  # Excel-отчёт (openpyxl внутри сборки)
        from ..reports.excel import build_workbook
        from ..reports.results import Summary

        build_workbook([], Summary()).save(out.with_name("self_test.xlsx"))
        lines.append("Excel-отчёт: OK")
    except Exception as e:
        lines.append(f"Excel-отчёт: ОШИБКА ({e})")
        code = 1
    lines.append("ИТОГ: " + ("всё работает" if code == 0 else "ОШИБКА — см. строки выше"))
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return code


def main() -> None:
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    if "--apply-update" in sys.argv:  # запущены из скачанного обновления — ставим себя на место старой версии
        sys.exit(updater.run_apply(sys.argv))
    if sys.platform == "win32":
        try:  # своя иконка на панели задач вместо иконки Python
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("HH-Auto-Response")
        except Exception:
            pass
    try:
        app = App()
    except Exception:  # окно не открылось (например, «... does not exist») — объяснить и сохранить подробности
        path = record_crash(app_root(), "программа не запустилась", *sys.exc_info())
        _native_error(f"Программа не запустилась: {sys.exc_info()[1]}\n\nЗапустите её ещё раз. Если повторится — "
                      f"пришлите файл {path}")
        sys.exit(1)
    app.mainloop()


def _quiet_timers() -> None:
    """Таймеры customtkinter будят программу десятки раз в секунду, даже когда она ничего не делает:
    смена темы Windows — 33 раза в секунду, масштаб монитора — 10, полосы прокрутки всех многострочных полей,
    даже спрятанных, — по 5 на каждое. Реже — незаметно для глаза, а процессор простаивает."""
    from customtkinter.windows.widgets.appearance_mode.appearance_mode_tracker import AppearanceModeTracker
    from customtkinter.windows.widgets.scaling.scaling_tracker import ScalingTracker

    AppearanceModeTracker.update_loop_interval = 250
    ScalingTracker.update_loop_interval = 300
    if getattr(ctk.CTkTextbox, "_hh_quiet", False):
        return
    original = ctk.CTkTextbox._check_if_scrollbars_needed

    def check(self, event=None, continue_loop: bool = False):
        if continue_loop and event is None:
            try:
                hidden = not self.winfo_ismapped()
            except tkinter.TclError:
                return
            if hidden:  # спрятанному полю полосы прокрутки не нужны — проверим, когда покажут
                self.after(self._scrollbar_update_time, lambda: self._check_if_scrollbars_needed(continue_loop=True))
                return
        original(self, event, continue_loop)

    ctk.CTkTextbox._check_if_scrollbars_needed = check
    ctk.CTkTextbox._hh_quiet = True


def record_crash(root: Path, title: str, exc, value, tb) -> Path:
    """Сбой — в logs/crash.log (дописывается): когда, версия, что случилось, полная трассировка."""
    path = root / "logs" / "crash.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as file:
            file.write(f"===== {datetime.now():%Y-%m-%d %H:%M:%S} {APP_NAME} {APP_VERSION}: {title}\n")
            file.write("".join(traceback.format_exception(exc, value, tb)) + "\n")
    except OSError:
        pass
    return path


def _native_error(text: str) -> None:
    """Сообщение без Tk (он мог и не запуститься)."""
    if sys.platform == "win32":
        try:
            ctypes.windll.user32.MessageBoxW(None, text, APP_NAME, 0x10)
            return
        except Exception:
            pass
    print(text, file=sys.stderr)
