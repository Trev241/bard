import logging
import shutil

import yt_dlp

from bot import config


def youtube_logger():
    logger = logging.getLogger("yt-dlp")
    logger.setLevel(logging.DEBUG)

    if not any(getattr(handler, "_bard_ytdlp", False) for handler in logger.handlers):
        handler = logging.StreamHandler()
        handler._bard_ytdlp = True
        logger.addHandler(handler)

    return logger


def js_runtime_options():
    """Enable any JavaScript runtime installed on the host for yt-dlp/EJS."""
    runtimes = {}
    for runtime_name in ("node", "deno", "bun"):
        runtime_path = shutil.which(runtime_name)
        if runtime_path:
            runtimes[runtime_name] = {"path": runtime_path}
    return runtimes


def _with_js_runtimes(options):
    runtimes = js_runtime_options()
    if runtimes:
        options["js_runtimes"] = runtimes
    return options


def ytdlp_options():
    return _with_js_runtimes(
        {
            "format": "bestaudio[acodec=opus]/bestaudio",
            "cookiefile": str(config.COOKIES_FILE),
            "verbose": False,
            "quiet": False,
            "logger": youtube_logger(),
        }
    )


def flat_ytdlp_options():
    return _with_js_runtimes(
        {
            "extract_flat": True,
            "quiet": True,
        }
    )


def create_ytdlp(flat=False):
    options = flat_ytdlp_options() if flat else ytdlp_options()
    return yt_dlp.YoutubeDL(options)
