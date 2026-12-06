"""与本地 zzz-auction-predictor 双向通信客户端（高可信采信推送 + 实时智能决策拉取）。

设计原则：
1. 仅访问本机 127.0.0.1，标准库 urllib 实现，零额外三方依赖。
2. `push_async`: 独立守护线程异步推送采信锚点，按服务端 `recommended_interval_sec` 自适应伸缩频率。
3. `request_decision`: 决策节点（线索购买 / 线索抢拍 / 终局竞拍）同步拉取结构化决策（超时 0.85s），
   可附带 1280x720 压缩 JPEG 帧，使预测器即使在游戏处于后台遮挡态也能完成完整 12×10 盘面+349图鉴解析。
4. 预测器离线或超时时静默返回 None，由一条龙平滑降级至 ref_min 保底策略，绝不中断挂机。
"""

from __future__ import annotations

import base64
import json
import threading
import time
import urllib.request
from typing import Any

import cv2
import numpy as np

DEFAULT_BASE_URL = "http://127.0.0.1:8765"
DEFAULT_BRIDGE_URL = f"{DEFAULT_BASE_URL}/api/bridge/onedragon"


def encode_frame_jpeg_b64(screen_rgb: np.ndarray | None, quality: int = 78) -> str | None:
    """将 OneDragon 的 RGB 截屏压缩为 1280×720 JPEG Base64（约 55~75KB，耗时 < 3ms）。"""
    if screen_rgb is None or screen_rgb.size == 0:
        return None
    try:
        h, w = screen_rgb.shape[:2]
        if w != 1280 or h != 720:
            resized = cv2.resize(screen_rgb, (1280, 720), interpolation=cv2.INTER_AREA)
        else:
            resized = screen_rgb
        bgr = cv2.cvtColor(resized, cv2.COLOR_RGB2BGR)
        ok, buf = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
        if not ok:
            return None
        return base64.b64encode(buf.tobytes()).decode("ascii")
    except Exception:
        return None


class PredictorBridgeClient:
    """轻量双向 HTTP 桥接客户端：支持自适应采信频率 + 同步决策拉取 + 后台画面透传。"""

    def __init__(self, base_url: str = DEFAULT_BASE_URL, min_interval_sec: float = 0.8) -> None:
        cleaned = base_url.rstrip("/")
        if cleaned.endswith("/api/bridge/onedragon"):
            self.url = cleaned
            self.base_url = cleaned[: -len("/api/bridge/onedragon")]
        else:
            self.base_url = cleaned
            self.url = f"{cleaned}/api/bridge/onedragon"
        self.health_url = f"{self.base_url}/api/bridge/health"
        self.min_interval_sec = min_interval_sec
        self.last_trust_demand_pct: float = 35.0
        self.last_decision: dict[str, Any] | None = None
        self.last_rtt_ms: float = 0.0
        self.is_online: bool = False
        self._last_sent_ts: float = 0.0
        self._inflight: bool = False

    def apply_server_feedback(self, data: dict[str, Any]) -> None:
        """按 Predictor 返回的 recommended_interval_sec 动态伸缩采信推送频率（0.25s~3.0s）。"""
        self.is_online = True
        rec = data.get("recommended_interval_sec")
        if rec is not None:
            try:
                self.min_interval_sec = max(0.25, min(3.0, float(rec)))
            except (TypeError, ValueError):
                pass
        dem = data.get("trust_demand_pct")
        if dem is not None:
            try:
                self.last_trust_demand_pct = float(dem)
            except (TypeError, ValueError):
                pass
        dec = data.get("decision")
        if isinstance(dec, dict):
            self.last_decision = dec

    def check_health(self, timeout_sec: float = 0.25) -> dict[str, Any] | None:
        """快速探活本地预测器服务端，返回服务状态或 None。"""
        try:
            req = urllib.request.Request(self.health_url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                if raw:
                    data = json.loads(raw)
                    self.is_online = bool(data.get("ok"))
                    return data
        except Exception:
            self.is_online = False
        return None

    def request_decision(
        self,
        payload: dict[str, Any],
        *,
        screen_rgb: np.ndarray | None = None,
        timeout_sec: float = 0.85,
    ) -> dict[str, Any] | None:
        """同步推送采信数据（含可选截屏）并立即获取预测器决策 JSON。"""
        req_payload = dict(payload)
        req_payload["request_decision"] = True
        if screen_rgb is not None:
            b64 = encode_frame_jpeg_b64(screen_rgb)
            if b64:
                req_payload["frame_jpeg_b64"] = b64
        body = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
        t0 = time.perf_counter()
        try:
            req = urllib.request.Request(
                self.url,
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                self.last_rtt_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                if raw:
                    data = json.loads(raw)
                    self.apply_server_feedback(data)
                    self._last_sent_ts = time.monotonic()
                    dec = data.get("decision")
                    return dec if isinstance(dec, dict) else None
        except Exception:
            self.last_rtt_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            self.is_online = False
        return None

    def push_async(
        self,
        payload: dict[str, Any],
        *,
        screen_rgb: np.ndarray | None = None,
        force: bool = False,
    ) -> None:
        """非阻塞异步推送采信锚点（结算强制发送可携带截屏供预测器解析 12×10 复盘盘面）。"""
        now = time.monotonic()
        if not force and (self._inflight or (now - self._last_sent_ts < self.min_interval_sec)):
            return
        self._last_sent_ts = now
        self._inflight = True
        req_payload = dict(payload)
        if screen_rgb is not None:
            b64 = encode_frame_jpeg_b64(screen_rgb)
            if b64:
                req_payload["frame_jpeg_b64"] = b64
        body = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")

        def _worker() -> None:
            try:
                req = urllib.request.Request(
                    self.url,
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=0.6 if force else 0.3) as resp:
                    raw = resp.read().decode("utf-8", errors="ignore")
                    if raw:
                        self.apply_server_feedback(json.loads(raw))
            except Exception:
                self.is_online = False
            finally:
                self._inflight = False

        threading.Thread(target=_worker, daemon=True).start()
