import pytest

import config


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Every test gets its own state/history files and never really sleeps."""
    monkeypatch.setattr(config, "MESSAGE_STATE_FILE", str(tmp_path / "message_state.json"))
    monkeypatch.setattr(config, "HISTORY_FILE", str(tmp_path / "history.json"))
    monkeypatch.setattr(config, "DISCORD_WEBHOOK_URL",
                        "https://discord.com/api/webhooks/111111111111111111/SECRET-TOKEN-abcdef")
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
