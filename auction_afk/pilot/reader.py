from __future__ import annotations

import re
from collections import OrderedDict
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import cv2
import numpy as np

from .board import read_board, table_icon, templates
from .clue_results import CARD_OFFSETS, clue_panel_state
from .item_details import DETAIL_TITLE, detail_close_visible, item_key, read_candidates
from .settlement_board import crop_box, read_settlement_board

if TYPE_CHECKING:
    from cv2.typing import MatLike
    from one_dragon.base.matcher.ocr.ocr_matcher import OcrMatcher


PHASES = {
    '线索购买': 'CLUE_PURCHASE', '公共线索': 'PUBLIC_CLUE',
    '线索拍卖': 'CLUE_AUCTION', '最终拍卖': 'FINAL_AUCTION', '出价阶段': 'FINAL_AUCTION',
    '抢拍阶段': 'EARLY_STAGE',
}
VENUES = ('大众场', '新贵场', '富豪场')
VENUE_X = (492, 961, 1424)
CLUE_PHASES = {'CLUE_PURCHASE', 'PUBLIC_CLUE', 'CLUE_AUCTION'}
IN_MATCH = CLUE_PHASES | {'FINAL_AUCTION', 'SETTLEMENT'}
AUCTION_CLOCK = (925, 73, 991, 119)
AUCTION_BALANCE = (1562, 62, 1707, 100)
FINAL_MINIMUM_BUTTON = (1232, 1004, 1425, 1055)
FINAL_SUBMIT_BUTTON = (1535, 1003, 1762, 1055)
FINAL_RAISE_SMALL = (1396, 786, 1571, 838)
FINAL_RAISE_LARGE = (1602, 786, 1792, 838)
FINAL_LOWER = (1185, 786, 1351, 838)
SKILLS = dict(zip(
    ('妮可', '雅', '艾莲', '薇薇安', '叶瞬光', '赛维里安', '佩洛伊斯', '蕾米埃尔', '挽昼', '卡芙卡', '菲欧妮', '南宫羽'),
    ('轮廓透视', '逐级揭示', '收藏揭示', '线索窃取', '品类揭示', '额外揭示', '免费线索', '品质全显', '高阶线索', 'Z级检测', '额外线索', '贵重检测'),
))
CHARACTER_LABELS = {**{name: name for name in SKILLS}, '星见雅': '雅', '艾莲·乔': '艾莲',
                    '蕾米埃尔·丹': '蕾米埃尔', '薇薇安·班希': '薇薇安', '赛维里安·洛威尔': '赛维里安',
                    '菲欧妮·蕾法爱菈': '菲欧妮', '妮可·德玛拉': '妮可'}


CLUE_NUMBER = re.compile(r'(?:为|是)(\d+(?:,\d{3})*(?:\.\d+)?)[格件]?[。.]?$')
CATEGORIES = ('工业物资', '战术装备', '珠宝饰品', '音像文件', '收藏纪念', '服饰日用', '日用服饰')
CANONICAL_CATEGORIES = tuple(category for category in CATEGORIES if category != '服饰日用')
QUALITY_ORDER = 'CBASZ'


def character_name(text: str) -> str | None:
    return CHARACTER_LABELS.get(''.join(text.split()).replace('・', '·'))


def amount(text: str) -> int | None:
    compact = re.sub(r'\s+', '', text).replace('，', ',')
    if re.fullmatch(r'\d+|\d{1,3}(?:,\d{3})+', compact):
        return int(compact.replace(',', ''))
    return None


def empty_auction(quote: dict) -> bool:
    """Four positive reads of zero. A blank board or a first-place 0 isn't a lead."""
    rows = quote.get('bid_ranking') or []
    draft = quote.get('pending_bid')
    return (len(rows) == 4 and all(type(row.get('amount')) is int and row['amount'] == 0
                                   and row.get('rank') == i and type(row.get('self')) is bool
                                   for i, row in enumerate(rows, 1))
            and sum(row['self'] for row in rows) == 1 and quote.get('remaining_bids') == 5
            and quote.get('own_bid') == quote.get('highest_bid') == 0 and quote.get('is_leading') is False
            and type(draft) is int and draft > 0 and draft == quote.get('minimum_bid')
            and quote.get('confirm_button') is True and quote.get('submit_label') == '确认出价')


def reference_strip(frame: MatLike):
    """Find the two numeric runs. The currency icon moves when the price gets shorter."""
    # Normalized client coordinates, including the OD replay border. The glyphs
    # have a 20px pitch, 8px comma and a short centred '~' between the runs.
    left, top, right, bottom = 446, 200, 906, 243
    mask = cv2.inRange(frame[top:bottom, left:right], (192,) * 3, (255,) * 3)
    boxes = cv2.connectedComponentsWithStats(mask, connectivity=8)[2][1:].tolist()
    separators = [x for x, y, w, h, ink in boxes if 11 <= w <= 24 and 3 <= h <= 10
                  and 14 <= y <= 26 and ink >= 30]
    if len(separators) != 1:
        return None
    sep = separators[0]
    digits = [(x, x + w) for x, y, w, h, ink in boxes
              if 7 <= w and 19 <= h <= 30 and 4 <= y <= 13 and ink >= 54]
    runs = ([b for b in digits if b[0] < sep], [b for b in digits if b[0] > sep])
    spans = []
    for run in runs:
        if not run:
            return None
        lo, hi = min(x for x, _ in run), max(x for _, x in run)
        width = hi - lo
        count = next((n for n in range(3, 10) if -12 <= width - (20*n + 8*((n-1)//3)) <= 2), None)
        if not count or lo < 6 or hi > right - left - 6:
            return None
        spans.append((left + lo - 6, left + hi + 6, count))
    return spans


def lobby_amounts(text: str) -> tuple[int | None, int | None]:
    """Accept a complete wallet/fee pair, with the currency icon outside the digits."""
    compact = re.sub(r'\s+', '', text).replace('，', ',').replace('／', '/').replace('⁄', '/')
    pair = re.fullmatch(r'[^\d/,]*([\d,]+)/([\d,]+)', compact)
    if pair:
        balance, fee = map(amount, pair.groups())
        if balance is not None and fee is not None:
            return balance, fee
    return None, None


def character_close_point(frame: MatLike) -> tuple[int, int] | None:
    x, y = 1525, 274
    # The character dialog has a dark X on a brighter ochre button.
    diagonals = [frame[y + dy, x + dx].max() for dx, dy in ((0,0),(-5,-5),(5,5),(-5,5),(5,-5))]
    surround = [frame[y + dy, x + dx].min() for dx, dy in ((-12,0),(12,0),(0,-12),(0,12))]
    return (x, y) if max(diagonals) < 55 and min(surround) > 55 else None


def table_number(text: str) -> tuple[int | float, float] | None:
    compact = re.sub(r'\s+', '', text).replace('，', ',')
    plain = amount(compact)
    if plain is not None:
        return plain, 0
    match = re.fullmatch(r'(\d+(?:\.\d+)?)([KkMm])?', compact)
    if not match:
        return None
    multiplier = {'K': 1000, 'M': 1000000}.get((match[2] or '').upper(), 1)
    number = Decimal(match[1])
    value = number * multiplier
    error = Decimal(multiplier).scaleb(number.as_tuple().exponent) / 2
    return (int(value) if value == int(value) else float(value)), float(error)


def normalized_frame(frame: MatLike) -> MatLike:
    """将一条龙游戏图和带桌面窄边框的回放图统一到实机样本坐标。"""
    height, width = frame.shape[:2]
    if (width, height) == (1922, 1112):
        return frame
    if abs(width / height - 16 / 9) > 0.04:
        raise ValueError('拍卖大亨助手需要 16:9 游戏画面')
    client = frame if (width, height) == (1920, 1080) else cv2.resize(frame, (1920, 1080))
    return cv2.copyMakeBorder(client, 31, 1, 1, 1, cv2.BORDER_CONSTANT)


def modal_ribbon(frame: MatLike) -> bool:
    """A full-width dark prompt overlays even a still-readable lobby or bid board."""
    # Native OneDragon captures have no replay window border. Probe before copying.
    dx, dy = (1, 31) if frame.shape[:2] == (1080, 1920) else (0, 0)
    for x0, x1 in ((12, 594), (1328, 1910)):
        pixels = frame[513-dy:615-dy:8, x0-dx:x1-dx:10].max(axis=2)
        if np.median(pixels) > 22 or np.mean(pixels < 46) < .94:
            return False
    center = frame[489-dy:638-dy:2, 612-dx:1310-dx:2]
    return bool(np.count_nonzero(center.min(axis=2) > 158) > 20)


def final_rejection_message(text: str) -> bool:
    return bool(re.fullmatch(r'出价过低[,，。]?请按(?:照)?最新价格重新出价[。.!！]?', ''.join(text.split())))


def parse_stat(text: str, source: str) -> dict[str, Any] | None:
    """只把明确的数值结果写入事实，候选描述由调用方另行保留。"""
    clean = re.sub(r'\s+', '', text).replace('，', ',').replace('：', ':')
    clean = re.sub(r'^(公共线索|个人线索|竞拍线索|抢拍线索|提前竞拍线索):', '', clean)
    highest = re.fullmatch(r'(?:本场|所有)?藏品的最高品质(?:为|是)([CBASZ])级?[。.]?', clean)
    if highest:
        return {'id': 'all:None:highest_quality', 'scope': 'all', 'source': source,
                'metric': 'highest_quality', 'value': QUALITY_ORDER.index(highest[1]) + 1, 'unit': 'quality'}
    number = CLUE_NUMBER.search(clean)
    if not number or '?' in clean or '？' in clean:
        return None
    string = number[1].replace(',', '')
    value = float(string) if '.' in string else int(string)
    decimals = len(string.split('.', 1)[1]) if '.' in string else 0
    category = next((name for name in CATEGORIES if name in clean), None)
    if category == '服饰日用':
        category = '日用服饰'
    scope = 'all'
    qualifier = None
    rank = re.search(r'([ZSABC])级', clean)
    occupied = re.search(r'占格恰好(?:为)?(\d+)格', clean)
    if '随机' in clean:
        extreme_value = re.fullmatch(r'随机1件(最高价值|最高品质|占格最多)藏品的价值(?:为|是)\d+(?:,\d{3})*[。.]?', clean)
        if extreme_value and type(value) is int:
            ext_key = {'最高价值': 'highest_value', '最高品质': 'highest_quality', '占格最多': 'max_cells'}[extreme_value[1]]
            return {'id': f'extreme:{ext_key}:item_value', 'scope': 'extreme', 'qualifier': ext_key,
                    'source': source, 'metric': 'item_value', 'value': value, 'unit': 'coin'}
        extreme_cells = re.fullmatch(r'随机1件(最高价值|最高品质|占格最多)藏品的占格数(?:为|是)\d+格?[。.]?', clean)
        if extreme_cells and type(value) is int and 1 <= value <= 12:
            ext_key = {'最高价值': 'highest_value', '最高品质': 'highest_quality', '占格最多': 'max_cells'}[extreme_cells[1]]
            return {'id': f'extreme:{ext_key}:item_cells', 'scope': 'extreme', 'qualifier': ext_key,
                    'source': source, 'metric': 'item_cells', 'value': value, 'unit': 'cell'}
        return None
    if category:
        scope, qualifier = 'category', category
    elif rank:
        scope, qualifier = 'rank', rank[1].strip()
    elif occupied:
        scope, qualifier = 'item_size', int(occupied[1])

    labels = (
        ('每格的均价', 'avg_per_cell', 'coin/cell'), ('平均单件价值', 'avg_per_item', 'coin/item'),
        ('总占格数', 'total_cells', 'cell'), ('总数量', 'count', 'item'), ('总价值', 'total_value', 'coin'),
    )
    found = next(((metric, unit) for label, metric, unit in labels if label in clean), None)
    if found is None:
        return None
    metric, unit = found
    if metric in {'total_cells', 'count', 'total_value'} and type(value) is not int:
        return None
    if metric in {'count', 'total_cells'} and value > 120:
        return None
    result = {'id': f'{scope}:{qualifier}:{metric}', 'scope': scope, 'source': source,
              'metric': metric, 'value': value, 'unit': unit}
    if metric in {'avg_per_cell', 'avg_per_item'}:
        result['error'] = float(Decimal('0.5').scaleb(-decimals))
    if qualifier is not None:
        result['qualifier'] = qualifier
    return result


def category_reveal_scope(text: str) -> tuple[str, ...]:
    """识别全仓品类或指定整类藏品的揭示范围。"""
    clean = re.sub(r'\s+', '', text).replace('：', ':')
    clean = re.sub(r'^(公共线索|个人线索|竞拍线索|抢拍线索|提前竞拍线索):', '', clean)
    if re.match(
        r'^(?:已)?(?:显示|揭示)(?:本场|本局|盲盒内)?(?:所有|全部|全仓)的?'
        r'(?:品类(?:的?(?:分布|信息))?[。.]?$|藏品的?(?:(?:轮廓|品质)[、，,和与及])*品类)', clean,
    ):
        return CANONICAL_CATEGORIES
    if not re.match(r'^(?:已)?(?:显示|揭示)', clean):
        return ()
    if re.search(r'随机|[0-9一二三四五六七八九十]+件|最高|最低|最多|最少', clean):
        return ()
    if not re.search(
        r'(?:品类下|类下)的?(?:全部|所有)藏品|'
        rf'(?:{"|".join(CATEGORIES)})(?:品类|类)?的?(?:全部|所有)?藏品的?(?:轮廓|品质|品类|完整信息)', clean,
    ):
        return ()
    clean = clean.replace('服饰日用', '日用服饰')
    return tuple(category for category in CANONICAL_CATEGORIES if category in clean)


def confirmed_clue_facts(text: str, source: str) -> list[dict[str, Any]]:
    if stat := parse_stat(text, source):
        return [stat]
    if '?' in text or '？' in text:
        return []
    clean = re.sub(r'\s+', '', text).replace('：', ':')
    clean = re.sub(r'^(公共线索|个人线索|竞拍线索|抢拍线索|提前竞拍线索):', '', clean)
    facts: list[dict[str, Any]] = [
        {'id': f'category:{category}:category_revealed', 'scope': 'category', 'qualifier': category,
         'source': source, 'metric': 'category_revealed', 'value': 1, 'unit': 'coverage'}
        for category in category_reveal_scope(clean)
    ]
    if '品质' in clean and not clean.startswith('随机'):
        for category in category_reveal_scope(clean):
            facts.append({'id': f'category:{category}:quality_revealed', 'scope': 'category', 'qualifier': category,
                          'source': source, 'metric': 'quality_revealed', 'value': 1, 'unit': 'coverage'})
    if re.fullmatch(r'(?:已)?(?:显示|揭示)(?:本场|本局|盲盒内)?(?:所有|全部)藏品的轮廓[。.]?', clean):
        facts.append({'id': 'all:None:outline_revealed', 'scope': 'all', 'source': source,
                      'metric': 'outline_revealed', 'value': 1, 'unit': 'coverage'})
    if re.fullmatch(r'(?:已)?(?:显示|揭示)(?:本场|本局|盲盒内)?(?:所有|全部)藏品的品质[。.]?', clean):
        facts.append({'id': 'all:None:quality_revealed', 'scope': 'all', 'source': source,
                      'metric': 'quality_revealed', 'value': 1, 'unit': 'coverage'})
    rank_outline = re.fullmatch(r'(?:已)?(?:显示|揭示)(?:所有|全部)([CBASZ])级藏品的轮廓[。.]?', clean)
    if rank_outline:
        rank = rank_outline[1]
        facts.append({'id': f'rank:{rank}:outline_revealed', 'scope': 'rank', 'qualifier': rank,
                      'source': source, 'metric': 'outline_revealed', 'value': 1, 'unit': 'coverage'})
    return facts


class ScreenReader:
    def __init__(self, ocr: OcrMatcher, templates_path: Path = Path(__file__).with_name('assets') / 'glyphs',
                 *, read_bankroll: bool = False, read_tiles: bool = True) -> None:
        self.read_bankroll = read_bankroll
        self.read_tiles = read_tiles
        self.ocr = ocr
        self.templates_path = templates_path
        self._line_cache = OrderedDict()
        self._region_cache = OrderedDict()

    def line(self, frame: MatLike, rect: tuple[int, int, int, int]) -> str:
        x1, y1, x2, y2 = rect
        crop = frame[y1:y2, x1:x2]
        if (cached := self._line_cache.get(rect)) is not None and np.array_equal(cached[0], crop):
            self._line_cache.move_to_end(rect)
            return cached[1]
        text = self.ocr.run_ocr_single_line(crop).strip()
        if text:
            self._line_cache[rect] = (crop.copy(), text)
            self._line_cache.move_to_end(rect)
            if len(self._line_cache) > 128:
                self._line_cache.popitem(last=False)
        else:
            self._line_cache.pop(rect, None)
        return text

    def _region_ocr(self, frame: MatLike, rect: tuple[int, int, int, int], *, static_caption: bool = False):
        x1, y1, x2, y2 = rect
        crop = frame[y1:y2, x1:x2]
        if (cached := self._region_cache.get(rect)) is not None:
            # Only unconfirmed clue prose can tolerate slight capture noise. Always
            # compare against the actual OCR input, never against a chain of hits.
            if np.array_equal(crop, cached[0]) or (static_caption and crop.shape == cached[0].shape
                    and cv2.norm(crop, cached[0], cv2.NORM_INF) <= 24):
                self._region_cache.move_to_end(rect)
                return cached[1]
        result = self.ocr.run_ocr(crop)
        if result:
            self._region_cache[rect] = (crop.copy(), result)
            self._region_cache.move_to_end(rect)
            if len(self._region_cache) > 24:
                self._region_cache.popitem(last=False)
        else:
            self._region_cache.pop(rect, None)
        return result

    def read_transaction_banner(self, frame: MatLike) -> dict[str, Any] | None:
        # The banner strip can be bright with some characters' artwork.
        # Check for the two gold text areas before running the line readers.
        def gold_pixels(roi):
            red, green, blue = roi.transpose(2, 0, 1).astype(np.int16)
            return np.count_nonzero((red > 150) & (green > 90) & (red - blue > 70))

        if gold_pixels(frame[327:393:2, 821:1103:2]) < 45 or gold_pixels(frame[682:726:2, 1025:1157:2]) < 22:
            return None
        title = ''.join(self.line(frame, (821, 327, 1103, 393)).split()).rstrip('!！')
        if title != '拍品成交':
            return None
        text = ''.join(self.line(frame, (909, 681, 1158, 726)).split())
        inline = re.fullmatch(r'成交支出[:：]?(\d[\d,，]*)', text)
        digits = amount(self.line(frame, (1025, 682, 1157, 726)))
        seat = ''.join(self.line(frame, (833, 679, 898, 725)).split()).upper()
        if inline and digits and amount(inline[1]) == digits and seat in {'1P', '2P', '3P', '4P'}:
            return {'seat': seat, 'price': digits}
        return None

    def read_settlement_price(self, frame: MatLike) -> int | None:
        region = (397, 391, 868, 854)
        words = self._region_ocr(frame, region)
        pending = []
        numbers = []
        values = set()
        for word, matches in words.items():
            text = ''.join(word.split())
            if pair := re.fullmatch(r'(?:最终)?(?:成交价|成交支出)[:：]?(\d[\d,，]*)', text):
                values.add(amount(pair[1]))
            elif re.fullmatch(r'(?:最终)?(?:成交价|成交支出)[:：]?', text):
                pending.extend(matches)
            elif (value := amount(text)) is not None:
                numbers.extend((match.center.x, match.center.y, value) for match in matches)
        for label in pending:
            x, y = label.center.x, label.center.y
            nearby = {value for nx, ny, value in numbers if
                      abs(ny-y) <= 13 and 38 < nx-x < 165 or abs(nx-x) <= 35 and 14 < ny-y <= 52}
            if len(nearby) == 1:
                values.update(nearby)
        return next(iter(values)) if len(values) == 1 else None

    def lines(self, frame: MatLike, rect: tuple[int, int, int, int], *, static_caption: bool = False) -> list[str]:
        result = self._region_ocr(frame, rect, static_caption=static_caption)
        boxes = [(box.center.y, box.center.x, word) for word, matches in result.items() for box in matches]
        return [word for _, _, word in sorted(boxes, key=lambda box: (round(box[0] / 12), box[1]))]

    def controls(self, frame: MatLike, rect: tuple[int, int, int, int], labels: tuple[str, ...], *, modal: bool = False) -> dict[str, tuple[int, int]]:
        x1, y1, _, _ = rect
        results = self._region_ocr(frame, rect)
        found = {}
        other_words = []
        for word, matches in results.items():
            text = word.replace(' ', '')
            if text not in labels or not matches.max:
                if modal and re.search(r'[\u4e00-\u9fff]|[a-zA-Z]{2}', text):
                    other_words.extend(y1+m.center.y for m in matches)
                continue
            if modal and (len(matches) != 1 or text in found):
                return {}
            found[text] = x1 + matches.max.center.x, y1 + matches.max.center.y
        if modal and any(abs(y-other) < 20 for _,y in found.values() for other in other_words):
            return {}
        return found

    def blocks_background_click(self, rgb: MatLike) -> bool:
        return modal_ribbon(normalized_frame(rgb))

    def read_room_error(self, rgb: MatLike) -> dict[str, Any] | None:
        """Block incomplete room notices too. Only the precise one has an ack."""
        if rgb is None or not rgb.size:
            return None
        try:
            frame = rgb if rgb.shape[:2] == (1080, 1920) else normalized_frame(rgb)
        except ValueError:
            return None
        prompt = self._read_interrupt(normalized_frame(frame)) if modal_ribbon(frame) else None
        return prompt if prompt and prompt['notice'].startswith(('房间出现问题', '对局已结束')) else None

    @staticmethod
    def _clue_selected_tab(frame: MatLike) -> str | None:
        active = []
        for label, (x1,x2) in (('RECORD',(1080,1225)),('TABLE',(1314,1460))):
            tab = frame[108:140,x1:x2].astype(np.int16)
            red,green,blue = cv2.split(tab)
            solid = (red > 130) & (green > 125) & (green-blue > 80)
            if solid.mean() >= .36:
                active.append(label)
        return active[0] if len(active)==1 else None

    @staticmethod
    def _clue_close_is_visible(frame: MatLike) -> bool:
        red,green,blue = cv2.split(frame[78:112,1745:1805].astype(np.int16))
        return bool(np.mean((red > 155) & (red-green > 60) & (green-blue > 20)) >= .34)

    def _read_clue_panel(self, frame: MatLike, banner: str, observation: dict[str, Any], selected: str | None) -> dict[str, Any]:
        observation.update(phase=PHASES.get(banner,'UNCERTAIN'),panel=selected or 'CLUE_TRANSITION')
        if selected == 'RECORD':
            observation['new_clues'] = self._read_records(frame)
        elif selected == 'TABLE':
            observation['new_clues'] = self._read_table(frame)
        return observation

    def clue_panel_control_is_current(self, rgb: MatLike, name: str, phase: str, expected_tab: str | None = None) -> bool:
        frame = normalized_frame(rgb)
        if modal_ribbon(frame):
            return False
        active = self._clue_selected_tab(frame)
        if name == '打开已有线索':
            if active is not None:
                return False
            labels = (self.line(frame,(1025,69,1202,115)), self.line(frame,(699,69,890,115)))
            if not any(PHASES.get(label.replace(' ','')) == phase for label in labels):
                return False
            rect = {'FINAL_AUCTION':(890,1020,1010,1069), 'CLUE_AUCTION':(1390,1005,1582,1055)}.get(
                phase,(1238,1006,1401,1054))
            return self._active_text(frame,rect,'线索' if phase=='FINAL_AUCTION' else '已有线索')
        if active is None:
            return False
        if not self._clue_close_is_visible(frame):
            return False
        if name == '关闭已有线索':
            return active == expected_tab
        return active != {'读取线索记录':'RECORD','读取线索表格':'TABLE'}.get(name,active)

    def _reward_notice(self, frame: MatLike) -> dict[str, Any] | None:
        if self.line(frame, (890, 420, 1030, 505)).replace(' ', '') != '获得':
            return None
        buttons = self.controls(frame, (850, 690, 1080, 804), ('确认','确定','取消'), modal=True)
        if len(buttons) != 1 or '取消' in buttons:
            return None
        labels = [s.replace(' ', '') for s in self.lines(frame, (499, 629, 1421, 684))]
        item_labels = [s for s in labels if not re.fullmatch(r'[0-9][0-9,，]*', s)]
        coins = item_labels == ['竞拍硬币']
        coins_amount = amount(self.line(frame, (899, 610, 1022, 647))) if coins and frame is not None else None
        lobby_reward = bool(coins_amount and self._reward_lobby_background(frame))
        return {'phase':'REWARD_NOTICE', 'auction_currency':coins,
                'reward_amount':coins_amount, 'lobby_reward':lobby_reward,
                'confirm':next(iter(buttons.values())) if coins else None}

    @staticmethod
    def _reward_lobby_background(frame: MatLike) -> bool:
        # The reward ribbon leaves the red back button and three evenly spaced,
        # blue recommended-bankroll icons visible through the blurred lobby.
        red, green, blue = frame[46:116, 51:171].astype(np.int16).transpose(2, 0, 1)
        # The reward mask darkens the red back arrow. Currency icons move
        # left when a recommended balance contains an extra formatted digit.
        if np.mean((red - green > 18) & (red - blue > 18)) < 0.18:
            return False
        for x1, x2 in ((405, 466), (857, 938), (1328, 1418)):
            red, green, blue = frame[812:868, x1:x2].astype(np.int16).transpose(2, 0, 1)
            ink = (blue > 60) & (blue - red > 12) & (green - red > 6)
            # Require a localized icon in every card, not a blue background.
            if not 0.16 <= max(ink[:, :50].mean(), ink[:, -50:].mean()) <= 0.62:
                return False
        return True

    def _center_matching(self, frame: MatLike) -> bool:
        if self.line(frame, (837, 448, 1084, 523)).replace(' ', '') != '匹配中':
            return False
        return self.line(frame, (838, 696, 1085, 760)).replace(' ', '') == '取消匹配'

    @staticmethod
    def _clear_bidding_ui(frame: MatLike, phase: str | None) -> bool:
        """顶栏、余额、投入、底部按钮都未变暗才省略与当前竞价无关的页面探测。"""
        if phase not in CLUE_PHASES and phase != 'FINAL_AUCTION':
            return False
        bottom = {'CLUE_AUCTION': (1390, 1005, 1582, 1055),
                  'FINAL_AUCTION': (890, 1020, 1010, 1069)}.get(phase, (1238, 1006, 1401, 1054))
        for (x1, y1, x2, y2), minimum in (
            ((699, 69, 890, 115), 650), (AUCTION_BALANCE, 320), ((1300, 194, 1742, 239), 750), (bottom, 350),
        ):
            if cv2.countNonZero(cv2.inRange(frame[y1:y2, x1:x2], (196, 196, 196), (255, 255, 255))) < minimum:
                return False
        return True

    @staticmethod
    def _fading_auction(frame: MatLike) -> bool:
        """Top text can change a frame before the previous card panel fades away."""
        for x1, y1, x2, y2 in ((699, 69, 890, 115), AUCTION_BALANCE, (1300, 194, 1742, 239)):
            brightest = int(frame[y1:y2, x1:x2].min(axis=2).max())
            if not 48 <= brightest < 190:
                return False
        return True

    def read(self, rgb: MatLike, *, payment_recheck: bool | int | str | tuple[int, int | None] = False) -> dict[str, Any]:
        frame = normalized_frame(rgb)
        line = self.line
        if transaction := self.read_transaction_banner(frame):
            return {'phase': 'UNCERTAIN', 'transaction': transaction}
        if modal_ribbon(frame):
            prompt = self._read_interrupt(frame) or self._read_early_confirm(frame) or self._read_final_bid_too_low(frame)
            if prompt:
                return prompt
            if reward := self._reward_notice(frame):
                return reward
            if self._center_matching(frame):
                return {'phase':'MATCHING'}
            if '未满足解锁条件' in line(frame, (810, 509, 1113, 554)):
                controls = self.controls(frame, (770, 590, 1150, 741), ('确定','确认','知道了','取消'), modal=True)
                return {'phase':'VENUE_LOCKED', 'confirm':next(iter(controls.values())) if len(controls)==1 and '取消' not in controls else None}
            message = ''.join(self.lines(frame, (604, 478, 1320, 630))).strip()
            return {'phase':'INTERRUPT', 'notice': '未识别的游戏提示', 'message':message[:160], 'ack':None}
        # 颜色只决定优先读哪个小区。场景、按钮、场次和费用仍由原来的识别函数核实。
        if not payment_recheck:
            title = frame[55:104, 181:321]
            center = frame[448:523, 837:1084]
            if (cv2.countNonZero(cv2.inRange(title, (196, 196, 196), (255, 255, 255))) >= 600
                    and cv2.countNonZero(cv2.inRange(frame[1036:1085, 1667:1800],
                                                      (196, 196, 196), (255, 255, 255))) >= 250
                    and line(frame, (181, 55, 321, 104)).replace(' ', '') == '拍卖大亨'
                    and line(frame, (1667, 1036, 1800, 1085)).strip() == '匹配'):
                if notice := self._read_interrupt(frame):
                    return notice
                lobby = {'phase': 'UNCERTAIN', 'round': None}
                self._lobby_screen(frame, lobby)
                if lobby.get('venue') and lobby.get('match_point') and lobby.get('match_fee') is not None:
                    return lobby
            elif cv2.countNonZero(cv2.inRange(center, (184, 138, 0), (255, 255, 119))) >= 350:
                if self._center_matching(frame):
                    return {'phase': 'MATCHING'}
                if line(frame, (823, 349, 1105, 414)).replace(' ', '') == '匹配成功':
                    if notice := self._read_interrupt(frame):
                        return notice
                    popup = {'phase': 'UNCERTAIN', 'round': None}
                    self._ready_dialog(frame, popup)
                    if popup['ready_venue'] and popup['ready_point']:
                        return popup
        # 银色结算面板只是调度提示，仍须核对标题、两个字段及弹窗。
        if (not payment_recheck and np.median(frame[250:298:4, 591:715:4]) > 137
                and np.median(frame[485:499, 440:455]) < 54
                and '盲盒价值' in line(frame, (438, 473, 610, 510))
                and '获拍者花费' in line(frame, (653, 473, 809, 510))):
            if prompt := self._read_interrupt(frame):
                return prompt
            if result := self._read_result(frame, {'phase': 'UNCERTAIN', 'round': None}):
                return result
        # 先按局内顶栏分类，独立识别会遮住它的面板与全屏弹窗。
        banner = line(frame, (699, 69, 890, 115))
        round_match = re.search(r'第\s*([1-4])\s*回合', banner)
        observation: dict[str, Any] = {'phase': 'UNCERTAIN', 'round': int(round_match[1]) if round_match else None}
        selected = self._clue_selected_tab(frame)
        if (selected and (round_match or banner == '最终拍卖') and self._clue_close_is_visible(frame)
                and '记录' in line(frame,(1097,74,1205,116)) and '表格' in line(frame,(1330,74,1442,116))):
            return self._read_clue_panel(frame,banner,observation,selected)
        phase_label = line(frame, (1025, 69, 1202, 115))
        # 蒙层优先识别，底下残留上一阶段的按钮不能点击。
        middle = frame[470:675, 35:170]
        tone = np.median(middle.reshape(-1, 3), axis=0)
        # 抢拍横幅随角色变色。两行文字共同确认，避免把普通回合横幅当作抢拍。
        if np.ptp(tone) > 25:
            if '抢拍者' in line(frame, (942, 484, 1086, 536)) and '终拍' in line(frame, (930, 599, 1244, 650)):
                return observation | {'phase': 'EARLY_TRANSITION'}
        if tone[0] > 120 and tone[0] - tone[2] > 35:
            banner_round = re.search(r'第\s*([1-4])\s*[/／]\s*4\s*回合', line(frame, (878, 478, 1044, 521)))
            if banner_round and '线索公示' in line(frame, (900, 633, 1020, 667)):
                return {'phase': 'ROUND_TRANSITION', 'round': int(banner_round[1])}
        phase = PHASES.get(phase_label) or PHASES.get(banner)
        clear = self._clear_bidding_ui(frame, phase) if (round_match or phase == 'FINAL_AUCTION') else False
        if (not clear and ((phase in CLUE_PHASES and round_match) or phase == 'FINAL_AUCTION')
                and self._fading_auction(frame)):
            # A real dialog must still be handled before dismissing a faded UI.
            if prompt := self._read_interrupt(frame) or self._read_early_confirm(frame) or self._read_final_bid_too_low(frame):
                return prompt
            return observation | {'transition_hint': phase}
        if not clear and '放入研究站仓库' in line(frame, (499, 395, 815, 438)):
            loot_btn = line(frame, (1074, 841, 1186, 883))
            if '下一步' in loot_btn or '放入仓库' in loot_btn:
                return {
                    'phase': 'LOOT_SELECTION',
                    'loot': self._read_loot(frame),
                    'next': True,
                    'loot_next': (1130, 862) if loot_btn.replace(' ', '') == '下一步' else None,
                    'confirm_label': '放入仓库' if '放入仓库' in loot_btn else '带出下一步',
                }
        if not clear and (reward := self._reward_notice(frame)):
            return reward
        early_dialog = None if clear and phase == 'FINAL_AUCTION' else self._read_early_confirm(frame)
        if early_dialog:
            return early_dialog
        notice = self._read_interrupt(frame)
        if notice:
            return notice
        bid_too_low = None if clear and phase in CLUE_PHASES else self._read_final_bid_too_low(frame)
        if bid_too_low:
            return bid_too_low | {'round': observation.get('round')}
        if detail_close_visible(frame) and '可能为以下藏品' in line(frame, DETAIL_TITLE).replace(' ', ''):
            observation.update(
                panel='ITEM_DETAILS',
                seconds_left=amount(line(frame, AUCTION_CLOCK)),
                board=read_board(frame, self.templates_path),
                item_detail=read_candidates(frame, lambda rect: line(frame, rect), amount, CANONICAL_CATEGORIES),
            )
            self._read_reference(frame, observation)
            return observation
        left_tab = line(frame, (1097, 74, 1205, 116)) if phase_label not in PHASES else ''
        right_tab = line(frame, (1330, 74, 1442, 116)) if '记录' in left_tab else ''
        if '表格' in right_tab and ('记录' in left_tab):
            return self._read_clue_panel(frame,banner,observation,selected)

        if phase is not None and (round_match or phase in {'FINAL_AUCTION', 'EARLY_STAGE'}):
            observation['phase'] = phase
            self._read_auction(frame, observation, payment_recheck=payment_recheck)
            return observation

        if result := self._read_result(frame, observation):
            return result

        if '角色选择' in line(frame, (346, 235, 472, 278)).replace(' ', ''):
            name = character_name(line(frame, (1130, 371, 1450, 414)))
            observation.update(phase='CHARACTER_SELECT', pending_character=name)
            observation['pending_skill'] = line(frame, (1126, 483, 1333, 518)).replace(' ', '')
            confirm_rect = (1295, 823, 1390, 866)
            label = line(frame, confirm_rect).replace(' ', '')
            observation['role_confirm'] = (1344, 848) if label in {'确定', '确认'} and self._white_text(frame, confirm_rect) else None
            observation['role_close'] = character_close_point(frame)
            observation['role_locked'] = any(word in label for word in ('未解锁','未获得','不可选','解锁条件'))
            if not observation['role_locked']:
                hints = [text.replace(' ', '') for text in self.lines(frame, (1110, 643, 1550, 891))]
                observation['role_locked'] = any(text in ('未解锁','未获得','尚未拥有','暂不可选','角色未解锁','尚未解锁该角色')
                                                 for text in hints)
            labels = tuple(CHARACTER_LABELS) + tuple(k.replace('·','・') for k in CHARACTER_LABELS if '·' in k)
            observation['character_buttons'] = {CHARACTER_LABELS[label.replace('・','·')]: (x, y - 48)
                for label, (x, y) in self.controls(frame, (365, 436, 1036, 886), labels).items()}
            # 滑条只有滑块中央为持续灰亮，忽略两端三角标记。
            gray = frame[385:850, 1059:1066].min(axis=2).max(axis=1)
            thumb = np.flatnonzero(gray > 105)
            if len(thumb) >= 25:
                observation['character_scroll'] = (385 + int(thumb[0]), 385 + int(thumb[-1]))
                if thumb[0] <= 9:
                    for y in (524, 730):
                        for x in (442, 614, 785, 955):
                            label = line(frame, (x - 61, y - 17, x + 61, y + 18)).replace(' ', '')
                            if name_on_card := character_name(label):
                                observation['character_buttons'].setdefault(name_on_card, (x, y - 48))
        elif '未满足解锁条件' in line(frame, (810, 509, 1113, 554)):
            controls = self.controls(frame, (770, 590, 1150, 741), ('确定','确认','知道了'))
            observation.update(phase='VENUE_LOCKED', confirm=next(iter(controls.values())) if len(controls) == 1 else None)
        elif '匹配成功' in line(frame, (823, 349, 1105, 414)):
            self._ready_dialog(frame, observation)
        elif '拍卖大亨' in line(frame, (181, 55, 321, 104)):
            self._lobby_screen(frame, observation)
        elif '拍卖大亨' in line(frame, (1319, 677, 1443, 715)) and '赛季委托' in line(frame, (1477, 230, 1600, 269)):
            observation['phase'] = 'AUCTION_HUB'
        if observation['phase'] == 'UNCERTAIN' and self._center_matching(frame):
            return {'phase':'MATCHING'}
        return observation

    def _read_result(self, frame: MatLike, observation: dict[str, Any]) -> dict[str, Any] | None:
        line = self.line
        result_title = line(frame, (756, 186, 1171, 252)).upper().replace(' ', '')
        box_label = line(frame, (438, 473, 610, 510))
        cost_label = line(frame, (653, 473, 809, 510))
        labels_verified = '盲盒价值' in box_label and '获拍者花费' in cost_label
        explicit_unsold = any(text in result_title for text in ('流拍', '无人出价', '无人问津'))
        if (result_title.startswith('BID') and len(result_title) >= 6) or labels_verified or explicit_unsold:
            cost_text = line(frame, (639, 513, 833, 546)).upper().replace(' ', '')
            # BID LOST includes unsold lots. The subtitle sits below BID LOST,
            # and all FOUR non-winning seats move to a narrower layout.
            if explicit_unsold or (labels_verified and (cost_text == 'EMPTY' or amount(cost_text) is None)):
                subtitle = line(frame, (886, 251, 1034, 284)).replace(' ', '')
                if explicit_unsold or subtitle in ('无人问津', '无人出价', '流拍') or cost_text == 'EMPTY':
                    columns = (475, 576, 677, 778)
                    seats = [line(frame, (x-38, 754, x+38, 788)).upper().replace(' ', '') for x in columns]
                    confirmed = (labels_verified and (explicit_unsold or subtitle in ('无人问津', '无人出价', '流拍'))
                                 and cost_text == 'EMPTY' and 'WON' not in result_title
                                 and line(frame, (510, 612, 743, 646)).upper().replace(' ', '') == 'EMPTY'
                                 and seats == ['1P', '2P', '3P', '4P'])
                    amounts = {seat: self._signed_amount(line(frame, (x-50, 790, x+50, 827)))
                               for seat, x in zip(seats, columns)} if confirmed else {}
                    point = self.settlement_next_point(frame) if confirmed else None
                    observation.update(phase='SETTLEMENT', next=point is not None, settlement_next_point=point)
                    observation['settlement'] = dict(
                        sold=False, won=False, personal_net=amounts.get('1P'), winner_net=None, winner_total_cost=None,
                        other_net_by_seat=amounts, box_value=amount(line(frame, (424, 513, 619, 546))))
                    return observation
            observation['phase'] = 'SETTLEMENT'
            winner_net = self._signed_amount(line(frame, (453, 610, 804, 649)))
            players = [line(frame, (x, 752, x + 73, 786)).upper().replace(' ', '') for x in (450, 595, 734)]
            others = {player: self._signed_amount(line(frame, (x, 790, x + 119, 827)))
                      for player, x in zip(players, (431, 572, 713))
                      if player in {'1P', '2P', '3P', '4P'} and players.count(player) == 1}
            cost = amount(cost_text)
            won = None
            if cost is not None and cost > 0:
                if '1P' in others and 'WON' not in result_title:
                    won = False
                elif '1P' not in players and ('WON' in result_title or set(others) == {'2P', '3P', '4P'}):
                    won = True
            own = winner_net if won else others.get('1P') if won is False else None
            box_value = amount(line(frame, (424, 513, 619, 546)))
            observation['settlement'] = {
                'box_value': box_value,
                'winner_total_cost': cost,
                'winner_net': winner_net, 'personal_net': own, 'won': won, 'other_net_by_seat': others,
            }
            # 标准结算页只给总花费，单独的成交支出在更早的成交横幅上。
            if (not labels_verified and cost and box_value and own is not None
                    and (price := self.read_settlement_price(frame)) and price <= cost):
                observation['settlement']['hammer_price'] = price
            point = None
            if labels_verified:
                point = self.settlement_next_point(frame)
            observation['next'] = point is not None
            observation['settlement_next_point'] = point
            if (point and len(others) == 3 and all(n is None for n in others.values())
                    and all(np.count_nonzero(frame[790:827, x:x + 119].max(axis=2) > 80) < 8
                            for x in (431, 572, 713))):
                observation['revealed_cells_while_animating'] = read_settlement_board(crop_box(frame))['occupied_cells']
            return observation

        return None

    def settlement_next_point(self, frame: MatLike) -> tuple[int, int] | None:
        # 先按单行读，避免文字检测将「下一步」拆成两个词。
        x, y, right, bottom = (904, 892, 1016, 943)
        if self.line(frame, (x, y, right, bottom)).replace(' ', '') == '下一步':
            ys, xs = np.nonzero(frame[y:bottom, x:right].min(axis=2) > 160)
            if len(xs) >= 80 and 34 <= np.ptp(xs) <= 95 and 12 <= np.ptp(ys) <= 32:
                return x + int(xs.min() + xs.max()) // 2, y + int(ys.min() + ys.max()) // 2
        return self.controls(frame, (866, 877, 1054, 950), ('下一步',)).get('下一步')

    def _ready_dialog(self, frame: MatLike, observation: dict[str, Any]) -> None:
        line = self.line
        buttons = self.controls(frame, (640, 690, 1320, 920), ('拒绝', '准备', '已准备', '取消准备'))
        point = buttons.get('准备')
        ready = (point and '已准备' not in buttons and '取消准备' not in buttons and '拒绝' in buttons
                 and point[0] > buttons['拒绝'][0] and abs(point[1] - buttons['拒绝'][1]) < 18)
        observation['phase'] = 'MATCH_READY' if ready else 'WAITING_FOR_START'
        observation['ready_point'] = point if ready else None
        observation['reject_point'] = buttons.get('拒绝') if ready else None
        venue = line(frame, (862, 471, 1060, 518)).replace(' ', '')
        observation['ready_venue'] = venue if venue in VENUES else None

    def _lobby_screen(self, frame: MatLike, observation: dict[str, Any]) -> None:
        line = self.line
        button = line(frame, (1667, 1036, 1800, 1085))
        if '匹配' in button or button.strip() == '取消':
            observation['phase'] = 'MATCHING' if any(word in button for word in ('匹配中', '正在匹配', '取消')) else 'LOBBY'
            self._read_lobby(frame, observation)
            skill = line(frame, (1710, 775, 1867, 816)).replace(' ', '')
            name = next((name for name, title in SKILLS.items() if title == skill), None)
            observation['character'] = {'skill': skill if name else None, 'name': name, 'name_source': 'skill' if name else None}

    def _read_lobby(self, frame: MatLike, observation: dict[str, Any]) -> None:
        fees, buttons, locked, highlights = {}, {}, [], []
        recommended = {}
        for venue, x in zip(VENUES, VENUE_X):
            labels = self.controls(frame, (x - 132, 592, x + 132, 669), VENUES)
            if set(labels) == {venue}:
                buttons[venue] = labels[venue]
                fee_label = self.line(frame, (x - 70, 674, x + 69, 719)).replace(' ', '')
                if fee_label == '入场费':
                    charge = amount(self.line(frame, (x - 2 if x == 492 else x - 75, 724, x + 101, 767)))
                    if charge is not None:
                        fees[venue] = charge
                elif fee_label.upper() == 'LOCKED' or '未解锁' in fee_label:
                    locked.append(venue)
                if self.read_bankroll and venue in fees:
                    label = self.line(frame, (x - 82, 774, x + 82, 813)).replace(' ', '')
                    if label == '推荐本金':
                        budget = amount(self.line(frame, (x - 45, 821, x + 127, 872)))
                        if budget:
                            recommended[venue] = budget
            band = cv2.cvtColor(frame[311:330, x - 160:x + 160], cv2.COLOR_RGB2HSV)
            yellow = (band[:, :, 0] >= 14) & (band[:, :, 0] <= 96) & (band[:, :, 1] > 160) & (band[:, :, 2] > 150)
            if np.count_nonzero(yellow) > 320:
                highlights.append(venue)
        selected = highlights[0] if len(highlights) == 1 and highlights[0] in buttons else None
        top_wallet = amount(self.line(frame, (1560, 62, 1702, 106)))
        fee = None
        if top_wallet is not None and selected in fees:
            # The currency symbol may OCR as 9, or one digit in a long fee may be clipped.
            # Both numbers must agree with independent displays on the same frame.
            for rect in ((1315, 1036, 1622, 1090), (1360, 1036, 1597, 1089),
                         (1380, 1040, 1595, 1084), (1320, 987, 1610, 1065)):
                shown, charge = lobby_amounts(self.line(frame, rect))
                if shown == top_wallet and charge == fees[selected]:
                    fee = charge
                    break
        match_point = self.controls(frame, (1667, 1036, 1800, 1085), ('匹配',)).get('匹配') if observation['phase'] == 'LOBBY' else None
        observation.update(venue=selected, venue_buttons=buttons, venue_fees=fees, locked_venues=locked,
                           highlighted_venues=highlights, match_point=match_point, match_fee=fee, recommended_bankroll=recommended,
                           lobby_balance=top_wallet if fee is not None else None,
                           entry_fee=fee if selected and fees.get(selected) == fee else None)

    @staticmethod
    def _signed_amount(text: str) -> int | None:
        stripped = text.strip()
        value = amount(stripped.lstrip('＋+−-'))
        return -value if value is not None and stripped.startswith(('-', '−')) else value

    def _read_interrupt(self, frame: MatLike) -> dict[str, Any] | None:
        message = ''.join(self.line(frame, (617, 490, 1305, 570)).split())
        notices = ('房间出现问题', '对局已结束', '匹配已取消', '匹配超时', '匹配失败', '网络连接异常', '网络连接失败',
                   '网络连接中断', '与服务器断开连接', '网络异常', '登录已失效', '其他设备登录',
                   '余额不足', '余额不够', '拍币不足', '竞拍硬币不足', '价格已变化', '价格已变动',
                   '未购买线索', '未选择任何物品', '确认购买', '是否购买', '确认竞拍', '是否竞拍',
                   '确认出价', '是否出价', '确认离开', '确定离开', '是否离开', '是否退出')
        reason = next((item for item in notices if item in message), None)
        if reason is None:
            return None
        acknowledge = ('确定', '确认', '知道了')
        reconnect = ('重新连接', '重连', '重试')
        cancel = ('取消', '留下')
        labels = acknowledge + reconnect + cancel + ('离开', '退出', '购买', '竞拍', '重新匹配', '返回登录', '充值', '返回大厅', '重新登录')
        buttons = self.controls(frame, (615, 596, 1310, 775), labels, modal=True)
        action, allowed = 'acknowledge', ()
        skip_confirm = None
        loot_confirm = None
        if reason == '未购买线索':
            action, allowed = 'skip', cancel
            positive = buttons.get('确认') or buttons.get('确定')
            negative = buttons.get('取消')
            if (re.fullmatch(r'本(?:轮|回合)未购买线索[,，。]?确认跳过[？?]?', message)
                    and len(buttons) == 2 and negative and positive and negative[0] + 70 < positive[0]
                    and abs(negative[1]-positive[1]) < 18):
                skip_confirm = positive
        elif reason == '未选择任何物品':
            action, allowed = 'keep_loot', cancel
            positive = buttons.get('确认') or buttons.get('确定')
            negative = buttons.get('取消')
            if ('转化为竞拍硬币' in message and len(buttons) == 2 and negative and positive
                    and negative[0] + 70 < positive[0] and abs(negative[1]-positive[1]) < 18):
                loot_confirm = positive
        elif reason == '房间出现问题':
            if re.fullmatch(r'房间出现问题[,，、]?双端不一致[。.!！]?', message):
                reason, action, allowed = '房间出现问题，双端不一致', 'room_error', ('确定',)
        elif reason == '对局已结束':
            # An expired settlement has a single centred 确认, not the
            # 确定 button used for a room desync. Never accept requeue here.
            if re.fullmatch(r'对局已结束[。.!！]?', message):
                action, allowed = 'room_error', ('确认',)
        elif reason in ('确认购买','是否购买','确认竞拍','是否竞拍','确认出价','是否出价','确认离开','确定离开','是否离开','是否退出'):
            action, allowed = 'cancel', cancel
        elif reason.startswith(('网络', '与服务器')):
            action, allowed = 'reconnect', reconnect
        elif reason.startswith('匹配') or reason in ('余额不足','余额不够','拍币不足','竞拍硬币不足','价格已变化','价格已变动'):
            allowed = acknowledge
        cancel_choices = action in ('cancel', 'skip', 'keep_loot')
        if not cancel_choices and any(word in message for word in ('支付','扣除','购买','花费','消耗','是否','确认离开')):
            allowed = ()
        eligible = [(name, pt) for name, pt in buttons.items() if name in allowed]
        if action == 'room_error':
            eligible = [(label, (x, y)) for label, (x, y) in eligible if 890 <= x <= 1040 and 620 <= y <= 710]
        if len(eligible) != 1 or (not cancel_choices and len(buttons) != 1):
            eligible = []
        return {'phase':'INTERRUPT', 'notice':reason, 'message':message[:160], 'action':action,
                'ack_label':eligible[0][0] if eligible else None, 'ack':eligible[0][1] if eligible else None,
                'skip_confirm':skip_confirm, 'loot_confirm':loot_confirm}

    def _read_early_confirm(self, frame: MatLike) -> dict[str, Any] | None:
        question = re.sub(r'\s+', '', self.line(frame, (723, 510, 1197, 556))).replace('，', ',')
        if '确认支付' not in question or '抢拍' not in question:
            return None
        payment = re.fullmatch(r'确认支付([0-9,]+)进行抢拍[？?]?', question)
        fee = amount(payment[1]) if payment else None
        buttons = self.controls(frame, (670, 625, 1270, 769), ('确认', '确定', '取消'), modal=True)
        cancel = buttons.get('取消')
        if cancel and not 700 <= cancel[0] <= 940:
            cancel = None
        confirm = buttons.get('确认') or buttons.get('确定')
        if not (len(buttons) == 2 and cancel and confirm and 990 <= confirm[0] <= 1230 and abs(confirm[1] - cancel[1]) < 18):
            confirm = None
        return {'phase': 'EARLY_CONFIRM', 'payment': fee,
                'confirm': confirm if fee and fee > 0 else None, 'cancel': cancel}

    def read_early_confirm(self, rgb: MatLike) -> dict[str, Any] | None:
        frame = normalized_frame(rgb)
        return None if self._read_interrupt(frame) else self._read_early_confirm(frame)

    def _read_final_bid_too_low(self, frame: MatLike) -> dict[str, Any] | None:
        msg = re.sub(r'\s+', '', self.line(frame, (700, 510, 1220, 585))).replace('，', ',')
        if '出价过低' not in msg and '重新出价' not in msg:
            return None
        buttons = self.controls(frame, (710, 610, 1230, 736), ('确定', '确认', '取消', '出价'), modal=True)
        return {
            'phase': 'FINAL_BID_TOO_LOW',
            'message': msg,
            'confirm': (buttons.get('确定') or buttons.get('确认')) if final_rejection_message(msg) and len(buttons)==1 else None,
        }

    def can_inspect_item(self, rgb: MatLike, phase: str, round_id: int,
                         target: tuple[int, int, int, int, str]) -> bool:
        frame = normalized_frame(rgb)
        if (modal_ribbon(frame) or detail_close_visible(frame) or self._read_interrupt(frame)
                or PHASES.get(self.line(frame, (1025, 69, 1202, 115))) != phase):
            return False
        match = re.search(r'第\s*([1-4])\s*回合', self.line(frame, (699, 69, 890, 115)))
        if not match or int(match[1]) != round_id or (amount(self.line(frame, AUCTION_CLOCK)) or 0) < 8:
            return False
        board = read_board(frame, self.templates_path)
        return any(item['kind'] == 'outline' and item_key(item) == target for item in board['items'])

    def _read_auction(self, frame: MatLike, observation: dict[str, Any], *,
                      payment_recheck: bool | int | str | tuple[int, int | None] = False) -> None:
        line = self.line
        phase = observation['phase']
        observation['seconds_left'] = amount(line(frame, AUCTION_CLOCK))
        card_state = None
        if phase in {'CLUE_AUCTION', 'CLUE_PURCHASE'} and payment_recheck != 'early':
            card_state = clue_panel_state(frame)
            confirmed, empty = card_state
            # Early in a phase the previous public card may still carry a green
            # checkmark. Do not turn it into an auction win or a new purchase.
            if (observation['seconds_left'] or 0) >= 10 and (all(empty) or
                    (phase == 'CLUE_AUCTION' and confirmed[0] and all(empty[1:]))):
                observation.update(phase='UNCERTAIN', transition_hint=phase)
                return
        observation['balance'] = amount(line(frame, AUCTION_BALANCE))
        observation['ui_spent'] = self._read_spend(frame)
        if not payment_recheck or payment_recheck == 'early':
            self._read_reference(frame, observation)
        if not payment_recheck:
            if self.read_tiles:
                observation['board'] = read_board(frame, self.templates_path)
            if phase in {'CLUE_PURCHASE', 'PUBLIC_CLUE'}:
                observation['continue_button'] = self._active_text(frame, (1597, 1005, 1712, 1050), '继续')
            rect = {'CLUE_AUCTION': (1390, 1005, 1582, 1055), 'EARLY_STAGE': (1390, 1005, 1582, 1055),
                    'FINAL_AUCTION': (890, 1020, 1010, 1069)}.get(phase, (1238, 1006, 1401, 1054))
            observation['record_button'] = self._active_text(frame, rect, '线索' if phase == 'FINAL_AUCTION' else '已有线索')
        if phase in {'CLUE_PURCHASE', 'CLUE_AUCTION', 'EARLY_STAGE'} and payment_recheck != 'early':
            confirmed, empty = card_state or clue_panel_state(frame)
            if phase != 'CLUE_PURCHASE' and observation['seconds_left'] is not None:
                if any(confirmed) and all(mark or blank for mark, blank in zip(confirmed, empty)):
                    observation['clue_auction_result'] = 'won'
                elif all(empty) and not any(confirmed):
                    observation['clue_auction_result'] = 'empty'
            # The result countdown keeps the auction header after all cards
            # disappear. Skip the slots, but still check the separate rush button.
            if phase == 'CLUE_AUCTION' and observation.get('clue_auction_result') == 'empty':
                observation.update(clue_candidates=[], new_clues=[], leading_clue=None)
            elif phase != 'EARLY_STAGE' or observation.get('clue_auction_result') == 'won':
                slots = None
                if phase == 'CLUE_PURCHASE' and type(payment_recheck) is int:
                    slots = (payment_recheck,)
                elif phase == 'CLUE_AUCTION' and isinstance(payment_recheck, tuple):
                    slots = payment_recheck
                cards = self._read_cards(frame, phase, confirmed, slots=slots,
                                         static_caption=phase == 'CLUE_AUCTION' and not payment_recheck)
                observation['clue_candidates'] = cards
                if not payment_recheck:
                    source = 'personal' if phase == 'CLUE_PURCHASE' else 'auction'
                    observation['new_clues'] = [
                        fact for card in cards if card['confirmed']
                        for fact in confirmed_clue_facts(card['description'], source)
                    ]
        if phase in {'CLUE_PURCHASE', 'CLUE_AUCTION'} and payment_recheck != 'early':
            quota = line(frame, (1380, 934, 1610, 978)) if phase == 'CLUE_PURCHASE' else ''
            purchases = re.search(r'(\d+)\s*[/／]\s*(\d+)', quota)
            if purchases:
                observation['remaining_purchases'] = int(purchases[2]) - int(purchases[1])
                observation['uncharged_first_round'] = int(purchases[1]) == 0
            if phase == 'CLUE_AUCTION' and observation.get('clue_auction_result') != 'empty':
                own = next((index for index, offset in enumerate(CARD_OFFSETS, 1)
                            if self._clue_ownership(frame, offset)[0]), None)
                observation['leading_clue'] = own
        if phase == 'PUBLIC_CLUE' and not payment_recheck:
            text = ''.join(self.lines(frame, (1352, 280, 1797, 373)))
            observation['new_clues'] = confirmed_clue_facts(text, 'public')
            observation['public_clue'] = text
        if phase == 'FINAL_AUCTION':
            observation['final_auction'] = self._read_final(frame)
        elif phase == 'EARLY_STAGE':
            observation['early_stage'] = self._read_early_stage(frame)
        elif observation['round'] and observation['round'] >= 2 and (not payment_recheck or payment_recheck == 'early'):
            button = frame[1016:1070, 903:1086]
            active = (button.min(axis=2) > 195).sum() > 350
            if active and '提前竞拍' in line(frame, (902, 1020, 1083, 1069)):
                fee = amount(line(frame, (653, 1017, 808, 1068)))
                observation['early_auction'] = {'available': fee is not None and fee > 0, 'fee': fee, 'starting_bid': None}

    def _read_reference(self, frame: MatLike, observation: dict[str, Any]) -> None:
        spans = reference_strip(frame)
        if spans is None:
            return
        text = self.line(frame, (spans[0][0], 200, spans[1][1], 243))
        bounds = re.split(r'[~～—–-]', text)
        values = []
        for index, (start, end, digits) in enumerate(spans):
            value = amount(bounds[index]) if len(bounds) == 2 else None
            if value is None or len(str(value)) != digits:
                value = amount(self.line(frame, (start, 200, end, 243)))
            if value is None or len(str(value)) != digits:
                return
            values.append(value)
        low, high = values
        if 0 < low <= high:
            observation['ui_reference'] = {'low': low, 'high': high}

    def _read_early_stage(self, frame: MatLike) -> dict[str, Any]:
        seats = []
        for seat, y in enumerate((201, 371, 541, 713), 1):
            red, green, blue = cv2.split(frame[y - 17:y + 17, 180:219])
            if np.count_nonzero((red > 195) & (green > 145) & (blue < 100)) >= 180:
                seats.append(seat)
        seat = seats[0] if len(seats) == 1 else None
        restricted = '仅抢拍者可查看' in self.line(frame, (1370, 277, 1670, 325)).replace(' ', '')
        initiator = 'other' if restricted or seat in {2, 3, 4} else 'self' if seat == 1 else 'unknown'
        return {'initiator': initiator, 'seat': None if restricted and seat == 1 else seat}

    def _clue_ownership(self, frame: MatLike, offset: int) -> tuple[bool, bool]:
        row_y = 395 + offset
        red = self._red_mask(frame[row_y - 19:row_y + 20, 1350:1633])
        owner = int(red[:, :42].sum()) >= 48
        return owner, not owner and int(red[:, 42:].sum()) >= 48

    def _read_cards(self, frame: MatLike, phase: str, confirmed: list[bool], *,
                    slots: tuple[int, int | None] | tuple[int] | None = None,
                    static_caption: bool = False) -> list[dict[str, Any]]:
        cards = []
        for index, offset in enumerate(CARD_OFFSETS, 1):
            if slots is not None and index not in slots:
                continue
            # A missing sentence stop between observation and payment must not
            # invalidate the very same card. Keep decimals and all clue symbols.
            text = ''.join(self.lines(frame, (1352, 280 + offset, 1797, 373 + offset),
                                      static_caption=static_caption and not confirmed[index - 1])).strip().rstrip('。')
            price_text = self.line(frame, (1448, 425 + offset, 1567, 468 + offset)).strip()
            price = amount(price_text)
            button = self.line(frame, (1629, 425 + offset, 1750, 467 + offset)).replace(' ', '')
            buy = phase == 'CLUE_PURCHASE'
            free_label = buy and button in {'免费', '免费领取', '免费购买'}
            conflicting_fee = free_label and price not in (0, None)
            free = buy and (price_text == '免费' or (free_label and not conflicting_fee))
            if free:
                price = 0
            row_y = 395 + offset
            bidders = frame[row_y - 19:row_y + 20, 1350:1633]
            owner, trailing = self._clue_ownership(frame, offset) if not buy else (False, False)
            white = self._white_text(frame, (1615, 427 + offset, 1765, 462 + offset))
            badge = cv2.cvtColor(bidders[:, :42], cv2.COLOR_RGB2HSV)
            has_leader = int(((badge[:, :, 1] > 145) & (badge[:, :, 2] > 138)).sum()) >= 65
            leading_bid = self._white_amount(frame, (1395, row_y - 14, 1487, row_y + 14)) if has_leader else None
            opening = price if not has_leader else price - leading_bid if price is not None and leading_bid is not None and price > leading_bid else None
            # Description OCR may fail on stylized clue text while the price and active
            # action button are still readable. Keep the card actionable in that case;
            # the advisor can rank it with a neutral information score and refer to its slot.
            cards.append({'slot': index, 'description': text, 'price' if buy else 'next_bid': price,
                          'available': bool(not confirmed[index - 1] and not conflicting_fee and price is not None and white
                                            and (button in {'购买', '购买线索', '领取', '免费领取', '免费', '免费购买'}
                                                 if buy else '竞价' in button)),
                          'confirmed': confirmed[index - 1],
                          'status': button, 'free_claim': free, 'leading_self': owner and not buy, 'outbid_self': trailing and not buy,
                          'leading_bid': leading_bid if not buy else None, 'opening_price': opening if not buy else None})
        return cards

    def _read_spend(self, frame: MatLike) -> int | None:
        # The centered label, coin and amount move left as the amount grows.
        header = self.line(frame, (1300, 194, 1742, 239)).replace(' ', '')
        if not header.startswith('本局投入'):
            return None
        labeled = amount(header.removeprefix('本局投入'))
        if labeled is None:
            return None
        hsv = cv2.cvtColor(frame[195:237, 1360:1580], cv2.COLOR_RGB2HSV)
        blue = cv2.inRange(hsv, (80, 62, 48), (140, 255, 255))
        components = cv2.connectedComponentsWithStats(blue)[2][1:]
        coins = [1360 + int(x + w) for x, _, w, h, area in components
                 if 22 <= w <= 40 and 22 <= h <= 40 and area >= 240]
        if len(coins) != 1:
            return None
        digits = amount(self.line(frame, (coins[0], 194, 1742, 239)))
        return labeled if digits == labeled else None

    @staticmethod
    def _final_self_badge(frame: MatLike, offset: int) -> bool:
        # The local seat uses a white head and shoulders between two red arcs.
        # A rank-change animation may temporarily remove this entire badge.
        badge = frame[300 + offset:344 + offset, 1728:1806]
        red = ScreenReader._red_mask(badge)
        white = badge.min(axis=2) > 180
        return (red[5:38, 7:22].sum() >= 55 and red[5:38, 33:49].sum() >= 55
                and white[5:19, 21:35].sum() >= 70 and white[21:35, 18:38].sum() >= 80)

    def _moving_bidder(self, frame, quote, amounts):
        # 名次交换时整行随人形移动。仅在同一行内部搜索，不跨行借用数字。
        offsets = (0, 106, 213, 320)
        hits = [(row, off + shift) for row, off in enumerate(offsets)
                for shift in range(-44, 45, 4) if self._final_self_badge(frame, off + shift)]
        if len(hits) < 2 or hits[-1][1] - hits[0][1] != 4 * (len(hits) - 1):
            return None
        row, dy = hits[len(hits)//2]
        price = amount(self.line(frame, (1548, 298 + dy, 1727, 345 + dy)))
        label, highest = quote['submit_label'], quote['highest_bid']
        if (price is None or highest is None or price > highest or amounts[row] not in (None, price)
                or label not in ('已领先', '请提高出价', '确认出价')
                or (label == '已领先') != (row == 0 and price > 0)):
            return None
        return row, price

    def _read_final(self, frame: MatLike, *, fixed_only=False) -> dict[str, Any]:
        quote = self._read_final_quote(frame, fixed_only=fixed_only)
        amounts = [quote['highest_bid']]
        me = []
        for offset in (0, 106, 213, 320):
            if offset:
                amounts.append(amount(self.line(frame, (1548, 298 + offset, 1727, 345 + offset))))
            me.append(bool(self._final_self_badge(frame, offset)))
        highest = quote['highest_bid']
        if not any(me) and highest is not None:
            moving = self._moving_bidder(frame, quote, amounts)
            if moving is not None:
                row, price = moving
                me[row], amounts[row] = True, price
        if highest is not None and any(value is not None and value > highest for value in amounts[1:]):
            highest = None
            quote.update(highest_bid=None, minimum_bid=None)
        owned_row = me.index(True) if sum(me) == 1 else None
        large = self.line(frame, FINAL_RAISE_LARGE).strip()
        return quote | {'own_bid': amounts[owned_row] if owned_row is not None else None,
                        'bid_ranking': [{'rank': rank, 'amount': value, 'self': is_me if owned_row is not None else None}
                                        for rank, (value, is_me) in enumerate(zip(amounts, me), 1)],
                        'large_step': amount(large.lstrip('+＋ ')) if large.startswith(('+', '＋')) else None,
                        'small_raise_button': self._white_text(frame, FINAL_RAISE_SMALL),
                        'large_raise_button': self._white_text(frame, FINAL_RAISE_LARGE),
                        'lower_button': self._white_text(frame, FINAL_LOWER),
                        'is_leading': True if '已领先' in quote['submit_label'] else (
                            owned_row == 0 and highest > 0 if owned_row is not None and highest is not None else None)}

    @staticmethod
    def _leader_amount_rect(frame: MatLike) -> tuple[int, int, int, int]:
        """换榜时第一行缩小并上移。按该行硬币重定位，排除紧邻金额的席位号。"""
        normal = (1548, 298, 1727, 345)
        hsv = cv2.cvtColor(frame[282:359, 1492:1552], cv2.COLOR_RGB2HSV)
        mask = cv2.inRange(hsv, (80, 62, 48), (140, 255, 255))
        anchors = [(1492 + int(x + w // 2), 282 + int(y + h // 2)) for x,y,w,h,area
                   in cv2.connectedComponentsWithStats(mask)[2][1:]
                   if 25 <= w <= 34 and 25 <= h <= 34 and abs(w-h) <= 3 and area >= 240]
        if len(anchors) != 1:
            return normal
        x, y = anchors[0]
        if not (1518 <= x <= 1532 and 309 <= y < 320):
            return normal
        # 动画缩小到约九成。右边界收在金额底板内，与 4P 徽记留出空隙。
        return x + 20, y - 24, x + 183, y + 23

    def _read_remaining_bids(self, frame: MatLike) -> int | None:
        # After bid five the game replaces the counter with a wider red sentence.
        # Never equate an unreadable or fading counter with an accepted bid.
        wide = (1286, 934, 1683, 976)
        strip = frame[934:976, 1286:1683]
        if strip.size and cv2.countNonZero(cv2.inRange(strip, (175, 0, 0), (255, 123, 123))) > 300:
            text = self.line(frame, wide).replace(' ', '')
            return 0 if re.fullmatch(r'出价次数耗尽[，,]?已无法出价[。!！]?', text) else None
        count_text = self.line(frame, (1371, 936, 1610, 977)).replace(' ', '')
        count = re.search(r'(?:可出价次数|剩余(?:竞价|竞拍|出价)?(?:次数|机会)?)[:：]?([0-5])(?:[/／]5)?(?:次)?$', count_text)
        return int(count[1]) if count else None

    def _read_final_quote(self, frame: MatLike, *, fixed_only=False) -> dict[str, Any]:
        highest = amount(self.line(frame, self._leader_amount_rect(frame)))
        step_text = self.line(frame, FINAL_RAISE_SMALL)
        step = amount(step_text.lstrip('+＋ ')) if step_text.startswith(('+', '＋')) else None
        remaining = self._read_remaining_bids(frame)
        # A simultaneous bid can replace the counter with a black toast for
        # over three seconds. Keep the OCR count missing, including on failure.
        rejected = remaining is None and bool(re.fullmatch(
            r'出价失败[，,]出价需高于当前价格[。!！]?',
            self.line(frame, (1327, 937, 1638, 976)).replace(' ', '')))
        label = self.line(frame, FINAL_SUBMIT_BUTTON).replace(' ', '')
        draft = re.fullmatch(r'我的出价[:：]([\d,，]+)', self.line(frame, (1324, 695, 1800, 757)).replace(' ', ''))
        pending = amount(draft[1]) if draft else None
        # At opening the bid increment can be smaller than the starting quote.
        # Use the displayed draft as the actionable quote and confirm its exact amount.
        minimum = pending if highest == 0 else highest + step if highest is not None and step else None
        return {'highest_bid': highest, 'step': step, 'minimum_bid': minimum if minimum and minimum > 0 else None,
                'pending_bid': pending, 'submit_label': label,
                'minimum_button': not fixed_only and self._active_text(frame, FINAL_MINIMUM_BUTTON, '最低出价'),
                'confirm_button': label == '确认出价' and self._white_text(frame, FINAL_SUBMIT_BUTTON),
                'remaining_bids': remaining, 'price_rejected': rejected}

    def read_final_submission(self, rgb: MatLike, *, fixed_only=False, check_minimum=False) -> dict[str, Any] | None:
        """点击前复读终拍控件、当前榜首和余额。"""
        frame = normalized_frame(rgb)
        if modal_ribbon(frame) or self._read_interrupt(frame):
            return None
        labels = [self.line(frame, (1025, 69, 1202, 115)).replace(' ', '')]
        if PHASES.get(labels[0]) != 'FINAL_AUCTION':
            if ('记录' in self.line(frame, (1097, 74, 1205, 116))
                    and '表格' in self.line(frame, (1330, 74, 1442, 116))):
                return None
            labels.append(self.line(frame, (699, 69, 890, 115)).replace(' ', ''))
        if not any(PHASES.get(label) == 'FINAL_AUCTION' for label in labels):
            return None
        if self._fading_auction(frame):
            return None
        quote = self._read_final(frame, fixed_only=fixed_only)
        if fixed_only and check_minimum:
            quote['minimum_button'] = self._active_text(frame, FINAL_MINIMUM_BUTTON, '最低出价')
        if not fixed_only:
            self._read_reference(frame, quote)
            quote['ui_spent'] = self._read_spend(frame)
        return quote | {'balance': amount(self.line(frame, AUCTION_BALANCE)),
                        'seconds_left': amount(self.line(frame, AUCTION_CLOCK))}

    def read_continue_seconds(self, rgb: MatLike, phase: str, round_id: int | None) -> int | None:
        """继续和终拍确认有重叠，点击前核对阶段、轮次、按钮文字及倒计时。"""
        frame = normalized_frame(rgb)
        if modal_ribbon(frame) or self._read_interrupt(frame):
            return None
        label = self.line(frame, (1025, 69, 1202, 115)).replace(' ', '')
        round_label = self.line(frame, (699, 69, 890, 115)).replace(' ', '')
        if (phase not in {'PUBLIC_CLUE', 'CLUE_PURCHASE'} or PHASES.get(label) != phase
                or f'第{round_id}回合' not in round_label
                or not self._active_text(frame, (1597, 1005, 1712, 1050), '继续')):
            return None
        return amount(self.line(frame, AUCTION_CLOCK))

    @staticmethod
    def _red_mask(patch: MatLike) -> MatLike:
        r, g, b = cv2.split(patch)
        return (r > 185) & (g < 84) & (b < 85)

    @staticmethod
    def _white_text(frame: MatLike, rect: tuple[int, int, int, int]) -> bool:
        x1, y1, x2, y2 = rect
        return bool((frame[y1:y2, x1:x2].min(axis=2) > 160).sum() > 65)

    def _active_text(self, frame: MatLike, rect: tuple[int, int, int, int], word: str) -> bool:
        return self._white_text(frame, rect) and word in self.line(frame, rect).replace(' ', '')

    def _white_amount(self, frame: MatLike, rect: tuple[int, int, int, int]) -> int | None:
        x1, y1, x2, y2 = rect
        gray = np.where(frame[y1:y2, x1:x2].min(axis=2) > 175, 255, 0).astype(np.uint8)
        return amount(self.ocr.run_ocr_single_line(cv2.cvtColor(gray, cv2.COLOR_GRAY2RGB)))

    def _read_loot(self, frame: MatLike) -> list[dict[str, Any]]:
        """沿用贝果在格子左上角比对角标的做法，忽略藏品插画和背景品质色。"""
        badges = templates(self.templates_path.parent / 'loot-badges')
        items = []
        for row, y in enumerate((483, 630), 1):
            for col, x in enumerate((524, 655, 786, 917, 1048, 1179, 1310), 1):
                crop = frame[y - 16:y + 16, x - 17:x + 17]
                mask = np.where(crop.min(axis=2) > 190, 255, 0).astype(np.uint8)
                if not badges or cv2.countNonZero(mask) < 30:
                    continue
                ranked = sorted(((float(cv2.matchTemplate(mask, badge, cv2.TM_CCOEFF_NORMED).max()), name)
                                 for name, badge in badges.items()), reverse=True)
                best, name = ranked[0]
                diamond = name == 'diamond' and best >= 0.78 and (len(ranked) == 1 or best - ranked[1][0] >= 0.1)
                center = frame[y + 1:y + 10, x + 77:x + 90]
                selected = np.mean(center.max(axis=2) > 98) > 0.28
                items.append({'row': row, 'col': col, 'diamond': diamond, 'selected': bool(selected), 'point': (x + 48, y + 47)})
        return items

    def _read_records(self, frame: MatLike) -> list[dict[str, Any]]:
        lines = self.lines(frame, (1108, 192, 1793, 1043))
        # 一条记录会换行，把续行拼回其明确标记的来源。
        records: list[tuple[str, str]] = []
        prefixes = {'公共线索': 'public', '竞拍线索': 'auction', '个人线索': 'personal', '抢拍线索': 'early', '提前竞拍线索': 'early',
                    '技能线索': 'skill', '窃取线索': 'skill', '角色线索': 'skill'}
        for text in lines:
            src = next((tag for prefix, tag in prefixes.items() if text.startswith(prefix)), None)
            if src:
                if src == 'skill':
                    body = re.match(r'^(?:技能线索|窃取线索|角色线索)[:：](.+)$', text)
                    if not body:
                        continue
                    text = body[1]
                records.append((src, text))
            elif records and re.match(r'^(?:[\d，,.]|[与和及]?品类信息|[与和及]品类|藏品的|下全部藏品)', text):
                previous_src, previous_text = records[-1]
                records[-1] = (previous_src, previous_text + text)
        return [stat for src, text in records for stat in confirmed_clue_facts(text, src)]

    def _read_table(self, frame: MatLike) -> list[dict[str, Any]]:
        icons = templates(self.templates_path.parent / 'table-glyphs')
        if len(icons) < 2:
            return []
        facts = []
        for y in range(361, 969, 68):
            mask = table_icon(frame[y - 29:y + 29, 1058:1128])
            if mask is None:
                continue
            ranked = sorted(((float(np.mean(mask == icon)), name) for name, icon in icons.items()), reverse=True)
            score, name = ranked[0]
            if score < 0.84 or score - ranked[1][0] < 0.08:
                continue
            for metric, unit, (x1, x2) in (
                ('count', 'item', (1153, 1235)), ('total_value', 'coin', (1325, 1457)),
                ('avg_per_item', 'coin/item', (1512, 1638)), ('total_cells', 'cell', (1660, 1783)),
            ):
                crop = frame[y - 22:y + 22, x1:x2]
                white = np.where(crop.min(axis=2) > 155, 255, 0).astype(np.uint8)
                text = self.ocr.run_ocr_single_line(cv2.cvtColor(white, cv2.COLOR_GRAY2RGB))
                parsed = table_number(text)
                if not parsed:
                    continue
                value, error = parsed
                if unit in ('item', 'cell') and (error or value > 120):
                    continue
                facts.append({'id': f'category:{name}:{metric}', 'scope': 'category', 'qualifier': name,
                              'source': 'table', 'metric': metric, 'value': value, 'unit': unit, 'error': error})
        return facts
