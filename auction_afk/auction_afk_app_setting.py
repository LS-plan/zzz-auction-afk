from __future__ import annotations

from one_dragon_qt.services.app_setting.app_setting_provider import (
    AppSettingProvider,
    SettingType,
)

from .const import APP_ID


class AuctionAfkAppSetting(AppSettingProvider):
    """拍卖大亨挂机助手设置提供者（自动在插件卡片上渲染齿轮按钮）。"""

    app_id = APP_ID
    setting_type = SettingType.FLYOUT

    @staticmethod
    def get_setting_cls() -> type:
        """惰性导入并返回 Flyout 设置视图类。"""
        from .setting_flyout import AuctionAfkSettingFlyout

        return AuctionAfkSettingFlyout
