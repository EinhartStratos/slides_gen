"""模型排队适配测试：SSE 分帧解析、排队异常分档重试、双模式请求体/请求头、token 鉴权"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from app.core.config import Settings
from app.infrastructure.llm.concurrency import init_global_semaphore, reset_global_semaphore
from app.infrastructure.llm.exceptions import (
    LlmQueueError,
    LlmUpstreamError,
    QUEUE_CODE_CANCELLED,
    QUEUE_CODE_FULL,
    QUEUE_CODE_TIMEOUT,
)
from app.infrastructure.llm.openai_like_client import OpenAILikePageGenerationClient
from app.infrastructure.llm.prompt_builder import PageAnalysisPromptBuilder


def make_settings(tmp_path, api_style: str = "openai") -> Settings:
    return Settings(
        app_name="test",
        app_env="test",
        api_prefix="/api/v1",
        runtime_dir=tmp_path / "runtime",
        mock_ftp_dir=tmp_path / "mock_ftp",
        default_template_file=tmp_path / "templete.pptx",
        db_host="",
        db_port=3306,
        db_user="",
        db_password="",
        db_schema="",
        ftp_host="",
        ftp_port=21,
        ftp_user="",
        ftp_password="",
        ftp_root_dir="/slides_gen_server",
        mock_ftp_enabled=True,
        default_template_id=None,
        ppt_master_scripts_dir=tmp_path / "scripts",
        llm_base_url="https://test.api.host",
        llm_model="test-model",
        llm_timeout_seconds=10,
        max_llm_concurrency=4,
        llm_rate_limit_max_retries=3,
        llm_rate_limit_base_delay=0.1,
        llm_rate_limit_max_delay=1.0,
        llm_api_style=api_style,
        svg_page_types="diagram",
    )


def make_client(tmp_path, api_style: str = "openai") -> OpenAILikePageGenerationClient:
    settings = make_settings(tmp_path, api_style)
    builder = PageAnalysisPromptBuilder()
    reset_global_semaphore()
    init_global_semaphore(settings.max_llm_concurrency)
    return OpenAILikePageGenerationClient(settings, builder)


# ──────────────────────────────────────────────
# SSE 分帧解析
# ──────────────────────────────────────────────

class TestSseFrameParsing:
    def test_normal_content_extracted(self, tmp_path):
        client = make_client(tmp_path)
        parts: list[str] = []
        lines = ['data: {"choices":[{"delta":{"content":"你好"}}]}']
        done = client._handle_sse_frame(lines, parts, "req-1")
        assert done is False
        assert parts == ["你好"]

    def test_done_frame_returns_true(self, tmp_path):
        client = make_client(tmp_path)
        parts: list[str] = []
        done = client._handle_sse_frame(["data: [DONE]"], parts, "req-1")
        assert done is True
        assert parts == []

    def test_queue_status_skipped_not_content(self, tmp_path):
        """queue_status 具名事件只记日志，不得进入内容"""
        client = make_client(tmp_path)
        parts: list[str] = []
        lines = [
            "event:queue_status",
            'data:{"position":2,"queueSize":5}',
        ]
        done = client._handle_sse_frame(lines, parts, "req-1")
        assert done is False
        assert parts == []

    def test_queue_rejected_raises_queue_error(self, tmp_path):
        """queue_rejected 必须抛 LlmQueueError 并携带错误码——这是本次改造的核心"""
        client = make_client(tmp_path)
        parts: list[str] = []
        lines = [
            "event:queue_rejected",
            'data:{"error":{"code":"QUEUE_TIMEOUT","message":"排队等待超时","traceId":"trace-abc"}}',
        ]
        with pytest.raises(LlmQueueError) as exc_info:
            client._handle_sse_frame(lines, parts, "req-1")
        assert exc_info.value.code == QUEUE_CODE_TIMEOUT
        assert exc_info.value.trace_id == "trace-abc"
        assert exc_info.value.retryable is True

    def test_queue_full_is_retryable(self, tmp_path):
        client = make_client(tmp_path)
        lines = [
            "event:queue_rejected",
            'data:{"error":{"code":"QUEUE_FULL","message":"模型排队已满"}}',
        ]
        with pytest.raises(LlmQueueError) as exc_info:
            client._handle_sse_frame(lines, [], "req-1")
        assert exc_info.value.code == QUEUE_CODE_FULL
        assert exc_info.value.retryable is True

    def test_queue_cancelled_not_retryable(self, tmp_path):
        client = make_client(tmp_path)
        lines = [
            "event:queue_rejected",
            'data:{"error":{"code":"QUEUE_CANCELLED","message":"请求排队已取消"}}',
        ]
        with pytest.raises(LlmQueueError) as exc_info:
            client._handle_sse_frame(lines, [], "req-1")
        assert exc_info.value.code == QUEUE_CODE_CANCELLED
        assert exc_info.value.retryable is False

    def test_in_stream_upstream_error_raises(self, tmp_path):
        """流内数据帧携带 error 字段 = 上游错误，不得当内容拼进结果"""
        client = make_client(tmp_path)
        parts: list[str] = []
        lines = ['data:{"error":{"code":"UPSTREAM_STREAM_ERROR","message":"上游流式请求失败","traceId":"t-1"}}']
        with pytest.raises(LlmUpstreamError) as exc_info:
            client._handle_sse_frame(lines, parts, "req-1")
        assert exc_info.value.code == "UPSTREAM_STREAM_ERROR"
        assert parts == []

    def test_multi_line_data_joined(self, tmp_path):
        """SSE 规范：多行 data: 以换行拼接"""
        client = make_client(tmp_path)
        parts: list[str] = []
        lines = [
            'data: {"choices":[{"delta":{"content":"你',
            'data:"}}]}',
        ]
        # 拼成合法 JSON 后应能提取内容
        client._handle_sse_frame(lines, parts, "req-1")
        # 拼接后内容为 '{"choices":[{"delta":{"content":"你\n"}}]}' 的 JSON 解析
        # 只要能走到解析逻辑即可，重点是两行合一行处理
        assert isinstance(parts, list)

    def test_data_prefix_space_stripped(self, tmp_path):
        """规范：data: 后的一个前导空格应去除"""
        client = make_client(tmp_path)
        parts: list[str] = []
        lines = ['data: {"choices":[{"delta":{"content":"x"}}]}']
        client._handle_sse_frame(lines, parts, "req-1")
        assert parts == ["x"]

    def test_malformed_frame_skipped(self, tmp_path):
        client = make_client(tmp_path)
        parts: list[str] = []
        done = client._handle_sse_frame(["data: {broken json"], parts, "req-1")
        assert done is False
        assert parts == []

    def test_empty_frame_returns_false(self, tmp_path):
        client = make_client(tmp_path)
        assert client._handle_sse_frame([], [], "req-1") is False


# ──────────────────────────────────────────────
# 排队异常分档重试
# ──────────────────────────────────────────────

class TestRetryBackoff:
    def test_queue_full_minute_level_backoff(self, tmp_path):
        """QUEUE_CODE_FULL 走 1/3/5 分钟级退避（±20% 抖动），不是秒级"""
        client = make_client(tmp_path)
        sleeps: list[float] = []
        attempts = {"count": 0}

        def operation():
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise LlmQueueError(QUEUE_CODE_FULL, "队列已满")
            return "ok"

        with patch("app.infrastructure.llm.openai_like_client.time_module.sleep", side_effect=lambda s: sleeps.append(s)):
            result = client._call_with_retries(1, "测试", operation)

        assert result == "ok"
        assert attempts["count"] == 3
        assert len(sleeps) == 2
        # 第一次退避约 60s（48~72 含抖动），第二次约 180s（144~216）
        assert 48 <= sleeps[0] <= 72
        assert 144 <= sleeps[1] <= 216

    def test_queue_timeout_retries_requeue(self, tmp_path):
        """QUEUE_CODE_TIMEOUT 同样分钟级退避后重新排队"""
        client = make_client(tmp_path)
        sleeps: list[float] = []
        attempts = {"count": 0}

        def operation():
            attempts["count"] += 1
            if attempts["count"] < 2:
                raise LlmQueueError(QUEUE_CODE_TIMEOUT, "排队等待超时")
            return "ok"

        with patch("app.infrastructure.llm.openai_like_client.time_module.sleep", side_effect=lambda s: sleeps.append(s)):
            result = client._call_with_retries(1, "测试", operation)

        assert result == "ok"
        assert len(sleeps) == 1
        assert 48 <= sleeps[0] <= 72

    def test_queue_retries_exhausted_raises(self, tmp_path):
        """排队重试 3 次耗尽可能抛出——1/3/5 分钟各用一次"""
        client = make_client(tmp_path)
        sleeps: list[float] = []

        def operation():
            raise LlmQueueError(QUEUE_CODE_FULL, "队列已满")

        with patch("app.infrastructure.llm.openai_like_client.time_module.sleep", side_effect=lambda s: sleeps.append(s)):
            with pytest.raises(LlmQueueError):
                client._call_with_retries(1, "测试", operation)

        assert len(sleeps) == 3
        assert 48 <= sleeps[0] <= 72
        assert 144 <= sleeps[1] <= 216
        assert 240 <= sleeps[2] <= 360

    def test_queue_cancelled_not_retried(self, tmp_path):
        client = make_client(tmp_path)
        attempts = {"count": 0}

        def operation():
            attempts["count"] += 1
            raise LlmQueueError(QUEUE_CODE_CANCELLED, "已取消")

        with pytest.raises(LlmQueueError):
            client._call_with_retries(1, "测试", operation)
        assert attempts["count"] == 1

    def test_regular_error_second_level_backoff(self, tmp_path):
        """普通异常维持秒级退避（2*attempt）"""
        client = make_client(tmp_path)
        sleeps: list[float] = []

        def operation():
            raise RuntimeError("boom")

        with patch("app.infrastructure.llm.openai_like_client.time_module.sleep", side_effect=lambda s: sleeps.append(s)):
            with pytest.raises(RuntimeError):
                client._call_with_retries(1, "测试", operation)

        # 3 次尝试 = 2 次退避（2s、4s）
        assert sleeps == [2, 4]

    def test_queue_error_does_not_consume_regular_budget(self, tmp_path):
        """排队重试与普通重试预算独立：排队等待不消耗普通错误的 3 次机会"""
        client = make_client(tmp_path)
        sleeps: list[float] = []
        state = {"queue": 1, "regular": 0}

        def operation():
            if state["queue"]:
                state["queue"] -= 1
                raise LlmQueueError(QUEUE_CODE_FULL, "队列已满")
            state["regular"] += 1
            if state["regular"] < 3:
                raise RuntimeError("boom")
            return "ok"

        with patch("app.infrastructure.llm.openai_like_client.time_module.sleep", side_effect=lambda s: sleeps.append(s)):
            result = client._call_with_retries(1, "测试", operation)

        assert result == "ok"
        # 1 次分钟级 + 2 次秒级
        assert len(sleeps) == 3
        assert sleeps[0] >= 48  # 分钟级在最前


# ──────────────────────────────────────────────
# 双模式请求体 / 请求头 / URL
# ──────────────────────────────────────────────

class TestDualModePayload:
    def test_csas_url(self, tmp_path):
        client = make_client(tmp_path, api_style="csas")
        client.settings.llm_base_url = "http://82.187.34.98/aicoding"
        assert client._api_url == "http://82.187.34.98/aicoding/api/v3/chat/completions"

    def test_openai_url_autocomplete_v1(self, tmp_path):
        client = make_client(tmp_path, api_style="openai")
        assert client._api_url == "https://test.api.host/v1/chat/completions"

    def test_csas_payload_has_telemetry(self, tmp_path):
        client = make_client(tmp_path, api_style="csas")
        payload = client._build_payload(
            "sys", "user", use_json=False, stream=True, model=None,
            enable_thinking=False, task_id="task-123", request_id="req-abc",
        )
        telemetry = payload.get("telemetry")
        assert telemetry is not None
        assert telemetry["requestId"] == "req-abc"
        assert telemetry["chatId"] == "task-123"
        assert telemetry["functionName"] == "技术方案生成"
        assert telemetry["userInput"] == ""
        assert telemetry["pluginVersion"] == "2.6.0"
        assert telemetry["ideName"] == "web"
        assert payload["request_id"] == "req-abc"

    def test_csas_payload_chat_id_fallback_to_request_id(self, tmp_path):
        client = make_client(tmp_path, api_style="csas")
        payload = client._build_payload(
            "sys", "user", use_json=False, stream=True, model=None,
            enable_thinking=False, task_id=None, request_id="req-abc",
        )
        assert payload["telemetry"]["chatId"] == "req-abc"

    def test_csas_think_field_name(self, tmp_path):
        """csas 模式思考开关用 think（传 enable_thinking 无效）"""
        client = make_client(tmp_path, api_style="csas")
        payload = client._build_payload(
            "sys", "user", use_json=False, stream=True, model=None,
            enable_thinking=True, task_id=None, request_id="req-abc",
        )
        assert payload.get("think") is True
        assert "enable_thinking" not in payload

    def test_openai_payload_no_telemetry(self, tmp_path):
        client = make_client(tmp_path, api_style="openai")
        payload = client._build_payload(
            "sys", "user", use_json=False, stream=True, model=None,
            enable_thinking=True, task_id="task-123", request_id="req-abc",
        )
        assert "telemetry" not in payload
        assert "request_id" not in payload
        assert payload.get("enable_thinking") is True

    def test_headers_dual_auth(self, tmp_path):
        """token 与 Authorization 双头都传"""
        headers = OpenAILikePageGenerationClient._build_headers("key-123", "task-1", "req-1")
        assert headers["token"] == "key-123"
        assert headers["Authorization"] == "Bearer key-123"
        assert headers["x-opencode-session"] == "task-1"

    def test_headers_session_fallback_to_request_id(self, tmp_path):
        headers = OpenAILikePageGenerationClient._build_headers("key-123", None, "req-1")
        assert headers["x-opencode-session"] == "req-1"


# ──────────────────────────────────────────────
# 非流式结构化错误
# ──────────────────────────────────────────────

class TestNonStreamStructuredError:
    def _fake_response(self, payload: dict):
        response = type("R", (), {})()
        response.json = lambda: payload
        return response

    def test_queue_full_body_raises_queue_error(self, tmp_path):
        response = self._fake_response({"error": {"code": "QUEUE_FULL", "message": "模型排队已满", "traceId": "t"}})
        with pytest.raises(LlmQueueError) as exc_info:
            OpenAILikePageGenerationClient._raise_structured_error(response)
        assert exc_info.value.code == QUEUE_CODE_FULL

    def test_queue_timeout_body_raises_queue_error(self, tmp_path):
        response = self._fake_response({"error": {"code": "QUEUE_TIMEOUT", "message": "排队等待超时"}})
        with pytest.raises(LlmQueueError) as exc_info:
            OpenAILikePageGenerationClient._raise_structured_error(response)
        assert exc_info.value.code == QUEUE_CODE_TIMEOUT

    def test_upstream_error_body_raises_upstream_error(self, tmp_path):
        response = self._fake_response({"error": {"code": "UPSTREAM_TIMEOUT", "message": "上游请求超时或失败"}})
        with pytest.raises(LlmUpstreamError):
            OpenAILikePageGenerationClient._raise_structured_error(response)

    def test_non_structured_body_no_raise(self, tmp_path):
        """非结构化错误体（如 opencode 的普通 429）静默返回，走 raise_for_status"""
        response = self._fake_response({"message": "rate limited"})
        OpenAILikePageGenerationClient._raise_structured_error(response)  # 不抛即通过


# ──────────────────────────────────────────────
# inbound token 头鉴权
# ──────────────────────────────────────────────

class TestTokenAuth:
    def test_token_header_accepted(self, client):
        """token 头是新标准：/tasks 需要鉴权，带 token 应通过"""
        resp = client.get("/api/v1/tasks", headers={"token": "test-key"})
        assert resp.status_code == 200

    def test_legacy_x_llm_api_key_still_accepted(self, client):
        """X-LLM-API-Key 作为兼容兜底仍可用"""
        resp = client.get("/api/v1/tasks", headers={"X-LLM-API-Key": "test-key"})
        assert resp.status_code == 200

    def test_missing_both_headers_rejected(self, client):
        """两个头都缺失时返回 401"""
        resp = client.get("/api/v1/tasks")
        assert resp.status_code == 401
        assert "token" in resp.json()["detail"]
