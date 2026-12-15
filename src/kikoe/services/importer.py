"""Import an audio file: keep the original, transcribe it, and save it as a recording."""

import asyncio
import logging
import os
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path

from kikoe import paths
from kikoe.core.choice import ModelChoice
from kikoe.core.chunking import TimeSpan, offset_segments, plan_chunks
from kikoe.core.models import (
    ModelSpec,
    Note,
    Recording,
    RecordingSource,
    Segment,
)
from kikoe.core.transcription import FileTranscriptSnapshot, scope_speakers
from kikoe.core.upload import UploadLimits, effective_upload_limits
from kikoe.i18n import _
from kikoe.media import transcode
from kikoe.providers.base import (
    FileTranscriptCallback,
    TranscriptionError,
    TranscriptionOptions,
    TranscriptionProvider,
)
from kikoe.services.commits import finish_commit
from kikoe.services.upload_queue import request_slot
from kikoe.storage.notes import NoteRepository

log = logging.getLogger(__name__)

SPLIT_MARGIN = 0.9
"""Aim parts below the upload limit, since the bitrate varies along the recording."""

MAX_ENCODERS = 8
"""Most ffmpeg processes one transcription runs at once to encode chunks."""


class ImportStage(StrEnum):
    CONVERTING = "converting"
    TRANSCRIBING = "transcribing"
    SAVING = "saving"


type ProgressCallback = Callable[[ImportStage, int, int], None]
"""Called with ``(stage, part, parts)``; both counts are 1 unless the audio was split."""


def _ignore_progress(_stage: ImportStage, _part: int, _parts: int) -> None:
    pass


async def import_audio(
    source: Path,
    note_id: str | None,
    choice: ModelChoice,
    *,
    client: TranscriptionProvider,
    notes: NoteRepository,
    options: TranscriptionOptions | None = None,
    on_progress: ProgressCallback = _ignore_progress,
    on_update: FileTranscriptCallback | None = None,
    work_dir: Path | None = None,
) -> Note:
    """Transcribe ``source`` into ``note_id``, or into a new note named after the file.

    The original is copied into the library first. If anything fails or the task is
    cancelled, the copy is removed again and nothing is saved.
    """
    recording_id = uuid.uuid4().hex
    if choice.model.capabilities.file is None:
        raise TranscriptionError(_("Choose a file transcription model to import audio."))
    original = await notes.store_audio(source, recording_id)
    try:
        duration, segments = await transcribe_audio(
            original,
            choice,
            client=client,
            options=options,
            on_progress=on_progress,
            on_update=on_update,
            work_dir=work_dir,
        )
        on_progress(ImportStage.SAVING, 1, 1)
        recording = Recording(
            recording_id=recording_id,
            created_at=datetime.now(UTC),
            duration=duration,
            source=RecordingSource.IMPORTED,
            provider_name=choice.provider.name,
            model_id=choice.model.model_id,
            segments=scope_speakers(segments, recording_id),
            audio_path=original,
        )
        note = await finish_commit(notes.add_recording(note_id, source.stem, recording))
    except BaseException:
        await notes.discard_audio(original)
        raise
    log.info("Imported %s into note %s", source.name, note.note_id)
    return note


async def transcribe_audio(
    source: Path,
    choice: ModelChoice,
    *,
    client: TranscriptionProvider,
    options: TranscriptionOptions | None = None,
    on_progress: ProgressCallback = _ignore_progress,
    on_update: FileTranscriptCallback | None = None,
    work_dir: Path | None = None,
) -> tuple[timedelta, tuple[Segment, ...]]:
    """Share conversion and chunk offsets without deciding who owns the original audio."""
    options = options or TranscriptionOptions()
    provider, model = choice.provider, choice.model
    directory = work_dir or await asyncio.to_thread(paths.cache_dir)
    await asyncio.to_thread(directory.mkdir, parents=True, exist_ok=True)
    on_progress(ImportStage.CONVERTING, 1, 1)
    limits = effective_upload_limits(
        client.upload_limits(model, options), provider.upload, provider.api
    )
    job = _Job(source, directory, limits)
    try:
        duration, chunks = await job.prepare()
        segments = await _transcribe_chunks(
            job,
            chunks,
            model,
            client,
            options,
            provider.upload.parallelism,
            on_progress,
            on_update,
            provider.provider_id,
        )
        return duration, segments
    finally:
        await job.clean_up()


async def _transcribe_chunks(
    job: _Job,
    chunks: tuple[TimeSpan, ...] | None,
    model: ModelSpec,
    client: TranscriptionProvider,
    options: TranscriptionOptions,
    parallelism: int,
    on_progress: ProgressCallback,
    on_update: FileTranscriptCallback | None,
    provider_id: str,
) -> tuple[Segment, ...]:
    """Upload each chunk as soon as it is encoded, while later chunks are still encoding.

    ``chunks`` is None when the whole upload fits. Requests start in source order, so the
    earliest text arrives first; workers are drained before the upload files are deleted.
    """
    count = 1 if chunks is None else len(chunks)
    results: list[tuple[Segment, ...] | None] = [None] * count
    snapshots = [FileTranscriptSnapshot(()) for _ in range(count)]
    turns = [asyncio.Event() for _ in range(count)]
    completed = 0
    on_progress(ImportStage.TRANSCRIBING, 0, count)

    def publish() -> None:
        if on_update is None:
            return
        segments: list[Segment] = []
        preview: tuple[Segment, ...] = ()
        for index, result in enumerate(results):
            if result is None:
                segments.extend(snapshots[index].segments)
                preview = snapshots[index].preview
                break
            segments.extend(result)
        on_update(FileTranscriptSnapshot(tuple(segments), preview))

    async def transcribe_part(
        index: int, path: Path, offset: timedelta, scope: str, earlier: tuple[Segment, ...]
    ) -> tuple[Segment, ...]:
        def update(snapshot: FileTranscriptSnapshot) -> None:
            snapshots[index] = FileTranscriptSnapshot(
                (*earlier, *offset_segments(scope_speakers(snapshot.segments, scope), offset)),
                offset_segments(scope_speakers(snapshot.preview, scope), offset),
            )
            publish()

        async with request_slot(provider_id, parallelism):
            turns[index].set()
            transcript = await client.transcribe_file(path, model, options, on_update=update)
        return offset_segments(scope_speakers(transcript, scope), offset)

    async def transcribe(index: int) -> None:
        nonlocal completed
        parts = job.whole() if chunks is None else await job.convert(chunks[index])
        if index > 0:
            await turns[index - 1].wait()
        done: tuple[Segment, ...] = ()
        for part, (path, offset) in enumerate(parts):
            # Parts of a chunk that had to be split again are separate sessions too.
            scope = str(index + 1) if len(parts) == 1 else f"{index + 1}.{part + 1}"
            done += await transcribe_part(index, path, offset, scope, done)
        results[index] = done
        completed += 1
        on_progress(ImportStage.TRANSCRIBING, completed, count)
        publish()

    tasks = [asyncio.create_task(transcribe(index)) for index in range(count)]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            # gather already cancels tasks when its owner is cancelled. A second
            # cancellation would interrupt the SDK's asynchronous resource cleanup.
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return tuple(segment for result in results if result is not None for segment in result)


def _encoder_count() -> int:
    """libopus and LAME encode on one thread; keep a core free for the interface."""
    return max(1, min((os.process_cpu_count() or 1) - 1, MAX_ENCODERS))


class _Job:
    """Upload files of one transcription, encoded on demand and removed when it ends."""

    def __init__(self, original: Path, work_dir: Path, limits: UploadLimits) -> None:
        self._name = uuid.uuid4().hex
        self._original = original
        self._work_dir = work_dir
        self._limits = limits
        self._files: list[Path] = []
        self._upload: Path | None = None
        self._encoders = asyncio.Semaphore(_encoder_count())

    async def prepare(self) -> tuple[timedelta, tuple[TimeSpan, ...] | None]:
        """Convert for upload; return the length and, if it is too large, the chunks."""
        limits = self._limits
        upload = self._file("")
        conversion = await transcode.to_upload_finding_silences(
            self._original, upload, limits.format
        )
        duration = conversion.duration
        size = (await asyncio.to_thread(upload.stat)).st_size
        limit = limits.bytes
        max_duration = limits.duration
        if (limit is None or size <= limit) and (max_duration is None or duration <= max_duration):
            self._upload = upload
            return duration, None

        await asyncio.to_thread(upload.unlink, missing_ok=True)
        budget = duration
        if limit is not None and size > limit:
            budget = min(budget, duration * (limit / size) * SPLIT_MARGIN)
        if max_duration is not None:
            budget = min(budget, max_duration * SPLIT_MARGIN)
        chunks = plan_chunks(duration, conversion.silences, budget)
        log.info("Splitting %d bytes of audio into %d parts", size, len(chunks))
        return duration, chunks

    def whole(self) -> list[tuple[Path, timedelta]]:
        """The upload of a file that did not need splitting."""
        assert self._upload is not None, "prepare() found no need to split"
        return [(self._upload, timedelta())]

    async def convert(self, chunk: TimeSpan) -> list[tuple[Path, timedelta]]:
        """Recheck each encoded chunk: variable bitrate can defeat the initial estimate."""
        limits = self._limits
        path = self._file(f"-{len(self._files)}")
        async with self._encoders:
            duration = await transcode.to_upload(
                self._original, path, chunk.start, chunk.end, limits.format
            )
        size = (await asyncio.to_thread(path.stat)).st_size
        if (limits.bytes is None or size <= limits.bytes) and (
            limits.duration is None or duration <= limits.duration
        ):
            return [(path, chunk.start)]
        await asyncio.to_thread(path.unlink, missing_ok=True)
        if chunk.end - chunk.start <= timedelta(milliseconds=10):
            raise TranscriptionError(_("The chunk size is too small for this audio format."))
        first = await self.convert(TimeSpan(chunk.start, chunk.middle))
        second = await self.convert(TimeSpan(chunk.middle, chunk.end))
        return first + second

    async def clean_up(self) -> None:
        for path in self._files:
            await asyncio.to_thread(path.unlink, missing_ok=True)

    def _file(self, suffix: str) -> Path:
        path = self._work_dir / f"{self._name}{suffix}{self._limits.format.suffix}"
        self._files.append(path)
        return path
