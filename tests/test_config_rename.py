"""JCT_* settings keep working after the rename to DCT_* (DEVOPS-CON-5)."""

import logging

import pytest

from devops_control_tower.config import RENAMED_FROM_JCT, Settings


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    """No DCT_*/JCT_* variables, and an empty working directory for .env."""
    for name in RENAMED_FROM_JCT:
        monkeypatch.delenv(f"DCT_{name}", raising=False)
        monkeypatch.delenv(f"JCT_{name}", raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_old_name_is_honoured_with_a_warning(clean_env, monkeypatch, caplog):
    monkeypatch.setenv("JCT_ACTOR_ID", "old")
    with caplog.at_level(logging.WARNING):
        assert Settings().dct_actor_id == "old"
    assert "JCT_ACTOR_ID is deprecated; set DCT_ACTOR_ID" in caplog.text


def test_old_name_in_dotenv_is_honoured(clean_env, caplog):
    (clean_env / ".env").write_text("JCT_ACTOR_ID=old\n")
    with caplog.at_level(logging.WARNING):
        assert Settings().dct_actor_id == "old"
    assert "JCT_ACTOR_ID" in caplog.text


@pytest.mark.parametrize("old_in", ["env", "dotenv"])
@pytest.mark.parametrize("new_in", ["env", "dotenv"])
def test_new_name_wins_wherever_it_is_set(
    clean_env, monkeypatch, caplog, old_in, new_in
):
    dotenv = ""
    for where, key, value in [
        (old_in, "JCT_ACTOR_ID", "old"),
        (new_in, "DCT_ACTOR_ID", "new"),
    ]:
        if where == "env":
            monkeypatch.setenv(key, value)
        else:
            dotenv += f"{key}={value}\n"
    (clean_env / ".env").write_text(dotenv)
    with caplog.at_level(logging.WARNING):
        assert Settings().dct_actor_id == "new"
    assert "deprecated" not in caplog.text


def test_every_renamed_setting_falls_back(clean_env, monkeypatch):
    values = {name: "x" for name in RENAMED_FROM_JCT}
    values["REVIEW_AUTO_APPROVE"] = "true"
    values["LEASE_GRACE_SECONDS"] = "7"
    for name, value in values.items():
        monkeypatch.setenv(f"JCT_{name}", value)
    settings = Settings()
    for name, value in values.items():
        got = getattr(settings, f"dct_{name.lower()}")
        assert str(got).lower() == value, name


def test_defaults_without_either_name(clean_env, caplog):
    with caplog.at_level(logging.WARNING):
        assert Settings().dct_trace_root == "file:///var/lib/dct/runs"
    assert "deprecated" not in caplog.text
