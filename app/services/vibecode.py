import logging
from hashlib import sha256
from time import perf_counter

import httpx

from app.config import Settings
from app.services.aiai import mono_wav
from app.services.recording_transcript import Phrase, RecordingError, parse_audio_transcription

VIBECODE_API_URL = "https://vibecode.bitrix24.tech/v1"
VIBECODE_PROVIDER = "Битрикс24 Вайбкод"
log = logging.getLogger(__name__)


class VibecodeError(RecordingError):
    pass


def vibecode_headers(settings: Settings) -> dict[str, str]:
    key = settings.vibecode_api_key.get_secret_value().strip()
    if not key or not key.isascii() or not key.isprintable():
        raise VibecodeError("Для Битрикс24 Вайбкод нужен TELEPHONY_VIBECODE_API_KEY")
    return {"Authorization": f"Bearer {key}"}


class VibecodeRecognizer:
    def __init__(self, http: httpx.AsyncClient, settings: Settings) -> None:
        self._http = http
        self._headers = vibecode_headers(settings)
        self._model = settings.vibecode_stt_model.strip()
        if not self._model:
            raise VibecodeError("Задайте TELEPHONY_VIBECODE_STT_MODEL")

    async def recognize(self, pcm: bytes) -> str:
        if not pcm.strip(b"\x00"):
            return ""
        text, _ = await self._transcribe(mono_wav(pcm), with_phrases=False)
        return text

    async def transcribe_recording(
        self, audio: bytes, *, with_phrases: bool = False,
    ) -> tuple[str, list[Phrase]]:
        return await self._transcribe(audio, with_phrases=with_phrases, retryable=True)

    async def _transcribe(
        self, audio: bytes, *, with_phrases: bool, retryable: bool = False,
    ) -> tuple[str, list[Phrase]]:
        output_format = "verbose_json" if with_phrases else "json"
        headers = self._headers
        if retryable:
            # Вайбкод учитывает ключ при списании за повтор того же запроса из очереди.
            digest = sha256(f"{self._model}:{output_format}:".encode())
            digest.update(audio)
            headers = {**headers, "Idempotency-Key": f"savt-stt-{digest.hexdigest()}"}
        started = perf_counter()
        try:
            response = await self._http.post(
                f"{VIBECODE_API_URL}/audio/transcriptions",
                headers=headers,
                data={"model": self._model, "response_format": output_format},
                files={"file": ("call.wav", audio, "audio/wav")},
            )
        except httpx.RequestError as error:
            log.warning(
                "Vibecode STT request failed mode=%s type=%s duration_ms=%d",
                "recording" if retryable else "voice",
                type(error).__name__, (perf_counter() - started) * 1000,
            )
            raise VibecodeError(
                "Не удалось получить расшифровку от Битрикс24 Вайбкод", retryable=retryable,
            ) from None
        status = response.status_code
        if not response.is_success:
            raise VibecodeError(
                f"Битрикс24 Вайбкод вернул HTTP {status}",
                retryable=retryable and (status in (408, 409, 429) or status >= 500),
            )
        try:
            return parse_audio_transcription(response.json(), with_phrases=with_phrases)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            raise VibecodeError("Битрикс24 Вайбкод вернул некорректную расшифровку") from None
