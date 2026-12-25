import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, Iterable, Optional


DEFAULT_TRANSLATION_PROVIDER = "opencode"
LLM_TRANSLATION_PROVIDERS = {
    "opencode",
    "opencode-go",
    "llm",
    "openai",
    "openai-compatible",
    "gemini",
}
SUPPORTED_TRANSLATION_PROVIDERS = LLM_TRANSLATION_PROVIDERS | {"argos"}


@dataclass(frozen=True)
class GlobalTranslationSettings:
    gemini_batch_window_ms: int
    gemini_batch_max_size: int


@dataclass(frozen=True)
class GuildTranslationSettings:
    guild_id: int
    source_channel_id: Optional[int] = None
    mirror_channel_id: Optional[int] = None
    source_lang: str = "en"
    mirror_lang: str = "fr"
    providers: Dict[str, str] = field(default_factory=dict)
    auto_rewrite_enabled: bool = False
    auto_rewrite_threshold: int = 25
    llm_extra_instructions: str = ""

    @property
    def configured(self) -> bool:
        return bool(
            self.source_channel_id
            and self.mirror_channel_id
            and self.source_lang
            and self.mirror_lang
            and self.provider_for(self.source_lang, self.mirror_lang, "")
            in SUPPORTED_TRANSLATION_PROVIDERS
            and self.provider_for(self.mirror_lang, self.source_lang, "")
            in SUPPORTED_TRANSLATION_PROVIDERS
        )

    def provider_for(
        self,
        source: str,
        target: str,
        default: str = DEFAULT_TRANSLATION_PROVIDER,
    ) -> str:
        return self.providers.get(
            direction_key(source, target),
            default,
        ).strip().casefold()


class TranslationSettingsStore:
    def __init__(
        self,
        path: Path,
        *,
        default_batch_window_ms: int = 2000,
        default_batch_max_size: int = 10,
    ):
        self.path = Path(path)
        self.default_batch_window_ms = default_batch_window_ms
        self.default_batch_max_size = default_batch_max_size

    def load_all(self) -> Dict[int, GuildTranslationSettings]:
        data = self._read_data()

        settings = {}
        for guild_id, raw_settings in (data.get("guilds") or {}).items():
            try:
                setting = self._setting_from_data(int(guild_id), raw_settings)
            except (TypeError, ValueError):
                continue
            settings[setting.guild_id] = setting
        return settings

    def get_global(self) -> GlobalTranslationSettings:
        global_settings = self._read_data().get("global") or {}
        translation = global_settings.get("translation") or {}
        return GlobalTranslationSettings(
            gemini_batch_window_ms=clamp_int(
                translation.get("gemini_batch_window_ms"),
                minimum=0,
                maximum=10000,
                default=self.default_batch_window_ms,
            ),
            gemini_batch_max_size=clamp_int(
                translation.get("gemini_batch_max_size"),
                minimum=1,
                maximum=50,
                default=self.default_batch_max_size,
            ),
        )

    def save_global(self, settings: GlobalTranslationSettings) -> None:
        data = self._read_data()
        global_settings = data.setdefault("global", {})
        global_settings["translation"] = asdict(settings)
        self._write_data(data)

    def get(self, guild_id: int) -> GuildTranslationSettings:
        return self.load_all().get(
            int(guild_id),
            GuildTranslationSettings(guild_id=int(guild_id)),
        )

    def save(self, setting: GuildTranslationSettings) -> None:
        settings = self.load_all()
        settings[setting.guild_id] = setting
        self.save_all(settings.values())

    def save_all(self, settings: Iterable[GuildTranslationSettings]) -> None:
        data = self._read_data()
        data["version"] = 1
        data["guilds"] = {
            str(setting.guild_id): self._setting_to_data(setting)
            for setting in settings
        }
        self._write_data(data)

    def _read_data(self) -> dict:
        if not self.path.exists():
            return {"version": 1, "guilds": {}}

        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"version": 1, "guilds": {}}

        if not isinstance(data, dict):
            return {"version": 1, "guilds": {}}
        data.setdefault("version", 1)
        data.setdefault("guilds", {})
        return data

    def _write_data(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    @staticmethod
    def _setting_from_data(guild_id: int, data: dict) -> GuildTranslationSettings:
        return GuildTranslationSettings(
            guild_id=guild_id,
            source_channel_id=optional_int(data.get("source_channel_id")),
            mirror_channel_id=optional_int(data.get("mirror_channel_id")),
            source_lang=str(data.get("source_lang") or "en").strip().casefold(),
            mirror_lang=str(data.get("mirror_lang") or "fr").strip().casefold(),
            providers={
                str(key).strip().casefold(): str(value).strip().casefold()
                for key, value in (data.get("providers") or {}).items()
                if str(key).strip() and str(value).strip()
            },
            auto_rewrite_enabled=bool(data.get("auto_rewrite_enabled", False)),
            auto_rewrite_threshold=clamp_score(data.get("auto_rewrite_threshold", 25)),
            llm_extra_instructions=str(data.get("llm_extra_instructions") or ""),
        )

    @staticmethod
    def _setting_to_data(setting: GuildTranslationSettings) -> dict:
        data = asdict(setting)
        data.pop("guild_id", None)
        return data


def direction_key(source: str, target: str) -> str:
    return f"{source.strip().casefold()}->{target.strip().casefold()}"


def optional_int(value):
    if value in {None, ""}:
        return None
    return int(value)


def clamp_score(value) -> int:
    try:
        score = int(value)
    except (TypeError, ValueError):
        score = 25
    return max(0, min(score, 100))


def clamp_int(value, *, minimum: int, maximum: int, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(parsed, maximum))
