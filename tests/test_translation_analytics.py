from bot.core.translation_analytics import (
    TranslationAnalytics,
    analyze_text,
)


def test_analyze_text_extracts_words_topics_and_emojis():
    analysis = analyze_text(
        "I love Python code and coffee 😂😂 <:party:123>"
    )

    assert analysis.word_counts["python"] == 1
    assert analysis.word_counts["coffee"] == 1
    assert "the" not in analysis.word_counts
    assert "technology" in analysis.topics
    assert "food" in analysis.topics
    assert analysis.emojis["😂"] == 2
    assert analysis.emojis[":party:"] == 1
    assert analysis.word_count > 0


def test_translation_analytics_persists_and_scopes_data(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    analytics = TranslationAnalytics(path)
    analytics.record_translation(
        source_text="I love Python code 😂",
        translated_text="J'adore le code Python 😂",
        source_lang="en",
        target_lang="fr",
        provider="opencode",
        guild_id=111,
        channel_id=222,
        created_at=1000.0,
    )
    analytics.record_translation(
        source_text="Let's eat pizza tonight 🍕",
        translated_text="Mangeons une pizza ce soir 🍕",
        source_lang="en",
        target_lang="fr",
        provider="opencode",
        guild_id=111,
        channel_id=222,
        created_at=1001.0,
    )
    analytics.record_translation(
        source_text="Only emoji 😂",
        translated_text="Only emoji 😂",
        source_lang="fr",
        target_lang="en",
        provider="passthrough",
        guild_id=333,
        channel_id=444,
        was_translated=False,
        created_at=1002.0,
    )

    reopened = TranslationAnalytics(path)
    all_summary = reopened.summary()
    guild_summary = reopened.summary(guild_id=111)

    assert all_summary["total_messages"] == 3
    assert all_summary["messages_translated"] == 2
    assert all_summary["messages_passthrough"] == 1
    assert all_summary["top_words"][0]["word"] in {"python", "love", "code", "pizza"}
    assert any(item["word"] == "python" for item in all_summary["top_words"])
    assert any(item["emoji"] == "😂" and item["count"] == 2 for item in all_summary["emojis"])
    assert any(item["topic"] == "technology" for item in all_summary["topics"])
    assert any(item["topic"] == "food" for item in all_summary["topics"])

    assert guild_summary["total_messages"] == 2
    assert guild_summary["messages_translated"] == 2
    assert any(item["emoji"] == "🍕" for item in guild_summary["emojis"])
    assert all(item["emoji"] != "😂" for item in guild_summary["emojis"]) is False
    assert any(
        item["provider"] == "opencode" and item["count"] == 2
        for item in guild_summary["providers"]
    )


def test_translation_analytics_tracks_api_cost_tokens_and_redactions(tmp_path):
    analytics = TranslationAnalytics(tmp_path / "analytics.sqlite3")
    analytics.record_translation(
        source_text="Alice emailed alice@example.com about Python",
        translated_text="Alice a envoyé un courriel à alice@example.com à propos de Python",
        source_lang="en",
        target_lang="fr",
        provider="opencode",
        guild_id=111,
        api_called=True,
        api_call_share=0.5,
        batch_size=2,
        model="deepseek-v4.1-flash",
        usage={
            "input_tokens": 200,
            "output_tokens": 80,
            "reasoning_tokens": 0,
            "cached_tokens": 20,
            "total_tokens": 280,
        },
        cost=0.0004,
        list_cost=0.0006,
        latency_seconds=1.2,
        redaction_names=["Alice"],
    )
    analytics.record_translation(
        source_text="More Python talk",
        translated_text="Encore du Python",
        source_lang="en",
        target_lang="fr",
        provider="opencode",
        guild_id=111,
        api_called=True,
        api_call_share=0.5,
        batch_size=2,
        model="deepseek-v4.1-flash",
        usage={
            "input_tokens": 200,
            "output_tokens": 80,
            "reasoning_tokens": 0,
            "cached_tokens": 20,
            "total_tokens": 280,
        },
        cost=0.0004,
        list_cost=0.0006,
        latency_seconds=1.2,
    )
    analytics.record_translation(
        source_text="Cached hello",
        translated_text="Bonjour en cache",
        source_lang="en",
        target_lang="fr",
        provider="opencode",
        guild_id=111,
        cache_hit=True,
    )

    summary = analytics.summary()

    assert summary["total_messages"] == 3
    assert summary["messages_translated"] == 3
    assert summary["cache_hits"] == 1
    assert summary["api_messages"] == 2
    assert summary["api_calls"] == 1
    assert summary["average_batch_size"] == 2
    assert summary["input_tokens"] == 200
    assert summary["output_tokens"] == 80
    assert summary["total_tokens"] == 280
    assert abs(summary["cost"] - 0.0004) < 1e-9
    assert abs(summary["list_cost"] - 0.0006) < 1e-9
    assert summary["total_redactions"] >= 2
    assert any(
        item["category"] == "email" and item["count"] == 1
        for item in summary["redaction_categories"]
    )
    assert summary["cost_by_model"][0]["model"] == "deepseek-v4.1-flash"
    assert all(item["word"] != "alice" for item in summary["top_words"])
    assert summary["daily"]


def test_translation_analytics_records_actual_api_requests_once(tmp_path):
    analytics = TranslationAnalytics(tmp_path / "analytics.sqlite3")
    shared_request = {
        "request_key": "batch-request-1",
        "provider": "opencode",
        "model": "deepseek-v4.1-flash",
        "batch_size": 2,
        "usage": {
            "input_tokens": 200,
            "output_tokens": 80,
            "total_tokens": 280,
        },
        "cost": 0.0004,
        "list_cost": 0.0006,
        "latency_seconds": 1.2,
        "created_at": 1000.0,
    }
    for index, text in enumerate(("First message", "Second message")):
        analytics.record_translation(
            source_text=text,
            translated_text="Message traduit",
            source_lang="en",
            target_lang="fr",
            provider="opencode",
            guild_id=111,
            api_called=True,
            batch_size=2,
            model="deepseek-v4.1-flash",
            created_at=1000.0 + index,
            api_request=shared_request,
        )

    summary = analytics.summary()

    assert summary["api_calls"] == 1
    assert isinstance(summary["api_calls"], int)
    assert summary["api_messages"] == 2
    assert summary["average_batch_size"] == 2
    assert summary["input_tokens"] == 200
    assert summary["output_tokens"] == 80
    assert summary["total_tokens"] == 280
    assert abs(summary["cost"] - 0.0004) < 1e-9
    assert summary["daily"][0]["api_calls"] == 1
    assert summary["cost_by_model"][0]["api_calls"] == 1
    assert summary["directions"][0]["api_calls"] == 1
    assert summary["providers"][0]["api_calls"] == 1

    with analytics._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM api_requests").fetchone()[0] == 1
        links = connection.execute(
            "SELECT api_request_id FROM translation_events"
        ).fetchall()
    assert len(links) == 2
    assert links[0][0] is not None
    assert links[0][0] == links[1][0]


def test_translation_analytics_counts_separate_api_requests_as_integers(tmp_path):
    analytics = TranslationAnalytics(tmp_path / "analytics.sqlite3")
    for index in range(2):
        analytics.record_translation(
            source_text=f"Message {index}",
            translated_text="Message traduit",
            source_lang="en",
            target_lang="fr",
            provider="opencode",
            guild_id=111,
            api_request={
                "request_key": f"request-{index}",
                "batch_size": 1,
                "usage": {"total_tokens": 10},
                "latency_seconds": 0.5,
            },
        )

    summary = analytics.summary()

    assert summary["api_calls"] == 2
    assert isinstance(summary["api_calls"], int)
    assert summary["average_batch_size"] == 1


def test_translation_analytics_uses_list_cost_when_billed_cost_is_zero(tmp_path):
    analytics = TranslationAnalytics(tmp_path / "analytics.sqlite3")
    analytics.record_translation(
        source_text="Hello world",
        translated_text="Bonjour le monde",
        source_lang="en",
        target_lang="fr",
        provider="opencode",
        api_called=True,
        api_call_share=1.0,
        model="deepseek-v4.1-flash",
        usage={
            "input_tokens": 28,
            "output_tokens": 9,
            "total_tokens": 37,
            "cost": 0.0,
            "list_cost": 0.0000096,
            "allowance": 0.00000576,
        },
        cost=0.0,
        list_cost=0.0000096,
        latency_seconds=0.5,
    )

    summary = analytics.summary()

    assert summary["cost"] == 0.0
    assert summary["list_cost"] == 0.0000096
    assert summary["effective_cost"] == 0.0000096
    assert summary["cost_source"] == "list"
    assert summary["cost_per_1k_words"] > 0
    assert summary["cost_by_model"][0]["effective_cost"] == 0.0000096
    assert summary["daily"][0]["effective_cost"] == 0.0000096
