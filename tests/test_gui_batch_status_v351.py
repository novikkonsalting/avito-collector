from __future__ import annotations

import json
import os
from pathlib import Path
from tkinter import Tk

import pytest

if os.name != "nt" and not os.environ.get("DISPLAY"):
    pytest.skip("GUI regression requires a display (or xvfb-run)", allow_module_level=True)

from avito_collector import EXTRACTION_SEMANTIC_VERSION, __version__
from avito_collector.db import Database
from avito_collector.gui import CollectorGUI


def _write_config(tmp_path: Path) -> Path:
    root = Path(__file__).parents[1]
    text = (root / "config.example.toml").read_text(encoding="utf-8")
    text = text.replace('output_dir = "output"', f'output_dir = "{(tmp_path / "output").as_posix()}"')
    text = text.replace('database_path = "data/avito_intelligence.db"', f'database_path = "{(tmp_path / "collector.db").as_posix()}"')
    text = text.replace('user_data_dir = "data/browser_profile"', f'user_data_dir = "{(tmp_path / "browser_profile").as_posix()}"')
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _quality(state: str, reason: str, collected=None, expected=None, expected_state="UNKNOWN") -> dict:
    return {
        "state": state,
        "history_eligible": state == "COMPLETE",
        "history_reason": reason,
        "expected_count": expected,
        "expected_count_state": expected_state,
        "collected_unique_count": collected,
        "parsed_count": collected,
        "failed_count": 0,
        "coverage_pct": 100.0 if expected and collected == expected else None,
        "stop_reason": None,
        "completion_evidence": [],
        "warnings": [],
        "diagnostics": {},
    }


def test_batch_gui_uses_current_run_id_and_preserves_per_seller_statuses(tmp_path: Path):
    root = Tk()
    root.withdraw()
    gui = None
    db = None
    try:
        gui = CollectorGUI(root)
        config = _write_config(tmp_path)
        gui.config_var.set(str(config))

        urls = ["https://www.avito.ru/brands/one", "https://www.avito.ru/brands/two"]
        gui.current_run_mode = "batch"
        gui._prepare_batch_screen(urls, "Стандартный", "N", 10)

        assert gui.batch_tree.item(gui.batch_row_ids[1], "values")[2] == "○ Ожидание"
        assert gui.batch_tree.item(gui.batch_row_ids[2], "values")[2] == "○ Ожидание"

        gui._interpret_stream_line('BATCH_EVENT {"event":"start","index":1,"total":2,"seller":"https://www.avito.ru/brands/one"}\n')
        assert gui.batch_tree.item(gui.batch_row_ids[1], "values")[2] == "● Запуск…"

        db = Database(tmp_path / "collector.db")
        db.upsert_seller("seller-1", urls[0], "seller-1", "HIGH")
        scope = {"PROFILE": True, "CATALOG": True, "DETAILS": True, "REVIEWS": True, "VISUAL": True, "DETAILS_MODE": "N", "DETAILS_N": 10}
        db.create_run("run-1", "seller-1", "IN_PROGRESS", __version__, EXTRACTION_SEMANTIC_VERSION, scope)
        profile_data = {
            "seller_name": {"state": "KNOWN", "value": "Продавец Один", "source": "fixture", "evidence": None, "confidence": "HIGH"}
        }
        db.save_snapshot("run-1", "PROFILE", _quality("COMPLETE", "PROFILE_OK"), profile_data, EXTRACTION_SEMANTIC_VERSION)
        db.save_checkpoint("run-1", "catalog", {"collected": 37, "item_ids": [str(i) for i in range(37)]})

        gui._interpret_stream_line('BATCH_EVENT {"event":"run_started","index":1,"total":2,"seller":"https://www.avito.ru/brands/one","run_id":"run-1"}\n')
        assert gui.batch_current_run_id == "run-1"
        assert gui.batch_tree.item(gui.batch_row_ids[1], "values")[2] == "● Выполняется"

        run_pct = gui._update_run_progress_from_db("run-1", update_progress=False)
        assert run_pct is not None and 0 < run_pct < 100
        assert gui.stage_status_vars["PROFILE"].get() == "✓ Готово"
        assert gui.stage_status_vars["CATALOG"].get() == "● Выполняется"
        assert "Продавец Один" in gui.batch_tree.item(gui.batch_row_ids[1], "values")[1]

        gui._interpret_stream_line('BATCH_EVENT {"event":"done","index":1,"total":2,"seller":"https://www.avito.ru/brands/one","run_id":"run-1","run_status":"COMPLETED","research_ready":false}\n')
        assert gui.batch_tree.item(gui.batch_row_ids[1], "values")[2] == "⚠ Завершён, данные частичные"
        assert int(float(gui.progress["value"])) == 50
        assert gui.batch_current_active is False

        gui._interpret_stream_line('BATCH_EVENT {"event":"start","index":2,"total":2,"seller":"https://www.avito.ru/brands/two"}\n')
        assert gui.batch_tree.item(gui.batch_row_ids[1], "values")[2] == "⚠ Завершён, данные частичные"
        assert gui.batch_tree.item(gui.batch_row_ids[2], "values")[2] == "● Запуск…"
        assert int(float(gui.progress["value"])) == 50
    finally:
        if db is not None:
            db.close()
        if gui is not None:
            try:
                gui.root.after_cancel(gui.root.after(1, lambda: None))
            except Exception:
                pass
        root.destroy()
