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
trap 'rm -f -- "$candidate" "$work"/bot_*.wav; rmdir -- "$work"' EXIT

agi_file="savt-voice-bot-$revision.py"
phrase_dir="savt-voice-$revision"

# Деплоим полный extensions.conf из репозитория, подставляя версионированные пути AGI и фраз.
python3 - asterisk/extensions.conf "$candidate" "$agi_file" "$phrase_dir" <<'PY'
import sys
from pathlib import Path

source_path, output_path = Path(sys.argv[1]), Path(sys.argv[2])
agi_file, phrase_dir = (value.encode("ascii") for value in sys.argv[3:])
source = source_path.read_bytes().replace(b"\r\n", b"\n")
invocation = b"EAGI(savt-voice-bot.py,${PHRASES}"
if source.count(invocation) != 1:
    raise SystemExit("В asterisk/extensions.conf не найден вызов голосового AGI.")
leave_prompt = b"${PHRASES}/bot_leave_message"
if source.count(leave_prompt) < 1:
    raise SystemExit("В asterisk/extensions.conf не найден промпт bot_leave_message.")
rendered = source.replace(invocation, b"EAGI(" + agi_file + b",${PHRASES}/" + phrase_dir, 1)
rendered = rendered.replace(leave_prompt, b"${PHRASES}/" + phrase_dir + b"/bot_leave_message")
output_path.write_bytes(rendered)
PY
chown root:asterisk "$candidate"
chmod 0640 "$candidate"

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
bot_ask_question bot_ask_reference_digits bot_suggest_reference bot_suggest_reference_afterhours
bot_reference_found bot_reference_unavailable bot_retry bot_retry_long bot_wait bot_leave_message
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

backup=$(mktemp "${extensions}.bak.XXXXXXXX")
cp -p -- "$extensions" "$backup"
mv -fT -- "$candidate" "$extensions"

if ! timeout 10s asterisk -rx 'dialplan reload' ||
   ! timeout 5s asterisk -rx 'dialplan show voice-bot-pilot' | grep -F "$agi_file" ||
   ! timeout 5s asterisk -rx 'dialplan show afterhours-menu' | grep -F 'voice-bot-pilot' ||
   ! timeout 5s asterisk -rx 'dialplan show reception' | grep -F 'savt-skip-bot/' ||
   ! timeout 5s asterisk -rx 'dialplan show reception' | grep -F 'savt-blacklist/${SAVT_BLOCK_NUM}' ||
   ! timeout 5s asterisk -rx 'dialplan show sector' | grep -F 'DEPARTMENT_BOT' ||
   ! timeout 5s asterisk -rx 'dialplan show sub-record-incoming' | grep -F 'MixMonitor('; then
  cp -p -- "$backup" "$candidate"
  mv -fT -- "$candidate" "$extensions"
  timeout 10s asterisk -rx 'dialplan reload'
  echo 'Проверка нового маршрута завершилась ошибкой. Восстановлен предыдущий dialplan.' >&2
  exit 1
fi

printf 'Голосовой бот и dialplan установлены. Версия %s. Резервная копия %s\n' "$revision" "$backup"
