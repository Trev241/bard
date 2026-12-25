import datetime
import json
import logging
import hmac
import hashlib
import secrets
import asyncio
import re
from urllib.parse import urlencode

from bot import client, app, config, socketio
from flask import (
    abort,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from threading import Timer
import requests
from flask_socketio import join_room

from bot.cogs.music import Music
from bot.core.dashboard_mirror import (
    MIRROR_JOIN_EVENT,
    build_transcript_entry,
    mirror_guild_room,
)
from bot.core.logging_service import recent_logs
from bot.core.translation import TranslationError
from bot.core.translation_analytics import TranslationAnalytics
from bot.core.translation_settings import (
    DEFAULT_TRANSLATION_PROVIDER,
    GlobalTranslationSettings,
    GuildTranslationSettings,
    SUPPORTED_TRANSLATION_PROVIDERS,
    TranslationSettingsStore,
    direction_key,
)
from bot.core.writing_feedback import (
    GeminiWritingRewriteProvider,
    WritingFeedbackError,
)

logger = logging.getLogger(__name__)
DISCORD_API_BASE_URL = "https://discord.com/api/v10"
DISCORD_OAUTH_AUTHORIZE_URL = "https://discord.com/oauth2/authorize"
DISCORD_OAUTH_TOKEN_URL = f"{DISCORD_API_BASE_URL}/oauth2/token"
DISCORD_ADMINISTRATOR_PERMISSION = 0x8
NORMALIZATION_RULES_FILE = config.TRANSLATION_RESOURCES_DIR / "normalization.en.json"
TRANSLATION_SETTINGS_STORE = TranslationSettingsStore(
    config.TRANSLATION_GUILD_SETTINGS_FILE,
    default_batch_window_ms=config.DEFAULT_TRANSLATION_GEMINI_BATCH_WINDOW_MS,
    default_batch_max_size=config.DEFAULT_TRANSLATION_GEMINI_BATCH_MAX_SIZE,
)


@app.context_processor
def inject_client_info():
    head_commit = {}
    try:
        fp = open(config.HEAD_COMMIT_DUMP)
    except FileNotFoundError:
        logger.warning("Failed to open head-commit.json")
    else:
        with fp:
            head_commit = json.load(fp)

    client_avatar = (
        client.user.avatar.url
        if client.user and client.user.avatar
        else "/static/placeholder_icon.png"
    )
    return {"client_avatar": client_avatar, "head_commit": head_commit, "config": config}


@app.route("/")
@app.route("/index")
def index():
    return render_template("index.html")


@app.before_request
def require_dashboard_auth():
    g.dashboard_user = session.get("discord_user")
    if not config.DASHBOARD_AUTH_ENABLED:
        return None

    path = request.path.rstrip("/")
    if not path.startswith("/dashboard"):
        return None
    if path.startswith("/dashboard/auth"):
        return None

    if not dashboard_oauth_configured():
        return render_template("dashboard_auth_setup.html"), 503

    if not session.get("discord_user"):
        return redirect(url_for("dashboard_login", next=request.full_path))

    return None


@app.route("/dashboard/auth/login")
def dashboard_login():
    if not dashboard_oauth_configured():
        return render_template("dashboard_auth_setup.html"), 503

    state = secrets.token_urlsafe(24)
    session["dashboard_oauth_state"] = state
    next_url = request.args.get("next") or url_for("dashboard")
    session["dashboard_auth_next"] = next_url
    params = {
        "client_id": config.DASHBOARD_DISCORD_CLIENT_ID,
        "redirect_uri": config.DASHBOARD_DISCORD_REDIRECT_URI,
        "response_type": "code",
        "scope": "identify guilds",
        "state": state,
    }
    return redirect(f"{DISCORD_OAUTH_AUTHORIZE_URL}?{urlencode(params)}")


@app.route("/dashboard/auth/callback")
def dashboard_auth_callback():
    if request.args.get("state") != session.pop("dashboard_oauth_state", None):
        abort(403)

    code = request.args.get("code")
    if not code:
        abort(400)

    token = exchange_discord_oauth_code(code)
    user = discord_api_get("/users/@me", token["access_token"])
    guilds = discord_api_get("/users/@me/guilds", token["access_token"])
    session["discord_user"] = {
        "id": int(user["id"]),
        "username": user.get("global_name") or user.get("username") or "Discord user",
        "avatar": user.get("avatar"),
    }
    session["discord_guilds"] = guilds

    next_url = session.pop("dashboard_auth_next", None) or url_for("dashboard")
    return redirect(next_url)


@app.route("/dashboard/auth/logout")
def dashboard_logout():
    session.pop("discord_user", None)
    session.pop("discord_guilds", None)
    session.pop("dashboard_oauth_state", None)
    return redirect(url_for("index"))


@app.route("/dashboard")
def dashboard():
    music: Music = client.get_cog("Music")

    client_dtls = {}
    if music and music.playback_manager:
        client_dtls["curr_song"] = music.service.now()
        client_dtls["queue"] = list(music.service.queue())
        client_dtls["playback_paused"] = music.is_playback_paused()

    if client_dtls.get("curr_song"):
        return render_template("dashboard.html", client_dtls=client_dtls)
    else:
        return render_template("banner.html")


@app.route("/dashboard/logs")
def logs_dashboard():
    lines = parse_lines_arg(default=300, maximum=2000)
    return render_template(
        "logs.html",
        log_lines=recent_logs(max_lines=lines),
        line_count=lines,
        log_file=config.LOG_FILE.name,
    )


@app.route("/dashboard/logs/data")
def logs_data():
    lines = parse_lines_arg(default=300, maximum=2000)
    return jsonify({"lines": recent_logs(max_lines=lines), "line_count": lines})


@app.route("/dashboard/analysis")
def analysis_dashboard():
    guilds = authorized_dashboard_guilds()
    selected_guild_id = selected_analysis_guild_id(guilds)
    summary = translation_analytics().summary(guild_id=selected_guild_id)
    return render_template(
        "analysis.html",
        guilds=guilds,
        selected_guild_id=selected_guild_id,
        summary=summary,
        analytics_enabled=config.TRANSLATION_ANALYTICS_ENABLED,
    )


@app.route("/dashboard/analysis/data")
def analysis_data():
    guilds = authorized_dashboard_guilds()
    selected_guild_id = selected_analysis_guild_id(guilds)
    return jsonify(
        translation_analytics().summary(guild_id=selected_guild_id)
    )


def translation_analytics():
    return TranslationAnalytics(config.TRANSLATION_ANALYTICS_FILE)


def selected_analysis_guild_id(guilds):
    raw_guild_id = request.args.get("guild_id")
    allowed_ids = {guild.id for guild in guilds}
    try:
        guild_id = int(raw_guild_id) if raw_guild_id else None
    except (TypeError, ValueError):
        guild_id = None
    if guild_id in allowed_ids:
        return guild_id
    return None


@app.route("/dashboard/mirror", methods=["GET", "POST"])
def mirror_dashboard():
    guilds = authorized_dashboard_guilds()
    selected_guild_id = selected_dashboard_guild_id(
        guilds,
        request.form if request.method == "POST" else None,
    )
    selected_guild = guild_by_id(selected_guild_id)
    settings = current_translation_dashboard_settings(selected_guild)
    configured = bool(selected_guild is not None and settings.configured)
    side = str(
        request.form.get("side") or request.args.get("side") or "mirror"
    ).strip().casefold()
    if side not in {"source", "mirror"}:
        side = "mirror"
    draft = request.form.get("text", "") if request.method == "POST" else ""
    action = request.form.get("action", "") if request.method == "POST" else ""
    errors = []
    status = None
    transcript = []
    translation_cog = client.get_cog("Translation")

    if selected_guild is None:
        if request.method == "POST":
            errors.append("Choose a guild before using the mirror.")
    elif not configured:
        errors.append(
            "Configure source and mirror channels, languages, and providers before using the mirror."
        )

    if request.method == "POST" and not errors:
        if translation_cog is None:
            errors.append("The translation mirror is not loaded yet.")
        elif action == "send":
            if not draft.strip():
                errors.append("Write a sentence before mirroring it.")
            else:
                user = getattr(g, "dashboard_user", None) or {}
                author_name = user.get("username") or "Dashboard user"
                avatar_url = dashboard_avatar_url(user)
                try:
                    run_bot_coroutine(
                        translation_cog.send_dashboard_message(
                            selected_guild.id,
                            side,
                            draft,
                            author_name,
                            avatar_url=avatar_url,
                        )
                    )
                    status = "sent"
                    draft = ""
                except (TranslationError, ValueError) as exc:
                    errors.append(str(exc))
                except Exception:
                    logger.warning(
                        "Failed to mirror dashboard message.",
                        exc_info=True,
                    )
                    errors.append("Could not mirror that message right now.")

    if (
        selected_guild is not None
        and configured
        and translation_cog is not None
    ):
        try:
            transcript = run_bot_coroutine(
                translation_cog.recent_dashboard_transcript(
                    selected_guild.id,
                    limit=30,
                )
            )
        except Exception:
            logger.warning(
                "Failed to load dashboard mirror transcript.",
                exc_info=True,
            )

    return render_template(
        "mirror.html",
        guilds=guilds,
        selected_guild=selected_guild,
        settings=settings,
        configured=configured,
        side=side,
        draft=draft,
        transcript=transcript,
        status=status,
        errors=errors,
        target_level=config.WRITING_FEEDBACK_TARGET_LEVEL,
        source_channel_name=channel_name_for_id(
            selected_guild,
            settings.source_channel_id,
        ),
        mirror_channel_name=channel_name_for_id(
            selected_guild,
            settings.mirror_channel_id,
        ),
        feedback_enabled=bool(
            config.WRITING_FEEDBACK_ENABLED and translation_cog is not None
        ),
    )


@app.route("/dashboard/mirror/send", methods=["POST"])
def mirror_send_message():
    payload = request.get_json(silent=True) or request.form
    guilds = authorized_dashboard_guilds()
    allowed_ids = {guild.id for guild in guilds}
    try:
        guild_id = int(payload.get("guild_id"))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="Invalid guild."), 400
    if guild_id not in allowed_ids:
        return jsonify(ok=False, error="Guild is not authorized."), 403
    side = str(payload.get("side") or "mirror").strip().casefold()
    if side not in {"source", "mirror"}:
        side = "mirror"
    text = str(payload.get("text") or "").strip()
    if not text:
        return jsonify(ok=False, error="Write a sentence before sending."), 400
    translation_cog = client.get_cog("Translation")
    if translation_cog is None:
        return jsonify(ok=False, error="The mirror is not loaded yet."), 503
    user = getattr(g, "dashboard_user", None) or {}
    author_name = user.get("username") or "Dashboard user"
    avatar_url = dashboard_avatar_url(user)
    try:
        result = run_bot_coroutine(
            translation_cog.send_dashboard_message(
                guild_id,
                side,
                text,
                author_name,
                avatar_url=avatar_url,
            )
        )
    except (TranslationError, ValueError) as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception:
        logger.warning("Failed to mirror dashboard message.", exc_info=True)
        return jsonify(ok=False, error="Could not mirror that message right now."), 500

    now = datetime.datetime.now(datetime.timezone.utc)
    timestamp = now.timestamp()
    time_label = now.strftime("%b %d, %H:%M")
    target_side = "source" if side == "mirror" else "mirror"
    pair = result.translation.pair
    entries = [
        build_transcript_entry(
            message_id=getattr(result.origin_message, "id", ""),
            side=side,
            language=pair.source,
            author=author_name,
            content=text,
            discord_url=getattr(result.origin_message, "jump_url", None),
            timestamp=timestamp,
            time_label=time_label,
        )
    ]
    if result.mirrored_message is not None:
        entries.append(
            build_transcript_entry(
                message_id=getattr(result.mirrored_message, "id", ""),
                side=target_side,
                language=pair.target,
                author=author_name,
                content=result.translation.translated_text,
                discord_url=getattr(result.mirrored_message, "jump_url", None),
                timestamp=timestamp + 0.001,
                time_label=time_label,
            )
        )
    return jsonify(
        ok=True,
        status="sent",
        side=side,
        entries=entries,
    )


@app.route("/dashboard/mirror/action", methods=["POST"])
def mirror_message_action():
    payload = request.get_json(silent=True) or request.form
    action = str(payload.get("action") or "").strip().casefold()
    if action not in {"feedback", "suggestion", "translation"}:
        return jsonify(ok=False, error="Unknown mirror action."), 400
    guilds = authorized_dashboard_guilds()
    allowed_ids = {guild.id for guild in guilds}
    try:
        guild_id = int(payload.get("guild_id"))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="Invalid guild."), 400
    if guild_id not in allowed_ids:
        return jsonify(ok=False, error="Guild is not authorized."), 403
    side = str(payload.get("side") or "mirror").strip().casefold()
    if side not in {"source", "mirror"}:
        side = "mirror"
    text = str(payload.get("text") or "").strip()
    if not text:
        return jsonify(ok=False, error="Message text is required."), 400
    translation_cog = client.get_cog("Translation")
    if translation_cog is None:
        return jsonify(ok=False, error="The mirror is not loaded yet."), 503
    try:
        if action == "feedback":
            if not config.WRITING_FEEDBACK_ENABLED:
                return jsonify(ok=False, error="Writing feedback is disabled."), 400
            result = run_bot_coroutine(
                translation_cog.assess_dashboard_draft(guild_id, side, text)
            )
            if result is None:
                return jsonify(ok=False, error="Writing feedback is not enabled."), 503
            return jsonify(
                ok=True,
                action=action,
                feedback=serialize_feedback_result(result),
            )
        if action == "suggestion":
            if not config.WRITING_FEEDBACK_ENABLED:
                return jsonify(ok=False, error="Sentence suggestions are disabled."), 400
            result = run_bot_coroutine(
                translation_cog.suggest_dashboard_message(guild_id, side, text)
            )
            if result is None or not result.recommendation:
                return jsonify(
                    ok=False,
                    error="No sentence suggestion is available right now.",
                ), 503
            return jsonify(
                ok=True,
                action=action,
                suggestion={
                    "original": result.source_text,
                    "text": result.recommendation,
                    "notes": list(result.rewrite_notes),
                    "target_level": result.target_level,
                    "provider": result.provider,
                },
            )
        result = run_bot_coroutine(
            translation_cog.translate_dashboard_message(guild_id, side, text)
        )
        return jsonify(
            ok=True,
            action=action,
            translation={
                "text": result.translated_text,
                "source": result.pair.source,
                "target": result.pair.target,
                "provider": result.provider,
                "cache_hit": result.cache_hit,
            },
        )
    except (WritingFeedbackError, TranslationError, ValueError) as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception:
        logger.warning("Dashboard mirror action failed.", exc_info=True)
        return jsonify(ok=False, error="That action failed. Try again shortly."), 500


def serialize_feedback_result(result):
    return {
        "score": result.score,
        "estimated_level": result.estimated_level,
        "target_level": result.target_level,
        "summary": result.summary,
        "strengths": list(result.strengths),
        "criteria": dict(result.criteria),
        "issues": [
            {
                "issue_type": issue.issue_type,
                "message": issue.message,
                "suggestions": list(issue.suggestions),
                "improvement": issue.improvement,
            }
            for issue in result.issues
        ],
        "recommendation": result.recommendation,
        "notes": list(result.rewrite_notes),
        "next_step": result.next_step,
    }


def channel_name_for_id(guild, channel_id):
    if not channel_id:
        return "channel"
    channel = None
    if guild is not None:
        get_channel = getattr(guild, "get_channel", None)
        if callable(get_channel):
            channel = get_channel(int(channel_id))
        if channel is None:
            for candidate in getattr(guild, "text_channels", ()) or ():
                if getattr(candidate, "id", None) == int(channel_id):
                    channel = candidate
                    break
    if channel is None and hasattr(client, "get_channel"):
        channel = client.get_channel(int(channel_id))
    name = getattr(channel, "name", None)
    return str(name) if name else str(channel_id)


@app.route("/dashboard/translation", methods=["GET", "POST"])
def translation_settings_dashboard():
    status = None
    errors = []
    guilds = authorized_dashboard_guilds()
    active_tab = normalized_translation_tab(request.args.get("tab"))
    selected_guild_id = selected_dashboard_guild_id(guilds)
    selected_guild = guild_by_id(selected_guild_id)

    if request.method == "POST":
        selected_guild_id = selected_dashboard_guild_id(guilds, request.form)
        selected_guild = guild_by_id(selected_guild_id)
        action = request.form.get("action", "save_mirror_settings")
        active_tab = tab_for_action(action)

        if action == "save_batch_config":
            batch_errors = save_batch_config_from_form(request.form)
            errors.extend(batch_errors)
            if not errors:
                status = "batch_config_saved"
        elif action == "add_normalization_rule":
            normalization_errors = add_normalization_rule_from_form(request.form)
            errors.extend(normalization_errors)
            if not errors:
                schedule_translation_settings_reload()
                status = "normalization_added"
        elif action == "edit_normalization_rule":
            normalization_errors = edit_normalization_rule_from_form(request.form)
            errors.extend(normalization_errors)
            if not errors:
                schedule_translation_settings_reload()
                status = "normalization_updated"
        elif action == "delete_normalization_rule":
            normalization_errors = delete_normalization_rule_from_form(request.form)
            errors.extend(normalization_errors)
            if not errors:
                schedule_translation_settings_reload()
                status = "normalization_deleted"
        elif selected_guild is None:
            errors.append("Choose a guild before changing translation settings.")
        elif action == "reset" and selected_guild is not None:
            TRANSLATION_SETTINGS_STORE.save(
                GuildTranslationSettings(guild_id=selected_guild.id)
            )
            schedule_translation_settings_reload()
            status = "reset"
        elif action in {
            "save_guild_settings",
            "save_mirror_settings",
            "save_feedback_settings",
            "save",
        }:
            setting, form_errors = translation_settings_from_form(
                selected_guild,
                request.form,
            )
            errors.extend(form_errors)
            if not errors:
                TRANSLATION_SETTINGS_STORE.save(setting)
                schedule_translation_settings_reload()
                status = "guild_saved"
        elif action == "save_translation_settings":
            setting, form_errors = translation_settings_from_form(
                selected_guild,
                request.form,
            )
            errors.extend(form_errors)
            if not errors:
                TRANSLATION_SETTINGS_STORE.save(setting)
                schedule_translation_settings_reload()
                status = "translation_saved"

    settings = current_translation_dashboard_settings(selected_guild)
    return render_template(
        "translation_settings.html",
        guilds=guilds,
        selected_guild=selected_guild,
        channels=text_channels_for_guild(selected_guild),
        settings=settings,
        batch_config=current_batch_config(),
        active_tab=active_tab,
        normalization_rules=load_normalization_rules(),
        default_prompt=GeminiWritingRewriteProvider.DEFAULT_SYSTEM_PROMPT,
        status=status,
        errors=errors,
    )


def parse_lines_arg(default, maximum):
    try:
        lines = int(request.args.get("lines", default))
    except (TypeError, ValueError):
        lines = default

    return max(1, min(lines, maximum))


def current_translation_dashboard_settings(guild):
    if guild is None:
        return GuildTranslationSettings(guild_id=0)

    return TRANSLATION_SETTINGS_STORE.get(guild.id)


def current_batch_config():
    return {
        "window_ms": config.TRANSLATION_GEMINI_BATCH_WINDOW_MS,
        "max_size": config.TRANSLATION_GEMINI_BATCH_MAX_SIZE,
    }


def tab_for_action(action):
    if action in {
        "save_batch_config",
        "add_normalization_rule",
        "edit_normalization_rule",
        "delete_normalization_rule",
    }:
        return "global"
    return "guild"


def normalized_translation_tab(tab):
    tab = str(tab or "guild").strip().casefold()
    if tab in {"guild", "global"}:
        return tab
    if tab in {"mirror", "translation", "feedback"}:
        return "guild"
    if tab == "normalization":
        return "global"
    return "guild"


def save_batch_config_from_form(form):
    batch_settings, errors = batch_config_from_form(form)
    if errors:
        return errors

    persist_batch_config(batch_settings)
    return []


def batch_config_from_form(form):
    window_ms, window_errors = int_from_form(
        form,
        "translation_gemini_batch_window_ms",
        "Batch window",
        minimum=0,
        maximum=10000,
    )
    max_size, max_size_errors = int_from_form(
        form,
        "translation_gemini_batch_max_size",
        "Batch size",
        minimum=1,
        maximum=50,
    )
    errors = window_errors + max_size_errors
    if errors:
        return None, errors

    return (
        GlobalTranslationSettings(
            gemini_batch_window_ms=window_ms,
            gemini_batch_max_size=max_size,
        ),
        [],
    )


def persist_batch_config(batch_settings):
    TRANSLATION_SETTINGS_STORE.save_global(batch_settings)
    config.TRANSLATION_GEMINI_BATCH_WINDOW_MS = (
        batch_settings.gemini_batch_window_ms
    )
    config.TRANSLATION_GEMINI_BATCH_MAX_SIZE = batch_settings.gemini_batch_max_size
    logger.info(
        "Updated Gemini translation batching: window_ms=%s, max_size=%s.",
        batch_settings.gemini_batch_window_ms,
        batch_settings.gemini_batch_max_size,
    )


def int_from_form(form, field_name, label, *, minimum, maximum):
    raw_value = (form.get(field_name) or "").strip()
    try:
        value = int(raw_value)
    except ValueError:
        return None, [f"{label} must be a number from {minimum} to {maximum}."]

    if not minimum <= value <= maximum:
        return None, [f"{label} must be from {minimum} to {maximum}."]

    return value, []


def translation_settings_from_form(guild, form):
    errors = []
    source_channel_id = (form.get("source_channel_id") or "").strip()
    mirror_channel_id = (form.get("mirror_channel_id") or "").strip()
    source_lang = (form.get("source_lang") or "en").strip().casefold() or "en"
    mirror_lang = (form.get("mirror_lang") or "fr").strip().casefold() or "fr"
    source_to_mirror_provider = (
        form.get("source_to_mirror_provider") or DEFAULT_TRANSLATION_PROVIDER
    ).strip().casefold()
    mirror_to_source_provider = (
        form.get("mirror_to_source_provider") or DEFAULT_TRANSLATION_PROVIDER
    ).strip().casefold()
    threshold = (form.get("auto_rewrite_threshold") or "").strip()
    extra_instructions = (form.get("llm_extra_instructions") or "").strip()

    for label, provider in (
        ("Source to mirror translation service", source_to_mirror_provider),
        ("Mirror to source translation service", mirror_to_source_provider),
    ):
        if provider not in SUPPORTED_TRANSLATION_PROVIDERS:
            errors.append(f"{label} must be OpenCode, Gemini, or Argos.")

    channel_ids = {str(channel.id) for channel in text_channels_for_guild(guild)}
    if source_channel_id and source_channel_id not in channel_ids:
        errors.append("Source channel must belong to the selected guild.")
    if mirror_channel_id and mirror_channel_id not in channel_ids:
        errors.append("Mirror channel must belong to the selected guild.")
    if (
        source_channel_id
        and mirror_channel_id
        and source_channel_id == mirror_channel_id
    ):
        errors.append("Source and mirror channels must be different.")

    for label, value in (
        ("Source channel ID", source_channel_id),
        ("Mirror channel ID", mirror_channel_id),
    ):
        if value and not value.isdigit():
            errors.append(f"{label} must contain digits only.")

    try:
        threshold_int = int(threshold)
    except ValueError:
        errors.append("LLM rewrite score threshold must be a number from 0 to 100.")
        threshold_int = 25
    else:
        if not 0 <= threshold_int <= 100:
            errors.append("LLM rewrite score threshold must be from 0 to 100.")

    return (
        GuildTranslationSettings(
            guild_id=guild.id,
            source_channel_id=int(source_channel_id) if source_channel_id else None,
            mirror_channel_id=int(mirror_channel_id) if mirror_channel_id else None,
            source_lang=source_lang,
            mirror_lang=mirror_lang,
            providers={
                direction_key(source_lang, mirror_lang): source_to_mirror_provider,
                direction_key(mirror_lang, source_lang): mirror_to_source_provider,
            },
            auto_rewrite_enabled=bool(form.get("auto_rewrite_enabled")),
            auto_rewrite_threshold=threshold_int,
            llm_extra_instructions=extra_instructions,
        ),
        errors,
    )


def load_normalization_rules():
    data = load_normalization_data()
    rules = data.get("rules") or []
    indexed_rules = []
    for index, rule in enumerate(rules):
        if not isinstance(rule, dict):
            continue
        indexed_rule = dict(rule)
        indexed_rule["index"] = index
        indexed_rules.append(indexed_rule)
    return indexed_rules


def load_normalization_data():
    try:
        return json.loads(NORMALIZATION_RULES_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "source_language": "en", "rules": []}
    except (OSError, json.JSONDecodeError):
        return {"version": 1, "source_language": "en", "rules": []}


def save_normalization_data(data):
    NORMALIZATION_RULES_FILE.parent.mkdir(parents=True, exist_ok=True)
    NORMALIZATION_RULES_FILE.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def add_normalization_rule_from_form(form):
    errors = []
    phrase = (form.get("normalization_phrase") or "").strip()
    replacement = (form.get("normalization_replacement") or "").strip()
    description = (form.get("normalization_description") or "").strip()

    if not phrase:
        errors.append("Normalization phrase is required.")
    if not replacement:
        errors.append("Normalization replacement is required.")
    if len(phrase) > 80:
        errors.append("Normalization phrase must be 80 characters or fewer.")
    if len(replacement) > 120:
        errors.append("Normalization replacement must be 120 characters or fewer.")
    if errors:
        return errors

    data = load_normalization_data()
    rules = data.setdefault("rules", [])
    if not isinstance(rules, list):
        return ["Normalization rules file has an invalid rules list."]

    pattern = normalization_pattern_for_phrase(phrase)
    if any(str(rule.get("pattern") or "") == pattern for rule in rules if isinstance(rule, dict)):
        return ["That normalization phrase already exists."]

    rule = {
        "pattern": pattern,
        "replacement": replacement,
        "description": description or f"Normalize dashboard phrase: {phrase}",
    }
    rules.append(rule)
    save_normalization_data(data)
    return []


def edit_normalization_rule_from_form(form):
    index, errors = normalization_rule_index_from_form(form)
    if errors:
        return errors

    rule_errors = []
    pattern = (form.get("normalization_pattern") or "").strip()
    replacement = (form.get("normalization_replacement") or "").strip()
    description = (form.get("normalization_description") or "").strip()

    if not pattern:
        rule_errors.append("Normalization pattern is required.")
    if not replacement:
        rule_errors.append("Normalization replacement is required.")
    if len(pattern) > 240:
        rule_errors.append("Normalization pattern must be 240 characters or fewer.")
    if len(replacement) > 120:
        rule_errors.append("Normalization replacement must be 120 characters or fewer.")
    try:
        re.compile(pattern)
    except re.error:
        rule_errors.append("Normalization pattern must be a valid regular expression.")
    if rule_errors:
        return rule_errors

    data = load_normalization_data()
    rules = data.get("rules") or []
    if not isinstance(rules, list) or index >= len(rules):
        return ["Normalization rule no longer exists."]
    rules[index] = {
        "pattern": pattern,
        "replacement": replacement,
        "description": description,
    }
    save_normalization_data(data)
    return []


def delete_normalization_rule_from_form(form):
    index, errors = normalization_rule_index_from_form(form)
    if errors:
        return errors

    data = load_normalization_data()
    rules = data.get("rules") or []
    if not isinstance(rules, list) or index >= len(rules):
        return ["Normalization rule no longer exists."]
    del rules[index]
    save_normalization_data(data)
    return []


def normalization_rule_index_from_form(form):
    try:
        index = int((form.get("normalization_rule_index") or "").strip())
    except ValueError:
        return 0, ["Normalization rule index is invalid."]
    if index < 0:
        return 0, ["Normalization rule index is invalid."]
    return index, []


def normalization_pattern_for_phrase(phrase: str) -> str:
    escaped_parts = [re.escape(part) for part in phrase.split()]
    pattern = r"\s+".join(escaped_parts)
    if phrase[0].isalnum():
        pattern = rf"\b{pattern}"
    if phrase[-1].isalnum():
        pattern = rf"{pattern}\b"
    return pattern


def dashboard_oauth_configured():
    return bool(
        config.DASHBOARD_DISCORD_CLIENT_ID
        and config.DASHBOARD_DISCORD_CLIENT_SECRET
        and config.DASHBOARD_DISCORD_REDIRECT_URI
    )


def exchange_discord_oauth_code(code):
    response = requests.post(
        DISCORD_OAUTH_TOKEN_URL,
        data={
            "client_id": config.DASHBOARD_DISCORD_CLIENT_ID,
            "client_secret": config.DASHBOARD_DISCORD_CLIENT_SECRET,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": config.DASHBOARD_DISCORD_REDIRECT_URI,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=8,
    )
    response.raise_for_status()
    return response.json()


def discord_api_get(path, access_token):
    response = requests.get(
        f"{DISCORD_API_BASE_URL}{path}",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=8,
    )
    response.raise_for_status()
    return response.json()


def authorized_dashboard_guilds():
    user = session.get("discord_user") or {}
    user_id = int(user.get("id") or 0)
    bot_guilds = {guild.id: guild for guild in client.guilds}

    if not config.DASHBOARD_AUTH_ENABLED or user_id in config.ADMIN_IDS:
        return sorted(bot_guilds.values(), key=lambda guild: guild.name.casefold())

    authorized_ids = set()
    for guild in session.get("discord_guilds") or []:
        try:
            guild_id = int(guild["id"])
            permissions = int(guild.get("permissions") or 0)
        except (KeyError, TypeError, ValueError):
            continue
        if guild.get("owner") or permissions & DISCORD_ADMINISTRATOR_PERMISSION:
            authorized_ids.add(guild_id)

    return sorted(
        (guild for guild_id, guild in bot_guilds.items() if guild_id in authorized_ids),
        key=lambda guild: guild.name.casefold(),
    )


@socketio.on(MIRROR_JOIN_EVENT)
def handle_mirror_join(payload=None):
    data = payload if isinstance(payload, dict) else {}
    try:
        guild_id = int(data.get("guild_id"))
    except (TypeError, ValueError):
        return {"ok": False, "error": "Invalid guild."}
    try:
        allowed_ids = {int(guild.id) for guild in authorized_dashboard_guilds()}
    except Exception:
        logger.warning("Failed to authorize mirror socket room.", exc_info=True)
        return {"ok": False, "error": "Could not authorize mirror room."}
    if guild_id not in allowed_ids:
        return {"ok": False, "error": "Guild is not authorized."}
    join_room(mirror_guild_room(guild_id))
    return {"ok": True, "guild_id": guild_id}


def selected_dashboard_guild_id(guilds, form=None):
    source = form if form is not None else request.args
    raw_guild_id = source.get("guild_id") if source is not None else None
    allowed_ids = {guild.id for guild in guilds}

    try:
        guild_id = int(raw_guild_id) if raw_guild_id else None
    except (TypeError, ValueError):
        guild_id = None

    if guild_id in allowed_ids:
        return guild_id
    if guilds:
        return guilds[0].id
    return None


def guild_by_id(guild_id):
    if guild_id is None:
        return None
    return client.get_guild(int(guild_id))


def text_channels_for_guild(guild):
    if guild is None:
        return []
    return sorted(
        [
            channel
            for channel in getattr(guild, "text_channels", [])
            if getattr(channel, "id", None)
        ],
        key=lambda channel: (getattr(channel, "position", 0), channel.name.casefold()),
    )


def schedule_translation_settings_reload():
    translation_cog = client.get_cog("Translation")
    if translation_cog is None:
        return False

    future = asyncio.run_coroutine_threadsafe(
        translation_cog.reload_settings(),
        client.loop,
    )
    future.add_done_callback(log_translation_reload_result)
    return True


def log_translation_reload_result(future):
    try:
        future.result()
    except Exception:
        logger.warning("Failed to live-reload translation settings.", exc_info=True)
    else:
        logger.info("Live-reloaded translation settings from dashboard.")


def run_bot_coroutine(coro, timeout=30):
    loop = getattr(client, "loop", None)
    if loop is None or not loop.is_running():
        coro.close()
        raise RuntimeError("Bot event loop is not running.")
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    return future.result(timeout=timeout)


def dashboard_avatar_url(user):
    if not isinstance(user, dict):
        return None
    user_id = user.get("id")
    avatar = user.get("avatar")
    if not user_id or not avatar:
        return None
    extension = "gif" if str(avatar).startswith("a_") else "png"
    return (
        f"https://cdn.discordapp.com/avatars/{int(user_id)}/"
        f"{avatar}.{extension}?size=128"
    )


def parse_bool_value(value):
    return str(value).strip().casefold() in {"1", "true", "yes", "on"}


@app.route("/update", methods=["POST"])
def update():
    signature = request.headers.get("X-Hub-Signature-256")
    if not signature or not verify_signature(request.data, signature):
        abort(403)  # Forbidden if no signature is present or if it's invalid

    # Trigger process restart after a delay of 5 seconds by updating commit info
    payload = request.get_json()
    Timer(5.0, _save_commit, args=(payload,)).start()

    return jsonify({"status": "success"}), 200


def _save_commit(payload):
    if not payload or "head_commit" not in payload:
        logger.warning("Webhook payload did not include head_commit.")
        return

    with open(config.HEAD_COMMIT_DUMP, "w") as fp:
        json.dump(payload["head_commit"], fp)
    logger.info("Successfully saved head commit.")


def verify_signature(payload_body, signature):
    if not config.WEBHOOK_SECRET:
        logger.warning("Rejecting webhook because WEBHOOK_SECRET is not configured.")
        return False

    mac = hmac.new(config.WEBHOOK_SECRET.encode(), payload_body, hashlib.sha256)
    expected_signature = "sha256=" + mac.hexdigest()

    return hmac.compare_digest(expected_signature, signature)


def run_flask(debug=True):
    socketio.run(app, use_reloader=False, debug=debug, allow_unsafe_werkzeug=True)
