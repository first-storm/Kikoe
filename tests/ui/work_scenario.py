"""Drive every kind of foreground work through a real main window.

Run by ``test_window.py`` in its own process. The services that need a network or a
microphone are replaced; the controllers, the window and the activity tracker are real.
"""

import asyncio
import struct
import tempfile
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

from tests.helpers import file_caps
from tests.ui.window_scenario import run_scenario, settle

from gi.repository import Gio, GLib  # isort: skip  # after window_scenario chose the GTK version

from kikoe.core.activity import Stage
from kikoe.core.audio_source import AudioSource
from kikoe.core.choice import ModelChoice
from kikoe.core.models import (
    ApiKind,
    ModelSpec,
    Note,
    Recording,
    RecordingSource,
    Segment,
    TranscriptionState,
)
from kikoe.providers.base import FileTranscriptCallback, TranscriptionOptions
from kikoe.services.importer import ImportStage, ProgressCallback
from kikoe.storage.notes import NoteRepository
from kikoe.storage.providers import ProviderRepository

if TYPE_CHECKING:
    from kikoe.ui.window import Window


class HeldWorkflow:
    """Stands in for the cloud: every transcription waits until the test lets it finish."""

    def __init__(self, notes: NoteRepository) -> None:
        self._notes = notes
        self.calls: list[str] = []
        self.release = asyncio.Event()

    async def import_file(
        self,
        path: Path,
        note_id: str | None,
        choice: ModelChoice,
        options: TranscriptionOptions,
        *,
        on_progress: ProgressCallback,
        on_update: FileTranscriptCallback,
    ) -> Note:
        assert note_id is not None
        return await self._hold("import", note_id, on_progress)

    async def retranscribe(
        self,
        note_id: str,
        recording: Recording,
        choice: ModelChoice,
        options: TranscriptionOptions,
        *,
        on_progress: ProgressCallback,
        on_update: FileTranscriptCallback,
    ) -> Note:
        return await self._hold("retranscribe", note_id, on_progress)

    async def transcribe_pending(
        self,
        note_id: str,
        recording: Recording,
        choice: ModelChoice,
        options: TranscriptionOptions,
        *,
        on_progress: ProgressCallback,
        on_update: FileTranscriptCallback,
    ) -> Note:
        return await self._hold("upload", note_id, on_progress)

    async def _hold(self, call: str, note_id: str, on_progress: ProgressCallback) -> Note:
        self.calls.append(call)
        on_progress(ImportStage.TRANSCRIBING, 0, 1)
        await self.release.wait()
        self.release.clear()
        return await self._notes.get_note(note_id)


class OneSecondRecorder:
    """Delivers one second of sound and then waits to be stopped."""

    sample_rate = 16000

    def __init__(self) -> None:
        self._stopped = asyncio.Event()

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        self._stopped.set()

    async def pause(self) -> None:
        pass

    async def resume(self) -> None:
        pass

    async def chunks(self) -> AsyncIterator[bytes]:
        yield struct.pack("<h", 1000) * self.sample_rate
        await self._stopped.wait()


async def until(condition: Callable[[], bool]) -> None:
    """Wait for a step that loads an SDK or runs ffmpeg, which takes longer on a busy machine."""
    async with asyncio.timeout(10):
        while not condition():
            await settle(0.1)


def is_idle(window: Window) -> bool:
    """Everything a user can start is offered again and the note can be edited."""
    return (
        window._work.can_start
        and window._work.stage is Stage.IDLE
        and window.bottom_bar.state_stack.get_visible_child_name() == "idle"
        and window.note_view._editable
        and all(
            window.get_action_enabled(name)
            for name in ("import-audio", "start-recording", "retry-recording", "new-note")
        )
        and not window.get_action_enabled("cancel-import")
    )


async def open_note_with_audio(window: Window, notes: NoteRepository) -> Recording:
    """Show a note whose one recording failed but kept its audio."""
    source = Path(tempfile.mkdtemp()) / "speech.ogg"
    source.write_bytes(b"OggS fake audio")
    recording = Recording(
        "kept",
        datetime.now(UTC),
        timedelta(seconds=3),
        RecordingSource.RECORDED,
        "Test",
        "whisper-1",
        (Segment("Hello"),),
        audio_path=await notes.store_audio(source, "kept"),
        transcription_state=TranscriptionState.FAILED,
    )
    note = await notes.add_recording(None, "Meeting", recording)
    await settle()
    window.select_note(note.note_id)
    await settle()
    return recording


async def scenario(
    window: Window,
    providers: ProviderRepository,
    notes: NoteRepository,
    result: dict[str, object],
) -> None:
    provider = await providers.add_provider(
        "Test", ApiKind.OPENAI, "https://example.test/v1", "key"
    )
    await providers.save_model(provider.provider_id, ModelSpec("whisper-1", "Whisper", file_caps()))
    recording = await open_note_with_audio(window, notes)
    workflow = HeldWorkflow(notes)
    window._transcribe._workflow = workflow  # pyright: ignore[reportAttributeAccessIssue]  # test double
    assert is_idle(window), "the window must start idle"
    await import_scenario(window, workflow, recording, result)
    await saved_recording_scenario(window, workflow, recording, result)
    await recording_scenario(window, workflow, result)


def submit_retranscription(window: Window) -> None:
    """Press Transcribe in the dialog that is open."""
    from kikoe.ui.retranscribe_dialog import RetranscribeDialog

    dialog = window.get_visible_dialog()
    assert isinstance(dialog, RetranscribeDialog)
    dialog.transcribe_button.emit("clicked")


async def import_scenario(
    window: Window, workflow: HeldWorkflow, recording: Recording, result: dict[str, object]
) -> None:
    """Start an import while a dialog that can start another job is still open."""
    target = GLib.Variant("s", recording.recording_id)
    window.activate_action("win.retranscribe-recording", target)
    await settle()
    window._transcribe.import_path(Path("talk.mp3"))
    await settle()
    result["an_import_offers_cancel_and_blocks_new_work"] = (
        workflow.calls == ["import"]
        and window._work.stage is Stage.TRANSCRIBING
        and window.get_action_enabled("cancel-import")
        and not window.get_action_enabled("import-audio")
        and not window.get_action_enabled("start-recording")
    )
    submit_retranscription(window)
    window._transcribe.import_path(Path("second.mp3"))
    action = Gio.SimpleAction.new("handlers-ignore-their-action", None)
    window._transcribe.on_retry_recording(action, target)
    window._recorder.on_start(action, None)
    await settle()
    activity = window._work.activity
    result["no_other_job_starts_on_top_of_an_import"] = (
        workflow.calls == ["import"] and activity.importing and not activity.recording
    )
    window.activate_action("win.cancel-import", None)
    await settle()
    result["cancelling_an_import_returns_to_idle"] = is_idle(window)


async def saved_recording_scenario(
    window: Window, workflow: HeldWorkflow, recording: Recording, result: dict[str, object]
) -> None:
    """Re-transcribe and retry a recording that is already in the note."""
    target = GLib.Variant("s", recording.recording_id)
    for action, call, check in (
        ("win.retranscribe-recording", "retranscribe", "a_retranscription_returns_to_idle"),
        ("win.retry-recording", "upload", "a_retry_returns_to_idle"),
    ):
        workflow.calls.clear()
        window.activate_action(action, target)
        await settle()
        if call == "retranscribe":
            submit_retranscription(window)
            await settle()
        running = workflow.calls == [call] and not window.note_view._editable
        workflow.release.set()
        await settle()
        result[check] = running and is_idle(window)


async def recording_scenario(
    window: Window, workflow: HeldWorkflow, result: dict[str, object]
) -> None:
    """Record, stop, and cancel the upload that follows."""
    workflow.calls.clear()
    window.activate_action("win.start-recording", None)
    await until(lambda: window._work.stage is Stage.RECORDING)
    window.activate_action("win.stop-recording", None)
    await until(lambda: bool(workflow.calls))
    activity = window._work.activity
    result["a_finished_recording_is_uploaded"] = (
        workflow.calls == ["upload"]
        and activity.recording
        and activity.importing
        and window.get_action_enabled("cancel-import")
    )
    window.activate_action("win.cancel-import", None)
    await settle()
    note = window.note
    result["cancelling_the_upload_ends_the_recording_too"] = (
        is_idle(window) and note is not None and len(note.recordings) == 2
    )


def main() -> None:
    from kikoe.ui import recording_controller

    captures = Path(tempfile.mkdtemp())

    def capture_dir() -> Path:
        return captures

    def create_recorder(_source: AudioSource, _device: str | None) -> OneSecondRecorder:
        return OneSecondRecorder()

    with (
        patch.object(recording_controller, "capture_dir", capture_dir),
        patch.object(recording_controller, "create_recorder", create_recorder),
    ):
        run_scenario(scenario)


if __name__ == "__main__":
    main()
