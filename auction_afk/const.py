APP_ID = "auction_afk"
APP_NAME = "千王之王"
DEFAULT_GROUP = False
# 终局统一由 finish_all -> push_profit_notify(trigger="finish") 发送唯一一份完整战报，
# 关闭 OneDragon 应用级通用完成推送（NEED_NOTIFY=False），避免任务结束时重复推送。
NEED_NOTIFY = False

ARENA_ENTRY_FEES: dict[str, int] = {
    "public": 0,
    "upstart": 50_000,
    "tycoon": 100_000,
}

# 经实机录像校准：
# - 大众场：步长 20,000，起拍 30,000（与实测最低加价及单测契约一致）
# - 新贵场：步长与起拍价均为 250,000（f_093 / f_099）
# - 富豪场：步长 500,000，初始草稿起拍 600,000（kf_019_246s_board_R4_final_bid.jpg 实机核验，H26）
ARENA_BID_STEPS: dict[str, int] = {
    "public": 20_000,
    "upstart": 250_000,
    "tycoon": 500_000,
}

ARENA_MIN_START_BIDS: dict[str, int] = {
    "public": 30_000,
    "upstart": 250_000,
    "tycoon": 600_000,
}

ARENA_ALIASES: dict[str, str] = {
    "public": "public",
    "dazhong": "public",
    "大众场": "public",
    "upstart": "upstart",
    "xingui": "upstart",
    "新贵场": "upstart",
    "tycoon": "tycoon",
    "fuhao": "tycoon",
    "fuhao_low_gold": "tycoon",
    "富豪场": "tycoon",
}

# 终局定向 ROI（1920x1080 基准坐标，按分辨率等比缩放；对齐 predictor vision.py 720p * 1.5）
ROI_COUNTDOWN_1080: tuple[int, int, int, int] = (910, 20, 1010, 100)
ROI_FINAL_TOP1_BID_1080: tuple[int, int, int, int] = (1440, 243, 1763, 348)
ROI_MY_PENDING_BID_1080: tuple[int, int, int, int] = (1290, 666, 1710, 726)
ROI_FINAL_ACTION_BAR_1080: tuple[int, int, int, int] = (1150, 847, 1823, 1047)
ROI_FINAL_LEADERBOARD_1080: tuple[int, int, int, int] = (1150, 215, 1835, 705)
ROI_FINAL_EXIT_SENTINEL_1080: tuple[int, int, int, int] = (560, 110, 1360, 420)
ROI_FINAL_RIGHT_EXTENDED_1080: tuple[int, int, int, int] = (1080, 145, 1850, 1048)

# 技能徽章定向 ROI（1920x1080 基准坐标，收紧识别范围避免全屏关键词混淆）
ROI_LOBBY_SKILL_BADGE_1080: tuple[int, int, int, int] = (1630, 680, 1910, 945)
ROI_IN_MATCH_P1_SKILL_BADGE_1080: tuple[int, int, int, int] = (40, 130, 360, 340)

# 房间异常 / 双端不一致弹窗按钮限定安全区域（1920x1080 中央弹窗区，严格排除左上返回与局内右侧按钮）
ROOM_ERROR_MODAL_BTN_RECT_1080: tuple[int, int, int, int] = (480, 480, 1440, 880)


def canonical_arena_key(arena_key: str) -> str:
    """将英文/拼音/中文场次键统一归一化为 public / upstart / tycoon。"""
    key = str(arena_key or "upstart").strip().lower()
    return ARENA_ALIASES.get(key, key if key in ARENA_BID_STEPS else "upstart")


def get_arena_bid_step(arena_key: str) -> int:
    """返回场次终局最小加价步长。"""
    return ARENA_BID_STEPS.get(canonical_arena_key(arena_key), 20_000)


def get_arena_min_start_bid(arena_key: str) -> int:
    """返回场次无人出价时的首口起拍草稿价。"""
    return ARENA_MIN_START_BIDS.get(canonical_arena_key(arena_key), 30_000)


def compute_next_legal_bid(current_highest_bid: int, arena_key: str) -> int:
    """统一计算当前最高价对应的下一合法最低出价档位（H26）。"""
    step = get_arena_bid_step(arena_key)
    start_bid = get_arena_min_start_bid(arena_key)
    cur = max(0, int(current_highest_bid or 0))
    return (cur + step) if cur > 0 else start_bid


def is_legal_bid_on_grid(
    bid: int,
    arena_key: str,
    *,
    current_highest_bid: int = 0,
) -> bool:
    """校验目标出价是否严格落在当前场次/当前最高价对应的合法离散出价网格上。"""
    step = get_arena_bid_step(arena_key)
    origin = compute_next_legal_bid(current_highest_bid, arena_key)
    val = int(bid)
    return val >= origin and ((val - origin) % step == 0)


ARENA_CLUE_AUCTION_STEPS: dict[str, int] = {
    "public": 1_000,
    "upstart": 2_000,
    "tycoon": 5_000,
}

ARENA_LARGE_STEPS: dict[str, int] = {"public": 100_000, "upstart": 1_000_000, "tycoon": 2_000_000}
ARENA_DISPLAY_NAMES: dict[str, str] = {"public": "大众场", "upstart": "新贵场", "tycoon": "富豪场"}
EMPTY_AUCTION_SECONDS = 12
