import asyncio
import datetime

import pytest

from bot.cogs.translation import Translation, TranslationChannelPair
import bot.cogs.translation as translation_module
from bot.dashboard import app as dashboard_module
from bot.core.translation_settings import GuildTranslationSettings, direction_key
from bot.core.dashboard_mirror import (
    message_to_transcript_entry,
    merge_transcript_entries,
    split_message_links,
)
from bot.core.translation import (
    LanguagePair,
    TranslationProvider,
    TranslationResult,
    TranslationService,
)


class FakeAuthor:
    def __init__(self, display_name="Trevis", bot=False):
        self.display_name = display_name
        self.name = display_name
        self.bot = bot
        self.id = 42
        self.display_avatar = type("Avatar", (), {"url": None})()


class FakeGuild:
    def __init__(self, id=1):
        self.id = id
        self.name = "Guild"


class FakeWebhookMessage:
    def __init__(self, id, content):
        self.id = id
        self.content = content
        self.jump_url = f"https://discord.com/channels/1/999/{id}"


class FakeWebhook:
    def __init__(self):
        self.name = "Bard Translation Mirror"
        self.sent = []
        self._next_id = 500

    async def send(self, content, **kwargs):
        self._next_id += 1
        self.sent.append((content, kwargs))
        return FakeWebhookMessage(self._next_id, content)


class FakeChannel:
    def __init__(self, id, guild):
        self.id = id
        self.name = f"channel-{id}"
        self.guild = guild
        self.webhook = FakeWebhook()
        self.bot_messages = []
        self._history = []

    async def webhooks(self):
        return [self.webhook]

    async def create_webhook(self, **kwargs):
        return self.webhook

    async def send(self, content, **kwargs):
        self.bot_messages.append((content, kwargs))
        return FakeWebhookMessage(900, content)

    async def history(self, limit=25, oldest_first=False):
        messages = list(self._history)[-limit:]
        if not oldest_first:
            messages.reverse()
        for message in messages:
            yield message


class FakeClient:
    def __init__(self, channels):
        self.channels = {channel.id: channel for channel in channels}

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)

    async def fetch_channel(self, channel_id):
        return self.channels.get(channel_id)

    def get_guild(self, guild_id):
        return getattr(next(iter(self.channels.values())), "guild", None)


class FakeProvider(TranslationProvider):
    name = "fake"

    def supports(self, pair):
        return pair in {
            LanguagePair("en", "fr"),
            LanguagePair("fr", "en"),
        }

    def warmup_sync(self):
        return None

    def translate_sync(self, request):
        return TranslationResult(
            translated_text=f"translated:{request.text}",
            provider=self.name,
            source_text=request.text,
            pair=request.pair,
        )


class FakeHistoryMessage:
    def __init__(self, id, content, *, jump_id=None, attachments=(), embeds=()):
        self.id = id
        self.content = content
        self.author = FakeAuthor()
        self.channel = type("Channel", (), {"id": 100})()
        self.guild = type("Guild", (), {"id": 1})()
        self.jump_url = f"https://discord.com/channels/1/100/{jump_id or id}"
        self.attachments = list(attachments)
        self.embeds = list(embeds)
        self.stickers = []
        self.created_at = datetime.datetime(
            2025,
            1,
            1,
            12,
            0,
            id % 60,
            tzinfo=datetime.timezone.utc,
        )


def test_split_message_links_returns_safe_text_and_link_parts():
    parts = split_message_links("Check https://example.com/a and www.test.fr.")

    assert parts[0] == {"kind": "text", "text": "Check "}
    assert parts[1] == {
        "kind": "link",
        "text": "https://example.com/a",
        "href": "https://example.com/a",
    }
    assert parts[2] == {"kind": "text", "text": " and "}
    assert parts[3] == {
        "kind": "link",
        "text": "www.test.fr",
        "href": "https://www.test.fr",
    }
    assert parts[4] == {"kind": "text", "text": "."}


def test_message_to_transcript_entry_links_media_back_to_discord():
    attachment = type(
        "Attachment",
        (),
        {"filename": "photo.png", "content_type": "image/png", "url": "https://cdn.test/x"},
    )()
    embed = type("Embed", (), {"type": "rich", "title": "Embed title", "url": "https://x"})()
    message = FakeHistoryMessage(
        7,
        "Look https://example.com",
        attachments=[attachment],
        embeds=[embed],
    )

    entry = message_to_transcript_entry(message, side="mirror", language="fr")

    assert entry["side"] == "mirror"
    assert entry["author"] == "Trevis"
    assert entry["discord_url"].endswith("/1/100/7")
    assert entry["media"][0] == {
        "label": "Image",
        "name": "photo.png",
        "href": message.jump_url,
    }
    assert entry["media"][1]["label"] == "Embed"
    assert entry["media"][1]["href"] == message.jump_url
    assert entry["content_parts"][1]["href"] == "https://example.com"


def test_merge_transcript_entries_orders_by_timestamp():
    first = {"timestamp": 20.0, "content": "later"}
    second = {"timestamp": 10.0, "content": "earlier"}

    assert merge_transcript_entries([first, second]) == [second, first]


@pytest.mark.asyncio
async def test_translation_cog_sends_dashboard_text_through_mirror_pipeline():
    guild = FakeGuild()
    source = FakeChannel(100, guild)
    mirror = FakeChannel(200, guild)
    pair = TranslationChannelPair(
        source_channel_id=100,
        mirror_channel_id=200,
        source_lang="en",
        mirror_lang="fr",
        guild_id=1,
    )
    service = TranslationService([FakeProvider()])
    cog = Translation(
        client=FakeClient([source, mirror]),
        service=service,
        channel_pairs=[pair],
        guild_settings={},
    )

    result = await cog.send_dashboard_message(
        1,
        "mirror",
        "Bonjour le monde",
        "Trevis",
        avatar_url="https://cdn.test/avatar.png",
    )

    assert result.translation.translated_text == "translated:Bonjour le monde"
    assert mirror.webhook.sent[0][0] == "Bonjour le monde"
    assert mirror.webhook.sent[0][1]["username"] == "Trevis"
    assert len(source.webhook.sent) == 1
    assert "translated:Bonjour le monde" in source.webhook.sent[0][0]
    assert cog.registry.contains_message(result.origin_message.id)
    assert cog.registry.contains_message(result.mirrored_message.id)


@pytest.mark.asyncio
async def test_translation_cog_recent_dashboard_transcript_fetches_both_sides():
    guild = FakeGuild()
    source = FakeChannel(100, guild)
    mirror = FakeChannel(200, guild)
    source._history = [FakeHistoryMessage(1, "Hello")]
    mirror._history = [FakeHistoryMessage(2, "Bonjour")]
    pair = TranslationChannelPair(
        source_channel_id=100,
        mirror_channel_id=200,
        source_lang="en",
        mirror_lang="fr",
        guild_id=1,
    )
    cog = Translation(
        client=FakeClient([source, mirror]),
        service=None,
        channel_pairs=[pair],
        guild_settings={},
    )

    entries = await cog.recent_dashboard_transcript(1, limit=10)

    assert [entry["content"] for entry in entries] == ["Hello", "Bonjour"]
    assert {entry["side"] for entry in entries} == {"source", "mirror"}
    assert all(entry["discord_url"] for entry in entries)


def test_mirror_dashboard_renders_configured_pair_and_transcript(monkeypatch):
    guild = FakeGuild()
    settings = GuildTranslationSettings(
        guild_id=1,
        source_channel_id=100,
        mirror_channel_id=200,
        source_lang="en",
        mirror_lang="fr",
        providers={
            direction_key("en", "fr"): "opencode",
            direction_key("fr", "en"): "opencode",
        },
    )
    transcript = [
        {
            "side": "mirror",
            "language": "fr",
            "author": "Trevis",
            "content": "Bonjour https://example.com",
            "content_parts": split_message_links("Bonjour https://example.com"),
            "media": [],
            "discord_url": "https://discord.com/channels/1/200/7",
            "timestamp": 1.0,
            "is_bot": False,
        }
    ]

    class FakeCog:
        async def recent_dashboard_transcript(self, guild_id, limit=25):
            return transcript

    fake_client = type(
        "Client",
        (),
        {
            "user": None,
            "get_cog": lambda self, name: FakeCog(),
        },
    )()
    monkeypatch.setattr(dashboard_module, "client", fake_client)
    monkeypatch.setattr(dashboard_module, "authorized_dashboard_guilds", lambda: [guild])
    monkeypatch.setattr(dashboard_module, "guild_by_id", lambda guild_id: guild)
    monkeypatch.setattr(
        dashboard_module,
        "current_translation_dashboard_settings",
        lambda selected: settings,
    )
    monkeypatch.setattr(
        dashboard_module,
        "run_bot_coroutine",
        lambda coro: (coro.close(), transcript)[1],
    )

    with dashboard_module.app.test_request_context(
        "/dashboard/mirror?guild_id=1"
    ):
        html = dashboard_module.mirror_dashboard()

    assert 'class="discord-shell"' in html
    assert 'data-action="feedback"' in html
    assert 'data-action="suggestion"' in html
    assert 'data-action="translation"' in html
    assert "Open in Discord" not in html
    assert "Discord ↗" in html
    assert "https://example.com" in html
    assert "goal: Fluent" in html
    assert "All mirror chat" not in html
    assert 'data-channel-filter="source"' in html
    assert 'data-channel-filter="mirror"' in html
    assert 'name="action" value="send"' in html
    assert "sendButton.click()" in html
    assert 'data-action="feedback"' in html
    assert 'data-action="suggestion"' in html
    assert 'data-action="translation"' in html
    assert "socket.io/4.0.1/socket.io.js" in html
    assert '"mirror_message"' in html
    assert '"mirror_join"' in html


def test_mirror_dashboard_send_does_not_automatically_score(monkeypatch):
    guild = FakeGuild()
    settings = GuildTranslationSettings(
        guild_id=1,
        source_channel_id=100,
        mirror_channel_id=200,
        source_lang="en",
        mirror_lang="fr",
        providers={
            direction_key("en", "fr"): "opencode",
            direction_key("fr", "en"): "opencode",
        },
    )
    sent = []

    class GuardCog:
        async def send_dashboard_message(self, guild_id, side, text, author_name, **kwargs):
            sent.append((guild_id, side, text, author_name))

        async def recent_dashboard_transcript(self, guild_id, limit=25):
            return []

        async def assess_dashboard_draft(self, guild_id, side, text):
            raise AssertionError("sending must not call feedback")

    fake_client = type(
        "Client",
        (),
        {
            "user": None,
            "get_cog": lambda self, name: GuardCog(),
        },
    )()
    monkeypatch.setattr(dashboard_module, "client", fake_client)
    monkeypatch.setattr(dashboard_module, "authorized_dashboard_guilds", lambda: [guild])
    monkeypatch.setattr(dashboard_module, "guild_by_id", lambda guild_id: guild)
    monkeypatch.setattr(
        dashboard_module,
        "current_translation_dashboard_settings",
        lambda selected: settings,
    )
    monkeypatch.setattr(dashboard_module, "run_bot_coroutine", asyncio.run)

    with dashboard_module.app.test_request_context(
        "/dashboard/mirror",
        method="POST",
        data={"guild_id": "1", "side": "mirror", "text": "Bonjour", "action": "send"},
    ):
        html = dashboard_module.mirror_dashboard()

    assert sent == [(1, "mirror", "Bonjour", "Dashboard user")]
    assert "Message mirrored to Discord." in html


def test_mirror_socket_join_requires_authorized_guild(monkeypatch):
    rooms = []
    monkeypatch.setattr(dashboard_module, "authorized_dashboard_guilds", lambda: [FakeGuild()])
    monkeypatch.setattr(dashboard_module, "join_room", lambda room: rooms.append(room))

    assert dashboard_module.handle_mirror_join({"guild_id": "999"})["ok"] is False
    assert rooms == []

    result = dashboard_module.handle_mirror_join({"guild_id": "1"})

    assert result == {"ok": True, "guild_id": 1}
    assert rooms == ["mirror_guild:1"]


def test_translation_cog_broadcasts_live_mirror_messages(monkeypatch):
    emitted = []
    monkeypatch.setattr(
        translation_module.socketio,
        "emit",
        lambda event, payload, **kwargs: emitted.append((event, payload, kwargs)),
    )
    guild = FakeGuild()
    source = FakeChannel(100, guild)
    mirror = FakeChannel(200, guild)
    pair = TranslationChannelPair(
        source_channel_id=100,
        mirror_channel_id=200,
        source_lang="en",
        mirror_lang="fr",
        guild_id=1,
    )
    cog = Translation(
        client=FakeClient([source, mirror]),
        service=None,
        channel_pairs=[pair],
        guild_settings={},
    )
    source_message = FakeHistoryMessage(10, "Hello")
    source_message.channel = source
    mirrored_message = FakeHistoryMessage(11, "Bonjour")
    mirrored_message.channel = mirror

    cog._broadcast_mirrored_message(
        source_message,
        mirrored_message,
        LanguagePair("en", "fr"),
    )

    assert len(emitted) == 1
    event, payload, kwargs = emitted[0]
    assert event == "mirror_message"
    assert payload["guild_id"] == "1"
    assert [entry["side"] for entry in payload["entries"]] == ["source", "mirror"]
    assert [entry["content"] for entry in payload["entries"]] == ["Hello", "Bonjour"]
    assert kwargs["room"] == "mirror_guild:1"


def test_mirror_send_endpoint_returns_entries_without_reloading(monkeypatch):
    guild = FakeGuild()
    sent = []

    class SendCog:
        async def send_dashboard_message(
            self, guild_id, side, text, author_name, **kwargs
        ):
            sent.append((guild_id, side, text, author_name))
            return type(
                "SendResult",
                (),
                {
                    "translation": type(
                        "Translation",
                        (),
                        {
                            "translated_text": "Hello",
                            "pair": LanguagePair("fr", "en"),
                        },
                    )(),
                    "origin_message": type(
                        "Origin",
                        (),
                        {
                            "id": 501,
                            "jump_url": "https://discord.com/channels/1/200/501",
                        },
                    )(),
                    "mirrored_message": type(
                        "Mirror",
                        (),
                        {
                            "id": 601,
                            "jump_url": "https://discord.com/channels/1/100/601",
                        },
                    )(),
                },
            )()

    fake_client = type(
        "Client",
        (),
        {
            "user": None,
            "get_cog": lambda self, name: SendCog(),
        },
    )()
    monkeypatch.setattr(dashboard_module, "client", fake_client)
    monkeypatch.setattr(dashboard_module, "authorized_dashboard_guilds", lambda: [guild])
    monkeypatch.setattr(dashboard_module, "run_bot_coroutine", asyncio.run)

    with dashboard_module.app.test_request_context(
        "/dashboard/mirror/send",
        method="POST",
        json={"guild_id": 1, "side": "mirror", "text": "Bonjour"},
    ):
        response = dashboard_module.mirror_send_message()

    payload = response.get_json()
    assert payload["ok"] is True
    assert payload["status"] == "sent"
    assert sent == [(1, "mirror", "Bonjour", "Dashboard user")]
    assert len(payload["entries"]) == 2
    assert payload["entries"][0]["side"] == "mirror"
    assert payload["entries"][0]["content"] == "Bonjour"
    assert payload["entries"][1]["side"] == "source"
    assert payload["entries"][1]["content"] == "Hello"


def test_mirror_action_endpoint_runs_requested_action_only(monkeypatch):
    guild = FakeGuild()
    calls = []

    class ActionCog:
        async def assess_dashboard_draft(self, guild_id, side, text):
            calls.append(("feedback", guild_id, side, text))
            return type(
                "Feedback",
                (),
                {
                    "score": 70,
                    "estimated_level": "B1",
                    "target_level": "Fluent",
                    "summary": "Clear.",
                    "strengths": ("Clear idea.",),
                    "criteria": {"grammar": 70},
                    "issues": (),
                    "recommendation": None,
                    "rewrite_notes": (),
                    "next_step": "Try a connector.",
                },
            )()

        async def suggest_dashboard_message(self, guild_id, side, text):
            calls.append(("suggestion", guild_id, side, text))
            return None

        async def translate_dashboard_message(self, guild_id, side, text):
            calls.append(("translation", guild_id, side, text))
            return type(
                "Translation",
                (),
                {
                    "translated_text": "Hello",
                    "pair": LanguagePair("fr", "en"),
                    "provider": "fake",
                    "cache_hit": False,
                },
            )()

    fake_client = type(
        "Client",
        (),
        {
            "user": None,
            "get_cog": lambda self, name: ActionCog(),
        },
    )()
    monkeypatch.setattr(dashboard_module, "client", fake_client)
    monkeypatch.setattr(dashboard_module, "authorized_dashboard_guilds", lambda: [guild])
    monkeypatch.setattr(dashboard_module, "run_bot_coroutine", asyncio.run)

    with dashboard_module.app.test_request_context(
        "/dashboard/mirror/action",
        method="POST",
        json={
            "guild_id": 1,
            "side": "mirror",
            "action": "translation",
            "text": "Bonjour",
        },
    ):
        response = dashboard_module.mirror_message_action()

    payload = response.get_json()
    assert payload["ok"] is True
    assert payload["translation"]["text"] == "Hello"
    assert calls == [("translation", 1, "mirror", "Bonjour")]

    with dashboard_module.app.test_request_context(
        "/dashboard/mirror/action",
        method="POST",
        json={
            "guild_id": 1,
            "side": "mirror",
            "action": "feedback",
            "text": "Bonjour",
        },
    ):
        feedback_response = dashboard_module.mirror_message_action()

    feedback_payload = feedback_response.get_json()
    assert feedback_payload["ok"] is True
    assert feedback_payload["feedback"]["score"] == 70
    assert calls[-1] == ("feedback", 1, "mirror", "Bonjour")
