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
PREDICTOR_RELEASES_URL = "https://github.com/LS-plan/zzz-auction-predictor-releases/releases"
PLUGIN_VERSION = "1.2.3"
MIN_COMPATIBLE_PREDICTOR_VERSION = "1.1.0"
REQUIRED_BRIDGE_CONTRACT_VERSION = "1.1.0"
REQUIRED_ALGO_EPOCH = 110
BRIDGE_DIAG_RATE_LIMIT_SEC = 60.0

SESSION_EXPIRED_HINT = (
    "当前预测器运行会话已结束，请关闭预测器后重新打开即可继续；"
    "或在插件设置里改用不依赖预测器的策略"
)
ACTIVATION_HINT = (
    "预测器尚未激活：若已有封测授权，请打开预测器输入签名码（可通过界面消息码核对授权）；"
    "若为新用户，请前往 https://github.com/LS-plan/zzz-auction-predictor-releases/releases 下载最新公测版，"
    "或在插件设置里改用不依赖预测器的策略"
)
BRIDGE_DIAG_NOT_STARTED_HINT = (
    f"本地预测器未启动或连接被拒绝（127.0.0.1:8765）：请前往 {PREDICTOR_RELEASES_URL} "
    "下载安装并启动 zzz-auction-predictor（游戏请保持 1920×1080 窗口化且勿最小化）；"
    "当前将按公共最低价 ref_min 保底降级运行，也可在插件设置切换不依赖预测器的策略"
)
BRIDGE_DIAG_TIMEOUT_HINT = (
    "本地预测器响应超时（求解繁忙而非离线）：请稍候或检查本机 CPU/GPU 负载；"
    "当前绝不基于过期缓存发起新出价，超时过半将自动切换本地兜底"
)
BRIDGE_DIAG_INCOMPATIBLE_HINT = (
    f"本地预测器与当前插件 v{PLUGIN_VERSION} 版本不兼容：请前往 {PREDICTOR_RELEASES_URL} "
    "升级预测器与插件至匹配的 v1.1.0+ 版本"
)


def _parse_semver(raw: Any) -> tuple[int, int, int] | None:
    """解析语义化版本号（如 'v1.1.0' / '1.0.16'）为 (major, minor, patch)。"""
    if not raw or isinstance(raw, bool):
        return None
    cleaned = str(raw).strip().lstrip("vV")
    parts = cleaned.split(".")
    if len(parts) < 2:
        return None
    nums: list[int] = []
    for p in parts[:3]:
        digits = ""
        for ch in p:
            if ch.isdigit():
                digits += ch
            else:
                break
        if not digits:
            return None
        nums.append(int(digits))
    while len(nums) < 3:
        nums.append(0)
    return nums[0], nums[1], nums[2]


def check_predictor_compatibility(
    health: dict[str, Any] | None,
    *,
    require_v110_contract: bool = True,
) -> tuple[bool, str]:
    """校验预测器健康检查响应是否与当前插件版本及桥接契约兼容。"""
    if not isinstance(health, dict):
        return True, ""
    if health.get("bridge_compatible") is False:
        reason = str(health.get("incompatible_reason") or "服务端声明桥接协议不兼容")
        return False, reason
    remote_ver = health.get("version") or health.get("app_version")
    parsed_remote = _parse_semver(remote_ver)
    min_pred = _parse_semver(MIN_COMPATIBLE_PREDICTOR_VERSION)
    if parsed_remote is not None and min_pred is not None and parsed_remote < min_pred:
        return False, f"预测器版本 {remote_ver} 低于最低兼容要求 {MIN_COMPATIBLE_PREDICTOR_VERSION}"
    min_plugin = health.get("min_plugin_version") or health.get("min_afk_version")
    parsed_min_plugin = _parse_semver(min_plugin)
    cur_plugin = _parse_semver(PLUGIN_VERSION)
    if parsed_min_plugin is not None and cur_plugin is not None and cur_plugin < parsed_min_plugin:
        return False, f"插件版本 {PLUGIN_VERSION} 低于预测器要求的最低插件版本 {min_plugin}"

    raw_cv = health.get("contract_version")
    raw_epoch = health.get("algo_epoch")
    if raw_cv is None or str(raw_cv).strip() == "":
        if require_v110_contract:
            return (
                False,
                f"预测器健康响应缺少 contract_version（要求 {REQUIRED_BRIDGE_CONTRACT_VERSION}），"
                "可能为旧版预测器，请升级至匹配的 v1.1.0+ 版本",
            )
    elif str(raw_cv).strip() != REQUIRED_BRIDGE_CONTRACT_VERSION:
        return (
            False,
            f"预测器桥接契约版本 {raw_cv} 与要求 {REQUIRED_BRIDGE_CONTRACT_VERSION} 不匹配",
        )

    if raw_epoch is None or isinstance(raw_epoch, bool):
        if require_v110_contract:
            return (
                False,
                f"预测器健康响应缺少 algo_epoch（要求 {REQUIRED_ALGO_EPOCH}），"
                "可能为旧版预测器，请升级至匹配的 v1.1.0+ 版本",
            )
    else:
        try:
            epoch_val = int(raw_epoch)
        except (TypeError, ValueError):
            return False, f"预测器算法纪元 algo_epoch={raw_epoch!r} 非法（要求 {REQUIRED_ALGO_EPOCH}）"
        if epoch_val != REQUIRED_ALGO_EPOCH:
            return (
                False,
                f"预测器算法纪元 algo_epoch={epoch_val} 与要求 {REQUIRED_ALGO_EPOCH} 不匹配",
            )
    return True, ""


def _coerce_opt_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _extract_predictor_timeout_alert(
    data: dict[str, Any],
    dec: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """从预测器响应或决策子块中提取 50% 回合无决策告警（存在且 active=True 时返回标准字典）。"""
    containers: list[dict[str, Any]] = [data]
    if isinstance(dec, dict):
        containers.append(dec)
    alert_keys = (
        "no_decision_alert",
        "half_round_alert",
        "decision_timeout_alert",
        "round_timeout_alert",
    )
    for obj in containers:
        for key in alert_keys:
            raw = obj.get(key)
            if isinstance(raw, dict):
                if raw.get("active") is True:
                    return dict(raw)
                if raw.get("active") is False:
                    return {"active": False}
            elif raw is True:
                return {"active": True, "message": "预测器上报回合已过半但尚未算出建议，请准备手动操作"}
    return None


def _read_http_error_full_text(exc: urllib.error.HTTPError) -> str:
    """安全读取并缓存 HTTPError 原始响应文本，避免二次读取（如 403 激活检测后打诊断日志）流为空。"""
    cached = getattr(exc, "_cached_error_body_raw", None)
    if isinstance(cached, str):
        return cached
    raw_text = ""
    try:
        raw_payload = exc.read()
        if isinstance(raw_payload, bytes):
            raw_text = raw_payload.decode("utf-8", errors="replace")
        elif isinstance(raw_payload, str):
            raw_text = raw_payload
    except Exception:
        raw_text = ""
    try:
        exc._cached_error_body_raw = raw_text
    except Exception:
        pass
    return raw_text


def _read_http_error_body(exc: urllib.error.HTTPError, max_chars: int = 320) -> str:
    """提取 HTTPError 响应体单行截断摘要（带异常实例级缓存，支持多次重复读取）。"""
    raw_text = _read_http_error_full_text(exc)
    compact = " ".join(raw_text.strip().splitlines()).strip()
    limit = max(0, int(max_chars))
    if limit <= 0 or not compact:
        return ""
    if len(compact) <= limit:
        return compact
    if limit > 3:
        return f"{compact[: limit - 3]}..."
    return compact[:limit]


def _parse_json_dict(raw_text: str) -> dict[str, Any] | None:
    try:
        body = json.loads(raw_text or "{}")
    except Exception:
        return None
    return body if isinstance(body, dict) else None


def _is_activation_error(exc: BaseException) -> bool:
    """预测器未激活或单次会话到期时受保护接口返回 403 + `{"requires_activation": true}`。"""
    if not isinstance(exc, urllib.error.HTTPError) or exc.code != 403:
        return False
    body = _parse_json_dict(_read_http_error_full_text(exc))
    return bool(body and body.get("requires_activation"))


def _extract_session_expired_state(payload: dict[str, Any] | None) -> tuple[bool, str]:
    """识别预测器单次运行会话到期信号（透传服务端 message，不在插件静态文案写死时长）。"""
    if not isinstance(payload, dict):
        return False, ""
    if bool(payload.get("session_based")) and bool(payload.get("trial_expired")):
        msg = str(payload.get("message") or "").strip()
        return True, (msg or SESSION_EXPIRED_HINT)
    return False, ""


def _is_timeout_error(exc: BaseException) -> bool:
    """判断异常是否为瞬时超时（socket.timeout / TimeoutError），绝不等同于预测器离线。"""
    if isinstance(exc, TimeoutError | socket.timeout):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, TimeoutError | socket.timeout):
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
        self._last_decision_id: str | None = None
        self._last_decision_scope: tuple[str, int, int | None, str, int] | None = None
        self.last_match_epoch: int | None = None
        self._last_decision_server_age_sec: float = 0.0
        self._last_decision_received_at: float = 0.0
        self.last_decision_age_sec: float = 0.0
        self.last_rtt_ms: float = 0.0
        self._rtt_samples_ms: deque[float] = deque(maxlen=8)
        self._action_overhead_ms: deque[float] = deque(maxlen=8)
        self.last_settlement_info: dict[str, Any] | None = None
        self.last_settlement_hold_ms: int | None = None
        self.is_online: bool = False
        self.requires_activation: bool = False
        self.session_expired: bool = False
        self.activation_message: str = ""
        self.version_incompatible: bool = False
        self.incompatible_reason: str = ""
        self.predictor_version: str = ""
        self.last_error_category: str = ""
        self.last_http_status: int | None = None
        self.last_http_error_body: str = ""
        self.last_predictor_timeout_alert: dict[str, Any] | None = None
        self.server_needs_frame: bool | None = None
        self.last_status: str = "idle"
        self.last_busy: bool = False
        self.last_cache_reused: bool = False
        self._consecutive_conn_failures: int = 0
        self._offline_failure_threshold: int = 3
        self._last_sent_ts: float = 0.0
        self._inflight: bool = False
        self._push_lock = threading.Lock()
        self._pending_push: tuple[bytes, float] | None = None
        self._decision_req_lock = threading.Lock()
        self._async_dec_lock = threading.Lock()
        self._async_dec_inflight: bool = False
        self._async_dec_pending: tuple[dict[str, Any], np.ndarray | None, float] | None = None
        self._spawned_proc: subprocess.Popen[Any] | None = None
        self._diag_last_logged: dict[str, float] = {}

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

    def _invoke_check_health(
        self,
        timeout_sec: float,
        *,
        require_v110_contract: bool = True,
    ) -> dict[str, Any] | None:
        if require_v110_contract:
            return self.check_health(timeout_sec=timeout_sec)
        try:
            return self.check_health(timeout_sec=timeout_sec, require_v110_contract=False)
        except TypeError:
            return self.check_health(timeout_sec=timeout_sec)

    def ensure_backend_monitoring_and_hud(
        self,
        *,
        configured_dir: str = "",
        start_if_offline: bool = True,
        auto_monitor: bool = True,
        auto_hud: bool = True,
        startup_wait_sec: float = 12.0,
        require_v110_contract: bool = True,
    ) -> dict[str, Any]:
        """启动前自动确保：1) 后端在线（离线则静默无弹窗拉起）；2) 监控已开启；3) 默认悬浮窗已打开。"""
        health = self._invoke_check_health(0.35, require_v110_contract=require_v110_contract)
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
                        health = self._invoke_check_health(
                            0.4,
                            require_v110_contract=require_v110_contract,
                        )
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
            "version_incompatible": self.version_incompatible,
            "incompatible_reason": self.incompatible_reason,
            "error_category": self.last_error_category,
        }

    def get_activation_hint(self) -> str:
        """返回激活/会话到期引导：单次会话到期时优先透传预测器 message。"""
        if self.session_expired:
            return self.activation_message or SESSION_EXPIRED_HINT
        return ACTIVATION_HINT

    def get_diagnostic_guidance(self, category: str | None = None) -> tuple[str, str]:
        """按「未启动 / 连接超时 / 尚未激活 / 版本不兼容 / 字段校验失败 / HTTP 异常」返回明确分类与可操作引导。"""
        cat = str(category or "").strip().lower()
        if not cat:
            if self.requires_activation:
                cat = "activation_required"
            elif self.version_incompatible:
                cat = "version_incompatible"
            elif self.last_error_category:
                cat = self.last_error_category
            elif self.last_status == "timeout":
                cat = "timeout"
            elif not self.is_online:
                cat = "not_started"
        if cat == "activation_required":
            return cat, self.get_activation_hint()
        if cat == "version_incompatible":
            detail = f"（{self.incompatible_reason}）" if self.incompatible_reason else ""
            return cat, f"{BRIDGE_DIAG_INCOMPATIBLE_HINT}{detail}"
        if cat == "schema_error":
            code_label = f"HTTP {self.last_http_status}" if self.last_http_status is not None else "HTTP 422"
            body_part = f"；响应摘要：{self.last_http_error_body}" if self.last_http_error_body else ""
            return (
                cat,
                f"本地预测器在线运行中（并非未启动），但桥接请求字段校验失败（{code_label}{body_part}）："
                f"请前往 {PREDICTOR_RELEASES_URL} 将插件与 zzz-auction-predictor 升级至匹配版本；"
                "当前将按公共最低价 ref_min 保底降级运行",
            )
        if cat == "http_error":
            code_label = f"HTTP {self.last_http_status}" if self.last_http_status is not None else "HTTP 500"
            body_part = f"；响应摘要：{self.last_http_error_body}" if self.last_http_error_body else ""
            return (
                cat,
                f"本地预测器在线运行中（并非未启动），但服务端返回 HTTP 异常（{code_label}{body_part}）："
                "请检查预测器服务端日志排查内部异常；当前将按公共最低价 ref_min 保底降级运行",
            )
        if cat == "timeout":
            return cat, BRIDGE_DIAG_TIMEOUT_HINT
        if cat == "not_started":
            return cat, BRIDGE_DIAG_NOT_STARTED_HINT
        return "", ""

    def should_emit_diagnostic_log(
        self,
        category: str,
        *,
        now: float | None = None,
        rate_limit_sec: float = BRIDGE_DIAG_RATE_LIMIT_SEC,
    ) -> tuple[bool, bool]:
        """限频判断：返回 (should_log, is_first_occurrence)，首次全量引导、后续限频防刷屏。"""
        cat = str(category or "").strip().lower()
        if not cat:
            return False, False
        cur = time.monotonic() if now is None else float(now)
        last_ts = self._diag_last_logged.get(cat)
        if last_ts is None:
            self._diag_last_logged[cat] = cur
            return True, True
        if (cur - last_ts) >= max(1.0, float(rate_limit_sec)):
            self._diag_last_logged[cat] = cur
            return True, False
        return False, False

    def _clear_http_error_state(self) -> None:
        self.last_http_status = None
        self.last_http_error_body = ""

    def _record_http_error(
        self,
        exc: urllib.error.HTTPError,
        *,
        endpoint_label: str,
    ) -> None:
        """统一分类 HTTPError：服务端已返回 HTTP 状态码，严禁将 422/400/5xx 归入 not_started 离线。"""
        code = int(exc.code)
        body_snippet = _read_http_error_body(exc)
        self.last_http_status = code
        self.last_http_error_body = body_snippet
        if _is_activation_error(exc):
            body = _parse_json_dict(_read_http_error_full_text(exc))
            sess_exp, sess_msg = _extract_session_expired_state(body)
            self.is_online = True
            self.requires_activation = True
            self.session_expired = sess_exp
            self.activation_message = sess_msg
            self._consecutive_conn_failures = 0
            self.last_status = "activation_required"
            self.last_error_category = "activation_required"
            return
        self.requires_activation = False
        self.session_expired = False
        self.activation_message = ""
        if code in (404, 426):
            self.is_online = False
            self.version_incompatible = True
            self.incompatible_reason = f"{endpoint_label}返回 HTTP {code}"
            self.last_status = "version_incompatible"
            self.last_error_category = "version_incompatible"
            return
        self.is_online = True
        self._consecutive_conn_failures = 0
        if code in (400, 422):
            self.last_status = "schema_error"
            self.last_error_category = "schema_error"
        else:
            self.last_status = f"http_{code}"
            self.last_error_category = "http_error"

    def _record_connection_failure(self) -> None:
        """仅在连续 3 次真正连接失败（ConnectionRefused/不可达）后才判定离线。"""
        self._consecutive_conn_failures += 1
        self.last_error_category = "not_started"
        if self._consecutive_conn_failures >= self._offline_failure_threshold:
            self.is_online = False
            self.last_status = "offline"
        else:
            self.last_status = "conn_error_transient"

    @staticmethod
    def _extract_server_age_sec(dec: dict[str, Any]) -> float:
        """从服务端决策提取跨进程证据/决策年龄（秒），不直接混用跨进程 monotonic 时间戳。"""
        for key in ("decision_age_ms", "evidence_age_ms", "age_ms"):
            raw = dec.get(key)
            if raw is not None:
                try:
                    return max(0.0, float(raw) / 1000.0)
                except (TypeError, ValueError):
                    pass
        return 0.0

    def get_decision_age_sec(self, now: float | None = None) -> float:
        """计算本地缓存决策的真实跨进程年龄：age_now = server_age + local_elapsed。"""
        if self.last_decision_ts <= 0.0:
            return float("inf")
        cur = time.monotonic() if now is None else float(now)
        return max(0.0, cur - self.last_decision_ts)

    def clear_decision_cache(self) -> None:
        """清空本地决策缓存及作用域键（切局、切会话或 match_epoch 变更时调用）。"""
        self.last_decision = None
        self.last_decision_ts = 0.0
        self._last_decision_id = None
        self._last_decision_scope = None
        self._last_decision_server_age_sec = 0.0
        self._last_decision_received_at = 0.0
        self.last_decision_age_sec = 0.0

    def _get_reusable_cached_decision(
        self,
        phase: str,
        round_num: int,
        max_age_sec: float = 3.0,
        *,
        match_epoch: int | None = None,
        plugin_session_id: str | None = None,
        plugin_match_seq: int | None = None,
    ) -> dict[str, Any] | None:
        """在预测器繁忙/瞬时超时时，复用 3.0s 内同会话/同局/同 epoch/同阶段/同回合的只读观测缓存。

        返回对象强制标记 `cached=True`、`trade_allowed=False`，仅用于展示，绝不授权新出价。
        """
        dec = self.last_decision
        if not isinstance(dec, dict) or not dec.get("ready"):
            return None
        age_now = self.get_decision_age_sec()
        if age_now > max_age_sec:
            return None
        if str(dec.get("phase") or "") != str(phase or ""):
            return None
        if int(dec.get("round_num") or 0) != int(round_num or 0):
            return None

        scope_sess, scope_seq, scope_epoch = (
            (self._last_decision_scope[0], self._last_decision_scope[1], self._last_decision_scope[2])
            if self._last_decision_scope is not None
            else ("", 0, None)
        )
        cached_sess = str(dec.get("plugin_session_id") or scope_sess or "").strip()
        cached_seq = _coerce_opt_int(dec.get("plugin_match_seq"))
        if cached_seq is None:
            cached_seq = scope_seq
        cached_epoch = _coerce_opt_int(dec.get("match_epoch"))
        if cached_epoch is None:
            cached_epoch = scope_epoch

        req_sess = str(plugin_session_id or "").strip()
        if (req_sess or cached_sess) and req_sess != cached_sess:
            return None

        req_seq = _coerce_opt_int(plugin_match_seq) or 0
        eff_cached_seq = int(cached_seq or 0)
        if (req_seq > 0 or eff_cached_seq > 0) and req_seq != eff_cached_seq:
            return None

        req_epoch = _coerce_opt_int(match_epoch)
        if req_epoch is not None:
            if cached_epoch is None or cached_epoch != req_epoch:
                return None
        elif cached_epoch is not None and self.last_match_epoch is not None and cached_epoch != self.last_match_epoch:
            return None

        reused = dict(dec)
        reused["cached"] = True
        reused["busy"] = True
        reused["stale"] = True
        reused["trade_allowed"] = False
        reused["trade_block_reason"] = str(
            reused.get("trade_block_reason") or "stale_or_busy_cached_decision"
        )
        reused["decision_age_ms"] = round(age_now * 1000.0)
        self.last_decision_age_sec = age_now
        return reused

    def apply_server_feedback(
        self,
        data: dict[str, Any],
        *,
        request_scope: tuple[str, int, int | None] | None = None,
    ) -> None:
        """按 Predictor 返回的 recommended_interval_sec 动态伸缩采信推送频率（0.25s~3.0s）。

        关键并发安全契约（2B.4 + v1.1.1 跨局缓存隔离）：
        - 仅真正新鲜、非 busy、非 stale、非 provisional 的新决策允许刷新 `last_decision_ts`。
        - 相同 `decision_id` / `decision_revision` 重复返回或 `busy=True` / `stale=True` 严禁重置证据时间戳，
          真实年龄严格按 `age_now = server_age + local_elapsed` 单调递增。
        - 观测到新的 `match_epoch` 时立即清空上一局的决策缓存，禁止跨局复用。
        """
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
        if data.get("bridge_compatible") is False:
            self.version_incompatible = True
            self.incompatible_reason = str(data.get("incompatible_reason") or "服务端桥接协议不兼容")
            self.last_error_category = "version_incompatible"
        is_busy = bool(data.get("busy"))
        dec = data.get("decision")
        top_epoch = _coerce_opt_int(data.get("match_epoch"))
        dec_epoch = _coerce_opt_int(dec.get("match_epoch")) if isinstance(dec, dict) else None
        observed_epoch = dec_epoch if dec_epoch is not None else top_epoch
        if observed_epoch is not None:
            if self.last_match_epoch is not None and observed_epoch != self.last_match_epoch:
                self.clear_decision_cache()
            self.last_match_epoch = observed_epoch
        pred_alert = _extract_predictor_timeout_alert(
            data,
            dec if isinstance(dec, dict) else None,
        )
        if isinstance(pred_alert, dict):
            if pred_alert.get("active"):
                self.last_predictor_timeout_alert = pred_alert
            else:
                self.last_predictor_timeout_alert = None
        if isinstance(dec, dict) and dec.get("ready"):
            now = time.monotonic()
            server_age_sec = self._extract_server_age_sec(dec)
            is_stale = bool(dec.get("stale") or dec.get("cached") or dec.get("busy"))
            is_provisional = bool(
                dec.get("provisional")
                or dec.get("provisional_stale_posterior")
                or dec.get("refreshing")
            )
            dec_id = str(dec.get("decision_id") or dec.get("decision_revision") or "").strip()
            same_decision_id = bool(dec_id and self._last_decision_id and dec_id == self._last_decision_id)
            req_sess, req_seq, req_epoch = request_scope if request_scope is not None else ("", 0, None)
            eff_sess = str(dec.get("plugin_session_id") or data.get("plugin_session_id") or req_sess or "").strip()
            eff_seq = _coerce_opt_int(dec.get("plugin_match_seq"))
            if eff_seq is None:
                eff_seq = _coerce_opt_int(data.get("plugin_match_seq"))
            if eff_seq is None:
                eff_seq = int(req_seq or 0)
            eff_epoch = observed_epoch if observed_epoch is not None else req_epoch
            dec_scope = (
                eff_sess,
                int(eff_seq or 0),
                eff_epoch,
                str(dec.get("phase") or ""),
                int(dec.get("round_num") or 0),
            )

            if is_busy or is_stale or is_provisional:
                # 严禁在 busy/stale/provisional 返回时延长已有缓存寿命
                if self.last_decision_ts > 0.0:
                    if server_age_sec > 0.0:
                        self.last_decision_ts = min(self.last_decision_ts, now - server_age_sec)
                    self.last_decision_age_sec = max(0.0, now - self.last_decision_ts)
                else:
                    self.last_decision_age_sec = server_age_sec
            elif same_decision_id and self.last_decision_ts > 0.0 and self._last_decision_scope == dec_scope:
                # 同一作用域与同一 decision_id 重复返回：仅更新最近收到时间，绝不重置证据生成时间
                self.last_decision = dec
                self._last_decision_received_at = now
                self._last_decision_server_age_sec = max(self._last_decision_server_age_sec, server_age_sec)
                if server_age_sec > 0.0:
                    self.last_decision_ts = min(self.last_decision_ts, now - server_age_sec)
                self.last_decision_age_sec = max(0.0, now - self.last_decision_ts)
            else:
                # 真正新鲜的新决策：以 (now - server_age_sec) 作为跨进程证据生成起点
                self.last_decision = dec
                self._last_decision_id = dec_id or None
                self._last_decision_scope = dec_scope
                self._last_decision_server_age_sec = server_age_sec
                self._last_decision_received_at = now
                self.last_decision_ts = now - server_age_sec
                self.last_decision_age_sec = server_age_sec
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

    def check_health(
        self,
        timeout_sec: float = 0.25,
        *,
        require_v110_contract: bool = True,
    ) -> dict[str, Any] | None:
        """快速探活本地预测器服务端，返回服务状态或 None。"""
        try:
            req = urllib.request.Request(self.health_url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                self._clear_http_error_state()
                if raw:
                    data = json.loads(raw)
                    self._consecutive_conn_failures = 0
                    self.is_online = bool(data.get("ok"))
                    self.requires_activation = bool(data.get("requires_activation"))
                    if self.requires_activation:
                        sess_exp, sess_msg = _extract_session_expired_state(data)
                        self.session_expired = sess_exp
                        self.activation_message = sess_msg
                    else:
                        self.session_expired = False
                        self.activation_message = ""
                    self.predictor_version = str(
                        data.get("version") or data.get("app_version") or ""
                    ).strip()
                    compat_ok, compat_reason = check_predictor_compatibility(
                        data,
                        require_v110_contract=require_v110_contract,
                    )
                    self.version_incompatible = not compat_ok
                    self.incompatible_reason = compat_reason
                    if self.requires_activation:
                        self.last_error_category = "activation_required"
                    elif self.version_incompatible:
                        self.last_error_category = "version_incompatible"
                    else:
                        self.last_error_category = ""
                    return data
        except Exception as exc:
            if isinstance(exc, urllib.error.HTTPError):
                self._record_http_error(exc, endpoint_label="预测器健康接口")
            elif _is_timeout_error(exc):
                self.last_error_category = "timeout"
            else:
                self._record_connection_failure()
        return None

    def request_decision(
        self,
        payload: dict[str, Any],
        *,
        screen_rgb: np.ndarray | None = None,
        timeout_sec: float = 1.8,
    ) -> dict[str, Any] | None:
        """同步推送采信数据（含可选截屏）并立即获取预测器决策 JSON（单在途锁串行化，防并发风暴）。"""
        with self._decision_req_lock:
            return self._request_decision_locked(
                payload,
                screen_rgb=screen_rgb,
                timeout_sec=timeout_sec,
            )

    def _request_decision_locked(
        self,
        payload: dict[str, Any],
        *,
        screen_rgb: np.ndarray | None = None,
        timeout_sec: float = 1.8,
    ) -> dict[str, Any] | None:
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
        req_sess = str(req_payload.get("plugin_session_id") or "").strip()
        req_seq = _coerce_opt_int(req_payload.get("plugin_match_seq")) or 0
        req_epoch = _coerce_opt_int(req_payload.get("match_epoch"))
        if self._last_decision_scope is not None:
            c_sess, c_seq, c_epoch, _, _ = self._last_decision_scope
            if (
                ((req_sess or c_sess) and req_sess != c_sess)
                or ((req_seq > 0 or c_seq > 0) and req_seq != c_seq)
                or (req_epoch is not None and c_epoch is not None and req_epoch != c_epoch)
            ):
                self.clear_decision_cache()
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
                self._clear_http_error_state()
                if raw:
                    data = json.loads(raw)
                    self.requires_activation = False
                    self.session_expired = False
                    self.activation_message = ""
                    self._consecutive_conn_failures = 0
                    self.is_online = True
                    if not self.version_incompatible:
                        self.last_error_category = ""
                    is_busy = bool(data.get("busy"))
                    self.last_busy = is_busy
                    self.apply_server_feedback(
                        data,
                        request_scope=(req_sess, req_seq, req_epoch),
                    )
                    self._last_sent_ts = time.monotonic()
                    dec = data.get("decision")
                    resp_epoch = _coerce_opt_int(data.get("match_epoch"))
                    eff_req_epoch = req_epoch if req_epoch is not None else resp_epoch
                    if isinstance(dec, dict) and dec.get("ready"):
                        dec_out = dict(dec)
                        dec_epoch = _coerce_opt_int(dec_out.get("match_epoch"))
                        dec_sess = str(dec_out.get("plugin_session_id") or "").strip()
                        dec_seq = _coerce_opt_int(dec_out.get("plugin_match_seq")) or 0
                        dec_phase = str(dec_out.get("phase") or "")
                        dec_round = _coerce_opt_int(dec_out.get("round_num")) or 0
                        scope_mismatch = bool(
                            (dec_phase and req_phase and dec_phase != req_phase)
                            or (dec_round > 0 and req_round > 0 and dec_round != req_round)
                            or (req_epoch is not None and dec_epoch is not None and dec_epoch != req_epoch)
                            or (resp_epoch is not None and dec_epoch is not None and dec_epoch != resp_epoch)
                            or (req_sess and dec_sess and dec_sess != req_sess)
                            or (req_seq > 0 and dec_seq > 0 and dec_seq != req_seq)
                        )
                        server_age_sec = self._extract_server_age_sec(dec_out)
                        age_now = (
                            self.get_decision_age_sec()
                            if self.last_decision_ts > 0.0
                            else server_age_sec
                        )
                        eff_age = max(server_age_sec, age_now if (is_busy or dec_out.get("stale")) else server_age_sec)
                        self.last_status = "busy" if is_busy else "ok"
                        if is_busy:
                            # 服务端 busy 时严禁发起新交易，且不得跨局/跨回合复用或刷新决策年龄
                            if scope_mismatch or eff_age > 3.0:
                                return None
                            dec_out["cached"] = True
                            dec_out["busy"] = True
                            dec_out["stale"] = True
                            dec_out["trade_allowed"] = False
                            dec_out["trade_block_reason"] = str(
                                dec_out.get("trade_block_reason") or "server_busy_no_new_trade"
                            )
                            dec_out["decision_age_ms"] = round(eff_age * 1000.0)
                            self.last_cache_reused = True
                            return dec_out
                        if scope_mismatch:
                            dec_out["stale"] = True
                            dec_out["trade_allowed"] = False
                            dec_out["trade_block_reason"] = str(
                                dec_out.get("trade_block_reason") or "decision_scope_mismatch"
                            )
                        if dec_out.get("stale") or server_age_sec > 3.0:
                            dec_out["stale"] = True
                            dec_out["trade_allowed"] = False
                            dec_out["trade_block_reason"] = str(
                                dec_out.get("trade_block_reason") or "server_stale_decision"
                            )
                            dec_out["decision_age_ms"] = round(server_age_sec * 1000.0)
                        # v1.0.16 #22: lock_guard_status 处于 rejected / needs_consensus 时客户端同步强制失败关闭
                        lg_status = ""
                        for sub in (dec_out, dec_out.get("prediction"), dec_out.get("final_bid")):
                            if isinstance(sub, dict):
                                raw_lg = str(sub.get("lock_guard_status") or "").strip().lower()
                                if raw_lg == "rejected":
                                    lg_status = "rejected"
                                    break
                                if raw_lg == "needs_consensus" and not lg_status:
                                    lg_status = "needs_consensus"
                        if lg_status in ("rejected", "needs_consensus"):
                            dec_out["trade_allowed"] = False
                            dec_out["trade_block_reason"] = str(
                                dec_out.get("trade_block_reason")
                                or f"lock_guard_status={lg_status}"
                            )
                        return dec_out
                    if is_busy:
                        self.last_status = "busy"
                        cached = self._get_reusable_cached_decision(
                            req_phase,
                            req_round,
                            max_age_sec=3.0,
                            match_epoch=eff_req_epoch,
                            plugin_session_id=req_sess,
                            plugin_match_seq=req_seq,
                        )
                        if cached is not None:
                            self.last_cache_reused = True
                            return cached
                        return dec if isinstance(dec, dict) else None
                    self.last_status = "not_ready"
                    return dec if isinstance(dec, dict) else None
        except Exception as exc:
            self._record_rtt_ms((time.perf_counter() - t0) * 1000.0)
            if isinstance(exc, urllib.error.HTTPError):
                self._record_http_error(exc, endpoint_label="预测器桥接接口")
            elif _is_timeout_error(exc):
                # 单次或偶发超时绝不置 is_online=False，仅返回同局只读 cached 缓存（严禁新交易）
                self.last_busy = True
                self.last_status = "timeout"
                self.last_error_category = "timeout"
                cached = self._get_reusable_cached_decision(
                    req_phase,
                    req_round,
                    max_age_sec=3.0,
                    match_epoch=req_epoch,
                    plugin_session_id=req_sess,
                    plugin_match_seq=req_seq,
                )
                if cached is not None:
                    self.last_cache_reused = True
                    return cached
            else:
                self._record_connection_failure()
        return None

    def submit_decision_latest_wins(
        self,
        payload: dict[str, Any],
        *,
        screen_rgb: np.ndarray | None = None,
        timeout_sec: float = 1.8,
    ) -> bool:
        """非阻塞 latest-wins 决策提交：每个 session 最多 1 个在途请求，后续更新覆盖待发槽位。"""
        with self._async_dec_lock:
            if self._async_dec_inflight:
                self._async_dec_pending = (dict(payload), screen_rgb, float(timeout_sec))
                return False
            self._async_dec_inflight = True
            first_item = (dict(payload), screen_rgb, float(timeout_sec))

        def _drain() -> None:
            cur: tuple[dict[str, Any], np.ndarray | None, float] | None = first_item
            while cur is not None:
                p, frame, tout = cur
                try:
                    self.request_decision(p, screen_rgb=frame, timeout_sec=tout)
                except Exception:
                    pass
                with self._async_dec_lock:
                    cur = self._async_dec_pending
                    self._async_dec_pending = None
                    if cur is None:
                        self._async_dec_inflight = False

        threading.Thread(target=_drain, daemon=True).start()
        return True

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
        """非阻塞异步推送采信锚点（单在途 latest-wins，严禁堆积并发线程）。"""
        now = time.monotonic()
        with self._push_lock:
            if not force and not self._inflight and (now - self._last_sent_ts < self.min_interval_sec):
                return
        req_payload = dict(payload)
        if screen_rgb is not None:
            b64 = encode_frame_jpeg_b64(screen_rgb)
            if b64:
                req_payload["frame_jpeg_b64"] = b64
        body = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
        req_timeout = 1.8 if force else 0.8

        with self._push_lock:
            if self._inflight:
                # 已有 1 个在途请求：覆盖待发槽位（latest-wins），不新起线程
                self._pending_push = (body, req_timeout)
                return
            self._last_sent_ts = now
            self._inflight = True

        def _worker(initial_body: bytes, initial_timeout: float) -> None:
            cur_body: bytes | None = initial_body
            cur_timeout = initial_timeout
            while cur_body is not None:
                try:
                    req = urllib.request.Request(
                        self.url,
                        data=cur_body,
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=cur_timeout) as resp:
                        raw = resp.read().decode("utf-8", errors="ignore")
                        self._clear_http_error_state()
                        if raw:
                            self.requires_activation = False
                            self.session_expired = False
                            self.activation_message = ""
                            self._consecutive_conn_failures = 0
                            if not self.version_incompatible:
                                self.last_error_category = ""
                            self.apply_server_feedback(json.loads(raw))
                except Exception as exc:
                    if isinstance(exc, urllib.error.HTTPError):
                        self._record_http_error(exc, endpoint_label="预测器桥接接口")
                    elif not _is_timeout_error(exc):
                        self._record_connection_failure()
                with self._push_lock:
                    pending = self._pending_push
                    self._pending_push = None
                    if pending is None:
                        self._inflight = False
                        cur_body = None
                    else:
                        self._last_sent_ts = time.monotonic()
                        cur_body, cur_timeout = pending

        threading.Thread(target=_worker, args=(body, req_timeout), daemon=True).start()
