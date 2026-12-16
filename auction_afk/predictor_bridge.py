"""与本地 zzz-auction-predictor 双向通信客户端（高可信采信推送 + 实时智能决策拉取）。

设计原则：
1. 仅访问本机 127.0.0.1，标准库 urllib 实现，零额外三方依赖。
2. `push_async`: 独立守护线程异步推送采信锚点，按服务端 `recommended_interval_sec` 自适应伸缩频率。
3. `request_decision`: 决策节点（线索购买 / 线索抢拍 / 终局竞拍）同步拉取结构化决策（超时 1.8s，
   请求体携带 `wait_ms=400` 避免服务端阻塞，遇到 `busy=True` 或偶发超时优先复用 3s 内同回合缓存），
   可附带 1280x720 压缩 JPEG 帧，使预测器即使在游戏处于后台遮挡态也能完成完整 12×10 盘面+349图鉴解析。
4. 预测器离线或超时时静默返回 None，由一条龙平滑降级至 ref_min 保底策略，绝不中断挂机。
5. 预测器在线但尚未封测激活时（健康检查 `requires_activation` 或决策接口 403），置位
   `requires_activation`，由插件明确提示用户先激活，而不是误判为离线后悄悄降级。
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any

import cv2
import numpy as np

DEFAULT_BASE_URL = "http://127.0.0.1:8765"
DEFAULT_BRIDGE_URL = f"{DEFAULT_BASE_URL}/api/bridge/onedragon"
ACTIVATION_HINT = (
    "预测器尚未激活：请打开预测器，把界面上的消息码发给开发者换取签名码完成激活；"
    "或在插件设置里改用不依赖预测器的策略"
)


def _is_activation_error(exc: BaseException) -> bool:
    """预测器未激活时受保护接口返回 403 + `{"requires_activation": true}`。"""
    if not isinstance(exc, urllib.error.HTTPError) or exc.code != 403:
        return False
    try:
        body = json.loads(exc.read().decode("utf-8", errors="ignore") or "{}")
    except Exception:
        return False
    return bool(isinstance(body, dict) and body.get("requires_activation"))


def _is_timeout_error(exc: BaseException) -> bool:
    """判断异常是否为瞬时超时（socket.timeout / TimeoutError），绝不等同于预测器离线。"""
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return True
        if reason is not None and "timed out" in str(reason).lower():
            return True
    return "timed out" in str(exc).lower()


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
        self.state_url = f"{self.base_url}/api/state"
        self.telemetry_summary_url = f"{self.base_url}/api/telemetry/summary"
        self.capture_start_url = f"{self.base_url}/api/capture/start"
        self.hud_launch_url = f"{self.base_url}/api/hud/launch"
        self.min_interval_sec = min_interval_sec
        self.last_trust_demand_pct: float = 35.0
        self.last_decision: dict[str, Any] | None = None
        self.last_decision_ts: float = 0.0
        self.last_rtt_ms: float = 0.0
        self._rtt_samples_ms: deque[float] = deque(maxlen=8)
        self._action_overhead_ms: deque[float] = deque(maxlen=8)
        self.last_settlement_info: dict[str, Any] | None = None
        self.last_settlement_hold_ms: int | None = None
        self.is_online: bool = False
        self.requires_activation: bool = False
        self.server_needs_frame: bool | None = None
        self.last_status: str = "idle"
        self.last_busy: bool = False
        self.last_cache_reused: bool = False
        self._consecutive_conn_failures: int = 0
        self._offline_failure_threshold: int = 3
        self._last_sent_ts: float = 0.0
        self._inflight: bool = False
        self._spawned_proc: subprocess.Popen[Any] | None = None

    def _discover_predictor_dir(self, configured_dir: str = "") -> Path | None:
        """定位本地 zzz-auction-predictor 项目根目录。"""
        candidates: list[Path] = []
        if configured_dir:
            candidates.append(Path(configured_dir))
        env_dir = os.environ.get("ZZZ_AUCTION_PREDICTOR_DIR", "").strip()
        if env_dir:
            candidates.append(Path(env_dir))
        candidates.extend(
            [
                Path(r"D:\Documents\data\Projects\zzz-auction-predictor"),
                Path(r"D:\Downloads\QQ Downloads\zzz-auction-predictor\zzz-auction-predictor"),
                Path(r"D:\Downloads\QQ Downloads\zzz-auction-predictor"),
                Path.home() / "Downloads" / "zzz-auction-predictor",
                Path.home() / "zzz-auction-predictor",
            ]
        )
        for cand in candidates:
            if (cand / "src" / "zzz_auction" / "cli.py").is_file():
                return cand
            nested = cand / "zzz-auction-predictor"
            if (nested / "src" / "zzz_auction" / "cli.py").is_file():
                return nested
        return None

    def _discover_predictor_exe(self, configured_dir: str = "") -> Path | None:
        """定位已安装的 v1.0.0 打包版 zzz-auction-server.exe。"""
        candidates: list[Path] = []
        env_exe = os.environ.get("ZZZ_AUCTION_PREDICTOR_EXE", "").strip()
        if env_exe:
            candidates.append(Path(env_exe))
        if configured_dir:
            p = Path(configured_dir)
            candidates.append(p if p.suffix.lower() == ".exe" else p / "zzz-auction-server.exe")
        candidates.extend(
            [
                Path(r"D:\Program Files\ZZZ-Auction-Predictor\zzz-auction-server.exe"),
                Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
                / "ZZZ-Auction-Predictor"
                / "zzz-auction-server.exe",
                Path(os.environ.get("LOCALAPPDATA", ""))
                / "Programs"
                / "ZZZ-Auction-Predictor"
                / "zzz-auction-server.exe",
            ]
        )
        for cand in candidates:
            if cand.is_file():
                return cand
        return None

    def _post_json(self, url: str, payload: dict[str, Any] | None = None, timeout_sec: float = 1.5) -> dict[str, Any] | None:
        try:
            body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                return json.loads(raw) if raw else {}
        except Exception:
            return None

    def _get_json(self, url: str, timeout_sec: float = 1.2) -> dict[str, Any] | None:
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                return json.loads(raw) if raw else {}
        except Exception:
            return None

    def ensure_backend_monitoring_and_hud(
        self,
        *,
        configured_dir: str = "",
        start_if_offline: bool = True,
        auto_monitor: bool = True,
        auto_hud: bool = True,
        startup_wait_sec: float = 12.0,
    ) -> dict[str, Any]:
        """启动前自动确保：1) 后端在线（离线则静默无弹窗拉起）；2) 监控已开启；3) 默认悬浮窗已打开。"""
        health = self.check_health(timeout_sec=0.35)
        auto_started = False
        detail = ""

        if health is None and start_if_offline:
            parsed = urllib.parse.urlparse(self.base_url)
            port = parsed.port or 8765
            pred_exe = self._discover_predictor_exe(configured_dir)
            pred_dir = None if pred_exe is not None else self._discover_predictor_dir(configured_dir)
            cmd: list[str] | None = None
            launch_cwd: str | None = None
            launch_label = ""

            if pred_exe is not None:
                cmd = [
                    str(pred_exe),
                    "--host",
                    "0.0.0.0",
                    "--port",
                    str(port),
                    "--no-browser",
                    "--plugin",
                ]
                launch_cwd = str(pred_exe.parent)
                launch_label = pred_exe.name
            elif pred_dir is not None:
                venv_py = pred_dir / ".venv" / "Scripts" / "python.exe"
                if venv_py.is_file():
                    cmd = [
                        str(venv_py),
                        "-m",
                        "zzz_auction.cli",
                        "--host",
                        "0.0.0.0",
                        "--port",
                        str(port),
                        "--no-browser",
                        "--plugin",
                    ]
                else:
                    uv_bin = shutil.which("uv") or "uv"
                    cmd = [
                        uv_bin,
                        "run",
                        "zzz-auction",
                        "--host",
                        "0.0.0.0",
                        "--port",
                        str(port),
                        "--no-browser",
                        "--plugin",
                    ]
                launch_cwd = str(pred_dir)
                launch_label = pred_dir.name

            if cmd is not None and launch_cwd is not None:
                kwargs: dict[str, Any] = {
                    "cwd": launch_cwd,
                    "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL,
                    "stdin": subprocess.DEVNULL,
                }
                if sys.platform == "win32":
                    # 允许后台控制台进程运行，但不弹出/不抢占前台窗口
                    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                    detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                    kwargs["creationflags"] = create_no_window | detached
                try:
                    self._spawned_proc = subprocess.Popen(cmd, **kwargs)
                    auto_started = True
                    deadline = time.monotonic() + max(2.0, float(startup_wait_sec))
                    while time.monotonic() < deadline:
                        time.sleep(0.5)
                        health = self.check_health(timeout_sec=0.4)
                        if health is not None:
                            break
                    detail = f"自动拉起({launch_label})" if health else f"已拉起但等待超时({launch_label})"
                except Exception as exc:
                    detail = f"自动启动失败({exc})"
            else:
                detail = "未找到本地预测器目录或安装包"

        monitor_running = False
        hud_running = False
        if health is not None:
            st = self._get_json(self.state_url, timeout_sec=1.2) or {}
            cap = st.get("capture") if isinstance(st, dict) else {}
            if isinstance(cap, dict):
                monitor_running = bool(cap.get("running", False))
                hud_running = bool(cap.get("hud_running", False))
            if auto_monitor and not monitor_running:
                res = self._post_json(
                    self.capture_start_url,
                    {"monitor_index": 1, "interval_sec": 0.6},
                    timeout_sec=2.0,
                )
                if isinstance(res, dict) and res.get("ok"):
                    monitor_running = bool(res.get("running", True))
                    hud_running = bool(res.get("hud_running", hud_running))
            if auto_hud and not hud_running:
                res_hud = self._post_json(self.hud_launch_url, {}, timeout_sec=2.0)
                if isinstance(res_hud, dict):
                    hud_running = bool(res_hud.get("running", res_hud.get("ok", False)))

        return {
            "online": health is not None,
            "auto_started": auto_started,
            "monitor_running": monitor_running,
            "hud_running": hud_running,
            "detail": detail,
            "health": health,
        }

    def _record_connection_failure(self) -> None:
        """仅在连续 3 次真正连接失败（ConnectionRefused/不可达）后才判定离线。"""
        self._consecutive_conn_failures += 1
        if self._consecutive_conn_failures >= self._offline_failure_threshold:
            self.is_online = False
            self.last_status = "offline"
        else:
            self.last_status = "conn_error_transient"

    def _get_reusable_cached_decision(
        self,
        phase: str,
        round_num: int,
        max_age_sec: float = 3.0,
    ) -> dict[str, Any] | None:
        """在预测器繁忙/瞬时超时时，复用 3.0s 内同阶段同回合的有效决策缓存。"""
        dec = self.last_decision
        if not isinstance(dec, dict) or not dec.get("ready"):
            return None
        if self.last_decision_ts <= 0.0 or (time.monotonic() - self.last_decision_ts) > max_age_sec:
            return None
        if str(dec.get("phase") or "") != str(phase or ""):
            return None
        if int(dec.get("round_num") or 0) != int(round_num or 0):
            return None
        reused = dict(dec)
        reused["cached"] = True
        reused["busy"] = True
        return reused

    def apply_server_feedback(self, data: dict[str, Any]) -> None:
        """按 Predictor 返回的 recommended_interval_sec 动态伸缩采信推送频率（0.25s~3.0s）。"""
        self.is_online = True
        self._consecutive_conn_failures = 0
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
        if "needs_frame" in data:
            self.server_needs_frame = bool(data.get("needs_frame"))
        dec = data.get("decision")
        if isinstance(dec, dict) and dec.get("ready"):
            self.last_decision = dec
            self.last_decision_ts = time.monotonic()
        st_info = data.get("settlement")
        if isinstance(st_info, dict):
            self.last_settlement_info = st_info
        hold_ms = data.get("settlement_hold_ms")
        if hold_ms is not None:
            try:
                self.last_settlement_hold_ms = int(hold_ms)
            except (TypeError, ValueError):
                pass

    def _record_rtt_ms(self, rtt_ms: float) -> None:
        """记录最近桥接 RTT（ms），供动态估算真实执行延迟。"""
        val = round(max(0.0, float(rtt_ms)), 1)
        self.last_rtt_ms = val
        if 0.0 < val <= 5000.0:
            self._rtt_samples_ms.append(val)

    def record_action_overhead_ms(self, overhead_ms: float) -> None:
        """记录截屏/OCR/点击等本地执行开销（ms），用于与桥接 RTT 合成 exec_latency_ms。"""
        try:
            val = float(overhead_ms)
        except (TypeError, ValueError):
            return
        if val > 0.0:
            self._action_overhead_ms.append(max(20.0, min(2500.0, val)))

    def estimate_exec_latency_ms(self) -> int:
        """综合最近桥接 RTT 与本地截屏/点击耗时，估算真实执行延迟（ms）。"""
        if self._rtt_samples_ms:
            s_rtt = sorted(self._rtt_samples_ms)
            rtt_est = s_rtt[len(s_rtt) // 2]
        else:
            rtt_est = self.last_rtt_ms if self.last_rtt_ms > 0.0 else 120.0

        if self._action_overhead_ms:
            s_ov = sorted(self._action_overhead_ms)
            overhead_est = s_ov[len(s_ov) // 2]
        else:
            overhead_est = 350.0

        return int(round(max(150.0, min(3500.0, rtt_est + overhead_est))))

    def fetch_telemetry_summary(self, timeout_sec: float = 0.8) -> dict[str, Any] | None:
        """拉取本地预测器 `/api/telemetry/summary` 权威统计（不可用时静默返回 None）。"""
        data = self._get_json(self.telemetry_summary_url, timeout_sec=timeout_sec)
        return data if isinstance(data, dict) else None

    def check_health(self, timeout_sec: float = 0.25) -> dict[str, Any] | None:
        """快速探活本地预测器服务端，返回服务状态或 None。"""
        try:
            req = urllib.request.Request(self.health_url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                if raw:
                    data = json.loads(raw)
                    self._consecutive_conn_failures = 0
                    self.is_online = bool(data.get("ok"))
                    self.requires_activation = bool(data.get("requires_activation"))
                    return data
        except Exception as exc:
            if isinstance(exc, urllib.error.HTTPError):
                self.is_online = False
            elif not _is_timeout_error(exc):
                self._record_connection_failure()
        return None

    def request_decision(
        self,
        payload: dict[str, Any],
        *,
        screen_rgb: np.ndarray | None = None,
        timeout_sec: float = 1.8,
    ) -> dict[str, Any] | None:
        """同步推送采信数据（含可选截屏）并立即获取预测器决策 JSON。"""
        req_payload = dict(payload)
        req_payload["request_decision"] = True
        if req_payload.get("wait_ms") is None:
            req_payload["wait_ms"] = 400
        if req_payload.get("exec_latency_ms") is None:
            req_payload["exec_latency_ms"] = self.estimate_exec_latency_ms()
        if screen_rgb is not None:
            b64 = encode_frame_jpeg_b64(screen_rgb)
            if b64:
                req_payload["frame_jpeg_b64"] = b64
        body = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
        req_phase = str(req_payload.get("phase") or "")
        req_round = int(req_payload.get("round_num") or 0)
        self.last_busy = False
        self.last_cache_reused = False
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
                self._record_rtt_ms((time.perf_counter() - t0) * 1000.0)
                if raw:
                    data = json.loads(raw)
                    self.requires_activation = False
                    self._consecutive_conn_failures = 0
                    self.is_online = True
                    is_busy = bool(data.get("busy"))
                    self.last_busy = is_busy
                    self.apply_server_feedback(data)
                    self._last_sent_ts = time.monotonic()
                    dec = data.get("decision")
                    if isinstance(dec, dict) and dec.get("ready"):
                        self.last_status = "busy" if is_busy else "ok"
                        if is_busy and dec.get("stale"):
                            self.last_cache_reused = True
                        return dec
                    if is_busy:
                        self.last_status = "busy"
                        cached = self._get_reusable_cached_decision(req_phase, req_round, max_age_sec=3.0)
                        if cached is not None:
                            self.last_cache_reused = True
                            return cached
                        return dec if isinstance(dec, dict) else None
                    self.last_status = "not_ready"
                    return dec if isinstance(dec, dict) else None
        except Exception as exc:
            self._record_rtt_ms((time.perf_counter() - t0) * 1000.0)
            if _is_activation_error(exc):
                self.is_online = True
                self.requires_activation = True
                self._consecutive_conn_failures = 0
                self.last_status = "activation_required"
            elif isinstance(exc, urllib.error.HTTPError):
                self.is_online = False
                self.requires_activation = False
                self.last_status = "http_error"
            elif _is_timeout_error(exc):
                # 单次或偶发超时绝不置 is_online=False，优先复用 3s 内同回合缓存
                self.last_busy = True
                self.last_status = "timeout"
                cached = self._get_reusable_cached_decision(req_phase, req_round, max_age_sec=3.0)
                if cached is not None:
                    self.last_cache_reused = True
                    return cached
            else:
                self._record_connection_failure()
        return None

    def warmup(
        self,
        payload: dict[str, Any],
        *,
        screen_rgb: np.ndarray | None = None,
    ) -> None:
        """首局开局前发送一次非阻塞预热心跳，促使预测器提前初始化视觉/求解管线。"""
        req_payload = dict(payload)
        req_payload["warmup"] = True
        self.push_async(req_payload, screen_rgb=screen_rgb, force=True)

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
                with urllib.request.urlopen(req, timeout=1.8 if force else 0.8) as resp:
                    raw = resp.read().decode("utf-8", errors="ignore")
                    if raw:
                        self.requires_activation = False
                        self._consecutive_conn_failures = 0
                        self.apply_server_feedback(json.loads(raw))
            except Exception as exc:
                if _is_activation_error(exc):
                    self.is_online = True
                    self.requires_activation = True
                    self._consecutive_conn_failures = 0
                elif isinstance(exc, urllib.error.HTTPError):
                    self.is_online = False
                    self.requires_activation = False
                elif not _is_timeout_error(exc):
                    self._record_connection_failure()
            finally:
                self._inflight = False

        threading.Thread(target=_worker, daemon=True).start()
