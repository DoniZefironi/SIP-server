#!/usr/bin/env bash
set -euo pipefail

# В копиях содержатся телефоны, расшифровки, хеши паролей и секреты Asterisk:
# права только для владельца.
umask 077

PROJECT_DIR="${BACKUP_PROJECT_DIR:-$(cd -- "$(dirname -- "$0")/.." && pwd)}"
BACKUP_DIR="${BACKUP_DIR:-${PROJECT_DIR}/backups}"
KEEP_COUNT="${BACKUP_KEEP_COUNT:-14}"
MAX_AGE_HOURS="${BACKUP_MAX_AGE_HOURS:-36}"
DB_USER="${TELEPHONY_DB_USER:-telephony}"
DB_NAME="${TELEPHONY_DB_NAME:-telephony}"
ASTDB_PATH="${BACKUP_ASTDB_PATH:-/var/lib/asterisk/astdb.sqlite3}"
ASTERISK_ETC="${BACKUP_ASTERISK_ETC:-/etc/asterisk}"

log() {
  printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"
}

check_latest() {
  latest=$(ls -1t "${BACKUP_DIR}"/telephony_backup_*.tar.gz 2>/dev/null | head -n 1 || true)
  if [[ -z "$latest" ]]; then
    log "ОШИБКА: в ${BACKUP_DIR} не найдено ни одной резервной копии" >&2
    exit 1
  fi
  if ! tar -tzf "$latest" >/dev/null 2>&1; then
    log "ОШИБКА: архив повреждён: ${latest}" >&2
    exit 1
  fi
  now=$(date +%s)
  mtime=$(stat -c %Y "$latest" 2>/dev/null || stat -f %m "$latest")
  age_hours=$(( (now - mtime) / 3600 ))
  if (( age_hours > MAX_AGE_HOURS )); then
    log "ОШИБКА: последняя копия устарела (${age_hours} ч > ${MAX_AGE_HOURS} ч): ${latest}" >&2
    exit 1
  fi
  log "OK: ${latest} (возраст ${age_hours} ч, размер $(du -sh "$latest" | cut -f1))"
}

if [[ "${1:-}" == "--check" ]]; then
  check_latest
  exit 0
fi

cd -- "$PROJECT_DIR"
mkdir -p -- "$BACKUP_DIR"
chmod 700 -- "$BACKUP_DIR"

timestamp=$(date '+%Y-%m-%d_%H-%M-%S')
archive="${BACKUP_DIR}/telephony_backup_${timestamp}.tar.gz"
part="${archive}.part"
stage=$(mktemp -d "${BACKUP_DIR}/.stage.XXXXXX")
trap 'rm -rf -- "$stage" "$part"' EXIT

log "Запуск резервного копирования → ${archive}"

# 1. Дамп PostgreSQL (через сервис db из docker-compose.yml).
if ! docker compose exec -T db pg_dump -U "$DB_USER" "$DB_NAME" | gzip > "${stage}/postgres.sql.gz"; then
  log "ОШИБКА: pg_dump завершился с ошибкой" >&2
  exit 1
fi
if [[ ! -s "${stage}/postgres.sql.gz" ]] || ! gzip -t "${stage}/postgres.sql.gz"; then
  log "ОШИБКА: дамп PostgreSQL пустой или повреждён" >&2
  exit 1
fi

# 2. Копия AstDB (маршруты отделов, настройки АТС, праздники, чёрный список, skip-bot).
if [[ -r "$ASTDB_PATH" ]]; then
  if command -v sqlite3 >/dev/null 2>&1; then
    sqlite3 "$ASTDB_PATH" ".backup '${stage}/astdb.sqlite3'"
  else
    cp -p -- "$ASTDB_PATH" "${stage}/astdb.sqlite3"
  fi
elif command -v asterisk >/dev/null 2>&1; then
  {
    for family in savt savt-holiday savt-blacklist savt-skip-bot; do
      echo "=== ${family} ==="
      timeout 10s asterisk -rx "database show ${family}" || true
    done
  } > "${stage}/astdb.txt"
else
  log "Предупреждение: AstDB недоступна (${ASTDB_PATH}), сохраняю только PostgreSQL"
fi

# 3. Снимок конфигов Asterisk (если есть права чтения).
if [[ -d "$ASTERISK_ETC" && -r "$ASTERISK_ETC" ]]; then
  tar -czf "${stage}/asterisk_etc.tar.gz" -C "$(dirname -- "$ASTERISK_ETC")" "$(basename -- "$ASTERISK_ETC")"
fi

tar -czf "$part" -C "$stage" .
if ! tar -tzf "$part" >/dev/null 2>&1; then
  log "ОШИБКА: итоговый архив не прошёл проверку целостности" >&2
  exit 1
fi
mv -f -- "$part" "$archive"
log "Готово. Размер: $(du -sh "$archive" | cut -f1)"

# Ротация старых копий.
mapfile -t backups < <(ls -1t "${BACKUP_DIR}"/telephony_backup_*.tar.gz 2>/dev/null || true)
total=${#backups[@]}
if (( total > KEEP_COUNT )); then
  for old in "${backups[@]:KEEP_COUNT}"; do
    rm -f -- "$old"
  done
  log "Удалено старых копий: $(( total - KEEP_COUNT ))"
fi
log "Сохранено копий: $(( total < KEEP_COUNT ? total : KEEP_COUNT ))/${KEEP_COUNT}"
