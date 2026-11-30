import argparse
import asyncio
import io
import logging
from collections.abc import Iterator
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING

from app.config import Settings, get_settings
from app.db.models import Call
from app.db.session import SessionLocal, engine
from app.services.journal import Outcome
from app.services.recording_transcript import (
    Phrase,
    RecordingError,
    recognize_tracks,
    recording_paths,
)
from app.services.transcription import Status, _bot_before_ms, _fail_or_retry, _next_job

if TYPE_CHECKING:
    from faster_whisper import WhisperModel
    from faster_whisper.transcribe import Segment

log = logging.getLogger(__name__)
MODEL_CACHE = Path("/models")
_TURN_PAUSE_SECONDS = 0.7
_DIALOGUE_VAD_PARAMETERS = {"min_silence_duration_ms": 500, "speech_pad_ms": 160}


def _segment_phrases(segment: "Segment") -> Iterator[Phrase]:
    if not segment.words:
        yield Phrase(round(segment.start * 1000), segment.text.strip())
        return

    start = end = segment.words[0].start
    words: list[str] = []
    for word in segment.words:
        if word.start - end >= _TURN_PAUSE_SECONDS:
            yield Phrase(round(start * 1000), "".join(words).strip())
            start = word.start
            words = []
        words.append(word.word)
        end = word.end
    yield Phrase(round(start * 1000), "".join(words).strip())


class LocalWhisper:
    def __init__(self, model: "WhisperModel") -> None:
        self._model = model

    def _recognize(self, audio: bytes, with_phrases: bool) -> list[Phrase]:
        segments, _ = self._model.transcribe(
            io.BytesIO(audio),
            language="ru",
            vad_filter=True,
            word_timestamps=with_phrases,
            vad_parameters=_DIALOGUE_VAD_PARAMETERS if with_phrases else None,
        )
        return [
            phrase for segment in segments for phrase in _segment_phrases(segment) if phrase.text
        ]

    async def transcribe_recording(
        self,
        audio: bytes,
        *,
        with_phrases: bool = False,
    ) -> tuple[str, list[Phrase]]:
        try:
            phrases = await asyncio.to_thread(self._recognize, audio, with_phrases)
        except (RuntimeError, OSError, ValueError) as error:
            raise RecordingError(
                f"Ошибка локального распознавания ({type(error).__name__})"
            ) from error
        return " ".join(p.text for p in phrases), phrases if with_phrases else []


def _load_model(model_name: str) -> "WhisperModel":
    from faster_whisper import WhisperModel

    return WhisperModel(
        model_name,
        device="cpu",
        compute_type="int8",
        cpu_threads=2,
        num_workers=1,
        download_root=str(MODEL_CACHE),
        local_files_only=True,
    )


async def transcribe_local_next(settings: Settings, client: LocalWhisper) -> bool:
    # Локальная работа не создаёт внешней операции. До её окончания держим блокировку строки.
    # При остановке процесса PostgreSQL откатит транзакцию, следующий запуск увидит ту же задачу.
    async with SessionLocal.begin() as session:
        job = await _next_job(session, settings.process_call_id)
        if job is None:
            return False
        call = await session.get(Call, job.call_id)
        if call is None:
            return True
        job.operation_id = None
        job.transcription_status = Status.PENDING
        started = perf_counter()
        try:
            paths = await asyncio.to_thread(
                recording_paths,
                call,
                job.audio_kind,
                settings.recordings_dir,
            )
            transcript = await recognize_tracks(
                client,
                paths,
                staff_label="Ася" if call.outcome == Outcome.BOT_ANSWERED else "Сотрудник",
                bot_before_ms=_bot_before_ms(call),
            )
        except RecordingError as error:
            _fail_or_retry(job, error)
            return True

        job.dialogue_channels = len(paths) == 2
        job.transcript = transcript
        job.transcription_status = Status.COMPLETED
        job.retry_count = 0
        job.last_error = None
        log.info("Локально распознан звонок %s за %.1f с", job.call_id, perf_counter() - started)
        return True


async def run_local_transcription(settings: Settings) -> None:
    if settings.recording_transcription_provider != "local":
        raise SystemExit(
            "Для локального распознавания задайте TELEPHONY_TRANSCRIPTION_PROVIDER=local"
        )
    try:
        client = LocalWhisper(await asyncio.to_thread(_load_model, settings.local_stt_model))
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        raise SystemExit(
            f"Не удалось загрузить локальную модель {settings.local_stt_model} "
            f"({type(error).__name__}). Запустите подготовку модели."
        ) from None
    log.info(
        "Локальное распознавание: модель %s, звонок %s",
        settings.local_stt_model,
        settings.process_call_id or "вся очередь",
    )
    try:
        while True:
            worked = False
            try:
                worked = await transcribe_local_next(settings, client)
            except Exception:
                log.exception("Не удалось обработать задачу локального распознавания")
            await asyncio.sleep(1 if worked else 3)
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Локальное распознавание записей звонков")
    parser.add_argument("command", choices=("download", "run"))
    settings = get_settings()
    logging.basicConfig(level=settings.log_level.upper())
    if parser.parse_args().command == "download":
        from faster_whisper.utils import download_model

        download_model(settings.local_stt_model, cache_dir=str(MODEL_CACHE))
        log.info("Модель %s подготовлена", settings.local_stt_model)
    else:
        asyncio.run(run_local_transcription(settings))


if __name__ == "__main__":
    main()
