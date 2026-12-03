FROM python:3.13-slim AS app

COPY --from=ghcr.io/astral-sh/uv:0.12.2 /uv /bin/uv

ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Зависимости отдельным слоем: при правке кода они не переустанавливаются.
COPY pyproject.toml uv.lock ./
ARG VOICE_TTS_PROVIDER
RUN if [ "$VOICE_TTS_PROVIDER" = silero ]; then \
      uv sync --frozen --no-dev --extra local-tts; \
    else \
      uv sync --frozen --no-dev; \
    fi

COPY app/services/local_synthesis.py /tmp/local_synthesis.py
RUN if [ "$VOICE_TTS_PROVIDER" = silero ]; then \
      python /tmp/local_synthesis.py download; \
    fi

COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app

RUN useradd --system --no-create-home telephony
USER telephony

# Сначала обновляем схему базы, потом запускаем сервис. Один процесс: второй дублировал бы
# подключение к станции и писал бы каждое событие дважды.
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:app --host 127.0.0.1 --port 8000"]

FROM app AS local-stt
USER root
RUN uv sync --frozen --no-dev --extra local-stt \
    && install -d -o telephony -g telephony /models
ENV HF_HOME=/models HF_HUB_DISABLE_TELEMETRY=1
USER telephony
CMD ["python", "-m", "app.services.local_transcription", "run"]

FROM app AS default-app
