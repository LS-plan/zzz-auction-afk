from __future__ import annotations

import json
from datetime import datetime
from typing import TYPE_CHECKING

from one_dragon.base.operation.application.application_config import ApplicationConfig
from one_dragon.base.operation.application.application_factory import (
    ApplicationFactory,
)
from one_dragon.base.operation.application_base import Application
from one_dragon.utils.log_utils import log

from . import const
from .app import AuctionAfkApp
from .config import AuctionAfkConfig

if TYPE_CHECKING:
    from zzz_od.context.zzz_context import ZContext


class AuctionAfkFactory(ApplicationFactory):
    """拍卖大亨挂机助手应用工厂。"""

    def __init__(self, ctx: ZContext) -> None:
        """初始化插件工厂。

        Args:
            ctx: 绝区零运行上下文。
        """
        ApplicationFactory.__init__(self, const)
        self.ctx: ZContext = ctx

    def create_application(self, instance_idx: int, group_id: str) -> Application:
        """创建拍卖大亨挂机应用实例。

        Args:
            instance_idx: 账号实例下标。
            group_id: 应用组 ID。

        Returns:
            原生挂机或分场领拍应用实例。
        """
        config = self.create_config(instance_idx, group_id)
        if config.strategy == "venue_pilot":
            from .pilot.app import AuctionAdvisorApp
            from .pilot.profile import instance_dir

            return AuctionAdvisorApp(
                self.ctx, instance_dir(self.data_dir, instance_idx), config.predictor_dir
            )
        return AuctionAfkApp(
            ctx=self.ctx,
            config=config,
            stats_writer=self.append_match_stat,
        )

    def create_config(self, instance_idx: int, group_id: str) -> ApplicationConfig:
        """创建插件配置对象。

        Args:
            instance_idx: 账号实例下标。
            group_id: 应用组 ID。

        Returns:
            AuctionAfkConfig 实例。
        """
        return AuctionAfkConfig(instance_idx=instance_idx, group_id=group_id)

    def append_match_stat(
        self,
        strategy: str,
        arena: str,
        won: bool,
        dividend_triggered: bool,
        net_delta: int,
    ) -> None:
        """向插件独立数据目录 plugin_data/auction_afk/stats.json 追加单局收益统计。

        Args:
            strategy: 本局使用的策略标识。
            arena: 本局所在场次。
            won: 是否成功获拍。
            dividend_triggered: 未获拍时是否触发 25% 败方亏损分红（焉知非福）。
            net_delta: 本局结算净盈亏硬币数。
        """
        stats_path = self.data_dir / "stats.json"
        payload: dict[str, object] = {
            "total_matches": 0,
            "total_wins": 0,
            "total_dividend_hits": 0,
            "cumulative_profit": 0,
            "recent": [],
        }
        try:
            if stats_path.exists():
                loaded = json.loads(stats_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    payload.update(loaded)
            payload["total_matches"] = int(payload.get("total_matches", 0)) + 1
            if won:
                payload["total_wins"] = int(payload.get("total_wins", 0)) + 1
            if dividend_triggered:
                payload["total_dividend_hits"] = (
                    int(payload.get("total_dividend_hits", 0)) + 1
                )
            payload["cumulative_profit"] = (
                int(payload.get("cumulative_profit", 0)) + int(net_delta)
            )
            recent = list(payload.get("recent", []))
            recent.insert(
                0,
                {
                    "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "strategy": strategy,
                    "arena": arena,
                    "won": won,
                    "dividend": dividend_triggered,
                    "net_delta": int(net_delta),
                },
            )
            payload["recent"] = recent[:50]
            stats_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            log.error("写入拍卖挂机统计文件失败", exc_info=True)
