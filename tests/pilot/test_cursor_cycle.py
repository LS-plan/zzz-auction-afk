import unittest
from unittest.mock import Mock, patch

from auction_afk.pilot.app import AuctionAdvisorApp
from auction_afk.pilot.automation import AuctionCycle, Command
from auction_afk.pilot.settings import DEFAULTS


class CursorCycleTests(unittest.TestCase):
    def setUp(self):
        self.host = Mock()
        self.host.cycle = AuctionCycle(DEFAULTS | {'venue': '大众场'})
        self.host.settings = {'venue_predictor': True}
        self.host.stage_since = 99.0
        self.host.training_repeats = 2
        self.host.settings_logged_for = self.host.journal.match_id = 'A'
        self.host.journal.needs_opening_wallet.return_value = False
        self.snap = dict(phase='FINAL_AUCTION', round=4, match_id='A', venue='大众场', venue_confirmed=True)

    def test_foreground_needs_the_game_and_an_accessible_input_desktop(self):
        c = self.host.ctx.controller
        c.is_game_window_ready = True
        c.game_win.get_hwnd.return_value = 77
        with patch('auction_afk.pilot.app.win32gui.GetForegroundWindow', return_value=77) as fg, \
                patch('auction_afk.pilot.app.session_active', return_value=False) as active:
            self.assertFalse(AuctionAdvisorApp.game_is_foreground(self.host))
            fg.assert_not_called()
            active.return_value = True
            self.assertTrue(AuctionAdvisorApp.game_is_foreground(self.host))
            fg.return_value = c.game_win.get_hwnd.return_value = 0
            self.assertFalse(AuctionAdvisorApp.game_is_foreground(self.host))
            c.game_win.get_hwnd.side_effect = OSError("lost window")
            self.assertFalse(AuctionAdvisorApp.game_is_foreground(self.host))

    def run_frame(self, name, parked=True):
        command = Command(name=name, point=(1, 1), token=('A', 4, 'FINAL_AUCTION', name))
        self.host.cycle.command = Mock(return_value=command)
        AuctionAdvisorApp.run_cycle(self.host, self.snap, self.snap, {}, 100.0, None, cursor_parked=parked)
        return command

    def test_action_with_its_own_fresh_check_can_proceed_after_parking(self):
        cmd = self.run_frame('调高出价')
        self.host.send_command.assert_called_once_with(cmd, self.snap, cursor_parked=True)

    def test_panel_control_waits_for_a_frame_after_parking(self):
        self.run_frame('打开已有线索')
        self.host.send_command.assert_not_called()
        self.run_frame('打开已有线索', parked=False)
        self.host.send_command.assert_called_once()

    def test_unstable_venue_estimate_prevents_adjusting(self):
        self.host.training_repeats = 1
        self.run_frame('调高出价')
        self.host.send_command.assert_not_called()

    def test_only_verified_settlement_exit_waits_for_bound_sidecar(self):
        self.snap.update(phase='SETTLEMENT', settlement={'box_value':12345})
        self.host.cycle.settlement_seen = ('A', 98.)
        self.host.sidecar_startup.settlement_status.return_value = 'pending'
        self.run_frame('结算下一步', parked=False)
        self.host.send_command.assert_not_called()
        self.host.sidecar_startup.settlement_status.assert_called_once_with('A','大众场',12345,100.,{'box_value':12345})
        self.run_frame('跳过结算揭示', parked=False)
        self.host.send_command.assert_called_once()
        self.host.sidecar_startup.settlement_status.return_value = 'matched'
        self.host.sidecar_startup.settlement_link = None
        self.run_frame('结算下一步', parked=False)
        self.assertEqual(self.host.send_command.call_count,2)
