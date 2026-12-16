from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QPushButton, QFrame, QScrollArea, QVBoxLayout, QWidget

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
    ProfitNotifyModeEnum,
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
        scroll.setFixedWidth(580)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        container = QWidget(scroll)
        container.setMaximumWidth(562)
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
            content="推荐「预测器智能联动」",
            options_enum=AuctionStrategyEnum,
            margins=self.card_margins,
        )
        layout.addWidget(self.strategy_opt)

        self.pilot_options = QPushButton("分场领拍设置 · 场次、角色、报价和连续局数", self)
        self.pilot_options.clicked.connect(self._show_pilot_options)
        layout.addWidget(self.pilot_options)

        self.arena_opt = ComboBoxSettingCard(
            icon="",
            title="目标场次",
            content="默认新贵场",
            options_enum=AuctionArenaEnum,
            margins=self.card_margins,
        )
        layout.addWidget(self.arena_opt)

        self.agent_opt = ComboBoxSettingCard(
            icon="",
            title="偏好代理人",
            content="选人弹窗自动点选",
            options_enum=PreferredAgentEnum,
            margins=self.card_margins,
        )
        layout.addWidget(self.agent_opt)

        self.risk_opt = ComboBoxSettingCard(
            icon="",
            title="预测器风险偏好",
            content="稳健/均衡/积极档位",
            options_enum=PredictorRiskProfileEnum,
            margins=self.card_margins,
        )
        layout.addWidget(self.risk_opt)

        self.target_matches_opt = ComboBoxSettingCard(
            icon="",
            title="连续游玩局数",
            content="0 为持续运行",
            options_enum=TargetMatchCountEnum,
            margins=self.card_margins,
        )
        layout.addWidget(self.target_matches_opt)

        self.profit_notify_opt = ComboBoxSettingCard(
            icon="",
            title="收益战报推送",
            content="复用一条龙通知渠道推送盈亏",
            options_enum=ProfitNotifyModeEnum,
            margins=self.card_margins,
        )
        layout.addWidget(self.profit_notify_opt)

        self.clue_buy_ai_opt = SwitchSettingCard(
            icon="",
            title="线索购买 AI",
            content="按净收益自动买卡或跳过",
            margins=self.card_margins,
        )
        layout.addWidget(self.clue_buy_ai_opt)

        self.clue_auction_ai_opt = SwitchSettingCard(
            icon="",
            title="线索抢拍 AI",
            content="按安全上限抢拍，领先停手",
            margins=self.card_margins,
        )
        layout.addWidget(self.clue_auction_ai_opt)

        self.early_auction_rush_opt = SwitchSettingCard(
            icon="",
            title="允许自动提前抢拍",
            content="默认关闭，防挂机高额抢拍费",
            margins=self.card_margins,
        )
        layout.addWidget(self.early_auction_rush_opt)

        self.public_bid_cap_opt = SpinBoxSettingCard(
            icon="",
            title="大众场收手阈值",
            content="仅大众场跟拍模式生效",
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
            content="收手线不低于参考下限",
            margins=self.card_margins,
        )
        layout.addWidget(self.ref_floor_boost_opt)

        self.auto_enter_opt = SwitchSettingCard(
            icon="",
            title="自动 F2 进拍卖大厅",
            content="大世界自动导航进入",
            margins=self.card_margins,
        )
        layout.addWidget(self.auto_enter_opt)

        self.bg_virtual_click_opt = SwitchSettingCard(
            icon="",
            title="后台免抢焦点点击",
            content="默认开启，切后台不抢焦点",
            margins=self.card_margins,
        )
        layout.addWidget(self.bg_virtual_click_opt)

        self.predictor_bridge_opt = SwitchSettingCard(
            icon="",
            title="联动本地预测器 (8765)",
            content="同步画面并获取实时决策",
            margins=self.card_margins,
        )
        layout.addWidget(self.predictor_bridge_opt)

        self.asset_guard_opt = SwitchSettingCard(
            icon="",
            title="妮可压分资产安全阀",
            content="超 320万~350万 自动停匹",
            margins=self.card_margins,
        )
        layout.addWidget(self.asset_guard_opt)

        # 单行紧凑文本 + 合理宽度约束，避免 SettingCard 固定 70px 高度下折行被纵向裁切
        for card in (
            self.strategy_opt,
            self.arena_opt,
            self.agent_opt,
            self.risk_opt,
            self.target_matches_opt,
            self.profit_notify_opt,
            self.clue_buy_ai_opt,
            self.clue_auction_ai_opt,
            self.early_auction_rush_opt,
            self.public_bid_cap_opt,
            self.ref_floor_boost_opt,
            self.auto_enter_opt,
            self.bg_virtual_click_opt,
            self.predictor_bridge_opt,
            self.asset_guard_opt,
        ):
            card.setMaximumWidth(550)
            if hasattr(card, "titleLabel"):
                card.titleLabel.setMaximumWidth(310)
            if hasattr(card, "contentLabel"):
                card.contentLabel.setWordWrap(False)
                card.contentLabel.setMaximumWidth(310)
            if hasattr(card, "combo_box"):
                card.combo_box.setMinimumWidth(155)
                card.combo_box.setMaximumWidth(215)

        self._strategy_controls = [layout.itemAt(i).widget() for i in range(layout.count())
                                   if layout.itemAt(i).widget() is not None]
        self.strategy_opt.value_changed.connect(lambda index, value: self._show_mode(value))

    def _show_mode(self, value: str) -> None:
        pilot = value == "venue_pilot"
        for card in self._strategy_controls:
            if card is self.strategy_opt:
                continue
            card.setVisible(pilot if card is self.pilot_options else not pilot)

    def _show_pilot_options(self) -> None:
        from .pilot.profile import instance_dir
        from .pilot.setting_interface import AuctionSettingInterface
        root = self.ctx.get_plugin_data_dir(const.APP_ID)
        path = instance_dir(root, self.ctx.current_instance_idx) / "settings.yml"
        dialog = QDialog(self)
        dialog.setWindowTitle("分场领拍设置")
        dialog.resize(700, 640)
        view = AuctionSettingInterface(self.ctx, dialog, settings_path=path)
        view.on_interface_shown()
        QVBoxLayout(dialog).addWidget(view)
        dialog.exec()

    def init_config(self) -> None:
        config = self.ctx.run_context.get_config(
            app_id=const.APP_ID,
            instance_idx=self.ctx.current_instance_idx,
            group_id=self.group_id,
        )
        self._show_mode(config.strategy)
        self.strategy_opt.init_with_adapter(get_prop_adapter(config, "strategy"))
        self.arena_opt.init_with_adapter(get_prop_adapter(config, "arena"))
        self.agent_opt.init_with_adapter(get_prop_adapter(config, "preferred_agent"))
        self.risk_opt.init_with_adapter(get_prop_adapter(config, "predictor_risk_profile"))
        self.target_matches_opt.init_with_adapter(
            get_prop_adapter(config, "target_matches")
        )
        self.profit_notify_opt.init_with_adapter(
            get_prop_adapter(config, "profit_notify_interval")
        )
        self.clue_buy_ai_opt.init_with_adapter(get_prop_adapter(config, "enable_clue_buy_ai"))
        self.clue_auction_ai_opt.init_with_adapter(
            get_prop_adapter(config, "enable_clue_auction_ai")
        )
        self.early_auction_rush_opt.init_with_adapter(
            get_prop_adapter(config, "enable_early_auction_rush")
        )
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
