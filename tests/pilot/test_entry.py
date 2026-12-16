import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from one_dragon.base.geometry.point import Point
from auction_afk.pilot.app import AuctionAdvisorApp
from auction_afk.pilot.entry import EnterAuctionEvent, has_world_hotkey_row


def box(label, x, y):
    return SimpleNamespace(data=label, center=Point(x, y))


class EntryTests(unittest.TestCase):
    def setUp(self):
        self.op = object.__new__(EnterAuctionEvent)
        self.op.ctx = Mock()
        self.op.reader = Mock()
        self.op.reader.read.return_value = {'phase': 'UNCERTAIN'}
        self.op.foreground = lambda: True
        self.op.last_screenshot = object()
        self.op.round_wait = lambda status, **kwargs: ('wait', status)
        self.op.round_success = lambda status, **kwargs: ('success', status)
        self.op.round_fail = lambda status, **kwargs: ('fail', status)
        self.op.round_by_op_result = lambda result, status=None: (
            'success' if result.success else 'fail', status if status is not None else result.status
        )
        self.op.check_and_update_current_screen = Mock(return_value='大世界-普通')
        self.op.round_by_find_area = Mock(return_value=SimpleNamespace(is_success=False))
        self.op.ctx.ocr_service.get_ocr_result_list.return_value = []
        self.op.scroll_count = self.op.hub_clicks = 0
        self.op.node_clicked = False

    def test_world_without_bagel_uses_native_compendium_transport(self):
        self.assertEqual(self.op.check_current_page(), ('success', '已在大世界'))
        with patch('auction_afk.pilot.entry.run_bagel_entry', return_value=None):
            with patch('auction_afk.pilot.entry.TransportByCompendium') as transport:
                transport.return_value.execute.return_value = SimpleNamespace(success=True)
                self.assertEqual(self.op.open_combat(), ('success', '已选择周期征讨'))
                transport.assert_called_once_with(self.op.ctx, '作战', '周期征讨')
                transport.return_value.execute.assert_called_once_with()
        self.op.ctx.controller.btn_press.assert_not_called()
        self.op.ctx.controller.click.assert_not_called()

    def test_compendium_dungeon_resolves_the_matching_go_button(self):
        self.op._at_combat_tab = lambda: True
        self.op._hub_card = lambda: None
        self.op.ctx.ocr_service.get_ocr_result_list.side_effect = [
            [], [box('迷宫诡域：暗狱求生',740,500)], [box('前往',1420,389),box('前往',1420,610)], []]
        self.assertEqual(self.op.open_auction_hub()[0], 'wait')
        self.assertEqual(self.op.ctx.controller.click.call_args.args[0].tuple(), (1420, 610))
        self.assertTrue(self.op.node_clicked)
        self.assertEqual(self.op.open_auction_hub()[0], 'wait')
        self.op.ctx.controller.click.assert_called_once()

    def test_bagel_handoff_runs_before_local_compendium_clicks(self):
        with patch('auction_afk.pilot.entry.run_bagel_entry', return_value=SimpleNamespace(success=True)) as run:
            self.assertEqual(self.op.open_combat(), ('success', '已在迷宫诡域中枢'))
        run.assert_called_once_with(self.op.ctx)
        self.op.ctx.controller.click.assert_not_called()
        self.op.ctx.controller.btn_press.assert_not_called()

    def test_world_hotkeys_require_the_whole_row(self):
        self.assertFalse(has_world_hotkey_row([box('F2', 1470, 127)]))
        self.assertTrue(has_world_hotkey_row([box('F1F2 1.00 F2F3 1.00 F3 F4', 1500, 128)]))

    def test_bagel_failure_reports_original_status_without_switching_routes(self):
        failure = SimpleNamespace(success=False, status='找不到快捷手册')
        with patch('auction_afk.pilot.entry.run_bagel_entry', return_value=failure):
            with patch('auction_afk.pilot.entry.TransportByCompendium') as transport:
                self.assertEqual(self.op.open_combat(), ('fail', failure.status))
                transport.assert_not_called()
        self.op.ctx.controller.btn_press.assert_not_called()

    def test_hub_needs_visible_specific_card_then_lobby(self):
        self.op.reader.read.return_value = {'phase':'AUCTION_HUB'}
        self.assertEqual(self.op.check_current_page(), ('success','已在迷宫诡域中枢'))
        self.assertEqual(self.op.open_match_lobby()[0], 'wait')
        self.op.ctx.controller.click.assert_not_called()
        self.op.ctx.ocr_service.get_ocr_result_list.return_value = [box('拍卖大亨',1410,680)]
        self.assertEqual(self.op.open_match_lobby()[0], 'wait')
        self.assertEqual(self.op.ctx.controller.click.call_args.args[0].tuple(), (1410, 680))
        self.op.reader.read.return_value = {'phase':'LOBBY'}
        self.assertEqual(self.op.open_match_lobby()[0], 'success')
        self.assertEqual(self.op.ctx.controller.click.call_count, 1)

    def test_entry_hands_verified_lobby_coin_notice_to_auction_cycle(self):
        state = {'phase': 'REWARD_NOTICE', 'lobby_reward': True,
                 'auction_currency': True, 'confirm': (979, 762)}
        for node in (self.op.check_current_page, self.op.open_combat, self.op.open_auction_hub, self.op.open_match_lobby):
            self.op.reader.read.return_value = state
            self.assertEqual(node()[0], 'success')
            self.op.reader.read.return_value = state | {'lobby_reward': False}
            self.assertEqual(node()[0], 'wait')
        self.op.ctx.controller.click.assert_not_called()

    def test_unknown_page_and_focus_loss_issue_no_input(self):
        self.op.check_and_update_current_screen.return_value = None
        self.assertEqual(self.op.check_current_page()[0], 'wait')
        self.op.foreground = lambda: False
        self.op.reader.read.return_value = {'phase':'AUCTION_HUB'}
        self.op.ctx.ocr_service.get_ocr_result_list.return_value = [box('拍卖大亨',1410,680)]
        self.assertEqual(self.op.open_match_lobby()[0], 'wait')
        self.op.ctx.controller.click.assert_not_called()
        self.op.ctx.controller.btn_tap.assert_not_called()

    def test_observation_enters_from_world_and_preserves_active_auction(self):
        app = Mock()
        app.settings = {'automatic': False}
        app.host_recovery.handle.return_value = None
        app.game_is_foreground.return_value = True
        app.ctx.controller.screenshot.return_value = (0, object())
        with patch('auction_afk.pilot.app.EnterAuctionEvent') as enter, patch('auction_afk.pilot.app.auction_log'):
            enter.return_value.execute.return_value = SimpleNamespace(success=True)
            app.reader.read.return_value = {'phase':'UNCERTAIN'}
            AuctionAdvisorApp.ensure_auction_screen(app)
            enter.assert_called_once()
            for state in [{'phase':'LOBBY'},{'phase':'FINAL_AUCTION'}, {'phase':'UNCERTAIN','panel':'ITEM_DETAILS'}]:
                app.reader.read.return_value = state
                AuctionAdvisorApp.ensure_auction_screen(app)
            self.assertEqual(enter.call_count, 1)
        app.ctx.controller.click.assert_not_called()
