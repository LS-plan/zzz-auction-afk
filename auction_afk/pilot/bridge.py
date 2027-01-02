"""分场策略的本机扩展，沿用原生桥接的后端发现和启动方式。"""

import ctypes
import os
import re
import subprocess
import sys
import time
from ctypes import wintypes
from hashlib import file_digest
from pathlib import Path

from ..predictor_bridge import PredictorBridgeClient


def local_windows_session() -> int | None:
    if sys.platform != "win32":
        return None
    session = wintypes.DWORD()
    if ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session)):
        return session.value
    return None


def compatible(health: dict | None, session: int | None) -> bool:
    return (
        isinstance(health, dict)
        and health.get("ok") is True
        and health.get("licensed") is True
        and type(session) is int
        and type(health.get("windows_session_id")) is int
        and health["windows_session_id"] == session
        and health.get("pilot_ocr_hints") is True
        and health.get("stable_match_receipts") is True
        and type(health.get("match_identity_protocol")) is int
        and health["match_identity_protocol"] == 2
        and not health.get("requires_activation")
    )


class PilotBridge(PredictorBridgeClient):
    def configured_release_mismatch(self, directory: str) -> str:
        if not directory:
            return ""
        executable = Path(directory)
        if executable.is_dir():
            executable = executable / "zzz-auction-server.exe"
        if (
            executable.name.lower() != "zzz-auction-server.exe"
            or not executable.is_file()
        ):
            return "指定目录缺少预测器可执行文件"
        try:
            version = subprocess.run(
                [str(executable.resolve()), "--version"],
                cwd=executable.parent,
                capture_output=True,
                timeout=4,
                check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            match = re.search(rb"\b(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)\s*$", version.stdout)
        except (OSError, subprocess.SubprocessError):
            match = None
        active = (self._get_json(self.base_url + "/api/license/status") or {}).get(
            "version"
        )
        if match and active == match[1].decode("ascii"):
            health = self._get_json(self.base_url + "/api/bridge/health") or {}
            try:
                with executable.open("rb") as file:
                    if file_digest(file, "sha256").hexdigest() == health.get(
                        "build_fingerprint"
                    ):
                        return ""
            except OSError:
                pass
            return f"端口上的预测器和已选安装目录均显示 {active}，但构建不同，请关闭旧实例后重启插件。"
        expected = match[1].decode("ascii") if match else "未知"
        return f"端口上的预测器版本为 {active or '未知'}，设置指定的版本为 {expected}。请关闭旧实例并重启插件。"

    def connect_pilot(self, directory: str) -> dict:
        # 原生启动只负责拉起服务。核对会话及构建后才允许启动采集和 HUD。
        result = self.ensure_backend_monitoring_and_hud(
            configured_dir=directory, auto_monitor=False, auto_hud=False
        )
        health = result.get("health")
        if not compatible(health, local_windows_session()):
            return {
                "online": False,
                "detail": "预测器授权、Windows 会话或分场身份协议未确认",
            }
        mismatch = self.configured_release_mismatch(directory)
        if mismatch:
            return {"online": False, "detail": mismatch}
        capture = (self._get_json(self.state_url) or {}).get("capture") or {}
        if capture.get("running") is not True or capture.get("active_capture_mode") in {
            "monitor",
            "monitor_fallback",
        }:
            capture = (
                self._post_json(
                    self.capture_start_url, {"monitor_index": 0, "interval_sec": 0.6}
                )
                or {}
            )
            if capture.get("ok") is not True or capture.get("running") is not True:
                return {"online": False, "detail": "无法核实游戏窗口采集"}
        status_url = f"{self.base_url}/api/hud/status"
        status = self._get_json(status_url, timeout_sec=0.6) or {}
        if status.get("running") is False or (
            "running" not in status and not capture.get("hud_running")
        ):
            launched = self._post_json(self.hud_launch_url, {}, timeout_sec=2.0) or {}
            if launched.get("running") is True:
                if not launched.get("already_running"):
                    time.sleep(0.25)
                status = self._get_json(status_url, timeout_sec=0.6) or {}
        return {
            "online": True,
            "monitor_running": True,
            "hud_running": status.get("running") is True,
            "health": health,
        }
