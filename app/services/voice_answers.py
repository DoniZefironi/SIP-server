import re

_FIELDS = tuple(re.compile(pattern) for pattern in (
    r"\bаватар\w*\b|\bфот(?:о|ографи\w*) (?:в |для )?профил\w*\b",
    r"\b(?:имя|имени|фамили\w*|фио)\b",
    r"\b(?:парол\w*|пин[ -]?код\w*)\b",
    r"\b(?:электронн\w* почт\w*|e[ -]?mail|имейл\w*)\b",
    r"\b(?:номер\w* телефона|телефонн\w* номер\w*)\b",
    r"\b(?:язык\w*|тема|тему|темы) интерфейс\w*\b",
))
_CHANGE = re.compile(
    r"\b(?:поменять|сменить|изменить|обновить|поставить|установить|загрузить|добавить"
    r"|исправить|отредактировать|удалить|убрать|сбросить)\b"
)
_STEPS = re.compile(
    r"\b(?:поменя\w*|сме[нщ]\w*|измен\w*|обнов\w*|переимен\w*|установ\w*"
    r"|постав\w*|загруз\w*|добав\w*|исправ\w*|(?:от)?редактир\w*|введ\w*|укаж\w*"
    r"|удал\w*|убрать|уберите|сброс\w*|выберите|выбрать|нажмите|нажать"
    r"|сохраните|сохранить|нельзя|невозможно)\b"
)
_NO_ANSWER = re.compile(
    r"\b(?:нет (?:точного |подходящего )?(?:ответа|информации|сведений|инструкции)"
    r"|не (?:нашла|нашел|нашли|удалось найти) (?:точн\w+ |подходящ\w+ )?"
    r"(?:ответ\w*|информац\w*|сведени\w*|инструкци\w*)"
    r"|я не знаю|не знаю,? (?:что ответить|как ответить|чем помочь)"
    r"|не могу (?:точно )?ответить|у меня нет данных|информаци\w* (?:нет|недостаточно))\b"
)
_CHAT = re.compile(r"\b(?:чат(?:а|у|е|ом|ы|ов|ам|ах|ами)?|мессенджер\w*|переписк\w*)\b")
_CHAT_CLARIFICATION = re.compile(
    r"(?:а )?(?:что (?:такое|значит) чат|что это за чат|что за чат|какой чат"
    r"|(?:в|о) каком чате(?: (?:речь|вы говорите))?|в какой чат(?: мне)? писать)"
)
_EQUIPMENT_FAULT = re.compile(
    r"\b(?:ошибк\w*|сбо[йия]\w*|неполадк\w*|неисправност\w*"
    r"|не (?:работает|включается|запускается|открывается)|нет связи|пропала связь)\b"
)
_PROFILE_SETTINGS = re.compile(r"\b(?:профил\w*|аватар\w*|личн\w* кабинет\w*)\b")
_GENERAL_QUESTION = re.compile(
    r"\b(?:что (?:это такое|такое|значит|означает)|расшифруй\w*"
    r"|(?:где|как) (?:найти|посмотреть|открыть|прочитать)"
    r"|(?:чем|в чем) отлича\w*)\b"
)
_FAULT_LOCATION = re.compile(
    r"\b(?:scada|скад[аыуеой]?|асу\s+тп|(?:на|в) (?:экран\w*|панел\w*|интерфейс\w*"
    r"|приложени\w*|журнал\w*|контроллер\w*|насосн\w*|линии))\b"
    r"|\b(?:шкаф|объект|щит|насос|контроллер)\w*\s*(?:номер\s*|№\s*)?\d"
)
_FAULT_CODE = re.compile(
    r"\b(?:[a-zа-я]{1,3}-?\d{1,6}|[aefаеэф]\s+\d{1,6}"
    r"|(?:ошибк[аиу]|код(?:\s+ошибки)?)\s*[:№]?\s*\d{1,6})\b"
)
_FAULT_SYMPTOM = re.compile(
    r"\b(?:нет связи|пропала связь|черн\w* экран|экран (?:погас|пустой|не горит)"
    r"|завис\w*|вылетает|перезагружается|не отобража\w*|не реагиру\w*"
    r"|не открывается\s+\w+|при (?:запуске|включении|открытии)\b.*\bошибк\w*"
    r"|(?:пишет|выдает|показывает)\s*[:«\"]\s*\S)"
)


def _normalized(text: str) -> str:
    return text.casefold().replace("ё", "е")


def is_fault_report(question: str) -> bool:
    text = _normalized(question)
    return bool(
        not _GENERAL_QUESTION.search(text)
        and (
            _EQUIPMENT_FAULT.search(text) or _FAULT_CODE.search(text) or _FAULT_SYMPTOM.search(text)
        )
    )


def has_fault_location(question: str) -> bool:
    return bool(_FAULT_LOCATION.search(_normalized(question)))


def has_fault_symptom(question: str) -> bool:
    text = _normalized(question)
    return bool(_FAULT_CODE.search(text) or _FAULT_SYMPTOM.search(text))


def phone_channel_answer(question: str) -> str | None:
    words = " ".join(re.findall(r"[^\W_]+", question.casefold()))
    if _CHAT_CLARIFICATION.fullmatch(words):
        return (
            "Чат — это переписка. Сейчас мы разговариваем по телефону. "
            "Если у вас неполадка, расскажите о ней голосом."
        )
    return None


def is_relevant_answer(question: str, answer: str) -> bool:
    """Отсечь отказы, непрошеный переход в чат и подмену поля настроек."""
    ask = _normalized(question)
    reply = _normalized(answer)
    if _NO_ANSWER.search(reply) or (_CHAT.search(reply) and not _CHAT.search(ask)):
        return False
    if _EQUIPMENT_FAULT.search(ask) and not _PROFILE_SETTINGS.search(ask):
        if _PROFILE_SETTINGS.search(reply) and not _EQUIPMENT_FAULT.search(reply):
            return False
    if not _CHANGE.search(ask):
        return True
    requested = [field for field in _FIELDS if field.search(ask)]
    return not requested or (
        all(field.search(reply) for field in requested) and bool(_STEPS.search(reply))
    )
