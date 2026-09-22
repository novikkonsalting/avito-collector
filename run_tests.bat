@echo off
setlocal EnableExtensions
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] .venv not found. Run install_windows.bat first.
  pause
  exit /b 1
)
set "PYTHONPATH=%CD%\src"

REM Run deterministic/unit suites in one process.
".venv\Scripts\python.exe" -m pytest -q ^
  tests\test_acceptance.py ^
  tests\test_browser_access_wait.py ^
  tests\test_cdp_transport.py ^
  tests\test_clean_install_contract.py ^
  tests\test_config.py ^
  tests\test_structured_state.py ^
  tests\test_gui_helpers.py ^
  tests\test_gui_batch_status_v351.py ^
  tests\test_imports.py ^
  tests\test_live_regressions_v31.py ^
  tests\test_regressions_v32.py ^
  tests\test_self_review.py
if errorlevel 1 goto :fail

REM Run browser/live-derived/v3.4-v3.5 mass-run regressions in isolated pytest processes.
REM Some v3.4 tests are non-browser, but keeping mixed/browser files isolated avoids browser-process
REM accumulation on machines where Chromium shutdown is slow and makes a failing case obvious.
for %%T in (
  "tests/test_dom_fixtures.py::test_seller_fixture"
  "tests/test_dom_fixtures.py::test_catalog_fixture"
  "tests/test_dom_fixtures.py::test_item_fixture"
  "tests/test_dom_fixtures.py::test_review_fixture"
  "tests/test_dom_live_v31.py::test_live_storefront_semantics_fixture"
  "tests/test_dom_live_v32.py::test_large_tabbed_storefront_profile_catalog_and_reviews_navigation"
  "tests/test_regressions_v34.py::test_true_empty_markerless_catalog_is_complete_with_known_zero"
  "tests/test_regressions_v34.py::test_primary_card_native_id_survives_href_without_suffix"
  "tests/test_regressions_v34.py::test_review_ordinal_star_styles_resolve_three_of_five"
  "tests/test_regressions_v34.py::test_review_ordinal_star_styles_resolve_five_of_five"
  "tests/test_regressions_v34.py::test_rated_badge_mismatch_blocks_review_completeness"
  "tests/test_regressions_v34.py::test_refresh_seller_identity_after_late_public_sellerid"
  "tests/test_regressions_v34.py::test_batch_creates_clean_transport_zip"
  "tests/test_regressions_v34.py::test_gallery_total_can_be_proved_by_complete_visible_thumbnail_set"
  "tests/test_regressions_v35.py::test_filtered_zero_card_view_expands_when_expected_positive"
  "tests/test_regressions_v35.py::test_catalog_internal_scroll_surface_loads_late_card"
  "tests/test_regressions_v35.py::test_identified_local_fallback_uses_native_id_when_href_has_no_suffix"
  "tests/test_regressions_v35.py::test_rating_reads_deep_svg_use_filled_empty_transition"
  "tests/test_regressions_v35.py::test_rating_reads_five_deep_svg_filled_stars"
  "tests/test_regressions_v35.py::test_review_tab_plain_text_leaf_bubbles_to_unmarked_react_like_parent"
  "tests/test_regressions_v35.py::test_catalog_reconciliation_distinguishes_duplicate_containers"
  "tests/test_regressions_v35.py::test_reviews_internal_scroll_loads_missing_rated_rows"
) do (
  echo.
  echo [DOM] %%~T
  ".venv\Scripts\python.exe" -m pytest -q %%~T
  if errorlevel 1 goto :fail
)

echo.
echo [OK] All deterministic and DOM regression tests passed.
pause
exit /b 0

:fail
echo.
echo [ERROR] Tests failed.
pause
exit /b 1
