from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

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
        process_call_id="",
    )
    assert settings.recording_transcription_provider == "local"
    assert settings.process_call_id is None
    assert settings.speech_provider == "aiai"


async def test_local_worker_saves_dialogue_for_selected_call(tmp_path, monkeypatch) -> None:
    base = tmp_path / "call"
    (tmp_path / "call-client.wav").write_bytes(mono_wav(b"\x01\x00" * 8000))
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
        def transcribe(self, stream, *, language, vad_filter):
            assert language == "ru" and vad_filter is True
            text = "Вопрос" if stream.getvalue()[44] == 1 else "Ответ"
            return iter([SimpleNamespace(start=0, text=text)]), None

    class Session:
        async def get(self, model, call_id):
            assert model is Call and call_id == 17
            return call

    session = Session()

    async def next_job(current_session, call_id):
        assert current_session is session and call_id == 17
        return job

    @asynccontextmanager
    async def begin():
        yield session

    monkeypatch.setattr(local_transcription, "SessionLocal", SimpleNamespace(begin=begin))
    monkeypatch.setattr(local_transcription, "_next_job", next_job)
    settings = Settings(
        _env_file=None,
        transcription_provider="local",
        process_call_id=17,
        recordings_dir=tmp_path,
    )
    assert await local_transcription.transcribe_local_next(settings, LocalWhisper(Model()))
    assert job.transcription_status == Status.COMPLETED
    assert job.transcript == "[00:00] Клиент: Вопрос\n[00:02] Сотрудник: Ответ"
    assert job.dialogue_channels is True
    assert job.summary_status == "pending"
