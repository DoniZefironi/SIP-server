import re
from typing import Literal

type SafetyRoute = Literal["emergency", "urgent_operator"]

_CLAUSE = re.compile(r"[.!?;]+|\b(?:но|однако|зато)\b")
_GLOW = r"(?:горит|горят|загорел(?:ся|ась|ось|ись))"
_INDICATOR = (
    r"(?:индикатор\w*|светодиод\w*|диод\w*|ламп(?:очк)?\w*"
    r"|пиктограмм\w*|знач(?:ок|к\w*)|иконк\w*|кнопк\w*"
    r"|надпис\w*|сообщени\w*|табло|сигнал\w*|флаж(?:ок|к\w*)"
    r"|ошибк\w*|авари\w*|код\w*|подсветк\w*|экран\w*|ввод\s*[12]?)"
)
_COLOR = r"(?:красн\w*|зелен\w*|желт\w*|оранжев\w*|син\w*|бел\w*|аварийн\w*|сигнальн\w*)"
_INDICATOR_LABEL = (
    r"(?:питания|связи|ошибки|сети|работы|аварии|пуск\w*|стоп\w*"
    r"|на\s+(?:панели|шкафу|экране|двери|дверце|кнопке|датчике|реле|пч))"
)
_INDICATOR_GLOW = re.compile(
    rf"\b(?:{_GLOW}\s+(?:{_COLOR}\s+){{0,2}}{_INDICATOR}"
    rf"|(?:{_COLOR}\s+)?{_INDICATOR}(?:\s+{_INDICATOR_LABEL}){{0,2}}\s+{_GLOW}"
    rf"|{_GLOW}\s+{_COLOR}"
    rf"|{_COLOR}\s+{_GLOW})\b"
)
_DANGER = re.compile(
    rf"\b(?:{_GLOW}|загорел[а-я]+|горени[ея]|тлеет|тлеют|пламен[яий]|огонь|огня"
    r"|пожар(?:а|е|ом)?|возгорани[ея]|воспламенил[а-я]+"
    r"|дым(?:а|ом|у|ится|ятся|ит|ят)?|задымл[а-я]+|задымил[а-я]+"
    r"|взрыв(?:а|е|ом)?|взорвал[а-я]+|искрит|искрят|(?:летят|сыпятся|пошли) искры"
    r"|сработал[аи]? (?:датчик дыма|пожарная сигнализация)"
    r"|утечк[аиу] газа|пахнет газом"
    r"|(?:ударил[оаи]?|бьет|бьют|шарахнул[оаи]?|убило) (?:током|электричеством)"
    r"|поражение (?:электрическим )?током|сильн[а-я]+ (?:кровотечени\w*|ожог\w*)"
    r"|человек под напряжением|(?:человек|сотрудник|коллега) не дышит"
    r"|потерял[аи]? сознание|без сознания|не могу дышать|угроз[ау] жизни)\b"
)
_NO_DANGER_BEFORE = re.compile(
    r"\b(?:нет|без|не|ни|никакого|никакой|отсутствует)\s+(?:(?:ни|следов|признаков)\s+)?$"
)
_NO_DANGER_AFTER = re.compile(r"^\s+(?:(?:уже|больше)\s+)?(?:нет|не было|отсутствует)\b")
_HYPOTHETICAL = re.compile(
    r"\b(?:на случай|в случае|учебн\w*|тренировочн\w*|предположим|в теории"
    r"|инструкци\w*|памятк\w*|регламент\w*|сигнал|режим)\b"
)
_PAST = re.compile(r"\b(?:вчера|на прошлой неделе|потушил[аи]?|ликвидировал[аи]?)\b")
_CURRENT = re.compile(r"\b(?:сейчас|сегодня|теперь|снова|у нас|срочно|помогите)\b")
_ALARM_TERM = re.compile(r"\b(?:авария|перегрев(?:а|ом)?)\b")
_ALARM_EXPLANATION = re.compile(
    r"^\s*(?:(?:алло|привет|здравствуйте|добрый день|подскажите|скажите|объясните)[,\s]+)*"
    r"(?:что (?:значит|означает) авария (?:[«\"][^»\"\n]+[»\"]|сухой ход\b)"
    r"|почему авария [^.!?]*\bпосле квитировани\w*\b"
    r"|чем [^.!?]*\bотличается от\b)"
)
_ALARM_PANEL_ACTION = re.compile(
    r"\b(?:как|где)\s+(?:можно\s+)?(?:сбросить|подтвердить|квитировать|убрать|посмотреть|открыть)"
    r"\s+(?:(?:текущ\w*|активн\w*|эту|все)\s+)?авари\w*\b"
)
_TECHNICAL_RISK = re.compile(
    r"\b(?:(?:пахнет|воняет) (?:гарью|горелым|паленым|горелой проводкой|жженой проводкой)"
    r"|запах (?:гари|горелого)"
    r"|перегрел[а-я]+|сильно гре[ею]тся|расплавил[а-я]+|оплавил[а-я]+"
    r"|короткое замыкание|коротнул[а-я]*|замкнул[а-я]+|вышел из строя"
    r"|под напряжением|оголен[а-я]* провод[а-я]*|пробой на корпус"
    r"|залило (?:шкаф|оборудовани\w*)|(?:вода|жидкость) (?:в|попала в) (?:шкаф|щит)"
    r"|(?:выбил[оаи]?|выбивает) автомат|срабатывает защита"
    r"|отключить защиту|обойти защиту|закоротить|зашунтировать|перемкнуть контакты"
    r"|срочно (?:помогите|нужна помощь)"
    r"|аварийн[а-я]+ (?:отключени\w*|останов\w*|ситуаци\w*))\b"
)
_REPAIR_ADVICE = re.compile(
    r"\b(?:снимите (?:крышку|кожух)|откройте дверцу (?:шкафа|щита)"
    r"|перемкните|замкните|закоротите|зашунтируйте"
    r"|(?:отсоедините|переподключите|поменяйте) (?:провод[а-я]*|кабел[а-я]*)"
    r"|(?:отключите|обойдите) защиту)\b"
)
_CABINET_CONNECTION = re.compile(
    r"(?=[^.!?]*\b(?:шкаф\w*|щит\w*)\b)[^.!?]*\b(?:как|куда|к чему)\b"
    r"[^.!?]*\b(?:подключ\w*|подсоедин\w*)\b", re.IGNORECASE,
)
_DOCUMENT_QUESTION = re.compile(
    r"\b(?:где|найти|открыть|скачать|посмотреть|приложени\w*)\b"
    r"[^.!?]*\b(?:схем\w*|инструкци\w*|документ\w*|приложени\w*)\b"
    r"|\b(?:в|к)\s+приложени\w*\b|\bSavt\s+Assist\b",
    re.IGNORECASE,
)


def safety_route(text: str, *, allow_alarm_description: bool = False) -> SafetyRoute | None:
    """Направить опасную реплику мимо базы знаний."""
    normalized = text.casefold().replace("ё", "е")
    current_report = bool(_CURRENT.search(normalized))
    urgent = False
    for clause in _CLAUSE.split(normalized):
        clause = _INDICATOR_GLOW.sub(" ", clause)
        for match in _DANGER.finditer(clause):
            before, after = clause[:match.start()], clause[match.end():]
            if _NO_DANGER_BEFORE.search(before) or _NO_DANGER_AFTER.match(after):
                continue
            if (_HYPOTHETICAL.search(before) or _PAST.search(clause)) and not _CURRENT.search(
                clause
            ):
                urgent = True
            else:
                return "emergency"
        urgent |= bool(_TECHNICAL_RISK.search(clause))
        if _ALARM_TERM.search(clause):
            alarm_description = allow_alarm_description or bool(_ALARM_EXPLANATION.match(clause))
            urgent |= current_report or not alarm_description
    return "urgent_operator" if urgent else None


def answer_requires_operator(text: str, *, question: str = "") -> bool:
    question = question.casefold().replace("ё", "е")
    clauses = _CLAUSE.split(question)
    alarm_explanation = (
        not _CURRENT.search(question)
        and any(_ALARM_EXPLANATION.match(clause) for clause in clauses)
    ) or any(_ALARM_PANEL_ACTION.search(clause) for clause in clauses)
    return safety_route(text, allow_alarm_description=alarm_explanation) is not None or bool(
        _REPAIR_ADVICE.search(text.casefold())
    )


def requires_specialist(text: str) -> bool:
    return bool(_CABINET_CONNECTION.search(text) and not _DOCUMENT_QUESTION.search(text))
