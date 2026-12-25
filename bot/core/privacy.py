import json
import logging
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, Mapping, Optional, Tuple


log = logging.getLogger(__name__)

DEFAULT_PRIVACY_RULES_PATH = (
    Path(__file__).resolve().parents[1]
    / "resources"
    / "translation"
    / "privacy_rules.json"
)

PLACEHOLDER_RE = re.compile(r"\[\[\s*PII_(\d+)\s*\]\]", re.IGNORECASE)
PLACEHOLDER_SPLIT_RE = re.compile(
    r"(\[\[\s*PII_\d+\s*\]\])",
    re.IGNORECASE,
)
PLACEHOLDER_FILTER_RE = re.compile(r"\[\[\s*PII_\d+\s*\]\]", re.IGNORECASE)
NAME_TOKEN_RE = re.compile(
    r"\b[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ]+(?:['’-][A-Za-zÀ-ÖØ-Þà-öø-ÿ]+)*\b"
)

FALLBACK_RULES = (
    {
        "name": "url",
        "category": "url",
        "pattern": (
            r"https?://[^\s<>\"']*[^\s<>\"'.,;:!?)\]]"
            r"|www\.[^\s<>\"']*[^\s<>\"'.,;:!?)\]]"
        ),
        "flags": "IGNORECASE",
    },
    {
        "name": "email",
        "category": "email",
        "pattern": r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
        "flags": "",
    },
    {
        "name": "discord_mention",
        "category": "mention",
        "pattern": r"<@!?\d+>|<@&\d+>|<#\d+>",
        "flags": "",
    },
    {
        "name": "phone_number",
        "category": "phone",
        "pattern": r"(?<![\w])(?:\+?\d[\d .()\-]{7,}\d)(?![\w])",
        "flags": "",
    },
)

FALLBACK_NAME_ALLOWLIST = {
    "hello", "hi", "hey", "bonjour", "salut", "merci", "thanks", "please",
    "yes", "no", "okay", "ok", "today", "tomorrow", "yesterday", "when",
    "what", "where", "why", "how", "who", "which", "this", "that", "these",
    "those", "there", "here", "the", "and", "but", "or", "if", "so", "i",
    "we", "you", "he", "she", "they", "it", "my", "our", "your", "english",
    "french", "discord", "youtube", "google", "music", "game", "sorry",
}


@dataclass(frozen=True)
class RedactionResult:
    text: str
    mapping: Dict[str, str]
    categories: Dict[str, int]

    def restore(self, text: str, redactor: Optional["PrivacyRedactor"] = None) -> str:
        if not self.mapping:
            return str(text or "")
        if redactor is not None:
            return redactor.restore(text, self.mapping)
        return restore_placeholders(text, self.mapping)


def restore_placeholders(text: str, mapping: Mapping[str, str]) -> str:
    normalized_mapping = {
        _normalize_placeholder(key): value for key, value in mapping.items()
    }

    def replace(match):
        token = _normalize_placeholder(match.group(0))
        return normalized_mapping.get(token, match.group(0))

    return PLACEHOLDER_RE.sub(replace, str(text or ""))


def _normalize_placeholder(value: str) -> str:
    match = PLACEHOLDER_RE.fullmatch(str(value or "").strip())
    if match is None:
        return str(value or "")
    return f"[[PII_{int(match.group(1))}]]"


def compile_regex_flags(flags) -> int:
    if flags is None:
        return 0
    if isinstance(flags, int):
        return flags
    if isinstance(flags, (list, tuple, set)):
        names = [str(item) for item in flags]
    else:
        names = [
            item.strip()
            for item in str(flags).replace("|", ",").split(",")
            if item.strip()
        ]

    compiled = 0
    for name in names:
        compiled |= getattr(re, name.upper(), 0)
    return compiled


class PrivacyRedactor:
    """Deterministic, rule-based redactor for text sent to external APIs.

    No LLM is used for detection. Rules come from a JSON file, and known
    Discord display names/usernames can be supplied per request via the
    ``names`` argument.
    """

    def __init__(
        self,
        rules_path: Optional[Path] = DEFAULT_PRIVACY_RULES_PATH,
        *,
        redact_names: bool = True,
    ):
        self.redact_names = bool(redact_names)
        self.rules, self.terms, self.name_allowlist = self._load_rules(rules_path)

    def _load_rules(self, rules_path: Optional[Path]):
        data = None
        if rules_path is not None:
            try:
                data = json.loads(Path(rules_path).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                log.warning(
                    "Failed to load privacy redaction rules from %s; using "
                    "built-in fallback rules.",
                    rules_path,
                    exc_info=True,
                )

        if not isinstance(data, dict):
            data = {}

        raw_rules = data.get("rules")
        if not isinstance(raw_rules, list) or not raw_rules:
            raw_rules = list(FALLBACK_RULES)

        compiled_rules = []
        for rule in raw_rules:
            if not isinstance(rule, dict):
                continue
            pattern = rule.get("pattern")
            category = str(rule.get("category") or "pii").strip() or "pii"
            if not pattern:
                continue
            try:
                regex = re.compile(
                    str(pattern),
                    compile_regex_flags(rule.get("flags")),
                )
            except re.error:
                log.warning("Skipping invalid privacy rule: %r", rule)
                continue
            compiled_rules.append(
                (str(rule.get("name") or category), category, regex)
            )

        terms = []
        for raw_term in data.get("terms") or []:
            if isinstance(raw_term, str) and raw_term.strip():
                terms.append((raw_term.strip(), "name"))
            elif isinstance(raw_term, dict) and str(raw_term.get("value") or "").strip():
                terms.append(
                    (
                        str(raw_term["value"]).strip(),
                        str(raw_term.get("category") or "name").strip() or "name",
                    )
                )

        allowlist = set(FALLBACK_NAME_ALLOWLIST)
        for item in data.get("name_allowlist") or []:
            value = str(item or "").strip().casefold()
            if value:
                allowlist.add(value)

        return tuple(compiled_rules), tuple(terms), allowlist

    def redact(
        self,
        text: str,
        *,
        names: Optional[Iterable[str]] = None,
        context: Optional[dict] = None,
    ) -> RedactionResult:
        source = str(text or "")
        mapping: Dict[str, str] = {}
        reverse_mapping: Dict[str, str] = {}
        category_counts: Counter = Counter()

        def placeholder(original: str, category: str) -> str:
            category_counts[category] += 1
            existing = reverse_mapping.get(original)
            if existing is not None:
                return existing
            token = f"[[PII_{len(reverse_mapping) + 1}]]"
            reverse_mapping[original] = token
            mapping[token] = original
            return token

        redacted = source

        known_names = []
        for name in names or ():
            if name is None:
                continue
            name_text = str(name).strip()
            if len(name_text) >= 2:
                known_names.append(name_text)
        if context:
            for key in ("redaction_names", "names"):
                for name in context.get(key) or ():
                    name_text = str(name or "").strip()
                    if len(name_text) >= 2:
                        known_names.append(name_text)
        for term, category in self.terms:
            if len(term) >= 2:
                known_names.append((term, category))

        for _rule_name, category, regex in self.rules:
            redacted = regex.sub(
                lambda match, cat=category: placeholder(match.group(0), cat),
                redacted,
            )

        normal_names = [item for item in known_names if isinstance(item, str)]
        categorized_terms = [item for item in known_names if isinstance(item, tuple)]
        for name_text in sorted(set(normal_names), key=len, reverse=True):
            redacted = self._redact_literal(
                redacted,
                name_text,
                "name",
                placeholder,
            )
        for term, category in sorted(
            set(categorized_terms),
            key=lambda item: len(item[0]),
            reverse=True,
        ):
            redacted = self._redact_literal(
                redacted,
                term,
                category,
                placeholder,
            )

        if self.redact_names:
            redacted = self._redact_capitalized_names(redacted, placeholder)

        return RedactionResult(
            text=redacted,
            mapping=mapping,
            categories=dict(category_counts),
        )

    def restore(self, text: str, mapping: Mapping[str, str]) -> str:
        return restore_placeholders(text, mapping)

    @staticmethod
    def _redact_literal(text, value, category, placeholder):
        if not value:
            return text
        prefix = r"(?<!\w)" if value[0].isalnum() else ""
        suffix = r"(?!\w)" if value[-1].isalnum() else ""
        try:
            pattern = re.compile(
                f"{prefix}{re.escape(value)}{suffix}",
                re.IGNORECASE,
            )
        except re.error:
            return text
        return pattern.sub(
            lambda match: placeholder(match.group(0), category),
            text,
        )

    def _redact_capitalized_names(self, text: str, placeholder) -> str:
        placeholder_spans = [
            match.span() for match in PLACEHOLDER_RE.finditer(text)
        ]
        replacements = []
        for match in NAME_TOKEN_RE.finditer(text):
            if any(
                match.start() < span_end and match.end() > span_start
                for span_start, span_end in placeholder_spans
            ):
                continue
            token = match.group(0)
            token_casefolded = token.casefold()
            base_token = re.split(r"['\u2019]", token_casefolded, maxsplit=1)[0]
            if (
                token_casefolded in self.name_allowlist
                or base_token in self.name_allowlist
            ):
                continue
            replacements.append((match.start(), match.end(), token))

        if not replacements:
            return text

        output = []
        cursor = 0
        for start, end, token in replacements:
            output.append(text[cursor:start])
            output.append(placeholder(token, "name"))
            cursor = end
        output.append(text[cursor:])
        return "".join(output)


def _at_sentence_start(text: str, index: int) -> bool:
    cursor = index - 1
    while cursor >= 0 and text[cursor].isspace():
        cursor -= 1
    if cursor < 0:
        return True
    previous = text[cursor]
    return previous in ".!?\n\r"
