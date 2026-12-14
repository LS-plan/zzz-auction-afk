from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QObject, Qt, QUrl, Signal, Slot
from PySide6.QtQml import QQmlComponent, qmlContext, qmlEngine
from PySide6.QtQuick import QQuickItem
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from one_dragon.utils.i18_utils import get_default_lang, gt
from one_dragon.utils.log_utils import log


EN_TEXT = {
    '当前估值': 'Current valuation',
    '下限': 'Lower bound',
    '均值': 'Mean',
    '预测箱值': 'Predicted value',
    '上限': 'Upper bound',
    '出价上限': 'Bid cap',
    '界面参考估值': 'Game reference',
    '图鉴估值': 'Catalog estimate',
    '混合模型': 'Hybrid model',
    '独立估值': 'Independent estimate',
    '已知线索下界': 'Clue-based lower bound',
}


@dataclass(frozen=True, slots=True)
class OverlayEstimate:
    low: int | None
    average: int | None
    high: int | None
    basis: str


def translated(text: str) -> str:
    result = gt(text)
    if result == text and get_default_lang() == 'en':
        return EN_TEXT.get(text, text)
    return result


class ValuationOverlay(QObject):
    """在 Qt 主线程中更新游戏 HUD 的估值卡片。"""

    updated = Signal(bool, object, object)

    def __init__(self) -> None:
        super().__init__()
        self._item: QQuickItem | None = None
        self._qml_failed: bool = False
        self._estimate: OverlayEstimate | None = None
        self._bid_cap: int | None = None
        self.updated.connect(self._update, Qt.ConnectionType.QueuedConnection)

    @classmethod
    def create(cls) -> ValuationOverlay | None:
        app = QCoreApplication.instance()
        if not isinstance(app, QApplication):
            return None
        overlay = cls()
        overlay.moveToThread(app.thread())
        return overlay

    @Slot(bool, object, object)
    def _update(self, show: bool, estimate: OverlayEstimate | None, bid_cap: int | None) -> None:
        if not show:
            if self._item is not None and isValid(self._item):
                self._item.setVisible(False)
                self._item.deleteLater()
            self._item = None
            return

        if self._item is None or not isValid(self._item):
            self._item = self._create_item()
            if self._item is None:
                return
        elif self._estimate == estimate and self._bid_cap == bid_cap:
            return
        self._estimate = estimate
        self._bid_cap = bid_cap
        for name, value in (
            ('lowText', estimate.low if estimate else None),
            ('averageText', estimate.average if estimate else None),
            ('highText', estimate.high if estimate else None),
            ('bidCapText', bid_cap),
        ):
            self._item.setProperty(name, f'{value:,}' if value is not None else '—')
        self._item.setProperty('basisText', translated(estimate.basis) if estimate else '')

    def _create_item(self) -> QQuickItem | None:
        from one_dragon_qt.overlay.overlay_manager import OverlayManager

        manager = OverlayManager.instance()
        if self._qml_failed or manager is None or manager._hud_window is None:
            return None
        hud = manager._hud_window.ensure_created()
        context = qmlContext(hud)
        engine = qmlEngine(hud)
        if context is None or engine is None:
            return None
        log_box = context.objectForName('logBox')
        if not isinstance(log_box, QQuickItem):
            return None
        qml_path = Path(__file__).parent / 'assets' / 'valuation_overlay.qml'
        try:
            qml_data = qml_path.read_bytes()
        except OSError as exc:
            self._qml_failed = True
            log.warning('Auction valuation overlay QML: %s', exc)
            return None
        # 刷新插件后宿主仍复用 HUD 引擎，直接读取文件可避开同路径组件的缓存。
        component = QQmlComponent(engine)
        component.setData(qml_data, QUrl.fromLocalFile(str(qml_path)))
        item = component.createWithInitialProperties({
            'parent': hud.contentItem(),
            'hud': hud,
            'logBox': log_box,
            'titleText': translated('当前估值'),
            'lowLabel': translated('下限'),
            'averageLabel': translated('预测箱值'),
            'highLabel': translated('上限'),
            'bidCapLabel': translated('出价上限'),
        }, context)
        if not isinstance(item, QQuickItem):
            self._qml_failed = True
            log.warning('Auction valuation overlay QML: %s', component.errorString())
            return None
        item.setParent(hud.contentItem())
        return item
