import argparse
import asyncio
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from hashlib import file_digest
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

MODEL_PATH = Path("/opt/silero/v5_cis_base_nostress.pt")
DEFAULT_VOICE = "ru_zhadyra"
_MODEL_SHA256 = "0405777e332906f0644e08a680f7cfdc2137ea864090079c1fdd30a43c1b8761"
_MODEL_SIZE = 91_685_438
_MODEL_URLS = (
    "https://models.silero.ai/models/tts/ru/v5_cis_base_nostress.pt",
    "https://huggingface.co/adeshkin/silero-models-v5-cis-base-nostress/resolve/"
    "5f1a14e56283816b18b77477fed9643884f29afb/v5_cis_base_nostress.pt",
)
_SAMPLE = "Вижу шкаф управления номер 25_125_2. Какой код ошибки показывает экран?"
_RATE = 8000
_MAX_FRAMES = _RATE * 125
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="silero")
log = logging.getLogger(__name__)


class SileroError(Exception):
    pass


def _check_model(path: Path) -> None:
    if path.stat().st_size != _MODEL_SIZE:
        raise SileroError("Неверный размер модели Silero")
    with path.open("rb") as model:
        if file_digest(model, "sha256").hexdigest() != _MODEL_SHA256:
            raise SileroError("Контрольная сумма модели Silero не совпала")


def _download(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        _check_model(path)
        return
    for url in _MODEL_URLS:
        target = NamedTemporaryFile(dir=path.parent, delete=False)
        temporary = Path(target.name)
        try:
            with target, urlopen(url, timeout=30) as response:
                while chunk := response.read(1024 * 1024):
                    if target.tell() + len(chunk) > _MODEL_SIZE:
                        raise SileroError("Неверный размер модели Silero")
                    target.write(chunk)
            _check_model(temporary)
            temporary.chmod(0o644)
            temporary.replace(path)
            return
        except (OSError, SileroError) as error:
            log.warning("Не удалось загрузить модель Silero из %s (%s)", url, error)
        finally:
            temporary.unlink(missing_ok=True)
    raise SileroError("Не удалось загрузить модель Silero")


def _spoken_text(text: str) -> str:
    from num2words import num2words

    text = re.sub(r"(?<=\d)_(?=\d)", ", ", text)
    text = re.sub(r"(?<=\d)-(?=\d)", " дефис ", text)
    text = re.sub(r"(?<=\d)/(?=\d)", " дробь ", text)
    text = re.sub(r"\b[EЕ](?=\s*[0-9])", "е ", text, flags=re.IGNORECASE)
    text = re.sub(r"\bSCADA\b", "скада", text, flags=re.IGNORECASE)

    def number(match: re.Match[str]) -> str:
        digits = match[0]
        if len(digits) > 1 and (digits.startswith("0") or len(digits) > 12):
            return " ".join(num2words(int(digit), lang="ru") for digit in digits)
        return num2words(int(digits), lang="ru")

    return re.sub(r"[0-9]+", number, text)


@lru_cache(maxsize=1)
def _load(path: Path):
    import torch
    from silero_stress import load_accentor

    _check_model(path)
    torch.set_num_threads(2)
    model = torch.package.PackageImporter(str(path)).load_pickle("tts_models", "model")
    model.to(torch.device("cpu"))
    return model, load_accentor()


def _synthesize(path: Path, voice: str, text: str, speed: float) -> bytes:
    from app.services.aiai import mono_wav

    try:
        import torch

        model, accent = _load(path)
        if voice not in model.speakers:
            raise SileroError("Голос TELEPHONY_SILERO_VOICE отсутствует в модели Silero")
        spoken = accent(_spoken_text(text))
        if speed != 1.0:
            rate = "fast" if speed > 1.0 else "slow"
            ssml = f'<speak><prosody rate="{rate}">{escape(spoken)}</prosody></speak>'
            inputs = {"ssml_text": ssml}
        else:
            inputs = {"text": spoken}
        with torch.inference_mode():
            audio = model.apply_tts(speaker=voice, sample_rate=_RATE, **inputs)
        if (
            audio.ndim != 1 or not 0 < audio.numel() < _MAX_FRAMES
            or not audio.isfinite().all() or audio.abs().max().item() < 1 / 32767
        ):
            raise SileroError("Silero вернул непригодное аудио")
        pcm = (audio.clamp(-1, 1) * 32767).round().numpy().astype("<i2")
        return mono_wav(pcm.tobytes(), rate=_RATE)
    except ImportError:
        raise SileroError("Для Silero нужен образ с зависимостями local-tts") from None
    except FileNotFoundError:
        raise SileroError("Файл модели Silero недоступен") from None
    except (OSError, RuntimeError, ValueError, AssertionError) as error:
        log.warning("Ошибка синтеза Silero (%s)", type(error).__name__)
        raise SileroError("Не удалось синтезировать ответ в Silero") from None


class SileroVoice:
    def __init__(self, path: Path, voice: str) -> None:
        self._path = path
        self._voice = voice

    async def synthesize(self, text: str, *, speed: float = 1.0) -> bytes:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _executor, _synthesize, self._path, self._voice, text, speed,
        )

    async def warm_up(self) -> None:
        try:
            await self.synthesize("Готова помочь.")
        except SileroError as error:
            log.warning("Локальный синтез речи недоступен: %s", error)
        else:
            log.info("Локальный синтез речи Silero готов, голос %s", self._voice)


def main() -> None:
    parser = argparse.ArgumentParser(description="Подготовка модели и проверка локального синтеза")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("download")
    sample = commands.add_parser("sample")
    sample.add_argument("output", type=Path)
    sample.add_argument("--text", default=_SAMPLE)
    args = parser.parse_args()
    try:
        if args.command == "download":
            _download(MODEL_PATH)
        else:
            from app.config import get_settings

            settings = get_settings()
            voice = SileroVoice(settings.silero_model_path, settings.silero_voice)
            audio = asyncio.run(voice.synthesize(args.text))
            args.output.write_bytes(audio)
    except (SileroError, OSError) as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
