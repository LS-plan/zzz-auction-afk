APP_ID = "auction_afk"
APP_NAME = "拍卖大亨挂机助手"
DEFAULT_GROUP = False
NEED_NOTIFY = True

ARENA_ENTRY_FEES: dict[str, int] = {
    "public": 0,
    "upstart": 50_000,
    "tycoon": 100_000,
}

# 经实机录像 f_093 / f_099 校准：新贵场终局步长与起拍价均为 250,000
ARENA_BID_STEPS: dict[str, int] = {
    "public": 20_000,
    "upstart": 250_000,
    "tycoon": 500_000,
}

ARENA_MIN_START_BIDS: dict[str, int] = {
    "public": 30_000,
    "upstart": 250_000,
    "tycoon": 2_100_000,
}

ARENA_CLUE_AUCTION_STEPS: dict[str, int] = {
    "public": 1_000,
    "upstart": 2_000,
    "tycoon": 5_000,
}

ARENA_LARGE_STEPS: dict[str, int] = {"public": 100_000, "upstart": 1_000_000, "tycoon": 2_000_000}
ARENA_DISPLAY_NAMES: dict[str, str] = {"public": "大众场", "upstart": "新贵场", "tycoon": "富豪场"}
EMPTY_AUCTION_SECONDS = 12
