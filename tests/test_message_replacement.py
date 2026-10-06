"""Message replacement: exactly ONE OI + Funding message, safe on every failure."""
import json

import pytest
import requests

import config
import discord_notifier as dn
import storage

ID_A, ID_B, ID_C = "100000000000000001", "100000000000000002", "100000000000000003"
EMBEDS = [{"title": "x"}]


class Resp:
    def __init__(self, status=200, body=None, headers=None, text=""):
        self.status_code, self._body, self.headers, self.text = status, body, headers or {}, text

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeDiscord:
    """Scripted requests.post / requests.delete; records every call."""

    def __init__(self, monkeypatch, posts=(), deletes=()):
        self.posts, self.deletes = list(posts), list(deletes)
        self.post_calls, self.delete_calls = [], []
        monkeypatch.setattr(requests, "post", self._post)
        monkeypatch.setattr(requests, "delete", self._delete)

    def _next(self, queue, default):
        item = queue.pop(0) if queue else default
        if isinstance(item, BaseException):
            raise item
        return item

    def _post(self, url, **kw):
        self.post_calls.append((url, kw))
        return self._next(self.posts, Resp(200, {"id": ID_A}))

    def _delete(self, url, **kw):
        self.delete_calls.append(url)
        return self._next(self.deletes, Resp(204))


def ok(msg_id):
    return Resp(200, {"id": msg_id})


def state():
    return storage.load_message_state()


def test_first_run_posts_with_wait_true_saves_id_and_deletes_nothing(monkeypatch):
    d = FakeDiscord(monkeypatch, posts=[ok(ID_A)])
    assert dn.replace_message(EMBEDS) is True
    url, kw = d.post_calls[0]
    assert kw["params"] == {"wait": "true"} and kw["json"] == {"embeds": EMBEDS}
    assert d.delete_calls == []
    assert state() == {"webhook_id": "111111111111111111", "current": ID_A, "pending_delete": []}


def test_next_run_posts_new_then_deletes_only_the_previous_message(monkeypatch):
    d = FakeDiscord(monkeypatch, posts=[ok(ID_A), ok(ID_B)])
    dn.replace_message(EMBEDS)
    dn.replace_message(EMBEDS)
    assert d.delete_calls == [f"{config.DISCORD_WEBHOOK_URL}/messages/{ID_A}"]
    assert state()["current"] == ID_B and state()["pending_delete"] == []


def test_restart_uses_the_saved_state_file(monkeypatch):
    FakeDiscord(monkeypatch, posts=[ok(ID_A)])
    dn.replace_message(EMBEDS)                       # "process 1"
    raw = json.load(open(config.MESSAGE_STATE_FILE))  # what gets committed to the repo
    assert raw["current"] == ID_A
    d = FakeDiscord(monkeypatch, posts=[ok(ID_B)])   # brand-new process, nothing in memory
    dn.replace_message(EMBEDS)
    assert d.delete_calls == [f"{config.DISCORD_WEBHOOK_URL}/messages/{ID_A}"]


@pytest.mark.parametrize("failure", [
    Resp(500, None, text="boom"), Resp(400, {"message": "bad"}), Resp(401), Resp(404),
    Resp(200, {"nope": 1}), Resp(204), requests.exceptions.ReadTimeout("slow"),
    requests.exceptions.ConnectionError("reset"),
])
def test_failed_post_leaves_old_message_and_state_untouched(monkeypatch, failure):
    FakeDiscord(monkeypatch, posts=[ok(ID_A)])
    dn.replace_message(EMBEDS)
    before = open(config.MESSAGE_STATE_FILE).read()
    d = FakeDiscord(monkeypatch, posts=[failure] * 5)
    assert dn.replace_message(EMBEDS) is False
    assert d.delete_calls == []                      # channel keeps the old message
    assert open(config.MESSAGE_STATE_FILE).read() == before


def test_ambiguous_failures_are_not_retried_so_no_duplicate_message(monkeypatch):
    for failure in (requests.exceptions.ReadTimeout("slow"), Resp(502, None)):
        d = FakeDiscord(monkeypatch, posts=[failure, ok(ID_A)])
        assert dn.replace_message(EMBEDS) is False
        assert len(d.post_calls) == 1                # exactly one attempt


def test_rate_limit_and_connect_timeout_are_retried_safely(monkeypatch):
    d = FakeDiscord(monkeypatch, posts=[Resp(429, {"retry_after": 0.5}),
                                        requests.exceptions.ConnectTimeout("no connect"), ok(ID_A)])
    assert dn.replace_message(EMBEDS) is True and len(d.post_calls) == 3
    FakeDiscord(monkeypatch, posts=[Resp(429, {"retry_after": 1})] * 5)
    assert dn.replace_message(EMBEDS) is False       # gave up, still no crash


def test_failed_delete_is_remembered_and_retried_next_run(monkeypatch):
    FakeDiscord(monkeypatch, posts=[ok(ID_A)])
    dn.replace_message(EMBEDS)
    FakeDiscord(monkeypatch, posts=[ok(ID_B)], deletes=[Resp(403)])
    assert dn.replace_message(EMBEDS) is True        # the new message is what matters
    assert state() == {"webhook_id": "111111111111111111", "current": ID_B, "pending_delete": [ID_A]}
    d = FakeDiscord(monkeypatch, posts=[ok(ID_C)], deletes=[Resp(204), Resp(204)])
    dn.replace_message(EMBEDS)
    assert d.delete_calls == [f"{config.DISCORD_WEBHOOK_URL}/messages/{ID_A}",
                              f"{config.DISCORD_WEBHOOK_URL}/messages/{ID_B}"]
    assert state()["current"] == ID_C and state()["pending_delete"] == []


def test_delete_404_counts_as_done_and_5xx_is_retried(monkeypatch):
    FakeDiscord(monkeypatch, posts=[ok(ID_A)])
    dn.replace_message(EMBEDS)
    FakeDiscord(monkeypatch, posts=[ok(ID_B)], deletes=[Resp(404)])
    dn.replace_message(EMBEDS)
    assert state()["pending_delete"] == []           # already gone = success
    d = FakeDiscord(monkeypatch, posts=[ok(ID_C)], deletes=[Resp(503), requests.exceptions.ReadTimeout("x"), Resp(204)])
    dn.replace_message(EMBEDS)
    assert len(d.delete_calls) == 3 and state()["pending_delete"] == []


def test_state_is_written_before_deleting_so_a_crash_cannot_lose_the_old_id(monkeypatch):
    FakeDiscord(monkeypatch, posts=[ok(ID_A)])
    dn.replace_message(EMBEDS)
    FakeDiscord(monkeypatch, posts=[ok(ID_B)], deletes=[KeyboardInterrupt()])  # process killed mid-delete
    with pytest.raises(KeyboardInterrupt):
        dn.replace_message(EMBEDS)
    assert state() == {"webhook_id": "111111111111111111", "current": ID_B, "pending_delete": [ID_A]}


def test_never_deletes_anything_it_did_not_post(monkeypatch):
    d = FakeDiscord(monkeypatch, posts=[ok(ID_A), ok(ID_B), ok(ID_C)])
    for _ in range(3):
        dn.replace_message(EMBEDS)
    deleted_ids = [u.rsplit("/", 1)[1] for u in d.delete_calls]
    assert deleted_ids == [ID_A, ID_B]               # only ids returned by OUR posts, never the newest
    assert all(u.startswith(config.DISCORD_WEBHOOK_URL + "/messages/") for u in d.delete_calls)
    assert "bulk" not in "".join(d.delete_calls)


def test_changed_webhook_does_not_try_to_delete_through_the_new_one(monkeypatch):
    FakeDiscord(monkeypatch, posts=[ok(ID_A)])
    dn.replace_message(EMBEDS)
    monkeypatch.setattr(config, "DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/222222222222222222/tok-tok-tok")
    d = FakeDiscord(monkeypatch, posts=[ok(ID_B)])
    assert dn.replace_message(EMBEDS) is True
    assert d.delete_calls == [] and state()["webhook_id"] == "222222222222222222"


def test_corrupt_or_tampered_state_never_crashes_and_never_builds_odd_urls(monkeypatch):
    open(config.MESSAGE_STATE_FILE, "w").write("{not json")
    d = FakeDiscord(monkeypatch, posts=[ok(ID_A)])
    assert dn.replace_message(EMBEDS) is True and d.delete_calls == []
    json.dump({"webhook_id": "111111111111111111", "current": "../../channels/1",
               "pending_delete": ["../x", 42, ID_B, "12 34"]}, open(config.MESSAGE_STATE_FILE, "w"))
    assert state() == {"webhook_id": "111111111111111111", "current": None, "pending_delete": [ID_B]}
    d = FakeDiscord(monkeypatch, posts=[ok(ID_C)])
    dn.replace_message(EMBEDS)
    assert d.delete_calls == [f"{config.DISCORD_WEBHOOK_URL}/messages/{ID_B}"]
    assert dn.delete_message("../evil") is True and d.delete_calls[-1].endswith(ID_B)  # invalid id: no request


def test_pending_list_is_capped(monkeypatch):
    json.dump({"webhook_id": "111111111111111111", "current": ID_A,
               "pending_delete": [str(200000000000000000 + i) for i in range(50)]},
              open(config.MESSAGE_STATE_FILE, "w"))
    FakeDiscord(monkeypatch, posts=[ok(ID_B)], deletes=[Resp(403)] * 200)
    dn.replace_message(EMBEDS)
    assert len(state()["pending_delete"]) == config.MAX_PENDING_DELETES


def test_unwritable_state_skips_deletion_instead_of_losing_the_only_known_id(monkeypatch):
    FakeDiscord(monkeypatch, posts=[ok(ID_A)])
    dn.replace_message(EMBEDS)
    d = FakeDiscord(monkeypatch, posts=[ok(ID_B)])
    monkeypatch.setattr(storage, "save_message_state", lambda s: (_ for _ in ()).throw(OSError("disk full")))
    assert dn.replace_message(EMBEDS) is True
    assert d.delete_calls == []


def test_webhook_token_never_appears_in_logs(monkeypatch, caplog):
    leaky = requests.exceptions.ConnectionError(
        "Max retries exceeded with url: /api/webhooks/111111111111111111/SECRET-TOKEN-abcdef")
    FakeDiscord(monkeypatch, posts=[leaky])
    with caplog.at_level("DEBUG"):
        dn.replace_message(EMBEDS)
    assert "SECRET-TOKEN-abcdef" not in caplog.text and "***" in caplog.text
