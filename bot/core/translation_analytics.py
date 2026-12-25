import logging
import re
import sqlite3
import threading
import time
import uuid
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional, Tuple

from bot.core.privacy import PLACEHOLDER_RE, PrivacyRedactor


log = logging.getLogger(__name__)

CUSTOM_EMOJI_RE = re.compile(r"<a?:([A-Za-z0-9_~]+):\d+>")
URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
MENTION_RE = re.compile(r"<[@#@&]!?&?\d+>|<[@#@&]?\d+>")
EMOJI_RE = re.compile(
    r"(?:"
    r"[\U0001F1E6-\U0001F1FF]{2}"
    r"|[0-9#*]\uFE0F?\u20E3"
    r"|(?:"
    r"[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U00002190-\U000021FF"
    r"\U00002B00-\U00002BFF]"
    r"(?:\uFE0F|\U0001F3FB-\U0001F3FF)?"
    r"(?:\u200D[\U0001F000-\U0001FAFF\U00002600-\U000027BF]"
    r"(?:\uFE0F|\U0001F3FB-\U0001F3FF)?)*"
    r")"
    r")"
)
WORD_RE = re.compile(r"[^\W\d_]+(?:['\u2019-][^\W\d_]+)*", re.UNICODE)

STOPWORDS = {
    # English
    "a", "about", "above", "after", "again", "all", "am", "an", "and", "any",
    "are", "as", "at", "be", "because", "been", "before", "being", "below",
    "between", "both", "but", "by", "can", "could", "did", "do", "does",
    "doing", "down", "during", "each", "few", "for", "from", "further", "had",
    "has", "have", "having", "he", "her", "here", "hers", "herself", "him",
    "himself", "his", "how", "i", "if", "in", "into", "is", "it", "its",
    "itself", "just", "me", "more", "most", "my", "myself", "no", "nor",
    "not", "now", "of", "off", "on", "once", "only", "or", "other", "our",
    "ours", "ourselves", "out", "over", "own", "same", "she", "should", "so",
    "some", "such", "than", "that", "the", "their", "theirs", "them",
    "themselves", "then", "there", "these", "they", "this", "those", "through",
    "to", "too", "under", "until", "up", "very", "was", "we", "were", "what",
    "when", "where", "which", "while", "who", "whom", "why", "will", "with",
    "would", "you", "your", "yours", "yourself", "yourselves",
    # French
    "au", "aux", "avec", "ce", "ces", "dans", "de", "des", "du", "elle", "en",
    "es", "est", "et", "eux", "il", "ils", "je", "la", "le", "les", "leur",
    "leurs", "lui", "ma", "mais", "me", "mes", "moi", "mon", "ne", "nos",
    "notre", "nous", "on", "ou", "par", "pas", "pour", "qu", "que", "qui",
    "sa", "se", "ses", "son", "sont", "sur", "ta", "te", "tes", "toi", "ton",
    "tu", "un", "une", "vos", "votre", "vous", "y", "à", "été", "être",
}

TOPIC_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "technology": (
        "ai", "llm", "code", "coding", "program", "programming", "software",
        "computer", "app", "website", "internet", "server", "python",
        "javascript", "api", "database", "linux", "windows", "discord", "bot",
        "model", "algorithm", "tech", "github", "deploy", "bug", "debug",
        "cloud", "data", "machine learning", "chatgpt", "openai", "deepseek",
    ),
    "gaming": (
        "game", "gaming", "gamer", "league", "valorant", "minecraft", "steam",
        "xbox", "playstation", "ps5", "nintendo", "ranked", "champion",
        "yordle", "fps", "mmo", "boss", "quest", "raid", "stream", "esports",
    ),
    "music": (
        "music", "song", "songs", "album", "band", "singer", "playlist",
        "spotify", "concert", "guitar", "piano", "rap", "pop", "rock",
        "listen", "track", "beat", "lyrics", "youtube",
    ),
    "food": (
        "food", "eat", "eating", "dinner", "lunch", "breakfast", "cook",
        "cooking", "recipe", "restaurant", "pizza", "coffee", "tea", "beer",
        "drink", "hungry", "meal", "snack", "kitchen", "bake",
    ),
    "work_school": (
        "work", "job", "office", "meeting", "project", "deadline", "boss",
        "coworker", "client", "email", "interview", "resume", "career",
        "school", "class", "homework", "exam", "study", "university",
        "college", "teacher", "student",
    ),
    "travel": (
        "travel", "trip", "flight", "airport", "hotel", "vacation", "holiday",
        "city", "country", "train", "bus", "drive", "driving", "road", "map",
        "visit", "abroad", "passport",
    ),
    "health": (
        "health", "doctor", "hospital", "sick", "pain", "tired", "sleep",
        "workout", "gym", "exercise", "diet", "mental", "anxiety", "stress",
        "medicine", "injury", "running",
    ),
    "sports": (
        "sport", "football", "soccer", "basketball", "baseball", "tennis",
        "hockey", "team", "match", "score", "goal", "tournament", "athlete",
    ),
    "entertainment": (
        "movie", "film", "show", "series", "anime", "book", "reading",
        "watch", "watching", "netflix", "episode", "actor", "actress",
        "character", "story", "novel", "tv", "cartoon", "video", "meme",
    ),
    "news_politics": (
        "news", "politics", "political", "government", "election", "president",
        "law", "policy", "war", "protest", "vote", "economy", "inflation",
        "tax", "minister", "parliament",
    ),
    "social": (
        "friend", "friends", "family", "mom", "dad", "brother", "sister",
        "girlfriend", "boyfriend", "wife", "husband", "relationship", "date",
        "party", "hangout", "chat", "talk", "love", "miss", "birthday",
        "wedding",
    ),
    "shopping": (
        "buy", "buying", "bought", "price", "cost", "money", "cheap",
        "expensive", "store", "shop", "shopping", "order", "amazon", "sale",
        "discount", "pay", "payment", "budget", "dollar", "euro",
    ),
    "language": (
        "translate", "translation", "english", "french", "language", "word",
        "grammar", "sentence", "meaning", "spelling", "speak", "learn",
        "vocabulary", "pronunciation",
    ),
    "daily_life": (
        "home", "house", "room", "clean", "laundry", "weather", "rain",
        "sunny", "cold", "hot", "morning", "night", "today", "tomorrow",
        "weekend", "commute", "traffic", "shower",
    ),
}


@dataclass(frozen=True)
class TextAnalysis:
    word_counts: Dict[str, int] = field(default_factory=dict)
    topics: Tuple[str, ...] = ()
    emojis: Dict[str, int] = field(default_factory=dict)
    word_count: int = 0
    char_count: int = 0


def strip_non_language_tokens(text: str) -> str:
    cleaned = URL_RE.sub(" ", str(text or ""))
    cleaned = CUSTOM_EMOJI_RE.sub(" ", cleaned)
    cleaned = MENTION_RE.sub(" ", cleaned)
    cleaned = PLACEHOLDER_RE.sub(" ", cleaned)
    return cleaned


def tokenize_words(text: str, *, include_stopwords: bool = True) -> Tuple[str, ...]:
    tokens = []
    for raw_token in WORD_RE.findall(strip_non_language_tokens(text)):
        token = raw_token.casefold().strip("'\u2019-")
        if len(token) < 2 and token not in {"a", "i", "y"}:
            continue
        if not include_stopwords and token in STOPWORDS:
            continue
        tokens.append(token)
    return tuple(tokens)


def extract_words(text: str) -> Counter:
    return Counter(tokenize_words(text, include_stopwords=False))


def extract_topics(text: str) -> Tuple[str, ...]:
    cleaned = strip_non_language_tokens(text).casefold()
    tokens = set(WORD_RE.findall(cleaned))
    normalized = re.sub(r"\s+", " ", cleaned)
    padded_text = f" {normalized} "
    matched_topics = []
    for topic, keywords in TOPIC_KEYWORDS.items():
        for keyword in keywords:
            if " " in keyword:
                if f" {keyword} " in padded_text:
                    matched_topics.append(topic)
                    break
            elif keyword in tokens:
                matched_topics.append(topic)
                break
    return tuple(matched_topics)


def extract_emojis(text: str) -> Counter:
    source = str(text or "")
    emojis = [f":{match.group(1)}:" for match in CUSTOM_EMOJI_RE.finditer(source)]
    without_custom = CUSTOM_EMOJI_RE.sub(" ", source)
    emojis.extend(EMOJI_RE.findall(without_custom))
    return Counter(emojis)


def analyze_text(text: str) -> TextAnalysis:
    source = str(text or "")
    all_words = tokenize_words(source, include_stopwords=True)
    meaningful_words = extract_words(source)
    return TextAnalysis(
        word_counts=dict(meaningful_words),
        topics=extract_topics(source),
        emojis=dict(extract_emojis(source)),
        word_count=len(all_words),
        char_count=len(source),
    )


class TranslationAnalytics:
    """Persistent analyzer for the translation flow and API cost telemetry."""

    # New provider requests live in api_requests. Rows written before that
    # table existed remain readable through the legacy translation_events
    # allocation fields, so old databases keep working without double counting.
    _API_CALL_ROWS_CTE = """
        WITH api_call_rows AS (
            SELECT
                created_at, guild_id, source_lang, target_lang, provider, model,
                1.0 AS api_calls,
                batch_size AS batch_messages,
                input_tokens, output_tokens, reasoning_tokens, cached_tokens,
                total_tokens, cost, list_cost, allowance, latency_seconds
            FROM api_requests
            UNION ALL
            SELECT
                created_at, guild_id, source_lang, target_lang, provider, model,
                api_call_share AS api_calls,
                batch_size * api_call_share AS batch_messages,
                input_tokens, output_tokens, reasoning_tokens, cached_tokens,
                total_tokens, cost, list_cost, allowance, latency_seconds
            FROM translation_events
            WHERE api_called = 1 AND api_request_id IS NULL
        )
    """

    def __init__(self, path, *, redactor: Optional[PrivacyRedactor] = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.redactor = redactor or PrivacyRedactor()
        self._lock = threading.Lock()
        self._initialize()

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=5)
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def _initialize(self) -> None:
        with self._lock, closing(self._connect()) as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS translation_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    guild_id TEXT NOT NULL DEFAULT '',
                    channel_id TEXT NOT NULL DEFAULT '',
                    source_lang TEXT NOT NULL DEFAULT '',
                    target_lang TEXT NOT NULL DEFAULT '',
                    provider TEXT NOT NULL DEFAULT '',
                    was_translated INTEGER NOT NULL DEFAULT 1,
                    word_count INTEGER NOT NULL DEFAULT 0,
                    char_count INTEGER NOT NULL DEFAULT 0,
                    translated_word_count INTEGER NOT NULL DEFAULT 0,
                    translated_char_count INTEGER NOT NULL DEFAULT 0,
                    cache_hit INTEGER NOT NULL DEFAULT 0,
                    api_called INTEGER NOT NULL DEFAULT 0,
                    api_call_share REAL NOT NULL DEFAULT 0,
                    api_request_id INTEGER,
                    batch_size INTEGER NOT NULL DEFAULT 1,
                    model TEXT NOT NULL DEFAULT '',
                    input_tokens REAL NOT NULL DEFAULT 0,
                    output_tokens REAL NOT NULL DEFAULT 0,
                    reasoning_tokens REAL NOT NULL DEFAULT 0,
                    cached_tokens REAL NOT NULL DEFAULT 0,
                    total_tokens REAL NOT NULL DEFAULT 0,
                    cost REAL NOT NULL DEFAULT 0,
                    list_cost REAL NOT NULL DEFAULT 0,
                    allowance REAL NOT NULL DEFAULT 0,
                    latency_seconds REAL NOT NULL DEFAULT 0,
                    redaction_count INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_translation_events_guild
                    ON translation_events (guild_id);
                CREATE INDEX IF NOT EXISTS idx_translation_events_created
                    ON translation_events (created_at);

                CREATE TABLE IF NOT EXISTS api_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_key TEXT NOT NULL UNIQUE,
                    created_at REAL NOT NULL,
                    guild_id TEXT NOT NULL DEFAULT '',
                    source_lang TEXT NOT NULL DEFAULT '',
                    target_lang TEXT NOT NULL DEFAULT '',
                    provider TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    batch_size INTEGER NOT NULL DEFAULT 1,
                    input_tokens REAL NOT NULL DEFAULT 0,
                    output_tokens REAL NOT NULL DEFAULT 0,
                    reasoning_tokens REAL NOT NULL DEFAULT 0,
                    cached_tokens REAL NOT NULL DEFAULT 0,
                    total_tokens REAL NOT NULL DEFAULT 0,
                    cost REAL NOT NULL DEFAULT 0,
                    list_cost REAL NOT NULL DEFAULT 0,
                    allowance REAL NOT NULL DEFAULT 0,
                    latency_seconds REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_api_requests_created
                    ON api_requests (created_at);
                CREATE INDEX IF NOT EXISTS idx_api_requests_guild
                    ON api_requests (guild_id);

                CREATE TABLE IF NOT EXISTS word_counts (
                    guild_id TEXT NOT NULL DEFAULT '',
                    word TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (guild_id, word)
                );

                CREATE TABLE IF NOT EXISTS topic_counts (
                    guild_id TEXT NOT NULL DEFAULT '',
                    topic TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (guild_id, topic)
                );

                CREATE TABLE IF NOT EXISTS emoji_counts (
                    guild_id TEXT NOT NULL DEFAULT '',
                    emoji TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (guild_id, emoji)
                );

                CREATE TABLE IF NOT EXISTS redaction_counts (
                    guild_id TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (guild_id, category)
                );
                """
            )
            self._migrate_event_columns(connection)
            connection.commit()

    @staticmethod
    def _migrate_event_columns(connection) -> None:
        existing = {
            row[1]
            for row in connection.execute("PRAGMA table_info(translation_events)")
        }
        columns = {
            "translated_word_count": "INTEGER NOT NULL DEFAULT 0",
            "translated_char_count": "INTEGER NOT NULL DEFAULT 0",
            "cache_hit": "INTEGER NOT NULL DEFAULT 0",
            "api_called": "INTEGER NOT NULL DEFAULT 0",
            "api_call_share": "REAL NOT NULL DEFAULT 0",
            "api_request_id": "INTEGER",
            "batch_size": "INTEGER NOT NULL DEFAULT 1",
            "model": "TEXT NOT NULL DEFAULT ''",
            "input_tokens": "REAL NOT NULL DEFAULT 0",
            "output_tokens": "REAL NOT NULL DEFAULT 0",
            "reasoning_tokens": "REAL NOT NULL DEFAULT 0",
            "cached_tokens": "REAL NOT NULL DEFAULT 0",
            "total_tokens": "REAL NOT NULL DEFAULT 0",
            "cost": "REAL NOT NULL DEFAULT 0",
            "list_cost": "REAL NOT NULL DEFAULT 0",
            "allowance": "REAL NOT NULL DEFAULT 0",
            "latency_seconds": "REAL NOT NULL DEFAULT 0",
            "redaction_count": "INTEGER NOT NULL DEFAULT 0",
        }
        for column, definition in columns.items():
            if column not in existing:
                connection.execute(
                    f"ALTER TABLE translation_events "
                    f"ADD COLUMN {column} {definition}"
                )

    def record_translation(
        self,
        *,
        source_text: str,
        translated_text: str = "",
        source_lang: str = "",
        target_lang: str = "",
        provider: str = "",
        guild_id=None,
        channel_id=None,
        was_translated: bool = True,
        created_at: Optional[float] = None,
        cache_hit: bool = False,
        api_called: bool = False,
        api_call_share: float = 0.0,
        batch_size: int = 1,
        model: str = "",
        usage: Optional[dict] = None,
        cost=None,
        list_cost=None,
        allowance=None,
        latency_seconds: float = 0.0,
        redaction_names=None,
        api_request: Optional[dict] = None,
    ) -> None:
        redaction = self.redactor.redact(
            source_text,
            names=redaction_names,
        )
        analysis = analyze_text(redaction.text)
        translated_word_count = len(
            tokenize_words(translated_text, include_stopwords=True)
        )
        translated_char_count = len(str(translated_text or ""))
        guild_key = "" if guild_id in (None, "") else str(guild_id)
        channel_key = "" if channel_id in (None, "") else str(channel_id)
        timestamp = time.time() if created_at is None else float(created_at)
        usage = usage if isinstance(usage, dict) else {}
        api_request_payload = (
            dict(api_request) if isinstance(api_request, dict) else {}
        )
        effective_api_call = (
            bool(api_called) or bool(api_request_payload)
        ) and not bool(cache_hit)
        request_batch_size = max(
            1,
            int(api_request_payload.get("batch_size") or batch_size or 1),
        )
        request_usage = api_request_payload.get("usage")
        if not isinstance(request_usage, dict):
            request_usage = usage

        if effective_api_call and api_request_payload:
            full_input_tokens = _number(
                api_request_payload.get("input_tokens", request_usage.get("input_tokens"))
            )
            full_output_tokens = _number(
                api_request_payload.get("output_tokens", request_usage.get("output_tokens"))
            )
            full_reasoning_tokens = _number(
                api_request_payload.get(
                    "reasoning_tokens",
                    request_usage.get("reasoning_tokens"),
                )
            )
            full_cached_tokens = _number(
                api_request_payload.get("cached_tokens", request_usage.get("cached_tokens"))
            )
            full_total_tokens = _number(
                api_request_payload.get("total_tokens", request_usage.get("total_tokens"))
            )
            full_cost = _number(
                api_request_payload.get("cost")
                if api_request_payload.get("cost") is not None
                else cost if cost is not None else request_usage.get("cost")
            )
            full_list_cost = _number(
                api_request_payload.get("list_cost")
                if api_request_payload.get("list_cost") is not None
                else list_cost
                if list_cost is not None
                else request_usage.get("list_cost")
            )
            full_allowance = _number(
                api_request_payload.get("allowance")
                if api_request_payload.get("allowance") is not None
                else allowance
                if allowance is not None
                else request_usage.get("allowance")
            )
            full_latency = max(
                0.0,
                float(
                    api_request_payload.get(
                        "latency_seconds",
                        latency_seconds or 0.0,
                    )
                    or 0.0
                ),
            )
            share = 1.0 / request_batch_size
            input_tokens = full_input_tokens * share
            output_tokens = full_output_tokens * share
            reasoning_tokens = full_reasoning_tokens * share
            cached_tokens = full_cached_tokens * share
            total_tokens = full_total_tokens * share
            effective_cost = full_cost * share
            effective_list_cost = full_list_cost * share
            effective_allowance = full_allowance * share
            effective_latency = full_latency * share
            event_provider = str(
                api_request_payload.get("provider") or provider or ""
            )
            event_model = str(api_request_payload.get("model") or model or "")
            event_source_lang = str(
                api_request_payload.get("source_lang") or source_lang or ""
            ).casefold()
            event_target_lang = str(
                api_request_payload.get("target_lang") or target_lang or ""
            ).casefold()
            event_guild_key = (
                guild_key
                if guild_key
                else str(api_request_payload.get("guild_id") or "")
            )
        else:
            share = (
                max(0.0, float(api_call_share or 0.0))
                if effective_api_call
                else 0.0
            )
            full_input_tokens = _number(usage.get("input_tokens"))
            full_output_tokens = _number(usage.get("output_tokens"))
            full_reasoning_tokens = _number(usage.get("reasoning_tokens"))
            full_cached_tokens = _number(usage.get("cached_tokens"))
            full_total_tokens = _number(usage.get("total_tokens"))
            full_cost = _number(cost if cost is not None else usage.get("cost"))
            full_list_cost = _number(
                list_cost if list_cost is not None else usage.get("list_cost")
            )
            full_allowance = _number(
                allowance if allowance is not None else usage.get("allowance")
            )
            full_latency = max(0.0, float(latency_seconds or 0.0))
            input_tokens = full_input_tokens * share
            output_tokens = full_output_tokens * share
            reasoning_tokens = full_reasoning_tokens * share
            cached_tokens = full_cached_tokens * share
            total_tokens = full_total_tokens * share
            effective_cost = full_cost * share
            effective_list_cost = full_list_cost * share
            effective_allowance = full_allowance * share
            effective_latency = full_latency * share
            event_provider = str(provider or "")
            event_model = str(model or "")
            event_source_lang = str(source_lang or "").casefold()
            event_target_lang = str(target_lang or "").casefold()
            event_guild_key = guild_key
        redaction_total = sum(redaction.categories.values())

        try:
            with self._lock, closing(self._connect()) as connection:
                api_request_id = None
                if effective_api_call and api_request_payload:
                    api_request_id = self._upsert_api_request(
                        connection,
                        api_request_payload,
                        {
                            "created_at": timestamp,
                            "guild_id": guild_key,
                            "source_lang": source_lang,
                            "target_lang": target_lang,
                            "provider": provider,
                            "model": model,
                            "batch_size": request_batch_size,
                            "input_tokens": full_input_tokens,
                            "output_tokens": full_output_tokens,
                            "reasoning_tokens": full_reasoning_tokens,
                            "cached_tokens": full_cached_tokens,
                            "total_tokens": full_total_tokens,
                            "cost": full_cost,
                            "list_cost": full_list_cost,
                            "allowance": full_allowance,
                            "latency_seconds": full_latency,
                        },
                    )
                connection.execute(
                    """
                    INSERT INTO translation_events (
                        created_at, guild_id, channel_id, source_lang,
                        target_lang, provider, was_translated, word_count,
                        char_count, translated_word_count,
                        translated_char_count, cache_hit, api_called,
                        api_call_share, api_request_id, batch_size, model,
                        input_tokens, output_tokens, reasoning_tokens,
                        cached_tokens, total_tokens, cost, list_cost,
                        allowance, latency_seconds, redaction_count
                    )
                    VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )
                    """,
                    (
                        timestamp,
                        event_guild_key,
                        channel_key,
                        event_source_lang,
                        event_target_lang,
                        event_provider,
                        1 if was_translated else 0,
                        analysis.word_count,
                        analysis.char_count,
                        translated_word_count,
                        translated_char_count,
                        1 if cache_hit else 0,
                        1 if effective_api_call else 0,
                        share,
                        api_request_id,
                        request_batch_size if api_request_payload else max(1, int(batch_size or 1)),
                        event_model,
                        input_tokens,
                        output_tokens,
                        reasoning_tokens,
                        cached_tokens,
                        total_tokens,
                        effective_cost,
                        effective_list_cost,
                        effective_allowance,
                        effective_latency,
                        redaction_total,
                    ),
                )
                for word, count in analysis.word_counts.items():
                    self._increment(
                        connection,
                        "word_counts",
                        "word",
                        event_guild_key,
                        word,
                        count,
                    )
                for topic in analysis.topics:
                    self._increment(
                        connection,
                        "topic_counts",
                        "topic",
                        event_guild_key,
                        topic,
                        1,
                    )
                for emoji, count in analysis.emojis.items():
                    self._increment(
                        connection,
                        "emoji_counts",
                        "emoji",
                        event_guild_key,
                        emoji,
                        count,
                    )
                for category, count in redaction.categories.items():
                    self._increment(
                        connection,
                        "redaction_counts",
                        "category",
                        event_guild_key,
                        category,
                        count,
                    )
                connection.commit()
        except sqlite3.Error:
            log.warning("Failed to record translation analytics.", exc_info=True)

    @staticmethod
    def _upsert_api_request(connection, payload: dict, defaults: dict) -> int:
        request_key = str(
            payload.get("request_key")
            or payload.get("api_request_key")
            or uuid.uuid4().hex
        )
        usage = payload.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        values = {
            "created_at": float(payload.get("created_at") or defaults["created_at"]),
            "guild_id": str(payload.get("guild_id") or defaults["guild_id"] or ""),
            "source_lang": str(
                payload.get("source_lang") or defaults["source_lang"] or ""
            ).casefold(),
            "target_lang": str(
                payload.get("target_lang") or defaults["target_lang"] or ""
            ).casefold(),
            "provider": str(payload.get("provider") or defaults["provider"] or ""),
            "model": str(payload.get("model") or defaults["model"] or ""),
            "batch_size": max(
                1,
                int(payload.get("batch_size") or defaults["batch_size"] or 1),
            ),
            "input_tokens": _number(
                payload.get("input_tokens", usage.get("input_tokens"))
                if payload.get("input_tokens") is not None
                else defaults["input_tokens"]
            ),
            "output_tokens": _number(
                payload.get("output_tokens", usage.get("output_tokens"))
                if payload.get("output_tokens") is not None
                else defaults["output_tokens"]
            ),
            "reasoning_tokens": _number(
                payload.get("reasoning_tokens", usage.get("reasoning_tokens"))
                if payload.get("reasoning_tokens") is not None
                else defaults["reasoning_tokens"]
            ),
            "cached_tokens": _number(
                payload.get("cached_tokens", usage.get("cached_tokens"))
                if payload.get("cached_tokens") is not None
                else defaults["cached_tokens"]
            ),
            "total_tokens": _number(
                payload.get("total_tokens", usage.get("total_tokens"))
                if payload.get("total_tokens") is not None
                else defaults["total_tokens"]
            ),
            "cost": _number(
                payload.get("cost")
                if payload.get("cost") is not None
                else usage.get("cost")
                if usage.get("cost") is not None
                else defaults["cost"]
            ),
            "list_cost": _number(
                payload.get("list_cost")
                if payload.get("list_cost") is not None
                else usage.get("list_cost")
                if usage.get("list_cost") is not None
                else defaults["list_cost"]
            ),
            "allowance": _number(
                payload.get("allowance")
                if payload.get("allowance") is not None
                else usage.get("allowance")
                if usage.get("allowance") is not None
                else defaults["allowance"]
            ),
            "latency_seconds": max(
                0.0,
                float(
                    payload.get("latency_seconds")
                    if payload.get("latency_seconds") is not None
                    else defaults["latency_seconds"]
                ),
            ),
        }
        connection.execute(
            """
            INSERT OR IGNORE INTO api_requests (
                request_key, created_at, guild_id, source_lang, target_lang,
                provider, model, batch_size, input_tokens, output_tokens,
                reasoning_tokens, cached_tokens, total_tokens, cost, list_cost,
                allowance, latency_seconds
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                request_key,
                values["created_at"],
                values["guild_id"],
                values["source_lang"],
                values["target_lang"],
                values["provider"],
                values["model"],
                values["batch_size"],
                values["input_tokens"],
                values["output_tokens"],
                values["reasoning_tokens"],
                values["cached_tokens"],
                values["total_tokens"],
                values["cost"],
                values["list_cost"],
                values["allowance"],
                values["latency_seconds"],
            ),
        )
        row = connection.execute(
            "SELECT id FROM api_requests WHERE request_key = ?",
            (request_key,),
        ).fetchone()
        return int(row[0])

    record = record_translation

    @staticmethod
    def _increment(
        connection,
        table: str,
        column: str,
        guild_id: str,
        key: str,
        amount: int,
    ) -> None:
        connection.execute(
            f"""
            INSERT INTO {table} (guild_id, {column}, count)
            VALUES (?, ?, ?)
            ON CONFLICT(guild_id, {column})
            DO UPDATE SET count = count + excluded.count
            """,
            (guild_id, key, int(amount)),
        )

    def summary(
        self,
        guild_id=None,
        *,
        limit: int = 20,
    ) -> dict:
        guild_key = None if guild_id in (None, "") else str(guild_id)
        safe_limit = max(1, min(int(limit), 100))
        where = "" if guild_key is None else " WHERE guild_id = ?"
        params: Tuple = () if guild_key is None else (guild_key,)
        where_and = (
            " AND guild_id = ?" if guild_key is not None else ""
        )

        with self._lock, closing(self._connect()) as connection:
            connection.row_factory = sqlite3.Row
            totals = connection.execute(
                """
                SELECT
                    COUNT(*) AS total_messages,
                    COALESCE(SUM(was_translated), 0) AS messages_translated,
                    COALESCE(SUM(word_count), 0) AS total_words,
                    COALESCE(SUM(char_count), 0) AS total_characters,
                    COALESCE(SUM(translated_word_count), 0) AS translated_words,
                    COALESCE(SUM(translated_char_count), 0) AS translated_characters,
                    COALESCE(SUM(cache_hit), 0) AS cache_hits,
                    COALESCE(SUM(CASE WHEN api_called = 1 THEN 1 ELSE 0 END), 0)
                        AS api_messages,
                    COALESCE(SUM(redaction_count), 0) AS redactions
                FROM translation_events
                """
                + where,
                params,
            ).fetchone()
            api_totals = connection.execute(
                self._API_CALL_ROWS_CTE
                + """
                SELECT
                    COALESCE(SUM(api_calls), 0) AS api_calls,
                    COALESCE(SUM(batch_messages), 0) AS weighted_batch_size,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                    COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(cost), 0) AS cost,
                    COALESCE(SUM(list_cost), 0) AS list_cost,
                    COALESCE(SUM(allowance), 0) AS allowance,
                    COALESCE(SUM(latency_seconds), 0) AS latency_seconds
                FROM api_call_rows
                """
                + where,
                params,
            ).fetchone()

            unique_words_row = connection.execute(
                "SELECT COUNT(DISTINCT word) AS value FROM word_counts "
                "WHERE count > 0"
                + where_and,
                params,
            ).fetchone()

            top_words = self._top_counts(
                connection,
                table="word_counts",
                column="word",
                guild_key=guild_key,
                limit=safe_limit,
            )
            topics = self._top_counts(
                connection,
                table="topic_counts",
                column="topic",
                guild_key=guild_key,
                limit=safe_limit,
            )
            emojis = self._top_counts(
                connection,
                table="emoji_counts",
                column="emoji",
                guild_key=guild_key,
                limit=safe_limit,
            )
            redaction_categories = self._top_counts(
                connection,
                table="redaction_counts",
                column="category",
                guild_key=guild_key,
                limit=safe_limit,
                count_key="category",
            )

            direction_counts = {
                (row["source_lang"], row["target_lang"]): int(row["count"])
                for row in connection.execute(
                    """
                    SELECT source_lang, target_lang, COUNT(*) AS count
                    FROM translation_events
                    WHERE was_translated = 1
                    """
                    + where_and
                    + " GROUP BY source_lang, target_lang",
                    params,
                )
            }
            direction_api = {}
            for row in connection.execute(
                self._API_CALL_ROWS_CTE
                + """
                SELECT source_lang, target_lang,
                    COALESCE(SUM(api_calls), 0) AS api_calls,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(cost), 0) AS cost,
                    COALESCE(SUM(list_cost), 0) AS list_cost
                FROM api_call_rows
                WHERE (source_lang != '' OR target_lang != '')
                """
                + where_and
                + " GROUP BY source_lang, target_lang",
                params,
            ):
                direction_api[(row["source_lang"], row["target_lang"])] = row
            direction_keys = set(direction_counts) | set(direction_api)
            directions = []
            for source_lang, target_lang in sorted(
                direction_keys,
                key=lambda item: (
                    -direction_counts.get(item, 0),
                    item[0],
                    item[1],
                ),
            )[:safe_limit]:
                api_row = direction_api.get((source_lang, target_lang))
                directions.append(
                    {
                        "direction": f"{source_lang}->{target_lang}",
                        "count": direction_counts.get((source_lang, target_lang), 0),
                        "api_calls": _clean_api_calls(
                            api_row["api_calls"] if api_row else 0
                        ),
                        "total_tokens": _number(
                            api_row["total_tokens"] if api_row else 0
                        ),
                        "cost": _number(api_row["cost"] if api_row else 0),
                        "list_cost": _number(api_row["list_cost"] if api_row else 0),
                    }
                )

            provider_counts = {
                row["provider"]: int(row["count"])
                for row in connection.execute(
                    """
                    SELECT provider, COUNT(*) AS count
                    FROM translation_events
                    WHERE was_translated = 1
                    """
                    + where_and
                    + " GROUP BY provider",
                    params,
                )
            }
            provider_api = {}
            for row in connection.execute(
                self._API_CALL_ROWS_CTE
                + """
                SELECT provider,
                    COALESCE(SUM(api_calls), 0) AS api_calls,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(cost), 0) AS cost,
                    COALESCE(SUM(list_cost), 0) AS list_cost
                FROM api_call_rows
                WHERE provider != ''
                """
                + where_and
                + " GROUP BY provider",
                params,
            ):
                provider_api[row["provider"]] = row
            provider_keys = set(provider_counts) | set(provider_api)
            providers = []
            for provider_name in sorted(
                provider_keys,
                key=lambda item: (-provider_counts.get(item, 0), item),
            )[:safe_limit]:
                api_row = provider_api.get(provider_name)
                providers.append(
                    {
                        "provider": provider_name,
                        "count": provider_counts.get(provider_name, 0),
                        "api_calls": _clean_api_calls(
                            api_row["api_calls"] if api_row else 0
                        ),
                        "total_tokens": _number(
                            api_row["total_tokens"] if api_row else 0
                        ),
                        "cost": _number(api_row["cost"] if api_row else 0),
                        "list_cost": _number(api_row["list_cost"] if api_row else 0),
                    }
                )
            cost_by_model = []
            for row in connection.execute(
                self._API_CALL_ROWS_CTE
                + """
                SELECT
                    CASE WHEN model = '' THEN 'unknown' ELSE model END AS model,
                    COALESCE(SUM(batch_messages), 0) AS messages,
                    COALESCE(SUM(api_calls), 0) AS api_calls,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                    COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(cost), 0) AS cost,
                    COALESCE(SUM(list_cost), 0) AS list_cost,
                    COALESCE(SUM(latency_seconds), 0) AS latency_seconds
                FROM api_call_rows
                """
                + where
                + """
                GROUP BY CASE WHEN model = '' THEN 'unknown' ELSE model END
                ORDER BY list_cost DESC, cost DESC, messages DESC
                LIMIT ?
                """,
                params + (safe_limit,),
            ):
                model_cost = _number(row["cost"])
                model_list_cost = _number(row["list_cost"])
                cost_by_model.append(
                    {
                        "model": row["model"] or "unknown",
                        "messages": int(row["messages"] or 0),
                        "api_calls": _clean_api_calls(row["api_calls"]),
                        "input_tokens": _number(row["input_tokens"]),
                        "output_tokens": _number(row["output_tokens"]),
                        "reasoning_tokens": _number(row["reasoning_tokens"]),
                        "cached_tokens": _number(row["cached_tokens"]),
                        "total_tokens": _number(row["total_tokens"]),
                        "cost": model_cost,
                        "list_cost": model_list_cost,
                        "effective_cost": (
                            model_cost if model_cost > 0 else model_list_cost
                        ),
                        "latency_ms": _number(row["latency_seconds"]) * 1000,
                    }
                )

            message_daily_rows = connection.execute(
                """
                SELECT
                    date(created_at, 'unixepoch') AS day,
                    COUNT(*) AS messages,
                    COALESCE(SUM(was_translated), 0) AS messages_translated,
                    COALESCE(SUM(cache_hit), 0) AS cache_hits,
                    COALESCE(SUM(translated_word_count), 0) AS translated_words,
                    COALESCE(SUM(redaction_count), 0) AS redactions
                FROM translation_events
                """
                + where
                + " GROUP BY day ORDER BY day DESC LIMIT 60",
                params,
            )
            message_daily = {row["day"]: row for row in message_daily_rows}
            api_daily = {
                row["day"]: row
                for row in connection.execute(
                    self._API_CALL_ROWS_CTE
                    + """
                    SELECT
                        date(created_at, 'unixepoch') AS day,
                        COALESCE(SUM(api_calls), 0) AS api_calls,
                        COALESCE(SUM(input_tokens), 0) AS input_tokens,
                        COALESCE(SUM(output_tokens), 0) AS output_tokens,
                        COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                        COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                        COALESCE(SUM(total_tokens), 0) AS total_tokens,
                        COALESCE(SUM(cost), 0) AS cost,
                        COALESCE(SUM(list_cost), 0) AS list_cost
                    FROM api_call_rows
                    """
                    + where
                    + " GROUP BY day ORDER BY day DESC LIMIT 60",
                    params,
                )
            }
            daily = []
            for day in sorted(set(message_daily) | set(api_daily), reverse=True)[:60]:
                row = message_daily.get(day)
                api_row = api_daily.get(day)
                day_cost = _number(api_row["cost"] if api_row else 0)
                day_list_cost = _number(api_row["list_cost"] if api_row else 0)
                daily.append(
                    {
                        "day": day,
                        "messages": int(row["messages"] or 0) if row else 0,
                        "messages_translated": (
                            int(row["messages_translated"] or 0) if row else 0
                        ),
                        "cache_hits": int(row["cache_hits"] or 0) if row else 0,
                        "api_calls": _clean_api_calls(
                            api_row["api_calls"] if api_row else 0
                        ),
                        "input_tokens": _number(api_row["input_tokens"] if api_row else 0),
                        "output_tokens": _number(api_row["output_tokens"] if api_row else 0),
                        "reasoning_tokens": _number(
                            api_row["reasoning_tokens"] if api_row else 0
                        ),
                        "cached_tokens": _number(api_row["cached_tokens"] if api_row else 0),
                        "total_tokens": _number(api_row["total_tokens"] if api_row else 0),
                        "cost": day_cost,
                        "list_cost": day_list_cost,
                        "effective_cost": (
                            day_cost if day_cost > 0 else day_list_cost
                        ),
                        "translated_words": (
                            int(row["translated_words"] or 0) if row else 0
                        ),
                        "redactions": int(row["redactions"] or 0) if row else 0,
                    }
                )
            daily.reverse()

        total_messages = int(totals["total_messages"] or 0)
        messages_translated = int(totals["messages_translated"] or 0)
        cache_hits = int(totals["cache_hits"] or 0)
        api_messages = int(totals["api_messages"] or 0)
        api_calls = _number(api_totals["api_calls"])
        weighted_batch_size = _number(api_totals["weighted_batch_size"])
        cost = _number(api_totals["cost"])
        list_cost = _number(api_totals["list_cost"])
        allowance = _number(api_totals["allowance"])
        if cost > 0:
            effective_cost = cost
            cost_source = "actual"
        elif list_cost > 0:
            effective_cost = list_cost
            cost_source = "list"
        elif allowance > 0:
            effective_cost = allowance
            cost_source = "allowance"
        else:
            effective_cost = 0.0
            cost_source = "none"
        translated_words = int(totals["translated_words"] or 0)
        total_tokens = _number(api_totals["total_tokens"])
        latency_seconds = _number(api_totals["latency_seconds"])

        average_cost_per_message = (
            effective_cost / messages_translated if messages_translated else 0.0
        )
        average_cost_per_api_message = (
            effective_cost / api_messages if api_messages else 0.0
        )
        average_cost_per_api_call = (
            effective_cost / api_calls if api_calls else 0.0
        )
        average_list_cost_per_api_call = list_cost / api_calls if api_calls else 0.0
        return {
            "total_messages": total_messages,
            "messages_translated": messages_translated,
            "messages_passthrough": total_messages - messages_translated,
            "cache_hits": cache_hits,
            "cache_hit_rate": (cache_hits / total_messages) if total_messages else 0.0,
            "api_messages": api_messages,
            "api_calls": _clean_api_calls(api_calls),
            "average_batch_size": (
                round(weighted_batch_size / api_calls, 2) if api_calls else 0.0
            ),
            "total_words": int(totals["total_words"] or 0),
            "unique_words": int(unique_words_row["value"] or 0),
            "translated_words": translated_words,
            "total_characters": int(totals["total_characters"] or 0),
            "translated_characters": int(totals["translated_characters"] or 0),
            "input_tokens": _round_number(_number(api_totals["input_tokens"])),
            "output_tokens": _round_number(_number(api_totals["output_tokens"])),
            "reasoning_tokens": _round_number(
                _number(api_totals["reasoning_tokens"])
            ),
            "cached_tokens": _round_number(_number(api_totals["cached_tokens"])),
            "total_tokens": _round_number(total_tokens),
            "cost": cost,
            "list_cost": list_cost,
            "allowance": allowance,
            "effective_cost": effective_cost,
            "cost_source": cost_source,
            "average_cost_per_message": average_cost_per_message,
            "average_cost_per_api_message": average_cost_per_api_message,
            "average_cost_per_api_call": average_cost_per_api_call,
            "average_list_cost_per_api_call": average_list_cost_per_api_call,
            "cost_per_1k_words": (
                effective_cost / (translated_words / 1000)
                if translated_words
                else 0.0
            ),
            "list_cost_per_1k_words": (
                list_cost / (translated_words / 1000) if translated_words else 0.0
            ),
            "average_latency_ms": (
                (latency_seconds / api_calls) * 1000 if api_calls else 0.0
            ),
            "estimated_cache_savings": average_cost_per_api_message * cache_hits,
            "total_redactions": int(totals["redactions"] or 0),
            "top_words": top_words,
            "topics": topics,
            "emojis": emojis,
            "redaction_categories": redaction_categories,
            "directions": directions,
            "providers": providers,
            "cost_by_model": cost_by_model,
            "daily": daily,
            "max_word_count": max(
                (item["count"] for item in top_words),
                default=0,
            ),
            "max_topic_count": max(
                (item["count"] for item in topics),
                default=0,
            ),
            "max_emoji_count": max(
                (item["count"] for item in emojis),
                default=0,
            ),
            "max_redaction_count": max(
                (item["count"] for item in redaction_categories),
                default=0,
            ),
            "generated_at": time.time(),
        }

    get_summary = summary

    @staticmethod
    def _top_counts(
        connection,
        *,
        table: str,
        column: str,
        guild_key: Optional[str],
        limit: int,
        count_key: Optional[str] = None,
    ):
        if guild_key is None:
            rows = connection.execute(
                f"""
                SELECT {column} AS name, SUM(count) AS count
                FROM {table}
                WHERE count > 0
                GROUP BY {column}
                ORDER BY count DESC, {column} ASC
                LIMIT ?
                """,
                (limit,),
            )
        else:
            rows = connection.execute(
                f"""
                SELECT {column} AS name, count
                FROM {table}
                WHERE guild_id = ? AND count > 0
                ORDER BY count DESC, {column} ASC
                LIMIT ?
                """,
                (guild_key, limit),
            )
        key_name = count_key or column
        return [
            {key_name: row["name"], "count": int(row["count"])}
            for row in rows
        ]


def _number(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _clean_api_calls(value):
    number = _number(value)
    rounded = round(number)
    if abs(number - rounded) < 1e-9:
        return int(rounded)
    # Legacy databases stored fractional per-message shares; keep those values
    # visible instead of silently distorting old totals.
    return round(number, 4)


def _round_number(value: float) -> float:
    if value == int(value):
        return float(int(value))
    return round(value, 3)
