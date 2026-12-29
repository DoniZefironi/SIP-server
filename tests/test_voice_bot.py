import base64
import io
import json
import runpy
import wave
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs

import httpx
import pytest

from app.config import Settings, get_settings
from app.db.session import get_session
from app.main import app
from app.services.voice_answers import is_relevant_answer
from app.services.voice_bot import (
    confirms_reference,
    embedded_reference,
    needs_reference_digits,
    reference_candidates,
    spoken_reference,
    voice_intent,
)
from app.services.voice_safety import answer_requires_operator, requires_specialist, safety_route

_PATH = "/internal/telephony/answer-audio"
_HEADERS = {"X-Telephony-Secret": "test-secret", "Content-Type": "audio/wav"}
_PCM = b"\x01\x00" * 8000
_QUESTION = "Где инструкция?"
_ANSWER = "Инструкция есть в Savt Assist."


def _wav(pcm: bytes, *, rate: int = 8000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("text", "number", "kind"),
    [
        ("Объект 25 125.", "25_125", "project"),
        ("26.001.", "26_001", None),
        ("Номер шкафа 25 125 2", "25_125_2", "cabinet"),
        ("двадцать пять сто двадцать пять два", "25_125_2", None),
        ("Шкаф № 025 дефис 01 дробь 2", "025-01/2", "cabinet"),
        ("Нет, объект 24_069", "24_069", "project"),
        ("Шкаф управления СОСВ 1103 2026 128", "1103_2026_128", "cabinet"),
        ("А теперь по шкафу 26 001", "26_001", "cabinet"),
        ("Хочу спросить по объекту 2026 128", "2026_128", "project"),
        ("Вот номер 26 001", "26_001", None),
        ("1103-2026.128", "1103-2026_128", None),
        ("две тысячи двадцать шесть точка сто двадцать восемь", "2026_128", None),
        ("Две тысячи двадцать шесть, ноль, ноль один.", "2026_001", None),
        ("Двадцать шесть, ноль ноль один.", "26_001", None),
        ("26 0 0 1", "26_001", None),
        (
            "одиннадцать ноль шесть две тысячи двадцать шесть ноль ноль один",
            "11_06_2026_001",
            None,
        ),
        (
            "одна тысяча сто три две тысячи двадцать шесть сто двадцать восемь",
            "1103_2026_128",
            None,
        ),
        ("Шкаф управления СОСВ", None, None),
        ("Где открыть документы по шкафу 25 125 2?", None, None),
        ("Нет номера", None, None),
    ],
)
def test_spoken_reference_preserves_groups_without_guessing_kind(text, number, kind):
    reference = spoken_reference(text)
    if number is None:
        assert reference is None
    else:
        assert reference is not None
        assert (reference.number, reference.kind) == (number, kind)


def test_embedded_number_and_conversational_handoffs():
    reference = embedded_reference("Не работает шкаф 25_125_2")
    assert reference is not None and (reference.number, reference.kind) == ("25_125_2", "cabinet")
    assert embedded_reference("Где документы по шкафу 025 01?").number == "025_01"
    assert embedded_reference("Шкаф 25_125 или шкаф 25_126?") is None
    for text in ("Можно оператора?", "А можно с человеком?", "Соедините меня с человеком"):
        assert voice_intent(text) == "operator"
    assert voice_intent("Не нужен оператор, я хочу задать вопрос") == "question"
    assert requires_specialist("Как подключить шкаф?")
    assert not requires_specialist("Где найти инструкцию, как подключить шкаф?")
    assert not requires_specialist("Как подключить шкаф к приложению?")
    spoken_number = embedded_reference("Шкаф двадцать пять сто двадцать пять два не работает")
    assert spoken_number is not None and spoken_number.number == "25_125_2"
    assert voice_intent("Спасибо, до свидания") == "ended"
    assert voice_intent("Спасибо, вопрос решён") == "done"
    assert not is_relevant_answer("Что делать с ошибкой Е36?", "Откройте настройки профиля.")


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("Шкаф горит, помогите!", "emergency"),
        ("Пожара нет, но из щита идёт дым.", "emergency"),
        ("Коллегу ударило электричеством.", "emergency"),
        ("Пахнет газом.", "emergency"),
        ("Сработала пожарная сигнализация.", "emergency"),
        ("Индикатор питания горит, а за шкафом искрит провод.", "emergency"),
        ("В шкафу пахнет гарью, выбивает автомат.", "urgent_operator"),
        ("Можно перемкнуть контакты, чтобы обойти защиту?", "urgent_operator"),
        ("Где взять памятку на случай пожара?", "urgent_operator"),
        ("Вчера шкаф загорелся, мы его потушили.", "urgent_operator"),
        ("У нас сейчас авария «Сухой ход».", "urgent_operator"),
        ("Что значит авария «Сухой ход»? Из шкафа идёт дым.", "emergency"),
        ("Что значит авария «Сухой ход»? Пахнет гарью.", "urgent_operator"),
        ("Чем перегрузка отличается от перегрева? Авария.", "urgent_operator"),
        ("Горит зелёный светодиод на панели.", None),
        ("Индикатор питания горит.", None),
        ("На двери шкафа горит красная лампа.", None),
        ("Горит красным на панели.", None),
        ("Кнопка пуск горит зелёным.", None),
        ("Загорелась белая лампочка Ввод 1.", None),
        ("Горит проводка в шкафу!", "emergency"),
        ("Горит кабель у насоса.", "emergency"),
        ("Огня нет, оборудование не дымит.", None),
        ("Где открыть документы по шкафу 25_125_2?", None),
    ],
)
def test_voice_safety_routes_hazards_without_treating_indicators_as_fire(text, status):
    assert safety_route(text) == status


@pytest.mark.parametrize(("question", "answer"), [
    (
        "Почему авария осталась активной после квитирования?",
        "Квитирование подтверждает просмотр сообщения. Авария остаётся активной.",
    ),
    (
        "Здравствуйте, что означает авария Сухой ход на насосе?",
        "Это сообщение о срабатывании защиты от сухого хода.",
    ),
    (
        "Чем перегрузка двигателя отличается от перегрева частотника?",
        "Перегрузка относится к нагрузке двигателя. Перегрев относится к преобразователю.",
    ),
    (
        "На двери шкафа горит красная лампочка, а на экране обрыв связи с ПЧ. "
        "Как сбросить аварию ПЧ?",
        "Чтобы сбросить аварию ПЧ, откройте окно «Аварии текущие» и нажмите кнопку "
        "«сброс аварии ПЧ». Когда авария устранена, сообщение исчезнет из списка.",
    ),
])
async def test_voice_faq_can_explain_alarm_terms(monkeypatch, question, answer):
    real_client = httpx.AsyncClient
    calls = []

    def provider(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "helper.savt.by":
            assert json.loads(request.content) == {"question": question}
            return httpx.Response(200, json={"status": "answered", "answer": answer})
        assert request.url.host == "tts.api.cloud.yandex.net"
        return httpx.Response(200, content=_PCM)

    monkeypatch.setattr(
        "app.api.call_objects.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(provider), **kwargs),
    )
    monkeypatch.setitem(
        app.dependency_overrides, get_settings,
        lambda: Settings(savtassist_api_secret="test-secret", speechkit_api_key="test-key"),
    )
    async with real_client(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as api:
        response = await api.post(
            "/internal/telephony/voice-answer",
            headers={"X-Telephony-Secret": "test-secret"}, json={"question": question},
        )
    assert response.status_code == 200
    assert response.json()["status"] == "answered"
    assert response.json()["exchange"]["answer"] == answer
    assert calls == ["helper.savt.by", "tts.api.cloud.yandex.net"]
    assert answer_requires_operator("Отключите защиту насоса.", question=question)


def test_profile_answer_must_match_the_requested_field_and_action():
    question = "Как поставить аватарку?"
    assert not is_relevant_answer(question, "В настройках профиля поменяйте имя.")
    assert not is_relevant_answer(question, "Фото можно прикрепить к документу.")
    assert not is_relevant_answer(question, "Аватарка отображается в профиле.")
    assert is_relevant_answer(question, "В настройках профиля загрузите фото профиля.")
    assert is_relevant_answer(question, "В приложении нельзя поменять аватарку.")


@pytest.mark.parametrize("phrase", [
    "Голосовое сообщение",
    "голосовое",
    "Оставить голосовое сообщение",
    "Хочу оставить сообщение",
    "Я хочу записать голосовое сообщение",
    "Запиши голосовое",
    "Можно оставить голосовое?",
    "Давай голосовое сообщение",
    "Переключите на голосовое сообщение",
    "Переведите на автоответчик",
    "Автоответчик",
    "На автоответчик",
    "Голосовая почта",
    "Запись сообщения",
    "Отправить сообщение",
    "Надиктовать сообщение",
    "Оставить заявку",
    "Ответ не помог",
    "Не помогло",
    "Ответ не помог, хочу оставить голосовое сообщение",
])
def test_voicemail_request_variants_route_to_operator_exit(phrase):
    from app.services.voice_bot import voice_intent

    assert voice_intent(phrase) == "operator"
    assert is_relevant_answer(
        "Как поменять имя?", "В приложении Savt Assist обновите имя в настройках профиля."
    )
    assert is_relevant_answer(
        "Как поменять имя?", "Проверьте настройки профиля, чтобы исправить имя."
    )
    assert not is_relevant_answer("Где открыть инструкцию?", "В базе нет точного ответа.")
    assert not is_relevant_answer("Где открыть инструкцию?", "Не знаю, что ответить.")


@pytest.mark.parametrize(
    ("pcm", "provider_reply", "expected_status", "expected_hosts"),
    [
        (
            _PCM,
            {"status": "answered", "answer": _ANSWER},
            200,
            ["stt.api.cloud.yandex.net", "helper.savt.by", "tts.api.cloud.yandex.net"],
        ),
        (
            _PCM,
            {"status": "needs_operator", "answer": None},
            204,
            ["stt.api.cloud.yandex.net", "helper.savt.by"],
        ),
        (b"\x00" * len(_PCM), None, 204, []),
        (_PCM, None, 502, ["stt.api.cloud.yandex.net", "helper.savt.by"]),
        (
            _PCM,
            {"status": "answered", "answer": "Снимите крышку шкафа."},
            204,
            ["stt.api.cloud.yandex.net", "helper.savt.by"],
        ),
    ],
)
async def test_answer_audio(monkeypatch, pcm, provider_reply, expected_status, expected_hosts):
    real_client = httpx.AsyncClient
    visited_hosts = []

    def provider(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        visited_hosts.append(host)
        if host == "stt.api.cloud.yandex.net":
            assert request.url.params["sampleRateHertz"] == "8000"
            assert request.content == _PCM
            assert request.headers["authorization"] == "Api-Key speechkit-test-key"
            assert "x-telephony-secret" not in request.headers
            return httpx.Response(200, json={"result": _QUESTION})
        if host == "helper.savt.by":
            assert request.url.path == "/internal/telephony/answer-question"
            assert request.headers["x-telephony-secret"] == "test-secret"
            assert "authorization" not in request.headers
            assert json.loads(request.content) == {"question": _QUESTION}
            if provider_reply is None:
                return httpx.Response(503)
            return httpx.Response(200, json=provider_reply)
        assert host == "tts.api.cloud.yandex.net"
        assert request.headers["authorization"] == "Api-Key speechkit-test-key"
        assert parse_qs(request.content.decode())["text"] == [_ANSWER]
        return httpx.Response(200, content=_PCM)

    def mock_client(**kwargs):
        return real_client(transport=httpx.MockTransport(provider), **kwargs)

    monkeypatch.setattr("app.api.call_objects.httpx.AsyncClient", mock_client)
    monkeypatch.setitem(
        app.dependency_overrides,
        get_settings,
        lambda: Settings(
            savtassist_api_secret="test-secret", speechkit_api_key="speechkit-test-key"
        ),
    )

    async with real_client(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        assert (await api.post(_PATH, content=_wav(pcm))).status_code == 403
        wrong_rate = await api.post(_PATH, headers=_HEADERS, content=_wav(pcm, rate=16000))
        assert wrong_rate.status_code == 422
        oversized = await api.post(_PATH, headers=_HEADERS, content=bytes(256_001))
        assert oversized.status_code == 413
        assert not visited_hosts

        response = await api.post(_PATH, headers=_HEADERS, content=_wav(pcm))

    assert response.status_code == expected_status
    assert visited_hosts == expected_hosts
    if expected_status == 200:
        assert response.headers["content-type"] == "audio/wav"
        assert response.content == _wav(_PCM)
    if expected_status == 204:
        assert response.content == b""


async def test_voice_dialogue_carries_context_and_handles_spoken_choices(monkeypatch) -> None:
    real_client = httpx.AsyncClient
    recognized = iter((
        _QUESTION,
        "А где именно её открыть?",
        "Нет, соедините меня со специалистом, пожалуйста.",
        "Алло.",
        "Спасибо, вопрос решён.",
        "Где инструкция?",
        "Когда ближайшее обновление?",
    ))
    provider_questions = []

    def provider(request: httpx.Request) -> httpx.Response:
        if request.url.host == "stt.api.cloud.yandex.net":
            return httpx.Response(200, json={"result": next(recognized)})
        if request.url.host == "helper.savt.by":
            provider_questions.append(json.loads(request.content)["question"])
            return httpx.Response(200, json={"status": "answered", "answer": _ANSWER})
        assert request.url.host == "tts.api.cloud.yandex.net"
        return httpx.Response(200, content=_PCM)

    monkeypatch.setattr(
        "app.api.call_objects.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(provider), **kwargs),
    )
    monkeypatch.setitem(
        app.dependency_overrides,
        get_settings,
        lambda: Settings(savtassist_api_secret="test-secret", speechkit_api_key="test-key"),
    )
    path = "/internal/telephony/voice-turn"
    audio = base64.b64encode(_wav(_PCM)).decode()
    async with real_client(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        first = (await api.post(path, headers=_HEADERS, json={"audio": audio})).json()
        assert first["status"] == "answered"
        assert first["exchange"] == {"question": _QUESTION, "answer": _ANSWER}
        assert base64.b64decode(first["audio"]) == _wav(_PCM)

        history = [first["exchange"]]
        payload = {"audio": audio, "history": history}
        long_audio = base64.b64encode(_wav(_PCM * 18)).decode()
        followup = (await api.post(
            path, headers=_HEADERS, json={**payload, "audio": long_audio}
        )).json()
        assert followup["status"] == "answered"
        assert followup["exchange"]["question"] == "А где именно её открыть?"
        for status in ("operator", "repeat", "done"):
            result = await api.post(path, headers=_HEADERS, json=payload)
            assert result.json() == {"status": status}

        separate = (await api.post(path, headers=_HEADERS, json={"audio": audio})).json()
        assert separate["status"] == "answered"
        independent = (await api.post(path, headers=_HEADERS, json=payload)).json()
        assert independent["exchange"]["question"] == "Когда ближайшее обновление?"
    assert provider_questions[0] == provider_questions[2] == _QUESTION
    assert provider_questions[3] == "Когда ближайшее обновление?"
    assert len(provider_questions) == 4
    assert provider_questions[1].startswith("Текущий вопрос: А где именно её открыть?")
    assert _QUESTION in provider_questions[1] and _ANSWER in provider_questions[1]


@pytest.mark.parametrize("stage", ["reference", "confirm_reference", "question"])
async def test_safety_prioritizes_emergency_over_lookup_and_faq(monkeypatch, stage):
    real_client = httpx.AsyncClient
    transcript = "Шкаф горит, помогите."

    def provider(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "stt.api.cloud.yandex.net"
        return httpx.Response(200, json={"result": transcript})

    monkeypatch.setattr(
        "app.api.call_objects.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(provider), **kwargs),
    )
    monkeypatch.setitem(
        app.dependency_overrides,
        get_settings,
        lambda: Settings(savtassist_api_secret="test-secret", speechkit_api_key="test-key"),
    )
    payload = {"audio": base64.b64encode(_wav(_PCM)).decode(), "stage": stage}
    if stage == "confirm_reference":
        payload["reference"] = {"number": "25_125", "kind": "project"}
    async with real_client(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        result = await api.post("/internal/telephony/voice-turn", headers=_HEADERS, json=payload)
        assert result.status_code == 200
        assert result.json() == {"status": "emergency"}

        transcript = "Пахнет гарью из щита."
        result = await api.post("/internal/telephony/voice-turn", headers=_HEADERS, json=payload)
        assert result.json() == {"status": "urgent_operator"}


@pytest.mark.parametrize("answer", [
    None,
    "В настройках профиля можно поменять имя.",
    "Прикрепите фотографию к документу в приложении.",
    "К сожалению, у меня нет информации об аватарке.",
])
async def test_voice_bot_uses_no_answer_prompt_for_unanswered_avatar_question(monkeypatch, answer):
    real_client = httpx.AsyncClient
    visited = []

    def provider(request: httpx.Request) -> httpx.Response:
        visited.append(request.url.host)
        if request.url.host == "stt.api.cloud.yandex.net":
            return httpx.Response(200, json={"result": "Как поменять аватарку?"})
        assert request.url.host == "helper.savt.by"
        return httpx.Response(200, json={
            "status": "answered" if answer else "needs_operator", "answer": answer,
        })

    monkeypatch.setattr(
        "app.api.call_objects.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(provider), **kwargs),
    )
    monkeypatch.setitem(
        app.dependency_overrides,
        get_settings,
        lambda: Settings(savtassist_api_secret="test-secret", speechkit_api_key="test-key"),
    )
    payload = {"audio": base64.b64encode(_wav(_PCM)).decode(), "stage": "question"}
    async with real_client(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        response = await api.post("/internal/telephony/voice-turn", headers=_HEADERS, json=payload)
    assert response.status_code == 200
    assert response.json() == {"status": "no_answer"}
    assert visited == ["stt.api.cloud.yandex.net", "helper.savt.by"]


async def test_voice_turn_handles_fillers_and_chat_in_phone_context(monkeypatch):
    real_client = httpx.AsyncClient
    recognized = iter((
        "Так, так, так.", "Тактактак", "Как сообщить о неполадке?", "Что такое чат?",
        "В каком чате?", "Где открыть чат в Savt Assist?",
    ))
    searched = []
    spoken = []
    chat_instructions = "Чтобы описать неполадку в чате, укажите номер шкафа и симптомы."
    requested_instructions = "Чтобы открыть чат, нажмите на иконку переписки."

    def provider(request: httpx.Request) -> httpx.Response:
        if request.url.host == "stt.api.cloud.yandex.net":
            return httpx.Response(200, json={"result": next(recognized)})
        if request.url.host == "helper.savt.by":
            question = json.loads(request.content)["question"]
            searched.append(question)
            answer = requested_instructions if "открыть чат" in question else chat_instructions
            return httpx.Response(200, json={"status": "answered", "answer": answer})
        assert request.url.host == "tts.api.cloud.yandex.net"
        spoken.extend(parse_qs(request.content.decode())["text"])
        return httpx.Response(200, content=_PCM)

    monkeypatch.setattr(
        "app.api.call_objects.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(provider), **kwargs),
    )
    monkeypatch.setitem(
        app.dependency_overrides,
        get_settings,
        lambda: Settings(savtassist_api_secret="test-secret", speechkit_api_key="test-key"),
    )
    payload = {
        "audio": base64.b64encode(_wav(_PCM)).decode(),
        "history": [{"question": "Нужна помощь", "answer": chat_instructions}],
    }
    async with real_client(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        path = "/internal/telephony/voice-turn"
        results = [
            (await api.post(path, headers=_HEADERS, json=payload)).json()
            for _ in range(6)
        ]
    assert [turn["status"] for turn in results] == [
        "repeat", "repeat", "no_answer", "answered", "answered", "answered",
    ]
    assert searched == ["Как сообщить о неполадке?", "Где открыть чат в Savt Assist?"]
    assert spoken[0] == spoken[1]
    assert "разговариваем по телефону" in spoken[0]
    assert spoken[2:] == [requested_instructions]


async def test_voice_bot_prepares_only_meaningful_questions_before_looking_up_answers(
    monkeypatch,
):
    real_client = httpx.AsyncClient
    short_turns = (
        ("Алло", {"status": "small_talk", "prompt": "hearing"}),
        ("Привет", {"status": "small_talk", "prompt": "hello"}),
        ("Алло, привет, ну так", {"status": "small_talk", "prompt": "hello"}),
        ("Добрый день, как у вас дела?", {"status": "small_talk", "prompt": "how_are_you"}),
        ("Вы меня слышите?", {"status": "small_talk", "prompt": "hearing"}),
        ("Спасибо большое", {"status": "small_talk", "prompt": "thanks"}),
        ("Спасибо, до свидания", {"status": "ended"}),
        ("Привет, оператор", {"status": "operator"}),
        ("Привет, шкаф горит", {"status": "emergency"}),
        ("Попа", {"status": "repeat"}),
    )
    technical_turns = (
        ("Где инструкция", True), ("Шкаф не включается", True), ("Меня зовут Иван", False),
        ("Привет, как посмотреть журнал аварий?", True),
    )
    phrases = [text for text, _ in short_turns + technical_turns]
    spoken = iter([*phrases, "Привет"])
    outbound = []

    def provider(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        outbound.append(host)
        if host == "stt.api.cloud.yandex.net":
            return httpx.Response(200, json={"result": next(spoken)})
        if host == "helper.savt.by":
            assert json.loads(request.content) == {"question": "Где инструкция"}
            return httpx.Response(200, json={"status": "answered", "answer": _ANSWER})
        assert host == "tts.api.cloud.yandex.net"
        return httpx.Response(200, content=_PCM)

    monkeypatch.setattr(
        "app.api.call_objects.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(provider), **kwargs),
    )
    monkeypatch.setitem(
        app.dependency_overrides,
        get_settings,
        lambda: Settings(savtassist_api_secret="test-secret", speechkit_api_key="test-key"),
    )
    payload = {"audio": base64.b64encode(_wav(_PCM)).decode(), "prepare_question": True}
    path = "/internal/telephony/voice-turn"
    headers = {**_HEADERS, "X-SAVT-Local-Prompts": "1"}
    async with real_client(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        for _, expected in short_turns:
            turn = await api.post(path, headers=headers, json=payload)
            assert turn.json() == expected

        for question, thinking in technical_turns:
            turn = await api.post(path, headers=headers, json=payload)
            assert turn.json() == {
                "status": "question_ready", "question": question, "thinking": thinking,
            }
        old_agi = await api.post(path, headers=_HEADERS, json=payload)
        assert old_agi.json() == {"status": "repeat"}
        assert outbound == ["stt.api.cloud.yandex.net"] * (len(phrases) + 1)

        answer = await api.post(
            "/internal/telephony/voice-answer",
            headers={"X-Telephony-Secret": "test-secret"},
            json={"question": "Где инструкция"},
        )
        assert answer.status_code == 200, answer.text
        assert answer.json()["exchange"] == {"question": "Где инструкция", "answer": _ANSWER}
        assert base64.b64decode(answer.json()["audio"]) == _wav(_PCM)
    assert outbound[-2:] == ["helper.savt.by", "tts.api.cloud.yandex.net"]


async def test_fault_clarification_collects_missing_details_before_search(monkeypatch):
    real_client = httpx.AsyncClient
    original = "У меня ошибка"
    location = "На панели шкафа"
    symptom = "Е36"
    complete = "В СКАДА ошибка Е36"
    spoken = iter((
        original, location, symptom, complete, "На панели шкафа ошибка",
        "Где посмотреть журнал ошибок?", "Ошибка Е36", "Не знаю", "Шкаф дымится",
    ))
    searches = []

    def provider(request: httpx.Request) -> httpx.Response:
        if request.url.host == "stt.api.cloud.yandex.net":
            return httpx.Response(200, json={"result": next(spoken)})
        if request.url.host == "helper.savt.by":
            searches.append(json.loads(request.content)["question"])
            return httpx.Response(200, json={"status": "answered", "answer": _ANSWER})
        assert request.url.host == "tts.api.cloud.yandex.net"
        return httpx.Response(200, content=_PCM)

    monkeypatch.setattr(
        "app.api.call_objects.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(provider), **kwargs),
    )
    monkeypatch.setitem(
        app.dependency_overrides,
        get_settings,
        lambda: Settings(savtassist_api_secret="test-secret", speechkit_api_key="test-key"),
    )
    payload = {
        "audio": base64.b64encode(_wav(_PCM)).decode(),
        "prepare_question": True, "clarify_fault": True,
    }
    async with real_client(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
        async def turn(**context):
            result = await api.post(
                "/internal/telephony/voice-turn", headers=_HEADERS, json={**payload, **context},
            )
            assert result.status_code == 200, result.text
            return result.json()

        where = await turn(stage="reference")
        assert where == {"status": "ask_fault_location", "question": original}
        what = await turn(stage="fault_location", pending_question=where["question"])
        assert what["status"] == "ask_fault_symptom"
        assert original in what["question"] and location in what["question"]
        ready = await turn(stage="fault_symptom", pending_question=what["question"])
        assert ready["status"] == "question_ready"
        assert "Е36" in ready["question"]
        assert not searches
        answer = await api.post(
            "/internal/telephony/voice-answer", headers={"X-Telephony-Secret": "test-secret"},
            json={"question": ready["question"]},
        )
        assert answer.status_code == 200, answer.text
        assert answer.json()["status"] == "answered"
        assert searches == [ready["question"]]
        assert all(part in searches[0] for part in (original, location, symptom))

        assert (await turn())["status"] == "question_ready"
        assert (await turn())["status"] == "ask_fault_symptom"
        assert (await turn())["status"] == "question_ready"
        with_code = await turn()
        assert with_code["status"] == "ask_fault_location"
        assert (await turn(stage="fault_location", pending_question=with_code["question"])) == {
            "status": "question_ready", "question": "Ошибка Е36", "thinking": False,
        }
        assert await turn(stage="fault_symptom", pending_question=what["question"]) == {
            "status": "emergency",
        }


@pytest.mark.parametrize("suffix", ["", "_afterhours"])
def test_agi_plays_short_replies_and_keeps_the_dialogue_context(monkeypatch, tmp_path, suffix):
    script = Path(__file__).resolve().parents[1] / "asterisk" / "savt-voice-bot.py"
    dialogue = runpy.run_path(str(script))["dialogue"]
    runtime = dialogue.__globals__
    audio = base64.b64encode(_wav(_PCM)).decode()
    reference = {"number": "25_125", "kind": "project"}
    exchange = {"question": _QUESTION, "answer": _ANSWER}
    turns = (
        {
            "status": "confirm_reference", "audio": audio, "reference": reference,
            "question": _QUESTION,
        },
        {"status": "small_talk", "prompt": "hearing"},
        {"status": "reference_found"},
        {"status": "ask_fault_location", "question": "Возникла ошибка"},
        {"status": "ask_fault_symptom", "question": "Возникла ошибка на панели"},
        {"status": "answered", "audio": audio, "exchange": exchange},
        {"status": "small_talk", "prompt": "thanks"},
        {"status": "ended"},
    )
    connection = MagicMock()
    response = connection.getresponse.return_value.__enter__.return_value
    response.status = 200
    response.read.side_effect = [json.dumps(turn).encode() for turn in turns]
    played = []

    def play(path, digits):
        played.append(path.name)
        return 0

    monkeypatch.setitem(runtime, "HTTPConnection", lambda *args, **kwargs: connection)
    monkeypatch.setitem(runtime, "_play", play)
    monkeypatch.setitem(runtime, "listen", lambda *args: (None, b"question"))
    monkeypatch.setitem(runtime, "agi", lambda command: 0)
    monkeypatch.setitem(runtime, "TemporaryDirectory", lambda **kwargs: nullcontext(tmp_path))

    assert dialogue("test-secret", tmp_path, suffix, "123.1") == "ended"
    assert played == [
        f"bot_question{suffix}", "answer", "bot_hearing", "bot_reference_found",
        "bot_fault_location", "bot_fault_symptom", "answer",
        f"bot_feedback{suffix}", "bot_thanks", "bot_goodbye",
    ]
    requests = connection.request.call_args_list
    assert [call.args[1] for call in requests] == ["/internal/telephony/voice-turn"] * len(turns)
    assert all(call.kwargs["headers"]["X-SAVT-Local-Prompts"] == "1" for call in requests)
    _, during_confirmation, after_hearing, _, where, what, before_thanks, after_thanks = (
        json.loads(call.kwargs["body"]) for call in requests
    )
    for context in (during_confirmation, after_hearing):
        assert context["stage"] == "confirm_reference"
        assert context["reference"] == reference
        assert context["pending_question"] == _QUESTION
    assert where["stage"] == "fault_location" and where["pending_question"] == "Возникла ошибка"
    assert what["stage"] == "fault_symptom" and what["pending_question"] == (
        "Возникла ошибка на панели"
    )
    assert where["clarify_fault"] and what["clarify_fault"]
    assert before_thanks["history"] == after_thanks["history"] == [exchange]


@pytest.mark.parametrize("question", [
    "Где схема этого шкафа?",
    "Расскажи про безопасность",
    "Расскажи про автоматический режим АСУ",
])
async def test_confirmed_number_in_question_reaches_knowledge_search(monkeypatch, question):
    original = "Не работает шкаф 25_125_2"
    spoken = iter((original, "Да"))
    real_client = httpx.AsyncClient
    match = {
        "kind": "cabinet", "cabinet_id": 2, "cabinet_number": "25_125_2",
        "project_id": 1, "project_number": "25_125", "bitrix_deal_id": "555",
    }
    lookup = {"status": "found", "match": match}
    session = SimpleNamespace(
        begin=MagicMock(),
        scalar=AsyncMock(return_value={**lookup, "number": "25_125_2"}),
    )
    # The resolver verifies persistence in its own tests.
    resolver = AsyncMock(return_value=SimpleNamespace(status=lookup["status"]))
    searches = []

    def provider(request: httpx.Request) -> httpx.Response:
        if request.url.host == "stt.api.cloud.yandex.net":
            return httpx.Response(200, json={"result": next(spoken)})
        if request.url.host == "helper.savt.by":
            searches.append(json.loads(request.content))
            return httpx.Response(200, json={"status": "answered", "answer": _ANSWER})
        assert request.url.host == "tts.api.cloud.yandex.net"
        return httpx.Response(200, content=_PCM)

    monkeypatch.setattr("app.api.call_objects._resolve_for_call", resolver)
    monkeypatch.setattr(
        "app.api.call_objects.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(provider), **kwargs),
    )
    monkeypatch.setitem(app.dependency_overrides, get_session, lambda: session)
    monkeypatch.setitem(
        app.dependency_overrides,
        get_settings,
        lambda: Settings(savtassist_api_secret="test-secret", speechkit_api_key="test-key"),
    )
    path = "/internal/telephony/voice-turn"
    payload = {
        "audio": base64.b64encode(_wav(_PCM)).decode(), "prepare_question": True,
        "linkedid": "test-call",
    }
    async with real_client(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as api:
        turn = await api.post(path, headers=_HEADERS, json={**payload, "stage": "reference"})
        assert turn.status_code == 200, turn.text
        result = turn.json()
        assert result["status"] == "confirm_reference"
        assert result["reference"] == {"number": "25_125_2", "kind": "cabinet"}
        assert result["question"] == original
        confirm = await api.post(path, headers=_HEADERS, json={
            **payload, "stage": "confirm_reference", "reference": result["reference"],
            "pending_question": result["question"],
        })
        assert confirm.json() == {
            "status": "question_ready", "question": original, "thinking": True,
        }
        resolver.assert_awaited_once()
        assert resolver.await_args.args[1].number == "25_125_2"
        answer = await api.post(
            "/internal/telephony/voice-answer",
            headers={"X-Telephony-Secret": "test-secret"},
            json={"question": question, "linkedid": "test-call"},
        )
        assert answer.status_code == 200, answer.text
        assert answer.json()["status"] == "answered"
    assert len(searches) == 1
    assert searches[0]["confirmed_object"] == {"kind": "cabinet", "id": 2}
    assert "Подтверждённый номер шкафа 25_125_2" in searches[0]["question"]
    assert question in searches[0]["question"]
    assert "555" not in searches[0]["question"]


async def test_second_turn_reference_resolves_across_kind_mismatch_and_dotted_number(monkeypatch):
    real_client = httpx.AsyncClient
    spoken = iter((
        "По шкафу 26.001 расскажи про автоматический режим АСУ",
        "Да",
        "По шкафу 26.001 какая защита?",
    ))
    match = {
        "kind": "project", "cabinet_id": None, "cabinet_number": None,
        "project_id": 184, "project_number": "26.001", "bitrix_deal_id": "4582",
    }
    stored_lookup = None

    class Transaction:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *args):
            return False

    async def execute(_stmt):
        return SimpleNamespace(one_or_none=lambda: (1, None))

    async def scalar(stmt):
        nonlocal stored_lookup
        if "UPDATE calls" in str(stmt):
            stored_lookup = stmt.compile().params["object_lookup"]
            return 1
        return stored_lookup

    session = SimpleNamespace(
        begin=lambda: Transaction(),
        execute=AsyncMock(side_effect=execute),
        scalar=AsyncMock(side_effect=scalar),
    )
    resolve_requests = []
    answer_requests = []

    def provider(request: httpx.Request) -> httpx.Response:
        if request.url.host == "stt.api.cloud.yandex.net":
            return httpx.Response(200, json={"result": next(spoken)})
        if request.url.path.endswith("/resolve-object"):
            body = json.loads(request.content)
            resolve_requests.append(body)
            if body.get("kind") == "cabinet":
                return httpx.Response(200, json={"status": "not_found", "match": None})
            return httpx.Response(200, json={"status": "found", "match": match})
        if request.url.path.endswith("/answer-question"):
            answer_requests.append(json.loads(request.content))
            return httpx.Response(200, json={"status": "answered", "answer": _ANSWER})
        assert request.url.host == "tts.api.cloud.yandex.net"
        return httpx.Response(200, content=_PCM)

    monkeypatch.setattr(
        "app.api.call_objects.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(provider), **kwargs),
    )
    monkeypatch.setitem(app.dependency_overrides, get_session, lambda: session)
    monkeypatch.setitem(
        app.dependency_overrides,
        get_settings,
        lambda: Settings(savtassist_api_secret="test-secret", speechkit_api_key="test-key"),
    )
    path = "/internal/telephony/voice-turn"
    payload = {
        "audio": base64.b64encode(_wav(_PCM)).decode(), "prepare_question": True,
        "linkedid": "call-2",
    }
    async with real_client(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as api:
        # Turn 2 (stage="question"): caller names a project using the word "шкаф".
        first = (
            await api.post(path, headers=_HEADERS, json={**payload, "stage": "question"})
        ).json()
        assert first["status"] == "confirm_reference"
        assert first["reference"] == {"number": "26_001", "kind": "cabinet"}

        confirmed = (await api.post(path, headers=_HEADERS, json={
            **payload, "stage": "confirm_reference",
            "reference": first["reference"], "pending_question": first["question"],
        })).json()
        assert confirmed["status"] == "question_ready"
        assert resolve_requests == [
            {"number": "26_001", "kind": "cabinet"},
            {"number": "26_001"},
        ]

        # Next question repeats the already-confirmed number — must not ask to confirm again.
        repeat_ref = (
            await api.post(path, headers=_HEADERS, json={**payload, "stage": "question"})
        ).json()
        assert repeat_ref["status"] == "question_ready"

        answered = (await api.post(
            "/internal/telephony/voice-answer",
            headers={"X-Telephony-Secret": "test-secret"},
            json={"question": repeat_ref["question"], "linkedid": "call-2"},
        )).json()
        assert answered["status"] == "answered"
    assert answer_requests[0]["confirmed_object"] == {"kind": "project", "id": 184}
    assert "Подтверждённый номер объекта 26.001" in answer_requests[0]["question"]


def test_nameplate_digit_prompt_and_number_candidates():
    assert needs_reference_digits("Шкаф управления СОСВ")
    assert needs_reference_digits("Здравствуйте, у меня шкаф управления СОСВ")
    assert needs_reference_digits("Шкаф управления САВТ 1103-032-У3")
    assert not needs_reference_digits("Шкаф управления СОСВ, почему не работает промывка?")
    assert not needs_reference_digits("Как подключить шкаф управления СОСВ?")
    assert not needs_reference_digits("Нет номера")

    assert embedded_reference(
        "По шкафу управления СОСВ 1103 2026 128 не работает регенерация"
    ).number == "1103_2026_128"
    assert reference_candidates("1103-2026_128") == ["1103-2026_128", "2026_128", "26_128"]
    assert reference_candidates("2026_128") == ["2026_128", "26_128"]
    assert reference_candidates("20_26_128") == ["20_26_128", "2026_128", "26_128"]
    assert reference_candidates("2026128") == ["2026128", "2026_128", "26_128"]
    assert reference_candidates("2026_001") == ["2026_001", "26_001"]
    assert reference_candidates("11_06_2026_001") == [
        "11_06_2026_001", "1106_2026_001", "2026_001", "26_001",
    ]
    assert "26_001" in reference_candidates("11_0_6_2026_0_0_1")
    assert "26_001" in reference_candidates("26_0_0_1")
    assert reference_candidates("26_01") == ["26_01", "26_001"]
    assert reference_candidates("2026_01") == ["2026_01", "26_01", "26_001"]

    for reply in (
        "Да", "Да, да.", "Да да да да", "Даааа!", "Ес", "Yes", "Ок", "Окей",
        "Ну да, именно он", "Да, конечно", "Так точно", "Да, всё правильно", "Ага, подходит",
    ):
        assert confirms_reference(reply)
    for reply in ("Нет", "Да нет", "Ну", "Всё", "Да, но не тот", "Не верно", "Да, шкаф 26 128"):
        assert not confirms_reference(reply)


async def test_cabinet_nameplate_asks_for_digits_and_resolves_short_project_number(monkeypatch):
    real_client = httpx.AsyncClient
    spoken = iter((
        "Шкаф управления СОСВ",
        "1103 2026 128",
        "Да",
        "По шкафу 2026 128 почему не запускается регенерация?",
    ))
    match = {
        "kind": "project", "cabinet_id": None, "cabinet_number": None,
        "project_id": 210, "project_number": "26_128", "bitrix_deal_id": "5001",
    }
    stored_lookup = None

    class Transaction:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *args):
            return False

    async def execute(_stmt):
        return SimpleNamespace(one_or_none=lambda: (1, None))

    async def scalar(stmt):
        nonlocal stored_lookup
        if "UPDATE calls" in str(stmt):
            stored_lookup = stmt.compile().params["object_lookup"]
            return 1
        return stored_lookup

    session = SimpleNamespace(
        begin=lambda: Transaction(),
        execute=AsyncMock(side_effect=execute),
        scalar=AsyncMock(side_effect=scalar),
    )
    resolve_requests = []

    def provider(request: httpx.Request) -> httpx.Response:
        if request.url.host == "stt.api.cloud.yandex.net":
            return httpx.Response(200, json={"result": next(spoken)})
        if request.url.path.endswith("/resolve-object"):
            body = json.loads(request.content)
            resolve_requests.append(body)
            if body["number"] == "26_128":
                return httpx.Response(200, json={"status": "found", "match": match})
            return httpx.Response(200, json={"status": "not_found", "match": None})
        assert request.url.host == "tts.api.cloud.yandex.net"
        return httpx.Response(200, content=_PCM)

    monkeypatch.setattr(
        "app.api.call_objects.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(provider), **kwargs),
    )
    monkeypatch.setitem(app.dependency_overrides, get_session, lambda: session)
    monkeypatch.setitem(
        app.dependency_overrides,
        get_settings,
        lambda: Settings(savtassist_api_secret="test-secret", speechkit_api_key="test-key"),
    )
    path = "/internal/telephony/voice-turn"
    payload = {
        "audio": base64.b64encode(_wav(_PCM)).decode(), "prepare_question": True,
        "linkedid": "call-nameplate",
    }
    async with real_client(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as api:
        first = (
            await api.post(path, headers=_HEADERS, json={**payload, "stage": "reference"})
        ).json()
        assert first["status"] == "ask_reference_digits"

        second = (
            await api.post(path, headers=_HEADERS, json={**payload, "stage": "reference"})
        ).json()
        assert second["status"] == "confirm_reference"
        assert second["reference"] == {"number": "1103_2026_128"}

        confirmed = (await api.post(path, headers=_HEADERS, json={
            **payload, "stage": "confirm_reference", "reference": second["reference"],
        })).json()
        assert confirmed["status"] == "reference_found"
        assert resolve_requests == [
            {"number": "1103_2026_128"},
            {"number": "2026_128"},
            {"number": "26_128"},
        ]

        followup = (
            await api.post(path, headers=_HEADERS, json={**payload, "stage": "question"})
        ).json()
        assert followup["status"] == "question_ready"


async def test_caller_can_name_or_switch_cabinet_after_general_questions(monkeypatch):
    real_client = httpx.AsyncClient
    spoken = iter((
        "А теперь вопрос по шкафу управления СОСВ",
        "Хочу спросить по шкафу 2026 128",
        "Ес",
        "Шкаф 26 128",
    ))
    match = {
        "kind": "project", "cabinet_id": None, "cabinet_number": None,
        "project_id": 210, "project_number": "26_128", "bitrix_deal_id": "5001",
    }
    stored_lookup = None

    class Transaction:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *args):
            return False

    async def execute(_stmt):
        return SimpleNamespace(one_or_none=lambda: (1, None))

    async def scalar(stmt):
        nonlocal stored_lookup
        if "UPDATE calls" in str(stmt):
            stored_lookup = stmt.compile().params["object_lookup"]
            return 1
        return stored_lookup

    session = SimpleNamespace(
        begin=lambda: Transaction(),
        execute=AsyncMock(side_effect=execute),
        scalar=AsyncMock(side_effect=scalar),
    )

    def provider(request: httpx.Request) -> httpx.Response:
        if request.url.host == "stt.api.cloud.yandex.net":
            return httpx.Response(200, json={"result": next(spoken)})
        if request.url.path.endswith("/resolve-object"):
            body = json.loads(request.content)
            if body["number"] == "26_128" and body.get("kind") is None:
                return httpx.Response(200, json={"status": "found", "match": match})
            return httpx.Response(200, json={"status": "not_found", "match": None})
        assert request.url.host == "tts.api.cloud.yandex.net"
        return httpx.Response(200, content=_PCM)

    monkeypatch.setattr(
        "app.api.call_objects.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(provider), **kwargs),
    )
    monkeypatch.setitem(app.dependency_overrides, get_session, lambda: session)
    monkeypatch.setitem(
        app.dependency_overrides,
        get_settings,
        lambda: Settings(savtassist_api_secret="test-secret", speechkit_api_key="test-key"),
    )
    path = "/internal/telephony/voice-turn"
    payload = {
        "audio": base64.b64encode(_wav(_PCM)).decode(), "prepare_question": True,
        "linkedid": "call-mid-switch",
        "history": [{"question": "Что такое Savt Assist?", "answer": "Это мобильное приложение."}],
    }
    async with real_client(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as api:
        ask_digits = (
            await api.post(path, headers=_HEADERS, json={**payload, "stage": "question"})
        ).json()
        assert ask_digits["status"] == "ask_reference_digits"

        confirm = (
            await api.post(path, headers=_HEADERS, json={**payload, "stage": "question"})
        ).json()
        assert confirm["status"] == "confirm_reference"
        assert confirm["reference"] == {"number": "2026_128", "kind": "cabinet"}
        assert "question" not in confirm

        confirmed = (await api.post(path, headers=_HEADERS, json={
            **payload, "stage": "confirm_reference", "reference": confirm["reference"],
        })).json()
        assert confirmed["status"] == "reference_found"

        repeated = (
            await api.post(path, headers=_HEADERS, json={**payload, "stage": "question"})
        ).json()
        assert repeated["status"] == "reference_found"


async def test_equipment_question_without_number_suggests_reference_and_answers_after_confirmation(
    monkeypatch,
):
    real_client = httpx.AsyncClient
    spoken = iter(("26 128", "Да"))
    match = {
        "kind": "project", "cabinet_id": None, "cabinet_number": None,
        "project_id": 210, "project_number": "26_128", "bitrix_deal_id": "5001",
    }
    stored_lookup = None

    class Transaction:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *args):
            return False

    async def execute(_stmt):
        return SimpleNamespace(one_or_none=lambda: (1, None))

    async def scalar(stmt):
        nonlocal stored_lookup
        if "UPDATE calls" in str(stmt):
            stored_lookup = stmt.compile().params["object_lookup"]
            return 1
        return stored_lookup

    session = SimpleNamespace(
        begin=lambda: Transaction(),
        execute=AsyncMock(side_effect=execute),
        scalar=AsyncMock(side_effect=scalar),
    )

    def provider(request: httpx.Request) -> httpx.Response:
        if request.url.host == "stt.api.cloud.yandex.net":
            return httpx.Response(200, json={"result": next(spoken)})
        if request.url.path.endswith("/resolve-object"):
            return httpx.Response(200, json={"status": "found", "match": match})
        if request.url.path.endswith("/answer-question"):
            body = json.loads(request.content)
            if body.get("confirmed_object") is None:
                return httpx.Response(200, json={"status": "needs_operator", "answer": None})
            return httpx.Response(
                200,
                json={
                    "status": "answered",
                    "answer": "Допустимая температура шкафа от 0 до +40 градусов, нужен подогрев.",
                },
            )
        assert request.url.host == "tts.api.cloud.yandex.net"
        return httpx.Response(200, content=_PCM)

    monkeypatch.setattr(
        "app.api.call_objects.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(provider), **kwargs),
    )
    monkeypatch.setitem(app.dependency_overrides, get_session, lambda: session)
    monkeypatch.setitem(
        app.dependency_overrides,
        get_settings,
        lambda: Settings(savtassist_api_secret="test-secret", speechkit_api_key="test-key"),
    )
    original_question = "У меня шкаф в помещении до минус 5 градусов, нужно подогревать?"
    audio = base64.b64encode(_wav(_PCM)).decode()
    async with real_client(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as api:
        suggested = (await api.post(
            "/internal/telephony/voice-answer",
            headers={"X-Telephony-Secret": "test-secret"},
            json={"question": original_question, "linkedid": "call-suggest"},
        )).json()
        assert suggested["status"] == "suggest_reference"
        assert suggested["question"] == original_question

        confirm = (await api.post(
            "/internal/telephony/voice-turn",
            headers=_HEADERS,
            json={
                "audio": audio, "stage": "reference", "prepare_question": True,
                "pending_question": suggested["question"], "linkedid": "call-suggest",
            },
        )).json()
        assert confirm["status"] == "confirm_reference"
        assert confirm["question"] == original_question

        ready = (await api.post(
            "/internal/telephony/voice-turn",
            headers=_HEADERS,
            json={
                "audio": audio, "stage": "confirm_reference", "prepare_question": True,
                "reference": confirm["reference"], "pending_question": confirm["question"],
                "linkedid": "call-suggest",
            },
        )).json()
        assert ready["status"] == "question_ready"
        assert ready["question"] == original_question

        answered = (await api.post(
            "/internal/telephony/voice-answer",
            headers={"X-Telephony-Secret": "test-secret"},
            json={"question": ready["question"], "linkedid": "call-suggest"},
        )).json()
        assert answered["status"] == "answered"
        assert "от 0 до +40" in answered["exchange"]["answer"]
