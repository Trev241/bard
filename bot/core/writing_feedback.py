import asyncio
import json
import logging
import time
from dataclasses import dataclass, field, replace
from typing import Dict, Iterable, Optional, Protocol, Tuple

import requests

from bot.core.llm import (
    DEFAULT_OPENCODE_BASE_URL,
    DEFAULT_OPENCODE_MODEL,
    LLMConfigurationError,
    LLMError,
    LLMInvalidResponse,
    LLMProviderConfig,
    LLMRateLimitError,
    LLMUnavailableError,
    OpenAICompatibleLLMClient,
)


log = logging.getLogger(__name__)

DEFAULT_TARGET_LEVEL = "Fluent"
CEFR_LEVELS = ("A1", "A2", "B1", "B2", "C1", "C2")
COACHING_CRITERIA = (
    "grammar",
    "vocabulary",
    "sentence_variety",
    "cohesion",
    "accuracy",
)


class WritingFeedbackError(Exception):
    """Raised when a writing feedback request cannot be completed."""


class WritingRewriteUnavailable(Exception):
    """Raised when optional LLM rewriting is temporarily unavailable."""


class WritingRewriteInvalidResponse(Exception):
    """Raised when an LLM rewrite response cannot be used."""

    @property
    def is_max_tokens(self) -> bool:
        return getattr(self, "finish_reason", None) == "MAX_TOKENS"


@dataclass(frozen=True)
class WritingFeedbackIssue:
    start: int
    end: int
    message: str
    issue_type: str = "grammar"
    suggestions: Tuple[str, ...] = ()
    b2_move: str = ""

    @property
    def improvement(self) -> str:
        return self.b2_move


@dataclass(frozen=True)
class WritingFeedbackRequest:
    text: str
    language: str
    context: dict = field(default_factory=dict)
    target_level: str = DEFAULT_TARGET_LEVEL


@dataclass(frozen=True)
class WritingFeedbackResult:
    score: int
    language: str
    source_text: str
    provider: str
    issues: Tuple[WritingFeedbackIssue, ...] = ()
    recommendation: Optional[str] = None
    rewrite_notes: Tuple[str, ...] = ()
    llm_rewrite: bool = False
    target_level: str = DEFAULT_TARGET_LEVEL
    estimated_level: str = ""
    summary: str = ""
    strengths: Tuple[str, ...] = ()
    criteria: Dict[str, int] = field(default_factory=dict)
    next_step: str = ""

    @property
    def needs_feedback(self) -> bool:
        return bool(self.issues)

    @property
    def level_gap(self) -> str:
        return f"{self.estimated_level or level_for_score(self.score)} -> {self.target_level}"


@dataclass(frozen=True)
class WritingRewriteRequest:
    text: str
    language: str
    score: int
    issues: Tuple[WritingFeedbackIssue, ...] = ()
    conversation_context: Tuple[str, ...] = ()
    include_notes: bool = False
    extra_instructions: str = ""
    target_level: str = DEFAULT_TARGET_LEVEL


@dataclass(frozen=True)
class WritingRewriteResult:
    recommendation: str
    notes: Tuple[str, ...] = ()


class WritingFeedbackProvider(Protocol):
    name: str

    def supports(self, language: str) -> bool:
        ...

    def check_sync(self, request: WritingFeedbackRequest) -> WritingFeedbackResult:
        ...


class WritingRewriteProvider(Protocol):
    name: str

    def rewrite_sync(
        self, request: WritingRewriteRequest
    ) -> Optional[WritingRewriteResult]:
        ...


class WritingFeedbackService:
    def __init__(
        self,
        providers: Iterable[WritingFeedbackProvider],
        *,
        rewrite_provider: Optional[WritingRewriteProvider] = None,
        score_threshold: int = 75,
        recommend_threshold: int = 45,
        auto_rewrite_threshold: int = 25,
        target_level: str = DEFAULT_TARGET_LEVEL,
    ):
        self.providers = list(providers)
        self.rewrite_provider = rewrite_provider
        self.score_threshold = _clamp_score(score_threshold)
        self.recommend_threshold = _clamp_score(recommend_threshold)
        self.auto_rewrite_threshold = _clamp_score(auto_rewrite_threshold)
        self.target_level = normalize_target_level(target_level)

    async def check(
        self, request: WritingFeedbackRequest
    ) -> Optional[WritingFeedbackResult]:
        result = await self.assess(request)
        if result is None:
            return None

        if result.score > self.score_threshold:
            return None

        raw_auto_threshold = request.context.get("auto_rewrite_threshold")
        if raw_auto_threshold is None:
            raw_auto_threshold = self.auto_rewrite_threshold
        auto_rewrite_threshold = _clamp_score(raw_auto_threshold)
        auto_rewrite_enabled = bool(
            request.context.get("auto_rewrite_enabled", True)
        )
        if auto_rewrite_enabled and result.score <= auto_rewrite_threshold:
            return await self.assess(request, force_rewrite=True)

        if result.score > self.recommend_threshold:
            return replace(
                result,
                recommendation=None,
                rewrite_notes=(),
                llm_rewrite=False,
            )

        return result

    async def suggest(
        self,
        request: WritingFeedbackRequest,
    ) -> Optional[WritingFeedbackResult]:
        """Return a suggested more fluent sentence using one rewrite call."""
        text = request.text.strip()
        if not text:
            return None
        language = request.language.strip().casefold()
        target_level = normalize_target_level(
            request.target_level
            or (request.context or {}).get("target_level")
            or self.target_level
        )
        if self.rewrite_provider is None:
            result = await self.assess(request)
            if result is None or not result.recommendation:
                return None
            return result
        base_result = WritingFeedbackResult(
            score=0,
            language=language,
            source_text=text,
            provider=self.rewrite_provider.name,
            target_level=target_level,
        )
        rewrite = await self._rewrite(
            base_result,
            request.context or {},
            include_notes=True,
        )
        if not rewrite.recommendation or rewrite.recommendation.strip() == text:
            return None
        return WritingFeedbackResult(
            score=0,
            language=language,
            source_text=text,
            provider=self.rewrite_provider.name,
            recommendation=rewrite.recommendation,
            rewrite_notes=tuple(rewrite.notes),
            llm_rewrite=True,
            target_level=target_level,
            summary="Suggested more fluent wording.",
        )

    async def assess(
        self,
        request: WritingFeedbackRequest,
        *,
        force_rewrite: bool = False,
    ) -> Optional[WritingFeedbackResult]:
        text = request.text.strip()
        if not text:
            return None

        normalized_request = WritingFeedbackRequest(
            text=text,
            language=request.language.strip().casefold(),
            context=request.context or {},
            target_level=normalize_target_level(
                request.target_level
                or (request.context or {}).get("target_level")
                or self.target_level
            ),
        )
        provider = self._select_provider(normalized_request.language)
        result = await asyncio.to_thread(provider.check_sync, normalized_request)

        recommendation = result.recommendation
        rewrite_notes = result.rewrite_notes
        llm_rewrite = result.llm_rewrite
        if force_rewrite:
            rewrite = await self._rewrite(
                result,
                normalized_request.context,
                include_notes=True,
            )
            if rewrite.recommendation:
                recommendation = rewrite.recommendation
                llm_rewrite = True
            rewrite_notes = rewrite.notes

        if (
            recommendation != result.recommendation
            or rewrite_notes != result.rewrite_notes
            or llm_rewrite != result.llm_rewrite
        ):
            return replace(
                result,
                recommendation=recommendation,
                rewrite_notes=rewrite_notes,
                llm_rewrite=llm_rewrite,
            )

        return result

    def _select_provider(self, language: str) -> WritingFeedbackProvider:
        for provider in self.providers:
            if provider.supports(language):
                return provider

        raise WritingFeedbackError(
            f"No writing feedback provider supports {language!r}."
        )

    async def _rewrite(
        self,
        result: WritingFeedbackResult,
        context: dict,
        *,
        include_notes: bool = False,
    ) -> WritingRewriteResult:
        if self.rewrite_provider is None:
            return WritingRewriteResult(result.recommendation or "", ())

        request = WritingRewriteRequest(
            text=result.source_text,
            language=result.language,
            score=result.score,
            issues=result.issues,
            conversation_context=tuple(context.get("conversation_context") or ()),
            include_notes=include_notes,
            extra_instructions=str(context.get("llm_extra_instructions") or ""),
            target_level=result.target_level or self.target_level,
        )

        try:
            rewrite = await asyncio.to_thread(
                self.rewrite_provider.rewrite_sync,
                request,
            )
        except WritingRewriteUnavailable as exc:
            log.info("Writing rewrite skipped: %s", exc)
            return WritingRewriteResult(result.recommendation or "", ())
        except WritingRewriteInvalidResponse as exc:
            log.info("Writing rewrite returned unusable response: %s", exc)
            return WritingRewriteResult(result.recommendation or "", ())
        except requests.RequestException as exc:
            log.info("Writing rewrite request failed: %s", exc)
            return WritingRewriteResult(result.recommendation or "", ())
        except Exception:
            log.warning("Unexpected writing rewrite provider failure.", exc_info=True)
            return WritingRewriteResult(result.recommendation or "", ())

        if rewrite is None:
            return WritingRewriteResult(result.recommendation or "", ())

        recommendation = rewrite.recommendation.strip()
        if not recommendation or recommendation == result.source_text.strip():
            return WritingRewriteResult(result.recommendation or "", ())

        return WritingRewriteResult(
            recommendation=recommendation,
            notes=tuple(note.strip() for note in rewrite.notes if note.strip()),
        )


class GrammalecteWritingFeedbackProvider:
    name = "grammalecte"

    def __init__(self, languages: Iterable[str] = ("fr",)):
        self.languages = {language.casefold() for language in languages}
        self._engine = None

    def supports(self, language: str) -> bool:
        return language.casefold() in self.languages

    def check_sync(
        self, request: WritingFeedbackRequest
    ) -> WritingFeedbackResult:
        engine = self._load_engine()
        raw_errors = engine.parse(request.text, "FR", False)
        issues = tuple(self._issue_from_error(error) for error in raw_errors)
        score = score_issues(request.text, issues)
        recommendation = build_recommendation(request.text, issues)

        return WritingFeedbackResult(
            score=score,
            language=request.language,
            source_text=request.text,
            provider=self.name,
            issues=issues,
            recommendation=recommendation,
            target_level=request.target_level,
            estimated_level=level_for_score(score),
            summary=(
                "Rule-based check complete; focus on the listed corrections "
                f"to make the sentence clearer and more fluent ({request.target_level})."
            ),
            strengths=("Meaning is understandable from the original sentence.",)
            if score >= 45
            else (),
            criteria=derived_criteria(score),
            next_step=(
                "Rewrite the sentence once using a connector or a more precise verb."
            ),
        )

    def _load_engine(self):
        if self._engine is not None:
            return self._engine

        try:
            from grammalecte.fr import gc_engine
        except ImportError as exc:
            raise WritingFeedbackError(
                "Grammalecte is not installed. Install grammalecte or disable "
                "WRITING_FEEDBACK_ENABLED."
            ) from exc

        gc_engine.load()
        self._engine = gc_engine
        return self._engine

    @staticmethod
    def _issue_from_error(error) -> WritingFeedbackIssue:
        suggestions = error.get("aSuggestions") or ()
        return WritingFeedbackIssue(
            start=int(error.get("nStart", 0)),
            end=int(error.get("nEnd", 0)),
            message=str(error.get("sMessage", "Writing issue detected.")),
            issue_type=str(error.get("sType", "grammar")),
            suggestions=tuple(str(item) for item in suggestions if str(item).strip()),
        )


class LLMWritingFeedbackProvider:
    """LLM-backed grammar checker compatible with any OpenAI-compatible API."""

    DEFAULT_SYSTEM_PROMPT = (
        "You are a language coach focused on fluent, natural sentence production. "
        "Return only JSON. Analyze the text in the requested language and do not "
        "translate it to English. Judge how clearly and naturally the sentence "
        "communicates through grammatical control, vocabulary range, sentence "
        "variety, cohesion, and accuracy. Preserve meaning, names, links, emojis, "
        "tone, and Discord-style casualness. Only report real issues and concrete "
        "improvements."
    )

    def __init__(
        self,
        languages: Iterable[str] = ("fr",),
        *,
        client: Optional[OpenAICompatibleLLMClient] = None,
        api_key: str = "",
        base_url: str = DEFAULT_OPENCODE_BASE_URL,
        model: str = DEFAULT_OPENCODE_MODEL,
        timeout_seconds: float = 15.0,
        rate_limit_cooldown_seconds: float = 300.0,
        session=None,
        name: Optional[str] = None,
    ):
        self.languages = {language.casefold() for language in languages}
        self.client = client or OpenAICompatibleLLMClient(
            LLMProviderConfig(
                name=name or "opencode",
                api_key=api_key,
                base_url=base_url,
                model=model,
                timeout_seconds=timeout_seconds,
                rate_limit_cooldown_seconds=rate_limit_cooldown_seconds,
            ),
            session=session,
        )
        self.name = name or getattr(self.client, "name", "opencode") or "opencode"

    def supports(self, language: str) -> bool:
        return language.casefold() in self.languages

    def check_sync(
        self, request: WritingFeedbackRequest
    ) -> WritingFeedbackResult:
        try:
            data = self.client.complete_json(
                system_prompt=self.DEFAULT_SYSTEM_PROMPT,
                user_prompt=self.user_prompt(request),
                max_tokens=1024,
                temperature=0.1,
            )
        except LLMError as exc:
            raise WritingFeedbackError(
                f"{self.name} failed to check writing: {exc}"
            ) from exc

        return self.result_from_data(request, data)

    @staticmethod
    def user_prompt(request: WritingFeedbackRequest) -> str:
        target_level = normalize_target_level(request.target_level)
        return (
            f"Language: {request.language}\n"
            f"Goal: {target_level}\n"
            f"Text to check:\n{request.text}\n\n"
            "Assess this sentence for fluent, natural sentence production. "
            "Prioritize meaning, grammar control, vocabulary precision, sentence "
            "variety, cohesion, register, and accuracy without changing the "
            "writer's meaning.\n"
            "Score 0-100 for how fluent and natural the sentence is now.\n"
            "Return exactly this JSON shape:\n"
            '{"score": 0, "estimated_level": "B1", '
            '"summary": "One concise coaching sentence.", '
            '"strengths": ["One real strength."], '
            '"criteria": {"grammar": 0, "vocabulary": 0, '
            '"sentence_variety": 0, "cohesion": 0, "accuracy": 0}, '
            '"issues": [{"start": 0, "end": 0, '
            '"message": "Brief explanation.", "issue_type": "grammar", '
            '"suggestions": ["Correction."], '
            '"improvement_move": "How to make this sound more fluent."}], '
            '"recommendation": "One complete, more fluent rewrite or empty string.", '
            '"upgrade_notes": ["Short English note on why the rewrite is stronger."], '
            '"next_step": "One short practice step."}\n'
            "Rules: start and end are zero-based character offsets into the "
            "original text; keep explanations concise; suggestions are direct "
            "replacements; the rewrite must stay natural and avoid inflated or "
            "artificially academic language; if the sentence is already strong, "
            "give high subscores, an empty issues list, and an empty recommendation."
        )

    def result_from_data(
        self,
        request: WritingFeedbackRequest,
        data: dict,
    ) -> WritingFeedbackResult:
        issues = []
        raw_issues = data.get("issues") or ()
        if isinstance(raw_issues, list):
            for raw_issue in raw_issues:
                if not isinstance(raw_issue, dict):
                    continue
                message = str(raw_issue.get("message") or "").strip()
                if not message:
                    continue
                start = _safe_int(raw_issue.get("start"), 0)
                end = _safe_int(raw_issue.get("end"), start)
                start = max(0, min(start, len(request.text)))
                end = max(start, min(end, len(request.text)))
                suggestions = raw_issue.get("suggestions") or ()
                if isinstance(suggestions, str):
                    suggestions = (suggestions,)
                if not isinstance(suggestions, (list, tuple)):
                    suggestions = ()
                safe_suggestions = tuple(
                    str(item).strip()
                    for item in suggestions
                    if str(item).strip()
                )
                issue_type = str(
                    raw_issue.get("issue_type")
                    or raw_issue.get("type")
                    or "grammar"
                ).strip().casefold()
                b2_move = str(
                    raw_issue.get("improvement_move")
                    or raw_issue.get("improvement")
                    or raw_issue.get("b2_move")
                    or raw_issue.get("b2_tip")
                    or raw_issue.get("tip")
                    or ""
                ).strip()
                issues.append(
                    WritingFeedbackIssue(
                        start=start,
                        end=end,
                        message=message,
                        issue_type=issue_type,
                        suggestions=safe_suggestions,
                        b2_move=b2_move,
                    )
                )

        issues_tuple = tuple(issues)
        raw_score = data.get("score")
        score = _safe_score(raw_score)
        if score is None:
            score = score_issues(request.text, issues_tuple)

        recommendation = str(
            data.get("recommendation")
            or data.get("b2_model_sentence")
            or data.get("model_sentence")
            or ""
        ).strip()
        if not recommendation or recommendation == request.text.strip():
            recommendation = build_recommendation(request.text, issues_tuple)

        raw_criteria = data.get("criteria")
        criteria = derived_criteria(score)
        if isinstance(raw_criteria, dict):
            for key in COACHING_CRITERIA:
                value = _safe_score(raw_criteria.get(key))
                if value is not None:
                    criteria[key] = value

        estimated_level = str(
            data.get("estimated_level") or data.get("level") or ""
        ).strip().upper()
        if estimated_level not in CEFR_LEVELS:
            estimated_level = level_for_score(score)

        raw_notes = (
            data.get("upgrade_notes")
            or data.get("rewrite_notes")
            or data.get("notes")
            or ()
        )
        if isinstance(raw_notes, str):
            raw_notes = (raw_notes,)
        if not isinstance(raw_notes, (list, tuple)):
            raw_notes = ()
        upgrade_notes = tuple(
            str(note).strip() for note in raw_notes if str(note).strip()
        )
        strengths = tuple(
            str(item).strip()
            for item in (
                data.get("strengths")
                if isinstance(data.get("strengths"), (list, tuple))
                else ()
            )
            if str(item).strip()
        )

        return WritingFeedbackResult(
            score=score,
            language=request.language,
            source_text=request.text,
            provider=self.name,
            issues=issues_tuple,
            recommendation=recommendation,
            rewrite_notes=upgrade_notes,
            target_level=normalize_target_level(request.target_level),
            estimated_level=estimated_level,
            summary=str(data.get("summary") or "").strip(),
            strengths=strengths,
            criteria=criteria,
            next_step=str(data.get("next_step") or "").strip(),
        )


class GeminiWritingRewriteProvider:
    BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
    REWRITE_MAX_OUTPUT_TOKENS = 768
    REWRITE_WITH_NOTES_MAX_OUTPUT_TOKENS = 2048
    REWRITE_WITH_NOTES_RETRY_MAX_OUTPUT_TOKENS = 4096
    DEFAULT_SYSTEM_PROMPT = (
        "You help language learners produce fluent, natural sentences. Return only "
        "JSON. The recommendation must be one complete, more fluent rewrite of "
        "the user's sentence in the requested language. Upgrade grammar, "
        "vocabulary precision, sentence variety, and cohesion without becoming "
        "academic or losing the original meaning, person, tense, tone, names, "
        "links, emojis, or Discord-style casualness. Do not translate to English."
    )
    name = "gemini"

    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        timeout_seconds: float = 4.0,
        rate_limit_cooldown_seconds: float = 300.0,
        extra_instructions: str = "",
        session=None,
    ):
        self.api_key = api_key
        self.models = tuple(item.strip() for item in model.split(",") if item.strip())
        self.model = self.models[0] if self.models else ""
        self.timeout_seconds = timeout_seconds
        self.rate_limit_cooldown_seconds = max(0.0, rate_limit_cooldown_seconds)
        self.extra_instructions = extra_instructions.strip()
        self.session = session or requests.Session()
        self._cooldown_until = 0.0

    @property
    def available(self):
        return bool(self.api_key and self.models)

    def rewrite_sync(
        self, request: WritingRewriteRequest
    ) -> Optional[WritingRewriteResult]:
        if not self.available:
            return None
        if self._is_cooling_down():
            remaining = int(max(1, self._cooldown_until - time.monotonic()))
            raise WritingRewriteUnavailable(
                f"Gemini rate-limit cooldown active for {remaining}s"
            )

        rate_limited_models = []
        transient_failed_models = []
        last_error = None
        for model in self.models:
            try:
                return self._rewrite_with_model(request, model)
            except requests.Timeout as exc:
                transient_failed_models.append(model)
                last_error = exc
                continue
            except requests.HTTPError as exc:
                status_code = (
                    exc.response.status_code if exc.response is not None else None
                )
                if status_code == 429:
                    rate_limited_models.append(model)
                    last_error = exc
                    continue
                if status_code in {502, 503, 504}:
                    transient_failed_models.append(model)
                    last_error = exc
                    continue
                raise

        if rate_limited_models:
            self._start_rate_limit_cooldown(
                last_error.response if last_error is not None else None
            )
            raise WritingRewriteUnavailable(
                "Gemini returned 429 Too Many Requests for all configured "
                f"rewrite models: {', '.join(rate_limited_models)}"
            ) from last_error

        if transient_failed_models:
            raise WritingRewriteUnavailable(
                "Gemini rewrite models were temporarily unavailable: "
                f"{', '.join(transient_failed_models)}"
            ) from last_error

        return None

    def _rewrite_with_model(
        self, request: WritingRewriteRequest, model: str
    ) -> Optional[WritingRewriteResult]:
        max_output_tokens = self.max_output_tokens_for(request)
        try:
            return self._rewrite_with_model_once(
                request,
                model,
                max_output_tokens=max_output_tokens,
            )
        except WritingRewriteInvalidResponse as exc:
            if not request.include_notes or not exc.is_max_tokens:
                raise
            return self._rewrite_with_model_once(
                request,
                model,
                max_output_tokens=self.REWRITE_WITH_NOTES_RETRY_MAX_OUTPUT_TOKENS,
            )

    def _rewrite_with_model_once(
        self,
        request: WritingRewriteRequest,
        model: str,
        *,
        max_output_tokens: int,
    ) -> Optional[WritingRewriteResult]:
        response = self.session.post(
            self.endpoint_for_model(model),
            headers={
                "x-goog-api-key": self.api_key,
                "Content-Type": "application/json",
            },
            json={
                "system_instruction": {
                    "parts": [{"text": self.system_prompt(request.extra_instructions)}],
                },
                "contents": [
                    {
                        "role": "user",
                        "parts": [{"text": self.user_prompt(request)}],
                    },
                ],
                "generationConfig": {
                    "temperature": 0.2,
                    "maxOutputTokens": max_output_tokens,
                    "responseMimeType": "application/json",
                    "responseSchema": self.response_schema(request.include_notes),
                },
            },
            timeout=self.timeout_seconds,
        )
        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            raise

        payload = response.json()
        content = self.content_from_payload(payload)
        try:
            data = self.json_from_content(content)
        except json.JSONDecodeError as exc:
            snippet = " ".join(content.split())[:120]
            finish_reason = self.finish_reason_from_payload(payload)
            if finish_reason:
                snippet = f"{snippet} [finishReason={finish_reason}]"
            error = WritingRewriteInvalidResponse(
                f"Gemini returned non-JSON content: {snippet!r}"
            )
            error.finish_reason = finish_reason
            raise error from exc
        return self.rewrite_result_from_data(data, include_notes=request.include_notes)

    @classmethod
    def max_output_tokens_for(cls, request: WritingRewriteRequest) -> int:
        if request.include_notes:
            return cls.REWRITE_WITH_NOTES_MAX_OUTPUT_TOKENS
        return cls.REWRITE_MAX_OUTPUT_TOKENS

    def _is_cooling_down(self) -> bool:
        return time.monotonic() < self._cooldown_until

    def _start_rate_limit_cooldown(self, response) -> None:
        retry_after = response.headers.get("Retry-After") if response else None
        try:
            cooldown_seconds = float(retry_after) if retry_after else None
        except ValueError:
            cooldown_seconds = None

        if cooldown_seconds is None:
            cooldown_seconds = self.rate_limit_cooldown_seconds

        self._cooldown_until = time.monotonic() + max(0.0, cooldown_seconds)

    def system_prompt(self, extra_instructions: str = ""):
        instructions = (extra_instructions or self.extra_instructions).strip()
        if not instructions:
            return self.DEFAULT_SYSTEM_PROMPT
        return (
            f"{self.DEFAULT_SYSTEM_PROMPT}\n\n"
            f"Additional correction instructions:\n{instructions}"
        )

    @staticmethod
    def user_prompt(request: WritingRewriteRequest):
        issue_lines = []
        for issue in request.issues:
            suggestions = ", ".join(issue.suggestions)
            suffix = f" Suggestions: {suggestions}" if suggestions else ""
            move = f" Improvement move: {issue.improvement}" if issue.improvement else ""
            issue_lines.append(f"- {issue.message}{suffix}{move}")

        issues = "\n".join(issue_lines) if issue_lines else "- No structured issues."
        context = "\n".join(
            f"- {item}" for item in request.conversation_context if item.strip()
        )
        context_block = (
            f"Conversation context:\n{context}\n\n"
            if context
            else "Conversation context:\n- None\n\n"
        )
        target_level = normalize_target_level(request.target_level)
        note_instruction = (
            "Also include notes: 1 to 2 brief English bullet-style explanations. "
            "Each note must be at most 12 words. "
            "Focus primarily on the corrections and the reasoning behind each "
            "correction, naming the fluency improvement. "
            "Return exactly this JSON shape: "
            '{"recommendation":"...","notes":["..."]}.'
            if request.include_notes
            else 'Return exactly this JSON shape: {"recommendation":"..."}.'
        )
        return (
            f"Language: {request.language}\n"
            f"Target proficiency: {target_level}\n"
            f"Current score: {request.score}/100\n"
            f"{context_block}"
            f"Original sentence:\n{request.text}\n\n"
            f"Detected issues:\n{issues}\n\n"
            "Rewrite only the original sentence as one clear, natural sentence "
            f"in {request.language} toward the goal: {target_level}. "
            "Strengthen grammar, vocabulary precision, sentence variety, or "
            "cohesion, but keep it natural and close to the writer's voice. "
            "Use the context only to preserve meaning; do not answer the conversation. "
            f"{note_instruction}"
        )

    @staticmethod
    def recommendation_from_data(data: dict) -> Optional[str]:
        recommendation = str(data.get("recommendation") or "").strip()
        if not recommendation:
            return None
        return recommendation.strip("\"'")

    @classmethod
    def rewrite_result_from_data(
        cls, data: dict, *, include_notes: bool = False
    ) -> Optional[WritingRewriteResult]:
        recommendation = cls.recommendation_from_data(data)
        if not recommendation:
            return None

        notes = ()
        if include_notes:
            raw_notes = (
                data.get("notes")
                or data.get("upgrade_notes")
                or data.get("rewrite_notes")
                or ()
            )
            if isinstance(raw_notes, str):
                raw_notes = (raw_notes,)
            if not isinstance(raw_notes, (list, tuple)):
                raise WritingRewriteInvalidResponse(
                    "Gemini response included invalid rewrite notes"
                )
            notes = tuple(str(note).strip() for note in raw_notes if str(note).strip())

        return WritingRewriteResult(recommendation=recommendation, notes=notes)

    @staticmethod
    def content_from_payload(payload: dict) -> str:
        try:
            parts = payload["candidates"][0]["content"]["parts"]
            text_parts = [
                part.get("text", "")
                for part in parts
                if isinstance(part, dict) and part.get("text")
            ]
            content = "".join(text_parts)
        except (KeyError, IndexError, TypeError) as exc:
            raise WritingRewriteInvalidResponse(
                "Gemini response did not include candidate text"
            ) from exc

        if not isinstance(content, str) or not content.strip():
            raise WritingRewriteInvalidResponse(
                "Gemini response included empty candidate text"
            )

        return content

    @staticmethod
    def finish_reason_from_payload(payload: dict) -> Optional[str]:
        try:
            candidate = payload["candidates"][0]
        except (KeyError, IndexError, TypeError):
            return None

        if not isinstance(candidate, dict):
            return None

        finish_reason = candidate.get("finishReason")
        if finish_reason:
            return str(finish_reason)

        parts = ((candidate.get("content") or {}).get("parts") or [])
        for part in parts:
            if not isinstance(part, dict):
                continue
            finish_reason = part.get("finishReason")
            if finish_reason:
                return str(finish_reason)

        return str(finish_reason) if finish_reason else None

    @staticmethod
    def json_from_content(content: str) -> dict:
        text = content.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip().startswith("```"):
                lines = lines[:-1]
            text = "\n".join(lines).strip()

        try:
            return json.loads(text)
        except json.JSONDecodeError:
            start = text.find("{")
            end = text.rfind("}")
            if start == -1 or end == -1 or end <= start:
                raise
            return json.loads(text[start : end + 1])

    @staticmethod
    def response_schema(include_notes: bool = False) -> dict:
        properties = {
            "recommendation": {
                "type": "STRING",
                "description": "One complete rewrite in the requested language.",
            },
        }
        required = ["recommendation"]

        if include_notes:
            properties["notes"] = {
                "type": "ARRAY",
                "description": (
                    "Short English explanations of the corrections and why each "
                    "correction is needed."
                ),
                "items": {"type": "STRING"},
            }
            required.append("notes")

        return {
            "type": "OBJECT",
            "properties": properties,
            "required": required,
        }

    @classmethod
    def endpoint_for_model(cls, model: str) -> str:
        model_path = model if model.startswith("models/") else f"models/{model}"
        return f"{cls.BASE_URL}/{model_path}:generateContent"


class LLMWritingRewriteProvider(GeminiWritingRewriteProvider):
    """Fluent sentence-suggestion provider using the shared OpenAI-compatible client."""

    name = "opencode"

    def __init__(
        self,
        *,
        client: Optional[OpenAICompatibleLLMClient] = None,
        api_key: str = "",
        base_url: str = DEFAULT_OPENCODE_BASE_URL,
        model: str = DEFAULT_OPENCODE_MODEL,
        timeout_seconds: float = 15.0,
        rate_limit_cooldown_seconds: float = 300.0,
        extra_instructions: str = "",
        session=None,
        name: Optional[str] = None,
    ):
        self.extra_instructions = extra_instructions.strip()
        self.client = client or OpenAICompatibleLLMClient(
            LLMProviderConfig(
                name=name or "opencode",
                api_key=api_key,
                base_url=base_url,
                model=model,
                timeout_seconds=timeout_seconds,
                rate_limit_cooldown_seconds=rate_limit_cooldown_seconds,
            ),
            session=session,
        )
        self.name = name or getattr(self.client, "name", "opencode") or "opencode"

    @property
    def available(self):
        return bool(getattr(self.client, "available", False))

    @property
    def model(self):
        return getattr(self.client, "model", "")

    @property
    def models(self):
        return tuple(getattr(self.client, "models", ()))

    def rewrite_sync(
        self, request: WritingRewriteRequest
    ) -> Optional[WritingRewriteResult]:
        if not self.available:
            return None
        if getattr(self.client, "_cooldown_until", 0.0) > time.monotonic():
            remaining = int(
                max(1, self.client._cooldown_until - time.monotonic())
            )
            raise WritingRewriteUnavailable(
                f"{self.name} rate-limit cooldown active for {remaining}s"
            )

        max_output_tokens = self.max_output_tokens_for(request)
        try:
            try:
                data = self._rewrite_once(
                    request,
                    max_output_tokens=max_output_tokens,
                )
            except LLMInvalidResponse as exc:
                if not request.include_notes or not exc.is_max_tokens:
                    raise
                data = self._rewrite_once(
                    request,
                    max_output_tokens=(
                        self.REWRITE_WITH_NOTES_RETRY_MAX_OUTPUT_TOKENS
                    ),
                )
        except LLMInvalidResponse as exc:
            error = WritingRewriteInvalidResponse(str(exc))
            error.finish_reason = exc.finish_reason
            raise error from exc
        except LLMRateLimitError as exc:
            raise WritingRewriteUnavailable(str(exc)) from exc
        except (LLMUnavailableError, LLMConfigurationError) as exc:
            raise WritingRewriteUnavailable(str(exc)) from exc
        except LLMError as exc:
            raise WritingRewriteUnavailable(str(exc)) from exc

        return self.rewrite_result_from_data(
            data,
            include_notes=request.include_notes,
        )

    def _rewrite_once(
        self,
        request: WritingRewriteRequest,
        *,
        max_output_tokens: int,
    ) -> dict:
        return self.client.complete_json(
            system_prompt=self.system_prompt(request.extra_instructions),
            user_prompt=self.user_prompt(request),
            max_tokens=max_output_tokens,
            temperature=0.2,
        )


def score_issues(text: str, issues: Iterable[WritingFeedbackIssue]) -> int:
    issue_list = list(issues)
    if not issue_list:
        return 100

    word_count = max(1, len(text.split()))
    penalty = 0
    for issue in issue_list:
        issue_type = issue.issue_type.casefold()
        if "orth" in issue_type or "spell" in issue_type:
            penalty += 8
        elif "typo" in issue_type or "nbsp" in issue_type:
            penalty += 3
        else:
            penalty += 12

    density_penalty = max(0, len(issue_list) - 1) * 3
    short_text_penalty = 8 if word_count <= 4 and issue_list else 0

    return _clamp_score(100 - penalty - density_penalty - short_text_penalty)


def build_recommendation(
    text: str, issues: Iterable[WritingFeedbackIssue]
) -> Optional[str]:
    replacements = []
    for issue in issues:
        if not issue.suggestions:
            continue
        if issue.start < 0 or issue.end <= issue.start or issue.end > len(text):
            continue
        replacements.append((issue.start, issue.end, issue.suggestions[0]))

    if not replacements:
        return None

    recommendation = text
    for start, end, replacement in sorted(replacements, reverse=True):
        recommendation = recommendation[:start] + replacement + recommendation[end:]

    if recommendation == text:
        return None
    return recommendation


def normalize_target_level(value) -> str:
    raw = str(value or DEFAULT_TARGET_LEVEL).strip()
    if not raw:
        return DEFAULT_TARGET_LEVEL
    upper = raw.upper()
    if upper in CEFR_LEVELS:
        return upper
    return raw[:40]


def level_for_score(score: int) -> str:
    score = _clamp_score(score)
    if score <= 20:
        return "A1"
    if score <= 40:
        return "A2"
    if score <= 60:
        return "B1"
    if score <= 80:
        return "B2"
    if score <= 92:
        return "C1"
    return "C2"


def derived_criteria(score: int) -> Dict[str, int]:
    score = _clamp_score(score)
    return {key: score for key in COACHING_CRITERIA}


def _clamp_score(value: int) -> int:
    try:
        score = int(value)
    except (TypeError, ValueError):
        score = 0
    return max(0, min(100, score))


def _safe_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_score(value) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        score = int(value)
    except (TypeError, ValueError):
        return None
    return _clamp_score(score)
