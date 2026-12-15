from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from unittest.mock import call as mock_call

from app.config import Settings
from app.db.models import Call, RecordingJob
from app.services import local_transcription
from app.services.aiai import mono_wav
from app.services.journal import Outcome
from app.services.local_transcription import LocalWhisper
from app.services.transcription import Status


def test_local_recordings_override_cloud_bot_settings() -> None:
    settings = Settings(
        _env_file=None,
        speech_provider="aiai",
        transcription_provider="local",
    )
    assert settings.recording_transcription_provider == "local"
    assert settings.speech_provider == "aiai"


def test_legacy_call_id_applies_only_to_bitrix_and_new_setting_has_priority(monkeypatch) -> None:
    monkeypatch.delenv("TELEPHONY_BITRIX_TEST_CALL_ID", raising=False)
    monkeypatch.setenv("TELEPHONY_PROCESS_CALL_ID", "17")
    assert Settings(_env_file=None).bitrix_test_call_id == 17
    monkeypatch.setenv("TELEPHONY_BITRIX_TEST_CALL_ID", "42")
    assert Settings(_env_file=None).bitrix_test_call_id == 42
    monkeypatch.setenv("TELEPHONY_BITRIX_TEST_CALL_ID", "")
    assert Settings(_env_file=None).bitrix_test_call_id is None


async def test_local_worker_processes_call_outside_bitrix_test_scope(tmp_path, monkeypatch) -> None:
    base = tmp_path / "call"
    client_speech = b"\x01\x00" * 8000
    (tmp_path / "call-client.wav").write_bytes(
        mono_wav(client_speech + b"\0" * 48_000 + client_speech)
    )
    (tmp_path / "call-staff.wav").write_bytes(mono_wav(b"\0" * 32_000 + b"\x02\x00" * 8000))
    call = Call(id=17, ended_at=datetime.now(UTC), recording=str(base), outcome=Outcome.ANSWERED)
    job = RecordingJob(
        call_id=17,
        audio_kind="mix",
        transcription_status=Status.PENDING,
        retry_count=0,
        summary_status="pending",
    )

    class Model:
        def transcribe(
            self,
            stream,
            *,
            language,
            beam_size,
            condition_on_previous_text,
            no_speech_threshold,
            log_prob_threshold,
            compression_ratio_threshold,
            vad_filter,
            word_timestamps,
            vad_parameters,
        ):
            assert language == "ru" and vad_filter is True
            assert condition_on_previous_text is False and beam_size == 5
            assert word_timestamps is True and vad_parameters["min_silence_duration_ms"] == 500
            assert vad_parameters["threshold"] == 0.35
            if stream.getvalue()[44] == 1:
                words = [
                    SimpleNamespace(start=start, end=end, word=text)
                    for start, end, text in (
                        (0, 0.3, " Первый"),
                        (0.5, 0.8, " вопрос."),
                        (4, 4.4, " Уточнение."),
                    )
                ]
                segment = SimpleNamespace(start=0, text="Первый вопрос. Уточнение.", words=words)
            else:
                segment = SimpleNamespace(start=0, text="Ответ.", words=None)
            return iter([segment]), None

    in_tx = False
    tx_count = 0

    class Session:
        async def get(self, model, call_id, *, with_for_update=False):
            assert call_id == 17
            if model is Call:
                return call
            assert model is RecordingJob and with_for_update is True
            return job

    session = Session()

    async def next_job(current_session):
        assert current_session is session
        return job

    @asynccontextmanager
    async def begin():
        nonlocal in_tx, tx_count
        tx_count += 1
        in_tx = True
        try:
            yield session
        finally:
            in_tx = False

    original_transcribe = Model.transcribe

    def checked_transcribe(self, *args, **kwargs):
        assert not in_tx, "Whisper не должен работать внутри открытой транзакции БД"
        assert job.transcription_status == Status.PROCESSING
        return original_transcribe(self, *args, **kwargs)

    monkeypatch.setattr(Model, "transcribe", checked_transcribe)
    monkeypatch.setattr(local_transcription, "SessionLocal", SimpleNamespace(begin=begin))
    monkeypatch.setattr(local_transcription, "_next_job", next_job)
    settings = Settings(
        _env_file=None,
        transcription_provider="local",
        TELEPHONY_BITRIX_TEST_CALL_ID=42,
        recordings_dir=tmp_path,
    )
    assert settings.bitrix_test_call_id == 42
    assert await local_transcription.transcribe_local_next(
        settings, LocalWhisper(Model(), normalize_audio=False)
    )
    assert tx_count == 2
    assert job.transcription_status == Status.COMPLETED
    assert job.transcript == (
        "[00:00] Клиент: Первый вопрос.\n[00:02] Сотрудник: Ответ.\n[00:04] Клиент: Уточнение."
    )
    assert job.dialogue_channels is True
    assert job.summary_status == "pending"


async def test_compare_models_reuses_same_tracks_without_saving_results(monkeypatch, capsys):
    settings = Settings(_env_file=None, transcription_provider="local")
    recording = Call(id=17, outcome=Outcome.ANSWERED)
    job = RecordingJob(call_id=17, audio_kind="mix", transcript="Сохранённый текст")
    session = SimpleNamespace(get=AsyncMock(side_effect=[job, recording]))
    paths = [Path("client.wav"), Path("staff.wav")]
    small, medium = object(), object()

    @asynccontextmanager
    async def open_session():
        yield session

    monkeypatch.setattr(local_transcription, "SessionLocal", open_session)
    monkeypatch.setattr(local_transcription, "engine", SimpleNamespace(dispose=AsyncMock()))
    monkeypatch.setattr(local_transcription, "recording_paths", Mock(return_value=paths))
    load = AsyncMock(side_effect=[small, medium])
    recognize = AsyncMock(side_effect=["Текст small", "Текст medium"])
    monkeypatch.setattr(local_transcription, "_open_model", load)
    monkeypatch.setattr(local_transcription, "recognize_tracks", recognize)

    await local_transcription.compare_local_transcription(
        settings, 17, ["small", "medium"], vad_filter=False,
    )

    assert load.await_args_list == [
        mock_call(
            "small", vad_filter=False, vad_threshold=0.35, normalize_audio=True, beam_size=5,
        ),
        mock_call(
            "medium", vad_filter=False, vad_threshold=0.35, normalize_audio=True, beam_size=5,
        ),
    ]
    assert recognize.await_args_list == [
        mock_call(small, paths, staff_label="Сотрудник", bot_before_ms=None),
        mock_call(medium, paths, staff_label="Сотрудник", bot_before_ms=None),
    ]
    assert job.transcript == "Сохранённый текст"
    output = capsys.readouterr().out
    assert "Дорожек для распознавания: 2" in output
    assert "Текст small" in output and "Текст medium" in output


async def test_local_worker_transcribes_fullmsg_message_then_client_only(
    tmp_path, monkeypatch,
) -> None:
    base = tmp_path / "call"
    message = tmp_path / "message.wav"
    (tmp_path / "call-client.wav").write_bytes(mono_wav(b"\x01\x00" * 8000))
    (tmp_path / "call-staff.wav").write_bytes(mono_wav(b"\x02\x00" * 8000))
    (tmp_path / "call.wav").write_bytes(mono_wav(b"\x03\x00" * 8000))
    message.write_bytes(mono_wav(b"\x04\x00" * 8000))
    call = Call(
        id=18, ended_at=datetime.now(UTC), recording=str(base), message_file=str(message),
        outcome=Outcome.MESSAGE_AFTERHOURS,
    )
    job = RecordingJob(
        call_id=18, audio_kind="fullmsg", transcription_status=Status.PENDING,
        retry_count=0, summary_status="pending",
    )
    seen_markers = []

    class Model:
        def transcribe(
            self,
            stream,
            *,
            language,
            beam_size,
            condition_on_previous_text,
            no_speech_threshold,
            log_prob_threshold,
            compression_ratio_threshold,
            vad_filter,
            word_timestamps,
            vad_parameters,
        ):
            assert language == "ru" and vad_filter is True
            assert condition_on_previous_text is False and beam_size == 5
            assert word_timestamps is False
            assert vad_parameters == {
                "threshold": 0.35, "min_silence_duration_ms": 800, "speech_pad_ms": 250,
            }
            marker = stream.getvalue()[44]
            seen_markers.append(marker)
            text = "Перезвоните." if marker == 4 else "Алло, есть кто? Перезвоните."
            return iter([SimpleNamespace(start=0, text=text, words=None)]), None

    class Session:
        async def get(self, model, call_id, *, with_for_update=False):
            assert call_id == 18
            if model is Call:
                return call
            assert model is RecordingJob and with_for_update is True
            return job

    session = Session()

    async def next_job(current_session):
        assert current_session is session
        return job

    @asynccontextmanager
    async def begin():
        yield session

    monkeypatch.setattr(local_transcription, "SessionLocal", SimpleNamespace(begin=begin))
    monkeypatch.setattr(local_transcription, "_next_job", next_job)
    settings = Settings(_env_file=None, transcription_provider="local", recordings_dir=tmp_path)
    whisper = LocalWhisper(Model(), normalize_audio=False)

    assert await local_transcription.transcribe_local_next(settings, whisper)
    assert job.transcription_status == Status.PENDING
    assert job.transcript == "Перезвоните."
    assert job.full_transcript is None
    assert job.dialogue_channels is False

    assert await local_transcription.transcribe_local_next(settings, whisper)
    assert job.transcription_status == Status.COMPLETED
    assert job.transcript == "Перезвоните."
    assert job.full_transcript == "Алло, есть кто? Перезвоните."
    assert job.dialogue_channels is False
    assert seen_markers == [4, 1]


def test_normalize_phone_audio_falls_back_cleanly_when_ffmpeg_unavailable(monkeypatch) -> None:
    raw = mono_wav(b"\x01\x00" * 160)
    monkeypatch.setattr(
        local_transcription.subprocess, "run", Mock(side_effect=FileNotFoundError),
    )
    assert local_transcription._normalize_phone_audio(raw) == raw

    normalized = mono_wav(b"\x05\x00" * 160)
    monkeypatch.setattr(
        local_transcription.subprocess,
        "run",
        Mock(return_value=SimpleNamespace(returncode=0, stdout=normalized)),
    )
    assert local_transcription._normalize_phone_audio(raw) == normalized
