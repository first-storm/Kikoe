"""Official adapters normalize metadata and enforce model-dependent limits."""

import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from kikoe.core.models import (
    ModelSpec,
    Segment,
)
from kikoe.providers.base import TranscriptionError, TranscriptionOptions
from kikoe.providers.deepgram import DeepgramClient, parse_deepgram
from kikoe.providers.gemini import GeminiClient, parse_gemini
from kikoe.providers.openrouter import OpenRouterClient
from kikoe.providers.parsing import parse_segments, parse_text
from tests.helpers import file_caps, run_async


def test_deepgram_word_speaker_zero_is_preserved() -> None:
    body = {
        "results": {
            "channels": [
                {
                    "alternatives": [
                        {
                            "transcript": "Hello.",
                            "words": [
                                {
                                    "punctuated_word": "Hello.",
                                    "start": 1.0,
                                    "end": 2.0,
                                    "speaker": 0,
                                }
                            ],
                        }
                    ]
                }
            ]
        }
    }
    assert parse_deepgram(body, True, True) == (
        Segment("Hello.", timedelta(seconds=1), timedelta(seconds=2), "0"),
    )
    assert parse_deepgram(body, False, False) == (Segment("Hello."),)


def test_gemini_word_offsets_and_speakers_are_normalized() -> None:
    body = {
        "steps": [
            {
                "content": [
                    {
                        "annotations": [
                            {
                                "type": "word_info",
                                "text": "Hello.",
                                "start_offset": "0.100s",
                                "end_offset": "1.200s",
                                "speaker": "spk_1",
                            }
                        ]
                    }
                ]
            }
        ]
    }
    assert parse_gemini(body, True, True) == (
        Segment("Hello.", timedelta(milliseconds=100), timedelta(milliseconds=1200), "spk_1"),
    )


def test_gemini_plain_result_never_invents_timestamps() -> None:
    assert parse_gemini({"output_text": "Hello"}, True, False) == (Segment("Hello"),)
    assert parse_gemini({"output_text": ""}, False, False) == ()


def test_gemini_annotation_options_reduce_upload_duration() -> None:
    client = GeminiClient("https://example.test", "fake")
    model = ModelSpec(
        "gemini-3.5-transcribe", "Gemini", file_caps(timestamps=True, diarization=True)
    )
    assert client.upload_limits(model, TranscriptionOptions()).duration == timedelta(minutes=30)
    assert client.upload_limits(model, TranscriptionOptions(False, False)).duration == timedelta(
        minutes=60
    )


def test_diarized_segments_discard_unrequested_metadata() -> None:
    data = {"segments": [{"text": "Hello.", "start": 1, "end": 2, "speaker": "A"}]}
    assert parse_segments(data, True, True) == (
        Segment("Hello.", timedelta(seconds=1), timedelta(seconds=2), "A"),
    )
    assert parse_segments(data, False, False) == (Segment("Hello."),)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1])
def test_invalid_provider_timestamps_are_rejected(value: float) -> None:
    with pytest.raises(ValueError):
        parse_segments({"segments": [{"text": "Hello", "start": value, "end": 2}]}, True, False)


def test_plain_text_is_trimmed_and_silence_has_no_segment() -> None:
    assert parse_text(" Hello. ") == (Segment("Hello."),)
    assert parse_text("  ") == ()
    with pytest.raises(TypeError):
        parse_text(None)


@run_async
async def test_openrouter_sdk_encodes_diarization_and_parses_word_speakers(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "text": "Hello.",
                "words": [{"word": "Hello.", "start": 0, "end": 1, "speaker": 0}],
            },
        )

    audio = tmp_path / "clip.ogg"
    audio.write_bytes(b"fake ogg")
    client = OpenRouterClient(
        "https://example.test/api/v1", "fake-key", httpx.MockTransport(respond)
    )
    model = ModelSpec("deepgram/nova-3", "Nova", file_caps(timestamps=True, diarization=True))
    result = await client.transcribe_file(audio, model, TranscriptionOptions())
    assert result == (Segment("Hello.", timedelta(), timedelta(seconds=1), "0"),)
    assert requests[0].url.path == "/api/v1/audio/transcriptions"
    assert requests[0].headers["authorization"] == "Bearer fake-key"
    assert b'name="diarize"' in requests[0].content
    assert b"verbose_json" in requests[0].content


@run_async
async def test_openrouter_server_error_is_reported_after_one_request(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500, json={"error": {"message": "overloaded"}})

    audio = tmp_path / "clip.ogg"
    audio.write_bytes(b"fake ogg")
    client = OpenRouterClient(
        "https://example.test/api/v1", "fake-key", httpx.MockTransport(respond)
    )
    with pytest.raises(TranscriptionError):
        await client.transcribe_file(
            audio, ModelSpec("m", "M", file_caps()), TranscriptionOptions()
        )
    assert len(requests) == 1


@run_async
async def test_openrouter_waits_long_enough_for_a_long_recording(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []
    audio = tmp_path / "clip.ogg"
    audio.write_bytes(b"fake ogg")
    await openrouter_client(requests, {"text": "Hi"}).transcribe_file(
        audio, ModelSpec("m", "M", file_caps()), TranscriptionOptions()
    )
    assert requests[0].extensions["timeout"]["read"] == 900


def granularity_fields(request: httpx.Request) -> list[str]:
    """Collect every timestamp_granularities value from the multipart body, in order."""
    marker = b'name="timestamp_granularities[][]"\r\n\r\n'
    body = request.content
    values: list[str] = []
    start = 0
    while (index := body.find(marker, start)) != -1:
        value_start = index + len(marker)
        value_end = body.index(b"\r\n", value_start)
        values.append(body[value_start:value_end].decode())
        start = value_end
    return values


def openrouter_client(requests: list[httpx.Request], payload: object) -> OpenRouterClient:
    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=payload)

    return OpenRouterClient("https://example.test/api/v1", "fake-key", httpx.MockTransport(respond))


@run_async
async def test_openrouter_requests_segment_only(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []
    audio = tmp_path / "clip.ogg"
    audio.write_bytes(b"fake ogg")
    model = ModelSpec("m", "M", file_caps(timestamps=True))

    result = await openrouter_client(requests, {"text": "Hi"}).transcribe_file(
        audio, model, TranscriptionOptions()
    )

    assert result == (Segment("Hi"),)
    assert b"verbose_json" in requests[0].content
    assert granularity_fields(requests[0]) == ["segment"]


@run_async
async def test_openrouter_timestamps_off_sends_no_granularities_and_json(
    tmp_path: Path,
) -> None:
    requests: list[httpx.Request] = []
    audio = tmp_path / "clip.ogg"
    audio.write_bytes(b"fake ogg")
    model = ModelSpec("m", "M", file_caps(timestamps=True))

    await openrouter_client(requests, {"text": "Hi"}).transcribe_file(
        audio, model, TranscriptionOptions(timestamps=False)
    )

    assert b"verbose_json" not in requests[0].content
    assert b"timestamp_granularities" not in requests[0].content


@run_async
async def test_deepgram_sdk_uses_one_v1_prefix_and_requested_options(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "results": {
                    "channels": [
                        {
                            "alternatives": [
                                {
                                    "transcript": "Hello.",
                                    "words": [
                                        {"word": "Hello.", "start": 0, "end": 1, "speaker": 0}
                                    ],
                                }
                            ]
                        }
                    ]
                }
            },
        )

    audio = tmp_path / "clip.ogg"
    audio.write_bytes(b"fake ogg")
    client = DeepgramClient("https://example.test/v1", "fake-key", httpx.MockTransport(respond))
    result = await client.transcribe_file(
        audio,
        ModelSpec("nova-3", "Nova", file_caps(timestamps=True, diarization=True)),
        TranscriptionOptions(),
    )
    assert result == (Segment("Hello.", timedelta(), timedelta(seconds=1), "0"),)
    assert requests[0].url.path == "/v1/listen"
    assert requests[0].url.params["diarize_model"] == "latest"
    assert requests[0].headers["authorization"] == "Token fake-key"


def _gemini_server(
    requests: list[httpx.Request], *, interaction: int = 200, delete: int = 200
) -> httpx.MockTransport:
    """Answer an upload, its transcription and its removal with the given statuses."""

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "DELETE":
            return httpx.Response(delete, json={})
        if request.url.path.startswith("/upload/"):
            return httpx.Response(
                200, headers={"x-goog-upload-url": "https://example.test/resumable"}
            )
        if request.url.path == "/resumable":
            return httpx.Response(
                200,
                headers={"x-goog-upload-status": "final"},
                json={
                    "file": {
                        "name": "files/fake",
                        "uri": "https://example.test/files/fake",
                        "mimeType": "audio/ogg",
                        "state": "ACTIVE",
                    }
                },
            )
        if interaction != 200:
            return httpx.Response(interaction, json={"error": {"message": "No audio found"}})
        return httpx.Response(
            200,
            json={
                "id": "test",
                "status": "completed",
                "steps": [
                    {"type": "model_output", "content": [{"type": "text", "text": "Hello."}]}
                ],
            },
        )

    return httpx.MockTransport(respond)


async def _transcribe_with_gemini(
    tmp_path: Path, transport: httpx.MockTransport
) -> tuple[Segment, ...]:
    audio = tmp_path / "clip.ogg"
    audio.write_bytes(b"fake ogg")
    return await GeminiClient("https://example.test", "fake-key", transport).transcribe_file(
        audio,
        ModelSpec("gemini-3.5-transcribe", "Gemini", file_caps(timestamps=True, diarization=True)),
        TranscriptionOptions(),
    )


@run_async
async def test_gemini_sdk_uploads_transcribes_and_deletes_remote_file(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []
    result = await _transcribe_with_gemini(tmp_path, _gemini_server(requests))
    assert result == (Segment("Hello."),)
    request = next(r for r in requests if r.url.path.endswith("/interactions"))
    body = json.loads(request.content)
    assert (
        body["generation_config"]["transcription_config"]["mode"]["diarization_mode"] == "speaker"
    )
    assert requests[-1].method == "DELETE"


@run_async
async def test_gemini_transcript_survives_a_failed_cleanup(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []
    result = await _transcribe_with_gemini(tmp_path, _gemini_server(requests, delete=403))
    assert result == (Segment("Hello."),)
    assert requests[-1].method == "DELETE"


@run_async
async def test_gemini_failed_cleanup_does_not_hide_the_transcription_error(tmp_path: Path) -> None:
    transport = _gemini_server([], interaction=400, delete=403)
    with pytest.raises(TranscriptionError, match="HTTP 400"):
        await _transcribe_with_gemini(tmp_path, transport)


def test_gemini_word_byte_indices_recover_text_for_multibyte_audio_transcripts() -> None:
    body = {
        "output_text": "你好",
        "steps": [
            {
                "content": [
                    {
                        "text": "你好",
                        "annotations": [
                            {
                                "type": "word_info",
                                "start_index": 0,
                                "end_index": 6,
                                "speaker": "one",
                            }
                        ],
                    }
                ]
            }
        ],
    }
    assert parse_gemini(body, False, True) == (Segment("你好", speaker_id="one"),)


def test_gemini_missing_word_text_does_not_discard_plain_transcript() -> None:
    body = {
        "output_text": "Hello",
        "steps": [{"content": [{"annotations": [{"type": "word_info"}]}]}],
    }
    assert parse_gemini(body, True, False) == (Segment("Hello"),)


def test_aistudio_adapter_ignores_vertexai_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    with GeminiClient("https://example.test", "fake")._sdk() as sdk:
        assert not sdk.vertexai
