from __future__ import annotations

import re
from typing import TYPE_CHECKING

from one_dragon.base.geometry.point import Point
from one_dragon.base.geometry.rectangle import Rect
from one_dragon.base.operation.operation_edge import node_from
from one_dragon.base.operation.operation_node import operation_node
from one_dragon.utils import str_utils
from one_dragon.utils.i18_utils import gt
from zzz_od.operation.compendium.tp_by_compendium import TransportByCompendium
from zzz_od.operation.zzz_operation import ZOperation

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from cv2.typing import MatLike
    from one_dragon.base.matcher.ocr.ocr_match_result import OcrMatchResult
    from one_dragon.base.operation.operation_base import OperationResult
    from one_dragon.base.operation.operation_round_result import OperationRoundResult
    from zzz_od.context.zzz_context import ZContext

    from .reader import ScreenReader


COMPENDIUM_TABS: tuple[str, ...] = ('目标', '日常', '训练', '作战', '战术')
COMBAT_CATEGORIES: tuple[str, ...] = ('周期征讨', '零号空洞', '式舆防卫战', '危局强袭战', '临界推演')
WORLD_HOTKEY_RECT = Rect(1340, 102, 1680, 153)


def has_world_hotkey_row(results: Sequence[OcrMatchResult]) -> bool:
    keys = {key for item in results for key in re.findall(r"F[1-4](?!\d)", (item.data or '').upper())}
    return keys == {'F1', 'F2', 'F3', 'F4'}


def world_hotkeys_visible(ctx: ZContext, frame: MatLike) -> bool:
    keys = ctx.ocr_service.get_ocr_result_list(image=frame, rect=WORLD_HOTKEY_RECT)
    return has_world_hotkey_row(keys)


def auction_hub_card(ctx: ZContext, frame: MatLike) -> Point | None:
    items = ctx.ocr_service.get_ocr_result_list(image=frame, rect=Rect(1240, 570, 1888, 845))
    target = gt('拍卖大亨', 'game')
    hits = [item.center for item in items if str_utils.remove_whitespace(item.data or '') == target]
    return hits[0] if len(hits) == 1 else None


def confirmed_auction_hub_card(ctx: ZContext, frame: MatLike) -> Point | None:
    items = ctx.ocr_service.get_ocr_result_list(image=frame, rect=Rect(1455, 205, 1630, 285))
    target = gt('赛季委托', 'game')
    if any(str_utils.remove_whitespace(item.data or '') == target for item in items):
        return auction_hub_card(ctx, frame)
    return None


def run_bagel_entry(ctx: ZContext) -> OperationResult | None:
    """用已安装贝果插件的手册操作，抵达迷宫诡域中枢即停止。"""
    try:
        from bagel.operation.open_compendium import BagelOpenCompendium
    except ModuleNotFoundError as exc:
        if exc.name not in {'bagel', 'bagel.operation', 'bagel.operation.open_compendium'}:
            raise
        return None

    class AuctionCompendium(BagelOpenCompendium):
        def _at_bagel_hub(self) -> bool:
            return confirmed_auction_hub_card(self.ctx, self.last_screenshot) is not None

    return AuctionCompendium(ctx).execute()


def count_compendium_tabs(results: Sequence[OcrMatchResult]) -> int:
    names = {gt(name, 'game') for name in COMPENDIUM_TABS}
    return len({
        text
        for text in (str_utils.remove_whitespace(item.data) for item in results)
        if text in names
    })


def is_combat_category_list(results: Sequence[OcrMatchResult]) -> bool:
    names = [gt(name, 'game') for name in COMBAT_CATEGORIES]
    return any(
        name in str_utils.remove_whitespace(item.data)
        for item in results
        for name in names
    )


def is_combat_page(tabs: Sequence[OcrMatchResult], categories: Sequence[OcrMatchResult]) -> bool:
    return count_compendium_tabs(tabs) >= 2 and is_combat_category_list(categories)


class EnterAuctionEvent(ZOperation):
    """从大世界或途中已打开的页面导航到匹配大厅，保留已有对局。"""

    def __init__(self, ctx: ZContext, reader: ScreenReader, foreground: Callable[[], bool]) -> None:
        super().__init__(ctx, op_name='进入拍卖活动页面', timeout_seconds=150)
        self.reader = reader
        self.foreground = foreground
        self.hub_clicks = 0
        self.scroll_count: int = 0

    def handle_init(self) -> None:
        super().handle_init()
        self.scroll_count = 0
        self.hub_clicks = 0

    def _auction_phase(self) -> str:
        if self.last_screenshot is None:
            return 'UNCERTAIN'
        try:
            state = self.reader.read(self.last_screenshot)
            if (state['phase'] == 'REWARD_NOTICE' and state.get('auction_currency') is True
                    and state.get('lobby_reward') is True and state.get('confirm')):
                return 'LOBBY_REWARD'
            return 'IN_MATCH_PANEL' if state.get('panel') in {'RECORD', 'TABLE', 'ITEM_DETAILS'} else state['phase']
        except ValueError:
            return 'UNCERTAIN'

    def _hub_card(self) -> Point | None:
        return auction_hub_card(self.ctx, self.last_screenshot)

    def _ocr_compendium(self, area_name: str) -> list[OcrMatchResult]:
        area = self.ctx.screen_loader.get_area('快捷手册', area_name)
        if area is None or self.last_screenshot is None:
            return []
        return self.ctx.ocr_service.get_ocr_result_list(image=self.last_screenshot, rect=area.rect)

    def _at_compendium(self) -> bool:
        return count_compendium_tabs(self._ocr_compendium('TAB列表')) >= 2

    def _at_combat_tab(self) -> bool:
        return is_combat_page(self._ocr_compendium('TAB列表'), self._ocr_compendium('分类列表'))

    def _at_world(self) -> bool:
        current = self.check_and_update_current_screen(self.last_screenshot, screen_name_list=['大世界-普通'])
        if current == '大世界-普通':
            return True
        return (self.round_by_find_area(self.last_screenshot, '大世界-普通', '快捷手册').is_success
                or world_hotkeys_visible(self.ctx, self.last_screenshot))

    @operation_node(name='检测当前页面', is_start_node=True, timeout_seconds=15)
    def check_current_page(self) -> OperationRoundResult:
        phase = self._auction_phase()
        if phase == 'REWARD_NOTICE':
            return self.round_wait('检测到通用获得弹窗，等待确认来源', wait=0.6)
        if phase == 'AUCTION_HUB' or (phase == 'UNCERTAIN' and self._confirmed_hub_card() is not None):
            return self.round_success('已在迷宫诡域中枢')
        if phase != 'UNCERTAIN':
            return self.round_success('已在拍卖活动页面')
        if self._at_compendium():
            return self.round_success('已在快捷手册')
        if self._at_world():
            return self.round_success('已在大世界')
        return self.round_wait('等待识别大世界、快捷手册、活动中枢或已有拍卖画面', wait=0.5)

    @node_from(from_name='检测当前页面', status='已在大世界')
    @node_from(from_name='检测当前页面', status='已在快捷手册')
    @operation_node(name='打开快捷手册作战页', timeout_seconds=35)
    def open_combat(self) -> OperationRoundResult:
        if not self.foreground():
            return self.round_wait('等待游戏窗口', wait=0.5)
        phase = self._auction_phase()
        if phase == 'REWARD_NOTICE':
            return self.round_wait('检测到通用获得弹窗，等待确认来源', wait=0.6)
        if phase == 'AUCTION_HUB':
            return self.round_success('已在迷宫诡域中枢')
        if phase != 'UNCERTAIN':
            return self.round_success('已在拍卖活动页面')
        bagel = run_bagel_entry(self.ctx)
        if bagel is not None:
            status = '已在迷宫诡域中枢' if bagel.success else bagel.status or '贝果手册入口未能进入迷宫诡域'
            return self.round_by_op_result(bagel, status=status)
        op = TransportByCompendium(self.ctx, '作战', '周期征讨')
        op.timeout_seconds = 30
        result = op.execute()
        return self.round_by_op_result(result, status='已选择周期征讨' if result.success else None)

    @node_from(from_name='打开快捷手册作战页', status='已选择周期征讨')
    @operation_node(name='前往迷宫诡域活动页', timeout_seconds=35)
    def open_auction_hub(self) -> OperationRoundResult:
        if not self.foreground():
            return self.round_wait('等待游戏窗口', wait=0.5)
        phase = self._auction_phase()
        if phase == 'REWARD_NOTICE':
            return self.round_wait('检测到通用获得弹窗，等待确认来源', wait=0.6)
        if phase == 'AUCTION_HUB' or (phase == 'UNCERTAIN' and self._confirmed_hub_card() is not None):
            return self.round_success('已在迷宫诡域中枢')
        if phase != 'UNCERTAIN':
            return self.round_success('已进入拍卖活动页面')
        if self.node_clicked:
            return self.round_wait('已点击迷宫诡域前往，等待活动页面加载', wait=0.8)
        if not self._at_combat_tab():
            return self.round_wait('等待快捷手册作战页稳定', wait=0.5)

        titles_area = self.ctx.screen_loader.get_area('快捷手册', '副本列表')
        buttons_area = self.ctx.screen_loader.get_area('快捷手册', '前往列表')
        if titles_area is None or buttons_area is None:
            return self.round_fail('缺少快捷手册副本或前往列表区域')

        titles = self.ctx.ocr_service.get_ocr_result_list(image=self.last_screenshot, rect=titles_area.rect)
        target_title = gt('迷宫诡域', 'game')
        target = next(
            (item for item in titles if str_utils.remove_whitespace(item.data).startswith(target_title)),
            None,
        )
        if target is None:
            if self.scroll_count >= 5:
                return self.round_fail('快捷手册周期征讨中未找到迷宫诡域入口')
            self.scroll_count += 1
            start = titles_area.center
            self.ctx.controller.drag_to(start=start, end=start + Point(0, 300))
            return self.round_wait('向上拖动查找迷宫诡域卡片', wait=0.5)

        buttons = self.ctx.ocr_service.get_ocr_result_list(image=self.last_screenshot, rect=buttons_area.rect)
        candidates = [
            item for item in buttons
            if str_utils.remove_whitespace(item.data) == gt('前往', 'game')
            and 0 < item.center.y - target.center.y <= 220
        ]
        if len(candidates) != 1:
            return self.round_fail('无法确认迷宫诡域卡片的前往按钮')
        if not self.ctx.controller.click(candidates[0].center):
            return self.round_retry('点击迷宫诡域前往失败', wait=0.5)
        self.node_clicked = True
        return self.round_wait('已点击迷宫诡域前往，等待活动页面加载', wait=1.0)

    @node_from(from_name='检测当前页面', status='已在迷宫诡域中枢')
    @node_from(from_name='打开快捷手册作战页', status='已在迷宫诡域中枢')
    @node_from(from_name='前往迷宫诡域活动页', status='已在迷宫诡域中枢')
    @operation_node(name='进入拍卖匹配大厅', timeout_seconds=30)
    def open_match_lobby(self) -> OperationRoundResult:
        if not self.foreground():
            return self.round_wait('等待游戏窗口', wait=0.5)
        phase = self._auction_phase()
        if phase == 'REWARD_NOTICE':
            return self.round_wait('检测到通用获得弹窗，等待确认来源', wait=0.6)
        if phase not in {'UNCERTAIN', 'AUCTION_HUB'}:
            return self.round_success('已到达匹配大厅或已有对局')
        point = self._confirmed_hub_card() if phase == 'UNCERTAIN' else self._hub_card()
        if point is not None and self.hub_clicks < 3 and self.foreground():
            self.hub_clicks += 1
            self.ctx.controller.click(point)
            return self.round_wait('已点中枢的拍卖大亨卡片，等待匹配大厅', wait=2.0)
        return self.round_wait('等待拍卖大亨卡片或匹配大厅', wait=0.6)

    def _confirmed_hub_card(self) -> Point | None:
        return confirmed_auction_hub_card(self.ctx, self.last_screenshot)
