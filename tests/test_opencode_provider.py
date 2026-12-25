import json

import pytest
import requests

from bot import config
from bot.core.llm import (
    LLMProviderConfig,
    LLMRateLimitError,
    OpenAICompatibleLLMClient,
)
from bot.core.translation import (
    LanguagePair,
    OpenCodeTranslateProvider,
    TranslationRequest,
)
from bot.core.writing_feedback import (
    LLMWritingFeedbackProvider,
    LLMWritingRewriteProvider,
    WritingFeedbackRequest,
    WritingRewriteRequest,
)


class FakeHTTPSession:
    def __init__(self, post):
        self.post = post


def chat_response(content, *, finish_reason="stop", status_code=200):
    response = requests.Response()
    response.status_code = status_code
    if isinstance(content, str):
        response._content = (
            '{"choices":[{"message":{"content":'
            + json.dumps(content)
            + '},"finish_reason":"'
            + finish_reason
            + '"}]}'
        ).encode("utf-8")
    else:
        response._content = json.dumps(content).encode("utf-8")
    return response


def test_opencode_translate_provider_sends_openai_compatible_request():
    captured = {}

    def fake_post(url, headers, json, timeout):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        captured["timeout"] = timeout
        return chat_response('{"translated_text":"Bonjour"}')

    provider = OpenCodeTranslateProvider(
        [LanguagePair("en", "fr")],
        api_key="test-key",
        session=FakeHTTPSession(fake_post),
    )

    result = provider.translate_sync(
        TranslationRequest("Hello", LanguagePair("en", "fr"))
    )

    assert result.translated_text == "Bonjour"
    assert result.provider == "opencode"
    assert captured["url"] == "https://opencode.ai/zen/go/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer test-key"
    assert captured["headers"]["x-opencode-session"]
    assert captured["json"]["model"] == "deepseek-v4.1-flash"
    assert captured["json"]["reasoning_effort"] == "none"


def test_opencode_translate_provider_redacts_before_api_and_restores():
    captured = {}

    def fake_post(url, headers, json, timeout):
        captured["payload"] = json
        return chat_response(
            '{"translated_text":"Contactez [[PII_2]] à [[PII_1]]"}'
        )

    provider = OpenCodeTranslateProvider(
        [LanguagePair("en", "fr")],
        api_key="test-key",
        session=FakeHTTPSession(fake_post),
    )

    result = provider.translate_sync(
        TranslationRequest(
            "Email Alice at alice@example.com",
            LanguagePair("en", "fr"),
            context={"redaction_names": ["Alice"]},
        )
    )

    sent_text = captured["payload"]["messages"][1]["content"]
    assert "Alice" not in sent_text
    assert "alice@example.com" not in sent_text
    assert "[[PII_1]]" in sent_text
    assert result.translated_text == "Contactez Alice à alice@example.com"
    assert result.metadata["api_called"] is True
    assert result.metadata["redaction_count"] >= 2


def test_opencode_translate_provider_batches_requests():
    calls = []

    def fake_post(url, headers, json, timeout):
        calls.append(json)
        return chat_response(
            '{"translations":[{"id":"0","translated_text":"Bonjour"},'
            '{"id":"1","translated_text":"Au revoir"}]}'
        )

    provider = OpenCodeTranslateProvider(
        [LanguagePair("en", "fr")],
        api_key="test-key",
        session=FakeHTTPSession(fake_post),
    )

    results = provider.translate_many_sync(
        (
            TranslationRequest("Hello", LanguagePair("en", "fr")),
            TranslationRequest("Bye", LanguagePair("en", "fr")),
        )
    )

    assert [result.translated_text for result in results] == ["Bonjour", "Au revoir"]
    assert len(calls) == 1


def test_openai_client_tries_next_model_after_http_error():
    failed_response = chat_response({}, status_code=400)
    ok_response = chat_response('{"translated_text":"Bonjour"}')
    seen = []

    def fake_post(url, headers, json, timeout):
        seen.append(json["model"])
        if json["model"] == "model-one":
            return failed_response
        return ok_response

    client = OpenAICompatibleLLMClient(
        LLMProviderConfig(
            name="opencode",
            api_key="key",
            base_url="https://opencode.ai/zen/v1",
            model="model-one,model-two",
        ),
        session=FakeHTTPSession(fake_post),
    )

    data = client.complete_json(system_prompt="sys", user_prompt="user")

    assert data == {"translated_text": "Bonjour"}
    assert seen == ["model-one", "model-two"]


def test_openai_client_returns_usage_and_cost_metadata():
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps(
        {
            "choices": [
                {
                    "message": {
                        "content": '{"translated_text":"Bonjour"}'
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "total_tokens": 120,
                "prompt_tokens_details": {"cached_tokens": 5},
                "completion_tokens_details": {"reasoning_tokens": 0},
                "cost": 0.0001,
                "opencode": {
                    "list_cost": 0.0002,
                    "allowance": 0.00005,
                    "billing_source": "go",
                },
            },
        }
    ).encode("utf-8")

    client = OpenAICompatibleLLMClient(
        LLMProviderConfig(
            name="opencode-go",
            api_key="key",
            base_url="https://opencode.ai/zen/go/v1",
            model="deepseek-v4.1-flash",
        ),
        session=FakeHTTPSession(lambda *args, **kwargs: response),
    )

    data, completion = client.complete_json_with_metadata(
        system_prompt="sys",
        user_prompt="user",
    )

    assert data == {"translated_text": "Bonjour"}
    assert completion.usage["input_tokens"] == 100
    assert completion.usage["output_tokens"] == 20
    assert completion.usage["cached_tokens"] == 5
    assert completion.cost == 0.0001
    assert completion.list_cost == 0.0002
    assert completion.usage["allowance"] == 0.00005
    assert completion.latency_seconds >= 0


def test_openai_client_enters_cooldown_after_rate_limit():
    response = chat_response({}, status_code=429)
    response.headers["Retry-After"] = "12"
    calls = 0

    def fake_post(url, headers, json, timeout):
        nonlocal calls
        calls += 1
        return response

    client = OpenAICompatibleLLMClient(
        LLMProviderConfig(
            name="opencode",
            api_key="key",
            base_url="https://opencode.ai/zen/v1",
            model="model",
        ),
        session=FakeHTTPSession(fake_post),
    )

    with pytest.raises(LLMRateLimitError):
        client.complete_json(system_prompt="sys", user_prompt="user")
    with pytest.raises(LLMRateLimitError, match="cooldown"):
        client.complete_json(system_prompt="sys", user_prompt="user")

    assert calls == 1
    assert client._cooldown_until > 0


def test_llm_writing_feedback_provider_parses_issues_and_suggestions():
    def fake_post(url, headers, json, timeout):
        return chat_response(
            '{"score": 40, "issues": [{"start": 3, "end": 8, '
            '"message": "Use the present tense.", "issue_type": "grammar", '
            '"suggestions": ["vais"]}], "recommendation": "Je vais au magasin."}'
        )

    provider = LLMWritingFeedbackProvider(
        ("fr",),
        api_key="key",
        model="deepseek-v4.1-flash",
        session=FakeHTTPSession(fake_post),
    )

    result = provider.check_sync(
        WritingFeedbackRequest("Je aller au magasin.", "fr")
    )

    assert result.score == 40
    assert result.provider == "opencode"
    assert result.issues[0].suggestions == ("vais",)
    assert result.recommendation == "Je vais au magasin."


def test_llm_writing_feedback_provider_parses_fluency_coaching_fields():
    def fake_post(url, headers, json, timeout):
        return chat_response(
            '{"score": 58, "estimated_level": "B1", '
            '"summary": "Clear meaning needs tighter cohesion.", '
            '"strengths": ["Clear main idea."], '
            '"criteria": {"grammar": 62, "vocabulary": 55, '
            '"sentence_variety": 48, "cohesion": 52, "accuracy": 70}, '
            '"issues": [{"start": 0, "end": 4, '
            '"message": "Connect the clauses.", "issue_type": "cohesion", '
            '"suggestions": ["Comme"], '
            '"improvement_move": "Use a connector to show the relationship."}], '
            '"recommendation": "Comme il pleuvait, je suis resté à la maison.", '
            '"upgrade_notes": ["Adds a cause-result connector."], '
            '"next_step": "Write two sentences with parce que and comme."}'
        )

    provider = LLMWritingFeedbackProvider(
        ("fr",),
        api_key="key",
        model="deepseek-v4.1-flash",
        session=FakeHTTPSession(fake_post),
    )

    result = provider.check_sync(
        WritingFeedbackRequest("Il pleuvait je suis resté.", "fr", target_level="B2")
    )

    assert result.score == 58
    assert result.estimated_level == "B1"
    assert result.target_level == "B2"
    assert result.summary == "Clear meaning needs tighter cohesion."
    assert result.strengths == ("Clear main idea.",)
    assert result.criteria["sentence_variety"] == 48
    assert result.issues[0].issue_type == "cohesion"
    assert result.issues[0].improvement == "Use a connector to show the relationship."
    assert result.recommendation == "Comme il pleuvait, je suis resté à la maison."
    assert result.rewrite_notes == ("Adds a cause-result connector.",)
    assert result.next_step == "Write two sentences with parce que and comme."


def test_llm_writing_feedback_prompt_targets_fluent_sentence_production():
    prompt = LLMWritingFeedbackProvider.user_prompt(
        WritingFeedbackRequest("Je aller au magasin.", "fr")
    )

    assert "Goal: Fluent" in prompt
    assert "fluent, natural sentence production" in prompt
    assert "sentence_variety" in prompt
    assert '"improvement_move"' in prompt


def test_llm_writing_rewrite_provider_returns_rewrite_and_notes():
    def fake_post(url, headers, json, timeout):
        return chat_response(
            '{"recommendation": "Je vais au magasin.", '
            '"notes": ["Use je vais to conjugate aller."]}'
        )

    provider = LLMWritingRewriteProvider(
        api_key="key",
        model="deepseek-v4.1-flash",
        session=FakeHTTPSession(fake_post),
    )

    rewrite = provider.rewrite_sync(
        WritingRewriteRequest("Je aller au magasin.", "fr", 40, include_notes=True)
    )

    assert rewrite.recommendation == "Je vais au magasin."
    assert rewrite.notes == ("Use je vais to conjugate aller.",)


def test_llm_provider_config_can_swap_to_generic_openai_compatible(monkeypatch):
    monkeypatch.setattr(config, "LLM_PROVIDER", "openrouter")
    monkeypatch.setattr(config, "LLM_API_KEY", "router-key")
    monkeypatch.setattr(config, "LLM_BASE_URL", "https://example.test/v1")
    monkeypatch.setattr(config, "LLM_MODEL", "example/model")

    settings = config.llm_provider_config()

    assert settings.name == "openrouter"
    assert settings.api_key == "router-key"
    assert settings.base_url == "https://example.test/v1"
    assert settings.model == "example/model"


def test_llm_provider_config_uses_opencode_go_with_deepseek(monkeypatch):
    monkeypatch.setattr(config, "LLM_PROVIDER", "opencode-go")
    monkeypatch.setattr(config, "OPENCODE_KEY", "go-key")
    monkeypatch.setattr(config, "OPENCODE_BASE_URL", "https://opencode.ai/zen/go/v1")
    monkeypatch.setattr(config, "OPENCODE_MODEL", "deepseek-v4.1-flash")
    monkeypatch.setattr(config, "LLM_API_KEY", "")
    monkeypatch.setattr(config, "LLM_BASE_URL", "")
    monkeypatch.setattr(config, "LLM_MODEL", "")

    settings = config.llm_provider_config()

    assert settings.name == "opencode-go"
    assert settings.api_key == "go-key"
    assert settings.base_url == "https://opencode.ai/zen/go/v1"
    assert settings.model == "deepseek-v4.1-flash"
    assert settings.reasoning_effort == "none"
