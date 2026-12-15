import wave
from base64 import b64decode
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

from app.db.models import Call, RecordingJob
from app.services.journal import Outcome
from app.services.recording_queue import _inspect_calls, _ready_jobs, is_afterhours_recording
from app.services.recording_transcript import recording_paths
from app.services.recordings import ready_recording
from app.services.transcription import (
    Status,
    _wav_content,
    complete_transcription,
    transcription_audio_kind,
)


def write_wav(path: Path, frames: bytes) -> None:
    with wave.open(str(path), "wb") as recording:
        recording.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        recording.writeframes(frames)


def test_recording_is_available_only_after_call_ends(tmp_path: Path) -> None:
    path = tmp_path / "conversation.wav"
    write_wav(path, b"\x00\x01" * 16)
    call = Call(recording=str(path.with_suffix("")))

    assert ready_recording(call, "mix", tmp_path) is None

    call.ended_at = datetime.now(UTC)
    assert ready_recording(call, "mix", tmp_path) == path


def test_message_is_available_once_the_file_is_complete(tmp_path: Path) -> None:
    path = tmp_path / "message.wav"
    call = Call(ended_at=datetime.now(UTC), message_file=str(path))

    assert ready_recording(call, "message", tmp_path) is None

    write_wav(path, b"")
    assert ready_recording(call, "message", tmp_path) is None

    write_wav(path, b"\x00\x01" * 16)
    content = path.read_bytes()
    path.write_bytes(content[:-1])
    assert ready_recording(call, "message", tmp_path) is None

    path.write_bytes(content)
    assert ready_recording(call, "message", tmp_path) == path
    assert ready_recording(call, "message", tmp_path / "other") is None


def test_transcription_uses_aligned_channels_and_falls_back_to_mix(tmp_path: Path) -> None:
    client = tmp_path / "call-client.wav"
    staff = tmp_path / "call-staff.wav"
    mix = tmp_path / "call.wav"
    write_wav(client, b"\x01\x02\x03\x04")
    write_wav(mix, b"\x00\x01\x00\x01")
    call = Call(recording=str(mix.with_suffix("")), ended_at=datetime.now(UTC))

    content, dialogue = _wav_content(call, "mix", tmp_path)
    assert not dialogue
    assert b64decode(content) == mix.read_bytes()

    write_wav(staff, b"\x05\x06")
    content, dialogue = _wav_content(call, "mix", tmp_path)
    assert dialogue
    with wave.open(BytesIO(b64decode(content)), "rb") as stereo:
        assert (stereo.getnchannels(), stereo.getframerate()) == (2, 8000)
        assert stereo.readframes(2) == b"\x01\x02\x05\x06\x03\x04\x00\x00"


def test_full_voicemail_is_selected_only_for_confirmed_client_track(tmp_path: Path) -> None:
    full = tmp_path / "call.wav"
    client = tmp_path / "call-client.wav"
    staff = tmp_path / "call-staff.wav"
    message = tmp_path / "message.wav"
    write_wav(full, b"\x01\x02" * 20)
    write_wav(staff, b"\x05\x06" * 20)
    write_wav(message, b"\x03\x04" * 5)
    ended_at = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
    call = Call(
        id=1, outcome=Outcome.MESSAGE_AFTERHOURS, ended_at=ended_at,
        recording=str(full.with_suffix("")), message_file=str(message),
    )
    # Без дорожки клиента полная расшифровка не включается, чтобы не расшифровывать АТС из mix.
    assert _ready_jobs([call], tmp_path, frozenset({1}))[0]["audio_kind"] == "message"

    write_wav(client, b"\x07\x08" * 20)
    assert _ready_jobs([call], tmp_path)[0]["audio_kind"] == "message"
    job = _ready_jobs([call], tmp_path, frozenset({1}))[0]
    assert job == {"call_id": 1, "audio_kind": "fullmsg", "bitrix_routing_status": "pending"}
    audio, dialogue = _wav_content(call, "fullmsg", tmp_path)
    assert not dialogue
    assert b64decode(audio) == client.read_bytes()
    assert recording_paths(call, "fullmsg", tmp_path) == [client]


def test_afterhours_without_voicemail_uses_client_track_unless_bot_ran(tmp_path: Path) -> None:
    full = tmp_path / "call.wav"
    client = tmp_path / "call-client.wav"
    staff = tmp_path / "call-staff.wav"
    empty_message = tmp_path / "message.wav"
    write_wav(full, b"\x01\x02" * 20)
    write_wav(client, b"\x07\x08" * 20)
    write_wav(staff, b"\x05\x06" * 20)
    write_wav(empty_message, b"")
    stem = str(full.with_suffix(""))
    ended_at = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
    calls = [
        Call(id=1, outcome=Outcome.ABANDONED_MENU, recording=stem, ended_at=ended_at),
        Call(
            id=2, outcome=Outcome.MESSAGE_AFTERHOURS, recording=stem,
            message_file=str(empty_message), ended_at=ended_at,
        ),
        Call(
            id=3, outcome=Outcome.MESSAGE_AFTERHOURS, recording=stem,
            message_file=str(empty_message), bot_started_at=ended_at, ended_at=ended_at,
        ),
    ]
    assert _ready_jobs(calls, tmp_path, frozenset({1, 2, 3})) == [
        {"call_id": 1, "audio_kind": "client", "bitrix_routing_status": "skipped"},
        {"call_id": 2, "audio_kind": "client", "bitrix_routing_status": "skipped"},
        {"call_id": 3, "audio_kind": "mix", "bitrix_routing_status": "skipped"},
    ]
    assert recording_paths(calls[0], "client", tmp_path) == [client]
    audio, dialogue = _wav_content(calls[0], "client", tmp_path)
    assert not dialogue
    assert b64decode(audio) == client.read_bytes()


def test_voicemail_transcribes_message_before_full_recording() -> None:
    job = RecordingJob(call_id=1, audio_kind="fullmsg", transcription_status=Status.PENDING)
    assert transcription_audio_kind(job) == "message"

    complete_transcription(job, "Прошу перезвонить.")
    assert job.transcription_status == Status.PENDING
    assert transcription_audio_kind(job) == "client"

    complete_transcription(job, "Алло, слышно? Прошу перезвонить.")
    assert job.transcription_status == Status.COMPLETED
    assert job.transcript == "Прошу перезвонить."
    assert job.full_transcript == "Алло, слышно? Прошу перезвонить."


def test_bot_recordings_are_queued_even_when_a_human_did_not_answer(tmp_path: Path) -> None:
    path = tmp_path / "conversation.wav"
    write_wav(path, b"\x00\x01" * 16)
    stem = str(path.with_suffix(""))
    ended_at = datetime.now(UTC)
    calls = [
        Call(id=1, outcome=Outcome.BOT_ANSWERED, recording=stem, ended_at=ended_at),
        Call(id=2, outcome=Outcome.ANSWERED, recording=stem, ended_at=ended_at),
        Call(id=3, outcome=Outcome.BOT_ANSWERED, recording=stem),
        Call(
            id=4, outcome=Outcome.ABANDONED_QUEUE, recording=stem,
            bot_started_at=ended_at, ended_at=ended_at,
        ),
        Call(id=5, outcome=Outcome.ABANDONED_QUEUE, recording=stem, ended_at=ended_at),
        Call(
            id=6, outcome=Outcome.MESSAGE_AFTERHOURS, recording=stem, message_file=str(path),
            bot_started_at=ended_at, ended_at=ended_at,
        ),
    ]

    assert _ready_jobs(calls, tmp_path) == [
        {
            "call_id": 1,
            "audio_kind": "mix",
            "bitrix_routing_status": "pending",
        },
        {
            "call_id": 2,
            "audio_kind": "mix",
            "bitrix_routing_status": "pending",
        },
        {
            "call_id": 4,
            "audio_kind": "mix",
            "bitrix_routing_status": "skipped",
        },
        {
            "call_id": 6,
            "audio_kind": "message",
            "bitrix_routing_status": "pending",
        },
    ]


def test_inspect_calls_caches_metadata_and_uses_recording_source(tmp_path: Path) -> None:
    full = tmp_path / "call.wav"
    client = tmp_path / "call-client.wav"
    message = tmp_path / "message.wav"
    write_wav(full, b"\x01\x02" * 8000)  # 1 second at 8kHz
    write_wav(client, b"\x03\x04" * 8000)
    write_wav(message, b"\x05\x06" * 4000)
    call = Call(
        id=10, outcome=Outcome.MESSAGE_AFTERHOURS,
        ended_at=datetime(2026, 12, 15, 10, 0, tzinfo=UTC),
        recording=str(full.with_suffix("")), recording_source="afterhours",
        message_file=str(message),
    )
    assert is_afterhours_recording(call) is True

    jobs, metadata = _inspect_calls([call], tmp_path)
    assert jobs == [{"call_id": 10, "audio_kind": "fullmsg", "bitrix_routing_status": "pending"}]
    assert metadata == [{
        "call_id": 10,
        "has_recording": True,
        "has_message": True,
        "recording_duration_seconds": 1,
    }]

    call.recording_source = "inbound"
    assert is_afterhours_recording(call) is False
