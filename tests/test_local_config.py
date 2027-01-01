"""config.local.toml overrides: merge rules, logging, and off switch."""
import logging
import sys
import tomllib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from monitor import load_config  # noqa: E402


@pytest.fixture
def cfg(tmp_path):
    (tmp_path / "config.toml").write_text(
        '[recording]\nenabled = false\nmax_files = 50\n[audio]\ndevice_priority = ["a", "b"]\n')
    return tmp_path


def _load(d, **kw):
    return load_config(str(d / "config.toml"), **kw)


def test_absent_local_file_changes_nothing(cfg):
    assert _load(cfg)["recording"] == {"enabled": False, "max_files": 50}


def test_override_merges_per_key_and_replaces_lists(cfg):
    (cfg / "config.local.toml").write_text(
        '[recording]\nenabled = true\n[audio]\ndevice_priority = ["c"]\n')
    c = _load(cfg)
    assert c["recording"] == {"enabled": True, "max_files": 50}
    assert c["audio"]["device_priority"] == ["c"]
    assert _load(cfg, local=False)["recording"]["enabled"] is False


def test_log_names_keys_but_never_values_and_flags_typos(cfg, caplog):
    (cfg / "config.local.toml").write_text('[recording]\nenabeld = "secret-value"\n')
    with caplog.at_level(logging.INFO):
        _load(cfg)
    assert "recording.enabeld" in caplog.text and "typos" in caplog.text
    assert "secret-value" not in caplog.text


def test_broken_local_file_fails_loudly(cfg):
    (cfg / "config.local.toml").write_text("[recording\n")
    with pytest.raises(tomllib.TOMLDecodeError):
        _load(cfg)
