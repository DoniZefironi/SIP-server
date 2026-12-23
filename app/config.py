import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AliasChoices, Field, PositiveInt, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy.engine import URL

from app.services.local_synthesis import DEFAULT_VOICE, MODEL_PATH

type CloudSpeechProvider = Literal["speechkit", "aiai"]
type VoiceTTSProvider = Literal["speechkit", "aiai", "silero"]
type TranscriptionProvider = Literal["off", "speechkit", "aiai", "local", "vibecode"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="TELEPHONY_", extra="ignore")

    log_level: str = "INFO"
    auth_secure_cookies: bool = True

    db_host: str = "127.0.0.1"
    db_port: int = 5432
    db_name: str = "telephony"
    db_user: str = "telephony"
    db_password: str = ""

    ami_enabled: bool = True
    ami_host: str = "127.0.0.1"
    ami_port: int = 5038
    ami_username: str = "telephony"
    ami_secret: str = ""
    ami_reconnect_delay: float = 5.0
    ami_ping_interval: float = 20.0

    # Записи разговоров и сообщения (их пишет Asterisk, сервис читает и чистит).
    recordings_dir: Path = Path("/srv/recordings")
    recordings_retention_days: int = 365
    events_retention_days: int = 90
    maintenance_enabled: bool = True
    maintenance_interval: float = 3600.0
    recording_queue_enabled: bool = True
    speech_provider: CloudSpeechProvider = "speechkit"
    voice_tts_provider: VoiceTTSProvider | None = None
    voice_stt_provider: Literal["speechkit", "aiai", "vibecode"] | None = None
    silero_model_path: Path = MODEL_PATH
    silero_voice: str = DEFAULT_VOICE
    speechkit_enabled: bool = False
    speechkit_api_key: SecretStr = SecretStr("")
    transcription_provider: TranscriptionProvider | None = None
    local_stt_model: str = "small"
    local_stt_vad_enabled: bool = True
    local_stt_vad_threshold: float = Field(default=0.35, ge=0.05, le=0.95)
    local_stt_normalize_audio: bool = True
    local_stt_beam_size: int = Field(default=5, ge=1, le=10)
    summary_provider: Literal["yandex", "aiai", "vibecode"] = "yandex"
    yandexgpt_enabled: bool = False
    yandexgpt_folder_id: str = ""
    yandexgpt_api_key: SecretStr = SecretStr("")
    aiai_api_key: SecretStr = SecretStr("")
    aiai_base_url: str = "https://api.aiai.by/v1"
    aiai_model: str = "gemini-2.5-flash-lite"
    aiai_voice_stt_model: str = "nova-3"
    aiai_recording_stt_model: str = "whisper-1"
    aiai_tts_model: str = "eleven-flash-v2.5"
    aiai_tts_voice: str = "lily"
    vibecode_api_key: SecretStr = SecretStr("")
    vibecode_summary_model: str = "bitrix/bitrixgpt-5.5"
    vibecode_stt_model: str = "bitrix/bitrixgpt-5.6-transcribe"
    bitrix_enabled: bool = False
    bitrix_test_call_id: PositiveInt | None = Field(
        default=None,
        validation_alias=AliasChoices("TELEPHONY_BITRIX_TEST_CALL_ID", "TELEPHONY_PROCESS_CALL_ID"),
    )
    bitrix_directory_enabled: bool = False
    bitrix_department_ids: tuple[int, ...] = (91, 69, 25, 27, 23)
    bitrix_contacts_enabled: bool = True
    bitrix_webhook_url: SecretStr = SecretStr("")
    bitrix_bot_id: PositiveInt | None = None
    bitrix_bot_token: SecretStr = SecretStr("")
    bitrix_crm_write_webhook_url: SecretStr = SecretStr("")
    bitrix_deal_code_field: str = "UF_CRM_1730705809359"
    bitrix_sector_recipients: dict[int, int] = {}
    bitrix_default_recipient: int | None = None
    monitoring_enabled: bool = True
    monitoring_interval: float = Field(default=120.0, ge=10.0)
    sip_trunk_endpoints: Annotated[tuple[str, ...], NoDecode] = ()
    telegram_bot_token: SecretStr = SecretStr("")
    telegram_alert_chat_id: str = ""
    disk_alert_threshold_percent: float = Field(default=85.0, ge=50.0, le=99.0)
    savtassist_base_url: str = "https://helper.savt.by"
    savtassist_api_secret: SecretStr = SecretStr("")
    sector_names: dict[int, str] = {
        1: "Коммерческий",
        2: "Наладка",
        3: "Разработка ПО",
        4: "Проектирование",
        5: "Бухгалтерия",
    }
    sector_numbers: dict[int, str] = {}
    employee_names: dict[str, str] = {}

    @field_validator("bitrix_test_call_id", mode="before")
    @classmethod
    def _empty_call_id(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("sip_trunk_endpoints", mode="before")
    @classmethod
    def _parse_sip_trunk_endpoints(cls, value: object) -> object:
        if value is None:
            return ()
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return ()
            if raw.startswith("["):
                parsed = json.loads(raw)
                if not isinstance(parsed, list):
                    raise ValueError("sip_trunk_endpoints должен быть списком")
                return tuple(str(item).strip() for item in parsed if str(item).strip())
            return tuple(part.strip() for part in raw.split(",") if part.strip())
        if isinstance(value, (list, tuple, set)):
            return tuple(str(item).strip() for item in value if str(item).strip())
        return value

    @property
    def recording_transcription_provider(self) -> TranscriptionProvider:
        if self.transcription_provider is not None:
            return self.transcription_provider
        if self.speech_provider == "aiai":
            return "aiai"
        return "speechkit" if self.speechkit_enabled else "off"

    @property
    def database_url(self) -> URL:
        return URL.create(
            "postgresql+asyncpg",
            username=self.db_user,
            password=self.db_password,
            host=self.db_host,
            port=self.db_port,
            database=self.db_name,
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
