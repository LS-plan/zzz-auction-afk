"""预测器未激活提示：健康检查字段与决策接口 403 必须被识别为「尚未激活」而不是「离线」。"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

PLUGIN_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_REPO))

from auction_afk.predictor_bridge import (  # noqa: E402
    ACTIVATION_HINT,
    SESSION_EXPIRED_HINT,
    PredictorBridgeClient,
)


def _serve(health: dict, bridge_status: int, bridge_body: dict):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: dict) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802
            self._send(200, health)

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            self._send(bridge_status, bridge_body)

        def log_message(self, *_args) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def unlicensed_predictor():
    server = _serve(
        {"ok": True, "licensed": False, "requires_activation": True},
        403,
        {"detail": "请先完成封测授权激活", "requires_activation": True},
    )
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_health_reports_requires_activation(unlicensed_predictor):
    client = PredictorBridgeClient(base_url=unlicensed_predictor)
    health = client.check_health(timeout_sec=2.0)
    assert health is not None and client.is_online
    assert client.requires_activation is True


def test_decision_403_marks_activation_not_offline(unlicensed_predictor):
    client = PredictorBridgeClient(base_url=unlicensed_predictor)
    assert client.request_decision({"phase": "FINAL_BID"}, timeout_sec=2.0) is None
    assert client.requires_activation is True
    assert client.is_online is True


@pytest.mark.parametrize(
    "status,body",
    [(403, {"detail": "forbidden"}), (500, {"detail": "boom"})],
)
def test_other_http_errors_are_not_activation(status, body):
    server = _serve({"ok": True}, status, body)
    try:
        client = PredictorBridgeClient(base_url=f"http://127.0.0.1:{server.server_address[1]}")
        assert client.check_health(timeout_sec=2.0) is not None
        assert client.requires_activation is False
        assert client.request_decision({"phase": "FINAL_BID"}, timeout_sec=2.0) is None
        assert client.requires_activation is False
        assert client.is_online is True
        assert client.last_error_category == "http_error"
    finally:
        server.shutdown()


def test_activation_hint_is_plain_chinese():
    assert "尚未激活" in ACTIVATION_HINT
    assert "消息码" in ACTIVATION_HINT
    assert "90分钟" not in SESSION_EXPIRED_HINT
    assert "90 分钟" not in SESSION_EXPIRED_HINT


def test_session_expired_passthrough_on_health_and_403():
    msg = "单次运行已满 90 分钟，关闭重开即可继续（防长时间连续挂机）"
    server = _serve(
        {
            "ok": True,
            "licensed": False,
            "requires_activation": True,
            "session_based": True,
            "trial_expired": True,
            "message": msg,
        },
        403,
        {
            "detail": msg,
            "message": msg,
            "requires_activation": True,
            "session_based": True,
            "trial_expired": True,
        },
    )
    try:
        client = PredictorBridgeClient(base_url=f"http://127.0.0.1:{server.server_address[1]}")
        assert client.check_health(timeout_sec=2.0) is not None
        assert client.is_online is True
        assert client.requires_activation is True
        assert client.session_expired is True
        assert client.get_activation_hint() == msg
        assert client.get_diagnostic_guidance() == ("activation_required", msg)

        assert client.request_decision({"phase": "FINAL_BID"}, timeout_sec=2.0) is None
        assert client.is_online is True
        assert client.requires_activation is True
        assert client.session_expired is True
        assert client.get_activation_hint() == msg
    finally:
        server.shutdown()


def test_session_expired_fallback_and_legacy_isolation():
    # session_based + trial_expired without message -> SESSION_EXPIRED_HINT
    srv_fb = _serve(
        {
            "ok": True,
            "requires_activation": True,
            "session_based": True,
            "trial_expired": True,
        },
        403,
        {"requires_activation": True, "session_based": True, "trial_expired": True},
    )
    # legacy unlicensed (no session_based) -> ACTIVATION_HINT
    srv_legacy = _serve(
        {"ok": True, "requires_activation": True},
        403,
        {"requires_activation": True, "detail": "请激活"},
    )
    try:
        c_fb = PredictorBridgeClient(base_url=f"http://127.0.0.1:{srv_fb.server_address[1]}")
        assert c_fb.check_health(timeout_sec=2.0) is not None
        assert c_fb.session_expired is True
        assert c_fb.get_activation_hint() == SESSION_EXPIRED_HINT

        c_legacy = PredictorBridgeClient(base_url=f"http://127.0.0.1:{srv_legacy.server_address[1]}")
        assert c_legacy.check_health(timeout_sec=2.0) is not None
        assert c_legacy.session_expired is False
        assert c_legacy.get_activation_hint() == ACTIVATION_HINT
    finally:
        srv_fb.shutdown()
        srv_legacy.shutdown()
