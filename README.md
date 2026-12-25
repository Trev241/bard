# Bard

A simple music bot built with [discord.py](https://github.com/Rapptz/discord.py) that uses YouTube to stream songs.

Bard was created for personal use in mind so it will not work across multiple guilds.

## How do I run it?

Before you begin, make sure you have Python v3.8 or above installed.

1. Download the repository as a zip or clone it.
2. Make sure you are in the project's root directory. This means that you should see the `bot` folder in your file explorer and not the `bot` folder's contents.
3. Launch the terminal (command prompt on Windows) in the directory that you are currently in. If you are on Windows, you can do this by entering `cmd` into the address bar in your File Explorer. Once the terminal is up, enter this command: `pip install -r requirements.txt`
4. [Download](https://ffmpeg.org/download.html) and install ffmpeg. You must also edit your environment variables by adding ffmpeg to your PATH. For Windows, you will usually find your ffmpeg installation in `C:\ffmpeg\bin`

   Recent `yt-dlp` versions also use a JavaScript runtime (such as Node.js, Deno, or Bun) for YouTube extraction. Bard automatically enables whichever of `node`, `deno`, or `bun` is available on your PATH.
5. If you do not already have a Discord bot application ready, then [create one](https://discord.com/developers/applications).
6. Save the token generated for your bot. This token is basically like your password to run your application.
7. In the same directory, create a new file called `.env` and paste this text `TOKEN=<your token here>` into the file. Replace `<your token here>` with your bots's token. Your token must not contain "<" and ">".
8. In the terminal that we launched before in step 3, start the bot by typing this command: `python -m bot.main`. You only need to type the last command again if you need to restart the bot in the future.

### Optional steps

1. In the same terminal from before, enter this command: `cd bot/dashboard && npm install && cd ../..` This will install the dependencies needed for the bot's web dashboard.
2. Run the bot by typing: `python -m bot.main`.

You can also launch the bot by typing this command instead: `python bot/watcher.py`. This script uses watchdog to monitor JSON files dumped by the bot whenever it receives a webhook request from GitHub. Its useful in cases where a reboot is needed whenenver the repository is updated. You can change the target file being monitored to whatever you like.

## Features

### Music

Bard can play songs on demand and manages all queued songs using an internal queue. If this queue is exhausted, a randomly selected song is played automatically until another one is queued to override it. All music played on Bard is streamed from YouTube through [yt-dlp](https://github.com/yt-dlp/yt-dlp).

### Web Dashboard

Bard hosts a web dashboard that is accessible on your machine's IP address on port 5000. If you are on the same machine that the bot is hosted on, you can access it at http://127.0.0.1:5000.

Translation mirror settings can be edited at `/dashboard/translation`. The page writes guild-specific non-secret settings and global runtime tuning to `bot/resources/translation/settings.json`, and live-reloads the running translation cog after saving guild mirror settings. The `/dashboard/mirror` page provides a Discord-style text-only mirror chat for language practice; each message has on-demand feedback, sentence suggestion, and translation actions, Discord media and links in the transcript open back in Discord, and new mirrored messages are pushed live over Socket.IO without refreshing the page.

Dashboard routes are protected with Discord OAuth by default. Configure these values in `.env`:

```env
DASHBOARD_AUTH_ENABLED=true
DASHBOARD_SECRET_KEY=<random session secret>
DASHBOARD_DISCORD_CLIENT_ID=<Discord application client ID>
DASHBOARD_DISCORD_CLIENT_SECRET=<Discord application client secret>
DASHBOARD_DISCORD_REDIRECT_URI=http://127.0.0.1:5000/dashboard/auth/callback
```

The OAuth redirect URI must also be added to the Discord application. Logged-in users can administer dashboard translation settings for guilds where they have Discord Administrator permission; users listed in `BARD_ADMIN_IDS` can access every guild Bard is in.

### Translation Mirrors

Bard can mirror text between paired channels in different languages. Translation is disabled by default and uses DeepSeek V4.1 Flash through OpenCode Go (`https://opencode.ai/zen/go/v1`) with the configured `OPENCODE_KEY`. The LLM layer is generic and OpenAI-compatible, so the provider can be swapped with environment settings.

Example `.env` configuration:

```env
TRANSLATION_ENABLED=true
TRANSLATION_MAX_CONCURRENCY=1
TRANSLATION_CACHE_SIZE=1000
TRANSLATION_MIRROR_REGISTRY_SIZE=2000
TRANSLATION_PERSISTENT_CACHE_ENABLED=true
TRANSLATION_CACHE_FILE=bot/resources/translation/cache.sqlite3
TRANSLATION_USE_WEBHOOKS=true
TRANSLATION_NORMALIZE_SLANG=true
TRANSLATION_SKIP_LOW_VALUE_MESSAGES=true
LLM_PROVIDER=opencode-go
OPENCODE_KEY=<your OpenCode Go API key>
OPENCODE_BASE_URL=https://opencode.ai/zen/go/v1
OPENCODE_MODEL=deepseek-v4.1-flash
LLM_REASONING_EFFORT=none
TRANSLATION_LLM_TIMEOUT_SECONDS=15
TRANSLATION_LLM_COOLDOWN_SECONDS=60
TRANSLATION_LLM_MODEL=deepseek-v4.1-flash
TRANSLATION_ANALYTICS_ENABLED=true
TRANSLATION_ANALYTICS_FILE=bot/resources/translation/analytics.sqlite3
TRANSLATION_GEMINI_BATCH_ENABLED=true
TRANSLATION_GEMINI_BATCH_WINDOW_MS=2000
TRANSLATION_GEMINI_BATCH_MAX_SIZE=10
WRITING_FEEDBACK_ENABLED=true
WRITING_FEEDBACK_PROVIDER=opencode
WRITING_FEEDBACK_LANGUAGES=fr
WRITING_FEEDBACK_TARGET_LEVEL=Fluent
WRITING_FEEDBACK_SCORE_THRESHOLD=75
WRITING_FEEDBACK_RECOMMEND_THRESHOLD=45
WRITING_FEEDBACK_LLM_PROVIDER=opencode
WRITING_FEEDBACK_LLM_MODEL=deepseek-v4.1-flash
WRITING_FEEDBACK_LLM_TIMEOUT_SECONDS=15
WRITING_FEEDBACK_LLM_RATE_LIMIT_COOLDOWN_SECONDS=300
```

Bard loads translation channel pairs, per-direction engines, and dashboard-editable global tuning from `bot/resources/translation/settings.json`, which is managed through the dashboard translation settings page. `.env` values for LLM batch window and batch size are used as startup defaults when the global section is absent from that settings file. If a guild is missing source channel, mirror channel, language codes, or either direction's translation provider in the guild settings file, translation mirroring is unavailable for that guild instead of falling back to `.env`.

The LLM implementation is generic and uses any OpenAI-compatible chat-completions endpoint. OpenCode Go is the default (`LLM_PROVIDER=opencode-go`, base URL `https://opencode.ai/zen/go/v1`, model `deepseek-v4.1-flash`, key from `OPENCODE_KEY`); `LLM_PROVIDER=opencode` is treated as an alias for OpenCode Go. `LLM_REASONING_EFFORT=none` disables DeepSeek thinking/reasoning tokens by default; change it to `low`, `high`, or `max` to enable reasoning. To swap providers without changing code, set `LLM_PROVIDER`, `LLM_BASE_URL`, `LLM_API_KEY`, and `LLM_MODEL` in `.env`; `TRANSLATION_LLM_MODEL` and `WRITING_FEEDBACK_LLM_MODEL` can override the model per feature. `WRITING_FEEDBACK_PROVIDER=grammalecte` and `WRITING_FEEDBACK_LLM_PROVIDER=gemini` remain available as legacy options.

Privacy is enforced deterministically before any text is sent to a translation API. `bot/core/privacy.py` loads rules from `bot/resources/translation/privacy_rules.json` and redacts URLs, emails, Discord mentions/IDs, IP addresses, street addresses, phone numbers, payment-card-like numbers, handles, configured terms, known Discord names, and capitalized name-like tokens. Matches are replaced with `[[PII_n]]` placeholders, preserved through translation, then restored in the mirrored output. No LLM is used for redaction. Add custom regex rules or literal terms to `privacy_rules.json` when more organization-specific patterns are needed.

The translation analysis engine records persistent aggregate metrics in `TRANSLATION_ANALYTICS_FILE` (default `bot/resources/translation/analytics.sqlite3`): translated message counts, word frequencies (from redacted text), detected topics, emoji usage, redaction category counts, cache hits, actual API requests, batch sizes, token usage (input/output/reasoning/cached), actual/list cost, allowance, latency, and per-model/per-direction cost breakdowns. Actual API requests are stored as request rows in `api_requests` and linked to the messages they translated, so API call counts stay exact integers even when one request is batched. Metrics are collected after each mirrored message and are visible at `/dashboard/analysis` with charts and tables, an optional per-guild filter, and a JSON feed at `/dashboard/analysis/data`. Set `TRANSLATION_ANALYTICS_ENABLED=false` to stop collecting new metrics while keeping existing persisted data viewable.

`TRANSLATION_CACHE_SIZE` controls the maximum number of cached translations. When `TRANSLATION_PERSISTENT_CACHE_ENABLED=true`, Bard stores those entries in `TRANSLATION_CACHE_FILE` so repeated phrases survive restarts. Cache entries are scoped by guild, language direction, normalized text, and selected translation route. Short simple chat phrases are normalized for cache lookup, so variants like `Hi!`, `hi`, and `hi :)` can reuse the same cached translation while longer or punctuation-sensitive text keeps a stricter cache key.

`TRANSLATION_MIRROR_REGISTRY_SIZE` controls how many recent mirrored message pairs Bard keeps in memory for reply mapping and loop prevention. Older pairs are pruned automatically to prevent long-running memory growth.

When `TRANSLATION_USE_WEBHOOKS=true`, Bard sends mirrored translations through a channel webhook named `Bard Translation Mirror` using the original author's display name and avatar. This makes mirror channels look closer to the source channel. Bard needs `Manage Webhooks` in each mirror channel for this; if webhook sending fails, Bard falls back to a normal bot message.

When `TRANSLATION_NORMALIZE_SLANG=true`, Bard normalizes common casual English before sending text to the translation provider. This helps models handle phrases like `ur using an llm`, `don't bs me`, and `vas` more consistently. Set it to `false` if you want raw translation input. Slang rules live in `bot/resources/translation/normalization.en.json`; add new ordered `pattern` and `replacement` entries there when Bard needs to understand more chat shorthand.

Messages that contain file attachments, stickers, rich embeds, polls, components, or Discord system events are ignored by the translation flow entirely, so they are not mirrored or sent to a translation provider. Discord's auto-generated link-preview embeds are ignored for this check so link messages can still mirror. When `TRANSLATION_SKIP_LOW_VALUE_MESSAGES=true`, Bard also mirrors messages that are only links, custom emoji, emoji, mentions, punctuation, or similar non-language content without sending them to a translation provider. For LLM directions, Bard can micro-batch heavy conversations when `TRANSLATION_GEMINI_BATCH_ENABLED=true` (the setting name is kept for compatibility): it waits `TRANSLATION_GEMINI_BATCH_WINDOW_MS`, sends up to `TRANSLATION_GEMINI_BATCH_MAX_SIZE` messages in one request, then mirrors each translation as its own Discord message. If the provider returns 429 for all configured translation models, Bard pauses translation attempts for the configured cooldown or the API `Retry-After` value and posts a short notice in the mirror channel.

When writing feedback is enabled, Bard coaches fluent, natural sentence production toward the configured goal (`Fluent` by default; a CEFR level such as `B2` can still be set as a personal goal). With `WRITING_FEEDBACK_PROVIDER=opencode`, Bard returns a readability/fluency score, estimated level, strengths, criteria subscores, targeted issues with improvement moves, a suggested sentence, short improvement notes, and a next practice step. Feedback is on demand by default: right-click or long-press a mirror-channel message and choose `Apps > Writing Feedback`, or react with `📝` to request feedback in the channel. Automatic feedback replies run after the translated message is mirrored when enabled, so feedback latency does not delay the translation send path. In `/dashboard/mirror`, feedback is never run automatically when a message is sent; each message has an on-demand feedback icon.

For a dedicated wording suggestion, choose `Apps > Sentence Suggestion` or react with `✨`. Bard asks the configured LLM provider for a more fluent model sentence plus short English notes explaining the improvements. Suggestion requests post the original message, suggested wording, and notes inline. Automatic feedback/suggestion behavior, threshold, goal, and extra LLM instructions are configured per guild from the dashboard translation settings page or `WRITING_FEEDBACK_TARGET_LEVEL`.

The `Writing Feedback` and `Sentence Suggestion` context menus are Discord app commands. Bard syncs them to each connected server on startup, so restart Bard after enabling translation feedback. If the commands do not appear under `Apps`, make sure the bot was invited with the `applications.commands` scope and that you have permission to use application commands in the channel.

With `WRITING_FEEDBACK_LLM_PROVIDER=opencode`, both grammar feedback and natural rewrite suggestions use the same OpenCode Go provider (or whichever OpenAI-compatible provider is configured through `LLM_*`). Model settings accept a comma-separated priority list; Bard tries the next model if one returns a rate limit, timeout, or temporary service error. If every configured model is unavailable or rate-limited, Bard falls back to rule-based suggestions when available. After all configured models return 429, Bard pauses LLM requests for `WRITING_FEEDBACK_LLM_RATE_LIMIT_COOLDOWN_SECONDS`.

LLM rewrites include a small conversation context window: the Discord message being replied to, when present, and the immediately previous human message in the mirror channel. Bard excludes bot messages, mirrored translation messages, and feedback replies from this context. Dashboard mirror message actions are strictly on-demand API calls: feedback, sentence suggestion, and translation each run only when the matching icon is clicked.

Install the Python packages with `pip install -r requirements.txt`. No local translation language models need to be installed when using the default OpenCode/OpenAI-compatible provider.

## List of available commands

The bot's prefix is `?`. Some commands have aliases which have not been mentioned for the sake of brevity. Only some of the commands have been included. For a full list, do `?help` when the bot is up and running.

1.  `play <query>`
2.  `skip [count]`
3.  `loop` to loop a single track or `loop queue` to loop the queue.
4.  `remove <index>`
5.  `queue`
6.  `now`
7.  `pause`
8.  `resume`
9.  `disconnect`
10. `join`

## Known issues

1. Bard cannot play age restricted videos. A temporary workaround is to simply queue a reposted version of the video that has not yet been flagged.
2. It does not support use across multiple guilds at once.
3. YouTube is notorious for refusing playback if it suspects you of botting or violating ToS. This will not allow you to play any music. The current workaround is to frequently update yt-dlp. Look into nightly builds if you are desperate.
