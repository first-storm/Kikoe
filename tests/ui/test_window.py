"""The real main window, driven in a separate process with a display."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.gtk

ROOT = Path(__file__).resolve().parents[2]


def run_scenario(name: str) -> dict[str, object]:
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        pytest.skip("A display is required to open the main window")
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).with_name(name))],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={**os.environ, "PYTHONPATH": os.pathsep.join((str(ROOT / "src"), str(ROOT)))},
    )
    lines = [line for line in completed.stdout.splitlines() if line.startswith("RESULT ")]
    assert lines, completed.stdout + completed.stderr
    return json.loads(lines[-1].removeprefix("RESULT "))


@pytest.fixture(scope="module")
def outcome() -> dict[str, object]:
    return run_scenario("window_scenario.py")


@pytest.fixture(scope="module")
def work_outcome() -> dict[str, object]:
    return run_scenario("work_scenario.py")


def test_the_window_opens_without_errors(outcome: dict[str, object]) -> None:
    assert "error" not in outcome, outcome.get("error")


def test_every_window_action_is_registered(outcome: dict[str, object]) -> None:
    assert outcome.get("missing_actions") == []


@pytest.mark.parametrize(
    "check",
    [
        "new_note_waits_for_a_provider",
        "new_note_enabled_with_a_provider",
        "new_note_opens_without_saving",
        "new_note_prefills_and_selects_title",
        "new_note_rejects_blank_titles",
        "new_note_cancel_does_not_save",
        "new_note_action_creates_and_selects",
        "new_note_saves_trimmed_custom_title",
        "new_note_prevents_duplicate_saves",
        "new_note_failure_preserves_input",
        "new_note_can_retry_after_failure",
        "lists_both_notes",
        "opens_selected_note",
        "highlights_selected_row",
        "search_narrows_the_list",
        "no_match_placeholder",
        "leaving_search_restores_the_list",
        "display_toggles_keep_the_last_choice",
        "stale_reload_does_not_replace_the_new_note",
        "failed_note_read_allows_automatic_reload",
        "close_failure_allows_retry",
        "close_retry_finishes_shutdown",
    ],
)
def test_sidebar_behavior(outcome: dict[str, object], check: str) -> None:
    assert outcome.get(check) is True


@pytest.mark.parametrize(
    "check",
    [
        "find_counts_the_matches_in_the_note",
        "replace_continues_after_the_inserted_text",
        "each_replace_is_its_own_undo_step",
        "replace_all_saves_every_match",
        "one_undo_reverts_replace_all",
        "an_invalid_pattern_is_reported",
        "closing_find_clears_the_matches",
    ],
)
def test_find_and_replace_behavior(outcome: dict[str, object], check: str) -> None:
    assert outcome.get(check) is True


@pytest.mark.parametrize(
    "check",
    ["a_refused_drop_starts_no_import", "a_drop_is_refused_while_import_is_unavailable"],
)
def test_dropped_files(outcome: dict[str, object], check: str) -> None:
    assert outcome.get(check) is True


@pytest.mark.parametrize(
    "check",
    [
        "an_import_offers_cancel_and_blocks_new_work",
        "no_other_job_starts_on_top_of_an_import",
        "cancelling_an_import_returns_to_idle",
        "a_retranscription_returns_to_idle",
        "a_retry_returns_to_idle",
        "a_finished_recording_is_uploaded",
        "cancelling_the_upload_ends_the_recording_too",
    ],
)
def test_foreground_work(work_outcome: dict[str, object], check: str) -> None:
    assert "error" not in work_outcome, work_outcome.get("error")
    assert work_outcome.get(check) is True
