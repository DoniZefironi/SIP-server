import argparse
import asyncio
import io
import logging
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING

from app.config import Settings, get_settings
from app.db.models import Call, RecordingJob
from app.db.session import SessionLocal, engine
from app.services.recording_transcript import (
    Phrase,
    RecordingError,
    recognize_tracks,
    recording_paths,
)
from app.services.transcription import (
    Status,
    _bot_before_ms,
    _fail_or_retry,
    _next_job,
    _staff_label,
    complete_transcription,
    transcription_audio_kind,
)

if TYPE_CHECKING:
    from faster_whisper import WhisperModel
    from faster_whisper.transcribe import Segment

log = logging.getLogger(__name__)
MODEL_CACHE = Path("/models")
_TURN_PAUSE_SECONDS = 0.7
_NORMALIZE_FILTER = "highpass=f=200,lowpass=f=3400,dynaudnorm=f=150:g=15:p=0.9:m=15"
_NORMALIZE_TIMEOUT = 30.0
_LOCAL_PROCESSING_TTL = timedelta(minutes=10)


def _normalize_phone_audio(audio: bytes) -> bytes:
    """Выровнять тихую телефонную речь (например, приглушённую эхоподавлением)."""
    try:
        result = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "pipe",
                "-i", "pipe:0", "-vn", "-af", _NORMALIZE_FILTER,
                "-f", "wav", "-ac", "1", "-ar", "8000", "-c:a", "pcm_s16le", "pipe:1",
            ],
            input=audio,
            capture_output=True,
            timeout=_NORMALIZE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return audio
    if result.returncode != 0 or len(result.stdout) <= 44 or result.stdout[:4] != b"RIFF":
        return audio
    return result.stdout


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
    def __init__(
        self,
        model: "WhisperModel",
        *,
        vad_filter: bool = True,
        vad_threshold: float = 0.35,
        normalize_audio: bool = True,
        beam_size: int = 5,
    ) -> None:
        self._model = model
        self._vad_filter = vad_filter
        self._vad_threshold = vad_threshold
        self._normalize_audio = normalize_audio
        self._beam_size = beam_size

    def _recognize(self, audio: bytes, with_phrases: bool) -> list[Phrase]:
        prepared = _normalize_phone_audio(audio) if self._normalize_audio else audio
        vad_parameters = None
        if self._vad_filter:
            vad_parameters = {
                "threshold": self._vad_threshold,
                "min_silence_duration_ms": 500 if with_phrases else 800,
                "speech_pad_ms": 160 if with_phrases else 250,
            }
        segments, _ = self._model.transcribe(
            io.BytesIO(prepared),
            language="ru",
            beam_size=self._beam_size,
            condition_on_previous_text=False,
            no_speech_threshold=0.6,
            log_prob_threshold=-1.0,
            compression_ratio_threshold=2.2,
            vad_filter=self._vad_filter,
            word_timestamps=with_phrases,
            vad_parameters=vad_parameters,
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


async def _open_model(
    model_name: str,
    *,
    vad_filter: bool = True,
    vad_threshold: float = 0.35,
    normalize_audio: bool = True,
    beam_size: int = 5,
) -> LocalWhisper:
    try:
        return LocalWhisper(
            await asyncio.to_thread(_load_model, model_name),
            vad_filter=vad_filter,
            vad_threshold=vad_threshold,
            normalize_audio=normalize_audio,
            beam_size=beam_size,
        )
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        raise SystemExit(
            f"Не удалось загрузить локальную модель {model_name} "
            f"({type(error).__name__}). Запустите подготовку модели."
        ) from None


async def transcribe_local_next(settings: Settings, client: LocalWhisper) -> bool:
    # Короткая транзакция на захват задачи: не держим лок БД на всё время работы Whisper.
    # Если процесс упадёт посередине, задача освободится по TTL и будет взята повторно.
    async with SessionLocal.begin() as session:
        job = await _next_job(session)
        if job is None:
            return False
        call = await session.get(Call, job.call_id)
        if call is None:
            return True
        call_id = job.call_id
        audio_kind = transcription_audio_kind(job)
        staff_label = _staff_label(call)
        bot_before_ms = _bot_before_ms(call)
        job.operation_id = None
        job.transcription_status = Status.PROCESSING
        job.next_attempt_at = datetime.now(UTC) + _LOCAL_PROCESSING_TTL

    started = perf_counter()
    error: RecordingError | None = None
    transcript = ""
    dialogue_channels = False
    try:
        paths = await asyncio.to_thread(recording_paths, call, audio_kind, settings.recordings_dir)
        dialogue_channels = len(paths) == 2
        transcript = await recognize_tracks(
            client, paths, staff_label=staff_label, bot_before_ms=bot_before_ms,
        )
    except RecordingError as exc:
        error = exc

    async with SessionLocal.begin() as session:
        job = await session.get(RecordingJob, call_id, with_for_update=True)
        if job is None or job.transcription_status != Status.PROCESSING:
            return True
        if error is not None:
            if error.retryable:
                job.transcription_status = Status.PENDING
            _fail_or_retry(job, error)
            return True
        job.dialogue_channels = dialogue_channels
        complete_transcription(job, transcript)
        log.info("Локально распознан звонок %s за %.1f с", call_id, perf_counter() - started)
    return True


async def run_local_transcription(settings: Settings) -> None:
    if settings.recording_transcription_provider != "local":
        raise SystemExit(
            "Для локального распознавания задайте TELEPHONY_TRANSCRIPTION_PROVIDER=local"
        )
    client = await _open_model(
        settings.local_stt_model,
        vad_filter=settings.local_stt_vad_enabled,
        vad_threshold=settings.local_stt_vad_threshold,
        normalize_audio=settings.local_stt_normalize_audio,
        beam_size=settings.local_stt_beam_size,
    )
    log.info(
        "Локальное распознавание: модель %s, VAD=%s (порог %.2f), нормализация=%s",
        settings.local_stt_model,
        settings.local_stt_vad_enabled,
        settings.local_stt_vad_threshold,
        settings.local_stt_normalize_audio,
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


async def compare_local_transcription(
    settings: Settings,
    call_id: int,
    models: list[str],
    *,
    vad_filter: bool,
    normalize_audio: bool | None = None,
) -> None:
    """Проверить распознавание одной записи, не меняя сохранённые результаты."""
    use_normalize = (
        settings.local_stt_normalize_audio if normalize_audio is None else normalize_audio
    )
    try:
        async with SessionLocal() as session:
            job = await session.get(RecordingJob, call_id)
            call = await session.get(Call, call_id)
            if call is None or job is None:
                raise SystemExit(f"Звонок {call_id} или задача обработки записи не найдены")
            paths = await asyncio.to_thread(
                recording_paths, call, job.audio_kind, settings.recordings_dir,
            )
            staff_label = _staff_label(call)
            bot_before_ms = _bot_before_ms(call)

        print(f"Звонок {call_id}. Дорожек для распознавания: {len(paths)}", flush=True)
        for model in dict.fromkeys(models):
            client = await _open_model(
                model,
                vad_filter=vad_filter,
                vad_threshold=settings.local_stt_vad_threshold,
                normalize_audio=use_normalize,
                beam_size=settings.local_stt_beam_size,
            )
            started = perf_counter()
            transcript = await recognize_tracks(
                client, paths, staff_label=staff_label, bot_before_ms=bot_before_ms,
            )
            del client
            vad = "с VAD" if vad_filter else "без VAD"
            norm = "с норм." if use_normalize else "без норм."
            print(f"\n{model} · {vad} · {norm} · {perf_counter() - started:.1f} с", flush=True)
            print(transcript or "Речь не распознана", flush=True)
    except RecordingError as error:
        raise SystemExit(str(error)) from None
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Локальное распознавание записей звонков")
    commands = parser.add_subparsers(dest="command", required=True)
    download = commands.add_parser("download", help="Подготовить локальную модель")
    download.add_argument("--model")
    commands.add_parser("run", help="Запустить обработку очереди")
    compare = commands.add_parser("compare", help="Проверить модели на записи одного звонка")
    compare.add_argument("call_id", type=int)
    compare.add_argument("--models", nargs="+")
    compare.add_argument("--without-vad", action="store_true")
    compare.add_argument("--without-normalize", action="store_true")
    args = parser.parse_args()
    settings = get_settings()
    logging.basicConfig(level=settings.log_level.upper())
    if args.command == "download":
        from faster_whisper.utils import download_model

        model = args.model or settings.local_stt_model
        download_model(model, cache_dir=str(MODEL_CACHE))
        log.info("Модель %s подготовлена", model)
    elif args.command == "compare":
        asyncio.run(compare_local_transcription(
            settings,
            args.call_id,
            args.models or [settings.local_stt_model, "medium"],
            vad_filter=not args.without_vad,
            normalize_audio=False if args.without_normalize else None,
        ))
    else:
        asyncio.run(run_local_transcription(settings))


if __name__ == "__main__":
    main()
