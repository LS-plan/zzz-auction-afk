from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QScrollArea, QVBoxLayout, QWidget

from one_dragon_qt.utils.config_utils import get_prop_adapter
from one_dragon_qt.widgets.app_setting.app_setting_flyout import AppSettingFlyout
from one_dragon_qt.widgets.setting_card.combo_box_setting_card import (
    ComboBoxSettingCard,
)
from one_dragon_qt.widgets.setting_card.spin_box_setting_card import (
    SpinBoxSettingCard,
)
from one_dragon_qt.widgets.setting_card.switch_setting_card import SwitchSettingCard

from . import const
from .config import (
    AuctionArenaEnum,
    AuctionStrategyEnum,
    PredictorRiskProfileEnum,
    PreferredAgentEnum,
    TargetMatchCountEnum,
)


class AuctionAfkSettingFlyout(AppSettingFlyout):
    """拍卖大亨挂机助手配置悬浮卡片（点击插件卡片齿轮按钮弹出）。"""

    def _setup_ui(self, layout: QVBoxLayout) -> None:
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setMaximumHeight(540)
        scroll.setMinimumWidth(520)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        container = QWidget(scroll)
        container.setStyleSheet("background: transparent;")
        inner_layout = QVBoxLayout(container)
        inner_layout.setContentsMargins(0, 0, 8, 0)
        inner_layout.setSpacing(6)
        scroll.setWidget(container)
        layout.addWidget(scroll)
        layout = inner_layout

        self.strategy_opt = ComboBoxSettingCard(
            icon="",
            title="游玩/挂机策略",
            content="推荐使用「预测器智能联动」：新贵场·叶瞬光全自动闭环，由本地预测器输出买线索/抢拍/终局出价决策",
            options_enum=AuctionStrategyEnum,
            margins=self.card_margins,
        )
        layout.addWidget(self.strategy_opt)

        self.arena_opt = ComboBoxSettingCard(
            icon="",
            title="目标场次",
            content="智能联动/保底/纯挂机模式可自由选择（默认新贵场）",
            options_enum=AuctionArenaEnum,
            margins=self.card_margins,
        )
        layout.addWidget(self.arena_opt)

        self.agent_opt = ComboBoxSettingCard(
            icon="",
            title="偏好代理人",
            content="选人弹窗出现时自动点选（默认叶瞬光；已同步全部 12 位代理人技能模型）",
            options_enum=PreferredAgentEnum,
            margins=self.card_margins,
        )
        layout.addWidget(self.agent_opt)

        self.risk_opt = ComboBoxSettingCard(
            icon="",
            title="预测器风险偏好",
            content="稳健保本采用安全出价上限，均衡取安全/公允中位，积极采用公允上限",
            options_enum=PredictorRiskProfileEnum,
            margins=self.card_margins,
        )
        layout.addWidget(self.risk_opt)

        self.target_matches_opt = ComboBoxSettingCard(
            icon="",
            title="连续游玩局数",
            content="达到局数后自动结束运行；选 0 则持续运行直到手动停止",
            options_enum=TargetMatchCountEnum,
            margins=self.card_margins,
        )
        layout.addWidget(self.target_matches_opt)

        self.clue_buy_ai_opt = SwitchSettingCard(
            icon="",
            title="开启线索购买 AI（EVSI 决策）",
            content="线索购买阶段根据预测器净收益 EVSI 自动决定买哪张卡或零花费跳过",
            margins=self.card_margins,
        )
        layout.addWidget(self.clue_buy_ai_opt)

        self.clue_auction_ai_opt = SwitchSettingCard(
            icon="",
            title="开启线索抢拍 AI（安全上限跟价）",
            content="线索拍卖/抢拍阶段按预测器安全上限自动抢拍，已领先时停止加价",
            margins=self.card_margins,
        )
        layout.addWidget(self.clue_auction_ai_opt)

        self.max_clue_buy_opt = SpinBoxSettingCard(
            icon="",
            title="单张个人线索预算上限",
            content="默认 10000；超过该价格的个人线索卡不购买",
            step=1_000,
            minimum=0,
            maximum=200_000,
            min_width=160,
            margins=self.card_margins,
        )
        layout.addWidget(self.max_clue_buy_opt)

        self.max_clue_auction_opt = SpinBoxSettingCard(
            icon="",
            title="单张线索抢拍预算上限",
            content="默认 25000；抢拍阶段单张线索的最高跟价硬护栏",
            step=2_000,
            minimum=0,
            maximum=500_000,
            min_width=160,
            margins=self.card_margins,
        )
        layout.addWidget(self.max_clue_auction_opt)

        self.max_final_bid_opt = SpinBoxSettingCard(
            icon="",
            title="终局拍卖硬封顶保护线",
            content="默认 4500000（新贵场推荐）；无论预测值多高都不超过此护栏，防止透支本金",
            step=250_000,
            minimum=0,
            maximum=30_000_000,
            min_width=160,
            margins=self.card_margins,
        )
        layout.addWidget(self.max_final_bid_opt)

        self.public_bid_cap_opt = SpinBoxSettingCard(
            icon="",
            title="大众场基础收手阈值",
            content="仅大众场20万跟拍模式生效，默认 200000",
            step=20_000,
            minimum=0,
            maximum=10_000_000,
            min_width=160,
            margins=self.card_margins,
        )
        layout.addWidget(self.public_bid_cap_opt)

        self.ref_floor_boost_opt = SwitchSettingCard(
            icon="",
            title="开启公共最低价(ref_min)保底抬上限",
            content="公共参考估值下限绝对可靠：开启后收手阈值至少取 ref_min",
            margins=self.card_margins,
        )
        layout.addWidget(self.ref_floor_boost_opt)

        self.auto_enter_opt = SwitchSettingCard(
            icon="",
            title="自动从大世界 F2 进入拍卖大厅",
            content="未在拍卖界面时自动按 F2 -> 作战 -> 周期征讨 -> 迷宫诡域前往 -> 拍卖大亨",
            margins=self.card_margins,
        )
        layout.addWidget(self.auto_enter_opt)

        self.bg_virtual_click_opt = SwitchSettingCard(
            icon="",
            title="后台免抢焦点虚拟鼠标",
            content="推荐保持游戏前台或开启一条龙原生后台模式；切后台时尝试窗口消息投递不抢焦点",
            margins=self.card_margins,
        )
        layout.addWidget(self.bg_virtual_click_opt)

        self.predictor_bridge_opt = SwitchSettingCard(
            icon="",
            title="联动本地预测器 (127.0.0.1:8765)",
            content="双向推送一条龙高可信采信数据与截屏，并实时获取预测器线索与出价决策",
            margins=self.card_margins,
        )
        layout.addWidget(self.predictor_bridge_opt)

        self.asset_guard_opt = SwitchSettingCard(
            icon="",
            title="妮可压分资产安全阀",
            content="开启后，若余额不在 320万~350万 区间则停止匹配防止进富豪池",
            margins=self.card_margins,
        )
        layout.addWidget(self.asset_guard_opt)

    def init_config(self) -> None:
        config = self.ctx.run_context.get_config(
            app_id=const.APP_ID,
            instance_idx=self.ctx.current_instance_idx,
            group_id=self.group_id,
        )
        self.strategy_opt.init_with_adapter(get_prop_adapter(config, "strategy"))
        self.arena_opt.init_with_adapter(get_prop_adapter(config, "arena"))
        self.agent_opt.init_with_adapter(get_prop_adapter(config, "preferred_agent"))
        self.risk_opt.init_with_adapter(get_prop_adapter(config, "predictor_risk_profile"))
        self.target_matches_opt.init_with_adapter(
            get_prop_adapter(config, "target_matches")
        )
        self.clue_buy_ai_opt.init_with_adapter(get_prop_adapter(config, "enable_clue_buy_ai"))
        self.clue_auction_ai_opt.init_with_adapter(
            get_prop_adapter(config, "enable_clue_auction_ai")
        )
        self.max_clue_buy_opt.init_with_adapter(get_prop_adapter(config, "max_clue_buy_cost"))
        self.max_clue_auction_opt.init_with_adapter(
            get_prop_adapter(config, "max_clue_auction_cost")
        )
        self.max_final_bid_opt.init_with_adapter(get_prop_adapter(config, "max_final_bid_cap"))
        self.public_bid_cap_opt.init_with_adapter(
            get_prop_adapter(config, "public_bid_cap")
        )
        self.ref_floor_boost_opt.init_with_adapter(
            get_prop_adapter(config, "enable_ref_floor_boost")
        )
        self.auto_enter_opt.init_with_adapter(
            get_prop_adapter(config, "auto_enter_from_world")
        )
        self.bg_virtual_click_opt.init_with_adapter(
            get_prop_adapter(config, "enable_bg_virtual_click")
        )
        self.predictor_bridge_opt.init_with_adapter(
            get_prop_adapter(config, "enable_predictor_bridge")
        )
        self.asset_guard_opt.init_with_adapter(
            get_prop_adapter(config, "enable_asset_guard")
        )
