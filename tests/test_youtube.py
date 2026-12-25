from bot.core import youtube


def test_js_runtime_options_enables_detected_runtime(monkeypatch):
    def fake_which(name):
        if name == "node":
            return r"C:\Program Files\nodejs\node.exe"
        return None

    monkeypatch.setattr(youtube.shutil, "which", fake_which)

    assert youtube.js_runtime_options() == {
        "node": {"path": r"C:\Program Files\nodejs\node.exe"}
    }
    assert youtube.ytdlp_options()["js_runtimes"] == {
        "node": {"path": r"C:\Program Files\nodejs\node.exe"}
    }
    assert youtube.flat_ytdlp_options()["js_runtimes"] == {
        "node": {"path": r"C:\Program Files\nodejs\node.exe"}
    }


def test_js_runtime_options_omits_missing_runtimes(monkeypatch):
    monkeypatch.setattr(youtube.shutil, "which", lambda name: None)

    options = youtube.ytdlp_options()

    assert "js_runtimes" not in options
