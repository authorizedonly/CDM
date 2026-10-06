"""
Entry point: fetch + validate market data for each configured asset, compute
changes vs history, post ONE Discord message (one embed per asset) that
replaces the previous one, and persist history + message ids so the next run
can compute changes and clean up again.

Run manually with:
    python main.py
(from the repository root -- see README.md for full setup steps)
"""
import logging
import sys
from datetime import datetime, timezone

import config
import discord_notifier
import exchanges
import storage

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("main")


def main():
    now_utc = datetime.now(timezone.utc)
    history = storage.load_history()
    embeds = []
    any_success = False

    for asset in config.ASSETS:
        label = asset["label"]
        try:
            data = exchanges.get_market_data(asset)
        except exchanges.ExchangeError as exc:
            logger.error("%s: could not fetch data from any exchange: %s", label, exc)
            embeds.append(discord_notifier.build_embed(label, None, None, now_utc))
            continue

        any_success = True
        asset_history = history.get(label, [])
        changes = storage.compute_changes(asset_history, now_utc, data)
        embeds.append(discord_notifier.build_embed(label, data, changes, now_utc))

        storage.append_entry(
            history,
            label,
            {
                "timestamp": now_utc.isoformat(),
                "price": data["price"],
                "open_interest_usd": data["open_interest_usd"],
                "funding_rate": data["funding_rate"],
                "exchange": data["exchange"],
            },
        )

    # Save whatever we have, even if some assets failed this run -- valid data
    # is useful for the next run's change calculation whether or not Discord works.
    storage.save_history(history)

    if not any_success:
        # No valid data for ANY asset: leave Discord completely alone. The
        # previous message (with its own "Updated" time) stays in the channel
        # instead of being replaced by an error message. The run goes red.
        logger.error("No valid data for any asset; keeping the previous Discord message.")
        sys.exit(1)

    if not discord_notifier.replace_message(embeds):
        logger.error("New message was not posted; the previous message was left in place.")
        sys.exit(1)

    sys.exit(0)


if __name__ == "__main__":
    main()
