#!/usr/bin/env python3
"""Голосовой диалог SAVT на время звонка."""

import base64
import binascii
import io
import json
import os
import re
import signal
import sys
import wave
from array import array
from collections import deque
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from select import select
from tempfile import TemporaryDirectory
from time import monotonic

SECRET_FILE = Path("/etc/asterisk/savt-voice-bot.secret")
AUDIO_FD = 3  # EAGI передаёт сюда входящий PCM канала.
SAMPLE_RATE = 8000
FRAME_BYTES = 320  # 20 мс моно, 16 бит.
SPEECH_LEVEL = 192
START_SILENCE_SECONDS = 5
END_SILENCE_SECONDS = 1.4
SHORT_SPEECH_BYTES = 2 * SAMPLE_RATE * 2  # Реплики короче 2 секунд ждём чуть дольше на паузе.
SHORT_END_SILENCE_SECONDS = 1.8
THINKING_DELAY_SECONDS = 0.25
TURN_TIMEOUT_SECONDS = 17
MAX_SPEECH_BYTES = 29 * SAMPLE_RATE * 2
MAX_ANSWER_BYTES = 2_000_044
MAX_RESPONSE_BYTES = 2_700_000
REFERENCE_PROMPTS = {
    "reference_found": "bot_reference_found",
    "reference_unavailable": "bot_reference_unavailable",
    "ask_question": "bot_ask_question",
}
FAULT_STAGES = {"ask_fault_location": "fault_location", "ask_fault_symptom": "fault_symptom"}
SMALL_TALK_PROMPTS = {
    "hello": "bot_hello",
    "hearing": "bot_hearing",
    "how_are_you": "bot_how_are_you",
    "thanks": "bot_thanks",
}


class VoiceApiError(RuntimeError):
    def __init__(self, endpoint: str, status: int) -> None:
        super().__init__(f"API голосового бота вернул HTTP {status}")
        self.endpoint = endpoint.rsplit("/", 1)[-1]
        self.status = status


def agi(command: str) -> int:
    print(command, flush=True)
    response = sys.stdin.readline()
    result = re.match(r"200 result=(-?\d+)(?:\s|$)", response)
    if result is None:
        raise RuntimeError("Asterisk не подтвердил команду AGI")
    return int(result[1])


def report_bot(linkedid: str | None, stage: str, error: VoiceApiError | None = None) -> None:
    if not linkedid:
        return
    details = f",Endpoint: {error.endpoint},HTTPStatus: {error.status}" if error else ""
    try:
        agi(f'EXEC UserEvent "SavtBot,Linkedid: {linkedid},Stage: {stage}{details}"')
    except (OSError, RuntimeError):
        # Диагностика не меняет маршрут звонка при обрыве канала AGI.
        pass


def _choice(result: int, answered: bool) -> str | None:
    if result in (ord("0"), ord("2")):
        return "operator"
    if answered and result == ord("1"):
        return "answered"
    if result < 0:
        return "hangup"
    return None


def _play(path: Path, digits: str) -> int:
    return agi(f'STREAM FILE "{path}" "{digits}"')


class Utterance:
    def __init__(self) -> None:
        # 400 мс буфера до начала речи, чтобы не обрезать первые согласные.
        self.pre_roll: deque[bytes] = deque(maxlen=20)
        self.pcm = bytearray()
        self.voiced_frames = 0
        self.last_speech: float | None = None
        self.last_speech_end = 0
        self.too_long = False

    def add(self, frame: bytes, now: float) -> None:
        samples = array("h", frame)
        voiced = sum(map(abs, samples)) >= SPEECH_LEVEL * len(samples)
        if self.last_speech is None:
            self.pre_roll.append(frame)
            self.voiced_frames = self.voiced_frames + 1 if voiced else 0
            if self.voiced_frames < 3:
                return
            self.pcm.extend(b"".join(self.pre_roll))
        elif len(self.pcm) < MAX_SPEECH_BYTES:
            self.pcm.extend(frame)
        elif voiced:
            self.too_long = True

        if voiced:
            self.last_speech = now
            self.last_speech_end = len(self.pcm)

    def audio(self) -> bytes:
        if self.last_speech is None or self.too_long:
            return b""
        output = io.BytesIO()
        with wave.open(output, "wb") as wav:
            wav.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
            # Оставляем 200 мс после последнего слышимого звука.
            pcm = self.pcm[:self.last_speech_end + 10 * FRAME_BYTES]
            if sys.byteorder == "big":
                samples = array("h", pcm)
                samples.byteswap()
                pcm = samples.tobytes()
            wav.writeframes(pcm)
        return output.getvalue()


def _read_pcm() -> bytes:
    data = bytearray()
    while True:
        try:
            block = os.read(AUDIO_FD, 8192)
        except BlockingIOError:
            break
        if not block:
            break
        data.extend(block)
    return bytes(data)


def listen(digits: str, answered: bool) -> tuple[str | None, bytes]:
    _read_pcm()
    choice = _choice(_play(Path("beep"), digits), answered)
    if choice is not None:
        return choice, b""
    utterance = Utterance()
    buffer = bytearray(_read_pcm())
    start_deadline = monotonic() + START_SILENCE_SECONDS
    while True:
        result = agi("WAIT FOR DIGIT 100")
        choice = _choice(result, answered)
        if choice is not None:
            return choice, b""

        buffer.extend(_read_pcm())
        now = monotonic()
        complete = len(buffer) - len(buffer) % FRAME_BYTES
        for index in range(0, complete, FRAME_BYTES):
            utterance.add(bytes(buffer[index:index + FRAME_BYTES]), now)
        del buffer[:complete]
        if utterance.too_long:
            return "too_long", b""

        if result == ord("#"):
            break
        if utterance.last_speech is None:
            if now >= start_deadline:
                break
        else:
            silence_limit = (
                SHORT_END_SILENCE_SECONDS
                if utterance.last_speech_end < SHORT_SPEECH_BYTES
                else END_SILENCE_SECONDS
            )
            if now - utterance.last_speech >= silence_limit:
                break

    return None, utterance.audio()


def _request_turn(
    secret: str, endpoint: str, data: dict, deadline: float, wait_file: Path | None = None,
) -> dict:
    payload = json.dumps(data, ensure_ascii=False).encode()
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("Истекло время ожидания ответа бота")
    with closing(HTTPConnection("127.0.0.1", 8000, timeout=remaining)) as connection:
        connection.request(
            "POST",
            endpoint,
            body=payload,
            headers={
                "Content-Type": "application/json", "X-Telephony-Secret": secret,
                "X-SAVT-Local-Prompts": "1",
            },
        )
        if wait_file is not None and connection.sock is not None:
            readable, _, _ = select([connection.sock], [], [], THINKING_DELAY_SECONDS)
            if not readable:
                answered = bool(data["history"])
                choice = _choice(_play(wait_file, "012" if answered else "02"), answered)
                if choice is not None:
                    return {"status": "done" if choice == "answered" else choice}
        with connection.getresponse() as response:
            if response.status != 200:
                raise VoiceApiError(endpoint, response.status)
            body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise RuntimeError("Ответ голосового бота слишком длинный")
    result = json.loads(body)
    if not isinstance(result, dict) or result.get("status") not in (
        "answered", "operator", "done", "repeat", "emergency", "urgent_operator", "no_answer",
        "confirm_reference", "ask_reference_digits", "suggest_reference",
        "question_ready", "small_talk", "ended",
        *REFERENCE_PROMPTS, *FAULT_STAGES,
    ):
        raise RuntimeError("API голосового бота вернул неизвестный результат")
    return result


def fetch_turn(secret: str, audio: bytes, context: dict, wait_file: Path) -> dict:
    deadline = monotonic() + TURN_TIMEOUT_SECONDS
    turn = _request_turn(secret, "/internal/telephony/voice-turn", {
        **context, "audio": base64.b64encode(audio).decode("ascii"), "prepare_question": True,
        "clarify_fault": True,
    }, deadline)
    if turn["status"] != "question_ready":
        return turn

    question = turn.get("question")
    if not isinstance(question, str) or not question.strip():
        raise RuntimeError("API не вернул распознанный вопрос")
    return _request_turn(secret, "/internal/telephony/voice-answer", {
        "question": question, "history": context["history"], "linkedid": context["linkedid"],
    }, deadline, wait_file if turn.get("thinking") is True else None)


def dialogue(secret: str, phrases: Path, suffix: str, linkedid: str | None) -> str:
    history = []
    retries = 0
    stage = "reference"
    reference = None
    pending_question = None
    suggested_reference = False
    reported = False
    prompt = phrases / f"bot_question{suffix}"
    with TemporaryDirectory(prefix="savt-voice-") as directory:
        answer_path = Path(directory, "answer")
        while True:
            digits = "012" if history else "02"
            if prompt is not None:
                choice = _choice(_play(prompt, digits), bool(history))
                if choice is not None:
                    return choice
            choice, audio = listen(digits, bool(history))
            if choice == "too_long":
                prompt = phrases / "bot_retry_long"
                continue
            if choice is not None:
                return choice
            if audio:
                turn = fetch_turn(
                    secret, audio,
                    {
                        "history": history, "stage": stage,
                        "reference": reference, "linkedid": linkedid,
                        "pending_question": pending_question,
                    },
                    phrases / "bot_wait",
                )
            else:
                turn = {"status": "repeat"}
            report_bot(linkedid, turn["status"] if audio else "no_audio")
            if linkedid and not reported and turn["status"] in (
                "answered", "confirm_reference", "ask_reference_digits", "suggest_reference",
                "no_answer", "urgent_operator", *REFERENCE_PROMPTS, *FAULT_STAGES,
            ):
                agi(f'EXEC UserEvent "SavtCall,Stage: bot_answered,Linkedid: {linkedid}"')
                reported = True
            match turn["status"]:
                case "hangup":
                    return "hangup"
                case "emergency":
                    if _play(phrases / "bot_emergency", "") >= 0:
                        return "emergency"
                    return "operator"
                case "urgent_operator":
                    _play(phrases / "bot_urgent_operator", "")
                    return "operator"
                case "suggest_reference":
                    if not suggested_reference:
                        suggested_reference = True
                        stage, reference = "reference", None
                        pending_question = turn.get("question") or None
                        prompt = phrases / f"bot_suggest_reference{suffix}"
                        retries = 0
                        continue
                    history.clear()
                    retries = 0
                    stage, reference, pending_question = "question", None, None
                    prompt = phrases / f"bot_no_answer{suffix}"
                    continue
                case "no_answer":
                    history.clear()
                    retries = 0
                    stage, reference, pending_question = "question", None, None
                    prompt = phrases / f"bot_no_answer{suffix}"
                    continue
                case "operator":
                    return "operator"
                case "done":
                    return "answered" if history else "ended"
                case "ended":
                    return "ended" if _play(phrases / "bot_goodbye", "") >= 0 else "hangup"
                case "small_talk":
                    prompt_name = turn.get("prompt")
                    if not isinstance(prompt_name, str) or prompt_name not in SMALL_TALK_PROMPTS:
                        raise RuntimeError("API голосового бота вернул неизвестную подсказку")
                    prompt = phrases / SMALL_TALK_PROMPTS[prompt_name]
                    retries = 0
                    continue
                case "ask_reference_digits":
                    stage, reference, pending_question = "reference", None, None
                    prompt = phrases / "bot_ask_reference_digits"
                    retries = 0
                    continue
                case "repeat":
                    if retries:
                        if stage in ("reference", "confirm_reference"):
                            stage, reference, pending_question = "question", None, None
                            retries = 0
                            prompt = phrases / "bot_ask_question"
                            continue
                        return "operator"
                    retries += 1
                    prompt = phrases / "bot_retry"
                    continue
            retries = 0
            if turn["status"] in REFERENCE_PROMPTS:
                if turn["status"] == "reference_found":
                    history.clear()
                stage, reference, pending_question = "question", None, None
                prompt = phrases / REFERENCE_PROMPTS[turn["status"]]
                continue
            if turn["status"] in FAULT_STAGES:
                pending_question = turn.get("question")
                if not isinstance(pending_question, str) or not pending_question.strip():
                    raise RuntimeError("API не вернул вопрос для уточнения неисправности")
                stage, reference = FAULT_STAGES[turn["status"]], None
                prompt = phrases / f"bot_{stage}"
                continue
            answer = base64.b64decode(turn["audio"], validate=True)
            if len(answer) > MAX_ANSWER_BYTES or answer[:4] != b"RIFF" or answer[8:12] != b"WAVE":
                raise RuntimeError("API голосового бота вернул некорректный WAV")
            answer_path.with_suffix(".wav").write_bytes(answer)
            if turn["status"] == "confirm_reference":
                reference = turn["reference"]
                if not isinstance(reference, dict):
                    raise RuntimeError("API голосового бота вернул неверный номер")
                pending_question = turn.get("question")
                stage, prompt = "confirm_reference", answer_path
                continue
            exchange = turn["exchange"]
            if not isinstance(exchange, dict):
                raise RuntimeError("API голосового бота вернул неверный контекст")
            choice = _choice(_play(answer_path, "012"), True)
            if choice is not None:
                return choice
            prompt = None if history else phrases / f"bot_feedback{suffix}"
            history = [*history[-1:], exchange]
            stage, reference, pending_question = "question", None, None


def run() -> None:
    for line in sys.stdin:  # Заголовки окружения AGI заканчиваются пустой строкой.
        if not line.strip():
            break
    else:
        return

    phrases = Path(sys.argv[1]) if len(sys.argv) >= 2 else Path("/var/lib/asterisk/phrases")
    suffix = "_afterhours" if len(sys.argv) >= 3 and sys.argv[2] == "_afterhours" else ""
    linkedid = sys.argv[3] if len(sys.argv) >= 4 and sys.argv[3] else None
    report_bot(linkedid, "started")
    try:
        secret = SECRET_FILE.read_text(encoding="ascii").strip()
        if not secret:
            report_bot(linkedid, "missing_secret")
            return
        os.set_blocking(AUDIO_FD, False)
        result = dialogue(secret, phrases, suffix, linkedid)
        if result in ("answered", "ended", "emergency"):
            agi(f"SET VARIABLE SAVT_BOT_RESULT {result}")
        elif result == "operator":
            report_bot(linkedid, "transferred")
    except VoiceApiError as error:
        report_bot(linkedid, "api_error", error)
        print(f"SAVT voice bot: {error.endpoint} HTTP {error.status}", file=sys.stderr)
    except TimeoutError:
        report_bot(linkedid, "timeout")
        print("SAVT voice bot: timeout", file=sys.stderr)
    except (
        OSError, HTTPException, ValueError, KeyError, TypeError, binascii.Error, RuntimeError
    ) as error:
        report_bot(linkedid, "error")
        # Секрет, звук звонящего и ответ бота не выводим из процесса AGI.
        print(f"SAVT voice bot: {type(error).__name__}", file=sys.stderr)


def on_hangup(_signal, _frame) -> None:
    raise SystemExit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGHUP, on_hangup)
    run()
