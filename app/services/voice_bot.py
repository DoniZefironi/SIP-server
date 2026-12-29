import argparse
import asyncio
import io
import re
import wave
from pathlib import Path
from typing import Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.config import CloudSpeechProvider, Settings, get_settings
from app.services.aiai import AiaiAudioError, AiaiError, AiaiSpeech, mono_wav
from app.services.local_synthesis import SileroError, SileroVoice
from app.services.savtassist import ObjectKind, ObjectLookupRequest, QuestionRequest
from app.services.vibecode import VibecodeError, VibecodeRecognizer

MAX_QUESTION_BYTES = 256_000
VOICE_RECORDING_SECONDS = 29
MAX_VOICE_WAV_BYTES = VOICE_RECORDING_SECONDS * 8000 * 2 + 44
MAX_VOICE_TURN_BYTES = 640_000
_MAX_QUESTION_FRAMES = 13 * 8000
_MAX_ANSWER_BYTES = 2_000_000
_PCM = {"format": "lpcm", "sampleRateHertz": "8000", "lang": "ru-RU"}
_STT_URL = "https://stt.api.cloud.yandex.net/speech/v1/stt:recognize"
_TTS_URL = "https://tts.api.cloud.yandex.net/speech/v1/tts:synthesize"
_INTRO = "Здравствуйте, я Ася. Назовите номер шкафа или задайте вопрос."
_TRANSFER = "Чтобы связаться с сотрудником, нажмите ноль или скажите «оператор»."
_VOICEMAIL = (
    "Чтобы оставить голосовое сообщение, нажмите ноль или скажите «голосовое сообщение»."
)
_FINISH = "Если всё ясно, нажмите один или скажите «вопрос решён»."
_SUGGEST_REF = "Чтобы проверить инструкцию вашего шкафа, назовите цифровой номер на его табличке."
_PROMPTS = {
    "bot_question": _INTRO,
    "bot_feedback": f"Можно задать ещё вопрос. {_TRANSFER} {_FINISH}",
    "bot_question_afterhours": (
        "Я голосовой помощник Ася, могу помочь вам прямо сейчас. "
        "Назовите номер шкафа или задайте вопрос."
    ),
    "bot_feedback_afterhours": (
        "Можно задать ещё вопрос. "
        "Если ответ не помог, вы можете оставить голосовое сообщение — "
        f"нажмите ноль или скажите «голосовое сообщение». {_FINISH}"
    ),
    "bot_ask_question": "Хорошо, задайте ваш вопрос.",
    "bot_ask_reference_digits": (
        "Назовите, пожалуйста, цифровой номер внизу справа на табличке шкафа."
    ),
    "bot_suggest_reference": f"{_SUGGEST_REF} {_TRANSFER}",
    "bot_suggest_reference_afterhours": f"{_SUGGEST_REF} {_VOICEMAIL}",
    "bot_reference_found": "Спасибо, нашла номер. Задайте ваш вопрос.",
    "bot_reference_unavailable": "Не удалось найти номер. Задайте вопрос, я попробую помочь.",
    "bot_fault_location": (
        "Где именно возникла ошибка? В СКАДА, на панели шкафа или на самом оборудовании?"
    ),
    "bot_fault_symptom": (
        "Что именно происходит? Назовите текст или код ошибки, если он есть, "
        "или опишите, что вы видите."
    ),
    "bot_retry": "Да, я слушаю. Чем могу помочь?",
    "bot_retry_long": "Сформулируйте вопрос короче, пожалуйста.",
    "bot_hello": "Здравствуйте, я слушаю.",
    "bot_hearing": "Да, слышу вас.",
    "bot_how_are_you": "Всё хорошо, я на связи. Чем могу помочь?",
    "bot_thanks": "Пожалуйста.",
    "bot_goodbye": "Всего доброго!",
    "bot_wait": "Хм, секундочку, посмотрю в инструкции.",
    "bot_leave_message": "Оставьте сообщение после звукового сигнала.",
    "bot_no_answer": f"Точного ответа у меня нет. Можете задать другой вопрос. {_TRANSFER}",
    "bot_no_answer_afterhours": (
        f"Точного ответа у меня нет. Можете задать другой вопрос. {_VOICEMAIL}"
    ),
    "bot_emergency": "Срочно звоните один, один, два. Отойдите в безопасное место.",
    "bot_urgent_operator": (
        "При дыме, огне или угрозе людям сразу звоните один, один, два."
    ),
}
_OPERATOR = re.compile(
    r"(?:(?:ответ|это)\s+не\s+помог\w*\s+|мне\s+не\s+помогло\s+|не\s+помогло\s+)?"
    r"(?:"
    r"(?:(?:мне )?(?:нужен|нужна) |позовите |дайте |можно(?: мне)? )?"
    r"(?:оператор[а]?|сотрудник[а]?|специалист[а]?)"
    r"|(?:соедините|свяжите|переключите|переведите)(?: меня)? "
    r"(?:с(?:о)? (?:оператором|специалистом|сотрудником|человеком)"
    r"|на (?:оператора|специалиста|сотрудника|человека))"
    r"|(?:(?:я )?хочу |можно (?:мне )?)?(?:поговорить |связаться )?"
    r"с(?:о)? (?:оператором|специалистом|сотрудником|человеком)"
    r"|(?:(?:я )?хочу |можно(?: мне)? |мне нужно |нужно |давай(?:те)? |дай(?:те)? "
    r"|(?:переключите|переведите)(?: меня)? на )?"
    r"(?:(?:оставить|оставлю|записать|запишу|запиши(?:те)?|отправить|передать|передай(?:те)?"
    r"|надиктовать|продиктовать|включить|включи(?:те)?)\s+)?"
    r"(?:(?:запись\s+)?(?:голосово(?:е|го|му)?\s+сообщени(?:е|я|ю)?|голосов(?:ое|ую|ой|ая)"
    r"(?:\s+почт[ауеы])?|автоответчик[а]?|сообщени(?:е|я)?|заявк[уа]))"
    r"|на\s+(?:автоответчик|голосовую\s+почту|голосовое(?:\s+сообщение)?|запись\s+сообщения)"
    r"|(?:ответ\s+не\s+помог|это\s+не\s+помогло|мне\s+не\s+помогло|не\s+помогло)"
    r")"
)
_DONE = {
    "вопрос решен", "спасибо вопрос решен", "ответ помог", "все ясно", "все понятно",
    "спасибо все понятно", "спасибо все ясно",
}
_GOODBYE = {
    "вопросов больше нет", "до свидания", "спасибо до свидания",
    "всего доброго", "до встречи", "пока",
}
_GREETING = {"алло", "здравствуйте", "здравствуй", "здрасте", "здрасьте", "привет"}
_GREETING_PHRASES = {"добрый день", "добрый вечер", "доброе утро"}
_GREETING_PREFIX = re.compile(
    r"^(?:(?:" + "|".join(sorted(_GREETING | _GREETING_PHRASES)) + r")(?: |$))+"
)
_FILLER = re.compile(r"(?:та+к)+|эм+|м+|э+|ну|угу")

type SmallTalkPrompt = Literal["hello", "hearing", "how_are_you", "thanks"]

_SMALL_TALK: dict[str, SmallTalkPrompt] = {
    "слышно": "hearing",
    "меня слышно": "hearing",
    "слышите": "hearing",
    "меня слышите": "hearing",
    "вы меня слышите": "hearing",
    "слышите меня": "hearing",
    "вы слышите меня": "hearing",
    "ты меня слышишь": "hearing",
    "как дела": "how_are_you",
    "как у тебя дела": "how_are_you",
    "как у вас дела": "how_are_you",
    "как ваши дела": "how_are_you",
    "как настроение": "how_are_you",
    "спасибо": "thanks",
    "большое спасибо": "thanks",
    "спасибо большое": "thanks",
    "благодарю": "thanks",
}
_SHORT_FOLLOWUPS = {"когда", "где", "почему", "зачем", "куда", "откуда", "сколько", "как"}
_QUESTION_WORDS = re.compile(
    r"\b(?:где|куда|откуда|когда|почему|зачем|сколько|кто|что|чем|как\w*|можно|ли"
    r"|помогите|помощь|подскаж\w*|объясните|расскажите|покажите|скажите)\b"
    r"|\bне (?:могу|получается|работает|запускается|включается|открывается)\b"
)
_FOLLOWUP = re.compile(
    r"\b(?:ее|его|их|там|туда|это|этот|эту|эта|эти|этого|этой|этом)\b"
    r"|^(?:а )?(?:что дальше|как дальше|где именно|куда именно|как именно)$"
)
_NO_REFERENCE = {
    "нет номера", "номера нет", "номер не знаю", "не знаю номера", "не знаю номер",
    "не знаю", "я не знаю номера", "я не знаю номер", "у меня нет номера", "без номера",
    "пропустить", "нет", "неверно", "нет неверно", "не тот номер",
}
_CONFIRMED_STRONG = {
    "да", "дада", "дадада", "ага", "угу", "угум", "мгм",
    "ес", "yes", "ок", "окей", "ok", "okay",
    "верно", "правильно", "точно", "конечно", "именно", "подтверждаю",
    "хорошо", "ладно", "отлично", "супер", "подходит", "совпадает", "пойдет",
}
_CONFIRMED_FILLERS = {
    "ну", "все", "так", "это", "он", "она", "оно", "тот", "такой", "самый",
    "прям", "абсолютно", "совершенно", "действительно", "есть",
}
_CONFIRMED = {
    "да", "ага", "угу",
    "верно", "да верно", "да правильно", "правильно", "все верно", "да все верно",
}
_STRETCHED_LETTER = re.compile(r"([а-яa-z])\1{2,}")
_UNKNOWN_FAULT_DETAIL = {
    "не знаю", "я не знаю", "не помню", "я не помню", "не могу сказать", "не вижу",
    "нет", "не знаю где", "не знаю где именно", "не знаю что именно",
}
_SEPARATORS = {
    "_": "_", ".": "_", "точка": "_", "подчеркивание": "_", "нижнее подчеркивание": "_",
    "-": "-", "дефис": "-", "тире": "-", "/": "/", "дробь": "/",
}
_NUMBER_WORDS = {
    "ноль": 0, "нуль": 0, "один": 1, "одна": 1, "два": 2, "две": 2, "три": 3,
    "четыре": 4, "пять": 5, "шесть": 6, "семь": 7, "восемь": 8, "девять": 9,
    "десять": 10, "одиннадцать": 11, "двенадцать": 12, "тринадцать": 13,
    "четырнадцать": 14, "пятнадцать": 15, "шестнадцать": 16, "семнадцать": 17,
    "восемнадцать": 18, "девятнадцать": 19, "двадцать": 20, "тридцать": 30,
    "сорок": 40, "пятьдесят": 50, "шестьдесят": 60, "семьдесят": 70, "восемьдесят": 80,
    "девяносто": 90, "сто": 100, "двести": 200, "триста": 300, "четыреста": 400,
    "пятьсот": 500, "шестьсот": 600, "семьсот": 700, "восемьсот": 800, "девятьсот": 900,
}
_THOUSAND_WORDS = {"тысяча", "тысячи", "тысяч"}
_NUMBER_TOKEN = r"(?:[0-9]+|" + "|".join((*_NUMBER_WORDS, *_THOUSAND_WORDS)) + r")(?![^\W_])"
_SPOKEN_SEPARATORS = r"\b(?:" + "|".join(s for s in _SEPARATORS if len(s) > 1) + r")\b"
_REFERENCE_SEPARATOR = r"(?:[._/-]|" + _SPOKEN_SEPARATORS + r")"
_CABINET_TITLE_WORD = (
    rf"(?!{_NUMBER_TOKEN}\b|номер\b|не\b|как\b|где\b|почему\b|что\b|когда\b|сколько\b"
    r"|авари\w*\b|ошибк\w*\b|неисправн\w*\b|проблем\w*\b|работа\w*\b|включа\w*\b|запуска\w*\b)"
    r"[^\W\d_]+"
)
_CABINET_TITLE = (
    rf"(?:\s+управления(?:\s+{_CABINET_TITLE_WORD}){{0,3}}|\s+(?:савт|сосв))"
)
_REFERENCE_INTRO = (
    r"(?:(?:а|ну|и)\s+)?"
    r"(?:(?:теперь|дальше|еще|давай(?:те)?|вот|тогда)\s+)*"
    r"(?:(?:у меня|у нас|я хочу|хочу|можно|есть)\s+)?"
    r"(?:(?:еще|теперь|тоже|другой)\s+)?"
    r"(?:(?:вопрос|спросить|уточнить|узнать)\s+)?"
    r"(?:(?:это|по|про|на|наш|мой)\s+)?"
)
_REFERENCE_PREFIX = re.compile(
    rf"^{_REFERENCE_INTRO}(?:номер\s+)?"
    rf"(шкаф(?:а|у|ом|е)?|объект(?:а|у|ом|е)?|проект(?:а|у|ом|е)?)"
    rf"(?:{_CABINET_TITLE})?[\s:,]*(?:(?:номер\b|№)[\s:,]*)?"
)
_BARE_NUMBER_INTRO = re.compile(rf"^{_REFERENCE_INTRO}(?:номер\b[\s:,]*|№[\s:,]*)")
_CABINET_NAME_ONLY = re.compile(
    rf"^{_REFERENCE_INTRO}"
    r"(?:шкаф(?:а|у|ом|е)?|щит(?:а|у|ом|е)?|шу)"
    r"(?:\s+(?:управления|автоматики|автоматизации))?"
    r"(?:\s+[^\W\d_]{2,20}){0,4}"
    r"(?:\s+савт\s+\d+[\s-]+\d+(?:[\s-]+у\d)?)?$"
)
_OBJECT_TOPIC = re.compile(
    r"\b(?:(?:шкаф|объект|проект|схем|чертеж|оборудован|безопасност|насос)\w*"
    r"|асу|шу|(?:автоматическ|ручн)\w*\s+режим\w*)\b"
)
_EQUIPMENT_QUESTION = re.compile(
    r"\b(?:(?:шкаф|объект|проект|схем|чертеж|оборудован|насос|панел|экран|диспле"
    r"|контроллер|датчик|клапан|регенерац|промывк|дозатор|реактор|мешалк|температур"
    r"|уровн|авари|ошибк|реле|автомат|подогрев)\w*"
    r"|асу|шу|плк|сосв|(?:автоматическ|ручн)\w*\s+режим\w*)\b"
)
_EMBEDDED_REFERENCE = re.compile(
    r"\b(шкаф(?:а|у|ом|е)?|объект(?:а|у|ом|е)?|проект(?:а|у|ом|е)?)"
    rf"(?:{_CABINET_TITLE})?\b"
    rf"[\s:,]*(?:(?:номер\b|№)[\s:,]*)?"
    rf"({_NUMBER_TOKEN}(?:(?:\s*{_REFERENCE_SEPARATOR}\s*|\s+){_NUMBER_TOKEN})*)"
)


class VoiceReference(ObjectLookupRequest):
    number: str = Field(min_length=1, max_length=100, pattern=r"^[0-9]+(?:[_/-][0-9]+)*$")


class VoiceExchange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=500)
    answer: str = Field(min_length=1, max_length=600)


class VoiceTurnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    audio: str = Field(max_length=((MAX_VOICE_WAV_BYTES + 2) // 3) * 4)
    history: list[VoiceExchange] = Field(default_factory=list, max_length=2)
    stage: Literal[
        "reference", "confirm_reference", "question", "fault_location", "fault_symptom",
    ] = "question"
    reference: VoiceReference | None = None
    pending_question: str | None = Field(default=None, min_length=1, max_length=2000)
    linkedid: str | None = Field(default=None, min_length=1, max_length=64)
    prepare_question: bool = False
    clarify_fault: bool = False

    @model_validator(mode="after")
    def validate_dialogue_context(self) -> "VoiceTurnRequest":
        if (self.stage == "confirm_reference") != (self.reference is not None):
            raise ValueError("Номер требуется при подтверждении")
        if self.stage in ("fault_location", "fault_symptom"):
            if not (self.clarify_fault and self.prepare_question and self.pending_question):
                raise ValueError("Для уточнения нужен исходный вопрос")
        elif self.pending_question is not None and self.stage not in (
            "reference", "confirm_reference",
        ):
            raise ValueError(
                "Ожидающий вопрос допустим при запросе/подтверждении номера или уточнении"
            )
        return self


class VoiceAnswerRequest(QuestionRequest):
    history: list[VoiceExchange] = Field(default_factory=list, max_length=2)
    linkedid: str | None = Field(default=None, min_length=1, max_length=64)


class VoiceTurn(BaseModel):
    status: Literal[
        "answered", "operator", "done", "ended", "repeat", "emergency", "urgent_operator",
        "no_answer",
        "confirm_reference", "reference_found", "reference_unavailable", "ask_question",
        "ask_reference_digits", "suggest_reference",
        "question_ready", "small_talk", "ask_fault_location", "ask_fault_symptom",
    ]
    audio: str | None = None
    exchange: VoiceExchange | None = None
    reference: VoiceReference | None = None
    question: str | None = None
    thinking: bool | None = None
    prompt: SmallTalkPrompt | None = None


def _normalized_words(text: str) -> str:
    words = " ".join(re.findall(r"[^\W_]+", text.casefold().replace("ё", "е")))
    return words.removeprefix("пожалуйста ").removesuffix(" пожалуйста")


def voice_intent(text: str) -> Literal["question", "operator", "done", "ended", "repeat"]:
    words = _normalized_words(text)
    if words in _GREETING_PHRASES or all(
        word in _GREETING or _FILLER.fullmatch(word) for word in words.split()
    ):
        return "repeat"
    command = _GREETING_PREFIX.sub("", words.removeprefix("а ")).removeprefix("а ")
    command = command.removeprefix("да ").removeprefix("нет ")
    if _OPERATOR.fullmatch(command):
        return "operator"
    if command in _DONE:
        return "done"
    if command in _GOODBYE:
        return "ended"
    return "question"


def small_talk_prompt(text: str) -> SmallTalkPrompt | None:
    words = " ".join(
        word for word in _normalized_words(text).split() if not _FILLER.fullmatch(word)
    )
    if not words:
        return None
    content = _GREETING_PREFIX.sub("", words).removeprefix("а ")
    if content:
        return _SMALL_TALK.get(content)
    return "hearing" if all(word == "алло" for word in words.split()) else "hello"


def has_spoken_question(text: str, history: list[VoiceExchange]) -> bool:
    words = _normalized_words(text)
    content = [
        word for word in words.split() if word not in _GREETING and not _FILLER.fullmatch(word)
    ]
    return len(content) > 1 or (bool(history) and words in _SHORT_FOLLOWUPS)


def needs_thinking_prompt(text: str) -> bool:
    return text.endswith("?") or bool(_QUESTION_WORDS.search(_normalized_words(text)))


def skips_reference(text: str) -> bool:
    return _normalized_words(text) in _NO_REFERENCE


def confirms_reference(text: str) -> bool:
    words = _normalized_words(text)
    if not words:
        return False
    tokens = [_STRETCHED_LETTER.sub(r"\1", token) for token in words.split()]
    if not 1 <= len(tokens) <= 8:
        return False
    return (
        any(token in _CONFIRMED_STRONG for token in tokens)
        and all(token in _CONFIRMED_STRONG or token in _CONFIRMED_FILLERS for token in tokens)
    )


def unknown_fault_detail(text: str) -> bool:
    words = _normalized_words(text)
    return words in _UNKNOWN_FAULT_DETAIL or words in _CONFIRMED


def needs_reference_digits(text: str) -> bool:
    """Клиент назвал только тип/название шкафа с таблички (например «Шкаф управления СОСВ»)."""
    stripped = text.strip()
    if not stripped or stripped.endswith("?"):
        return False
    words = _normalized_words(stripped)
    words = _GREETING_PREFIX.sub("", words).strip()
    if not words or _QUESTION_WORDS.search(words):
        return False
    return bool(_CABINET_NAME_ONLY.fullmatch(words))


def needs_object_for_answer(question: str) -> bool:
    """Вопрос относится к конкретному шкафу или оборудованию, но номер ещё не назван."""
    return bool(_EQUIPMENT_QUESTION.search(_normalized_words(question)))


def _number_groups(text: str) -> list[str]:
    groups: list[str] = []
    zeros = ""
    value: int | None = None
    previous_rank = 0

    def _flush() -> None:
        nonlocal zeros, value
        if value is not None:
            groups.append(f"{zeros}{value}")
            zeros = ""
            value = None
        elif zeros:
            groups.append(zeros)
            zeros = ""

    for part in text.replace(",", " ").split():
        if re.fullmatch(r"[0-9]+", part):
            if re.fullmatch(r"0+", part):
                if value is not None:
                    _flush()
                zeros += part
                previous_rank = 0
                continue
            if value is not None:
                _flush()
            groups.append(f"{zeros}{part}")
            zeros = ""
            previous_rank = 0
            continue
        if part in _THOUSAND_WORDS:
            if zeros and value is None:
                _flush()
            if value is None:
                value = 1000
            elif 0 < value < 1000:
                value *= 1000
            else:
                _flush()
                value = 1000
            previous_rank = 4
            continue
        word = _NUMBER_WORDS.get(part)
        if word is None:
            return []
        if word == 0:
            if value is not None:
                _flush()
            zeros += "0"
            previous_rank = 0
            continue
        rank = 3 if word >= 100 else 2 if word >= 10 else 1
        if value is not None and rank >= previous_rank:
            _flush()
        value = (value or 0) + word
        previous_rank = 1 if 10 <= word < 20 else rank
    _flush()
    return groups


def _collapse_leading_zeros(parts: list[str]) -> list[str]:
    collapsed: list[str] = []
    zeros = ""
    for part in parts:
        if re.fullmatch(r"0+", part):
            zeros += part
            continue
        if zeros:
            collapsed.append(zeros + part)
            zeros = ""
        else:
            collapsed.append(part)
    if zeros:
        collapsed.append(zeros)
    return collapsed


def reference_candidates(number: str) -> list[str]:
    """Варианты номера объекта/шкафа для поиска по шильдику (например 1103-2026.128 -> 26_128)."""
    candidates: list[str] = []

    def _add(candidate: str) -> None:
        if candidate and candidate not in candidates:
            candidates.append(candidate)

    _add(number)
    raw_parts = [part for part in re.split(r"[._/\s-]+", number.strip()) if part]
    parts = _collapse_leading_zeros(raw_parts)
    if parts != raw_parts and parts:
        _add("_".join(parts))

    if len(parts) == 1:
        digits = parts[0]
        if re.fullmatch(r"[0-9]{5}", digits):
            _add(f"{digits[:2]}_{digits[2:]}")
        elif re.fullmatch(r"20[0-9]{5}", digits):
            _add(f"{digits[:4]}_{digits[4:]}")
            _add(f"{digits[2:4]}_{digits[4:]}")
        elif re.fullmatch(r"[0-9]{4}20[0-9]{5}", digits):
            _add(f"{digits[:4]}_{digits[4:8]}_{digits[8:]}")
            _add(f"{digits[4:8]}_{digits[8:]}")
            _add(f"{digits[6:8]}_{digits[8:]}")
        return candidates

    # 2026_001 (или 2026_128_2) -> 26_001 (или 26_128_2)
    if re.fullmatch(r"20[0-9]{2}", parts[0]):
        _add("_".join((parts[0][2:], *parts[1:])))
    # 1106_2026_001 или 11_06_2026_001 -> 1106_2026_001, 2026_001, 26_001
    for index in range(1, min(len(parts) - 1, 4)):
        if re.fullmatch(r"20[0-9]{2}", parts[index]):
            if index == 2 and len(parts[0]) + len(parts[1]) in (3, 4, 5):
                _add("_".join((f"{parts[0]}{parts[1]}", *parts[index:])))
            _add("_".join(parts[index:]))
            _add("_".join((parts[index][2:], *parts[index + 1:])))
            break
    # 1103_26_128 -> 26_128
    if len(parts) >= 3 and len(parts[0]) == 4 and re.fullmatch(r"[1-3][0-9]", parts[1]):
        _add("_".join(parts[1:]))
    # Сказано парами: «20 26 128» или «11 06 20 26 001» / «1103 20 26 128»
    for index in range(len(parts) - 2):
        if parts[index] == "20" and re.fullmatch(r"[0-9]{2}", parts[index + 1]):
            tail = parts[index + 2:]
            if index <= 3:
                _add("_".join((f"20{parts[index + 1]}", *tail)))
                _add("_".join((parts[index + 1], *tail)))
    # Если при диктовке «26 0 1» проглотился один ведущий ноль -> пробуем 3-значный номер «26_001».
    for candidate in list(candidates):
        cand_parts = [part for part in re.split(r"[._/\s-]+", candidate) if part]
        if (
            len(cand_parts) in (2, 3)
            and re.fullmatch(r"[0-9]{2}", cand_parts[0])
            and re.fullmatch(r"[0-9]{1,2}", cand_parts[1])
            and (len(cand_parts) == 2 or len(cand_parts[2]) <= 2)
        ):
            _add("_".join((cand_parts[0], cand_parts[1].zfill(3), *cand_parts[2:])))
    return candidates


def spoken_reference(text: str) -> VoiceReference | None:
    text = text.casefold().replace("ё", "е").strip(" ,.!?")
    text = re.sub(r"^(?:(?:нет|алло|здравствуйте)[, ]+)", "", text)
    prefix = _REFERENCE_PREFIX.match(text)
    kind: ObjectKind | None = None
    if prefix:
        kind = "cabinet" if prefix[1].startswith("шкаф") else "project"
        text = text[prefix.end():]
    else:
        bare = _BARE_NUMBER_INTRO.match(text)
        if bare:
            text = text[bare.end():]

    parts = re.split(f"({_REFERENCE_SEPARATOR})", text)
    number_parts = []
    for segment in parts[::2]:
        groups = _number_groups(segment)
        if not groups:
            return None
        number_parts.append("_".join(groups))
    number = number_parts[0] + "".join(
        _SEPARATORS[separator] + part
        for separator, part in zip(parts[1::2], number_parts[1:], strict=True)
    )
    if len(number) > 100:
        return None
    return VoiceReference(number=number, kind=kind)


def reference_confirmation(reference: VoiceReference) -> str:
    # Паузы между группами помогают отличить 25_125 от 25125.
    spoken = reference.number.replace("_", ", ").replace("-", " дефис ").replace("/", " дробь ")
    spoken = re.sub(r"\b0[0-9]+", lambda match: " ".join(match[0]), spoken)
    return f"Я услышала номер {spoken}. Верно? Скажите да или нет."


def embedded_reference(text: str) -> VoiceReference | None:
    matches = list(_EMBEDDED_REFERENCE.finditer(text.casefold().replace("ё", "е")))
    if len(matches) != 1:
        return None
    kind = "шкаф" if matches[0][1].startswith("шкаф") else "объект"
    number = matches[0][2]
    return spoken_reference(f"{kind} {number}")


def _canonical_reference(number: str | None) -> str | None:
    if not number:
        return None
    return re.sub(r"[._/\s-]+", "_", number.strip()).lower()


def same_reference_number(left: str, right: str | None) -> bool:
    canonical_right = _canonical_reference(right)
    if canonical_right is None:
        return False
    return any(
        _canonical_reference(candidate) == canonical_right
        for candidate in reference_candidates(left)
    )


def question_with_history(
    question: str, history: list[VoiceExchange], reference: ObjectLookupRequest | None = None,
) -> str:
    words = _normalized_words(question)
    follows_up = words in _SHORT_FOLLOWUPS or bool(_FOLLOWUP.search(words))
    context = [
        f"Клиент: {exchange.question[:240]}\nБот: {exchange.answer[:320]}"
        for exchange in history if follows_up
    ]
    if reference is not None and (follows_up or _OBJECT_TOPIC.search(words)):
        mentioned = embedded_reference(question)
        if mentioned is None or same_reference_number(mentioned.number, reference.number):
            kind = "шкафа" if reference.kind == "cabinet" else "объекта"
            context.insert(0, f"Подтверждённый номер {kind} {reference.number}.")
    current = f"Текущий вопрос: {question}"
    if not context or len(current) >= 2000:
        return question
    details = "\n\nКонтекст для уточнений к текущему вопросу:\n" + "\n".join(context)
    return current + details[:2000 - len(current)]


class VoiceError(Exception):
    pass


class _VoiceRecognizer(Protocol):
    async def recognize(self, pcm: bytes) -> str: ...


class _VoiceSynthesizer(Protocol):
    async def synthesize(self, text: str, *, speed: float = 1.0) -> bytes: ...


class VoiceSpeech(_VoiceRecognizer, _VoiceSynthesizer, Protocol):
    pass


class _SplitVoiceSpeech:
    def __init__(self, recognizer: _VoiceRecognizer, synthesizer: _VoiceSynthesizer) -> None:
        self._recognizer = recognizer
        self._synthesizer = synthesizer

    async def recognize(self, pcm: bytes) -> str:
        return await self._recognizer.recognize(pcm)

    async def synthesize(self, text: str, *, speed: float = 1.0) -> bytes:
        return await self._synthesizer.synthesize(text, speed=speed)


def question_pcm(audio: bytes | bytearray, max_frames: int = _MAX_QUESTION_FRAMES) -> bytes:
    with wave.open(io.BytesIO(audio), "rb") as wav:
        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, 8000):
            raise ValueError("Ожидается WAV PCM, 8 кГц, моно, 16 бит")
        frames = wav.getnframes()
        if frames > max_frames:
            raise ValueError("Запись вопроса слишком длинная")
        pcm = wav.readframes(frames)
        if len(pcm) != frames * 2:
            raise ValueError("Запись вопроса неполная")
    return pcm


class SpeechKitVoice:
    def __init__(self, http: httpx.AsyncClient, api_key: str) -> None:
        self._http = http
        self._headers = {"Authorization": f"Api-Key {api_key}", "x-data-logging-enabled": "false"}

    async def recognize(self, pcm: bytes) -> str:
        if not pcm.strip(b"\x00"):
            return ""
        try:
            response = await self._http.post(
                _STT_URL,
                params=_PCM,
                content=pcm,
                headers={**self._headers, "Content-Type": "application/octet-stream"},
            )
            response.raise_for_status()
            text = response.json()["result"]
            if not isinstance(text, str):
                raise ValueError
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            raise VoiceError("SpeechKit не распознал вопрос") from None
        return text.strip()

    async def synthesize(self, text: str, *, speed: float = 1.0) -> bytes:
        params = {**_PCM, "voice": "alena", "text": text}
        if speed != 1.0:
            params["speed"] = str(speed)
        try:
            response = await self._http.post(_TTS_URL, data=params, headers=self._headers)
            response.raise_for_status()
        except httpx.HTTPError:
            raise VoiceError("SpeechKit не синтезировал ответ") from None
        pcm = response.content
        if not 0 < len(pcm) <= _MAX_ANSWER_BYTES or len(pcm) % 2:
            raise VoiceError("SpeechKit вернул некорректный звук")
        return mono_wav(pcm)


def _speech_service(
    provider: CloudSpeechProvider, settings: Settings, http: httpx.AsyncClient,
) -> VoiceSpeech:
    if provider == "aiai":
        return AiaiSpeech(http, settings)
    key = settings.speechkit_api_key.get_secret_value().strip()
    if not key or not key.isascii():
        raise VoiceError("Ключ SpeechKit для голосового бота не настроен")
    return SpeechKitVoice(http, key)


def voice_synthesizer(settings: Settings, http: httpx.AsyncClient) -> _VoiceSynthesizer:
    provider = settings.voice_tts_provider or settings.speech_provider
    if provider == "silero":
        return SileroVoice(settings.silero_model_path, settings.silero_voice)
    return _speech_service(provider, settings, http)


def voice_speech(settings: Settings, http: httpx.AsyncClient) -> VoiceSpeech:
    recognition = settings.voice_stt_provider or settings.speech_provider
    if recognition == (settings.voice_tts_provider or settings.speech_provider):
        return _speech_service(recognition, settings, http)
    recognizer = (
        VibecodeRecognizer(http, settings)
        if recognition == "vibecode" else _speech_service(recognition, settings, http)
    )
    return _SplitVoiceSpeech(recognizer, voice_synthesizer(settings, http))


async def _synthesize_prompts() -> dict[str, bytes]:
    async with httpx.AsyncClient(timeout=8) as http:
        speech = voice_synthesizer(get_settings(), http)
        prompts = {}
        for name, text in _PROMPTS.items():
            try:
                try:
                    prompts[name] = await speech.synthesize(text, speed=1.0)
                except AiaiAudioError:
                    prompts[name] = await speech.synthesize(text, speed=1.0)
            except (VoiceError, AiaiError, SileroError) as error:
                raise VoiceError(f"{name}: {error}") from None
        return prompts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Подготовить WAV-подсказки для голосового пилота")
    parser.add_argument("directory", type=Path)
    directory = parser.parse_args().directory
    try:
        prompts = asyncio.run(_synthesize_prompts())
        directory.mkdir(parents=True, exist_ok=True)
        for name, audio in prompts.items():
            (directory / f"{name}.wav").write_bytes(audio)
    except (VoiceError, AiaiError, VibecodeError) as error:
        raise SystemExit(str(error)) from None
