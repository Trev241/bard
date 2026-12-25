import asyncio
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Dict, Optional

import discord
from discord import app_commands
from discord.ext import commands

from bot import config, socketio
from bot.core.checks import trusted_only
from bot.core.dashboard_mirror import (
    MIRROR_MESSAGE_EVENT,
    DashboardAuthor,
    DashboardMirrorMessage,
    DashboardSendResult,
    fetch_channel_transcript,
    merge_transcript_entries,
    message_to_transcript_entry,
    mirror_guild_room,
)
from bot.core.llm import OpenAICompatibleLLMClient
from bot.core.translation import (
    ArgosTranslateProvider,
    GeminiTranslateProvider,
    LanguagePair,
    OpenCodeTranslateProvider,
    SlangAwareTranslationProvider,
    TranslationCache,
    TranslationError,
    TranslationProviderRouter,
    TranslationRequest,
    TranslationResult,
    TranslationService,
    SQLiteTranslationCache,
)
from bot.core.translation_settings import (
    GuildTranslationSettings,
    LLM_TRANSLATION_PROVIDERS,
    SUPPORTED_TRANSLATION_PROVIDERS,
    TranslationSettingsStore,
    direction_key,
)
from bot.core.translation_analytics import TranslationAnalytics
from bot.core.writing_feedback import (
    GeminiWritingRewriteProvider,
    GrammalecteWritingFeedbackProvider,
    LLMWritingFeedbackProvider,
    LLMWritingRewriteProvider,
    WritingFeedbackError,
    WritingFeedbackRequest,
    WritingFeedbackResult,
    WritingFeedbackService,
    level_for_score,
)

log = logging.getLogger(__name__)
MAX_WRITING_CONTEXT_CHARS = 240
MIRROR_WEBHOOK_NAME = "Bard Translation Mirror"
TRANSLATION_RATE_LIMIT_NOTICE = (
    "-# Some translations were skipped because the translation provider was "
    "rate-limited."
)
URL_RE = re.compile(
    r"https?://\S*[^\s.,;:!?)\]]|www\.\S*[^\s.,;:!?)\]]",
    re.IGNORECASE,
)
PREVIEW_EMBED_TYPES = {"link", "article", "image", "video", "gifv"}
CUSTOM_EMOJI_RE = re.compile(r"<a?:[A-Za-z0-9_]+:\d+>")
MENTION_RE = re.compile(r"<[@#@&]!?&?\d+>|<[@#@&]?\d+>")
FEEDBACK_REACTION = "📝"
REWRITE_REACTION = "✨"


@dataclass(frozen=True)
class TranslationChannelPair:
    source_channel_id: int
    mirror_channel_id: int
    source_lang: str
    mirror_lang: str
    guild_id: Optional[int] = None

    def direction_for(self, channel_id: int) -> Optional[LanguagePair]:
        if channel_id == self.source_channel_id:
            return LanguagePair(self.source_lang, self.mirror_lang)
        if channel_id == self.mirror_channel_id:
            return LanguagePair(self.mirror_lang, self.source_lang)
        return None

    def target_channel_id_for(self, channel_id: int) -> Optional[int]:
        if channel_id == self.source_channel_id:
            return self.mirror_channel_id
        if channel_id == self.mirror_channel_id:
            return self.source_channel_id
        return None


@dataclass(frozen=True)
class MirroredMessage:
    source_message_id: int
    mirror_message_id: int
    source_channel_id: int
    mirror_channel_id: int
    pair: LanguagePair
    provider: str
    source_reply_label: str = "mirrored message"
    mirror_reply_label: str = "mirrored message"


class TranslationMirrorRegistry:
    def __init__(self, max_size: int = 10000):
        self.max_size = max(0, max_size)
        self.by_source_message_id: Dict[int, MirroredMessage] = {}
        self.by_mirror_message_id: Dict[int, MirroredMessage] = {}
        self._source_message_order = OrderedDict()

    def add(self, mirrored_message: MirroredMessage) -> None:
        if self.max_size == 0:
            return

        self._remove_by_source_message_id(mirrored_message.source_message_id)
        self._remove_by_mirror_message_id(mirrored_message.mirror_message_id)

        self.by_source_message_id[mirrored_message.source_message_id] = mirrored_message
        self.by_mirror_message_id[mirrored_message.mirror_message_id] = mirrored_message
        self._source_message_order[mirrored_message.source_message_id] = None
        self._source_message_order.move_to_end(mirrored_message.source_message_id)

        while len(self._source_message_order) > self.max_size:
            source_message_id, _ = self._source_message_order.popitem(last=False)
            mirrored = self.by_source_message_id.pop(source_message_id, None)
            if mirrored is not None:
                self.by_mirror_message_id.pop(mirrored.mirror_message_id, None)

    def contains_message(self, message_id: int) -> bool:
        return (
            message_id in self.by_source_message_id
            or message_id in self.by_mirror_message_id
        )

    def _remove_by_source_message_id(self, source_message_id: int) -> None:
        mirrored = self.by_source_message_id.pop(source_message_id, None)
        if mirrored is None:
            return
        self.by_mirror_message_id.pop(mirrored.mirror_message_id, None)
        self._source_message_order.pop(source_message_id, None)

    def _remove_by_mirror_message_id(self, mirror_message_id: int) -> None:
        mirrored = self.by_mirror_message_id.pop(mirror_message_id, None)
        if mirrored is None:
            return
        self.by_source_message_id.pop(mirrored.source_message_id, None)
        self._source_message_order.pop(mirrored.source_message_id, None)


class Translation(commands.Cog):
    def __init__(
        self,
        client,
        service: TranslationService,
        channel_pairs,
        writing_feedback_service: Optional[WritingFeedbackService] = None,
        guild_settings: Optional[Dict[int, GuildTranslationSettings]] = None,
        analytics: Optional[TranslationAnalytics] = None,
    ):
        self.client = client
        self.service = service
        self.writing_feedback_service = writing_feedback_service
        self.analytics = analytics
        self.channel_pairs = []
        self.guild_settings = {}
        self.registry = TranslationMirrorRegistry(config.TRANSLATION_MIRROR_REGISTRY_SIZE)
        self._webhooks: Dict[int, discord.Webhook] = {}
        self._webhook_unavailable_channel_ids = set()
        self._background_tasks = set()
        self._batch_queues = {}
        self._batch_workers = {}
        self._rate_limit_notice_until = {}
        self._locks = {}
        self._set_translation_state(channel_pairs, guild_settings or {})
        self.feedback_context_menu = None
        self.rewrite_context_menu = None
        if getattr(self.client, "tree", None) is not None:
            self.feedback_context_menu = app_commands.ContextMenu(
                name="Writing Feedback",
                callback=self.feedback_context_menu_callback,
            )
            self.client.tree.add_command(self.feedback_context_menu)
            self.rewrite_context_menu = app_commands.ContextMenu(
                name="Sentence Suggestion",
                callback=self.rewrite_context_menu_callback,
            )
            self.client.tree.add_command(self.rewrite_context_menu)

    def cog_unload(self):
        for task in self._background_tasks:
            task.cancel()
        for task in self._batch_workers.values():
            task.cancel()
        for command in (self.feedback_context_menu, self.rewrite_context_menu):
            if command is None:
                continue
            self.client.tree.remove_command(command.name, type=command.type)

    async def reload_settings(self) -> None:
        guild_settings = load_guild_translation_settings(self.client.guilds)
        channel_pairs = channel_pairs_from_guild_settings(guild_settings)
        service = build_translation_service(channel_pairs, guild_settings)
        await service.warmup()
        self.service = service
        self.writing_feedback_service = build_writing_feedback_service()
        self._set_translation_state(channel_pairs, guild_settings)

    def _set_translation_state(self, channel_pairs, guild_settings):
        for task in self._batch_workers.values():
            task.cancel()
        self._batch_workers = {}
        self._batch_queues = {}
        self.channel_pairs = list(channel_pairs)
        self.guild_settings = guild_settings or {}
        self._locks = {
            (pair.source_channel_id, pair.mirror_channel_id): asyncio.Lock()
            for pair in self.channel_pairs
        }

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if self._should_ignore(message):
            return

        channel_pair = self._channel_pair_for(message.channel.id)
        if channel_pair is None:
            return

        language_pair = channel_pair.direction_for(message.channel.id)
        target_channel_id = channel_pair.target_channel_id_for(message.channel.id)
        if language_pair is None or target_channel_id is None:
            return

        lock = self._locks[
            (channel_pair.source_channel_id, channel_pair.mirror_channel_id)
        ]
        if self._translation_batching_enabled(channel_pair, language_pair):
            self._enqueue_translation_message(
                message,
                channel_pair,
                language_pair,
                target_channel_id,
            )
            return

        async with lock:
            await self._mirror_message(message, language_pair, target_channel_id)
            if self._automatic_writing_feedback_enabled(channel_pair):
                self._schedule_writing_feedback(
                    message,
                    channel_pair,
                    language_pair,
                )

    def _enqueue_translation_message(
        self,
        message: discord.Message,
        channel_pair: TranslationChannelPair,
        language_pair: LanguagePair,
        target_channel_id: int,
    ) -> None:
        pair_key = (channel_pair.source_channel_id, channel_pair.mirror_channel_id)
        queue = self._batch_queues.get(pair_key)
        if queue is None:
            queue = asyncio.Queue()
            self._batch_queues[pair_key] = queue

        queue.put_nowait((message, channel_pair, language_pair, target_channel_id))

        worker = self._batch_workers.get(pair_key)
        if worker is None or worker.done():
            worker = asyncio.create_task(self._translation_batch_worker(pair_key, queue))
            self._batch_workers[pair_key] = worker
            worker.add_done_callback(self._log_background_task_failure)

    async def _translation_batch_worker(self, pair_key, queue) -> None:
        while True:
            first_item = await queue.get()
            batch = [first_item]
            await asyncio.sleep(max(0, config.TRANSLATION_GEMINI_BATCH_WINDOW_MS) / 1000)

            max_size = max(1, config.TRANSLATION_GEMINI_BATCH_MAX_SIZE)
            while len(batch) < max_size:
                try:
                    batch.append(queue.get_nowait())
                except asyncio.QueueEmpty:
                    break

            lock = self._locks[pair_key]
            async with lock:
                await self._mirror_message_batch(batch)

            for _ in batch:
                queue.task_done()

    async def _mirror_message_batch(self, batch) -> None:
        if len(batch) == 1:
            message, channel_pair, language_pair, target_channel_id = batch[0]
            await self._mirror_message(message, language_pair, target_channel_id)
            if self._automatic_writing_feedback_enabled(channel_pair):
                self._schedule_writing_feedback(message, channel_pair, language_pair)
            return

        translatable_batch = []
        for item in batch:
            message, channel_pair, language_pair, target_channel_id = item
            if (
                config.TRANSLATION_SKIP_LOW_VALUE_MESSAGES
                and self._is_low_value_translation_message(message.content)
            ):
                await self._send_translation_result(
                    message,
                    language_pair,
                    target_channel_id,
                    self._passthrough_translation_result(message, language_pair),
                )
                continue
            translatable_batch.append(item)

        if not translatable_batch:
            return

        requests = [
            TranslationRequest(
                text=message.content,
                pair=language_pair,
                context={
                    "guild_id": getattr(getattr(message, "guild", None), "id", None),
                    "message_id": message.id,
                    "channel_id": message.channel.id,
                    "author_id": message.author.id,
                    "redaction_names": self._privacy_names_for_message(message),
                },
            )
            for message, channel_pair, language_pair, target_channel_id in translatable_batch
        ]

        try:
            results = await self.service.translate_many(tuple(requests))
        except TranslationError as exc:
            if self._is_translation_rate_limited(exc):
                noticed_channels = set()
                for message, channel_pair, language_pair, target_channel_id in translatable_batch:
                    if target_channel_id in noticed_channels:
                        continue
                    noticed_channels.add(target_channel_id)
                    await self._send_rate_limit_notice(target_channel_id)
            log.warning(
                "Failed to batch translate %s messages.",
                len(translatable_batch),
                exc_info=True,
            )
            for message, channel_pair, language_pair, target_channel_id in translatable_batch:
                await self._mirror_message(message, language_pair, target_channel_id)
                if self._automatic_writing_feedback_enabled(channel_pair):
                    self._schedule_writing_feedback(
                        message,
                        channel_pair,
                        language_pair,
                    )
            return

        for (message, channel_pair, language_pair, target_channel_id), result in zip(
            translatable_batch,
            results,
        ):
            await self._send_translation_result(
                message,
                language_pair,
                target_channel_id,
                result,
            )
            if self._automatic_writing_feedback_enabled(channel_pair):
                self._schedule_writing_feedback(message, channel_pair, language_pair)

    def _schedule_writing_feedback(
        self,
        message: discord.Message,
        channel_pair: TranslationChannelPair,
        language_pair: LanguagePair,
    ) -> None:
        task = asyncio.create_task(
            self._send_writing_feedback(message, channel_pair, language_pair)
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        task.add_done_callback(self._log_background_task_failure)

    @staticmethod
    def _log_background_task_failure(task) -> None:
        if task.cancelled():
            return
        try:
            task.result()
        except Exception:
            log.warning("Background translation task failed.", exc_info=True)

    async def feedback_context_menu_callback(
        self,
        interaction: discord.Interaction,
        message: discord.Message,
    ):
        await self._send_context_feedback(
            interaction,
            message,
            force_rewrite=False,
        )

    async def rewrite_context_menu_callback(
        self,
        interaction: discord.Interaction,
        message: discord.Message,
    ):
        await self._send_context_feedback(
            interaction,
            message,
            force_rewrite=True,
        )

    async def _send_context_feedback(
        self,
        interaction: discord.Interaction,
        message: discord.Message,
        *,
        force_rewrite: bool = False,
    ):
        if self.writing_feedback_service is None:
            await interaction.response.send_message(
                "Writing feedback is not enabled.",
                ephemeral=True,
            )
            return

        language = self._feedback_language_for(message)
        if language is None:
            await interaction.response.send_message(
                "Feedback is only available for human messages in the mirror channel.",
                ephemeral=True,
            )
            return

        ephemeral = not force_rewrite
        await interaction.response.defer(ephemeral=ephemeral, thinking=True)
        result = await self._assess_writing_message(
            message,
            language,
            force_rewrite=force_rewrite,
        )
        if result is None:
            await interaction.followup.send(
                "I could not assess that message.",
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            self._format_writing_feedback(message, result),
            ephemeral=ephemeral,
            wait=True,
        )

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        if self.client.user is not None and payload.user_id == self.client.user.id:
            return
        if str(payload.emoji) not in {FEEDBACK_REACTION, REWRITE_REACTION}:
            return
        if self.writing_feedback_service is None:
            return

        channel = self.client.get_channel(payload.channel_id)
        if channel is None:
            try:
                channel = await self.client.fetch_channel(payload.channel_id)
            except discord.DiscordException:
                log.debug("Failed to fetch reaction channel.", exc_info=True)
                return

        try:
            message = await channel.fetch_message(payload.message_id)
        except discord.DiscordException:
            log.debug("Failed to fetch reaction message.", exc_info=True)
            return

        language = self._feedback_language_for(message)
        if language is None:
            return

        force_rewrite = str(payload.emoji) == REWRITE_REACTION
        result = await self._assess_writing_message(
            message,
            language,
            force_rewrite=force_rewrite,
        )
        if result is None:
            return

        try:
            await channel.send(
                self._format_writing_feedback(message, result),
                reference=message,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.DiscordException:
            log.warning(
                "Failed to send reaction-triggered writing feedback for message %s.",
                message.id,
                exc_info=True,
            )

    @commands.group(name="translation", invoke_without_command=True)
    @trusted_only
    async def translation_status(self, ctx):
        await ctx.send(
            "Translation mirroring is enabled for "
            f"{len(self.channel_pairs)} configured channel pair(s)."
        )

    async def _mirror_message(
        self,
        message: discord.Message,
        language_pair: LanguagePair,
        target_channel_id: int,
    ) -> None:
        try:
            target_channel = self.client.get_channel(target_channel_id)
            if target_channel is None:
                target_channel = await self.client.fetch_channel(target_channel_id)
            result = await self._translate_content_for_mirror(
                message.content,
                language_pair,
                guild_id=getattr(getattr(message, "guild", None), "id", None),
                channel_id=getattr(getattr(message, "channel", None), "id", None),
                author_id=getattr(getattr(message, "author", None), "id", None),
                redaction_names=self._privacy_names_for_message(message),
            )
        except TranslationError as exc:
            if self._is_translation_rate_limited(exc):
                await self._send_rate_limit_notice(target_channel_id)
            log.warning("Failed to translate message %s.", message.id, exc_info=True)
            return
        except discord.DiscordException:
            log.warning(
                "Failed to resolve translation target channel %s.",
                target_channel_id,
                exc_info=True,
            )
            return

        await self._send_translation_result(
            message,
            language_pair,
            target_channel_id,
            result,
            target_channel=target_channel,
        )

    async def _translate_content_for_mirror(
        self,
        content: str,
        language_pair: LanguagePair,
        *,
        guild_id=None,
        channel_id=None,
        author_id=None,
        redaction_names=(),
    ) -> TranslationResult:
        text = str(content or "").strip()
        if (
            config.TRANSLATION_SKIP_LOW_VALUE_MESSAGES
            and self._is_low_value_translation_message(text)
        ):
            return self._passthrough_result_for_text(text, language_pair)
        return await self.service.translate(
            TranslationRequest(
                text=text,
                pair=language_pair,
                context={
                    "guild_id": guild_id,
                    "channel_id": channel_id,
                    "author_id": author_id,
                    "redaction_names": tuple(redaction_names or ()),
                },
            )
        )

    @staticmethod
    def _passthrough_result_for_text(
        text: str,
        language_pair: LanguagePair,
    ) -> TranslationResult:
        return TranslationResult(
            translated_text=text,
            provider="passthrough",
            source_text=text,
            pair=language_pair,
        )

    @staticmethod
    def _passthrough_translation_result(
        message: discord.Message,
        language_pair: LanguagePair,
    ) -> TranslationResult:
        return Translation._passthrough_result_for_text(message.content, language_pair)

    async def _send_rate_limit_notice(self, target_channel_id: int) -> None:
        now = time.monotonic()
        if now < self._rate_limit_notice_until.get(target_channel_id, 0):
            return

        self._rate_limit_notice_until[target_channel_id] = (
            now + max(1.0, config.TRANSLATION_GEMINI_RATE_LIMIT_COOLDOWN_SECONDS)
        )

        try:
            target_channel = self.client.get_channel(target_channel_id)
            if target_channel is None:
                target_channel = await self.client.fetch_channel(target_channel_id)
            await target_channel.send(
                TRANSLATION_RATE_LIMIT_NOTICE,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.DiscordException:
            log.warning(
                "Failed to send translation rate-limit notice to channel %s.",
                target_channel_id,
                exc_info=True,
            )

    @staticmethod
    def _is_translation_rate_limited(error: BaseException) -> bool:
        text = str(error).casefold()
        return "429" in text or "rate-limit" in text or "cooldown" in text

    async def _send_translation_result(
        self,
        message: discord.Message,
        language_pair: LanguagePair,
        target_channel_id: int,
        result: TranslationResult,
        *,
        target_channel=None,
    ):
        try:
            if target_channel is None:
                target_channel = self.client.get_channel(target_channel_id)
                if target_channel is None:
                    target_channel = await self.client.fetch_channel(target_channel_id)
            mirrored_message = await self._send_mirrored_message(
                target_channel,
                message,
                result,
            )
        except discord.DiscordException:
            log.warning(
                "Failed to mirror translated message %s into channel %s.",
                message.id,
                target_channel_id,
                exc_info=True,
            )
            return None

        self.registry.add(
            MirroredMessage(
                source_message_id=message.id,
                mirror_message_id=mirrored_message.id,
                source_channel_id=message.channel.id,
                mirror_channel_id=target_channel_id,
                pair=language_pair,
                provider=result.provider,
                source_reply_label=self._reply_label_for_message(message),
                mirror_reply_label=self._reply_label_for_result(message, result),
            )
        )
        self._record_translation_analytics(message, language_pair, result)
        self._broadcast_mirrored_message(
            message,
            mirrored_message,
            language_pair,
        )
        return mirrored_message

    def _broadcast_mirrored_message(
        self,
        source_message,
        mirrored_message,
        language_pair: LanguagePair,
    ) -> None:
        try:
            guild_id = getattr(getattr(source_message, "guild", None), "id", None)
            if guild_id is None:
                return
            pair = self._configured_pair_for_guild(guild_id)
            if pair is None:
                pair = self._channel_pair_for(
                    getattr(getattr(source_message, "channel", None), "id", None)
                )
            if pair is not None:
                source_channel_id = getattr(
                    getattr(source_message, "channel", None),
                    "id",
                    None,
                )
                source_side = (
                    "mirror"
                    if source_channel_id == pair.mirror_channel_id
                    else "source"
                )
            else:
                source_side = "source" if language_pair.source != "" else "mirror"
            target_side = "source" if source_side == "mirror" else "mirror"
            entries = [
                message_to_transcript_entry(
                    source_message,
                    side=source_side,
                    language=language_pair.source,
                )
            ]
            if mirrored_message is not None:
                entries.append(
                    message_to_transcript_entry(
                        mirrored_message,
                        side=target_side,
                        language=language_pair.target,
                    )
                )
            socketio.emit(
                MIRROR_MESSAGE_EVENT,
                {"guild_id": str(guild_id), "entries": entries},
                room=mirror_guild_room(guild_id),
            )
        except Exception:
            log.debug("Failed to broadcast live mirror message.", exc_info=True)

    def _record_translation_analytics(
        self,
        message: discord.Message,
        language_pair: LanguagePair,
        result: TranslationResult,
    ) -> None:
        if self.analytics is None:
            return
        metadata = result.metadata or {}
        guild_id = getattr(getattr(message, "guild", None), "id", None)
        api_request = None
        if (
            result.provider != "passthrough"
            and metadata.get("api_called")
            and not result.cache_hit
        ):
            request_key = metadata.get("api_request_key")
            if request_key:
                api_request = {
                    "request_key": str(request_key),
                    "provider": result.provider,
                    "source_lang": language_pair.source,
                    "target_lang": language_pair.target,
                    "guild_id": guild_id,
                    "model": metadata.get("model", ""),
                    "batch_size": metadata.get("batch_size", 1),
                    "usage": metadata.get("usage") or {},
                    "cost": metadata.get("cost"),
                    "list_cost": metadata.get("list_cost"),
                    "allowance": metadata.get("allowance"),
                    "latency_seconds": metadata.get("latency_seconds", 0.0),
                }
        self.analytics.record_translation(
            source_text=getattr(message, "content", ""),
            translated_text=result.translated_text,
            source_lang=language_pair.source,
            target_lang=language_pair.target,
            provider=result.provider,
            guild_id=guild_id,
            channel_id=getattr(getattr(message, "channel", None), "id", None),
            was_translated=result.provider != "passthrough",
            cache_hit=result.cache_hit,
            api_called=bool(metadata.get("api_called")),
            api_call_share=metadata.get("api_call_share", 0.0),
            batch_size=metadata.get("batch_size", 1),
            model=metadata.get("model", ""),
            usage=metadata.get("usage") or {},
            cost=metadata.get("cost"),
            list_cost=metadata.get("list_cost"),
            allowance=metadata.get("allowance"),
            latency_seconds=metadata.get("latency_seconds", 0.0),
            redaction_names=self._privacy_names_for_message(message),
            api_request=api_request,
        )

    @staticmethod
    def _privacy_names_for_message(message: discord.Message):
        names = set()

        def add_user(user):
            if user is None:
                return
            for attribute in ("display_name", "global_name", "name"):
                value = getattr(user, attribute, None)
                if value:
                    names.add(str(value))

        add_user(getattr(message, "author", None))
        for user in getattr(message, "mentions", None) or ():
            add_user(user)
        reference = getattr(message, "reference", None)
        resolved = getattr(reference, "resolved", None)
        add_user(getattr(resolved, "author", None))
        guild = getattr(message, "guild", None)
        if guild is not None and getattr(guild, "name", None):
            names.add(str(guild.name))
        return tuple(sorted(names))

    async def _send_mirrored_message(
        self,
        target_channel,
        source_message: discord.Message,
        result: TranslationResult,
    ):
        if config.TRANSLATION_USE_WEBHOOKS:
            try:
                webhook = await self._webhook_for_channel(target_channel)
                if webhook is not None:
                    return await webhook.send(
                        self._format_webhook_mirror_message(
                            source_message,
                            result,
                            reply_marker=self._reply_marker_for(
                                source_message,
                                target_channel,
                            ),
                        ),
                        username=self._webhook_username(source_message),
                        avatar_url=self._webhook_avatar_url(source_message),
                        allowed_mentions=discord.AllowedMentions.none(),
                        wait=True,
                    )
            except (discord.DiscordException, AttributeError):
                self._webhook_unavailable_channel_ids.add(target_channel.id)
                log.warning(
                    "Failed to mirror message through webhook in channel %s; "
                    "falling back to bot message.",
                    target_channel.id,
                    exc_info=True,
                )

        return await target_channel.send(
            self._format_mirror_message(
                source_message,
                result,
                reply_marker=self._reply_marker_for(source_message, target_channel),
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _webhook_for_channel(self, channel):
        if channel.id in self._webhook_unavailable_channel_ids:
            return None

        cached = self._webhooks.get(channel.id)
        if cached is not None:
            return cached

        webhooks = await channel.webhooks()
        webhook = discord.utils.get(webhooks, name=MIRROR_WEBHOOK_NAME)
        if webhook is None:
            webhook = await channel.create_webhook(
                name=MIRROR_WEBHOOK_NAME,
                reason="Bard translation mirroring",
            )

        self._webhooks[channel.id] = webhook
        return webhook

    async def _send_writing_feedback(
        self,
        message: discord.Message,
        channel_pair: TranslationChannelPair,
        language_pair: LanguagePair,
    ) -> None:
        if self.writing_feedback_service is None:
            return
        if message.channel.id != channel_pair.mirror_channel_id:
            return
        if language_pair.source.casefold() not in config.WRITING_FEEDBACK_LANGUAGES:
            return

        try:
            result = await self._assess_writing_message(
                message,
                language_pair.source,
                auto=True,
            )
        except WritingFeedbackError:
            log.warning(
                "Failed to check writing feedback for message %s.",
                message.id,
                exc_info=True,
            )
            return

        if result is None:
            return

        try:
            await message.channel.send(
                self._format_writing_feedback(message, result),
                reference=message,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.DiscordException:
            log.warning(
                "Failed to send writing feedback for message %s.",
                message.id,
                exc_info=True,
            )

    async def _assess_writing_message(
        self,
        message: discord.Message,
        language: str,
        *,
        auto: bool = False,
        force_rewrite: bool = False,
    ) -> Optional[WritingFeedbackResult]:
        guild_id = getattr(getattr(message, "guild", None), "id", None)
        author_id = getattr(getattr(message, "author", None), "id", None)
        return await self.assess_text(
            message.content,
            language,
            guild_id=guild_id,
            conversation_context=await self._writing_context_for(message),
            auto=auto,
            force_rewrite=force_rewrite,
            extra_context={
                "message_id": message.id,
                "channel_id": message.channel.id,
                "author_id": author_id,
            },
        )

    async def assess_text(
        self,
        text: str,
        language: str,
        *,
        guild_id=None,
        conversation_context=(),
        auto: bool = False,
        force_rewrite: bool = False,
        auto_rewrite_enabled: Optional[bool] = None,
        auto_rewrite_threshold: Optional[int] = None,
        llm_extra_instructions: Optional[str] = None,
        extra_context=None,
    ) -> Optional[WritingFeedbackResult]:
        if self.writing_feedback_service is None:
            return None
        context = self._writing_request_context(
            guild_id,
            conversation_context=conversation_context,
            auto_rewrite_enabled=auto_rewrite_enabled,
            auto_rewrite_threshold=auto_rewrite_threshold,
            llm_extra_instructions=llm_extra_instructions,
            extra_context=extra_context,
        )
        request = WritingFeedbackRequest(
            text=text,
            language=language,
            context=context,
            target_level=config.WRITING_FEEDBACK_TARGET_LEVEL,
        )
        if auto:
            return await self.writing_feedback_service.check(request)
        return await self.writing_feedback_service.assess(
            request,
            force_rewrite=force_rewrite,
        )

    async def suggest_text(
        self,
        text: str,
        language: str,
        *,
        guild_id=None,
        conversation_context=(),
        extra_context=None,
    ) -> Optional[WritingFeedbackResult]:
        if self.writing_feedback_service is None:
            return None
        context = self._writing_request_context(
            guild_id,
            conversation_context=conversation_context,
            extra_context=extra_context,
        )
        request = WritingFeedbackRequest(
            text=text,
            language=language,
            context=context,
            target_level=config.WRITING_FEEDBACK_TARGET_LEVEL,
        )
        return await self.writing_feedback_service.suggest(request)

    def _writing_request_context(
        self,
        guild_id,
        *,
        conversation_context=(),
        auto_rewrite_enabled=None,
        auto_rewrite_threshold=None,
        llm_extra_instructions=None,
        extra_context=None,
    ) -> dict:
        settings = (
            self.guild_settings.get(int(guild_id))
            if guild_id not in (None, "")
            else None
        )
        if auto_rewrite_enabled is None:
            auto_rewrite_enabled = (
                settings.auto_rewrite_enabled if settings is not None else True
            )
        if auto_rewrite_threshold is None:
            auto_rewrite_threshold = (
                settings.auto_rewrite_threshold if settings is not None else None
            )
        if llm_extra_instructions is None:
            llm_extra_instructions = (
                settings.llm_extra_instructions if settings is not None else ""
            )
        context = dict(extra_context or {})
        context.update(
            {
                "guild_id": guild_id,
                "conversation_context": tuple(conversation_context or ()),
                "auto_rewrite_enabled": bool(auto_rewrite_enabled),
                "auto_rewrite_threshold": auto_rewrite_threshold,
                "llm_extra_instructions": str(llm_extra_instructions or ""),
                "target_level": config.WRITING_FEEDBACK_TARGET_LEVEL,
            }
        )
        return context

    async def send_dashboard_message(
        self,
        guild_id,
        side: str,
        text: str,
        author_name: str,
        avatar_url: Optional[str] = None,
    ) -> DashboardSendResult:
        if self.service is None:
            raise TranslationError("Translation service is not available.")
        pair = self._configured_pair_for_guild(guild_id)
        if pair is None:
            raise ValueError("No configured translation mirror exists for this guild.")
        side = str(side or "mirror").strip().casefold()
        if side == "source":
            origin_channel_id = pair.source_channel_id
        elif side == "mirror":
            origin_channel_id = pair.mirror_channel_id
        else:
            raise ValueError("Mirror side must be source or mirror.")
        target_channel_id = pair.target_channel_id_for(origin_channel_id)
        language_pair = pair.direction_for(origin_channel_id)
        if target_channel_id is None or language_pair is None:
            raise ValueError("Channel pair is incomplete.")
        content = str(text or "").strip()
        if not content:
            raise ValueError("Message text is required.")
        if len(content) > config.TRANSLATION_MAX_MESSAGE_LENGTH:
            raise ValueError(
                "Message text must be "
                f"{config.TRANSLATION_MAX_MESSAGE_LENGTH} characters or fewer."
            )

        origin_channel = await self._resolve_text_channel(origin_channel_id)
        target_channel = await self._resolve_text_channel(target_channel_id)
        author = DashboardAuthor(author_name, avatar_url=avatar_url)
        result = await self._translate_content_for_mirror(
            content,
            language_pair,
            guild_id=guild_id,
            channel_id=origin_channel_id,
            redaction_names=(author.display_name,),
        )
        origin_message = await self._send_dashboard_origin_message(
            origin_channel,
            content,
            author,
        )
        guild = getattr(origin_channel, "guild", None)
        if guild is None and hasattr(self.client, "get_guild"):
            guild = self.client.get_guild(int(guild_id))
        synthetic = DashboardMirrorMessage(
            id=getattr(origin_message, "id", 0),
            content=content,
            author=author,
            channel=origin_channel,
            guild=guild,
            jump_url=getattr(origin_message, "jump_url", None),
        )
        mirrored_message = await self._send_translation_result(
            synthetic,
            language_pair,
            target_channel_id,
            result,
            target_channel=target_channel,
        )
        return DashboardSendResult(
            translation=result,
            origin_message=origin_message,
            mirrored_message=mirrored_message,
        )

    async def assess_dashboard_draft(
        self,
        guild_id,
        side: str,
        text: str,
    ) -> Optional[WritingFeedbackResult]:
        pair = self._configured_pair_for_guild(guild_id)
        if pair is None:
            raise ValueError("No configured translation mirror exists for this guild.")
        language = pair.mirror_lang if side == "mirror" else pair.source_lang
        return await self.assess_text(
            text,
            language,
            guild_id=guild_id,
            auto=False,
            force_rewrite=False,
        )

    async def suggest_dashboard_message(
        self,
        guild_id,
        side: str,
        text: str,
    ) -> Optional[WritingFeedbackResult]:
        pair = self._configured_pair_for_guild(guild_id)
        if pair is None:
            raise ValueError("No configured translation mirror exists for this guild.")
        language = pair.mirror_lang if side == "mirror" else pair.source_lang
        return await self.suggest_text(text, language, guild_id=guild_id)

    async def translate_dashboard_message(
        self,
        guild_id,
        side: str,
        text: str,
    ) -> TranslationResult:
        if self.service is None:
            raise TranslationError("Translation service is not available.")
        pair = self._configured_pair_for_guild(guild_id)
        if pair is None:
            raise ValueError("No configured translation mirror exists for this guild.")
        side = str(side or "mirror").strip().casefold()
        origin_channel_id = (
            pair.source_channel_id if side == "source" else pair.mirror_channel_id
        )
        language_pair = pair.direction_for(origin_channel_id)
        if language_pair is None:
            raise ValueError("Channel pair is incomplete.")
        content = str(text or "").strip()
        if not content:
            raise ValueError("Message text is required.")
        result = await self._translate_content_for_mirror(
            content,
            language_pair,
            guild_id=guild_id,
            channel_id=origin_channel_id,
        )
        if self.analytics is not None and result.provider != "passthrough":
            origin_channel = await self._resolve_text_channel(
                origin_channel_id,
                required=False,
            )
            guild = getattr(origin_channel, "guild", None)
            if guild is None:
                guild = type(
                    "Guild",
                    (),
                    {"id": guild_id, "name": ""},
                )()
            if origin_channel is None:
                origin_channel = type(
                    "Channel",
                    (),
                    {"id": origin_channel_id},
                )()
            synthetic = DashboardMirrorMessage(
                id=0,
                content=content,
                author=DashboardAuthor("Dashboard"),
                channel=origin_channel,
                guild=guild,
            )
            self._record_translation_analytics(synthetic, language_pair, result)
        return result

    async def recent_dashboard_transcript(self, guild_id, *, limit: int = 25):
        pair = self._configured_pair_for_guild(guild_id)
        if pair is None:
            return []
        source_channel = await self._resolve_text_channel(
            pair.source_channel_id,
            required=False,
        )
        mirror_channel = await self._resolve_text_channel(
            pair.mirror_channel_id,
            required=False,
        )
        entries = await fetch_channel_transcript(
            source_channel,
            side="source",
            language=pair.source_lang,
            limit=limit,
        )
        entries.extend(
            await fetch_channel_transcript(
                mirror_channel,
                side="mirror",
                language=pair.mirror_lang,
                limit=limit,
            )
        )
        return merge_transcript_entries(entries)

    def _configured_pair_for_guild(self, guild_id) -> Optional[TranslationChannelPair]:
        try:
            guild_key = int(guild_id)
        except (TypeError, ValueError):
            return None
        for pair in self.channel_pairs:
            if pair.guild_id == guild_key:
                return pair
        return None

    async def _resolve_text_channel(self, channel_id, *, required: bool = True):
        channel = None
        if self.client is not None:
            channel = self.client.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await self.client.fetch_channel(channel_id)
                except discord.DiscordException:
                    log.warning(
                        "Failed to resolve mirror channel %s.",
                        channel_id,
                        exc_info=True,
                    )
                    channel = None
        if channel is None and required:
            raise TranslationError(f"Mirror channel {channel_id} is unavailable.")
        return channel

    async def _send_dashboard_origin_message(
        self,
        channel,
        content: str,
        author: DashboardAuthor,
    ):
        username = " ".join(str(author.display_name).split())[:80] or "Dashboard user"
        avatar_url = getattr(
            getattr(author, "display_avatar", None),
            "url",
            None,
        )
        if config.TRANSLATION_USE_WEBHOOKS:
            try:
                webhook = await self._webhook_for_channel(channel)
                if webhook is not None:
                    return await webhook.send(
                        content,
                        username=username,
                        avatar_url=avatar_url,
                        allowed_mentions=discord.AllowedMentions.none(),
                        wait=True,
                    )
            except (discord.DiscordException, AttributeError):
                self._webhook_unavailable_channel_ids.add(channel.id)
                log.warning(
                    "Failed to post dashboard message through webhook in channel %s; "
                    "falling back to bot message.",
                    channel.id,
                    exc_info=True,
                )
        prefix = f"**{discord.utils.escape_markdown(author.display_name)}** (dashboard)\n"
        return await channel.send(
            f"{prefix}{content}",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    def _feedback_language_for(self, message: discord.Message) -> Optional[str]:
        if not getattr(message, "content", None):
            return None
        if getattr(message.author, "bot", False):
            return None
        if getattr(message, "webhook_id", None):
            return None

        channel_pair = self._channel_pair_for(message.channel.id)
        if channel_pair is None:
            return None
        if message.channel.id != channel_pair.mirror_channel_id:
            return None

        language_pair = channel_pair.direction_for(message.channel.id)
        if language_pair is None:
            return None
        if language_pair.source.casefold() not in config.WRITING_FEEDBACK_LANGUAGES:
            return None
        return language_pair.source

    def _should_ignore(self, message: discord.Message) -> bool:
        if (
            not message.content
            or len(message.content) > config.TRANSLATION_MAX_MESSAGE_LENGTH
        ):
            return True
        if message.author.bot:
            return True
        if self.registry.contains_message(message.id):
            return True
        return self._is_junk_message(message)

    @staticmethod
    def _is_junk_message(message: discord.Message) -> bool:
        # Attachments, stickers, embeds, polls, and system events are mirrored
        # by Discord itself or are not translatable conversation text.
        for attribute in (
            "attachments",
            "stickers",
            "components",
            "poll",
        ):
            value = getattr(message, attribute, None)
            if value:
                return True

        embeds = getattr(message, "embeds", None)
        if embeds and any(
            not Translation._is_link_preview_embed(embed) for embed in embeds
        ):
            return True

        is_system = getattr(message, "is_system", None)
        if callable(is_system):
            try:
                if is_system():
                    return True
            except TypeError:
                pass

        message_type = getattr(message, "type", None)
        type_name = str(
            getattr(message_type, "name", message_type) or ""
        ).casefold()
        return type_name not in {"", "none", "default", "reply"}

    @staticmethod
    def _is_link_preview_embed(embed) -> bool:
        embed_type = getattr(embed, "type", None)
        type_name = str(getattr(embed_type, "value", embed_type) or "").casefold()
        return type_name in PREVIEW_EMBED_TYPES

    @staticmethod
    def _is_low_value_translation_message(content: str) -> bool:
        text = content.strip()
        if not text:
            return True

        text = URL_RE.sub("", text)
        text = CUSTOM_EMOJI_RE.sub("", text)
        text = MENTION_RE.sub("", text)
        text = re.sub(r"\s+", "", text)
        if not text:
            return True

        return not any(character.isalnum() for character in text)

    def _channel_pair_for(self, channel_id: int) -> Optional[TranslationChannelPair]:
        for channel_pair in self.channel_pairs:
            if channel_pair.direction_for(channel_id) is not None:
                return channel_pair
        return None

    def _settings_for_message(self, message: discord.Message):
        guild_id = getattr(getattr(message, "guild", None), "id", None)
        if guild_id is None:
            return None
        return self.guild_settings.get(int(guild_id))

    def _automatic_writing_feedback_enabled(
        self,
        channel_pair: TranslationChannelPair,
    ) -> bool:
        if channel_pair.guild_id is None:
            return False
        settings = self.guild_settings.get(channel_pair.guild_id)
        if settings is None:
            return False
        return settings.auto_rewrite_enabled

    def _translation_batching_enabled(
        self,
        channel_pair: TranslationChannelPair,
        language_pair: LanguagePair,
    ) -> bool:
        if not config.TRANSLATION_GEMINI_BATCH_ENABLED:
            return False
        if channel_pair.guild_id is None:
            return False
        settings = self.guild_settings.get(channel_pair.guild_id)
        if settings is None:
            return False
        return (
            settings.provider_for(language_pair.source, language_pair.target)
            in LLM_TRANSLATION_PROVIDERS
        )

    def _auto_rewrite_threshold_for(self, message: discord.Message) -> Optional[int]:
        settings = self._settings_for_message(message)
        if settings is None:
            return None
        return settings.auto_rewrite_threshold

    def _auto_rewrite_enabled_for(self, message: discord.Message) -> bool:
        settings = self._settings_for_message(message)
        if settings is None:
            return True
        return settings.auto_rewrite_enabled

    def _llm_extra_instructions_for(self, message: discord.Message) -> str:
        settings = self._settings_for_message(message)
        if settings is None:
            return ""
        return settings.llm_extra_instructions

    async def _writing_context_for(self, message: discord.Message):
        context = []

        replied_message = await self._reply_context_message(message)
        if self._should_use_context_message(replied_message, current_message=message):
            context.append(self._format_context_message(replied_message))

        previous_message = await self._previous_human_message(message)
        if self._should_use_context_message(
            previous_message,
            current_message=message,
        ):
            if previous_message.id != getattr(replied_message, "id", None):
                context.append(self._format_context_message(previous_message))

        return tuple(item for item in context if item)

    async def _reply_context_message(self, message: discord.Message):
        reference = getattr(message, "reference", None)
        if reference is None:
            return None
        resolved = getattr(reference, "resolved", None)
        if getattr(resolved, "content", None):
            return resolved

        message_id = getattr(reference, "message_id", None)
        channel_id = getattr(reference, "channel_id", None)
        if not message_id or channel_id != message.channel.id:
            return None

        try:
            return await message.channel.fetch_message(message_id)
        except discord.DiscordException:
            log.debug(
                "Failed to fetch replied-to writing feedback context message.",
                exc_info=True,
            )
            return None

    async def _previous_human_message(self, message: discord.Message):
        try:
            async for candidate in message.channel.history(
                limit=5,
                before=message,
                oldest_first=False,
            ):
                if self._should_use_context_message(candidate, current_message=message):
                    return candidate
        except discord.DiscordException:
            log.debug(
                "Failed to fetch previous writing feedback context message.",
                exc_info=True,
            )
        return None

    def _should_use_context_message(
        self,
        candidate,
        *,
        current_message: discord.Message,
    ) -> bool:
        if candidate is None:
            return False
        if getattr(candidate, "id", None) == current_message.id:
            return False
        if not getattr(candidate, "content", None):
            return False
        author = getattr(candidate, "author", None)
        if getattr(author, "bot", False):
            return False
        return not self.registry.contains_message(candidate.id)

    @staticmethod
    def _format_context_message(message: discord.Message) -> str:
        author = discord.utils.escape_markdown(message.author.display_name)
        content = " ".join(message.content.split())
        if len(content) > MAX_WRITING_CONTEXT_CHARS:
            content = f"{content[: MAX_WRITING_CONTEXT_CHARS - 3]}..."
        return f"{author}: {content}"

    def _format_mirror_message(
        self,
        message: discord.Message,
        result: TranslationResult,
        *,
        reply_marker: str = "",
    ) -> str:
        translated_text = result.translated_text.strip()
        if self._is_passthrough_translation_result(result):
            if len(translated_text) <= 2000:
                return self._with_reply_marker(translated_text, reply_marker)
            return self._with_reply_marker(f"{translated_text[:1996]}...", reply_marker)

        author = discord.utils.escape_markdown(message.author.display_name)
        body = (
            f"**{author}** [{result.pair.source}->{result.pair.target}]\n"
            f"{translated_text}"
        )

        if len(body) <= 2000:
            return self._with_reply_marker(body, reply_marker)

        return self._with_reply_marker(f"{body[:1996]}...", reply_marker)

    @staticmethod
    def _format_webhook_mirror_message(
        message: discord.Message,
        result: TranslationResult,
        *,
        reply_marker: str = "",
    ) -> str:
        translated_text = result.translated_text.strip()
        if Translation._is_passthrough_translation_result(result):
            if len(translated_text) <= 2000:
                return Translation._with_reply_marker(translated_text, reply_marker)
            return Translation._with_reply_marker(
                f"{translated_text[:1996]}...",
                reply_marker,
            )

        source_url = getattr(message, "jump_url", None)
        if not source_url:
            if len(translated_text) <= 2000:
                return Translation._with_reply_marker(translated_text, reply_marker)
            return Translation._with_reply_marker(
                f"{translated_text[:1996]}...",
                reply_marker,
            )

        source_link = f"\n-# [↗]({source_url})"
        max_text_length = max(1, 2000 - len(source_link) - 3)
        if len(translated_text) > max_text_length:
            translated_text = f"{translated_text[:max_text_length]}..."
        return Translation._with_reply_marker(
            f"{translated_text}{source_link}",
            reply_marker,
        )

    @staticmethod
    def _is_passthrough_translation_result(result: TranslationResult) -> bool:
        return result.provider == "passthrough"

    def _reply_marker_for(self, message: discord.Message, target_channel) -> str:
        reference = getattr(message, "reference", None)
        if reference is None:
            return ""

        referenced_message_id = getattr(reference, "message_id", None)
        referenced_message = getattr(reference, "resolved", None)
        if referenced_message_id is None:
            referenced_message_id = getattr(referenced_message, "id", None)
        if referenced_message_id is None:
            return ""

        mirrored_message = self.registry.by_source_message_id.get(referenced_message_id)
        if mirrored_message is not None:
            target_message_id = mirrored_message.mirror_message_id
            target_channel_id = mirrored_message.mirror_channel_id
            reply_label = mirrored_message.mirror_reply_label
        else:
            mirrored_message = self.registry.by_mirror_message_id.get(
                referenced_message_id
            )
            if mirrored_message is None:
                return ""
            target_message_id = mirrored_message.source_message_id
            target_channel_id = mirrored_message.source_channel_id
            reply_label = mirrored_message.source_reply_label

        guild_id = getattr(getattr(target_channel, "guild", None), "id", None)
        if guild_id is None:
            guild_id = getattr(getattr(message, "guild", None), "id", None)

        if guild_id is None:
            return reply_label

        reply_url = (
            f"https://discord.com/channels/{guild_id}/"
            f"{target_channel_id}/{target_message_id}"
        )
        return f"↩ Replying to [{reply_label}]({reply_url})"

    @classmethod
    def _reply_label_for_message(cls, message: discord.Message) -> str:
        author = getattr(message, "author", None)
        author_name = getattr(author, "display_name", None) or getattr(
            author,
            "name",
            None,
        )
        content = cls._reply_marker_excerpt(getattr(message, "content", ""))

        return cls._reply_label_from_parts(author_name, content)

    @classmethod
    def _reply_label_for_result(
        cls,
        message: discord.Message,
        result: TranslationResult,
    ) -> str:
        author = getattr(message, "author", None)
        author_name = getattr(author, "display_name", None) or getattr(
            author,
            "name",
            None,
        )
        content = cls._reply_marker_excerpt(result.translated_text)

        return cls._reply_label_from_parts(author_name, content)

    @classmethod
    def _reply_label_from_parts(cls, author_name, content: str) -> str:
        if author_name and content:
            return cls._escape_reply_link_text(f"{author_name}: {content}")
        if author_name:
            return cls._escape_reply_link_text(str(author_name))
        if content:
            return cls._escape_reply_link_text(content)
        return "mirrored message"

    @staticmethod
    def _reply_marker_excerpt(content: str, max_length: int = 80) -> str:
        text = Translation._without_mirror_chrome(str(content or ""))
        text = " ".join(text.split())
        if not text:
            return ""
        if len(text) <= max_length:
            return text
        return f"{text[: max_length - 3].rstrip()}..."

    @staticmethod
    def _without_mirror_chrome(content: str) -> str:
        text = re.sub(
            r"^-#\s*↩\s*Replying to\s+.+\n",
            "",
            content,
            count=1,
        )
        text = re.sub(
            r"(?:^|\n)-#\s*\[↗\]\(https://discord\.com/channels/\d+/\d+/\d+\)\s*$",
            "",
            text,
        ).strip()
        return text

    @staticmethod
    def _escape_reply_link_text(text: str) -> str:
        escaped = discord.utils.escape_markdown(str(text), as_needed=True)
        return escaped.replace("[", r"\[").replace("]", r"\]")

    @staticmethod
    def _with_reply_marker(text: str, reply_marker: str = "") -> str:
        if not reply_marker:
            return text

        prefix = f"-# {reply_marker}\n"
        if len(prefix) + len(text) <= 2000:
            return f"{prefix}{text}"

        max_text_length = max(1, 2000 - len(prefix) - 3)
        return f"{prefix}{text[:max_text_length]}..."

    @staticmethod
    def _webhook_username(message: discord.Message) -> str:
        display_name = getattr(message.author, "display_name", "") or "Unknown"
        username = " ".join(display_name.split())
        return username[:80] or "Unknown"

    @staticmethod
    def _webhook_avatar_url(message: discord.Message) -> Optional[str]:
        avatar = getattr(message.author, "display_avatar", None)
        url = getattr(avatar, "url", None)
        return str(url) if url else None

    def _format_writing_feedback(
        self,
        message: discord.Message,
        result: WritingFeedbackResult,
    ) -> str:
        if result.llm_rewrite:
            return self._format_writing_rewrite(message, result)

        author = discord.utils.escape_markdown(message.author.display_name)
        target = result.target_level or config.WRITING_FEEDBACK_TARGET_LEVEL
        level = result.estimated_level or level_for_score(result.score)
        language = (result.language or "").upper()
        lines = [
            f"**{author}** {language} sentence production: "
            f"{result.score}/100 ({level} · goal: {target})"
        ]
        if result.summary:
            lines.append(result.summary)
        if result.strengths:
            lines.append("Strengths: " + "; ".join(result.strengths[:2]))

        for issue in result.issues[: config.WRITING_FEEDBACK_MAX_ISSUES]:
            suggestion = ""
            if issue.suggestions:
                suggestion = f" Suggestion: {issue.suggestions[0]}"
            move = f" Improvement: {issue.improvement}" if issue.improvement else ""
            lines.append(
                f"- [{issue.issue_type}] {issue.message}{suggestion}{move}"
            )

        if result.recommendation:
            lines.append(f"Suggested sentence: {result.recommendation}")
        if result.rewrite_notes:
            lines.append("Upgrade moves:")
            lines.extend(f"- {note}" for note in result.rewrite_notes)
        if result.next_step:
            lines.append(f"Next step: {result.next_step}")

        body = "\n".join(lines)
        if len(body) <= 2000:
            return body

        return f"{body[:1996]}..."

    def _format_writing_rewrite(
        self,
        message: discord.Message,
        result: WritingFeedbackResult,
    ) -> str:
        target = result.target_level or config.WRITING_FEEDBACK_TARGET_LEVEL
        level = result.estimated_level or level_for_score(result.score)
        language = (result.language or "").upper()
        lines = [
            f"**{discord.utils.escape_markdown(message.author.display_name)}** "
            f"{language} sentence suggestion: {result.score}/100 "
            f"({level} · goal: {target})",
            "",
            "Original:",
            result.source_text.strip(),
            "",
            "Suggested wording:",
            result.recommendation.strip() if result.recommendation else "",
        ]

        if result.rewrite_notes:
            lines.extend(["", "Upgrade moves:"])
            lines.extend(f"- {note}" for note in result.rewrite_notes)
        if result.next_step:
            lines.extend(["", f"Next step: {result.next_step}"])

        body = "\n".join(line for line in lines if line is not None)
        if len(body) <= 2000:
            return body

        return f"{body[:1996]}..."


def build_translation_service(channel_pairs, guild_settings=None) -> TranslationService:
    language_pairs = []
    provider_routes = {}
    guild_settings = guild_settings or {}
    for channel_pair in channel_pairs:
        forward_pair = LanguagePair(channel_pair.source_lang, channel_pair.mirror_lang)
        reverse_pair = LanguagePair(channel_pair.mirror_lang, channel_pair.source_lang)
        language_pairs.append(forward_pair)
        language_pairs.append(reverse_pair)

        if channel_pair.guild_id is not None:
            settings = guild_settings.get(channel_pair.guild_id)
            if settings is not None:
                provider_routes[
                    (
                        channel_pair.guild_id,
                        forward_pair.source,
                        forward_pair.target,
                    )
                ] = settings.provider_for(
                    forward_pair.source,
                    forward_pair.target,
                    "",
                )
                provider_routes[
                    (
                        channel_pair.guild_id,
                        reverse_pair.source,
                        reverse_pair.target,
                    )
                ] = settings.provider_for(
                    reverse_pair.source,
                    reverse_pair.target,
                    "",
                )

    providers = []
    argos_pairs = []
    gemini_pairs = []
    llm_pairs = []
    llm_provider_names = LLM_TRANSLATION_PROVIDERS - {"gemini"}
    for pair in language_pairs:
        provider_names = {
            provider_name
            for (guild_id, source, target), provider_name in provider_routes.items()
            if source.casefold() == pair.source.casefold()
            and target.casefold() == pair.target.casefold()
        }

        for provider_name in provider_names:
            if provider_name in llm_provider_names:
                llm_pairs.append(pair)
            elif provider_name == "argos":
                argos_pairs.append(pair)
            elif provider_name == "gemini":
                gemini_pairs.append(pair)
            else:
                raise ValueError(
                    f"Unsupported translation provider for "
                    f"{pair.source}->{pair.target}: {provider_name}"
                )

    dedupe_pairs = lambda pairs: list(
        {  # noqa: E731
            (pair.source.casefold(), pair.target.casefold()): pair for pair in pairs
        }.values()
    )
    argos_pairs = dedupe_pairs(argos_pairs)
    gemini_pairs = dedupe_pairs(gemini_pairs)
    llm_pairs = dedupe_pairs(llm_pairs)

    if llm_pairs:
        providers.append(
            OpenCodeTranslateProvider(
                llm_pairs,
                client=build_llm_client(
                    model=config.TRANSLATION_LLM_MODEL,
                    timeout_seconds=config.TRANSLATION_LLM_TIMEOUT_SECONDS,
                    rate_limit_cooldown_seconds=(
                        config.TRANSLATION_LLM_COOLDOWN_SECONDS
                    ),
                ),
            )
        )
    if argos_pairs:
        providers.append(ArgosTranslateProvider(argos_pairs))
    if gemini_pairs:
        providers.append(
            GeminiTranslateProvider(
                gemini_pairs,
                api_key=config.WRITING_FEEDBACK_GEMINI_API_KEY,
                model=config.WRITING_FEEDBACK_GEMINI_MODEL,
                timeout_seconds=config.WRITING_FEEDBACK_LLM_TIMEOUT_SECONDS,
                rate_limit_cooldown_seconds=(
                    config.TRANSLATION_GEMINI_RATE_LIMIT_COOLDOWN_SECONDS
                ),
            )
        )

    provider = TranslationProviderRouter(providers, routes=provider_routes)
    if config.TRANSLATION_NORMALIZE_SLANG:
        provider = SlangAwareTranslationProvider(provider)

    return TranslationService(
        [provider],
        cache=build_translation_cache(),
        max_concurrency=config.TRANSLATION_MAX_CONCURRENCY,
    )


def build_translation_cache():
    if (
        config.TRANSLATION_PERSISTENT_CACHE_ENABLED
        and config.TRANSLATION_CACHE_SIZE > 0
    ):
        return SQLiteTranslationCache(
            config.TRANSLATION_CACHE_FILE,
            max_size=config.TRANSLATION_CACHE_SIZE,
        )
    return TranslationCache(max_size=config.TRANSLATION_CACHE_SIZE)


def build_llm_client(
    *,
    model="",
    timeout_seconds=None,
    rate_limit_cooldown_seconds=None,
) -> OpenAICompatibleLLMClient:
    settings = config.llm_provider_config(
        config.LLM_PROVIDER,
        model=model,
        timeout_seconds=timeout_seconds,
        rate_limit_cooldown_seconds=rate_limit_cooldown_seconds,
    )
    return OpenAICompatibleLLMClient(settings)


def build_writing_feedback_service() -> Optional[WritingFeedbackService]:
    if not config.WRITING_FEEDBACK_ENABLED:
        return None

    provider_name = config.WRITING_FEEDBACK_PROVIDER
    llm_provider_names = LLM_TRANSLATION_PROVIDERS - {"gemini"}
    shared_llm_client = None

    if provider_name in llm_provider_names:
        shared_llm_client = build_llm_client(
            model=config.WRITING_FEEDBACK_LLM_MODEL,
            timeout_seconds=config.WRITING_FEEDBACK_LLM_TIMEOUT_SECONDS,
            rate_limit_cooldown_seconds=(
                config.WRITING_FEEDBACK_LLM_RATE_LIMIT_COOLDOWN_SECONDS
            ),
        )
        feedback_provider = LLMWritingFeedbackProvider(
            config.WRITING_FEEDBACK_LANGUAGES,
            client=shared_llm_client,
        )
    elif provider_name == "grammalecte":
        feedback_provider = GrammalecteWritingFeedbackProvider(
            config.WRITING_FEEDBACK_LANGUAGES
        )
    else:
        raise ValueError(
            f"Unsupported writing feedback provider: {provider_name}"
        )

    rewrite_provider = build_writing_rewrite_provider(client=shared_llm_client)
    return WritingFeedbackService(
        [feedback_provider],
        rewrite_provider=rewrite_provider,
        score_threshold=config.WRITING_FEEDBACK_SCORE_THRESHOLD,
        recommend_threshold=config.WRITING_FEEDBACK_RECOMMEND_THRESHOLD,
        target_level=config.WRITING_FEEDBACK_TARGET_LEVEL,
    )


def build_writing_rewrite_provider(client=None):
    provider_name = config.WRITING_FEEDBACK_LLM_PROVIDER
    if provider_name == "none":
        return None

    llm_provider_names = LLM_TRANSLATION_PROVIDERS - {"gemini"}
    if provider_name in llm_provider_names:
        if client is None:
            client = build_llm_client(
                model=config.WRITING_FEEDBACK_LLM_MODEL,
                timeout_seconds=config.WRITING_FEEDBACK_LLM_TIMEOUT_SECONDS,
                rate_limit_cooldown_seconds=(
                    config.WRITING_FEEDBACK_LLM_RATE_LIMIT_COOLDOWN_SECONDS
                ),
            )
        return LLMWritingRewriteProvider(client=client)

    if provider_name != "gemini":
        raise ValueError(
            "Unsupported writing feedback LLM provider: "
            f"{provider_name}"
        )

    return GeminiWritingRewriteProvider(
        api_key=config.WRITING_FEEDBACK_GEMINI_API_KEY,
        model=config.WRITING_FEEDBACK_GEMINI_MODEL,
        timeout_seconds=config.WRITING_FEEDBACK_LLM_TIMEOUT_SECONDS,
        rate_limit_cooldown_seconds=(
            config.WRITING_FEEDBACK_LLM_RATE_LIMIT_COOLDOWN_SECONDS
        ),
    )


def build_translation_analytics() -> Optional[TranslationAnalytics]:
    if not config.TRANSLATION_ANALYTICS_ENABLED:
        return None
    return TranslationAnalytics(config.TRANSLATION_ANALYTICS_FILE)


async def setup(client):
    guild_settings = load_guild_translation_settings(client.guilds)
    channel_pairs = channel_pairs_from_guild_settings(guild_settings)
    service = build_translation_service(channel_pairs, guild_settings)
    await service.warmup()
    writing_feedback_service = build_writing_feedback_service()
    await client.add_cog(
        Translation(
            client,
            service,
            channel_pairs,
            writing_feedback_service,
            guild_settings,
            analytics=build_translation_analytics(),
        )
    )


def load_guild_translation_settings(guilds):
    store = TranslationSettingsStore(config.TRANSLATION_GUILD_SETTINGS_FILE)
    return store.load_all()


def channel_pairs_from_guild_settings(guild_settings):
    pairs = []
    for settings in guild_settings.values():
        if not settings.configured:
            continue
        pairs.append(
            TranslationChannelPair(
                guild_id=settings.guild_id,
                source_channel_id=settings.source_channel_id,
                mirror_channel_id=settings.mirror_channel_id,
                source_lang=settings.source_lang,
                mirror_lang=settings.mirror_lang,
            )
        )
    return pairs
