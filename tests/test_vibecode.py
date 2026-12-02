import json

import httpx
import pytest

from app.config import Settings
from app.services.aiai import mono_wav
from app.services.recording_transcript import Phrase
from app.services.summarization import _summary_client
from app.services.vibecode import VibecodeError, VibecodeRecognizer
from app.services.voice_bot import voice_speech

_PCM = b"\x20\x00" * 800


async def test_vibecode_summarizes_and_keeps_deal_code() -> None:
    transcript = "Клиент: Проблема со шкафом проекта 26_127."
    summary = {"topic": "Проблема со шкафом", "agreements": [], "next_steps": []}

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://vibecode.bitrix24.tech/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer vibe_api_test"
        body = json.loads(request.content)
        assert body["model"] == "bitrix/bitrixgpt-5.5"
        assert body["messages"][1]["content"] == transcript
        assert body["response_format"]["type"] == "json_schema"
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(summary)}}],
        })

    settings = Settings(
        _env_file=None, summary_provider="vibecode", vibecode_api_key="vibe_api_test",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = _summary_client(settings, http)
        assert client is not None
        assert (await client.summarize(transcript)).model_dump() == {
            **summary, "deal_code": "26_127",
        }


async def test_vibecode_voice_recognition_and_aiai_synthesis_are_independent() -> None:
    endpoints = []
    audio = mono_wav(_PCM)

    def respond(request: httpx.Request) -> httpx.Response:
        endpoints.append(request.url.host)
        if request.url.host == "vibecode.bitrix24.tech":
            assert request.url.path == "/v1/audio/transcriptions"
            assert request.headers["Authorization"] == "Bearer vibe_api_test"
            assert b"bitrix/bitrixgpt-5.6-transcribe" in request.content
            assert b'filename="call.wav"' in request.content
            assert audio in request.content
            return httpx.Response(200, json={"text": " Где инструкция? "})

        assert request.url == "https://api.aiai.by/v1/audio/speech"
        assert request.headers["Authorization"] == "Bearer aiai-test"
        assert json.loads(request.content)["input"] == "Ответ"
        return httpx.Response(200, content=audio)

    settings = Settings(
        _env_file=None, voice_stt_provider="vibecode", vibecode_api_key="vibe_api_test",
        speech_provider="aiai", aiai_api_key="aiai-test", transcription_provider="local",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        speech = voice_speech(settings, http)
        assert await speech.recognize(b"\x00" * 800) == ""
        assert await speech.recognize(_PCM) == "Где инструкция?"
        assert await speech.synthesize("Ответ") == audio

    assert endpoints == ["vibecode.bitrix24.tech", "api.aiai.by"]
    assert settings.recording_transcription_provider == "local"


async def test_vibecode_recording_keeps_timestamps_and_reuses_retry_key() -> None:
    keys = []

    def respond(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers["Idempotency-Key"])
        assert b"verbose_json" in request.content
        if len(keys) == 1:
            return httpx.Response(429)
        return httpx.Response(200, json={
            "text": "Шкаф не запускается.",
            "segments": [{"start": 2.4, "text": "Шкаф не запускается."}],
        })

    settings = Settings(_env_file=None, vibecode_api_key="vibe_api_test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        speech = VibecodeRecognizer(http, settings)
        audio = mono_wav(_PCM)
        with pytest.raises(VibecodeError, match="HTTP 429") as error:
            await speech.transcribe_recording(audio, with_phrases=True)
        assert error.value.retryable
        assert await speech.transcribe_recording(audio, with_phrases=True) == (
            "Шкаф не запускается.", [Phrase(2400, "Шкаф не запускается.")],
        )

    assert keys[0] == keys[1]
