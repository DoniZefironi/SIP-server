import asyncio
import base64
import binascii
import hmac
import inspect
import logging
import struct
import wave
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from time import perf_counter
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Path, Request, Response
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db.models import Call, CallEvent
from app.db.session import get_session
from app.services.aiai import AiaiError, _is_local_host, aiai_connection
from app.services.local_synthesis import SileroError
from app.services.savtassist import (
    CallObjectLookup,
    ConfirmedObject,
    ObjectLookupRequest,
    QuestionAnswer,
    QuestionRequest,
    SavtAssist,
    SavtAssistError,
    ScopedQuestionRequest,
)
from app.services.vibecode import VibecodeError
from app.services.voice_answers import (
    has_fault_location,
    has_fault_symptom,
    is_fault_report,
    is_relevant_answer,
    phone_channel_answer,
)
from app.services.voice_bot import (
    MAX_QUESTION_BYTES,
    MAX_VOICE_TURN_BYTES,
    MAX_VOICE_WAV_BYTES,
    VOICE_RECORDING_SECONDS,
    VoiceAnswerRequest,
    VoiceError,
    VoiceExchange,
    VoiceSpeech,
    VoiceTurn,
    VoiceTurnRequest,
    confirms_reference,
    embedded_reference,
    has_spoken_question,
    needs_object_for_answer,
    needs_reference_digits,
    needs_thinking_prompt,
    question_pcm,
    question_with_history,
    reference_candidates,
    reference_confirmation,
    same_reference_number,
    skips_reference,
    small_talk_prompt,
    spoken_reference,
    unknown_fault_detail,
    voice_intent,
    voice_speech,
)
from app.services.voice_safety import answer_requires_operator, requires_specialist, safety_route

router = APIRouter(prefix="/internal/telephony", tags=["internal: telephony"])
log = logging.getLogger(__name__)

_WARMUP_INTERVAL_SECONDS = 60.0
_last_warmup_at: float = 0.0
_warmup_tasks: set[asyncio.Task[None]] = set()


def _maybe_warmup_local_llm(settings: Settings) -> asyncio.Task[None] | None:
    """Фоновый прогрев локальной LLM на начале звонка (не блокирует ход диалога)."""
    global _last_warmup_at
    model = settings.aiai_model.strip()
    if not model:
        return None
    try:
        base_url, headers = aiai_connection(settings)
        host = httpx.URL(base_url).host
    except (AiaiError, httpx.InvalidURL):
        return None
    if not host or not _is_local_host(host):
        return None
    now = perf_counter()
    if _last_warmup_at and now - _last_warmup_at < _WARMUP_INTERVAL_SECONDS:
        return None
    _last_warmup_at = now

    async def _ping() -> None:
        try:
            async with httpx.AsyncClient(timeout=45.0) as client:
                await client.post(
                    f"{base_url}/chat/completions",
                    headers=headers,
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": "ок"}],
                        "max_tokens": 1,
                        "temperature": 0,
                    },
                )
        except Exception as error:
            log.debug("local llm warmup skipped: %s", type(error).__name__)

    task = asyncio.create_task(_ping())
    _warmup_tasks.add(task)
    task.add_done_callback(_warmup_tasks.discard)
    return task


async def _cloud_http(request: Request) -> AsyncIterator[httpx.AsyncClient]:
    client = getattr(request.app.state, "voice_http", None)
    if client is not None:
        yield client
    else:
        async with httpx.AsyncClient(timeout=15) as client:
            yield client


CloudHTTP = Annotated[httpx.AsyncClient, Depends(_cloud_http)]


async def _savtassist(
    settings: Annotated[Settings, Depends(get_settings)],
    http: CloudHTTP,
    supplied_secret: Annotated[str | None, Header(alias="X-Telephony-Secret")] = None,
) -> SavtAssist:
    secret = settings.savtassist_api_secret.get_secret_value().strip()
    if not secret:
        raise HTTPException(503, "Интеграция с SavtAssist не настроена")
    if not secret.isascii():
        raise HTTPException(503, "Некорректный секрет SavtAssist")
    if not supplied_secret or not hmac.compare_digest(supplied_secret.encode(), secret.encode()):
        raise HTTPException(403, "Доступ запрещён")
    try:
        return SavtAssist(http, settings.savtassist_base_url, secret)
    except (ValueError, httpx.InvalidURL):
        raise HTTPException(503, "Некорректный адрес SavtAssist") from None


@router.post("/calls/{linkedid}/resolve-object")
async def resolve_call_object(
    linkedid: Annotated[str, Path(min_length=1, max_length=64)],
    request: ObjectLookupRequest,
    client: Annotated[SavtAssist, Depends(_savtassist)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> CallObjectLookup:
    """Найти объект и сохранить результат до завершения звонка."""
    return await _resolve_for_call(linkedid, request, client, session)


def _same_reference_number(left: str, right: str | None) -> bool:
    return same_reference_number(left, right)


async def _resolve_reference(
    request: ObjectLookupRequest, client: SavtAssist, *, spoken: bool = False,
) -> CallObjectLookup:
    result = await client.resolve_object(request)
    if not spoken or result.status != "not_found":
        return result
    if request.kind is not None:
        result = await client.resolve_object(ObjectLookupRequest(number=request.number, kind=None))
        if result.status != "not_found":
            return result
    for candidate in reference_candidates(request.number)[1:]:
        result = await client.resolve_object(
            ObjectLookupRequest(number=candidate, kind=request.kind),
        )
        if result.status != "not_found":
            return result
        if request.kind is not None:
            result = await client.resolve_object(ObjectLookupRequest(number=candidate, kind=None))
            if result.status != "not_found":
                return result
    return result


async def _resolve_for_call(
    linkedid: str, request: ObjectLookupRequest, client: SavtAssist, session: AsyncSession,
    *, spoken: bool = False,
) -> CallObjectLookup:
    async with session.begin():
        row = (
            await session.execute(
                select(Call.id, Call.ended_at).where(Call.linkedid == linkedid)
            )
        ).one_or_none()
        if row is None:
            raise HTTPException(404, "Звонок не найден")
        call_id, ended_at = row
        if ended_at is not None:
            raise HTTPException(409, "Звонок уже завершён")

    try:
        result = await _resolve_reference(request, client, spoken=spoken)
    except SavtAssistError as error:
        raise HTTPException(502, str(error)) from None

    async with session.begin():
        saved = await session.scalar(
            update(Call)
            .where(Call.id == call_id, Call.ended_at.is_(None))
            .values(object_lookup=result.model_dump())
            .returning(Call.id)
        )
        if saved is None:
            raise HTTPException(409, "Звонок завершился во время поиска")
    log.info("voice object lookup status=%s", result.status)
    return result


@router.post("/answer-question")
async def answer_question(
    request: QuestionRequest,
    client: Annotated[SavtAssist, Depends(_savtassist)],
) -> QuestionAnswer:
    """Получить короткий ответ на общий вопрос для озвучки."""
    if safety_route(request.question):
        return QuestionAnswer(status="needs_operator")
    local_answer = phone_channel_answer(request.question)
    if local_answer is not None:
        return QuestionAnswer(status="answered", answer=local_answer)
    try:
        result = await client.answer_question(request)
    except SavtAssistError as error:
        raise HTTPException(502, str(error)) from None
    if result.answer is not None and (
        answer_requires_operator(result.answer, question=request.question)
        or not is_relevant_answer(request.question, result.answer)
    ):
        return QuestionAnswer(status="needs_operator")
    return result


async def _read_body(request: Request, limit: int) -> bytearray:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413, "Запись вопроса слишком велика")
        body.extend(chunk)
    return body


def _voice_pcm(audio: bytes | bytearray, *, dialogue: bool = False) -> bytes:
    limit = MAX_VOICE_WAV_BYTES if dialogue else MAX_QUESTION_BYTES
    if len(audio) > limit:
        raise HTTPException(413, "Запись вопроса слишком велика")
    try:
        if dialogue:
            return question_pcm(audio, max_frames=VOICE_RECORDING_SECONDS * 8000)
        return question_pcm(audio)
    except (ValueError, wave.Error, EOFError, struct.error):
        raise HTTPException(422, "Неверный формат записи вопроса") from None


def _speech(settings: Settings, http: httpx.AsyncClient) -> VoiceSpeech:
    try:
        return voice_speech(settings, http)
    except (AiaiError, VoiceError, VibecodeError) as error:
        raise HTTPException(503, str(error)) from None


async def _reference_turn(
    text: str, dialogue: VoiceTurnRequest, client: SavtAssist, speech: VoiceSpeech,
    session: AsyncSession,
) -> tuple[VoiceTurn, bytes] | None:
    if dialogue.reference is not None and confirms_reference(text):
        try:
            if dialogue.linkedid:
                lookup = await _resolve_for_call(
                    dialogue.linkedid, dialogue.reference, client, session, spoken=True,
                )
            else:
                lookup = await _resolve_reference(dialogue.reference, client, spoken=True)
        except (SavtAssistError, HTTPException, SQLAlchemyError) as error:
            log.warning("voice reference lookup failed type=%s", type(error).__name__)
            lookup = None
        if dialogue.pending_question and dialogue.prepare_question:
            return _prepare_question(dialogue.pending_question, dialogue), b""
        status = (
            "reference_found" if lookup and lookup.status == "found" else "reference_unavailable"
        )
        return VoiceTurn(status=status), b""

    if dialogue.stage in ("reference", "confirm_reference") and skips_reference(text):
        return VoiceTurn(status="ask_question"), b""
    reference = spoken_reference(text)
    pending = dialogue.pending_question if dialogue.stage == "reference" else None
    if reference is None and dialogue.prepare_question:
        reference = embedded_reference(text)
        if reference is not None:
            pending = QuestionRequest(question=text).question
    if reference is not None:
        if dialogue.stage == "question" and dialogue.linkedid:
            existing = await _confirmed_lookup(session, dialogue.linkedid)
            if existing is not None and (
                _same_reference_number(reference.number, existing.number)
                or (
                    existing.match is not None
                    and (
                        _same_reference_number(reference.number, existing.match.cabinet_number)
                        or _same_reference_number(reference.number, existing.match.project_number)
                    )
                )
            ):
                if pending is None:
                    return VoiceTurn(status="reference_found"), b""
                return None
        return (
            VoiceTurn(status="confirm_reference", reference=reference, question=pending),
            await speech.synthesize(reference_confirmation(reference)),
        )
    if (
        dialogue.stage in ("reference", "question")
        and needs_reference_digits(text)
        and not is_fault_report(text)
    ):
        return VoiceTurn(status="ask_reference_digits"), b""
    return None


@asynccontextmanager
async def _voice_deadline(linkedid: str | None = None) -> AsyncIterator[None]:
    try:
        async with asyncio.timeout(15):
            yield
    except (AiaiError, VoiceError, VibecodeError, SavtAssistError, SileroError) as error:
        log.warning("voice dependency failed linkedid=%r: %s", linkedid, error)
        raise HTTPException(502, str(error)) from None
    except ValidationError:
        raise HTTPException(502, "Некорректный результат распознавания") from None
    except TimeoutError:
        log.warning("voice timeout linkedid=%r", linkedid)
        raise HTTPException(504, "Истекло время ожидания ответа бота") from None


async def _spoken_answer(
    question: str, history: list[VoiceExchange], client: SavtAssist, speech: VoiceSpeech,
    lookup: CallObjectLookup | None = None,
) -> tuple[VoiceTurn, bytes]:
    started = perf_counter()
    answer = phone_channel_answer(question)
    if answer is None:
        reference = None
        confirmed_object = None
        if lookup is not None and lookup.match is not None:
            match = lookup.match
            if match.kind == "cabinet":
                object_id, number = match.cabinet_id, match.cabinet_number
            else:
                object_id, number = match.project_id, match.project_number
            mentioned = embedded_reference(question)
            if mentioned is None or (
                _same_reference_number(mentioned.number, lookup.number)
                or _same_reference_number(mentioned.number, number)
            ):
                reference = ObjectLookupRequest(number=number or lookup.number, kind=match.kind)
                if object_id is not None:
                    confirmed_object = ConfirmedObject(kind=match.kind, id=object_id)
        query = question_with_history(question, history, reference)
        result = await client.answer_question(ScopedQuestionRequest(
            question=query, confirmed_object=confirmed_object,
        ))
        answer = result.answer
    looked_up = perf_counter()
    if answer is None:
        log.info("voice turn no_answer knowledge_ms=%d", (looked_up - started) * 1000)
        if lookup is None and needs_object_for_answer(question):
            return VoiceTurn(status="suggest_reference", question=question[:2000]), b""
        return VoiceTurn(status="no_answer"), b""
    if answer_requires_operator(answer, question=question):
        log.info("voice turn urgent_operator reason=knowledge_answer")
        return VoiceTurn(status="urgent_operator"), b""
    if not is_relevant_answer(question, answer):
        log.info("voice turn no_answer reason=knowledge_mismatch")
        if lookup is None and needs_object_for_answer(question):
            return VoiceTurn(status="suggest_reference", question=question[:2000]), b""
        return VoiceTurn(status="no_answer"), b""

    audio = await speech.synthesize(answer)
    log.info(
        "voice turn answered knowledge_ms=%d tts_ms=%d",
        (looked_up - started) * 1000,
        (perf_counter() - looked_up) * 1000,
    )
    return VoiceTurn(
        status="answered", exchange=VoiceExchange(question=question[:500], answer=answer),
    ), audio


def _ready_question(text: str) -> VoiceTurn:
    question = QuestionRequest(question=text).question
    return VoiceTurn(
        status="question_ready", question=question, thinking=needs_thinking_prompt(question),
    )


def _prepare_question(text: str, dialogue: VoiceTurnRequest) -> VoiceTurn:
    question = QuestionRequest(question=text).question
    if dialogue.clarify_fault and is_fault_report(question):
        if not has_fault_location(question):
            return VoiceTurn(status="ask_fault_location", question=question)
        if not has_fault_symptom(question):
            return VoiceTurn(status="ask_fault_symptom", question=question)
    return _ready_question(question)


def _clarify_fault(text: str, pending: str, *, asking_location: bool) -> VoiceTurn:
    if unknown_fault_detail(text):
        if not asking_location:
            return VoiceTurn(status="no_answer")
        question = pending
    else:
        detail = f"\nУточнение клиента: {text.strip()[:1000]}"
        question = pending[:2000 - len(detail)].rstrip() + detail
    if asking_location and not has_fault_symptom(question):
        return VoiceTurn(status="ask_fault_symptom", question=question)
    return _ready_question(question)


async def _confirmed_lookup(session: AsyncSession, linkedid: str) -> CallObjectLookup | None:
    try:
        async with session.begin():
            raw = await session.scalar(select(Call.object_lookup).where(
                Call.linkedid == linkedid, Call.ended_at.is_(None),
            ))
        if raw is not None:
            lookup = CallObjectLookup.model_validate(raw)
            if lookup.status == "found":
                return lookup
    except (SQLAlchemyError, ValidationError, OSError) as error:
        log.warning("voice context unavailable type=%s", type(error).__name__)
    return None


async def _record_bot_turn(
    session: AsyncSession | None, linkedid: str | None, payload: dict[str, str],
) -> None:
    add = getattr(session, "add", None)
    if session is None or not linkedid or add is None or inspect.iscoroutinefunction(add):
        return
    try:
        async with session.begin():
            add(CallEvent(event="SavtBotTurn", linkedid=linkedid, payload=payload))
    except (SQLAlchemyError, OSError) as error:
        log.warning("voice turn trace not saved type=%s", type(error).__name__)


async def _process_audio(
    pcm: bytes,
    client: SavtAssist,
    speech: VoiceSpeech,
    dialogue: VoiceTurnRequest | None = None,
    session: AsyncSession | None = None,
    *,
    local_prompts: bool = False,
) -> tuple[VoiceTurn, bytes]:
    async with _voice_deadline(dialogue.linkedid if dialogue else None):
        started = perf_counter()
        question = await speech.recognize(pcm)
        recognized = perf_counter()
        turn, audio = await _route_recognized(
            question, client, speech, dialogue, session,
            local_prompts=local_prompts, stt_ms=int((recognized - started) * 1000),
        )
        if dialogue is not None and dialogue.linkedid:
            trace = {
                "endpoint": "voice-turn",
                "stage": dialogue.stage,
                "heard": question[:500],
                "status": turn.status,
            }
            if turn.reference is not None:
                trace["reference"] = turn.reference.number
                if turn.reference.kind:
                    trace["reference_kind"] = turn.reference.kind
            if turn.exchange is not None:
                trace["answer"] = turn.exchange.answer[:600]
            await _record_bot_turn(session, dialogue.linkedid, trace)
        return turn, audio


async def _route_recognized(
    question: str,
    client: SavtAssist,
    speech: VoiceSpeech,
    dialogue: VoiceTurnRequest | None,
    session: AsyncSession | None,
    *,
    local_prompts: bool,
    stt_ms: int,
) -> tuple[VoiceTurn, bytes]:
    safety = safety_route(question)
    log.info("voice turn %s stt_ms=%d", safety or "recognized", stt_ms)
    if safety is not None:
        return VoiceTurn(status=safety), b""
    intent = voice_intent(question)
    if local_prompts and intent in ("question", "repeat"):
        prompt = small_talk_prompt(question)
        if prompt is not None:
            return VoiceTurn(status="small_talk", prompt=prompt), b""
    if dialogue is not None and session is not None:
        can_lookup = intent == "question" and dialogue.stage in ("reference", "question")
        can_confirm = dialogue.stage == "confirm_reference" and (
            intent == "question" or confirms_reference(question)
        )
        if can_lookup or can_confirm:
            reference_turn = await _reference_turn(question, dialogue, client, speech, session)
            if reference_turn is not None:
                return reference_turn
    if intent != "question":
        return VoiceTurn(status=intent), b""

    if requires_specialist(question):
        return VoiceTurn(status="operator"), b""
    if dialogue is not None and dialogue.pending_question and dialogue.stage in (
        "fault_location", "fault_symptom",
    ):
        return _clarify_fault(
            question, dialogue.pending_question,
            asking_location=dialogue.stage == "fault_location",
        ), b""
    history = dialogue.history if dialogue else []
    if not has_spoken_question(question, history) and not (
        dialogue and dialogue.clarify_fault and dialogue.prepare_question
        and is_fault_report(question)
    ):
        return VoiceTurn(status="repeat"), b""
    if dialogue is not None and dialogue.prepare_question:
        return _prepare_question(question, dialogue), b""
    lookup = None
    if dialogue is not None and dialogue.linkedid and session is not None:
        lookup = await _confirmed_lookup(session, dialogue.linkedid)
    return await _spoken_answer(question, history, client, speech, lookup)


def _with_audio(turn: VoiceTurn, audio: bytes) -> VoiceTurn:
    if audio:
        turn.audio = base64.b64encode(audio).decode("ascii")
    return turn


@router.post(
    "/answer-audio",
    response_class=Response,
    responses={
        200: {"content": {"audio/wav": {}}},
        204: {"description": "Нужно передать звонок сотруднику"},
    },
)
async def answer_audio(
    request: Request,
    client: Annotated[SavtAssist, Depends(_savtassist)],
    settings: Annotated[Settings, Depends(get_settings)],
    http: CloudHTTP,
) -> Response:
    """Распознать вопрос из WAV и вернуть озвученный ответ."""
    speech = _speech(settings, http)
    pcm = _voice_pcm(await _read_body(request, MAX_QUESTION_BYTES))
    turn, audio = await _process_audio(pcm, client, speech)
    if turn.status != "answered":
        return Response(status_code=204)
    return Response(audio, media_type="audio/wav")


@router.post("/voice-turn", response_model_exclude_none=True)
async def voice_turn(
    request: Request,
    client: Annotated[SavtAssist, Depends(_savtassist)],
    settings: Annotated[Settings, Depends(get_settings)],
    http: CloudHTTP,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> VoiceTurn:
    """Обработать одну реплику. Короткий контекст хранится только в процессе AGI."""
    _maybe_warmup_local_llm(settings)
    speech = _speech(settings, http)
    body = await _read_body(request, MAX_VOICE_TURN_BYTES)
    try:
        data = VoiceTurnRequest.model_validate_json(body)
        pcm = _voice_pcm(base64.b64decode(data.audio, validate=True), dialogue=True)
    except (ValidationError, binascii.Error, ValueError):
        raise HTTPException(422, "Некорректная реплика голосового бота") from None
    turn, audio = await _process_audio(
        pcm, client, speech, data, session,
        local_prompts=request.headers.get("X-SAVT-Local-Prompts") == "1",
    )
    return _with_audio(turn, audio)


@router.post("/voice-answer", response_model_exclude_none=True)
async def voice_answer(
    data: VoiceAnswerRequest,
    client: Annotated[SavtAssist, Depends(_savtassist)],
    settings: Annotated[Settings, Depends(get_settings)],
    http: CloudHTTP,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> VoiceTurn:
    """Получить озвученный ответ для уже распознанного вопроса."""
    async with _voice_deadline(data.linkedid):
        safety = safety_route(data.question)
        if safety is not None:
            await _record_bot_turn(session, data.linkedid, {
                "endpoint": "voice-answer", "question": data.question[:500], "status": safety,
            })
            return VoiceTurn(status=safety)
        if requires_specialist(data.question):
            await _record_bot_turn(session, data.linkedid, {
                "endpoint": "voice-answer", "question": data.question[:500], "status": "operator",
            })
            return VoiceTurn(status="operator")
        lookup = await _confirmed_lookup(session, data.linkedid) if data.linkedid else None
        turn, audio = await _spoken_answer(
            data.question, data.history, client, _speech(settings, http), lookup,
        )
        trace = {
            "endpoint": "voice-answer", "question": data.question[:500], "status": turn.status,
        }
        if turn.exchange is not None:
            trace["answer"] = turn.exchange.answer[:600]
        await _record_bot_turn(session, data.linkedid, trace)
        return _with_audio(turn, audio)
