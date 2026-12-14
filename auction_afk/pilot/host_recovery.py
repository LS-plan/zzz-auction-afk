"""Use OneDragon's configured game-client regions when an auction screen disappears."""
from dataclasses import dataclass
from time import monotonic

from one_dragon.base.geometry.rectangle import Rect
from zzz_od.operation.enter_game.enter_game import EnterGame


@dataclass(frozen=True)
class HostScreen:
    label: str
    action: str = 'stop'
    button: str = ''
    screen_name: str = '打开游戏'


def identify_host_screen(op, screen):
    def words(area_name):
        area = op.ctx.screen_loader.get_area('打开游戏', area_name)
        if area is None:
            return set()
        rows = op.ctx.ocr_service.get_ocr_result_list(image=screen, rect=area.rect, color_range=area.color_range)
        return {''.join(row.data.split()) for row in rows if row.data}

    def found(name):
        return op.round_by_find_area(screen, '打开游戏', name).is_success

    if any('游戏数据已更新' in s for s in words('游戏数据更新提示')):
        if words('游戏数据更新-确定') == {'确定'}:
            return HostScreen('游戏数据已更新', 'click', '游戏数据更新-确定')
        return HostScreen('游戏数据已更新')
    status = words('进入游戏点击后状态')
    for label in ('资源下载中', '版本校对中', '加载配置数据中', '登录游戏服务器中', EnterGame.STATUS_LOGIN_SUCCESS):
        if any(s.startswith(label) for s in status):
            return HostScreen(label, 'wait')
    if '退出登录' in words('标题-退出登录'):
        return HostScreen('退出登录确认')
    if '账号密码' in (words('国服-账号密码') | words('国服-账号密码-新')):
        return HostScreen('国服账号登录')
    if '登录记录' in words('B服新-登录记录') or '登录/注册' in words('B服新-手机号登录'):
        return HostScreen('B服账号登录')
    if 'bilibili游戏隐私政策提示' in {s.lower() for s in words('B服新-隐私政策提示')}:
        return HostScreen('B服隐私政策提示')
    if '点击登录' in words('国际服-点击登录'):
        return HostScreen('国际服账号登录')
    if '点击进入游戏' in status and found('游戏公告') and found('设置'):
        return HostScreen('已识别游戏标题页', 'click', '点击进入游戏')
    for name in ('二周年自选奖励', '一周年自选奖励'):
        if found(name):
            return HostScreen(name)
    headings = {''.join(row.data.split()) for row in op.ctx.ocr_service.get_ocr_result_list(
        image=screen, rect=Rect(220, 84, 1900, 800)) if row.data}
    if '获得' in headings and headings & {'确认', '确定'}:
        if '加密母带' in headings:
            return HostScreen('非拍卖奖励（加密母带）')
        return None
    rewards = headings & {'今日到账', '惊喜补给'}
    if '全新放送' in headings and any('累计登录7天' in s and '加密母带' in s for s in headings):
        rewards.add('全新放送')
    if len(rewards) > 1:
        return HostScreen('账号奖励页面信息不一致')
    if len(rewards) == 1:
        label, = rewards
        if op.round_by_find_area(screen, '菜单', '返回').is_success:
            return HostScreen(label, 'click', '返回', '菜单')
        return HostScreen(label)
    return None


class HostRecovery:
    def __init__(self):
        self.current = None
        self.since = 0.0
        self.clicked = False

    def handle(self, op, frame, foreground, *, unfinished=False, allow_click=True):
        state = identify_host_screen(op, frame)
        if state is None:
            self.current = None
            return None
        now = monotonic()
        changed = state != self.current
        if changed:
            self.current, self.since, self.clicked = state, now, False
        if unfinished:
            return op.round_fail(f'拍卖尚未结算，游戏已出现「{state.label}」，请核对当前对局。')
        if state.action == 'stop':
            return op.round_fail(f'检测到「{state.label}」，请在当前游戏账号处理后继续。')
        timeout = EnterGame.MAX_RESOURCE_DOWNLOAD_SECONDS if state.label == '资源下载中' else EnterGame.MAX_LOADING_SECONDS
        if now - self.since > timeout:
            return op.round_fail(f'一条龙等待「{state.label}」超时。')
        if state.action == 'click' and not changed and not self.clicked and allow_click and foreground():
            self.clicked = op.round_by_find_and_click_area(frame, state.screen_name, state.button, pre_delay=0).is_success
        return op.round_wait(f'一条龙识别到「{state.label}」，等待画面推进', wait_round_time=1)
