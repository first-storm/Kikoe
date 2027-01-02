"""Run the window's foreground work, one job at a time, and end it when the window closes."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine

from kikoe.core.activity import Activity, Stage

type TaskStarter = Callable[[Coroutine[None, None, None]], asyncio.Task[None]]


class ActivityTracker:
    """Owns the tasks of one window's recording, file transcription and recovery.

    Nothing else holds these tasks, so a job cannot start on top of another, be replaced
    while it runs, or stay marked as running after it ended. Controllers ask to start a job
    and are told when it was refused; the window derives its action states from ``activity``.
    """

    def __init__(self, start_task: TaskStarter, on_idle: Callable[[], None]) -> None:
        self._start_task = start_task
        self._on_idle = on_idle
        """Called each time the last running job has ended, however it ended."""
        self._file_job: asyncio.Task[None] | None = None
        """A file transcription: import, retry, re-transcription or a recording's upload."""
        self._recording: asyncio.Task[None] | None = None
        self._recovery: asyncio.Task[None] | None = None
        self.stage = Stage.IDLE
        """The foreground step; recovery that is writing audio must finish, not be cancelled."""
        self.closing = False

    @property
    def activity(self) -> Activity:
        """What running work contributes to the window's activity."""
        return Activity(
            stage=self.stage,
            importing=self._file_job is not None,
            recording=self._recording is not None,
            closing=self.closing,
        )

    @property
    def can_start(self) -> bool:
        """Whether new work may begin: nothing is running and the window stays open."""
        return not self.closing and not self.activity.busy

    def start_recording(
        self, work: Coroutine[None, None, None], on_ended: Callable[[], None]
    ) -> bool:
        """Run ``work`` as the recording; False if it may not start, and then it never runs.

        ``on_ended`` is called once the window no longer counts as recording.
        """
        if not self.can_start:
            work.close()
            return False

        def ended(_task: asyncio.Task[None]) -> None:
            self._recording = None
            self._notify_if_idle()
            on_ended()

        self._recording = self._start_task(work)
        self._recording.add_done_callback(ended)
        return True

    def start_file_job(
        self, work: Coroutine[None, None, None], on_cancelled: Callable[[], None]
    ) -> bool:
        """Run ``work`` as the file job; False if it may not start, and then it never runs."""
        if not self.can_start:
            work.close()
            return False
        self._run_file_job(work, on_cancelled)
        return True

    async def upload_recording(
        self, work: Coroutine[None, None, None], on_cancelled: Callable[[], None]
    ) -> None:
        """Run the upload that ends the current recording, unless the window is closing.

        It is a job of its own so that Cancel abandons the upload and not the recording.
        """
        if self.closing or self._file_job is not None:
            work.close()
            return
        await _await_cancelled_by_us(self._run_file_job(work, on_cancelled))

    def _run_file_job(
        self, work: Coroutine[None, None, None], on_cancelled: Callable[[], None]
    ) -> asyncio.Task[None]:
        def ended(task: asyncio.Task[None]) -> None:
            self._file_job = None
            if task.cancelled():
                on_cancelled()
            self._notify_if_idle()

        task = self._file_job = self._start_task(work)
        # A callback also runs for a task cancelled before its first step, unlike ``finally``.
        task.add_done_callback(ended)
        return task

    def cancel_file_job(self) -> bool:
        """Cancel the file job; False if there is none or its result is already being saved."""
        if self._file_job is None or self._file_job.done() or not self.stage.can_cancel:
            return False
        self._file_job.cancel()
        return True

    def start_recovery(self, work: Coroutine[None, None, None]) -> None:
        """Run the startup check; it enters ``Stage.RECOVERING`` once it writes audio."""
        self._recovery = self._start_task(work)

    def _notify_if_idle(self) -> None:
        if self._file_job is None and self._recording is None:
            self._on_idle()

    @property
    def recovery_pending(self) -> bool:
        """The startup recovery check or the recovery itself has not finished."""
        return self._recovery is not None and not self._recovery.done()

    def has_pending_work(self) -> bool:
        """Whether closing now would interrupt a recording, a transcription or a recovery."""
        return self._recording is not None or self._file_job is not None or self.recovery_pending

    async def wind_down(
        self,
        *,
        wait_edits: Callable[[], Awaitable[None]],
        finish_playback: Callable[[], Awaitable[None]],
        stop_recording: Callable[[], Awaitable[None]],
    ) -> None:
        """Save pending edits, stop the microphone and end running work, in that order.

        Recording is stopped rather than cancelled so its audio is kept. A recovery that
        is already writing audio is awaited; one that has not started is cancelled.
        Tasks are read at the moment they are needed because each step takes time.
        """
        await wait_edits()
        await finish_playback()
        recording = self._recording
        await stop_recording()
        importing = self._file_job
        if importing is not None and not importing.cancelling():
            importing.cancel()
        recovery = self._recovery
        if recovery is not None and not recovery.done():
            if self.stage is not Stage.RECOVERING:
                recovery.cancel()
            await _await_cancelled_by_us(recovery)
        if recording is not None:
            await recording
        elif importing is not None:
            await _await_cancelled_by_us(importing)


async def _await_cancelled_by_us(task: asyncio.Task[None]) -> None:
    """Wait for ``task``; swallow its own cancellation but not ours."""
    try:
        await task
    except asyncio.CancelledError:
        if not task.cancelled():
            raise
