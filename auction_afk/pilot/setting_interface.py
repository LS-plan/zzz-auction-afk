from functools import partial

import yaml
from qfluentwidgets import FluentIcon, InfoBar, SettingCardGroup
from one_dragon.base.config.config_item import ConfigItem
from one_dragon_qt.widgets.column import Column
from one_dragon_qt.widgets.setting_card.combo_box_setting_card import ComboBoxSettingCard
from one_dragon_qt.widgets.setting_card.spin_box_setting_card import SpinBoxSettingCard
from one_dragon_qt.widgets.setting_card.switch_setting_card import SwitchSettingCard
from one_dragon_qt.widgets.vertical_scroll_interface import VerticalScrollInterface

from .reader import SKILLS, VENUES
from .settings import DECISION_MODES, DEFAULTS, ENTRY_FEES, FINAL_BID_STRATEGIES, LIMITS, VALUATION_SOURCES, read_settings, save_setting


SKILL_TEXT = {
    '妮可': '第1、2回合各随机选一个品类，显示全部该类藏品的品质与品类。第4回合显示当时品质已知藏品的轮廓。',
    '雅': '第1、2、3回合开始时，依次显示全部C、B、A级藏品的轮廓与品质。',
    '艾莲': '依回合揭示收藏纪念类藏品。第1回合获知总数，第2回合显示轮廓，第3回合显示品质与品类，第4回合随机显示其中三分之一的完整信息。',
    '薇薇安': '第2、3回合自己的个人选购结束后，各随机获得一名对手的一条线索结果。来源限个人选购或线索拍卖。',
    '叶瞬光': '第1至3回合各随机选取一个互不重复的品类，告知品类名称，并显示该类全部藏品的轮廓与品质。',
    '赛维里安': '每次成功拍得一条珍贵线索，额外随机显示两件藏品的完整信息。',
    '佩洛伊斯': '第1至4回合累计可以额外免费选购三条个人线索，剩余次数可留到后续回合。',
    '蕾米埃尔': '第4回合开始时显示全箱藏品的品质。',
    '挽昼': '个人线索选购阶段只出现四星及以上的候选。',
    '卡芙卡': '第1回合开始时获知全箱Z级藏品件数。',
    '菲欧妮': '第1回合可以多付费买一条个人线索。第2至4回合自己成功发起抢拍时，在基础私密线索之外再获得两条随机线索。',
    '南宫羽': '第1回合开始时显示珠宝饰品、收藏纪念两类全部藏品的轮廓。',
}


class AuctionSettingInterface(VerticalScrollInterface):
    def __init__(self, ctx, parent=None, *, settings_path):
        self.path = settings_path
        super().__init__(None, 'auction_pilot_setting', '拍卖大亨领拍设置', FluentIcon.SETTING, parent)

    def get_content_widget(self):
        column = Column()
        options = DEFAULTS | LIMITS
        try:
            options.update(read_settings(self.path))
        except (OSError, ValueError, yaml.YAMLError):
            pass
        basic = SettingCardGroup('对局')
        column.add_widget(basic)

        def toggle(group, key, title, description):
            card = SwitchSettingCard(icon=FluentIcon.SETTING, title=title, content=description)
            card.setValue(options[key] is True, emit_signal=False)
            card.value_changed.connect(partial(self._save, key))
            group.addSettingCard(card)

        def combo(key, title, description, choices):
            card = ComboBoxSettingCard(icon=FluentIcon.SETTING, title=title, content=description,
                                       options_list=[ConfigItem(*choice) for choice in choices])
            card.setValue(options[key], emit_signal=False)
            card.value_changed.connect(lambda _index, selected: self._save(key, selected))
            basic.addSettingCard(card)

        def number(group, key, title, description, maximum):
            card = SpinBoxSettingCard(icon=FluentIcon.SETTING, title=title, content=description,
                                      minimum=0, maximum=maximum)
            value = options[key] if type(options[key]) is int else 0
            card.setValue(value, emit_signal=False)
            card.value_changed.connect(partial(self._save, key))
            group.addSettingCard(card)

        toggle(basic, 'automatic', '自动操作', '默认只观察。打开后使用下方策略，重新启动本插件生效。')
        toggle(basic, 'auto_convert_loot', '自动折算获拍藏品',
               '默认开启。带出栏未选择藏品时，自动折算为竞拍硬币。需要手动带出藏品时请关闭。')
        combo('decision_mode', '操作策略', '分红模式跳过付费线索、抢拍与终拍，不保证获得分红。',
              [(label, key) for key, label in DECISION_MODES.items()])
        combo('venue', '匹配场次', '按本金选场时，新贵场至少 300 万、富豪场至少 1,000 万，另核查入场费、风险预留和近期成交价。',
              [(venue, venue) for venue in VENUES] + [('bankroll', '按本金自动选场')])
        combo('character', '使用角色', '默认使用大厅当前角色。指定角色后才打开角色选择。',
              [('使用当前角色', 'auto'), *((name, name, f'{skill}　{SKILL_TEXT[name]}') for name, skill in SKILLS.items())])
        combo('valuation_source', '终拍估值来源', '用于计算终拍预算，仍受钱包、费用和分场上限约束。',
              [(label, key) for key, label in VALUATION_SOURCES.items()])
        combo('final_bid_strategy', '终拍加价策略', '确认场次与步长后只提交固定金额，不点浮动最低价。',
              [(label, key) for key, label in FINAL_BID_STRATEGIES.items()])
        number(basic, 'matches', '自动对局数', '默认一局，填 0 持续运行，可随时用一条龙停止。', 999999)
        guard = SettingCardGroup('限价与复核')
        column.add_widget(guard)
        for venue in VENUES:
            card = SpinBoxSettingCard(icon=FluentIcon.SETTING, title=f'{venue}终拍硬上限',
                                      content='与已设通用上限取较低值，0 表示不出价。', minimum=-1, maximum=2000000000)
            card.spin_box.setSpecialValueText('按钱包和估值')
            value = (options.get('max_final_bids') or {}).get(venue, options['max_final_bid'])
            card.setValue(-1 if value is None else value, emit_signal=False)
            card.value_changed.connect(partial(self._save_mapped, 'max_final_bids', venue))
            guard.addSettingCard(card)
            clue = SpinBoxSettingCard(icon=FluentIcon.SETTING, title=f'{venue}单条线索上限',
                                      content='可沿用通用设置；填 0 只使用免费线索。', minimum=-1, maximum=2000000000)
            clue.spin_box.setSpecialValueText('沿用通用线索上限')
            limit = (options.get('max_clue_bids') or {}).get(venue)
            clue.setValue(-1 if limit is None else limit, emit_signal=False)
            clue.value_changed.connect(partial(self._save_mapped, 'max_clue_bids', venue))
            guard.addSettingCard(clue)
        number(guard, 'max_clue_bid', '通用单条线索上限', '未单设场次时生效。0 表示仅使用免费线索。', 2000000000)
        number(guard, 'risk_reserve', '每局风险预留',
               '默认 50,000。大众场 HUD 动态限价按预测区间留出浮动余量。', 2000000000)
        number(guard, 'min_profit', '目标净收益', '从可出价预算中预留的收益金额。', 2000000000)
        number(guard, 'max_total_loss', '累计净亏损止损', '完成本局后检查，达到限制即停止。0 表示关闭。', 2000000000)
        toggle(guard, 'allow_early', '允许付费提前抢拍', '第2、3回合按私密信息优势评估；菲欧妮第4回合也会评估额外线索价值。')
        toggle(guard, 'early_covered_trial', '一次限额试抢', '同时开启抢拍后，界面估值下限覆盖起拍、费用和预留时试抢一次；确认付款前关闭此开关。')
        number(guard, 'max_early_fee', '单局抢拍费上限', '每局最多确认一次。', 10_000_000)
        number(guard, 'public_opening_reserve', '大众场抢拍报价预留', '本机终拍开盘曾显示80,000，取同场已见较高报价预留。填0关闭大众场抢拍。', 100_000_000)
        for venue, fee in ENTRY_FEES.items():
            if fee == 0:
                continue
            reserve = SpinBoxSettingCard(icon=FluentIcon.SETTING, title=f'{venue}抢拍报价预留',
                                        content='按本场已核实的开盘报价填写。0 表示关闭本场主动抢拍。', minimum=0, maximum=100_000_000)
            reserve.setValue((options.get('opening_bids') or {}).get(fee, 0), emit_signal=False)
            reserve.value_changed.connect(partial(self._save_mapped, 'opening_bids', fee))
            guard.addSettingCard(reserve)
        toggle(guard, 'venue_predictor', '分场训练与预测', '三场分别学习。观察中或已通过验证的分场估值都可能进一步收紧报价。')
        toggle(guard, 'independent_hud', '独立预测器悬浮窗', '综合估值开启此项时，缺少同一局的有效预测将暂停终拍出价和备价。')
        toggle(guard, 'predictor_review', '旧版新贵场实时服务', '关闭「分场训练与预测」后生效。使用已激活的本机 Secrtect HTTP 服务。')
        return column

    def _save_mapped(self, key, index, value):
        try:
            values = dict(read_settings(self.path).get(key) or {})
            if key == 'opening_bids' and value == 0:
                values.pop(index, None)
            else:
                values[index] = None if value < 0 else value
            save_setting(self.path, key, values)
        except (OSError, ValueError, yaml.YAMLError):
            InfoBar.error('保存失败', '请检查当前实例的插件数据目录。', parent=self)

    def _save(self, key, value):
        try:
            save_setting(self.path, key, value)
        except (OSError, ValueError, yaml.YAMLError):
            InfoBar.error('保存失败', '请检查当前实例的插件数据目录。', parent=self)
