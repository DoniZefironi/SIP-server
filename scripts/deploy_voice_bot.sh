#!/usr/bin/env bash
set -euo pipefail
umask 077

if (( EUID != 0 )); then
  echo 'Запустите скрипт через sudo.' >&2
  exit 1
fi

cd -- "${1:-/opt/savt-telephony}"
revision=$(git rev-parse --short=12 HEAD)
extensions=$(readlink -f /etc/asterisk/extensions.conf)
agi_dir=$(timeout 5s asterisk -rx 'core show settings' |
  sed -n 's/^[[:space:]]*AGI Scripts directory:[[:space:]]*//p')
if [[ -z "$agi_dir" ]]; then
  echo 'Asterisk не сообщил путь к AGI.' >&2
  exit 1
fi

work=$(mktemp -d)
candidate=$(mktemp --tmpdir="$(dirname -- "$extensions")" .extensions.savt.XXXXXX)
trap 'rm -f -- "$candidate" "$work"/active "$work"/bot_*.wav; rmdir -- "$work"' EXIT
cp -p -- "$extensions" "$work/active"
cp -p -- "$work/active" "$candidate"

agi_file="savt-voice-bot-$revision.py"
phrase_dir="savt-voice-$revision"
python3 - "$work/active" asterisk/extensions.conf "$candidate" "$agi_file" "$phrase_dir" <<'PY'
import re
import sys
from pathlib import Path


def context_bounds(text, name, *, allow_missing=False):
    headers = list(re.finditer(rb"(?m)^[ \t]*\[([^]\r\n]+)\][^\r\n]*\r?$", text))
    indices = [i for i, match in enumerate(headers) if match[1] == name.encode("ascii")]
    if not indices and allow_missing:
        return None
    if len(indices) != 1:
        raise SystemExit(f"Ожидается один контекст [{name}].")
    index = indices[0]
    start = headers[index].start()
    end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
    block = text[start:end]
    # Оставляем завершающие пустые строки и комментарии в исходном файле.
    lines = block.splitlines(keepends=True)
    while lines[-1].lstrip().startswith(b";") or not lines[-1].strip():
        lines.pop()
    return start, start + sum(map(len, lines))


def replace_context(text, name, replacement, *, allow_missing=False):
    bounds = context_bounds(text, name, allow_missing=allow_missing)
    if bounds is None:
        separator = b"\r\n" if b"\r\n" in text else b"\n"
        if separator == b"\r\n":
            replacement = replacement.replace(b"\n", separator)
        return text + separator * 2 + replacement
    start, end = bounds
    if b"\r\n" in text[start:end]:
        replacement = replacement.replace(b"\n", b"\r\n")
    return text[:start] + replacement + text[end:]


active_path, source_path, output_path = map(Path, sys.argv[1:4])
agi_file, phrase_dir = (value.encode("ascii") for value in sys.argv[4:])
active = active_path.read_bytes()
source = source_path.read_bytes().replace(b"\r\n", b"\n")
source_start, source_end = context_bounds(source, "voice-bot-pilot")
replacement = source[source_start:source_end]
invocation = b"EAGI(savt-voice-bot.py,${PHRASES}"
if replacement.count(invocation) != 1:
    raise SystemExit("В новом контексте не найден вызов голосового AGI.")
replacement = replacement.replace(invocation, b"EAGI(" + agi_file + b",${PHRASES}/" + phrase_dir)
active = replace_context(active, "voice-bot-pilot", replacement)

source_start, source_end = context_bounds(source, "sub-record-incoming")
active = replace_context(
    active, "sub-record-incoming", source[source_start:source_end], allow_missing=True,
)

start, end = context_bounds(active, "reception")
reception = active[start:end]
source_start, source_end = context_bounds(source, "reception")
skip_steps = [
    line for line in source[source_start:source_end].splitlines(keepends=True)
    if b"SAVT_SKIP_BOT" in line
]
if not any(b"savt-skip-bot/" in line for line in skip_steps):
    raise SystemExit("В исходном dialplan не найден маршрут пропуска бота.")
separator = b"\r\n" if b"\r\n" in reception else b"\n"
blacklist_anchor = b" same => n,GotoIf(${DB_EXISTS(savt-blacklist/${NUM})}?blocked)" + separator
blacklist_steps = b"".join(
    line for line in source[source_start:source_end].splitlines(keepends=True)
    if b"SAVT_BLOCK_NUM" in line
).replace(b"\n", separator)
if blacklist_steps and blacklist_steps not in reception:
    if b"SAVT_BLOCK_NUM" in reception or reception.count(blacklist_anchor) != 1:
        raise SystemExit("Не удалось обновить чёрный список. Сверьте рабочий [reception].")
    reception = reception.replace(blacklist_anchor, blacklist_anchor + blacklist_steps, 1)
    active = active[:start] + reception + active[end:]
skip_block = b"".join(skip_steps).replace(b"\n", separator)
if skip_block not in reception:
    start_events = list(re.finditer(
        rb"(?m)^[ \t]*same[ \t]*=>[ \t]*n,UserEvent\(SavtCall,Stage: start,[^\r\n]+\r?\n",
        reception,
    ))
    if b"SAVT_SKIP_BOT" in reception or len(start_events) != 1:
        raise SystemExit("Не удалось добавить пропуск бота. Сверьте рабочий [reception].")
    position = start + start_events[0].end()
    active = active[:position] + skip_block + active[position:]

start, end = context_bounds(active, "reception")
closed_step = re.compile(
    rb"(?m)^[ \t]*same[ \t]*=>[ \t]*n(?:\(closed\))?,ExecIf\([^\r\n]*"
    rb"Gosub\(voice-bot-pilot,s,1\(journal,_afterhours\)\)\)[ \t]*\r?$"
)
source_reception = source[source_start:source_end]
source_closed = closed_step.findall(source_reception)
reception = active[start:end]
active_closed = closed_step.findall(reception)
if len(source_closed) != 1 or len(active_closed) != 1:
    raise SystemExit("Не найдено условие запуска бота в нерабочее время в [reception].")
separator = b"\r\n" if b"\r\n" in reception else b"\n"
afterhours_steps = source_reception[
    source_reception.index(b" same => n(closed),Set(SAVT_AFTERHOURS_RECORDING=1)"):
    source_reception.index(source_closed[0])
].replace(b"\n", separator)
replacement = source_closed[0] + (b"\r" if separator == b"\r\n" else b"")
if afterhours_steps not in reception:
    if b"n(closed)," not in active_closed[0]:
        raise SystemExit("Не найдено начало нерабочего сценария в [reception].")
    answer = b" same => n(schedule),Answer()" + separator
    wait = b" same => n,Wait(1)" + separator
    open_step = b" same => n(open),Set(TRIES=0)" + separator
    if answer + wait in reception:
        if reception.count(open_step) != 1:
            raise SystemExit("Не найдено начало рабочего сценария в [reception].")
        reception = reception.replace(answer + wait, answer, 1)
        if open_step + wait not in reception:
            reception = reception.replace(open_step, open_step + wait, 1)
    replacement = afterhours_steps + replacement
active = active[:start] + closed_step.sub(lambda _: replacement, reception) + active[end:]

start, end = context_bounds(active, "leavemsg")
source_start, source_end = context_bounds(source, "leavemsg")
message = active[start:end]
separator = b"\r\n" if b"\r\n" in message else b"\n"
stop_recording = b"exten => s,1,StopMixMonitor()" + separator
stop_step = next(
    line for line in source[source_start:source_end].splitlines(keepends=True)
    if line.startswith(b"exten => s,1,") and b"StopMixMonitor()" in line
).replace(b"\n", separator)
if stop_step not in message:
    if message.count(stop_recording) != 1:
        raise SystemExit("Не найдена остановка записи перед голосовым сообщением в [leavemsg].")
    active = active[:start] + message.replace(stop_recording, stop_step, 1) + active[end:]

start, end = context_bounds(active, "sector")
sector = active[start:end]
source_start, source_end = context_bounds(source, "sector")
record_call = b"Gosub(sub-record-incoming,s,1(b))"
if record_call not in sector:
    lines = source[source_start:source_end].splitlines(keepends=True)
    new_step = next(line for line in lines if record_call in line)
    previous = re.compile(
        rb"(?m)^ same => n,Set\(REC=\$\{RECORDINGS\}/calls/[^\r\n]+\r?\n"
        rb" same => n,MixMonitor\(\$\{REC\}\.wav,br[^\r\n]+\r?\n"
        rb" same => n,UserEvent\(SavtRecording,[^\r\n]+\r?\n"
    )
    old_step = previous.search(sector)
    if old_step is None:
        raise SystemExit("В [sector] не найден прежний блок записи. Сверьте рабочий dialplan.")
    separator = b"\r\n" if b"\r\n" in sector else b"\n"
    comment = separator.join((
        " ; Запись: общий файл, клиент и сотрудник отдельно. Пишется только сам разговор".encode(),
        " ; (флаг b), без меню и музыки ожидания.".encode(),
        b"",
    ))
    before = sector[:old_step.start()].removesuffix(comment)
    active = active[:start] + before + new_step.replace(b"\n", separator) + (
        sector[old_step.end():] + active[end:]
    )

output_path.write_bytes(active)
PY

recording_provider=$(
  docker compose --profile local-stt config --format json local-stt |
    python3 -c '
import json
import sys

worker = json.load(sys.stdin)["services"]["local-stt"]
print(worker["environment"]["TELEPHONY_TRANSCRIPTION_PROVIDER"])
'
)
services=(app)
if [[ "$recording_provider" == local ]]; then
  services+=(local-stt)
fi
printf 'Обновляю контейнеры %s\n' "${services[*]}"
docker compose up -d --build --no-deps "${services[@]}"
docker compose exec -T app python -m app.services.voice_bot "/tmp/$phrase_dir" </dev/null
docker compose cp "app:/tmp/$phrase_dir/." "$work/" </dev/null

prompts="bot_question bot_feedback bot_question_afterhours bot_feedback_afterhours
bot_ask_question bot_reference_found bot_reference_unavailable bot_retry bot_retry_long bot_wait
bot_emergency bot_urgent_operator bot_no_answer bot_no_answer_afterhours
bot_hello bot_hearing bot_how_are_you bot_thanks bot_goodbye bot_fault_location bot_fault_symptom"
for prompt in $prompts; do
  if [[ ! -s "$work/$prompt.wav" ]]; then
    echo "Отсутствует $prompt.wav." >&2
    exit 1
  fi
done
install -d -o root -g asterisk -m 0755 "/var/lib/asterisk/phrases/$phrase_dir"
install -o root -g asterisk -m 0644 "$work"/bot_*.wav "/var/lib/asterisk/phrases/$phrase_dir/"
mkdir -p -- "$agi_dir"
install -o root -g asterisk -m 0755 asterisk/savt-voice-bot.py "$agi_dir/$agi_file"

echo 'Проверяю доступ Asterisk к голосовому API'
runuser -u asterisk -- python3 - <<'PY'
import base64
import io
import json
import wave
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path

secret = Path("/etc/asterisk/savt-voice-bot.secret").read_text(encoding="ascii").strip()
buffer = io.BytesIO()
with wave.open(buffer, "wb") as audio:
    audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
    audio.writeframes(bytes(320))
body = json.dumps({
    "audio": base64.b64encode(buffer.getvalue()).decode("ascii"),
    "prepare_question": True,
})
with closing(HTTPConnection("127.0.0.1", 8000, timeout=5)) as connection:
    connection.request(
        "POST", "/internal/telephony/voice-turn", body=body,
        headers={"Content-Type": "application/json", "X-Telephony-Secret": secret},
    )
    with connection.getresponse() as response:
        if response.status != 200:
            raise SystemExit(f"Голосовой API вернул HTTP {response.status}.")
        if json.load(response).get("status") != "repeat":
            raise SystemExit("Голосовой API не подтвердил проверочную реплику.")
PY

if ! cmp -s -- "$work/active" "$extensions"; then
  echo 'Рабочий dialplan изменился во время установки. Запустите обновление повторно.' >&2
  exit 1
fi
backup=$(mktemp "${extensions}.bak.XXXXXXXX")
cp -p -- "$extensions" "$backup"
mv -fT -- "$candidate" "$extensions"

if ! timeout 10s asterisk -rx 'dialplan reload' ||
   ! timeout 5s asterisk -rx 'dialplan show voice-bot-pilot' | grep -F "$agi_file" ||
   ! timeout 5s asterisk -rx 'dialplan show reception' | grep -F 'savt-skip-bot/' ||
   ! timeout 5s asterisk -rx 'dialplan show reception' | grep -F 'savt-blacklist/${SAVT_BLOCK_NUM}' ||
   ! timeout 5s asterisk -rx 'dialplan show reception' | grep -F '= "afterhours"' ||
   ! timeout 5s asterisk -rx 'dialplan show reception' | grep -F 'sub-record-incoming,s,1(,afterhours)' ||
   ! timeout 5s asterisk -rx 'dialplan show leavemsg' | grep -F 'SAVT_AFTERHOURS_RECORDING' ||
   ! timeout 5s asterisk -rx 'dialplan show sub-record-incoming' | grep -F 'MixMonitor(' ||
   ! timeout 5s asterisk -rx 'dialplan show sector' | grep -F 'Gosub(sub-record-incoming,s,1(b))'; then
  cp -p -- "$backup" "$candidate"
  mv -fT -- "$candidate" "$extensions"
  timeout 10s asterisk -rx 'dialplan reload'
  echo 'Проверка нового маршрута завершилась ошибкой. Восстановлен предыдущий dialplan.' >&2
  exit 1
fi

printf 'Голосовой бот установлен. Версия %s. Резервная копия %s\n' "$revision" "$backup"
