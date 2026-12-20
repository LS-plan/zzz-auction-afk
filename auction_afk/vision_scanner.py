"""拍卖大亨挂机助手：1080p 轻量视觉感知工具。

覆盖：
1. 帧差门控（避开顶部倒计时区域）。
2. 12×10 棋盘 HSV 红/金/紫快扫（< 3ms）。
3. 实机 1080p 精准状态视觉判定：
   - 匹配弹窗中 1P 头像右上角绿色对勾（判断是否已点「准备」）
   - 线索购买界面 1P 头像右上角绿色对勾 & 右下「继续」按钮明暗状态
   - 线索拍卖（抢拍）卡位右侧绿色领先对勾（防止自己抬自己价）
   - 黑屏/最小化帧检测
"""

from __future__ import annotations

import cv2
import numpy as np

from .state_parser import BoardQuickStats

# 经实测 1280x720 缩放 1.5x 与 1920x1080 实机截图校准的精确网格与关键 ROI
REF_W = 1920
REF_H = 1080
GRID_XS_1080 = np.linspace(266.25, 1077.75, 13)
GRID_YS_1080 = np.linspace(236.25, 914.25, 11)
ROI_HEADER_REF = (380, 100, 960, 235)
ROI_RIGHT_PANEL = (1080, 145, 1850, 960)

# 线索购买 / 线索拍卖 3 张卡片的 1080p 垂直分区（与 f_011 / f_029 / f_040 实机严格对齐）
ROI_CLUE_SLOT_BANDS_1080: dict[int, tuple[int, int, int, int]] = {
    1: (1140, 225, 1820, 458),
    2: (1140, 458, 1820, 682),
    3: (1140, 682, 1820, 908),
}

# 线索拍卖卡位右侧绿色对勾（已领先标记）检测区（对应 f_040.jpg 右侧绿勾）
ROI_AUCTION_SLOT_CHECK_1080: dict[int, tuple[int, int, int, int]] = {
    1: (1675, 305, 1815, 415),
    2: (1675, 530, 1815, 640),
    3: (1675, 750, 1815, 860),
}

# 实机截图左侧 1P 头像右上角绿色对勾区域（2P/3P/4P实测 x=[183..211], Δy=170 -> 1P y=[161..180]）& 右下「继续」按钮区域
ROI_CLUE_P1_CHECK = (176, 152, 222, 192)
ROI_CLUE_CONTINUE_BTN = (1505, 958, 1808, 1034)

# 左侧 1P~4P 玩家头像区域（1080p，用于检测队友中是否存在卡芙卡）
ROI_LEFT_AVATARS_1080: dict[int, tuple[int, int, int, int]] = {
    1: (80, 155, 215, 285),
    2: (80, 325, 215, 455),
    3: (80, 495, 215, 625),
    4: (80, 665, 215, 795),
}

# 终局右侧排行榜 1st~4th 头像区域（1080p，用于中途启动时兜底识别卡芙卡）
ROI_FINAL_LEADERBOARD_AVATARS_1080: tuple[tuple[int, int, int, int], ...] = (
    (1180, 218, 1345, 330),
    (1180, 342, 1345, 454),
    (1180, 466, 1345, 578),
    (1180, 590, 1345, 702),
)

# 实机匹配成功弹窗中第 1 位玩家（自己）头像右上角绿色对勾区域
ROI_MATCH_P1_CHECK = (605, 570, 650, 616)


def _to_1080_rgb(screen_rgb: np.ndarray) -> np.ndarray | None:
    if screen_rgb is None or screen_rgb.size == 0:
        return None
    h, w = screen_rgb.shape[:2]
    if w == REF_W and h == REF_H:
        return screen_rgb
    return cv2.resize(screen_rgb, (REF_W, REF_H), interpolation=cv2.INTER_AREA)


def is_screen_black(screen_rgb: np.ndarray) -> bool:
    """检测是否黑屏过渡或游戏窗口被最小化（截图全黑）。"""
    if screen_rgb is None or screen_rgb.size == 0:
        return True
    sample = screen_rgb[::16, ::16]
    return float(sample.mean()) < 4.5


def _green_check_ratio(frame_1080: np.ndarray, rect: tuple[int, int, int, int]) -> float:
    """计算指定 1080p 区域内高亮绿色对勾圆圈（✅）像素占比。"""
    x0, y0, x1, y1 = rect
    patch = frame_1080[y0:y1, x0:x1]
    if patch.size == 0:
        return 0.0
    hsv = cv2.cvtColor(patch, cv2.COLOR_RGB2HSV)
    h_ch = hsv[:, :, 0]
    s_ch = hsv[:, :, 1]
    v_ch = hsv[:, :, 2]
    # 绝区零绿勾圆圈：亮草绿/荧光绿（OpenCV H: 50~85, S >= 115, V >= 100；
    # 收紧下界至 50 彻底隔离悬停 [购买]/[竞价] 按钮的黄绿脉冲 H=30~36）
    mask = (h_ch >= 50) & (h_ch <= 85) & (s_ch >= 115) & (v_ch >= 100)
    return float(mask.mean())


def is_player1_ready_clue(screen_rgb: np.ndarray) -> bool:
    """判断线索购买/公共线索/抢拍私密线索界面 1P（我方）左侧头像是否已出现绿色准备对勾。"""
    frame = _to_1080_rgb(screen_rgb)
    if frame is None:
        return False
    return _green_check_ratio(frame, ROI_CLUE_P1_CHECK) >= 0.05


def _kafka_magenta_ratio(frame_1080: np.ndarray, rect: tuple[int, int, int, int]) -> float:
    """检测头像区域内卡芙卡标志性洋红/酒红发色像素占比（实测卡芙卡 ~0.24，其他角色 <0.01）。"""
    x0, y0, x1, y1 = rect
    patch = frame_1080[y0:y1, x0:x1]
    if patch.size == 0:
        return 0.0
    hsv = cv2.cvtColor(patch, cv2.COLOR_RGB2HSV)
    h_ch = hsv[:, :, 0]
    s_ch = hsv[:, :, 1]
    v_ch = hsv[:, :, 2]
    mask = (h_ch >= 150) & (h_ch <= 176) & (s_ch >= 75) & (v_ch >= 70)
    return float(mask.mean())


def detect_kafka_opponent_seat(screen_rgb: np.ndarray) -> int | None:
    """从左侧 2P/3P/4P 头像中识别对手卡芙卡所在席位（返回 2/3/4，不存在返回 None）。"""
    frame = _to_1080_rgb(screen_rgb)
    if frame is None:
        return None
    best_seat: int | None = None
    best_ratio = 0.12
    for seat in (2, 3, 4):
        ratio = _kafka_magenta_ratio(frame, ROI_LEFT_AVATARS_1080[seat])
        if ratio > best_ratio:
            best_ratio = ratio
            best_seat = seat
    return best_seat


def detect_kafka_row_in_final_leaderboard(screen_rgb: np.ndarray) -> int | None:
    """兜底：直接在终局右侧 1st~4th 排行榜头像中检测卡芙卡所在行号（0~3）。"""
    frame = _to_1080_rgb(screen_rgb)
    if frame is None:
        return None
    best_idx: int | None = None
    best_ratio = 0.10
    for idx, rect in enumerate(ROI_FINAL_LEADERBOARD_AVATARS_1080):
        ratio = _kafka_magenta_ratio(frame, rect)
        if ratio > best_ratio:
            best_ratio = ratio
            best_idx = idx
    return best_idx


def is_player1_ready_match(screen_rgb: np.ndarray) -> bool:
    """判断匹配成功弹窗中第 1 位头像右上角是否已出现绿色准备对勾。"""
    frame = _to_1080_rgb(screen_rgb)
    if frame is None:
        return False
    return _green_check_ratio(frame, ROI_MATCH_P1_CHECK) >= 0.06


def is_auction_slot_leading(screen_rgb: np.ndarray, slot: int) -> bool:
    """判断线索拍卖/购买卡片右侧是否已出现大号绿色对勾（代表已买/当前竞价领先）。"""
    rect = ROI_AUCTION_SLOT_CHECK_1080.get(int(slot))
    if rect is None:
        return False
    frame = _to_1080_rgb(screen_rgb)
    if frame is None:
        return False
    return _green_check_ratio(frame, rect) >= 0.06


def is_continue_btn_enabled(screen_rgb: np.ndarray) -> bool:
    """判断线索购买/公共线索右下角「继续」按钮是否处于高亮可点击态（黑底白字，白字占 ~4%~6% 像素）。"""
    frame = _to_1080_rgb(screen_rgb)
    if frame is None:
        return False
    x0, y0, x1, y1 = ROI_CLUE_CONTINUE_BTN
    patch = frame[y0:y1, x0:x1]
    if patch.size == 0:
        return False
    gray = cv2.cvtColor(patch, cv2.COLOR_RGB2GRAY)
    # 实机验证：可点态黑底白字 p92=120~146（旧阈值 145 必然误判灰态！），而 p98=214~216、亮像素(>165)占 4.5%~6.0%
    p98 = float(np.percentile(gray, 98))
    bright_ratio = float((gray >= 165).mean())
    return p98 >= 175.0 and bright_ratio >= 0.018


class FrameDiffGate:
    """64×36 主体帧差门控器：避开顶部倒计时跳动，画面静止时跳过重复 OCR。"""

    def __init__(self, threshold: float = 1.15) -> None:
        self.threshold = threshold
        self._last_thumb: np.ndarray | None = None

    def reset(self) -> None:
        self._last_thumb = None

    def has_changed(self, screen_rgb: np.ndarray) -> bool:
        if screen_rgb is None or screen_rgb.size == 0:
            return True
        h, w = screen_rgb.shape[:2]
        roi = screen_rgb[int(0.11 * h) : int(0.92 * h), int(0.12 * w) : int(0.96 * w)]
        gray = cv2.cvtColor(roi, cv2.COLOR_RGB2GRAY) if roi.ndim == 3 else roi
        thumb = cv2.resize(gray, (64, 36), interpolation=cv2.INTER_AREA).astype(np.float32)
        if self._last_thumb is None:
            self._last_thumb = thumb
            return True
        diff = float(np.abs(thumb - self._last_thumb).mean())
        if diff < self.threshold:
            return False
        self._last_thumb = thumb
        return True


def quick_scan_board_hsv(screen_rgb: np.ndarray) -> BoardQuickStats:
    """在 3ms 内轻量扫描 12×10 棋盘各格色相，统计明面大红/大金/紫色格数。"""
    frame = _to_1080_rgb(screen_rgb)
    if frame is None:
        return BoardQuickStats()
    hsv = cv2.cvtColor(frame, cv2.COLOR_RGB2HSV)

    red_c = 0
    gold_c = 0
    purple_c = 0
    rev_c = 0
    for r in range(10):
        y1 = int(GRID_YS_1080[r] + 12)
        y2 = int(GRID_YS_1080[r + 1] - 12)
        for c in range(12):
            x1 = int(GRID_XS_1080[c] + 12)
            x2 = int(GRID_XS_1080[c + 1] - 12)
            patch = hsv[y1:y2, x1:x2]
            if patch.size == 0:
                continue
            med_s = float(np.median(patch[:, :, 1]))
            med_v = float(np.median(patch[:, :, 2]))
            if med_v < 52 and med_s < 85:
                continue
            rev_c += 1
            if med_s < 46:
                continue
            med_h = float(np.median(patch[:, :, 0]))
            if med_h <= 11 or med_h >= 168:
                red_c += 1
            elif 15 <= med_h <= 34:
                gold_c += 1
            elif 125 <= med_h <= 167:
                purple_c += 1
    return BoardQuickStats(
        red_cells=red_c,
        gold_cells=gold_c,
        purple_cells=purple_c,
        revealed_cells=rev_c,
    )
