"""
Lightweight JSON-file history store, used to compute 1h/4h/24h changes.

GitHub Actions runners are stateless between runs (nothing on disk survives
from one run to the next), so the workflow file commits data/history.json
back to the repository after every run -- that's what makes "changes since
1h/4h/24h ago" possible at all. See .github/workflows/market-update.yml.
"""
import json
import logging
import os
import re
from datetime import datetime, timedelta

import config

logger = logging.getLogger(__name__)


def load_history():
    """Return the full history dict: {asset_label: [entry, entry, ...]}."""
    if not os.path.exists(config.HISTORY_FILE):
        return {}
    try:
        with open(config.HISTORY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Could not read history file, starting fresh: %s", exc)
        return {}


def save_history(history):
    os.makedirs(os.path.dirname(config.HISTORY_FILE), exist_ok=True)
    with open(config.HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, indent=2)


def append_entry(history, label, entry):
    """entry: {"timestamp": iso-string, "price": float,
    "open_interest_usd": float, "funding_rate": float, "exchange": str}"""
    history.setdefault(label, [])
    history[label].append(entry)
    # Keep only the most recent N entries so the file doesn't grow forever.
    history[label] = history[label][-config.MAX_HISTORY_ENTRIES_PER_ASSET :]


def _closest_entry(entries, target_time, tolerance):
    """Return the entry whose timestamp is closest to target_time, if it's
    within `tolerance` (a timedelta). Otherwise None -- we never fabricate
    a data point that isn't actually there."""
    best_entry = None
    best_diff = None
    for entry in entries:
        try:
            entry_time = datetime.fromisoformat(entry["timestamp"])
        except (KeyError, ValueError):
            continue
        diff = abs(entry_time - target_time)
        if diff <= tolerance and (best_diff is None or diff < best_diff):
            best_diff = diff
            best_entry = entry
    return best_entry


# (hours_ago, how close a historical point must be to count as "that point")
_WINDOWS = {
    "1h": (1, timedelta(minutes=20)),
    "4h": (4, timedelta(hours=1)),
    "24h": (24, timedelta(hours=3)),
}


def compute_changes(entries, now, current):
    """Compute % change (price, OI) and delta (funding rate) vs ~1h, ~4h,
    ~24h ago.

    Returns {"1h": {...} | None, "4h": {...} | None, "24h": {...} | None}.
    A timeframe is None when there isn't a historical point close enough
    yet (e.g. the bot hasn't been running for 24h yet) -- shown as "N/A"
    in Discord rather than a made-up number.
    """
    changes = {}
    for tf_label, (hours, tolerance) in _WINDOWS.items():
        target_time = now - timedelta(hours=hours)
        past = _closest_entry(entries, target_time, tolerance)
        if past is None:
            changes[tf_label] = None
            continue
        try:
            price_pct = (
                (current["price"] - past["price"]) / past["price"] * 100
                if past["price"]
                else None
            )
            oi_pct = (
                (current["open_interest_usd"] - past["open_interest_usd"])
                / past["open_interest_usd"]
                * 100
                if past["open_interest_usd"]
                else None
            )
            funding_delta = current["funding_rate"] - past["funding_rate"]
        except (KeyError, TypeError, ZeroDivisionError):
            changes[tf_label] = None
            continue
        changes[tf_label] = {
            "price_pct": price_pct,
            "oi_pct": oi_pct,
            "funding_delta": funding_delta,
        }
    return changes


# ---------------------------------------------------------------------------
# Discord message state: which message(s) THIS bot posted
# ---------------------------------------------------------------------------
_MESSAGE_ID_RE = re.compile(r"\d{15,25}")  # Discord ids are numeric "snowflakes"


def valid_message_id(value):
    """True for a plausible Discord id. Anything else (e.g. a tampered state
    file containing "../something") is never used to build a URL."""
    return isinstance(value, str) and _MESSAGE_ID_RE.fullmatch(value) is not None


def load_message_state():
    """Return {"webhook_id": str|None, "current": str|None, "pending_delete": [str]}.

    current        = the OI + Funding message that is live in the channel
    pending_delete = older messages whose deletion failed; retried next run
    A missing/corrupt file gives an empty state (the bot then simply cannot
    know about an older message) instead of crashing the run.
    """
    empty = {"webhook_id": None, "current": None, "pending_delete": []}
    if not os.path.exists(config.MESSAGE_STATE_FILE):
        return empty
    try:
        with open(config.MESSAGE_STATE_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("Could not read message state (%s); the previous message "
                     "cannot be found this run", exc)
        return empty
    if not isinstance(raw, dict):
        return empty
    pending = raw.get("pending_delete")
    pending = [i for i in pending if valid_message_id(i)] if isinstance(pending, list) else []
    webhook_id = raw.get("webhook_id")
    return {
        "webhook_id": webhook_id if isinstance(webhook_id, str) else None,
        "current": raw.get("current") if valid_message_id(raw.get("current")) else None,
        "pending_delete": pending,
    }


def save_message_state(state):
    """Atomic write (temp file + rename) so a crash can't leave half a file."""
    os.makedirs(os.path.dirname(config.MESSAGE_STATE_FILE), exist_ok=True)
    tmp_path = config.MESSAGE_STATE_FILE + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp_path, config.MESSAGE_STATE_FILE)
