"""Whole run (main.main) against a fake local Discord server, using real `requests`."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse

import pytest

import config
import exchanges
import main
import storage

REAL_GET_MARKET_DATA = exchanges.get_market_data   # before any test patches it
GOOD = {"exchange": "Bybit", "price": 63250.5, "open_interest_usd": 8.5e9, "funding_rate": 0.00018}


class FakeChannel:
    """Minimal fake of Discord's webhook API + the channel's message list."""

    def __init__(self):
        self.messages = {}              # id -> "bot" | "human"
        self.next_id = 300000000000000001
        self.post_failures, self.delete_failures = [], []   # queued HTTP statuses
        self.log = []
        channel = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, body=None):
                data = json.dumps(body).encode() if body is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                channel.log.append(("POST", self.path))
                if channel.post_failures:
                    return self._send(channel.post_failures.pop(0), {"message": "fail"})
                mid = str(channel.next_id)
                channel.next_id += 1
                channel.messages[mid] = "bot"
                self._send(200, {"id": mid, "channel_id": "1"})

            def do_DELETE(self):
                channel.log.append(("DELETE", self.path))
                mid = urlparse(self.path).path.rsplit("/", 1)[1]
                if channel.delete_failures:
                    return self._send(channel.delete_failures.pop(0), {"message": "fail"})
                if channel.messages.get(mid) == "bot":     # a webhook can only delete its own messages
                    del channel.messages[mid]
                    return self._send(204)
                self._send(404, {"message": "Unknown Message"})

        self.server = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/api/webhooks/111111111111111111/tok-123456789"

    def bot_messages(self):
        return [m for m, who in self.messages.items() if who == "bot"]


@pytest.fixture
def channel(monkeypatch):
    ch = FakeChannel()
    monkeypatch.setattr(config, "DISCORD_WEBHOOK_URL", ch.url)
    yield ch
    ch.server.shutdown()


def run_once(monkeypatch, data=GOOD):
    def fake_get(asset):
        if data is None:
            raise exchanges.ExchangeError("all exchanges down")
        return dict(data)
    monkeypatch.setattr(exchanges, "get_market_data", fake_get)
    with pytest.raises(SystemExit) as exit_info:
        main.main()
    return exit_info.value.code


def test_channel_always_holds_exactly_one_oi_funding_message_across_many_runs(channel, monkeypatch):
    channel.messages["900000000000000001"] = "human"          # someone else's message in the channel
    seen = []
    for _ in range(5):
        assert run_once(monkeypatch) == 0
        seen.append(len(channel.bot_messages()))
    assert seen == [1, 1, 1, 1, 1]
    assert "900000000000000001" in channel.messages             # never touched
    assert all(path.startswith("/api/webhooks/111111111111111111/") for _, path in channel.log)
    assert channel.bot_messages() == [storage.load_message_state()["current"]]


def test_discord_error_or_api_outage_never_empties_the_channel(channel, monkeypatch):
    assert run_once(monkeypatch) == 0
    first = channel.bot_messages()
    assert len(first) == 1

    assert run_once(monkeypatch, data=None) == 1                # every exchange down
    assert channel.bot_messages() == first                      # old message still there
    assert [m for m, _ in channel.log].count("POST") == 1       # and Discord wasn't even contacted again

    channel.post_failures = [500]                               # Discord itself fails
    assert run_once(monkeypatch) == 1
    assert channel.bot_messages() == first

    channel.post_failures = [403]                               # webhook rejected
    assert run_once(monkeypatch) == 1
    assert channel.bot_messages() == first

    assert run_once(monkeypatch) == 0                           # recovery: replaced normally
    assert len(channel.bot_messages()) == 1 and channel.bot_messages() != first


def test_delete_failure_leaves_two_messages_temporarily_then_self_heals(channel, monkeypatch):
    run_once(monkeypatch)
    channel.delete_failures = [500, 500, 500, 500]              # delete keeps failing this run
    assert run_once(monkeypatch) == 0
    assert len(channel.bot_messages()) == 2                     # old one could not be removed yet...
    assert len(storage.load_message_state()["pending_delete"]) == 1
    assert run_once(monkeypatch) == 0                           # ...next run cleans it up
    assert len(channel.bot_messages()) == 1
    assert storage.load_message_state()["pending_delete"] == []


def test_invalid_data_never_replaces_the_message(channel, monkeypatch):
    run_once(monkeypatch)
    first = channel.bot_messages()
    monkeypatch.setattr(exchanges, "get_market_data", REAL_GET_MARKET_DATA)   # use the real validation path
    for bad in (dict(GOOD, price=float("nan")), dict(GOOD, open_interest_usd=0), dict(GOOD, funding_rate=5.0)):
        monkeypatch.setattr(exchanges, "FALLBACK_CHAIN", [lambda asset, b=bad: dict(b)])
        with pytest.raises(SystemExit) as e:
            main.main()
        assert e.value.code == 1
        assert channel.bot_messages() == first


def test_history_is_still_saved_when_discord_fails(channel, monkeypatch):
    channel.post_failures = [500]
    assert run_once(monkeypatch) == 1
    assert len(storage.load_history()["BTC"]) == 1             # valid data kept for the next run's changes


# ---------------- validation ----------------
@pytest.mark.parametrize("bad", [
    dict(GOOD, price=float("nan")), dict(GOOD, price=float("inf")), dict(GOOD, price=0),
    dict(GOOD, price=-5), dict(GOOD, open_interest_usd=0), dict(GOOD, funding_rate=float("nan")),
    dict(GOOD, funding_rate=0.5), dict(GOOD, price="63000"), dict(GOOD, price=None), dict(GOOD, price=True),
])
def test_validate_market_data_rejects_bad_values(bad):
    with pytest.raises(exchanges.ExchangeError):
        exchanges.validate_market_data(bad)


def test_validate_market_data_accepts_normal_and_negative_funding():
    exchanges.validate_market_data(GOOD)
    exchanges.validate_market_data(dict(GOOD, funding_rate=-0.0004))


def test_invalid_data_from_one_exchange_falls_back_to_the_next(monkeypatch):
    bad = lambda asset: dict(GOOD, exchange="Bybit", price=float("nan"))
    good = lambda asset: dict(GOOD, exchange="OKX")
    monkeypatch.setattr(exchanges, "FALLBACK_CHAIN", [bad, good])
    assert exchanges.get_market_data({"label": "BTC"})["exchange"] == "OKX"
    monkeypatch.setattr(exchanges, "FALLBACK_CHAIN", [bad])
    with pytest.raises(exchanges.ExchangeError):
        exchanges.get_market_data({"label": "BTC"})
