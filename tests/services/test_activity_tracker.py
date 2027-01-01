"""One job runs at a time, always ends, and closing a window never loses a recording."""

import asyncio
from collections.abc import Callable, Coroutine

import pytest

from kikoe.core.activity import Stage
from kikoe.services.activity import ActivityTracker
from tests.helpers import run_async


class Steps:
    """Records the order in which the shutdown steps ran."""

    def __init__(self) -> None:
        self.log: list[str] = []

    def step(self, name: str):  # a tiny coroutine factory used only here
        async def run() -> None:
            self.log.append(name)

        return run


class Tracked:
    """A tracker whose tasks the test can reach and whose callbacks are logged."""

    def __init__(self) -> None:
        self.log: list[str] = []
        self.tasks: list[asyncio.Task[None]] = []
        self.tracker = ActivityTracker(self._start, lambda: self.log.append("idle"))

    def _start(self, work: Coroutine[None, None, None]) -> asyncio.Task[None]:
        self.tasks.append(asyncio.ensure_future(work))
        return self.tasks[-1]

    def record(self, work: Coroutine[None, None, None]) -> bool:
        return self.tracker.start_recording(work, lambda: self.log.append("recording ended"))

    def transcribe(self, work: Coroutine[None, None, None]) -> bool:
        return self.tracker.start_file_job(work, self.cancelled)

    def cancelled(self) -> None:
        self.log.append("cancelled")

    async def end(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


async def forever() -> None:
    await asyncio.Event().wait()


async def nothing() -> None:
    pass


async def wind_down(tracker: ActivityTracker, steps: Steps) -> None:
    await tracker.wind_down(
        wait_edits=steps.step("edits"),
        finish_playback=steps.step("playback"),
        stop_recording=steps.step("stop"),
    )


def start_recording(tracked: Tracked) -> None:
    assert tracked.record(forever())


def start_file_job(tracked: Tracked) -> None:
    assert tracked.transcribe(forever())


def write_recovered_audio(tracked: Tracked) -> None:
    tracked.tracker.start_recovery(forever())
    tracked.tracker.stage = Stage.RECOVERING


def close_window(tracked: Tracked) -> None:
    tracked.tracker.closing = True


@run_async
async def test_an_idle_tracker_has_no_pending_work() -> None:
    tracker = Tracked().tracker
    assert not tracker.has_pending_work()
    assert tracker.can_start


@pytest.mark.parametrize("start", [start_recording, start_file_job, write_recovered_audio])
def test_each_kind_of_running_work_is_pending(start: Callable[[Tracked], None]) -> None:
    async def scenario() -> None:
        tracked = Tracked()
        start(tracked)
        assert tracked.tracker.has_pending_work()
        await tracked.end()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "occupy", [start_recording, start_file_job, write_recovered_audio, close_window]
)
def test_new_work_is_refused_while_the_window_is_busy_or_closing(
    occupy: Callable[[Tracked], None],
) -> None:
    async def scenario() -> None:
        tracked = Tracked()
        occupy(tracked)
        before, activity = list(tracked.tasks), tracked.tracker.activity
        assert not tracked.transcribe(nothing())
        assert not tracked.record(nothing())
        assert tracked.tasks == before, "refused work must never run"
        assert tracked.tracker.activity == activity, "running work must stay tracked"
        await tracked.end()

    asyncio.run(scenario())


@run_async
async def test_a_waiting_recovery_prompt_does_not_block_new_work() -> None:
    tracked = Tracked()
    tracked.tracker.start_recovery(forever())
    assert tracked.transcribe(nothing())
    await tracked.end()


@run_async
async def test_a_failed_job_still_frees_the_window() -> None:
    tracked = Tracked()

    async def fail() -> None:
        raise RuntimeError("bug")

    tracked.transcribe(fail())
    assert tracked.tracker.activity.importing
    await asyncio.gather(*tracked.tasks, return_exceptions=True)
    assert tracked.log == ["idle"]
    assert tracked.tracker.can_start


@run_async
async def test_a_job_cancelled_before_it_ran_still_frees_the_window() -> None:
    tracked = Tracked()
    tracked.transcribe(forever())
    tracked.tracker.stage = Stage.CONVERTING
    assert tracked.tracker.cancel_file_job()
    await asyncio.gather(*tracked.tasks, return_exceptions=True)
    assert tracked.log == ["cancelled", "idle"]
    assert tracked.tracker.can_start


@run_async
async def test_a_result_that_is_being_saved_cannot_be_cancelled() -> None:
    tracked = Tracked()
    assert not tracked.tracker.cancel_file_job()
    tracked.transcribe(forever())
    tracked.tracker.stage = Stage.SAVING
    assert not tracked.tracker.cancel_file_job()
    assert not tracked.tasks[0].cancelling()
    await tracked.end()


@run_async
async def test_the_window_is_idle_before_the_recording_reports_its_end() -> None:
    tracked = Tracked()
    tracked.record(nothing())
    await asyncio.gather(*tracked.tasks)
    assert tracked.log == ["idle", "recording ended"]


@run_async
async def test_cancelling_a_recordings_upload_lets_the_recording_finish() -> None:
    tracked = Tracked()
    uploading = asyncio.Event()

    async def upload() -> None:
        uploading.set()
        await forever()

    async def record() -> None:
        await tracked.tracker.upload_recording(upload(), tracked.cancelled)
        tracked.log.append("recording done")

    tracked.record(record())
    await uploading.wait()
    activity = tracked.tracker.activity
    assert activity.recording and activity.importing
    tracked.tracker.stage = Stage.TRANSCRIBING
    assert tracked.tracker.cancel_file_job()
    await tracked.tasks[0]
    assert tracked.log == ["cancelled", "recording done", "idle", "recording ended"]


@run_async
async def test_a_recording_is_not_uploaded_while_the_window_closes() -> None:
    tracked = Tracked()
    tracked.tracker.closing = True
    await tracked.tracker.upload_recording(nothing(), tracked.cancelled)
    assert tracked.tasks == []


@run_async
async def test_a_finished_recovery_check_is_not_pending() -> None:
    tracked = Tracked()
    tracked.tracker.start_recovery(nothing())
    await tracked.tasks[0]
    assert not tracked.tracker.recovery_pending
    assert not tracked.tracker.has_pending_work()


@run_async
async def test_edits_and_playback_finish_before_the_microphone_stops() -> None:
    steps = Steps()
    await wind_down(Tracked().tracker, steps)
    assert steps.log == ["edits", "playback", "stop"]


@run_async
async def test_the_recording_task_is_awaited_after_it_is_stopped() -> None:
    tracked = Tracked()
    stopped = asyncio.Event()
    finished: list[str] = []

    async def record() -> None:
        await stopped.wait()
        finished.append("recording")

    tracked.record(record())

    async def stop() -> None:
        finished.append("stop")
        stopped.set()

    await tracked.tracker.wind_down(
        wait_edits=Steps().step("edits"),
        finish_playback=Steps().step("playback"),
        stop_recording=stop,
    )
    assert finished == ["stop", "recording"]


@run_async
async def test_a_running_import_is_cancelled_and_its_cancellation_is_absorbed() -> None:
    tracked = Tracked()
    tracked.transcribe(forever())
    await wind_down(tracked.tracker, Steps())
    assert tracked.tasks[0].cancelled()


@run_async
async def test_closing_during_a_recordings_upload_cancels_it_and_awaits_the_recording() -> None:
    tracked = Tracked()

    async def record() -> None:
        await tracked.tracker.upload_recording(forever(), tracked.cancelled)
        tracked.log.append("recording done")

    tracked.record(record())
    await asyncio.sleep(0)
    await wind_down(tracked.tracker, Steps())
    assert tracked.tasks[1].cancelled()
    assert tracked.log == ["cancelled", "recording done", "idle", "recording ended"]


@run_async
async def test_a_recovery_that_has_not_started_writing_is_cancelled() -> None:
    tracked = Tracked()
    tracked.tracker.start_recovery(forever())
    await wind_down(tracked.tracker, Steps())
    assert tracked.tasks[0].cancelled()


@run_async
async def test_a_recovery_that_is_writing_audio_is_allowed_to_finish() -> None:
    tracked = Tracked()
    tracked.tracker.stage = Stage.RECOVERING
    release = asyncio.Event()
    result: list[str] = []

    async def recover() -> None:
        await release.wait()
        result.append("recovered")

    tracked.tracker.start_recovery(recover())
    closing = asyncio.ensure_future(wind_down(tracked.tracker, Steps()))
    await asyncio.sleep(0.01)
    assert not closing.done()
    release.set()
    await closing
    assert result == ["recovered"]


@run_async
async def test_a_failing_recording_task_reports_its_error_to_the_caller() -> None:
    tracked = Tracked()

    async def record() -> None:
        raise RuntimeError("disk full")

    tracked.record(record())
    with pytest.raises(RuntimeError, match="disk full"):
        await wind_down(tracked.tracker, Steps())


@run_async
async def test_closing_during_cancel_does_not_interrupt_resource_cleanup() -> None:
    tracked = Tracked()
    started = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()
    cleaned = asyncio.Event()

    async def importing() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            cleaned.set()

    tracked.transcribe(importing())
    task = tracked.tasks[0]
    await started.wait()
    task.cancel()
    await cleaning.wait()
    closing = asyncio.create_task(wind_down(tracked.tracker, Steps()))
    await asyncio.sleep(0)
    release.set()
    async with asyncio.timeout(1):
        await closing
    assert cleaned.is_set()
    assert task.cancelled()
