from pathlib import Path

from avito_collector.gui import (
    build_batch_command,
    build_collect_command,
    build_resume_command,
    newest_run_log,
    normalize_seller_url,
    parse_seller_urls,
)


def test_collect_command_n():
    cmd = build_collect_command("python.exe", "https://www.avito.ru/brands/x", "config.toml", "N", 12)
    assert cmd == [
        "python.exe", "-m", "avito_collector.cli", "collect",
        "https://www.avito.ru/brands/x", "--config", "config.toml",
        "--details", "N", "--n", "12",
    ]


def test_collect_command_all_has_no_n():
    cmd = build_collect_command("python.exe", "https://www.avito.ru/brands/x", "config.toml", "all", 12)
    assert "--n" not in cmd


def test_resume_and_batch_commands():
    assert build_resume_command("python.exe", "abc", "cfg.toml")[-3:] == ["abc", "--config", "cfg.toml"]
    assert build_batch_command("python.exe", "sellers.txt", "cfg.toml")[-3:] == ["sellers.txt", "--config", "cfg.toml"]


def test_newest_run_log(tmp_path: Path):
    older = tmp_path / "runs" / "a" / "run.log"
    newer = tmp_path / "runs" / "b" / "run.log"
    older.parent.mkdir(parents=True)
    newer.parent.mkdir(parents=True)
    older.write_text("old", encoding="utf-8")
    newer.write_text("new", encoding="utf-8")
    older.touch()
    import os, time
    now = time.time()
    os.utime(older, (now - 10, now - 10))
    os.utime(newer, (now, now))
    assert newest_run_log(tmp_path) == newer


def test_batch_command_supports_friendly_depth_override():
    cmd = build_batch_command("python.exe", "sellers.txt", "cfg.toml", "N", 15)
    assert cmd[-4:] == ["--details", "N", "--n", "15"]
    full = build_batch_command("python.exe", "sellers.txt", "cfg.toml", "all", 15)
    assert full[-2:] == ["--details", "all"]
    assert "--n" not in full


def test_pasted_batch_text_extracts_and_deduplicates_urls():
    payload = """Продавцы:\nhttps://www.avito.ru/brands/a\nhttps://www.avito.ru/brands/b\nповтор https://www.avito.ru/brands/a\n"""
    assert parse_seller_urls(payload) == [
        "https://www.avito.ru/brands/a",
        "https://www.avito.ru/brands/b",
    ]


def test_avito_url_without_scheme_is_normalized_for_direct_paste():
    assert normalize_seller_url("www.avito.ru/brands/megastok") == "https://www.avito.ru/brands/megastok"
    assert parse_seller_urls("avito.ru/brands/a\nwww.avito.ru/brands/b") == [
        "https://avito.ru/brands/a",
        "https://www.avito.ru/brands/b",
    ]


def test_batch_status_labels_separate_technical_completion_from_research_readiness():
    from avito_collector.gui import batch_result_label
    assert batch_result_label("COMPLETED", True) == "✓ Готов к исследованию"
    assert batch_result_label("COMPLETED", False) == "⚠ Завершён, данные частичные"
    assert batch_result_label("FAILED", False) == "✕ Ошибка"
    assert batch_result_label("IN_PROGRESS", None) == "● Выполняется"


def test_batch_overall_progress_includes_live_current_seller_progress():
    from avito_collector.gui import batch_overall_progress
    assert batch_overall_progress(0, 5, 0, active=True) == 0
    assert batch_overall_progress(1, 5, 50, active=True) == 30
    assert batch_overall_progress(4, 5, 75, active=True) == 95
    assert batch_overall_progress(5, 5, 0, active=False) == 100
