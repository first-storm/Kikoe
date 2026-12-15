"""Prepare audio for upload: compress to Opus and find silences to split long files at.

Opus at 32 kbit/s mono keeps about 1¾ hours under a 25 MB upload limit while staying
clear enough for speech recognition; OpenAI, Groq and most compatible APIs accept Ogg.
Providers that need another encoding name it through ``UploadLimits.format``.
"""

import asyncio
import re
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from kikoe.core.chunking import TimeSpan
from kikoe.core.upload import OGG_OPUS, UploadFormat
from kikoe.i18n import _
from kikoe.media import ffmpeg

_SILENCE_FILTER = "silencedetect=noise=-35dB:d=0.4,ametadata=mode=print:file=-:direct=1"
"""Quieter than -35 dB for 0.4 s counts as a pause between words or sentences.

``ametadata`` writes each pause to stdout next to the ``-progress`` report, so the log
level can stay at ``error`` and a failure message holds only the error. ``direct``
flushes after every frame, keeping its lines whole between progress reports.
"""

_OUT_TIME = re.compile(r"^out_time_us=(\d+)$", re.MULTILINE)


async def pcm_to_flac(source: Path, destination: Path, sample_rate: int) -> None:
    """Keep captured speech lossless; a partial output never replaces a finished file."""
    temporary = destination.with_suffix(".part.flac")
    try:
        await ffmpeg.run(
            "-f",
            "s16le",
            "-ar",
            str(sample_rate),
            "-ac",
            "1",
            "-i",
            str(source),
            "-c:a",
            "flac",
            "-y",
            str(temporary),
        )
        await asyncio.to_thread(temporary.replace, destination)
    finally:
        await asyncio.to_thread(temporary.unlink, missing_ok=True)


_SILENCE = re.compile(r"^lavfi\.silence_(start|end)=(-?[\d.]+)$", re.MULTILINE)


@dataclass(frozen=True, slots=True)
class UploadConversion:
    """A whole file converted for upload, with the pauses heard while converting it."""

    duration: timedelta
    silences: tuple[TimeSpan, ...]


async def to_upload(
    source: Path,
    destination: Path,
    start: timedelta | None = None,
    end: timedelta | None = None,
    format: UploadFormat = OGG_OPUS,
) -> timedelta:
    """Convert ``source``, or only ``start`` to ``end`` of it, and return the output length."""
    trim: list[str] = []
    if start is not None:
        trim += ["-ss", _seconds(start)]
    if end is not None:
        trim += ["-t", _seconds(end - (start or timedelta()))]
    output = await _convert(source, destination, format, *trim)
    return _duration(source, output)


async def to_upload_finding_silences(
    source: Path, destination: Path, format: UploadFormat = OGG_OPUS
) -> UploadConversion:
    """Convert all of ``source`` and find its pauses in the same decoding pass.

    The pauses are only needed when the upload turns out too large and must be split,
    but finding them here costs a few percent of the conversion, whereas a separate
    pass would decode the whole original once more.
    """
    output = await _convert(source, destination, format, filters=_SILENCE_FILTER)
    return UploadConversion(_duration(source, output), parse_silence_metadata(output.stdout))


async def _convert(
    source: Path, destination: Path, format: UploadFormat, *trim: str, filters: str | None = None
) -> ffmpeg.FFmpegOutput:
    audio_filters = ["-af", filters] if filters is not None else []
    return await _run(
        source,
        *trim,
        "-i",
        str(source),
        *format.args,
        *audio_filters,
        "-progress",
        "pipe:1",
        "-nostats",
        "-y",
        str(destination),
    )


def _duration(source: Path, output: ffmpeg.FFmpegOutput) -> timedelta:
    duration = parse_progress_duration(output.stdout)
    if duration is None:
        raise ffmpeg.FFmpegError(_("“{name}” contains no audio.").format(name=source.name))
    return duration


async def _run(source: Path, *args: str) -> ffmpeg.FFmpegOutput:
    """Run ffmpeg on ``source``; a missing ffmpeg is reported as is, other failures per file."""
    try:
        return await ffmpeg.run(*args)
    except ffmpeg.FFmpegNotFoundError:
        raise
    except ffmpeg.FFmpegError as error:
        raise _conversion_error(source, error) from error


def parse_progress_duration(progress: str) -> timedelta | None:
    """The final ``out_time_us`` of a ``-progress`` report, i.e. the output's length."""
    values = _OUT_TIME.findall(progress)
    if not values:
        return None
    return timedelta(microseconds=int(values[-1]))


def parse_silence_metadata(output: str) -> tuple[TimeSpan, ...]:
    """Pair ``lavfi.silence_start``/``_end`` lines; a trailing unmatched start is dropped."""
    silences: list[TimeSpan] = []
    start: float | None = None
    for match in _SILENCE.finditer(output):
        if match[1] == "start":
            start = max(0.0, float(match[2]))
        elif start is not None:
            silences.append(TimeSpan(timedelta(seconds=start), timedelta(seconds=float(match[2]))))
            start = None
    return tuple(silences)


def _seconds(value: timedelta) -> str:
    return f"{value.total_seconds():.3f}"


def _conversion_error(source: Path, error: ffmpeg.FFmpegError) -> ffmpeg.FFmpegError:
    return ffmpeg.FFmpegError(
        _(
            "Could not read “{name}”. It may not be an audio file, or it is damaged. ({detail})"
        ).format(name=source.name, detail=error)
    )
