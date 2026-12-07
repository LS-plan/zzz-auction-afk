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
        scroll.setFixedWidth(560)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        container = QWidget(scroll)
        container.setMaximumWidth(544)
        container.setStyleSheet("background: transparent;")
        inner_layout = QVBoxLayout(container)
        inner_layout.setContentsMargins(0, 0, 12, 0)
        inner_layout.setSpacing(6)
        scroll.setWidget(container)
        layout.addWidget(scroll)
        layout = inner_layout

        self.strategy_opt = ComboBoxSettingCard(
            icon="",
            title="游玩/挂机策略",
            content="推荐「预测器智能联动」全自动闭环",
            options_enum=AuctionStrategyEnum,
            margins=self.card_margins,
        )
        layout.addWidget(self.strategy_opt)

        self.arena_opt = ComboBoxSettingCard(
            icon="",
            title="目标场次",
            content="智能联动/保底/挂机可选（默认新贵场）",
            options_enum=AuctionArenaEnum,
            margins=self.card_margins,
        )
        layout.addWidget(self.arena_opt)

        self.agent_opt = ComboBoxSettingCard(
            icon="",
            title="偏好代理人",
            content="选人弹窗自动点选（默认叶瞬光）",
            options_enum=PreferredAgentEnum,
            margins=self.card_margins,
        )
        layout.addWidget(self.agent_opt)

        self.risk_opt = ComboBoxSettingCard(
            icon="",
            title="预测器风险偏好",
            content="稳健用安全线，均衡取中位，积极用建议价",
            options_enum=PredictorRiskProfileEnum,
            margins=self.card_margins,
        )
        layout.addWidget(self.risk_opt)

        self.target_matches_opt = ComboBoxSettingCard(
            icon="",
            title="连续游玩局数",
            content="达局数自动停止，0 为持续运行",
            options_enum=TargetMatchCountEnum,
            margins=self.card_margins,
        )
        layout.addWidget(self.target_matches_opt)

        self.clue_buy_ai_opt = SwitchSettingCard(
            icon="",
            title="线索购买 AI",
            content="按预测器净收益自动买卡或跳过",
            margins=self.card_margins,
        )
        layout.addWidget(self.clue_buy_ai_opt)

        self.clue_auction_ai_opt = SwitchSettingCard(
            icon="",
            title="线索抢拍 AI",
            content="按安全上限抢拍，领先后停止加价",
            margins=self.card_margins,
        )
        layout.addWidget(self.clue_auction_ai_opt)

        self.max_clue_buy_opt = SpinBoxSettingCard(
            icon="",
            title="个人线索预算上限",
            content="默认 10000，超价不买",
            step=1_000,
            minimum=0,
            maximum=200_000,
            min_width=130,
            margins=self.card_margins,
        )
        layout.addWidget(self.max_clue_buy_opt)

        self.max_clue_auction_opt = SpinBoxSettingCard(
            icon="",
            title="线索抢拍预算上限",
            content="默认 25000，单张抢拍封顶",
            step=2_000,
            minimum=0,
            maximum=500_000,
            min_width=130,
            margins=self.card_margins,
        )
        layout.addWidget(self.max_clue_auction_opt)

        self.max_final_bid_opt = SpinBoxSettingCard(
            icon="",
            title="终局拍卖硬封顶",
            content="默认 4500000，防止透支本金",
            step=250_000,
            minimum=0,
            maximum=30_000_000,
            min_width=130,
            margins=self.card_margins,
        )
        layout.addWidget(self.max_final_bid_opt)

        self.public_bid_cap_opt = SpinBoxSettingCard(
            icon="",
            title="大众场收手阈值",
            content="仅大众场20万跟拍模式生效",
            step=20_000,
            minimum=0,
            maximum=10_000_000,
            min_width=130,
            margins=self.card_margins,
        )
        layout.addWidget(self.public_bid_cap_opt)

        self.ref_floor_boost_opt = SwitchSettingCard(
            icon="",
            title="公共最低价保底",
            content="开启后收手阈值至少取参考估值下限",
            margins=self.card_margins,
        )
        layout.addWidget(self.ref_floor_boost_opt)

        self.auto_enter_opt = SwitchSettingCard(
            icon="",
            title="自动 F2 进拍卖大厅",
            content="大世界自动导航进入拍卖大亨",
            margins=self.card_margins,
        )
        layout.addWidget(self.auto_enter_opt)

        self.bg_virtual_click_opt = SwitchSettingCard(
            icon="",
            title="后台免抢焦点点击",
            content="切后台时尝试消息投递不抢焦点",
            margins=self.card_margins,
        )
        layout.addWidget(self.bg_virtual_click_opt)

        self.predictor_bridge_opt = SwitchSettingCard(
            icon="",
            title="联动本地预测器 (8765)",
            content="双向同步画面并获取线索与出价决策",
            margins=self.card_margins,
        )
        layout.addWidget(self.predictor_bridge_opt)

        self.asset_guard_opt = SwitchSettingCard(
            icon="",
            title="妮可压分资产安全阀",
            content="余额超出 320万~350万 时停止匹配",
            margins=self.card_margins,
        )
        layout.addWidget(self.asset_guard_opt)

        # 约束所有 SettingCard 文本宽度与右侧控件宽度，确保 100% 落在 560px 可视区内不被裁切
        for card in (
            self.strategy_opt,
            self.arena_opt,
            self.agent_opt,
            self.risk_opt,
            self.target_matches_opt,
            self.clue_buy_ai_opt,
            self.clue_auction_ai_opt,
            self.max_clue_buy_opt,
            self.max_clue_auction_opt,
            self.max_final_bid_opt,
            self.public_bid_cap_opt,
            self.ref_floor_boost_opt,
            self.auto_enter_opt,
            self.bg_virtual_click_opt,
            self.predictor_bridge_opt,
            self.asset_guard_opt,
        ):
            card.setMaximumWidth(532)
            if hasattr(card, "titleLabel"):
                card.titleLabel.setMaximumWidth(280)
            if hasattr(card, "contentLabel"):
                card.contentLabel.setWordWrap(True)
                card.contentLabel.setMaximumWidth(280)
            if hasattr(card, "combo_box"):
                card.combo_box.setMinimumWidth(145)
                card.combo_box.setMaximumWidth(195)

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
