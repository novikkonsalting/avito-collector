from __future__ import annotations

import json
import os
import queue
import re
import sqlite3
import subprocess
import sys
import threading
import traceback
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tkinter import (
    BOTH,
    END,
    LEFT,
    INSERT,
    Menu,
    RIGHT,
    X,
    Y,
    BooleanVar,
    IntVar,
    StringVar,
    Text,
    Tk,
    Toplevel,
    filedialog,
    messagebox,
)
from tkinter import ttk
from tkinter.scrolledtext import ScrolledText

from . import BUILD_ID, DB_SCHEMA_VERSION, EXTRACTION_SEMANTIC_VERSION, __version__
from .config import CollectorConfig, load_config


APP_TITLE = "Avito Competitor Intelligence Collector"
APP_BG = "#f5f6f8"
CARD_BG = "#ffffff"
TEXT = "#18212f"
MUTED = "#667085"
PRIMARY = "#3056d3"
PRIMARY_DARK = "#2445ad"
SUCCESS = "#16794b"
WARNING = "#a66200"
DANGER = "#b42318"
BORDER = "#d9dee7"


CONTOUR_LABELS = {
    "PROFILE": "Профиль продавца",
    "CATALOG": "Каталог объявлений",
    "DETAILS": "Подробные объявления",
    "REVIEWS": "Отзывы",
    "VISUAL": "Визуальные материалы",
    "EXPORT": "Формирование отчёта",
}

STATE_LABELS = {
    "COMPLETE": "Готово",
    "PARTIAL": "Частично",
    "UNKNOWN": "Не подтверждено",
    "FAILED": "Ошибка",
    "NOT_REQUESTED": "Не запрашивалось",
}


@dataclass
class RunChoice:
    label: str
    run_id: str
    seller_name: str
    seller_url: str
    status: str
    started_at: str


@dataclass
class RunSummary:
    run_id: str
    seller_name: str
    seller_url: str
    status: str
    started_at: str
    finished_at: str | None
    pack_valid: bool | None
    research_ready: bool | None
    contour_states: dict[str, str]
    run_dir: Path


def project_root() -> Path:
    here = Path(__file__).resolve()
    candidate = here.parents[2]
    if (candidate / "pyproject.toml").exists():
        return candidate
    return Path.cwd().resolve()


def cli_python_executable() -> str:
    exe = Path(sys.executable)
    if os.name == "nt" and exe.name.lower() == "pythonw.exe":
        console_exe = exe.with_name("python.exe")
        if console_exe.exists():
            return str(console_exe)
    return str(exe)


def build_collect_command(
    python_exe: str,
    seller_url: str,
    config_path: str,
    details_mode: str,
    details_n: int,
) -> list[str]:
    cmd = [
        python_exe,
        "-m",
        "avito_collector.cli",
        "collect",
        seller_url,
        "--config",
        config_path,
        "--details",
        details_mode,
    ]
    if details_mode == "N":
        cmd += ["--n", str(details_n)]
    return cmd


def build_resume_command(python_exe: str, run_id: str, config_path: str) -> list[str]:
    return [python_exe, "-m", "avito_collector.cli", "resume", run_id, "--config", config_path]


def build_batch_command(
    python_exe: str,
    sellers_file: str,
    config_path: str,
    details_mode: str | None = None,
    details_n: int | None = None,
) -> list[str]:
    cmd = [python_exe, "-m", "avito_collector.cli", "batch", sellers_file, "--config", config_path]
    if details_mode is not None:
        cmd += ["--details", details_mode]
        if details_mode == "N" and details_n is not None:
            cmd += ["--n", str(details_n)]
    return cmd


def normalize_seller_url(value: str) -> str:
    value = (value or "").strip().strip("<>\"'")
    if re.match(r"^(?:www\.)?avito\.ru/", value, flags=re.I):
        value = "https://" + value
    return value


def parse_seller_urls(text: str) -> list[str]:
    """Extract seller URLs from pasted batch text, preserving order and removing duplicates."""
    values: list[str] = []
    seen: set[str] = set()
    # Prefer explicit URLs so a block copied from a spreadsheet/chat can be pasted directly.
    matches = re.findall(r"(?:https?://)?(?:www\.)?avito\.ru/[^\s<>\"']+|https?://[^\s<>\"']+", text or "", flags=re.I)
    candidates = matches if matches else [line.strip() for line in (text or "").splitlines()]
    for raw in candidates:
        value = normalize_seller_url(raw.strip().rstrip(",;.)]"))
        if not value or value.startswith("#"):
            continue
        key = value.rstrip("/")
        if key in seen:
            continue
        seen.add(key)
        values.append(value)
    return values


def newest_run_log(output_dir: Path) -> Path | None:
    if not output_dir.exists():
        return None
    logs = list(output_dir.glob("runs/*/run.log"))
    return max(logs, key=lambda p: p.stat().st_mtime) if logs else None


def _safe_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _observed_value(data: dict, key: str) -> object | None:
    value = data.get(key)
    if isinstance(value, dict) and value.get("state") == "KNOWN":
        return value.get("value")
    return None


def _format_timestamp(value: str | None) -> str:
    if not value:
        return "—"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone().strftime("%d.%m.%Y %H:%M")
    except Exception:
        return value[:16].replace("T", " ")


def _run_result_label(summary: RunSummary) -> str:
    if summary.status == "FAILED":
        return "Ошибка"
    if summary.status == "ABORTED":
        return "Остановлен"
    if summary.status == "IN_PROGRESS":
        return "Не завершён"
    if summary.pack_valid is False:
        return "Ошибка экспорта"
    if summary.research_ready is True:
        return "Готов"
    if summary.pack_valid is True and summary.research_ready is False:
        return "Частично"
    return "Завершён"


def batch_result_label(run_status: str | None, research_ready: bool | None) -> str:
    """User-facing batch result. Technical COMPLETED is not the same as research-ready."""
    if run_status == "FAILED":
        return "✕ Ошибка"
    if run_status == "ABORTED":
        return "✕ Остановлен"
    if run_status == "IN_PROGRESS":
        return "● Выполняется"
    if run_status == "COMPLETED" and research_ready is True:
        return "✓ Готов к исследованию"
    if run_status == "COMPLETED":
        return "⚠ Завершён, данные частичные"
    return "○ Ожидание"


def batch_overall_progress(completed: int, total: int, current_run_pct: int | float = 0, active: bool = False) -> int:
    """Combine finished sellers with the live contour progress of the active seller."""
    if total <= 0:
        return 0
    completed = max(0, min(int(completed), int(total)))
    partial = max(0.0, min(float(current_run_pct), 100.0)) / 100.0 if active and completed < total else 0.0
    return max(0, min(100, int(round((completed + partial) / total * 100))))


class CollectorGUI:
    def __init__(self, root: Tk):
        self.root = root
        self.base = project_root()
        os.chdir(self.base)

        self.events: queue.Queue[tuple[str, object]] = queue.Queue()
        self.proc: subprocess.Popen[str] | None = None
        self.worker: threading.Thread | None = None
        self.run_choices: list[RunChoice] = []
        self.current_run_id: str | None = None
        self.current_run_mode = "single"
        self.known_run_ids_before: set[str] = set()
        self.last_command_label = ""
        self.log_visible = False
        self.last_stream_line = ""
        self.batch_total = 0
        self.batch_completed = 0
        self.batch_current_index = 0
        self.batch_current_run_id: str | None = None
        self.batch_current_seller = ""
        self.batch_urls: list[str] = []
        self.batch_mode = "N"
        self.batch_n = 10
        self.batch_row_ids: dict[int, str] = {}
        self.batch_last_run_pct = 0
        self.batch_current_active = False

        root.title(f"{APP_TITLE} v{__version__}")
        root.minsize(960, 700)
        root.geometry("1120x820")
        root.configure(bg=APP_BG)

        self.url_var = StringVar()
        self.preset_var = StringVar(value="standard")
        self.custom_details_var = StringVar(value="N")
        self.custom_n_var = StringVar(value="10")
        self.config_var = StringVar(value=str((self.base / "config.toml").resolve()))
        self.status_var = StringVar(value="Готов к работе")
        self.current_action_var = StringVar(value="Ожидание запуска")
        self.run_title_var = StringVar(value="Сбор данных")
        self.run_subtitle_var = StringVar(value="")
        self.result_title_var = StringVar(value="Результат")
        self.result_subtitle_var = StringVar(value="")
        self.result_message_var = StringVar(value="")
        self.result_counts_var = StringVar(value="")
        self.access_wait_title_var = StringVar(value="")
        self.access_wait_info_var = StringVar(value="")
        self.resume_title_var = StringVar(value="")
        self.resume_info_var = StringVar(value="")
        self.batch_current_var = StringVar(value="")
        self.batch_overall_var = StringVar(value="")

        self.stage_status_vars: dict[str, StringVar] = {}
        self.stage_detail_vars: dict[str, StringVar] = {}
        self.stage_labels: dict[str, ttk.Label] = {}
        self.stage_status_labels: dict[str, ttk.Label] = {}

        self._setup_styles()
        self._build_shell()
        self._load_defaults_from_config()
        self._refresh_home_data()
        self._show_screen("home")

        self.root.after(120, self._drain_events)
        self.root.after(500, self._poll_run_progress)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------- UI construction ----------

    def _setup_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            if "clam" in style.theme_names():
                style.theme_use("clam")
        except Exception:
            pass

        style.configure("App.TFrame", background=APP_BG)
        style.configure("Card.TFrame", background=CARD_BG)
        style.configure("Header.TFrame", background=APP_BG)
        style.configure("Title.TLabel", background=APP_BG, foreground=TEXT, font=("Segoe UI", 20, "bold"))
        style.configure("Subtitle.TLabel", background=APP_BG, foreground=MUTED, font=("Segoe UI", 10))
        style.configure("CardTitle.TLabel", background=CARD_BG, foreground=TEXT, font=("Segoe UI", 12, "bold"))
        style.configure("CardText.TLabel", background=CARD_BG, foreground=TEXT, font=("Segoe UI", 10))
        style.configure("Muted.TLabel", background=CARD_BG, foreground=MUTED, font=("Segoe UI", 9))
        style.configure("Section.TLabel", background=APP_BG, foreground=TEXT, font=("Segoe UI", 12, "bold"))
        style.configure("Status.TLabel", background=APP_BG, foreground=MUTED, font=("Segoe UI", 9))
        style.configure("Stage.TLabel", background=CARD_BG, foreground=TEXT, font=("Segoe UI", 10))
        style.configure("StageDetail.TLabel", background=CARD_BG, foreground=MUTED, font=("Segoe UI", 9))
        style.configure("StageStatus.TLabel", background=CARD_BG, foreground=MUTED, font=("Segoe UI", 10, "bold"))
        style.configure("Success.TLabel", background=CARD_BG, foreground=SUCCESS, font=("Segoe UI", 10, "bold"))
        style.configure("Warning.TLabel", background=CARD_BG, foreground=WARNING, font=("Segoe UI", 10, "bold"))
        style.configure("Danger.TLabel", background=CARD_BG, foreground=DANGER, font=("Segoe UI", 10, "bold"))
        style.configure("Primary.TButton", font=("Segoe UI", 11, "bold"), padding=(18, 10), background=PRIMARY, foreground="white")
        style.map("Primary.TButton", background=[("active", PRIMARY_DARK), ("disabled", "#aeb9dd")])
        style.configure("Secondary.TButton", font=("Segoe UI", 10), padding=(12, 8))
        style.configure("Small.TButton", font=("Segoe UI", 9), padding=(8, 5))
        style.configure("Preset.TRadiobutton", background=CARD_BG, foreground=TEXT, font=("Segoe UI", 10, "bold"))
        style.configure("TEntry", padding=6)
        style.configure("Batch.Treeview", font=("Segoe UI", 9), rowheight=26, background=CARD_BG, fieldbackground=CARD_BG, foreground=TEXT)
        style.configure("Batch.Treeview.Heading", font=("Segoe UI", 9, "bold"))
        style.configure("TCombobox", padding=4)
        style.configure("Horizontal.TProgressbar", thickness=10)

    def _build_shell(self) -> None:
        self.shell = ttk.Frame(self.root, style="App.TFrame", padding=(24, 18, 24, 14))
        self.shell.pack(fill=BOTH, expand=True)

        header = ttk.Frame(self.shell, style="Header.TFrame")
        header.pack(fill=X, pady=(0, 16))
        header_left = ttk.Frame(header, style="Header.TFrame")
        header_left.pack(side=LEFT, fill=X, expand=True)
        ttk.Label(header_left, text="Avito Competitor Collector", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            header_left,
            text="Сбор доказательной базы по продавцам Avito для конкурентного исследования",
            style="Subtitle.TLabel",
        ).pack(anchor="w", pady=(2, 0))

        header_right = ttk.Frame(header, style="Header.TFrame")
        header_right.pack(side=RIGHT)
        ttk.Button(header_right, text="Результаты", style="Small.TButton", command=self._open_output).pack(side=LEFT, padx=(0, 8))
        ttk.Button(header_right, text="Настройки / Диагностика", style="Small.TButton", command=self._open_settings).pack(side=LEFT)

        self.screen_host = ttk.Frame(self.shell, style="App.TFrame")
        self.screen_host.pack(fill=BOTH, expand=True)

        self.home_frame = ttk.Frame(self.screen_host, style="App.TFrame")
        self.run_frame = ttk.Frame(self.screen_host, style="App.TFrame")
        self.result_frame = ttk.Frame(self.screen_host, style="App.TFrame")

        self._build_home()
        self._build_run_screen()
        self._build_result_screen()

        footer = ttk.Frame(self.shell, style="App.TFrame")
        footer.pack(fill=X, pady=(10, 0))
        ttk.Label(footer, textvariable=self.status_var, style="Status.TLabel").pack(side=LEFT)
        ttk.Label(footer, text=f"Collector v{__version__}", style="Status.TLabel").pack(side=RIGHT)

    def _build_home(self) -> None:
        self.home_frame.columnconfigure(0, weight=1)

        collect = ttk.Frame(self.home_frame, style="Card.TFrame", padding=20)
        collect.pack(fill=X)
        ttk.Label(collect, text="Новый сбор", style="CardTitle.TLabel").pack(anchor="w")
        ttk.Label(
            collect,
            text="Вставьте ссылку на профиль продавца. Остальные технические параметры можно не трогать.",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(3, 14))

        url_row = ttk.Frame(collect, style="Card.TFrame")
        url_row.pack(fill=X)
        self.url_entry = ttk.Entry(url_row, textvariable=self.url_var, font=("Segoe UI", 11))
        self.url_entry.pack(side=LEFT, fill=X, expand=True)
        self._enable_direct_paste(self.url_entry)
        self.url_entry.bind("<Return>", lambda _e: self._start_collect())
        ttk.Button(url_row, text="Вставить", style="Secondary.TButton", command=self._paste_url).pack(side=LEFT, padx=(10, 0))

        ttk.Label(collect, text="Глубина сбора", style="CardTitle.TLabel").pack(anchor="w", pady=(18, 8))
        self.preset_description_vars: dict[str, StringVar] = {
            "standard": StringVar(),
            "quick": StringVar(),
            "full": StringVar(),
            "custom": StringVar(value="Самостоятельно выбрать обработку подробных объявлений."),
        }
        self._preset_row(collect, "standard", "Стандартный", self.preset_description_vars["standard"])
        self._preset_row(collect, "quick", "Быстрый", self.preset_description_vars["quick"])
        self._preset_row(collect, "full", "Полный", self.preset_description_vars["full"])
        self._preset_row(collect, "custom", "Настроить вручную", self.preset_description_vars["custom"])

        self.custom_frame = ttk.Frame(collect, style="Card.TFrame", padding=(30, 6, 0, 0))
        custom_row = ttk.Frame(self.custom_frame, style="Card.TFrame")
        custom_row.pack(fill=X)
        ttk.Label(custom_row, text="Подробно обработать:", style="CardText.TLabel").pack(side=LEFT)
        self.custom_combo = ttk.Combobox(
            custom_row,
            textvariable=self.custom_details_var,
            values=("0", "N", "all"),
            state="readonly",
            width=9,
        )
        self.custom_combo.pack(side=LEFT, padx=(10, 8))
        self.custom_combo.bind("<<ComboboxSelected>>", lambda _e: self._sync_custom_state())
        ttk.Label(custom_row, text="Количество:", style="CardText.TLabel").pack(side=LEFT, padx=(8, 4))
        self.custom_n_entry = ttk.Entry(custom_row, textvariable=self.custom_n_var, width=7)
        self.custom_n_entry.pack(side=LEFT)
        ttk.Label(
            self.custom_frame,
            text="0 — не открывать карточки; N — репрезентативная выборка; all — обработать весь каталог.",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(5, 0))

        self.scope_summary_var = StringVar()
        self.scope_box = ttk.Frame(collect, style="Card.TFrame", padding=(0, 12, 0, 0))
        self.scope_box.pack(fill=X)
        ttk.Label(self.scope_box, textvariable=self.scope_summary_var, style="Muted.TLabel", justify=LEFT).pack(anchor="w")

        self.start_button = ttk.Button(collect, text="НАЧАТЬ СБОР", style="Primary.TButton", command=self._start_collect)
        self.start_button.pack(fill=X, pady=(16, 0))

        second = ttk.Frame(self.home_frame, style="App.TFrame")
        second.pack(fill=X, pady=(14, 0))
        ttk.Button(second, text="Собрать несколько продавцов", style="Secondary.TButton", command=self._open_batch_dialog).pack(side=LEFT)

        self.resume_card = ttk.Frame(self.home_frame, style="Card.TFrame", padding=18)
        ttk.Label(self.resume_card, text="Найден незавершённый сбор", style="CardTitle.TLabel").pack(anchor="w")
        ttk.Label(self.resume_card, textvariable=self.resume_title_var, style="CardText.TLabel").pack(anchor="w", pady=(7, 0))
        ttk.Label(self.resume_card, textvariable=self.resume_info_var, style="Muted.TLabel").pack(anchor="w", pady=(3, 10))
        resume_actions = ttk.Frame(self.resume_card, style="Card.TFrame")
        resume_actions.pack(fill=X)
        self.resume_button = ttk.Button(resume_actions, text="Продолжить", style="Secondary.TButton", command=self._start_resume_latest)
        self.resume_button.pack(side=LEFT)
        ttk.Button(resume_actions, text="Начать заново", style="Small.TButton", command=self._restart_latest).pack(side=LEFT, padx=(8, 0))

        recent_header = ttk.Frame(self.home_frame, style="App.TFrame")
        recent_header.pack(fill=X, pady=(18, 7))
        ttk.Label(recent_header, text="Последние сборы", style="Section.TLabel").pack(side=LEFT)
        ttk.Button(recent_header, text="Обновить", style="Small.TButton", command=self._refresh_home_data).pack(side=RIGHT)

        self.recent_card = ttk.Frame(self.home_frame, style="Card.TFrame", padding=(16, 8))
        self.recent_card.pack(fill=X)
        self.recent_rows_host = ttk.Frame(self.recent_card, style="Card.TFrame")
        self.recent_rows_host.pack(fill=X)

    def _preset_row(self, parent: ttk.Frame, key: str, title: str, description_var: StringVar) -> None:
        row = ttk.Frame(parent, style="Card.TFrame")
        row.pack(fill=X, pady=2)
        radio = ttk.Radiobutton(
            row,
            text=title,
            value=key,
            variable=self.preset_var,
            style="Preset.TRadiobutton",
            command=self._preset_changed,
        )
        radio.pack(anchor="w")
        ttk.Label(row, textvariable=description_var, style="Muted.TLabel", wraplength=880).pack(anchor="w", padx=(27, 0), pady=(0, 4))

    def _build_run_screen(self) -> None:
        top = ttk.Frame(self.run_frame, style="App.TFrame")
        top.pack(fill=X)
        ttk.Label(top, textvariable=self.run_title_var, style="Title.TLabel").pack(anchor="w")
        ttk.Label(top, textvariable=self.run_subtitle_var, style="Subtitle.TLabel").pack(anchor="w", pady=(3, 0))

        card = ttk.Frame(self.run_frame, style="Card.TFrame", padding=20)
        card.pack(fill=X, pady=(16, 0))
        ttk.Label(card, text="Ход работы", style="CardTitle.TLabel").pack(anchor="w")
        ttk.Label(card, textvariable=self.current_action_var, style="Muted.TLabel").pack(anchor="w", pady=(3, 12))

        self.access_wait_frame = ttk.Frame(card, style="Card.TFrame", padding=(12, 10))
        ttk.Label(
            self.access_wait_frame,
            textvariable=self.access_wait_title_var,
            style="Warning.TLabel",
            font=("Segoe UI", 11, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            self.access_wait_frame,
            textvariable=self.access_wait_info_var,
            style="CardText.TLabel",
            wraplength=900,
            justify=LEFT,
        ).pack(anchor="w", pady=(4, 0))

        self.progress = ttk.Progressbar(card, mode="determinate", maximum=100, value=0)
        self.progress.pack(fill=X, pady=(0, 14))

        self.batch_overview_frame = ttk.Frame(card, style="Card.TFrame")
        batch_head = ttk.Frame(self.batch_overview_frame, style="Card.TFrame")
        batch_head.pack(fill=X, pady=(0, 8))
        ttk.Label(batch_head, text="Текущий продавец", style="CardTitle.TLabel").pack(side=LEFT)
        ttk.Label(batch_head, textvariable=self.batch_overall_var, style="Muted.TLabel").pack(side=RIGHT)
        ttk.Label(self.batch_overview_frame, textvariable=self.batch_current_var, style="CardText.TLabel", wraplength=880, justify=LEFT).pack(anchor="w", pady=(0, 8))
        batch_table = ttk.Frame(self.batch_overview_frame, style="Card.TFrame")
        batch_table.pack(fill=X, pady=(0, 12))
        self.batch_tree = ttk.Treeview(
            batch_table,
            columns=("n", "seller", "status"),
            show="headings",
            height=5,
            style="Batch.Treeview",
            selectmode="browse",
        )
        self.batch_tree.heading("n", text="№")
        self.batch_tree.heading("seller", text="Продавец")
        self.batch_tree.heading("status", text="Статус")
        self.batch_tree.column("n", width=44, minwidth=44, stretch=False, anchor="center")
        self.batch_tree.column("seller", width=570, minwidth=300, stretch=True)
        self.batch_tree.column("status", width=250, minwidth=210, stretch=False)
        batch_scroll = ttk.Scrollbar(batch_table, orient="vertical", command=self.batch_tree.yview)
        self.batch_tree.configure(yscrollcommand=batch_scroll.set)
        self.batch_tree.pack(side=LEFT, fill=X, expand=True)
        batch_scroll.pack(side=RIGHT, fill=Y)

        self.stages_host = ttk.Frame(card, style="Card.TFrame")
        self.stages_host.pack(fill=X)
        for contour in ("PROFILE", "CATALOG", "DETAILS", "REVIEWS", "VISUAL", "EXPORT"):
            self._build_stage_row(self.stages_host, contour)

        run_actions = ttk.Frame(self.run_frame, style="App.TFrame")
        run_actions.pack(fill=X, pady=(12, 0))
        self.log_toggle_button = ttk.Button(run_actions, text="Показать технический журнал", style="Small.TButton", command=self._toggle_log)
        self.log_toggle_button.pack(side=LEFT)
        ttk.Button(run_actions, text="Открыть папку результатов", style="Small.TButton", command=self._open_output).pack(side=LEFT, padx=(8, 0))
        ttk.Button(run_actions, text="На главный экран", style="Small.TButton", command=self._back_home).pack(side=RIGHT)

        self.log_container = ttk.Frame(self.run_frame, style="Card.TFrame", padding=8)
        self.log_text = ScrolledText(self.log_container, wrap="word", font=("Consolas", 9), height=13)
        self.log_text.pack(fill=BOTH, expand=True)

    def _build_stage_row(self, parent: ttk.Frame, contour: str) -> None:
        row = ttk.Frame(parent, style="Card.TFrame")
        row.pack(fill=X, pady=4)
        label = ttk.Label(row, text=CONTOUR_LABELS[contour], style="Stage.TLabel", width=26)
        label.pack(side=LEFT)
        detail_var = StringVar(value="Ожидание")
        status_var = StringVar(value="○ Ожидание")
        detail = ttk.Label(row, textvariable=detail_var, style="StageDetail.TLabel")
        detail.pack(side=LEFT, fill=X, expand=True)
        status = ttk.Label(row, textvariable=status_var, style="StageStatus.TLabel", width=22, anchor="e")
        status.pack(side=RIGHT)
        self.stage_labels[contour] = label
        self.stage_status_labels[contour] = status
        self.stage_status_vars[contour] = status_var
        self.stage_detail_vars[contour] = detail_var

    def _build_result_screen(self) -> None:
        ttk.Label(self.result_frame, textvariable=self.result_title_var, style="Title.TLabel").pack(anchor="w")
        ttk.Label(self.result_frame, textvariable=self.result_subtitle_var, style="Subtitle.TLabel").pack(anchor="w", pady=(3, 0))

        card = ttk.Frame(self.result_frame, style="Card.TFrame", padding=20)
        card.pack(fill=X, pady=(16, 0))
        self.result_state_label = ttk.Label(card, text="", style="Success.TLabel", font=("Segoe UI", 14, "bold"))
        self.result_state_label.pack(anchor="w")
        ttk.Label(card, textvariable=self.result_message_var, style="CardText.TLabel", wraplength=940, justify=LEFT).pack(anchor="w", pady=(6, 10))
        ttk.Label(card, textvariable=self.result_counts_var, style="Muted.TLabel", justify=LEFT).pack(anchor="w")

        ttk.Label(card, text="Полнота данных", style="CardTitle.TLabel").pack(anchor="w", pady=(18, 6))
        self.result_quality_host = ttk.Frame(card, style="Card.TFrame")
        self.result_quality_host.pack(fill=X)

        actions = ttk.Frame(self.result_frame, style="App.TFrame")
        actions.pack(fill=X, pady=(14, 0))
        self.open_result_button = ttk.Button(actions, text="Открыть результат", style="Primary.TButton", command=self._open_current_result_dir)
        self.open_result_button.pack(side=LEFT)
        self.open_excel_button = ttk.Button(actions, text="Открыть Excel", style="Secondary.TButton", command=self._open_current_excel)
        self.open_excel_button.pack(side=LEFT, padx=(8, 0))
        self.open_zip_button = ttk.Button(actions, text="Открыть ZIP", style="Secondary.TButton", command=self._open_current_zip)
        self.open_zip_button.pack(side=LEFT, padx=(8, 0))

        actions2 = ttk.Frame(self.result_frame, style="App.TFrame")
        actions2.pack(fill=X, pady=(8, 0))
        ttk.Button(actions2, text="Подробнее о качестве", style="Small.TButton", command=self._open_quality_details).pack(side=LEFT)
        ttk.Button(actions2, text="Собрать этого продавца ещё раз", style="Small.TButton", command=self._rerun_current).pack(side=LEFT, padx=(8, 0))
        ttk.Button(actions2, text="На главный экран", style="Small.TButton", command=self._back_home).pack(side=RIGHT)

        self.result_summary: RunSummary | None = None
        self.result_quality_data: dict = {}

    # ---------- Home behavior ----------

    def _load_defaults_from_config(self) -> None:
        try:
            cfg = self._config()
            self.custom_details_var.set(cfg.details_mode)
            self.custom_n_var.set(str(cfg.effective_details_n()))
        except Exception as exc:
            self._write_gui_log(f"[CONFIG] Не удалось прочитать config.toml: {exc}\n")
        self._sync_custom_state()
        self._update_preset_descriptions()
        self._update_scope_summary()

    def _config(self) -> CollectorConfig:
        return load_config(self.config_var.get())

    def _output_dir(self) -> Path:
        cfg = self._config()
        p = Path(cfg.output_dir)
        return p if p.is_absolute() else self.base / p

    def _database_path(self) -> Path:
        cfg = self._config()
        p = Path(cfg.database_path)
        return p if p.is_absolute() else self.base / p

    def _update_preset_descriptions(self) -> None:
        try:
            cfg = self._config()
            n = cfg.effective_details_n()
            tail = []
            if cfg.collect_reviews:
                tail.append("все отзывы")
            if cfg.collect_visuals:
                tail.append("визуальные материалы")
            suffix = ", " + " и ".join(tail) if tail else ""
            self.preset_description_vars["standard"].set(
                f"Профиль, весь каталог, репрезентативная выборка из {n} объявлений{suffix}."
            )
            self.preset_description_vars["quick"].set(
                "Профиль и весь каталог без открытия карточек объявлений" + suffix + "."
            )
            self.preset_description_vars["full"].set(
                "Профиль, весь каталог и подробная обработка всех объявлений" + suffix + "."
            )
        except Exception:
            self.preset_description_vars["standard"].set("Профиль, каталог, выборка объявлений, отзывы и визуальные материалы.")
            self.preset_description_vars["quick"].set("Профиль и каталог без открытия карточек объявлений.")
            self.preset_description_vars["full"].set("Максимально полный сбор доступных данных.")

    def _preset_changed(self) -> None:
        if self.preset_var.get() == "custom":
            if not self.custom_frame.winfo_ismapped():
                self.custom_frame.pack(fill=X, before=self.scope_box)
        else:
            self.custom_frame.pack_forget()
        self._update_scope_summary()

    def _sync_custom_state(self) -> None:
        self.custom_n_entry.configure(state="normal" if self.custom_details_var.get() == "N" else "disabled")
        self._update_scope_summary()

    def _effective_mode(self) -> tuple[str, int]:
        cfg = self._config()
        preset = self.preset_var.get()
        if preset == "quick":
            return "0", cfg.effective_details_n()
        if preset == "full":
            return "all", cfg.effective_details_n()
        if preset == "custom":
            mode = self.custom_details_var.get()
            n = int(self.custom_n_var.get()) if mode == "N" else cfg.effective_details_n()
            if mode == "N" and n < 1:
                raise ValueError("Количество объявлений должно быть не меньше 1")
            return mode, n
        return "N", cfg.effective_details_n()

    def _update_scope_summary(self) -> None:
        try:
            cfg = self._config()
            mode, n = self._effective_mode()
            parts = ["профиль", "весь каталог"]
            if mode == "N":
                parts.append(f"{n} подробных объявлений")
            elif mode == "all":
                parts.append("все объявления подробно")
            else:
                parts.append("без открытия карточек объявлений")
            if cfg.collect_reviews:
                parts.append("все доступные отзывы")
            if cfg.collect_visuals:
                parts.append("визуальные материалы")
            self.scope_summary_var.set("Будут собраны: " + ", ".join(parts) + ".")
        except Exception as exc:
            self.scope_summary_var.set(f"Проверьте настройки: {exc}")

    def _clipboard_text(self) -> str | None:
        try:
            return str(self.root.clipboard_get())
        except Exception:
            return None

    def _paste_into_widget(self, widget, *, replace_all: bool = False) -> str:
        value = self._clipboard_text()
        if value is None:
            return "break"
        try:
            is_text = isinstance(widget, Text)
            if replace_all:
                widget.delete("1.0", END) if is_text else widget.delete(0, END)
            else:
                try:
                    widget.delete("sel.first", "sel.last")
                except Exception:
                    pass
            widget.insert(INSERT if is_text else "insert", value)
            if is_text:
                widget.see(INSERT)
            else:
                widget.icursor(END)
        except Exception:
            return "break"
        return "break"

    def _enable_direct_paste(self, widget) -> None:
        """Make paste work reliably in Windows regardless of Tk theme/keyboard layout."""
        for sequence in ("<Control-v>", "<Control-V>", "<Shift-Insert>"):
            widget.bind(sequence, lambda _e, w=widget: self._paste_into_widget(w), add="+")

        menu = Menu(widget, tearoff=0)
        menu.add_command(label="Вставить", command=lambda w=widget: self._paste_into_widget(w))
        menu.add_command(label="Копировать", command=lambda w=widget: w.event_generate("<<Copy>>"))
        menu.add_command(label="Вырезать", command=lambda w=widget: w.event_generate("<<Cut>>"))
        menu.add_separator()
        menu.add_command(
            label="Выделить всё",
            command=lambda w=widget: (
                w.tag_add("sel", "1.0", END) if isinstance(w, Text) else w.selection_range(0, END)
            ),
        )

        def popup(event, m=menu):
            try:
                m.tk_popup(event.x_root, event.y_root)
            finally:
                m.grab_release()
            return "break"

        widget.bind("<Button-3>", popup, add="+")

    def _paste_url(self) -> None:
        try:
            value = self.root.clipboard_get().strip()
            urls = parse_seller_urls(value)
            self.url_var.set(urls[0] if len(urls) == 1 else value)
            self.url_entry.icursor(END)
        except Exception:
            messagebox.showinfo(APP_TITLE, "Буфер обмена пуст или не содержит текст.")

    def _validate_url(self, url: str) -> bool:
        if not url:
            messagebox.showwarning(APP_TITLE, "Вставьте ссылку на профиль продавца Avito.")
            self.url_entry.focus_set()
            return False
        if "avito.ru" not in url.lower():
            return messagebox.askyesno(APP_TITLE, "Ссылка не похожа на Avito. Всё равно продолжить?")
        return True

    def _start_collect(self) -> None:
        if self.proc is not None:
            messagebox.showwarning(APP_TITLE, "Сбор уже выполняется.")
            return
        url = normalize_seller_url(self.url_var.get())
        self.url_var.set(url)
        if not self._validate_url(url):
            return
        try:
            self._config()
            mode, n = self._effective_mode()
        except Exception as exc:
            messagebox.showerror(APP_TITLE, f"Не удалось начать сбор:\n{exc}")
            return

        self.current_run_id = None
        self.current_run_mode = "single"
        self._prepare_run_screen("Сбор данных продавца", url, mode, n)
        cmd = build_collect_command(cli_python_executable(), url, self.config_var.get(), mode, n)
        self._run_command(cmd, "Сбор продавца")

    # ---------- Resume ----------

    def _refresh_home_data(self) -> None:
        self._refresh_runs()
        self._render_recent_runs()

    def _refresh_runs(self) -> None:
        self.run_choices = []
        try:
            db_path = self._database_path()
            if not db_path.exists():
                self.resume_card.pack_forget()
                return
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT r.*, s.seller_url
                FROM runs r
                LEFT JOIN sellers s ON s.seller_key=r.seller_key
                ORDER BY r.started_at DESC LIMIT 40
                """
            ).fetchall()
            for row in rows:
                if row["status"] == "COMPLETED" and not row["error"]:
                    continue
                seller_name = self._seller_name_from_db(conn, row["run_id"]) or row["seller_key"]
                seller_url = row["seller_url"] or ""
                label = f"{seller_name} — {_format_timestamp(row['started_at'])}"
                self.run_choices.append(
                    RunChoice(label, row["run_id"], seller_name, seller_url, row["status"], row["started_at"])
                )
            conn.close()

            if self.run_choices:
                latest = self.run_choices[0]
                self.resume_title_var.set(latest.seller_name)
                details = self._resume_progress_text(latest.run_id)
                self.resume_info_var.set(f"Начат: {_format_timestamp(latest.started_at)}. {details}")
                if not self.resume_card.winfo_ismapped():
                    # Place it between multi-seller button and recent runs section.
                    children = self.home_frame.winfo_children()
                    recent_header = next((child for child in children if child is not self.resume_card and isinstance(child, ttk.Frame) and any(
                        isinstance(w, ttk.Label) and w.cget("text") == "Последние сборы" for w in child.winfo_children()
                    )), None)
                    if recent_header is not None:
                        self.resume_card.pack(fill=X, pady=(14, 0), before=recent_header)
                    else:
                        self.resume_card.pack(fill=X, pady=(14, 0))
            else:
                self.resume_card.pack_forget()
        except Exception as exc:
            self.resume_card.pack_forget()
            self._write_gui_log(f"[RESUME] Не удалось прочитать незавершённые сборы: {exc}\n")

    @staticmethod
    def _seller_name_from_db(conn: sqlite3.Connection, run_id: str) -> str | None:
        try:
            row = conn.execute("SELECT seller_json FROM seller_observations WHERE run_id=?", (run_id,)).fetchone()
            if not row:
                return None
            data = json.loads(row["seller_json"] if isinstance(row, sqlite3.Row) else row[0])
            value = _observed_value(data, "seller_name")
            return str(value) if value else None
        except Exception:
            return None

    def _resume_progress_text(self, run_id: str) -> str:
        try:
            conn = sqlite3.connect(self._database_path())
            conn.row_factory = sqlite3.Row
            snapshots = conn.execute(
                "SELECT contour,quality_json FROM contour_snapshots WHERE run_id=?", (run_id,)
            ).fetchall()
            checkpoints = {
                row["contour"]: json.loads(row["checkpoint_json"])
                for row in conn.execute("SELECT contour,checkpoint_json FROM checkpoints WHERE run_id=?", (run_id,)).fetchall()
            }
            conn.close()
            complete = []
            for row in snapshots:
                q = json.loads(row["quality_json"])
                if q.get("state") == "COMPLETE":
                    complete.append(CONTOUR_LABELS.get(row["contour"], row["contour"]))
            if "detailed_items" in checkpoints:
                cp = checkpoints["detailed_items"]
                selected = cp.get("selected_ids") or []
                return f"Подробные объявления: {cp.get('index', 0)} из {len(selected) or '?'}; можно продолжить."
            if "catalog" in checkpoints:
                return f"Каталог: найдено {checkpoints['catalog'].get('collected', 0)}; можно продолжить."
            if "reviews" in checkpoints:
                return f"Отзывы: найдено {checkpoints['reviews'].get('collected', 0)}; можно продолжить."
            if complete:
                return "Уже готовы: " + ", ".join(complete) + "."
            return "Сохранён прогресс; можно продолжить."
        except Exception:
            return "Сохранён прогресс; можно продолжить."

    def _start_resume_latest(self) -> None:
        if not self.run_choices:
            messagebox.showinfo(APP_TITLE, "Незавершённых сборов нет.")
            return
        choice = self.run_choices[0]
        if self.proc is not None:
            messagebox.showwarning(APP_TITLE, "Сбор уже выполняется.")
            return
        self.current_run_id = choice.run_id
        self.current_run_mode = "resume"
        self._prepare_run_screen("Продолжение сбора", choice.seller_name or choice.seller_url, None, None)
        self._run_command(
            build_resume_command(cli_python_executable(), choice.run_id, self.config_var.get()),
            "Продолжение сбора",
            known_run_id=choice.run_id,
        )

    def _restart_latest(self) -> None:
        if not self.run_choices:
            return
        choice = self.run_choices[0]
        if choice.seller_url:
            self.url_var.set(choice.seller_url)
        self._show_screen("home")
        self.url_entry.focus_set()

    # ---------- Recent results ----------

    def _render_recent_runs(self) -> None:
        for widget in self.recent_rows_host.winfo_children():
            widget.destroy()
        try:
            summaries = self._recent_summaries(limit=6)
        except Exception as exc:
            ttk.Label(self.recent_rows_host, text=f"Не удалось прочитать историю: {exc}", style="Muted.TLabel").pack(anchor="w", pady=8)
            return
        if not summaries:
            ttk.Label(self.recent_rows_host, text="Пока нет завершённых сборов.", style="Muted.TLabel").pack(anchor="w", pady=8)
            return

        for idx, summary in enumerate(summaries):
            row = ttk.Frame(self.recent_rows_host, style="Card.TFrame", padding=(0, 9))
            row.pack(fill=X)
            left = ttk.Frame(row, style="Card.TFrame")
            left.pack(side=LEFT, fill=X, expand=True)
            ttk.Label(left, text=summary.seller_name, style="CardText.TLabel", font=("Segoe UI", 10, "bold")).pack(anchor="w")
            ttk.Label(left, text=_format_timestamp(summary.started_at), style="Muted.TLabel").pack(anchor="w", pady=(2, 0))
            result = _run_result_label(summary)
            style = "Success.TLabel" if result == "Готов" else ("Warning.TLabel" if result in {"Частично", "Не завершён", "Остановлен"} else "Danger.TLabel")
            ttk.Label(row, text=result, style=style, width=18, anchor="e").pack(side=LEFT, padx=(12, 10))
            ttk.Button(row, text="Открыть", style="Small.TButton", command=lambda rid=summary.run_id: self._show_result(rid)).pack(side=RIGHT)
            if idx < len(summaries) - 1:
                ttk.Separator(self.recent_rows_host).pack(fill=X)

    def _recent_summaries(self, limit: int = 6) -> list[RunSummary]:
        db_path = self._database_path()
        if not db_path.exists():
            return []
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT r.*, s.seller_url
            FROM runs r
            LEFT JOIN sellers s ON s.seller_key=r.seller_key
            ORDER BY r.started_at DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
        result = [self._summary_from_row(conn, row) for row in rows]
        conn.close()
        return result

    def _summary_from_row(self, conn: sqlite3.Connection, row: sqlite3.Row) -> RunSummary:
        run_id = row["run_id"]
        run_dir = self._output_dir() / "runs" / run_id
        manifest = _safe_json(run_dir / "manifest.json")
        seller = _safe_json(run_dir / "seller.json")
        seller_name = _observed_value(seller, "seller_name") or self._seller_name_from_db(conn, run_id) or row["seller_key"]
        contour_states = manifest.get("contour_states", {})
        if not contour_states:
            for snapshot in conn.execute(
                "SELECT contour,state FROM contour_snapshots WHERE run_id=?", (run_id,)
            ).fetchall():
                contour_states[snapshot["contour"]] = snapshot["state"]
        return RunSummary(
            run_id=run_id,
            seller_name=str(seller_name),
            seller_url=seller.get("seller_url") or row["seller_url"] or "",
            status=row["status"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            pack_valid=manifest.get("pack_valid") if manifest else None,
            research_ready=manifest.get("research_ready") if manifest else None,
            contour_states=contour_states,
            run_dir=run_dir,
        )

    # ---------- Batch ----------

    def _open_batch_dialog(self) -> None:
        if self.proc is not None:
            messagebox.showwarning(APP_TITLE, "Сбор уже выполняется.")
            return
        dialog = Toplevel(self.root)
        dialog.title("Собрать несколько продавцов")
        dialog.geometry("720x590")
        dialog.minsize(620, 500)
        dialog.configure(bg=APP_BG)
        dialog.transient(self.root)
        dialog.grab_set()

        outer = ttk.Frame(dialog, style="App.TFrame", padding=20)
        outer.pack(fill=BOTH, expand=True)
        ttk.Label(outer, text="Массовый сбор", style="Title.TLabel").pack(anchor="w")
        ttk.Label(outer, text="Добавьте ссылки на продавцов — по одной в строке.", style="Subtitle.TLabel").pack(anchor="w", pady=(3, 12))

        text = ScrolledText(outer, wrap="word", height=14, font=("Segoe UI", 10))
        text.pack(fill=BOTH, expand=True)
        self._enable_direct_paste(text)

        batch_count_var = StringVar(value="0 продавцов в списке")

        def refresh_count(_event=None) -> None:
            urls = parse_seller_urls(text.get("1.0", END))
            batch_count_var.set(f"{len(urls)} продавцов в списке")

        text.bind("<KeyRelease>", refresh_count, add="+")
        text.bind("<<Paste>>", lambda _e: dialog.after(20, refresh_count), add="+")

        tools = ttk.Frame(outer, style="App.TFrame")
        tools.pack(fill=X, pady=(8, 0))

        def load_file() -> None:
            path = filedialog.askopenfilename(title="Выберите список продавцов", filetypes=[("Текстовые файлы", "*.txt"), ("Все файлы", "*.*")])
            if not path:
                return
            try:
                text.delete("1.0", END)
                text.insert("1.0", Path(path).read_text(encoding="utf-8"))
                refresh_count()
            except Exception as exc:
                messagebox.showerror(APP_TITLE, f"Не удалось прочитать файл:\n{exc}")

        ttk.Button(tools, text="Загрузить список из файла", style="Small.TButton", command=load_file).pack(side=LEFT)

        def paste_batch() -> None:
            value = self._clipboard_text()
            if value is None:
                messagebox.showinfo(APP_TITLE, "Буфер обмена пуст или не содержит текст.", parent=dialog)
                return
            text.insert(INSERT, value)
            refresh_count()

        ttk.Button(tools, text="Вставить из буфера", style="Small.TButton", command=paste_batch).pack(side=LEFT, padx=(8, 0))
        ttk.Label(tools, textvariable=batch_count_var, style="Muted.TLabel").pack(side=RIGHT)

        preset = StringVar(value="Стандартный")
        mode_row = ttk.Frame(outer, style="App.TFrame")
        mode_row.pack(fill=X, pady=(14, 0))
        ttk.Label(mode_row, text="Глубина сбора:", style="Section.TLabel").pack(side=LEFT)
        combo = ttk.Combobox(mode_row, textvariable=preset, state="readonly", values=("Стандартный", "Быстрый", "Полный"), width=18)
        combo.pack(side=LEFT, padx=(10, 0))
        mode_key = {"Стандартный": "standard", "Быстрый": "quick", "Полный": "full"}

        def start_batch() -> None:
            urls = parse_seller_urls(text.get("1.0", END))
            if not urls:
                messagebox.showwarning(APP_TITLE, "Добавьте хотя бы одну ссылку на продавца.", parent=dialog)
                return
            bad = [u for u in urls if "avito.ru" not in u.lower()]
            if bad and not messagebox.askyesno(APP_TITLE, f"{len(bad)} ссылок не похожи на Avito. Всё равно продолжить?", parent=dialog):
                return
            try:
                cfg = self._config()
                p = mode_key.get(preset.get(), "standard")
                if p == "quick":
                    mode, n = "0", cfg.effective_details_n()
                elif p == "full":
                    mode, n = "all", cfg.effective_details_n()
                else:
                    mode, n = "N", cfg.effective_details_n()
                batch_file = self._output_dir() / "gui" / f"batch_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
                batch_file.parent.mkdir(parents=True, exist_ok=True)
                batch_file.write_text("\n".join(urls) + "\n", encoding="utf-8")
            except Exception as exc:
                messagebox.showerror(APP_TITLE, f"Не удалось подготовить массовый сбор:\n{exc}", parent=dialog)
                return
            dialog.destroy()
            self.current_run_id = None
            self.current_run_mode = "batch"
            self._prepare_batch_screen(urls, preset.get(), mode, n)
            self._run_command(
                build_batch_command(cli_python_executable(), str(batch_file), self.config_var.get(), mode, n),
                f"Массовый сбор: {len(urls)} продавцов",
            )

        ttk.Button(outer, text="НАЧАТЬ МАССОВЫЙ СБОР", style="Primary.TButton", command=start_batch).pack(fill=X, pady=(18, 0))

    # ---------- Run screen / subprocess ----------

    def _reset_stage_rows(self, mode: str | None, n: int | None) -> None:
        for contour in CONTOUR_LABELS:
            self.stage_status_vars[contour].set("○ Ожидание")
            self.stage_detail_vars[contour].set("Ожидание")
            self.stage_status_labels[contour].configure(style="StageStatus.TLabel")
        if mode == "0":
            self._set_stage("DETAILS", "NOT_REQUESTED", "Карточки объявлений не открываются")
        elif mode == "N":
            self.stage_detail_vars["DETAILS"].set(f"Будет обработана выборка из {n or 0} объявлений")
        elif mode == "all":
            self.stage_detail_vars["DETAILS"].set("Будут обработаны все найденные объявления")

    @staticmethod
    def _short_seller(value: str, limit: int = 72) -> str:
        value = (value or "").strip()
        if len(value) <= limit:
            return value
        return value[: limit - 1] + "…"

    def _batch_set_row(self, index: int, *, seller: str | None = None, status: str | None = None) -> None:
        iid = self.batch_row_ids.get(index)
        if not iid or not self.batch_tree.exists(iid):
            return
        values = list(self.batch_tree.item(iid, "values"))
        while len(values) < 3:
            values.append("")
        if seller is not None:
            values[1] = self._short_seller(seller)
        if status is not None:
            values[2] = status
        self.batch_tree.item(iid, values=values)
        try:
            self.batch_tree.see(iid)
        except Exception:
            pass

    def _batch_current_text(self) -> str:
        if not self.batch_current_index:
            return "Ожидание первого продавца"
        seller = self._short_seller(self.batch_current_seller, 95)
        return f"Продавец {self.batch_current_index} из {self.batch_total}: {seller}"

    def _batch_apply_summary(self, summary: list[dict]) -> None:
        for idx, row in enumerate(summary, 1):
            if idx not in self.batch_row_ids:
                continue
            self._batch_set_row(
                idx,
                seller=str(row.get("seller") or (self.batch_urls[idx - 1] if idx - 1 < len(self.batch_urls) else "")),
                status=batch_result_label(row.get("run_status"), row.get("research_ready")),
            )

    def _set_action(self, text: str) -> None:
        if self.current_run_mode == "batch" and self.batch_current_index:
            self.current_action_var.set(f"Продавец {self.batch_current_index} из {self.batch_total}: {text}")
        else:
            self.current_action_var.set(text)

    def _prepare_run_screen(self, title: str, seller: str, mode: str | None, n: int | None) -> None:
        self.run_title_var.set(title)
        self.run_subtitle_var.set(seller)
        self.current_action_var.set("Подготовка запуска…")
        self.progress.configure(value=0, mode="determinate")
        self.log_text.delete("1.0", END)
        self.log_visible = False
        self.log_container.pack_forget()
        self.batch_overview_frame.pack_forget()
        self._set_access_wait(False)
        self.log_toggle_button.configure(text="Показать технический журнал")
        self._reset_stage_rows(mode, n)
        self._show_screen("run")

    def _prepare_batch_screen(self, urls: list[str], preset: str, mode: str, n: int) -> None:
        count = len(urls)
        self.run_title_var.set("Массовый сбор")
        self.run_subtitle_var.set(f"{count} продавцов · режим: {preset}")
        self.current_action_var.set("Подготовка первого продавца…")
        self.batch_total = count
        self.batch_completed = 0
        self.batch_current_index = 0
        self.batch_current_run_id = None
        self.batch_current_seller = ""
        self.batch_urls = list(urls)
        self.batch_mode = mode
        self.batch_n = n
        self.batch_last_run_pct = 0
        self.batch_current_active = False
        self.progress.stop()
        self.progress.configure(mode="determinate", maximum=100, value=0)
        self.log_text.delete("1.0", END)
        self.log_visible = False
        self.log_container.pack_forget()
        self._set_access_wait(False)
        self.log_toggle_button.configure(text="Показать технический журнал")
        self._reset_stage_rows(mode, n)
        self.batch_current_var.set("Ожидание первого продавца")
        self.batch_overall_var.set(f"Завершено 0 из {count} · общий прогресс 0%")
        for iid in self.batch_tree.get_children():
            self.batch_tree.delete(iid)
        self.batch_row_ids.clear()
        for idx, seller in enumerate(urls, 1):
            iid = self.batch_tree.insert("", "end", values=(idx, self._short_seller(seller), "○ Ожидание"))
            self.batch_row_ids[idx] = iid
        self.batch_overview_frame.pack(fill=X, before=self.stages_host, pady=(0, 6))
        self._show_screen("run")

    def _run_command(self, cmd: list[str], label: str, known_run_id: str | None = None) -> None:
        self.last_command_label = label
        self.known_run_ids_before = self._all_run_ids()
        if known_run_id:
            self.current_run_id = known_run_id
        self.status_var.set(label + " — выполняется")
        self.current_action_var.set("Запуск браузера и подготовка данных…")
        self._set_busy(True)
        self._append_log("\n" + "=" * 74 + "\n")
        self._append_log(f"[{datetime.now().strftime('%H:%M:%S')}] {label}\n")
        self._append_log("Команда: " + subprocess.list2cmdline(cmd) + "\n\n")

        self.worker = threading.Thread(target=self._subprocess_worker, args=(cmd,), daemon=True)
        self.worker.start()

    def _subprocess_worker(self, cmd: list[str]) -> None:
        gui_log = self.base / "output" / "gui.log"
        gui_log.parent.mkdir(parents=True, exist_ok=True)
        try:
            creationflags = 0
            if os.name == "nt":
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            child_env = os.environ.copy()
            child_env["PYTHONUTF8"] = "1"
            child_env["PYTHONIOENCODING"] = "utf-8"
            self.proc = subprocess.Popen(
                cmd,
                cwd=self.base,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creationflags,
                env=child_env,
            )
            with gui_log.open("a", encoding="utf-8") as fh:
                fh.write(f"\n[{datetime.now().isoformat()}] {subprocess.list2cmdline(cmd)}\n")
                assert self.proc.stdout is not None
                for line in self.proc.stdout:
                    fh.write(line)
                    fh.flush()
                    self.events.put(("line", line))
                code = self.proc.wait()
            self.events.put(("done", code))
        except Exception:
            detail = traceback.format_exc()
            try:
                with gui_log.open("a", encoding="utf-8") as fh:
                    fh.write(detail + "\n")
            except Exception:
                pass
            self.events.put(("fatal", detail))
        finally:
            self.proc = None

    def _drain_events(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "line":
                    line = str(payload)
                    self._append_log(line)
                    self._interpret_stream_line(line)
                elif kind == "done":
                    self._handle_done(int(payload))
                elif kind == "fatal":
                    self._handle_fatal(str(payload))
        except queue.Empty:
            pass
        finally:
            self.root.after(120, self._drain_events)

    def _interpret_stream_line(self, line: str) -> None:
        self.last_stream_line = line.strip()

        if line.startswith("BATCH_EVENT "):
            try:
                event = json.loads(line[len("BATCH_EVENT "):])
                index = int(event.get("index") or 0)
                total = int(event.get("total") or self.batch_total or 0)
                seller = str(event.get("seller") or "")
                event_type = str(event.get("event") or "")
                if event_type == "start":
                    self.batch_current_index = index
                    self.batch_current_seller = seller
                    self.batch_current_run_id = None
                    self.current_run_id = None
                    self.batch_last_run_pct = 0
                    self.batch_current_active = True
                    self._reset_stage_rows(self.batch_mode, self.batch_n)
                    self.batch_current_var.set(self._batch_current_text())
                    self.current_action_var.set(f"Продавец {index} из {total}: подготовка запуска…")
                    self._batch_set_row(index, status="● Запуск…")
                    pct = batch_overall_progress(self.batch_completed, total, 0, active=True)
                    self.progress.configure(value=pct)
                    self.batch_overall_var.set(f"Завершено {self.batch_completed} из {total} · общий прогресс {pct}%")
                elif event_type == "run_started":
                    run_id = str(event.get("run_id") or "") or None
                    self.batch_current_run_id = run_id
                    self.current_run_id = run_id
                    self.batch_current_active = True
                    self.batch_current_index = index or self.batch_current_index
                    self.batch_current_seller = seller or self.batch_current_seller
                    self.batch_current_var.set(self._batch_current_text())
                    self.current_action_var.set(f"Продавец {self.batch_current_index} из {total}: сбор выполняется")
                    self._batch_set_row(self.batch_current_index, status="● Выполняется")
                elif event_type == "done":
                    self.batch_completed = max(self.batch_completed, index)
                    ready = event.get("research_ready")
                    status = batch_result_label(str(event.get("run_status") or ""), ready)
                    self._batch_set_row(index, status=status)
                    run_id = str(event.get("run_id") or "")
                    if run_id:
                        self.batch_current_run_id = run_id
                        self.current_run_id = run_id
                        try:
                            self._update_run_progress_from_db(run_id, update_progress=False)
                        except Exception:
                            pass
                    self.batch_current_active = False
                    self.batch_last_run_pct = 100
                    pct = batch_overall_progress(self.batch_completed, total)
                    self.progress.configure(value=pct)
                    self.batch_overall_var.set(f"Завершено {self.batch_completed} из {total} · общий прогресс {pct}%")
                    self.current_action_var.set(f"Продавец {index} из {total}: {status.replace('✓ ', '').replace('⚠ ', '').replace('✕ ', '')}")
                return
            except Exception as exc:
                self._write_gui_log(f"[BATCH_EVENT] {type(exc).__name__}: {exc}\n")

        if "Manual Avito access check required" in line:
            self._set_access_wait(True)
            self._set_action("Avito просит подтверждение. Программа ждёт вашего действия в браузере.")
            return
        if "Manual Avito access check passed; collection is continuing" in line:
            self._set_access_wait(False)
            self._set_action("Проверка пройдена. Сбор автоматически продолжается…")
            return
        if "Manual Avito access check timed out" in line:
            self._set_access_wait(False)
            self._set_action("Время ожидания проверки Avito истекло; контур будет сохранён как неполный.")
            return
        if "Browser became unavailable while waiting for manual Avito access check" in line:
            self._set_access_wait(False)
            self._set_action("Окно браузера было закрыто во время проверки Avito.")
            return

        mapping = [
            ("[NAVIGATION]", "Открывается страница Avito…"),
            ("[ACCESS_CHECK]", "Проверяется доступ к странице…"),
            ("[PARSER]", "Считывается профиль продавца…"),
            ("[CATALOG]", "Собирается каталог объявлений…"),
            ("[ITEM]", "Открываются и сохраняются объявления…"),
            ("[REVIEWS]", "Собираются отзывы и ответы продавца…"),
            ("[VISUAL]", "Сохраняются изображения и визуальные материалы…"),
            ("[QUALITY]", "Проверяется полнота и достоверность данных…"),
            ("[HISTORY]", "Сравнивается подтверждённая история…"),
            ("[EXPORT]", "Формируются Excel и research pack…"),
            ("[DATABASE]", "Сохраняются данные…"),
        ]
        for token, text in mapping:
            if token in line:
                self._set_action(text)
                break

    def _handle_done(self, code: int) -> None:
        self._set_access_wait(False)
        if self.current_run_mode == "batch":
            try:
                self.progress.stop()
            except Exception:
                pass
        self._set_busy(False)
        self._refresh_home_data()

        if code == 0:
            self.status_var.set("Операция завершена")
            if self.current_run_mode == "batch":
                self.current_action_var.set("Массовый сбор завершён. Статусы всех продавцов приведены ниже.")
                summary_path = self._output_dir() / "batch_summary.json"
                summary = _safe_json(summary_path) if summary_path.exists() else []
                if isinstance(summary, list):
                    self._batch_apply_summary(summary)
                    total = len(summary)
                    failed = sum(1 for row in summary if row.get("run_status") in {"FAILED", "ABORTED"})
                    ready = sum(1 for row in summary if row.get("run_status") == "COMPLETED" and row.get("research_ready") is True)
                    partial = sum(1 for row in summary if row.get("run_status") == "COMPLETED" and row.get("research_ready") is not True)
                    self.batch_completed = total
                    self.progress.configure(value=100)
                    self.batch_overall_var.set(f"Завершено {total} из {total} · общий прогресс 100%")
                    self.batch_current_var.set(
                        f"Итог: {ready} готовы к исследованию · {partial} с частичными данными · {failed} ошибок/остановок"
                    )
                    message = (
                        f"Массовый сбор завершён.\n\n"
                        f"Продавцов: {total}\n"
                        f"Готовы к исследованию: {ready}\n"
                        f"С частичными данными: {partial}\n"
                        f"Ошибок/остановок: {failed}\n\n"
                        f"Для передачи результатов используйте output\\batch_latest.zip"
                    )
                else:
                    self.progress.configure(value=100)
                    self.batch_overall_var.set("Массовый сбор завершён")
                    message = "Массовый сбор завершён. Результаты сохранены в папке output."
                messagebox.showinfo(APP_TITLE, message)
                return
            run_id = self.current_run_id or self._newest_run_id_not_in(self.known_run_ids_before)
            if run_id:
                self.current_run_id = run_id
                self._show_result(run_id)
            else:
                self.current_action_var.set("Сбор завершён. Откройте папку результатов.")
                messagebox.showinfo(APP_TITLE, "Сбор завершён, но интерфейс не смог определить идентификатор запуска. Результаты доступны в папке output.")
        else:
            self.status_var.set(f"Ошибка выполнения (код {code})")
            self.current_action_var.set("Сбор завершился с ошибкой. Полученный прогресс и логи сохранены.")
            self._append_log(f"\n[ERROR] Процесс завершился с кодом {code}.\n")
            messagebox.showerror(
                APP_TITLE,
                "Сбор завершился с ошибкой.\n\nТехнические подробности сохранены в журнале. Если запуск успел начаться, его можно будет продолжить с главного экрана.",
            )
            self._refresh_home_data()

    def _handle_fatal(self, detail: str) -> None:
        self._set_access_wait(False)
        try:
            self.progress.stop()
        except Exception:
            pass
        self._set_busy(False)
        self.status_var.set("Ошибка запуска")
        self.current_action_var.set("Не удалось запустить collector.")
        self._append_log("\n[FATAL]\n" + detail + "\n")
        messagebox.showerror(APP_TITLE, "Не удалось запустить процесс. Подробности записаны в output\\gui.log.")

    def _poll_run_progress(self) -> None:
        try:
            if self.proc is not None:
                if self.current_run_mode == "batch":
                    if self.batch_current_run_id and self.batch_current_active:
                        run_pct = self._update_run_progress_from_db(self.batch_current_run_id, update_progress=False)
                        if run_pct is not None:
                            self.batch_last_run_pct = run_pct
                            overall = batch_overall_progress(
                                self.batch_completed,
                                self.batch_total,
                                run_pct,
                                active=self.batch_current_active and self.batch_completed < self.batch_total,
                            )
                            self.progress.configure(value=overall)
                            self.batch_overall_var.set(
                                f"Завершено {self.batch_completed} из {self.batch_total} · "
                                f"текущий продавец {run_pct}% · общий прогресс {overall}%"
                            )
                else:
                    new_run_id = self._newest_run_id_not_in(self.known_run_ids_before)
                    # Resume may deliberately start a fresh run when the checkpoint is stale.
                    if new_run_id and new_run_id != self.current_run_id:
                        self.current_run_id = new_run_id
                        self.run_subtitle_var.set(self.run_subtitle_var.get() + " · начат новый согласованный запуск")
                    elif self.current_run_id is None:
                        self.current_run_id = new_run_id
                    if self.current_run_id:
                        self._update_run_progress_from_db(self.current_run_id)
        except Exception as exc:
            self._write_gui_log(f"[GUI_PROGRESS] {type(exc).__name__}: {exc}\n")
        finally:
            self.root.after(500, self._poll_run_progress)

    def _update_run_progress_from_db(self, run_id: str, update_progress: bool = True) -> int | None:
        db_path = self._database_path()
        if not db_path.exists():
            return None
        conn = sqlite3.connect(db_path, timeout=1)
        conn.row_factory = sqlite3.Row
        run = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if not run:
            conn.close()
            return None
        try:
            scope = json.loads(run["requested_scope_json"])
        except Exception:
            scope = {}
        snapshots = {
            row["contour"]: row
            for row in conn.execute(
                "SELECT contour,state,quality_json,data_json FROM contour_snapshots WHERE run_id=?", (run_id,)
            ).fetchall()
        }
        checkpoints = {
            row["contour"]: json.loads(row["checkpoint_json"])
            for row in conn.execute("SELECT contour,checkpoint_json FROM checkpoints WHERE run_id=?", (run_id,)).fetchall()
        }
        detail_count = conn.execute("SELECT COUNT(*) c FROM detailed_item_observations WHERE run_id=?", (run_id,)).fetchone()["c"]
        conn.close()

        if self.current_run_mode == "batch" and self.batch_current_index and "PROFILE" in snapshots:
            try:
                profile_data = json.loads(snapshots["PROFILE"]["data_json"])
                seller_name = _observed_value(profile_data, "seller_name")
                if seller_name:
                    self._batch_set_row(self.batch_current_index, seller=str(seller_name))
                    self.batch_current_var.set(
                        f"Продавец {self.batch_current_index} из {self.batch_total}: {seller_name}"
                    )
            except Exception:
                pass

        requested = {
            "PROFILE": True,
            "CATALOG": True,
            "DETAILS": bool(scope.get("DETAILS")),
            "REVIEWS": bool(scope.get("REVIEWS")),
            "VISUAL": bool(scope.get("VISUAL")),
            "EXPORT": True,
        }

        completed_weight = 0.0
        active_fraction = 0.0
        total_weight = sum(1 for _key, value in requested.items() if value)
        for contour in ("PROFILE", "CATALOG", "DETAILS", "REVIEWS", "VISUAL"):
            if not requested[contour]:
                self._set_stage(contour, "NOT_REQUESTED", "Не входит в выбранный режим")
                continue
            row = snapshots.get(contour)
            if row:
                q = json.loads(row["quality_json"])
                state = q.get("state", row["state"])
                detail = self._quality_detail(contour, q)
                self._set_stage(contour, state, detail)
                if state in {"COMPLETE", "PARTIAL", "UNKNOWN", "FAILED"}:
                    completed_weight += 1.0
            else:
                detail = "Ожидание"
                if contour == "CATALOG" and "catalog" in checkpoints:
                    cp = checkpoints["catalog"]
                    detail = f"Найдено объявлений: {cp.get('collected', 0)}"
                    self._set_stage_active(contour, detail)
                    active_fraction = max(active_fraction, 0.45)
                elif contour == "DETAILS" and "detailed_items" in checkpoints:
                    cp = checkpoints["detailed_items"]
                    selected = cp.get("selected_ids") or []
                    total = len(selected)
                    detail = f"Обработано: {detail_count}" + (f" из {total}" if total else "")
                    self._set_stage_active(contour, detail)
                    if total:
                        active_fraction = max(active_fraction, min(0.95, detail_count / total))
                    else:
                        active_fraction = max(active_fraction, 0.45)
                elif contour == "REVIEWS" and "reviews" in checkpoints:
                    cp = checkpoints["reviews"]
                    detail = f"Найдено отзывов: {cp.get('collected', 0)}"
                    self._set_stage_active(contour, detail)
                    active_fraction = max(active_fraction, 0.45)
                else:
                    self.stage_detail_vars[contour].set(detail)

        manifest = _safe_json(self._output_dir() / "runs" / run_id / "manifest.json")
        if manifest:
            self._set_stage(
                "EXPORT",
                "COMPLETE" if manifest.get("pack_valid") else "FAILED",
                "Excel и ZIP сформированы" if manifest.get("pack_valid") else "Экспорт требует проверки",
            )
            completed_weight += 1.0
        else:
            source_done = all(
                (not requested[c]) or c in snapshots
                for c in ("PROFILE", "CATALOG", "DETAILS", "REVIEWS", "VISUAL")
            )
            if source_done:
                self._set_stage_active("EXPORT", "Формируются файлы отчёта")
                active_fraction = max(active_fraction, 0.55)

        if not total_weight:
            return 0
        pct = min(96, int((completed_weight + active_fraction) / total_weight * 100))
        if manifest:
            pct = 100
        if update_progress:
            self.progress.configure(value=pct)
        return pct

    @staticmethod
    def _quality_detail(contour: str, quality: dict) -> str:
        collected = quality.get("collected_unique_count")
        expected = quality.get("expected_count")
        expected_state = quality.get("expected_count_state")
        if contour in {"CATALOG", "REVIEWS", "DETAILS"}:
            noun = {"CATALOG": "объявлений", "REVIEWS": "отзывов", "DETAILS": "объявлений"}[contour]
            if expected_state == "KNOWN" and expected is not None:
                return f"{collected or 0} из {expected} {noun}"
            if collected is not None:
                return f"{collected} {noun} собрано; ожидаемое количество не подтверждено"
        reason = quality.get("history_reason")
        if quality.get("state") == "COMPLETE":
            return "Полнота подтверждена"
        if reason:
            return str(reason).replace("_", " ").lower()
        return "Состояние сохранено"

    def _set_stage_active(self, contour: str, detail: str) -> None:
        self.stage_status_vars[contour].set("● Выполняется")
        self.stage_detail_vars[contour].set(detail)
        self.stage_status_labels[contour].configure(style="StageStatus.TLabel")

    def _set_stage(self, contour: str, state: str, detail: str) -> None:
        if state == "COMPLETE":
            text, style = "✓ Готово", "Success.TLabel"
        elif state == "PARTIAL":
            text, style = "⚠ Частично", "Warning.TLabel"
        elif state == "UNKNOWN":
            text, style = "⚠ Не подтверждено", "Warning.TLabel"
        elif state == "FAILED":
            text, style = "✕ Ошибка", "Danger.TLabel"
        elif state == "NOT_REQUESTED":
            text, style = "— Не запрашивалось", "StageStatus.TLabel"
        else:
            text, style = f"○ {STATE_LABELS.get(state, state)}", "StageStatus.TLabel"
        self.stage_status_vars[contour].set(text)
        self.stage_detail_vars[contour].set(detail)
        self.stage_status_labels[contour].configure(style=style)

    def _set_access_wait(self, visible: bool) -> None:
        if visible:
            try:
                timeout_minutes = max(1, int(round(self._config().manual_access_timeout_seconds / 60)))
            except Exception:
                timeout_minutes = 15
            self.access_wait_title_var.set("Требуется действие в открытом окне Avito")
            self.access_wait_info_var.set(
                "Пройдите CAPTCHA / проверку безопасности вручную в открытом браузере. "
                f"Collector будет ждать до {timeout_minutes} мин. После успешной проверки ничего нажимать здесь не нужно — сбор продолжится автоматически. "
                "Не закрывайте окно браузера."
            )
            if not self.access_wait_frame.winfo_ismapped():
                self.access_wait_frame.pack(fill=X, pady=(0, 14), before=self.progress)
        else:
            if hasattr(self, "access_wait_frame"):
                self.access_wait_frame.pack_forget()

    def _toggle_log(self) -> None:
        self.log_visible = not self.log_visible
        if self.log_visible:
            self.log_container.pack(fill=BOTH, expand=True, pady=(10, 0))
            self.log_toggle_button.configure(text="Скрыть технический журнал")
        else:
            self.log_container.pack_forget()
            self.log_toggle_button.configure(text="Показать технический журнал")

    # ---------- Result screen ----------

    def _show_result(self, run_id: str) -> None:
        try:
            summary = self._load_summary(run_id)
        except Exception as exc:
            messagebox.showerror(APP_TITLE, f"Не удалось открыть результат:\n{exc}")
            return
        self.result_summary = summary
        self.current_run_id = run_id
        self.result_title_var.set(summary.seller_name)
        self.result_subtitle_var.set(f"Сбор от {_format_timestamp(summary.started_at)}")

        manifest = _safe_json(summary.run_dir / "manifest.json")
        quality = _safe_json(summary.run_dir / "quality.json")
        summary_json = _safe_json(summary.run_dir / "summary.json")
        self.result_quality_data = quality

        if summary.pack_valid is False:
            self.result_state_label.configure(text="Экспорт требует проверки", style="Danger.TLabel")
            self.result_message_var.set("Структурная проверка исследовательского пакета обнаружила ошибку. Данные и диагностика сохранены; откройте сведения о качестве.")
        elif summary.research_ready is True:
            self.result_state_label.configure(text="Данные готовы для исследования", style="Success.TLabel")
            self.result_message_var.set("Все обязательные контуры выбранного режима подтверждены как полные. Исследовательский пакет и Excel сформированы.")
        elif summary.status == "FAILED":
            self.result_state_label.configure(text="Сбор завершился с ошибкой", style="Danger.TLabel")
            self.result_message_var.set("Полученные данные и диагностические материалы сохранены. Неполный запуск не заменяет подтверждённую историю.")
        else:
            self.result_state_label.configure(text="Данные собраны частично", style="Warning.TLabel")
            self.result_message_var.set("Исследовательский пакет может быть структурно корректным, но один или несколько контуров не подтверждены как полные. Неполные данные не заменяют подтверждённую историю.")

        counts = []
        if summary_json:
            counts.append(f"Каталог: {summary_json.get('catalog_items', 0)}")
            counts.append(f"Подробно: {summary_json.get('detailed_items', 0)}")
            total_reviews = summary_json.get('reviews_records_total', summary_json.get('reviews', 0))
            rated = summary_json.get('reviews_with_rating')
            unrated = summary_json.get('reviews_without_rating')
            if isinstance(rated, int) and isinstance(unrated, int) and (rated or unrated):
                counts.append(f"Отзывы: {total_reviews} записей ({rated} с оценкой, {unrated} без оценки)")
            else:
                counts.append(f"Отзывы: {total_reviews}")
            counts.append(f"Изменения: {summary_json.get('change_events', 0)}")
        self.result_counts_var.set("   ·   ".join(counts))

        for widget in self.result_quality_host.winfo_children():
            widget.destroy()
        contours = quality.get("contours", {}) if quality else {}
        ordered = ("PROFILE", "CATALOG", "DETAILS", "REVIEWS", "VISUAL")
        for contour in ordered:
            state = summary.contour_states.get(contour) or contours.get(contour, {}).get("state") or "UNKNOWN"
            row = ttk.Frame(self.result_quality_host, style="Card.TFrame")
            row.pack(fill=X, pady=3)
            ttk.Label(row, text=CONTOUR_LABELS[contour], style="Stage.TLabel", width=27).pack(side=LEFT)
            q = contours.get(contour, {})
            detail = self._quality_detail(contour, q) if q else ""
            ttk.Label(row, text=detail, style="StageDetail.TLabel").pack(side=LEFT, fill=X, expand=True)
            if state == "COMPLETE":
                text, style = "✓ Полностью", "Success.TLabel"
            elif state == "NOT_REQUESTED":
                text, style = "— Не запрашивалось", "StageStatus.TLabel"
            elif state == "FAILED":
                text, style = "✕ Ошибка", "Danger.TLabel"
            else:
                text, style = "⚠ " + STATE_LABELS.get(state, state), "Warning.TLabel"
            ttk.Label(row, text=text, style=style, width=20, anchor="e").pack(side=RIGHT)

        self.open_excel_button.configure(state="normal" if (summary.run_dir / "report.xlsx").exists() else "disabled")
        self.open_zip_button.configure(state="normal" if (summary.run_dir / "competitor_research_pack.zip").exists() else "disabled")
        self._show_screen("result")
        self.status_var.set("Результат открыт")

    def _load_summary(self, run_id: str) -> RunSummary:
        db_path = self._database_path()
        if not db_path.exists():
            raise FileNotFoundError("База данных ещё не создана")
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT r.*, s.seller_url
            FROM runs r LEFT JOIN sellers s ON s.seller_key=r.seller_key
            WHERE r.run_id=?
            """,
            (run_id,),
        ).fetchone()
        if not row:
            conn.close()
            raise ValueError(f"Run не найден: {run_id}")
        summary = self._summary_from_row(conn, row)
        conn.close()
        return summary

    def _open_quality_details(self) -> None:
        if not self.result_summary:
            return
        dialog = Toplevel(self.root)
        dialog.title("Качество и полнота данных")
        dialog.geometry("820x620")
        dialog.configure(bg=APP_BG)
        outer = ttk.Frame(dialog, style="App.TFrame", padding=18)
        outer.pack(fill=BOTH, expand=True)
        ttk.Label(outer, text="Качество и полнота", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            outer,
            text="Технические статусы показываются здесь отдельно от основного интерфейса.",
            style="Subtitle.TLabel",
        ).pack(anchor="w", pady=(3, 10))
        text = ScrolledText(outer, wrap="word", font=("Consolas", 9))
        text.pack(fill=BOTH, expand=True)
        manifest = _safe_json(self.result_summary.run_dir / "manifest.json")
        quality = _safe_json(self.result_summary.run_dir / "quality.json")
        payload = {
            "run_id": self.result_summary.run_id,
            "status": self.result_summary.status,
            "pack_valid": manifest.get("pack_valid"),
            "research_ready": manifest.get("research_ready"),
            "contour_states": manifest.get("contour_states"),
            "history_eligibility": manifest.get("history_eligibility"),
            "history_reasons": manifest.get("history_reasons"),
            "quality": quality,
            "export_errors": manifest.get("export_errors", []),
        }
        text.insert("1.0", json.dumps(payload, ensure_ascii=False, indent=2))
        text.configure(state="disabled")

    def _open_current_result_dir(self) -> None:
        if self.result_summary:
            self._open_path(self.result_summary.run_dir)

    def _open_current_excel(self) -> None:
        if self.result_summary:
            path = self.result_summary.run_dir / "report.xlsx"
            if path.exists():
                self._open_path(path)

    def _open_current_zip(self) -> None:
        if self.result_summary:
            path = self.result_summary.run_dir / "competitor_research_pack.zip"
            if path.exists():
                self._open_path(path)

    def _rerun_current(self) -> None:
        if not self.result_summary:
            return
        if self.result_summary.seller_url:
            self.url_var.set(self.result_summary.seller_url)
        self._show_screen("home")
        self.url_entry.focus_set()

    def _back_home(self) -> None:
        self._refresh_home_data()
        self._show_screen("home")

    # ---------- Settings / diagnostics ----------

    def _open_settings(self) -> None:
        dialog = Toplevel(self.root)
        dialog.title("Настройки / Диагностика")
        dialog.geometry("760x560")
        dialog.minsize(680, 500)
        dialog.configure(bg=APP_BG)
        dialog.transient(self.root)

        outer = ttk.Frame(dialog, style="App.TFrame", padding=20)
        outer.pack(fill=BOTH, expand=True)
        ttk.Label(outer, text="Настройки / Диагностика", style="Title.TLabel").pack(anchor="w")
        ttk.Label(outer, text="Технические функции, которые не нужны для обычного запуска.", style="Subtitle.TLabel").pack(anchor="w", pady=(3, 14))

        card = ttk.Frame(outer, style="Card.TFrame", padding=16)
        card.pack(fill=X)
        ttk.Label(card, text="Конфигурация", style="CardTitle.TLabel").pack(anchor="w")
        config_display = StringVar(value=self.config_var.get())
        ttk.Label(card, textvariable=config_display, style="Muted.TLabel", wraplength=650).pack(anchor="w", pady=(4, 10))
        cfg_actions = ttk.Frame(card, style="Card.TFrame")
        cfg_actions.pack(fill=X)
        ttk.Button(cfg_actions, text="Открыть config.toml", style="Small.TButton", command=self._open_config).pack(side=LEFT)

        def choose_config() -> None:
            path = filedialog.askopenfilename(initialdir=self.base, title="Выберите config.toml", filetypes=[("TOML", "*.toml"), ("Все файлы", "*.*")], parent=dialog)
            if path:
                self.config_var.set(path)
                config_display.set(path)
                self._load_defaults_from_config()
                self._refresh_home_data()

        ttk.Button(cfg_actions, text="Выбрать другой файл", style="Small.TButton", command=choose_config).pack(side=LEFT, padx=(8, 0))

        diag = ttk.Frame(outer, style="Card.TFrame", padding=16)
        diag.pack(fill=X, pady=(12, 0))
        ttk.Label(diag, text="Диагностика", style="CardTitle.TLabel").pack(anchor="w")
        row1 = ttk.Frame(diag, style="Card.TFrame")
        row1.pack(fill=X, pady=(10, 0))
        ttk.Button(row1, text="Проверить базу данных", style="Small.TButton", command=self._db_check_direct).pack(side=LEFT)
        ttk.Button(row1, text="Последний run.log", style="Small.TButton", command=self._open_latest_log).pack(side=LEFT, padx=(8, 0))
        ttk.Button(row1, text="gui.log", style="Small.TButton", command=self._open_gui_log).pack(side=LEFT, padx=(8, 0))
        row2 = ttk.Frame(diag, style="Card.TFrame")
        row2.pack(fill=X, pady=(8, 0))
        ttk.Button(row2, text="Папка программы", style="Small.TButton", command=lambda: self._open_path(self.base)).pack(side=LEFT)
        ttk.Button(row2, text="Папка результатов", style="Small.TButton", command=self._open_output).pack(side=LEFT, padx=(8, 0))
        ttk.Button(row2, text="Скопировать диагностику", style="Small.TButton", command=self._copy_diagnostics).pack(side=LEFT, padx=(8, 0))

        note = ttk.Frame(outer, style="Card.TFrame", padding=16)
        note.pack(fill=X, pady=(12, 0))
        ttk.Label(note, text="Для поддержки", style="CardTitle.TLabel").pack(anchor="w")
        ttk.Label(
            note,
            text="Если сбор ведёт себя неожиданно, нажмите «Скопировать диагностику» и пришлите полученный текст вместе с последним run.log.",
            style="Muted.TLabel",
            wraplength=650,
        ).pack(anchor="w", pady=(4, 0))

    def _open_config(self) -> None:
        path = Path(self.config_var.get())
        if not path.exists():
            messagebox.showerror(APP_TITLE, f"Файл не найден:\n{path}")
            return
        self._open_path(path)

    def _db_check_direct(self) -> None:
        try:
            db_path = self._database_path()
            if not db_path.exists():
                messagebox.showinfo(APP_TITLE, "База данных ещё не создана. Она появится после первого запуска.")
                return
            conn = sqlite3.connect(db_path)
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            version_row = conn.execute("SELECT MAX(version) FROM schema_meta").fetchone()
            version = int(version_row[0] or 0)
            conn.close()
            if integrity == "ok" and version <= DB_SCHEMA_VERSION:
                messagebox.showinfo(APP_TITLE, f"База данных исправна.\nSchema version: {version}")
            else:
                messagebox.showwarning(APP_TITLE, f"Проверка БД требует внимания.\nIntegrity: {integrity}\nSchema: {version}")
        except Exception as exc:
            messagebox.showerror(APP_TITLE, f"Не удалось проверить БД:\n{exc}")

    def _copy_diagnostics(self) -> None:
        try:
            cfg = self._config()
            db_path = self._database_path()
            schema = "not-created"
            latest = None
            if db_path.exists():
                conn = sqlite3.connect(db_path)
                conn.row_factory = sqlite3.Row
                try:
                    schema_row = conn.execute("SELECT MAX(version) v FROM schema_meta").fetchone()
                    schema = str(schema_row["v"] or 0)
                    latest = conn.execute("SELECT run_id,status,started_at,error FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()
                finally:
                    conn.close()
            latest_log = newest_run_log(self._output_dir())
            lines = [
                f"Collector: {__version__}",
                f"Build ID: {BUILD_ID}",
                f"Extraction semantics: {EXTRACTION_SEMANTIC_VERSION}",
                f"Module: {Path(__file__).resolve()}",
                f"Python: {sys.version.split()[0]}",
                f"Platform: {sys.platform}",
                f"DB schema: {schema} / supported {DB_SCHEMA_VERSION}",
                f"Config: {self.config_var.get()}",
                f"Database: {db_path}",
                f"Output: {self._output_dir()}",
                f"Browser channel: {cfg.browser_channel}",
                f"Headless: {cfg.headless}",
                f"Latest run.log: {latest_log or 'none'}",
            ]
            if latest:
                lines += [
                    f"Last run: {latest['run_id']}",
                    f"Last status: {latest['status']}",
                    f"Last started: {latest['started_at']}",
                    f"Last error: {latest['error'] or 'none'}",
                ]
            payload = "\n".join(lines)
            self.root.clipboard_clear()
            self.root.clipboard_append(payload)
            self.root.update()
            messagebox.showinfo(APP_TITLE, "Диагностическая информация скопирована в буфер обмена.")
        except Exception as exc:
            messagebox.showerror(APP_TITLE, f"Не удалось собрать диагностику:\n{exc}")

    # ---------- Utilities ----------

    def _show_screen(self, name: str) -> None:
        for frame in (self.home_frame, self.run_frame, self.result_frame):
            frame.pack_forget()
        target = {"home": self.home_frame, "run": self.run_frame, "result": self.result_frame}[name]
        target.pack(fill=BOTH, expand=True)

    def _set_busy(self, busy: bool) -> None:
        state = "disabled" if busy else "normal"
        try:
            self.start_button.configure(state=state)
            self.resume_button.configure(state=state)
        except Exception:
            pass

    def _append_log(self, text: str) -> None:
        try:
            self.log_text.insert(END, text)
            self.log_text.see(END)
        except Exception:
            pass

    def _write_gui_log(self, text: str) -> None:
        try:
            path = self.base / "output" / "gui.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(text)
        except Exception:
            pass

    def _all_run_ids(self) -> set[str]:
        try:
            db_path = self._database_path()
            if not db_path.exists():
                return set()
            conn = sqlite3.connect(db_path)
            rows = conn.execute("SELECT run_id FROM runs").fetchall()
            conn.close()
            return {row[0] for row in rows}
        except Exception:
            return set()

    def _newest_run_id_not_in(self, known: set[str]) -> str | None:
        try:
            db_path = self._database_path()
            if not db_path.exists():
                return None
            conn = sqlite3.connect(db_path)
            rows = conn.execute("SELECT run_id FROM runs ORDER BY started_at DESC LIMIT 20").fetchall()
            conn.close()
            for row in rows:
                if row[0] not in known:
                    return str(row[0])
        except Exception:
            return None
        return None

    def _open_output(self) -> None:
        try:
            path = self._output_dir()
            path.mkdir(parents=True, exist_ok=True)
            self._open_path(path)
        except Exception as exc:
            messagebox.showerror(APP_TITLE, f"Не удалось открыть результаты:\n{exc}")

    def _open_latest_log(self) -> None:
        try:
            log = newest_run_log(self._output_dir())
            if log is None:
                messagebox.showinfo(APP_TITLE, "Логи run ещё не созданы.")
                return
            self._open_path(log)
        except Exception as exc:
            messagebox.showerror(APP_TITLE, f"Не удалось открыть лог:\n{exc}")

    def _open_gui_log(self) -> None:
        path = self.base / "output" / "gui.log"
        if not path.exists():
            messagebox.showinfo(APP_TITLE, "gui.log ещё не создан.")
            return
        self._open_path(path)

    @staticmethod
    def _open_path(path: Path) -> None:
        path = path.resolve()
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])

    def _on_close(self) -> None:
        if self.proc is not None:
            messagebox.showwarning(
                APP_TITLE,
                "Сейчас идёт сбор. Не закрывайте интерфейс до завершения: прогресс сохраняется по контрольным точкам, но принудительное закрытие окна может оставить запуск незавершённым.",
            )
            return
        self.root.destroy()


def main() -> None:
    try:
        root = Tk()
        CollectorGUI(root)
        root.mainloop()
    except Exception:
        detail = traceback.format_exc()
        try:
            base = project_root()
            path = base / "output" / "gui_startup_error.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(detail, encoding="utf-8")
        except Exception:
            pass
        try:
            messagebox.showerror(APP_TITLE, "Ошибка запуска интерфейса. См. output\\gui_startup_error.log")
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
