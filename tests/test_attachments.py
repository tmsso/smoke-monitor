"""Clip attachments (Batch 2): ntfy PUT upload, text fallback, wiring."""
import io
import sys
import wave
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from monitor import NearMissReporter, clip_attachment, load_config  # noqa: E402
from notifier import Notifier  # noqa: E402
from recorder import RollingBuffer, wav_bytes  # noqa: E402

CONFIG = load_config(str(ROOT / "config.toml"), local=False)
SR = CONFIG["audio"]["sample_rate"]
WIN = int(SR * CONFIG["audio"]["window_seconds"])


def _notifier(handler, monkeypatch):
    monkeypatch.setenv("NTFY_TOPIC", "unit-test-topic")
    monkeypatch.delenv("NTFY_TOKEN", raising=False)
    return Notifier(CONFIG, transport=httpx.MockTransport(handler))


def test_shipped_defaults_are_off():
    n = CONFIG["notification"]
    assert n["attach_on_alert"] is False and n["attach_on_ambiguous"] is False


def test_attachment_is_a_put_with_filename_and_wav_body(monkeypatch):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200)

    wav = wav_bytes(np.zeros(SR, dtype=np.float32), SR)
    n = _notifier(handler, monkeypatch)
    assert n.send(message="Mic — off…", title="t", tags="ear", priority="default",
                  attachment=wav, filename="nearmiss-x.wav")
    assert len(seen) == 1
    req = seen[0]
    assert req.method == "PUT"
    q = parse_qs(urlsplit(str(req.url)).query)
    assert q["filename"] == ["nearmiss-x.wav"]
    assert q["message"] == ["Mic — off…"]   # non-ASCII survives (query, not header)
    assert q["priority"] == ["default"]
    assert req.content == wav
    with wave.open(io.BytesIO(req.content)) as w:
        assert (w.getnchannels(), w.getframerate()) == (1, SR)


@pytest.mark.parametrize("status", [413, 500, 502])
def test_failed_upload_falls_back_to_plain_text(monkeypatch, status):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(status if req.method == "PUT" else 200)

    n = _notifier(handler, monkeypatch)
    assert n.send(message="hello", attachment=b"RIFF....", filename="a.wav")
    assert [r.method for r in seen] == ["PUT", "POST"]
    assert seen[1].content == b"hello"


def test_upload_error_log_does_not_leak_topic(monkeypatch, caplog):
    def handler(req):
        return httpx.Response(500 if req.method == "PUT" else 200)

    _notifier(handler, monkeypatch).send(message="m", attachment=b"x")
    assert "unit-test-topic" not in caplog.text


def test_plain_send_is_unchanged_post(monkeypatch):
    seen = []
    n = _notifier(lambda r: seen.append(r) or httpx.Response(200), monkeypatch)
    assert n.send(message="plain")
    assert [r.method for r in seen] == ["POST"]


def _buffer(windows):
    cfg = {**CONFIG, "notification": {**CONFIG["notification"], "attach_on_alert": True}}
    buf = RollingBuffer(cfg)
    for i in range(windows):
        buf.append(np.full(WIN, 0.01 * i, dtype=np.float32))
    return buf


def test_clip_attachment_covers_requested_windows():
    kw = clip_attachment(_buffer(40), 6, SR, "alarm")
    assert kw["filename"].startswith("alarm-") and kw["filename"].endswith(".wav")
    with wave.open(io.BytesIO(kw["attachment"])) as w:
        assert w.getnframes() == 6 * WIN
    assert clip_attachment(RollingBuffer(CONFIG), 6, SR, "alarm") == {}


class _Spy:
    def __init__(self, buffer):
        self.buffer, self.sent = buffer, []

    def record_nearmiss(self, n):
        pass

    def send(self, **kw):
        self.sent.append(kw)


@pytest.mark.parametrize("attach", [True, False])
def test_near_miss_push_attaches_clip_only_when_enabled(attach):
    cfg = {**CONFIG, "notification": {**CONFIG["notification"], "notify_on_ambiguous": True,
                                      "attach_on_ambiguous": attach}}
    spy = _Spy(_buffer(30))
    NearMissReporter(cfg, spy, spy, clock=lambda: 0.0).report(20)
    assert len(spy.sent) == 1
    assert ("attachment" in spy.sent[0]) is attach
    if attach:
        with wave.open(io.BytesIO(spy.sent[0]["attachment"])) as w:
            assert w.getnframes() == 22 * WIN  # burst + 1 s lead


def test_attach_on_alert_sends_clip_after_the_text_alert(monkeypatch):
    """Real run() wiring: the urgent text alert goes first, then exactly one
    follow-up carrying a WAV, at a lower priority."""
    import threading
    import time
    from types import SimpleNamespace

    import monitor
    from test_hotplug_integration import BASE_CONFIG, FakeStream, _patch

    _patch(monkeypatch)
    cfg = {**BASE_CONFIG, "notification": {**BASE_CONFIG["notification"], "attach_on_alert": True}}
    monkeypatch.setattr(monitor, "load_config", lambda *_a, **_k: cfg)
    sends = []
    monkeypatch.setattr(monitor.Notifier, "send", lambda self, *a, **k: sends.append(k) or True)
    monkeypatch.setattr(monitor.SmokeDetector, "analyze_window",
                        lambda self, x: SimpleNamespace(confirmed=True, ratio=0.9,
                                                        ambiguous=False, episode_windows=0, episode=None, ended=False,
                            candidate=False, possible=False))
    FakeStream.silent = False
    stop = threading.Event()
    t = threading.Thread(target=monitor.run, kwargs={"config_path": "x", "stop_event": stop},
                         daemon=True)
    t.start()
    time.sleep(1.5)
    stop.set()
    t.join(timeout=5)

    assert sends[0] == {}                          # the default urgent smoke alert
    clips = [k for k in sends if "attachment" in k]
    assert len(clips) == 1
    assert clips[0]["priority"] == "high" and clips[0]["attachment"][:4] == b"RIFF"
    assert sends.index(clips[0]) > 0
