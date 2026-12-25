"""v1.1.2 卡芙卡桥接 HTTP 422 修复与 HTTPError 诊断分类回归测试。

验证：
1. `_format_bridge_kafka_seat` 纯函数对 `None` / `2` / `3` / `4` / `9` / `True` 及字符串席位的规范化输出；
2. `_dispatch_bridge_for_in_match()` 构造的 `bridge_payload`（含 `kafka_seat` 等全量字段）严格满足
   `contracts/bridge_contract.json` 中 `request_schema` 的类型与枚举约束；
3. `_read_http_error_body()` 异常实例级流缓存（防止 403 `_is_activation_error` 读流后二次读取为空）；
4. `request_decision`、`push_async`、`check_health` 遇到 `HTTPError(422)` / `HTTPError(400)` 与 `HTTPError(500)` 时：
   `is_online is True`、`last_error_category` 分别为 `"schema_error"` / `"http_error"`（绝不归入 `"not_started"`）、
   `_consecutive_conn_failures` 不递增、`last_http_status` 与 `last_http_error_body` 准确记录，2xx 响应后自动清空；
5. `_dispatch_bridge_for_in_match()` -> `_emit_bridge_diagnostic()` 诊断输出包含 HTTP 状态码与响应体摘要，
   明确指出预测器在线运行中，绝不输出 `"未启动或连接被拒绝"`。
"""

from __future__ import annotations

import io
import json
import sys
import threading
import time
import urllib.error
from email.message import Message
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

PLUGIN_REPO = Path(__file__).resolve().parent.parent
if str(PLUGIN_REPO) not in sys.path:
    sys.path.insert(0, str(PLUGIN_REPO))

from auction_afk.predictor_bridge import (
    PredictorBridgeClient,
    _is_activation_error,
    _read_http_error_body,
)
from auction_afk.state_parser import FinalBidSnapshot
from tests.test_v1012_profit_notify_and_robustness import (
    _install_od_stubs,
    _make_config,
)

CONTRACT_PATH = PLUGIN_REPO / "contracts" / "bridge_contract.json"


def _load_request_schema() -> dict[str, Any]:
    contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
    schema = contract.get("request_schema")
    assert isinstance(schema, dict)
    return schema


def _matches_json_type(val: Any, json_type: str) -> bool:
    if json_type == "null":
        return val is None
    if json_type == "boolean":
        return isinstance(val, bool)
    if json_type == "integer":
        return isinstance(val, int) and not isinstance(val, bool)
    if json_type == "number":
        return isinstance(val, int | float) and not isinstance(val, bool)
    if json_type == "string":
        return isinstance(val, str)
    if json_type == "object":
        return isinstance(val, dict)
    if json_type == "array":
        return isinstance(val, list | tuple)
    raise AssertionError(f"Unsupported JSON schema type: {json_type}")


def _validate_payload_against_request_schema(
    payload: dict[str, Any],
    request_schema: dict[str, Any],
) -> None:
    required = request_schema.get("required") or []
    for req_key in required:
        assert req_key in payload, f"Missing required field {req_key!r}"

    props = request_schema.get("properties") or {}
    for key, prop_spec in props.items():
        if key not in payload:
            continue
        val = payload[key]
        raw_types = prop_spec.get("type")
        allowed_types = [raw_types] if isinstance(raw_types, str) else list(raw_types or [])
        assert any(_matches_json_type(val, t) for t in allowed_types), (
            f"Field {key!r} value {val!r} (type={type(val).__name__}) violates "
            f"contract schema types {allowed_types}"
        )
        if "enum" in prop_spec:
            assert val in prop_spec["enum"], (
                f"Field {key!r} value {val!r} not in contract enum {prop_spec['enum']}"
            )
        if val is not None and isinstance(val, int | float) and not isinstance(val, bool):
            if "minimum" in prop_spec:
                assert val >= prop_spec["minimum"], (
                    f"Field {key!r} value {val!r} < minimum {prop_spec['minimum']}"
                )
            if "maximum" in prop_spec:
                assert val <= prop_spec["maximum"], (
                    f"Field {key!r} value {val!r} > maximum {prop_spec['maximum']}"
                )


def _make_app(monkeypatch, **cfg_overrides):
    AuctionAfkApp, AuctionAfkConfig, _, records = _install_od_stubs(monkeypatch)
    ctx = SimpleNamespace(
        controller=SimpleNamespace(background_mode=False),
        ocr=SimpleNamespace(run_ocr=lambda _img: {}, run_ocr_single_line=lambda _crop, **_kw: ""),
        screen_loader=SimpleNamespace(get_area=lambda *_a, **_kw: None),
    )
    cfg = _make_config(AuctionAfkConfig, **cfg_overrides)
    app = AuctionAfkApp(ctx, cfg)
    app.last_screenshot = np.full((1080, 1920, 3), 80, dtype=np.uint8)
    app._started_logged = True
    return app, ctx, records


def _start_configurable_server(state: dict[str, Any]) -> HTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status_key: str, body_key: str) -> None:
            status = int(state[status_key])
            body_obj = state[body_key]
            raw = (
                body_obj.encode("utf-8")
                if isinstance(body_obj, str)
                else json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
            )
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            self._reply("health_status", "health_body")

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            if length > 0:
                self.rfile.read(length)
            state["post_count"] = int(state.get("post_count", 0)) + 1
            self._reply("bridge_status", "bridge_body")

        def log_message(self, *_args: Any) -> None:
            return

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _wait_push_idle(cli: PredictorBridgeClient, timeout_sec: float = 2.5) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        with cli._push_lock:
            if not cli._inflight and cli._pending_push is None:
                return
        time.sleep(0.01)
    raise AssertionError("push_async worker did not finish within timeout")


# ---------------------------------------------------------------------------
# 1. _format_bridge_kafka_seat 纯函数与契约 Schema 校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, None),
        (2, "2P"),
        (3, "3P"),
        (4, "4P"),
        (9, None),
        (0, None),
        (1, None),
        (5, None),
        (-2, None),
        (True, None),
        (False, None),
        ("2", "2P"),
        ("3", "3P"),
        ("4", "4P"),
        ("2P", "2P"),
        ("3P", "3P"),
        ("4P", "4P"),
        (" 2p ", "2P"),
        (" 4 ", "4P"),
        ("9", None),
        ("9P", None),
        ("1P", None),
        ("", None),
        ("unknown", None),
    ],
)
def test_format_bridge_kafka_seat_pure_helper(monkeypatch, raw: Any, expected: str | None) -> None:
    _install_od_stubs(monkeypatch)
    from auction_afk.app import _format_bridge_kafka_seat

    assert _format_bridge_kafka_seat(raw) == expected


@pytest.mark.parametrize(
    "raw_seat,expected_seat,expected_agents",
    [
        (None, None, None),
        (2, "2P", {"2P": "kafka"}),
        (3, "3P", {"3P": "kafka"}),
        (4, "4P", {"4P": "kafka"}),
        (9, None, None),
        (True, None, None),
    ],
)
def test_dispatch_bridge_for_in_match_kafka_seat_conforms_to_contract_schema(
    monkeypatch,
    raw_seat: Any,
    expected_seat: str | None,
    expected_agents: dict[str, str] | None,
) -> None:
    req_schema = _load_request_schema()

    # 自检：若未做归一化直接塞入 int/bool，契约校验器必须立即拒绝
    with pytest.raises(AssertionError, match="kafka_seat"):
        _validate_payload_against_request_schema({"phase": "CLUE_BUY", "kafka_seat": 2}, req_schema)
    with pytest.raises(AssertionError, match="kafka_seat"):
        _validate_payload_against_request_schema({"phase": "FINAL_BID", "kafka_seat": 9}, req_schema)
    with pytest.raises(AssertionError, match="kafka_seat"):
        _validate_payload_against_request_schema({"phase": "FINAL_BID", "kafka_seat": True}, req_schema)

    app, _ctx, _ = _make_app(
        monkeypatch,
        strategy="predictor_smart_play",
        arena="tycoon",
        enable_predictor_bridge=True,
    )
    sent_decisions: list[dict[str, Any]] = []
    sent_pushes: list[dict[str, Any]] = []
    app._bridge.request_decision = lambda payload, screen_rgb=None: sent_decisions.append(dict(payload)) or {
        "ready": True,
        "committed": True,
        "trade_allowed": True,
        "clue_buy": {"action": "skip"},
        "final_bid": {
            "action": "hold",
            "walk_away_bid": None,
            "effective_walk_away_bid": None,
            "recommended_cap": 0,
            "target_bid": None,
            "risk_profile": "balanced",
        },
    }
    app._bridge.push_async = lambda payload, screen_rgb=None, force=False: sent_pushes.append(dict(payload))

    # 1) 非终局（final_snap=None，读取 app.match_kafka_seat）+ request_decision=True
    app.match_kafka_seat = raw_seat
    app.match_seat_agents.clear()
    app._dispatch_bridge_for_in_match(
        phase="CLUE_BUY",
        round_num=1,
        countdown_sec=22,
        final_snap=None,
        shop_clues=(),
        awarded_private_clues=(),
        bought_clue=False,
        shop_quota_used=0,
        shop_quota_max=1,
        skill_triggered=False,
        request_decision=True,
        t_obs0=time.perf_counter(),
    )
    clue_payload = sent_decisions[-1]
    assert clue_payload["kafka_seat"] == expected_seat
    assert clue_payload["seat_agents"] == expected_agents
    _validate_payload_against_request_schema(clue_payload, req_schema)

    # 2) 非终局异步采信推送（request_decision=False -> push_async）
    app._dispatch_bridge_for_in_match(
        phase="CLUE_AUCTION",
        round_num=2,
        countdown_sec=15,
        final_snap=None,
        shop_clues=(),
        awarded_private_clues=(),
        bought_clue=False,
        shop_quota_used=None,
        shop_quota_max=None,
        skill_triggered=False,
        request_decision=False,
        t_obs0=time.perf_counter(),
    )
    push_payload = sent_pushes[-1]
    assert push_payload["kafka_seat"] == expected_seat
    _validate_payload_against_request_schema(push_payload, req_schema)

    # 3) 终局（读取 FinalBidSnapshot.kafka_seat）
    app._dispatch_bridge_for_in_match(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=9,
        final_snap=FinalBidSnapshot(
            highest_bid=1_100_000,
            my_bid=600_000,
            is_leading=False,
            bid_chances_left=4,
            kafka_seat=raw_seat,
        ),
        shop_clues=(),
        awarded_private_clues=(),
        bought_clue=False,
        shop_quota_used=None,
        shop_quota_max=None,
        skill_triggered=False,
        request_decision=True,
        t_obs0=time.perf_counter(),
    )
    final_payload = sent_decisions[-1]
    assert final_payload["kafka_seat"] == expected_seat
    assert final_payload["seat_agents"] == expected_agents
    _validate_payload_against_request_schema(final_payload, req_schema)


# ---------------------------------------------------------------------------
# 2. _read_http_error_body 异常实例级缓存与二次读取防空测试
# ---------------------------------------------------------------------------


def test_read_http_error_body_caches_stream_across_403_check_and_truncation() -> None:
    raw_json = json.dumps({"detail": "forbidden_custom_gate", "requires_activation": False})
    exc_403 = urllib.error.HTTPError(
        url="http://127.0.0.1:28765/api/bridge/onedragon",
        code=403,
        msg="Forbidden",
        hdrs=Message(),
        fp=io.BytesIO(raw_json.encode("utf-8")),
    )
    # 第一次由 _is_activation_error 消费流
    assert _is_activation_error(exc_403) is False
    # 第二次与第三次由 _read_http_error_body 读取摘要，必须完整拿到缓存内容而非空串
    body_first = _read_http_error_body(exc_403)
    body_second = _read_http_error_body(exc_403)
    assert "forbidden_custom_gate" in body_first
    assert body_first == body_second

    # 超长多行文本截断保护
    long_body = "line1_error\n" + ("x" * 500)
    exc_long = urllib.error.HTTPError(
        url="http://127.0.0.1:28765/api/bridge/onedragon",
        code=422,
        msg="Unprocessable Entity",
        hdrs=Message(),
        fp=io.BytesIO(long_body.encode("utf-8")),
    )
    truncated = _read_http_error_body(exc_long, max_chars=80)
    assert len(truncated) <= 80
    assert truncated.startswith("line1_error ")
    assert truncated.endswith("...")


# ---------------------------------------------------------------------------
# 3. request_decision / push_async / check_health 的 422 & 500 精确分类
# ---------------------------------------------------------------------------


def test_http_422_and_500_in_request_decision_push_async_and_check_health() -> None:
    err_422_body = {
        "detail": [
            {
                "type": "string_type",
                "loc": ["body", "kafka_seat"],
                "msg": "Input should be a valid string",
                "input": 2,
            }
        ]
    }
    err_500_body = {"detail": "internal_solver_crash_trace"}
    ok_health_body = {
        "ok": True,
        "version": "1.1.1",
        "contract_version": "1.1.0",
        "algo_epoch": 110,
    }
    ok_bridge_body = {
        "ok": True,
        "recommended_interval_sec": 0.8,
        "decision": {"ready": False},
    }

    state: dict[str, Any] = {
        "health_status": 422,
        "health_body": err_422_body,
        "bridge_status": 422,
        "bridge_body": err_422_body,
        "post_count": 0,
    }
    srv = _start_configurable_server(state)
    try:
        base_url = f"http://127.0.0.1:{srv.server_address[1]}"

        # --- A. check_health: 422 -> schema_error, 500 -> http_error, 200 -> clears ---
        cli_h = PredictorBridgeClient(base_url=base_url)
        assert cli_h.check_health(timeout_sec=2.0) is None
        assert cli_h.is_online is True
        assert cli_h.requires_activation is False
        assert cli_h._consecutive_conn_failures == 0
        assert cli_h.last_status == "schema_error"
        assert cli_h.last_error_category == "schema_error"
        assert cli_h.last_http_status == 422
        assert "kafka_seat" in cli_h.last_http_error_body

        state["health_status"] = 500
        state["health_body"] = err_500_body
        assert cli_h.check_health(timeout_sec=2.0) is None
        assert cli_h.is_online is True
        assert cli_h.requires_activation is False
        assert cli_h._consecutive_conn_failures == 0
        assert cli_h.last_status == "http_500"
        assert cli_h.last_error_category == "http_error"
        assert cli_h.last_http_status == 500
        assert "internal_solver_crash_trace" in cli_h.last_http_error_body

        state["health_status"] = 200
        state["health_body"] = ok_health_body
        assert cli_h.check_health(timeout_sec=2.0) is not None
        assert cli_h.is_online is True
        assert cli_h.last_error_category == ""
        assert cli_h.last_http_status is None
        assert cli_h.last_http_error_body == ""

        # --- B. request_decision: 422 -> schema_error, 500 -> http_error, 200 -> clears ---
        cli_d = PredictorBridgeClient(base_url=base_url)
        state["bridge_status"] = 422
        state["bridge_body"] = err_422_body
        assert cli_d.request_decision({"phase": "FINAL_BID"}, timeout_sec=2.0) is None
        assert cli_d.is_online is True
        assert cli_d.requires_activation is False
        assert cli_d._consecutive_conn_failures == 0
        assert cli_d.last_status == "schema_error"
        assert cli_d.last_error_category == "schema_error"
        assert cli_d.last_http_status == 422
        assert "kafka_seat" in cli_d.last_http_error_body

        state["bridge_status"] = 500
        state["bridge_body"] = err_500_body
        assert cli_d.request_decision({"phase": "FINAL_BID"}, timeout_sec=2.0) is None
        assert cli_d.is_online is True
        assert cli_d.requires_activation is False
        assert cli_d._consecutive_conn_failures == 0
        assert cli_d.last_status == "http_500"
        assert cli_d.last_error_category == "http_error"
        assert cli_d.last_http_status == 500
        assert "internal_solver_crash_trace" in cli_d.last_http_error_body

        state["bridge_status"] = 200
        state["bridge_body"] = ok_bridge_body
        cli_d.request_decision({"phase": "FINAL_BID"}, timeout_sec=2.0)
        assert cli_d.is_online is True
        assert cli_d.last_error_category == ""
        assert cli_d.last_http_status is None
        assert cli_d.last_http_error_body == ""

        # --- C. push_async: 422 -> schema_error, 500 -> http_error, 200 -> clears ---
        cli_p = PredictorBridgeClient(base_url=base_url)
        state["bridge_status"] = 422
        state["bridge_body"] = err_422_body
        cli_p.push_async({"phase": "CLUE_AUCTION"}, force=True)
        _wait_push_idle(cli_p)
        assert cli_p.is_online is True
        assert cli_p.requires_activation is False
        assert cli_p._consecutive_conn_failures == 0
        assert cli_p.last_status == "schema_error"
        assert cli_p.last_error_category == "schema_error"
        assert cli_p.last_http_status == 422
        assert "kafka_seat" in cli_p.last_http_error_body

        state["bridge_status"] = 500
        state["bridge_body"] = err_500_body
        cli_p.push_async({"phase": "CLUE_AUCTION"}, force=True)
        _wait_push_idle(cli_p)
        assert cli_p.is_online is True
        assert cli_p.requires_activation is False
        assert cli_p._consecutive_conn_failures == 0
        assert cli_p.last_status == "http_500"
        assert cli_p.last_error_category == "http_error"
        assert cli_p.last_http_status == 500
        assert "internal_solver_crash_trace" in cli_p.last_http_error_body

        state["bridge_status"] = 200
        state["bridge_body"] = ok_bridge_body
        cli_p.push_async({"phase": "CLUE_AUCTION"}, force=True)
        _wait_push_idle(cli_p)
        assert cli_p.is_online is True
        assert cli_p.last_error_category == ""
        assert cli_p.last_http_status is None
        assert cli_p.last_http_error_body == ""
    finally:
        srv.shutdown()


# ---------------------------------------------------------------------------
# 4. _dispatch_bridge_for_in_match -> _emit_bridge_diagnostic 路由与诊断文案校验
# ---------------------------------------------------------------------------


def test_dispatch_diagnostic_routing_for_422_and_500_never_reports_not_started(
    monkeypatch,
) -> None:
    state: dict[str, Any] = {
        "health_status": 200,
        "health_body": {
            "ok": True,
            "version": "1.1.1",
            "contract_version": "1.1.0",
            "algo_epoch": 110,
        },
        "bridge_status": 422,
        "bridge_body": {"detail": [{"loc": ["body", "kafka_seat"], "msg": "Input should be a valid string"}]},
    }
    srv = _start_configurable_server(state)
    try:
        base_url = f"http://127.0.0.1:{srv.server_address[1]}"
        app, _ctx, records = _make_app(
            monkeypatch,
            strategy="predictor_smart_play",
            arena="tycoon",
            enable_predictor_bridge=True,
            predictor_url=base_url,
        )

        # 1) 422 -> 路由至 schema_error 诊断，绝不误报未启动或被 is_online 吞掉
        res_422 = app._dispatch_bridge_for_in_match(
            phase="CLUE_BUY",
            round_num=1,
            countdown_sec=25,
            final_snap=None,
            shop_clues=(),
            awarded_private_clues=(),
            bought_clue=False,
            shop_quota_used=0,
            shop_quota_max=1,
            skill_triggered=False,
            request_decision=True,
            t_obs0=time.perf_counter(),
        )
        assert res_422 is None
        assert app._bridge.is_online is True
        assert app._bridge.last_error_category == "schema_error"
        assert len(records["warning"]) == 1
        warn_422 = records["warning"][0]
        assert "[schema_error]" in warn_422
        assert "HTTP 422" in warn_422
        assert "kafka_seat" in warn_422
        assert "在线" in warn_422
        assert "未启动或连接被拒绝" not in warn_422
        assert "[not_started]" not in warn_422

        # 2) 500 -> 路由至 http_error 诊断，包含 HTTP 500 与响应体摘要，绝不误报未启动
        state["bridge_status"] = 500
        state["bridge_body"] = {"detail": "unexpected_backend_exception"}
        res_500 = app._dispatch_bridge_for_in_match(
            phase="FINAL_BID",
            round_num=4,
            countdown_sec=12,
            final_snap=FinalBidSnapshot(1_100_000, 0, False, 5),
            shop_clues=(),
            awarded_private_clues=(),
            bought_clue=False,
            shop_quota_used=None,
            shop_quota_max=None,
            skill_triggered=False,
            request_decision=True,
            t_obs0=time.perf_counter(),
        )
        assert res_500 is None
        assert app._bridge.is_online is True
        assert app._bridge.last_error_category == "http_error"
        assert len(records["warning"]) == 2
        warn_500 = records["warning"][1]
        assert "[http_error]" in warn_500
        assert "HTTP 500" in warn_500
        assert "unexpected_backend_exception" in warn_500
        assert "在线" in warn_500
        assert "未启动或连接被拒绝" not in warn_500
        assert "[not_started]" not in warn_500
    finally:
        srv.shutdown()
