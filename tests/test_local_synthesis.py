import httpx

from app.config import Settings
from app.services import local_synthesis
from app.services.aiai import mono_wav
from app.services.voice_bot import voice_speech


async def test_silero_voice_uses_vibecode_stt_without_cloud_synthesis(monkeypatch, tmp_path):
    settings = Settings(
        _env_file=None,
        speech_provider="aiai",
        voice_tts_provider="silero",
        voice_stt_provider="vibecode",
        vibecode_api_key="vibe_api_test",
        transcription_provider="local",
        silero_model_path=tmp_path / "model.pt",
    )
    pcm = b"\x20\x00" * 800
    wav = mono_wav(pcm)

    def recognize(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "vibecode.bitrix24.tech"
        assert request.url.path == "/v1/audio/transcriptions"
        return httpx.Response(200, json={"text": "Шкаф не работает"})

    def synthesize(path, voice, text, speed):
        assert (path, voice, text, speed) == (
            settings.silero_model_path, "ru_zhadyra", "Какой код ошибки?", 1.0,
        )
        return wav

    monkeypatch.setattr(local_synthesis, "_synthesize", synthesize)
    async with httpx.AsyncClient(transport=httpx.MockTransport(recognize)) as http:
        speech = voice_speech(settings, http)
        assert await speech.recognize(pcm) == "Шкаф не работает"
        assert await speech.synthesize("Какой код ошибки?") == wav
    assert settings.recording_transcription_provider == "local"
