"""Per-kind priority, tags and topic ([notification.style])."""
import ast
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from monitor import load_config  # noqa: E402
from notifier import KINDS, Notifier, parse_styles  # noqa: E402

CONFIG = load_config(str(ROOT / "config.toml"), local=False)


@pytest.fixture
def make(monkeypatch):
    monkeypatch.setenv("NTFY_TOPIC", "main-topic")
    monkeypatch.setenv("NTFY_TOKEN", "main-token")
    monkeypatch.setenv("ROUTINE", "main-topic-routine")
    monkeypatch.setenv("ROUTINE_TOKEN", "routine-token")
    monkeypatch.delenv("UNSET", raising=False)

    def build(style, status=200):
        seen = []

        def handler(req):
            seen.append(req)
            return httpx.Response(status)

        cfg = {**CONFIG, "notification": {**CONFIG["notification"], "style": style}}
        return Notifier(cfg, transport=httpx.MockTransport(handler)), seen

    return build


def test_smoke_and_heartbeat_use_different_topics_and_priorities(make):
    n, seen = make({"heartbeat": {"priority": "min", "topic_env": "ROUTINE"}})
    n.send()
    n.send(kind="heartbeat", message="ok", title="t", priority="low", tags="x")
    assert [r.url.path for r in seen] == ["/main-topic", "/main-topic-routine"]
    assert [r.headers["Priority"] for r in seen] == ["urgent", "min"]
    assert seen[1].headers["Tags"] == "x"  # not overridden → built-in


def test_no_style_section_sends_exactly_the_built_in_values(make):
    assert "style" not in CONFIG["notification"]
    n, seen = make({})
    for kind in KINDS:
        n.send(kind=kind, message="m", title="T", priority="high", tags="a,b")
    for r in seen:
        assert (r.url.path, r.headers["Priority"], r.headers["Tags"]) == ("/main-topic", "high", "a,b")
        assert r.headers["Authorization"] == "Bearer main-token"


def test_token_and_tags_apply_to_text_and_clip(make):
    n, seen = make({"clip": {"topic_env": "ROUTINE", "token_env": "ROUTINE_TOKEN",
                             "tags": ["a", "b"]}})
    n.send(kind="clip", message="m", attachment=b"x")
    n.send(kind="clip", message="m")
    assert [r.method for r in seen] == ["PUT", "POST"]
    for r in seen:
        assert r.url.path == "/main-topic-routine"
        assert r.headers["Authorization"] == "Bearer routine-token"
    assert seen[0].url.params["tags"] == seen[1].headers["Tags"] == "a,b"


def test_unset_env_falls_back_to_the_main_topic_with_a_warning(make, caplog):
    n, seen = make({"smoke": {"topic_env": "UNSET"}})
    assert n.send()
    assert seen[0].url.path == "/main-topic" and "UNSET" in caplog.text


def test_failures_never_log_any_topic(make, caplog):
    n, _ = make({"heartbeat": {"topic_env": "ROUTINE"}}, status=500)
    n.send()
    n.send(kind="heartbeat", attachment=b"x", message="m")
    assert "main-topic" not in caplog.text and "routine" not in caplog.text


@pytest.mark.parametrize("style", [
    {"smok": {"priority": "high"}},
    {"smoke": {"priority": "loud"}},
    {"smoke": {"prio": "high"}},
    {"smoke": {"topic": "bad/topic?x"}},
])
def test_typos_fail_at_startup_without_echoing_a_topic(style):
    with pytest.raises(ValueError, match="notification.style") as e:
        parse_styles({"style": style})
    assert "bad/topic" not in str(e.value)


def test_quiet_smoke_priority_is_warned_about(caplog):
    parse_styles({"style": {"smoke": {"priority": "low"}}})
    assert "may not wake you" in caplog.text


def test_every_send_in_the_code_names_a_known_kind():
    """A call without `kind` would be styled and routed as a smoke alert."""
    found = set()
    for name in ("monitor.py", "selftest.py"):
        for node in ast.walk(ast.parse((ROOT / name).read_text())):
            keys = {}
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "send":
                keys = {k.arg: k.value for k in node.keywords}
            elif isinstance(node, ast.Dict):
                keys = {getattr(k, "value", None): v for k, v in zip(node.keys, node.values)}
            if "title" in keys and "message" in keys:
                assert "kind" in keys, f"{name}:{node.lineno} has no kind"
                found |= {c.value for c in ast.walk(keys["kind"])
                          if isinstance(c, ast.Constant) and c.value in KINDS}
    assert found == set(KINDS) - {"smoke"}


def test_styles_in_the_local_file_work_and_are_not_called_typos(tmp_path, caplog):
    (tmp_path / "config.toml").write_text((ROOT / "config.toml").read_text())
    (tmp_path / "config.local.toml").write_text('[notification.style.heartbeat]\npriority = "min"\n')
    cfg = load_config(str(tmp_path / "config.toml"))
    assert parse_styles(cfg["notification"]) == {"heartbeat": {"priority": "min"}}
    assert "typos" not in caplog.text
