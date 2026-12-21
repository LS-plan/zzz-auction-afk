from __future__ import annotations

from enum import Enum

from one_dragon.base.config.config_item import ConfigItem
from one_dragon.base.operation.application.application_config import ApplicationConfig

from . import const


class AuctionArenaEnum(Enum):
    """拍卖大亨可选场次。"""

    PUBLIC = ConfigItem("大众场（0门票）", "public")
    UPSTART = ConfigItem("新贵场（5万门票·智能推荐）", "upstart")
    TYCOON = ConfigItem("富豪场（10万门票）", "tycoon")


class AuctionStrategyEnum(Enum):
    """全自动挂机/智能游玩策略模式。"""

    PREDICTOR_SMART_PLAY = ConfigItem(
        "预测器智能联动（新贵场·叶瞬光全自动闭环）",
        "predictor_smart_play",
    )
    VENUE_PILOT = ConfigItem("分场限价领拍（独立设置）", "venue_pilot")
    PUBLIC_SNIPE_20W = ConfigItem("大众场跟拍收手（默认20万+公共最低价保底）", "public_snipe_20w")
    PURE_AFK_DIVIDEND = ConfigItem("纯挂机不出价（零操作刷局吃分红）", "pure_afk_dividend")
    SMART_FLOOR_ARBITRAGE = ConfigItem("智能保底捡漏挂机（零线索按ref_min必赚跟拍）", "smart_floor_arbitrage")
    NICOLE_PRESSURE_310W = ConfigItem("富豪场妮可压分310万（等3秒筛低资产）", "nicole_pressure_310w")


class PredictorRiskProfileEnum(Enum):
    """预测器智能联动风险偏好。"""

    CONSERVATIVE = ConfigItem("稳健保本（安全出价上限）", "conservative")
    BALANCED = ConfigItem("均衡收益（推荐）", "balanced")
    AGGRESSIVE = ConfigItem("积极竞拍（公允价值上限）", "aggressive")


class TargetMatchCountEnum(Enum):
    """单次运行目标对局数。"""

    M_3 = ConfigItem("3 局", 3)
    M_5 = ConfigItem("5 局", 5)
    M_10 = ConfigItem("10 局", 10)
    M_20 = ConfigItem("20 局", 20)
    UNLIMITED = ConfigItem("无限挂机（手动停止）", 0)


class ProfitNotifyModeEnum(Enum):
    """收益战报推送频率。"""

    EVERY_5 = ConfigItem("每 5 局汇总 + 结束通知（推荐）", 5)
    EVERY_1 = ConfigItem("每局结算通知", 1)
    EVERY_10 = ConfigItem("每 10 局汇总 + 结束通知", 10)
    FINISH_ONLY = ConfigItem("仅任务完成时汇总通知", 0)
    OFF = ConfigItem("关闭收益通知", -1)


class PreferredAgentEnum(Enum):
    """选人阶段偏好代理人（覆盖全部 12 位正式代理人）。"""

    YESHUNGUANG = ConfigItem("优先选择叶瞬光（新贵场品类揭示推荐）", "yeshunguang")
    KEEP_CURRENT = ConfigItem("保持当前选中角色", "keep")
    NICOLE = ConfigItem("优先选择妮可", "nicole")
    MIYABI = ConfigItem("优先选择星见雅", "miyabi")
    WANZHOU = ConfigItem("优先选择挽昼", "wanzhou")
    REMIEL = ConfigItem("优先选择蕾米埃尔", "remiel")
    VIVIAN = ConfigItem("优先选择薇薇安", "vivian")
    KAFKA = ConfigItem("优先选择卡芙卡", "kafka")
    NANGONGYU = ConfigItem("优先选择南宫羽", "nangongyu")
    PELOYIS = ConfigItem("优先选择佩洛伊斯", "peloyis")
    ELLEN = ConfigItem("优先选择艾莲", "ellen")
    SEVERIAN = ConfigItem("优先选择赛维里安", "severian")
    FIONA = ConfigItem("优先选择菲欧妮", "fiona")


ARENA_ENTRY_FEES = const.ARENA_ENTRY_FEES
ARENA_BID_STEPS = const.ARENA_BID_STEPS
ARENA_MIN_START_BIDS = const.ARENA_MIN_START_BIDS


class AuctionAfkConfig(ApplicationConfig):
    """拍卖大亨挂机助手配置（按账号实例与运行组隔离保存在 config/ 中）。"""

    def __init__(self, instance_idx: int, group_id: str) -> None:
        ApplicationConfig.__init__(
            self,
            app_id=const.APP_ID,
            instance_idx=instance_idx,
            group_id=group_id,
        )

    @property
    def strategy(self) -> str:
        """挂机/智能游玩策略模式。"""
        return str(self.get("strategy", AuctionStrategyEnum.PREDICTOR_SMART_PLAY.value.value))

    @strategy.setter
    def strategy(self, new_value: str) -> None:
        self.update("strategy", new_value)

    @property
    def arena(self) -> str:
        """目标竞拍场次（默认新贵场）。"""
        return str(self.get("arena", AuctionArenaEnum.UPSTART.value.value))

    @arena.setter
    def arena(self, new_value: str) -> None:
        self.update("arena", new_value)

    @property
    def target_matches(self) -> int:
        """本次连续游玩目标局数（0 表示无限运行直到手动停止）。"""
        return int(self.get("target_matches", TargetMatchCountEnum.M_10.value.value))

    @target_matches.setter
    def target_matches(self, new_value: int) -> None:
        self.update("target_matches", int(new_value))

    @property
    def profit_notify_interval(self) -> int:
        """收益战报推送间隔（1/5/10=每N局+结束，0=仅任务完成，-1=关闭）。"""
        return int(self.get("profit_notify_interval", ProfitNotifyModeEnum.EVERY_5.value.value))

    @profit_notify_interval.setter
    def profit_notify_interval(self, new_value: int) -> None:
        self.update("profit_notify_interval", int(new_value))

    @property
    def enable_early_auction_rush(self) -> bool:
        """允许在 R2+ 阶段按预测器建议自动提前抢拍（默认关闭，避免挂机高额抢拍费亏损）。"""
        return bool(self.get("enable_early_auction_rush", False))

    @enable_early_auction_rush.setter
    def enable_early_auction_rush(self, new_value: bool) -> None:
        self.update("enable_early_auction_rush", bool(new_value))

    @property
    def preferred_agent(self) -> str:
        """角色选择界面优先点击的代理人（默认叶瞬光）。"""
        return str(self.get("preferred_agent", PreferredAgentEnum.YESHUNGUANG.value.value))

    @preferred_agent.setter
    def preferred_agent(self, new_value: str) -> None:
        self.update("preferred_agent", new_value)

    @property
    def predictor_risk_profile(self) -> str:
        """预测器智能联动风险偏好（conservative / balanced / aggressive）。"""
        return str(
            self.get("predictor_risk_profile", PredictorRiskProfileEnum.BALANCED.value.value)
        )

    @predictor_risk_profile.setter
    def predictor_risk_profile(self, new_value: str) -> None:
        self.update("predictor_risk_profile", new_value)

    @property
    def enable_clue_buy_ai(self) -> bool:
        """线索购买阶段由预测器 EVSI 决定是否购买高收益线索卡。"""
        return bool(self.get("enable_clue_buy_ai", True))

    @enable_clue_buy_ai.setter
    def enable_clue_buy_ai(self, new_value: bool) -> None:
        self.update("enable_clue_buy_ai", bool(new_value))

    @property
    def enable_clue_auction_ai(self) -> bool:
        """线索拍卖/抢拍阶段由预测器安全上限决定是否竞价抢拍。"""
        return bool(self.get("enable_clue_auction_ai", True))

    @enable_clue_auction_ai.setter
    def enable_clue_auction_ai(self, new_value: bool) -> None:
        self.update("enable_clue_auction_ai", bool(new_value))

    @property
    def max_clue_buy_cost(self) -> int:
        """单张个人线索购买硬预算上限（默认 0，不设硬上限，由预测器自动决策）。"""
        return max(0, int(self.get("max_clue_buy_cost", 0)))

    @max_clue_buy_cost.setter
    def max_clue_buy_cost(self, new_value: int) -> None:
        self.update("max_clue_buy_cost", max(0, int(new_value)))

    @property
    def max_clue_auction_cost(self) -> int:
        """单张线索抢拍硬预算上限（默认 0，不设硬上限，由预测器自动决策）。"""
        return max(0, int(self.get("max_clue_auction_cost", 0)))

    @max_clue_auction_cost.setter
    def max_clue_auction_cost(self, new_value: int) -> None:
        self.update("max_clue_auction_cost", max(0, int(new_value)))

    @property
    def max_match_clue_spend(self) -> int:
        """单局线索总花费可选风控上限（默认 0，不设硬上限，由预测器 EVSI 自动控制）。"""
        return max(0, int(self.get("max_match_clue_spend", 0)))

    @max_match_clue_spend.setter
    def max_match_clue_spend(self, new_value: int) -> None:
        self.update("max_match_clue_spend", max(0, int(new_value)))

    @property
    def max_final_bid_cap(self) -> int:
        """终局拍卖硬封顶保护线（默认 0，不设硬上限，由预测器动态控制）。"""
        return max(0, int(self.get("max_final_bid_cap", 0)))

    @max_final_bid_cap.setter
    def max_final_bid_cap(self, new_value: int) -> None:
        self.update("max_final_bid_cap", max(0, int(new_value)))

    @property
    def enable_asset_guard(self) -> bool:
        """开启资产安全阀（妮可压分模式下余额不在 320万~350万 时自动停止匹配）。"""
        return bool(self.get("enable_asset_guard", True))

    @enable_asset_guard.setter
    def enable_asset_guard(self, new_value: bool) -> None:
        self.update("enable_asset_guard", bool(new_value))

    @property
    def public_bid_cap(self) -> int:
        """大众场基础收手阈值（默认 200,000，可按需配置）。"""
        return max(0, int(self.get("public_bid_cap", 200_000)))

    @public_bid_cap.setter
    def public_bid_cap(self, new_value: int) -> None:
        self.update("public_bid_cap", max(0, int(new_value)))

    @property
    def enable_ref_floor_boost(self) -> bool:
        """开启公共最低价（ref_min）保底联动：实际收手阈值自动取 max(基础/预测阈值, ref_min)。"""
        return bool(self.get("enable_ref_floor_boost", True))

    @enable_ref_floor_boost.setter
    def enable_ref_floor_boost(self, new_value: bool) -> None:
        self.update("enable_ref_floor_boost", bool(new_value))

    @property
    def enable_bg_virtual_click(self) -> bool:
        """非前台且未开一条龙后台模式时，自动尝试窗口消息虚拟点击（默认开启）。"""
        return bool(self.get("enable_bg_virtual_click", True))

    @enable_bg_virtual_click.setter
    def enable_bg_virtual_click(self, new_value: bool) -> None:
        self.update("enable_bg_virtual_click", bool(new_value))

    @property
    def auto_enter_from_world(self) -> bool:
        """未处于拍卖界面时，自动从大世界按 F2 经贝果计划进入拍卖大亨大厅。"""
        return bool(self.get("auto_enter_from_world", True))

    @auto_enter_from_world.setter
    def auto_enter_from_world(self, new_value: bool) -> None:
        self.update("auto_enter_from_world", bool(new_value))

    @property
    def enable_predictor_bridge(self) -> bool:
        """联动本地 zzz-auction-predictor (127.0.0.1:8765) 双向采信校对并获取智能决策。"""
        return bool(self.get("enable_predictor_bridge", True))

    @enable_predictor_bridge.setter
    def enable_predictor_bridge(self, new_value: bool) -> None:
        self.update("enable_predictor_bridge", bool(new_value))

    @property
    def predictor_url(self) -> str:
        """本地预测器服务地址（默认 http://127.0.0.1:8765）。"""
        return str(self.get("predictor_url", "http://127.0.0.1:8765")).rstrip("/")

    @predictor_url.setter
    def predictor_url(self, new_value: str) -> None:
        self.update("predictor_url", str(new_value).strip().rstrip("/"))

    @property
    def enable_auto_start_predictor(self) -> bool:
        """启动插件时若本地预测器未运行，自动静默拉起后端并开启监控与默认悬浮窗。"""
        return bool(self.get("enable_auto_start_predictor", True))

    @enable_auto_start_predictor.setter
    def enable_auto_start_predictor(self, new_value: bool) -> None:
        self.update("enable_auto_start_predictor", bool(new_value))

    @property
    def predictor_dir(self) -> str:
        """可选：指定 zzz-auction-predictor 项目根目录（留空则自动探测）。"""
        return str(self.get("predictor_dir", "")).strip()

    @predictor_dir.setter
    def predictor_dir(self, new_value: str) -> None:
        self.update("predictor_dir", str(new_value).strip())

    @property
    def effective_arena(self) -> str:
        """返回当前策略对应的实际入场场次。"""
        if self.strategy == AuctionStrategyEnum.NICOLE_PRESSURE_310W.value.value:
            return AuctionArenaEnum.TYCOON.value.value
        if self.strategy == AuctionStrategyEnum.PUBLIC_SNIPE_20W.value.value:
            return AuctionArenaEnum.PUBLIC.value.value
        return self.arena

    @property
    def base_bid_cap(self) -> int:
        """当前策略的静态基础收手阈值（不含公共最低价 ref_min 或预测器动态抬升）。"""
        if self.strategy == AuctionStrategyEnum.PURE_AFK_DIVIDEND.value.value:
            return 0
        if self.strategy == AuctionStrategyEnum.NICOLE_PRESSURE_310W.value.value:
            return 3_100_000
        if self.strategy == AuctionStrategyEnum.SMART_FLOOR_ARBITRAGE.value.value:
            return 0
        if self.strategy == AuctionStrategyEnum.PREDICTOR_SMART_PLAY.value.value:
            # 预测器离线时的安全兜底：仅按 ref_min 必赚保底跟拍，绝不盲目追高
            return 0
        return self.public_bid_cap
