"""
Configuration for the crypto market data bot.

To track another asset later (ETH, SOL, ...), just add another dict to
ASSETS below. Nothing else in the codebase needs to change.
"""
import os

# --- Assets to track ---
# Each exchange uses a slightly different symbol / instrument-id format,
# so all three are listed per asset.
ASSETS = [
    {
        "label": "BTC",
        "bybit_symbol": "BTCUSDT",
        "okx_inst_id": "BTC-USDT-SWAP",
        "binance_symbol": "BTCUSDT",
    },
    # Example for later — just uncomment and edit:
    # {
    #     "label": "ETH",
    #     "bybit_symbol": "ETHUSDT",
    #     "okx_inst_id": "ETH-USDT-SWAP",
    #     "binance_symbol": "ETHUSDT",
    # },
]

# --- Discord ---
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")

# --- Timezone used for the timestamp shown in the Discord message ---
DISPLAY_TIMEZONE = "Asia/Jakarta"

# --- History storage (used to compute 1h/4h/24h changes) ---
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
HISTORY_FILE = os.path.join(_THIS_DIR, "data", "history.json")
MAX_HISTORY_ENTRIES_PER_ASSET = 60  # ~60 hourly snapshots kept per asset

# --- Discord message tracking (keeps exactly ONE OI + Funding message) ---
# ids of the messages THIS bot posted; committed to the repo like history.json
MESSAGE_STATE_FILE = os.path.join(_THIS_DIR, "data", "message_state.json")
MAX_PENDING_DELETES = 20  # old messages whose deletion failed and will be retried

# --- Networking ---
REQUEST_TIMEOUT_SECONDS = 10
MAX_RETRIES_PER_EXCHANGE = 3
RETRY_BACKOFF_SECONDS = 2  # multiplied by attempt number (2s, 4s, 6s, ...)
