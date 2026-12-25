import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional, Tuple

import requests


log = logging.getLogger(__name__)

DEFAULT_OPENCODE_BASE_URL = "https://opencode.ai/zen/go/v1"
DEFAULT_OPENCODE_MODEL = "deepseek-v4.1-flash"


class LLMError(Exception):
    """Raised when an LLM request cannot be completed."""


class LLMConfigurationError(LLMError):
    """Raised when the configured LLM provider is missing required settings."""


class LLMRateLimitError(LLMError):
    """Raised when the LLM provider is rate-limited or cooling down."""


class LLMUnavailableError(LLMError):
    """Raised when the LLM provider is temporarily unavailable."""


class LLMInvalidResponse(LLMError):
    """Raised when an LLM response cannot be parsed or used."""

    def __init__(self, message: str, *, finish_reason: Optional[str] = None):
        super().__init__(message)
        self.finish_reason = finish_reason

    @property
    def is_max_tokens(self) -> bool:
        return str(self.finish_reason or "").casefold() in {
            "length",
            "max_tokens",
            "max_output_tokens",
        }


@dataclass(frozen=True)
class LLMProviderConfig:
    name: str
    api_key: str
    base_url: str
    model: str
    timeout_seconds: float = 15.0
    rate_limit_cooldown_seconds: float = 60.0
    reasoning_effort: str = "none"

    @property
    def models(self):
        return tuple(
            item.strip()
            for item in str(self.model or "").split(",")
            if item.strip()
        )

    @property
    def available(self) -> bool:
        return bool(self.api_key and self.models and self.base_url)


@dataclass(frozen=True)
class LLMCompletion:
    content: str
    model: str
    finish_reason: Optional[str] = None
    usage: dict = field(default_factory=dict)
    cost: Optional[float] = None
    list_cost: Optional[float] = None
    latency_seconds: float = 0.0


class OpenAICompatibleLLMClient:
    """Small OpenAI-compatible chat-completions client used by all LLM features.

    The provider is selected entirely through :class:`LLMProviderConfig`, so
    OpenCode Go, OpenCode Zen, OpenRouter, Groq, or any other
    OpenAI-compatible endpoint can be swapped by changing configuration instead
    of application code.
    """

    def __init__(
        self,
        config: Optional[LLMProviderConfig] = None,
        *,
        name: str = "opencode",
        api_key: str = "",
        base_url: str = DEFAULT_OPENCODE_BASE_URL,
        model: str = DEFAULT_OPENCODE_MODEL,
        timeout_seconds: float = 15.0,
        rate_limit_cooldown_seconds: float = 60.0,
        reasoning_effort: str = "none",
        session=None,
    ):
        if config is None:
            config = LLMProviderConfig(
                name=name,
                api_key=api_key,
                base_url=base_url,
                model=model,
                timeout_seconds=timeout_seconds,
                rate_limit_cooldown_seconds=rate_limit_cooldown_seconds,
                reasoning_effort=reasoning_effort,
            )

        self.config = config
        self.name = config.name
        self.api_key = config.api_key
        self.base_url = config.base_url.rstrip("/")
        self.models = config.models
        self.model = self.models[0] if self.models else ""
        self.timeout_seconds = config.timeout_seconds
        self.rate_limit_cooldown_seconds = max(
            0.0,
            config.rate_limit_cooldown_seconds,
        )
        self.reasoning_effort = str(config.reasoning_effort or "").strip()
        self.session = session or requests.Session()
        self.opencode_session_id = str(uuid.uuid4())
        self._cooldown_until = 0.0

    @property
    def available(self) -> bool:
        return bool(self.api_key and self.models and self.base_url)

    @property
    def endpoint(self) -> str:
        return f"{self.base_url}/chat/completions"

    def complete(
        self,
        messages,
        *,
        max_tokens: int = 1024,
        temperature: float = 0.1,
        json_mode: bool = True,
    ) -> LLMCompletion:
        if not self.available:
            raise LLMConfigurationError(
                f"{self.name} requires an API key, base URL, and model."
            )
        if self.is_cooling_down():
            remaining = int(max(1, self._cooldown_until - time.monotonic()))
            raise LLMRateLimitError(
                f"{self.name} rate-limit cooldown active for {remaining}s."
            )

        last_error = None
        rate_limited_response = None
        tried_models = []
        for model in self.models:
            tried_models.append(model)
            try:
                return self._complete_with_model(
                    model,
                    messages,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    json_mode=json_mode,
                )
            except requests.Timeout as exc:
                last_error = exc
                continue
            except requests.HTTPError as exc:
                response = getattr(exc, "response", None)
                if getattr(response, "status_code", None) == 429:
                    rate_limited_response = response
                last_error = exc
                continue
            except requests.RequestException as exc:
                last_error = exc
                continue

        if rate_limited_response is not None:
            self._start_rate_limit_cooldown(rate_limited_response)
            raise LLMRateLimitError(
                f"{self.name} returned 429 Too Many Requests for models: "
                f"{', '.join(tried_models)}."
            ) from last_error

        raise LLMUnavailableError(
            f"{self.name} failed with every configured model: "
            f"{', '.join(tried_models) or 'none'}."
        ) from last_error

    def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 1024,
        temperature: float = 0.1,
        json_mode: bool = True,
    ) -> dict:
        data, _completion = self.complete_json_with_metadata(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            json_mode=json_mode,
        )
        return data

    def complete_json_with_metadata(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 1024,
        temperature: float = 0.1,
        json_mode: bool = True,
    ) -> Tuple[dict, LLMCompletion]:
        completion = self.complete(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=max_tokens,
            temperature=temperature,
            json_mode=json_mode,
        )
        data = parse_json_content(
            completion.content,
            provider_name=self.name,
            finish_reason=completion.finish_reason,
        )
        if not isinstance(data, dict):
            raise LLMInvalidResponse(
                f"{self.name} returned JSON that was not an object.",
                finish_reason=completion.finish_reason,
            )
        return data, completion

    def _complete_with_model(
        self,
        model: str,
        messages,
        *,
        max_tokens: int,
        temperature: float,
        json_mode: bool,
    ) -> LLMCompletion:
        started_at = time.monotonic()
        payload = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        response = self._post(payload)
        if (
            json_mode
            and getattr(response, "status_code", None) == 400
            and "response_format" in payload
            and self._looks_like_json_mode_error(response)
        ):
            # Some OpenAI-compatible models do not implement JSON response mode.
            payload.pop("response_format", None)
            response = self._post(payload)

        response.raise_for_status()

        try:
            response_payload = response.json()
        except ValueError as exc:
            raise LLMInvalidResponse(
                f"{self.name} returned a non-JSON HTTP response."
            ) from exc

        content, finish_reason = self.content_from_payload(response_payload)
        if not content.strip():
            raise LLMInvalidResponse(
                f"{self.name} returned empty content.",
                finish_reason=finish_reason,
            )

        usage = normalize_usage(
            response_payload.get("usage") if isinstance(response_payload, dict) else None
        )
        return LLMCompletion(
            content=content,
            model=model,
            finish_reason=finish_reason,
            usage=usage,
            cost=usage.get("cost"),
            list_cost=usage.get("list_cost"),
            latency_seconds=time.monotonic() - started_at,
        )

    @staticmethod
    def _looks_like_json_mode_error(response) -> bool:
        try:
            text = str(response.text or "").casefold()
        except Exception:
            return False
        return any(
            marker in text
            for marker in (
                "response_format",
                "json_object",
                "json_schema",
                "structured output",
            )
        )

    def _post(self, payload):
        return self.session.post(
            self.endpoint,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "x-opencode-session": self.opencode_session_id,
            },
            json=payload,
            timeout=self.timeout_seconds,
        )

    @staticmethod
    def content_from_payload(payload: dict):
        choices = payload.get("choices") if isinstance(payload, dict) else None
        if not isinstance(choices, list) or not choices:
            raise LLMInvalidResponse("LLM response did not include choices.")

        choice = choices[0] if isinstance(choices[0], dict) else {}
        message = choice.get("message") if isinstance(choice, dict) else {}
        if not isinstance(message, dict):
            message = {}
        content = message.get("content")

        if isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, dict):
                    parts.append(str(part.get("text") or ""))
                elif part is not None:
                    parts.append(str(part))
            content = "".join(parts)

        if content is None:
            content = ""
        if not isinstance(content, str):
            content = str(content)

        finish_reason = choice.get("finish_reason") or choice.get("finishReason")
        if finish_reason is not None:
            finish_reason = str(finish_reason)
        return content, finish_reason

    def cached_key(self) -> str:
        return f"{self.name}:{self.base_url}:{','.join(self.models)}"

    def is_cooling_down(self) -> bool:
        return time.monotonic() < self._cooldown_until

    def _start_rate_limit_cooldown(self, response) -> None:
        retry_after = response.headers.get("Retry-After") if response else None
        try:
            cooldown_seconds = float(retry_after) if retry_after else None
        except (TypeError, ValueError):
            cooldown_seconds = None

        if cooldown_seconds is None:
            cooldown_seconds = self.rate_limit_cooldown_seconds

        self._cooldown_until = time.monotonic() + max(0.0, cooldown_seconds)


def normalize_usage(raw_usage) -> dict:
    if not isinstance(raw_usage, dict):
        return {}

    prompt_details = raw_usage.get("prompt_tokens_details") or {}
    completion_details = raw_usage.get("completion_tokens_details") or {}
    opencode = raw_usage.get("opencode") or {}
    if not isinstance(prompt_details, dict):
        prompt_details = {}
    if not isinstance(completion_details, dict):
        completion_details = {}
    if not isinstance(opencode, dict):
        opencode = {}

    input_tokens = _int_or_zero(
        raw_usage.get("prompt_tokens", raw_usage.get("input_tokens"))
    )
    output_tokens = _int_or_zero(
        raw_usage.get("completion_tokens", raw_usage.get("output_tokens"))
    )
    total_tokens = _int_or_zero(raw_usage.get("total_tokens"))
    if not total_tokens:
        total_tokens = input_tokens + output_tokens

    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "reasoning_tokens": _int_or_zero(
            completion_details.get("reasoning_tokens")
        ),
        "cached_tokens": _int_or_zero(prompt_details.get("cached_tokens")),
        "cost": _float_or_none(raw_usage.get("cost")),
        "list_cost": _float_or_none(opencode.get("list_cost")),
        "allowance": _float_or_none(opencode.get("allowance")),
        "billing_source": str(opencode.get("billing_source") or ""),
    }


def _int_or_zero(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _float_or_none(value):
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_json_content(
    content: str,
    *,
    provider_name: str = "LLM",
    finish_reason: Optional[str] = None,
) -> dict:
    text = str(content or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()

    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                pass
        snippet = " ".join(text.split())[:120]
        suffix = f" [finishReason={finish_reason}]" if finish_reason else ""
        raise LLMInvalidResponse(
            f"{provider_name} returned non-JSON content: {snippet!r}{suffix}",
            finish_reason=finish_reason,
        ) from exc
