from __future__ import annotations

import json
import logging
import random
import re
import time as time_module
import uuid
from typing import Callable, TypeVar

import httpx2

from app.core.config import Settings
from app.infrastructure.llm.base import BasePageGenerationClient, PagePlanResult, PageGenerationResult
from app.infrastructure.llm.concurrency import get_global_semaphore
from app.infrastructure.llm.exceptions import (
    LlmInvalidOutputError,
    LlmQueueError,
    LlmUpstreamError,
    QUEUE_CODE_CANCELLED,
    QUEUE_CODE_FULL,
    QUEUE_CODE_TIMEOUT,
)
from app.infrastructure.llm.prompt_builder import PageAnalysisPromptBuilder
from app.infrastructure.llm.structured_prompt_builder import build_structured_system_prompt, build_structured_user_prompt
from app.schemas.structured_generation import GeneratedElement, StructuredPageResult


logger = logging.getLogger(__name__)

# 排队错误的分钟级退避（秒）：1/3/5 分钟，±20% 抖动防止多页惊群重排
_QUEUE_RETRY_DELAYS = (60.0, 180.0, 300.0)
_REGULAR_MAX_ATTEMPTS = 3

_T = TypeVar("_T")


class OpenAILikePageGenerationClient(BasePageGenerationClient):
    def __init__(self, settings: Settings, prompt_builder: PageAnalysisPromptBuilder) -> None:
        self.settings = settings
        self.prompt_builder = prompt_builder

    @property
    def enabled(self) -> bool:
        return bool(self.settings.llm_base_url and self.settings.llm_model)

    @property
    def _is_csas(self) -> bool:
        """是否为 csas 排队代理模式（对应 LLM_API_STYLE=csas）。"""
        return getattr(self.settings, "llm_api_style", "openai") == "csas"

    @property
    def _api_url(self) -> str:
        base = self.settings.llm_base_url.rstrip("/")
        if self._is_csas:
            # csas 网关基址（如 http://host/aicoding）→ /api/v3/chat/completions
            return f"{base}/api/v3/chat/completions"
        if not base.endswith("/v1"):
            base = f"{base}/v1"
        return f"{base}/chat/completions"

    def _build_payload(
        self,
        system_prompt: str,
        user_prompt: str,
        use_json: bool,
        stream: bool,
        model: str | None,
        enable_thinking: bool,
        task_id: str | None,
        request_id: str,
    ) -> dict:
        """组装 chat/completions 请求体。csas 模式额外携带排队标识与 telemetry。"""
        payload: dict = {
            "model": model or self.settings.llm_model,
            "temperature": 0.2,
            "stream": stream,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if enable_thinking:
            # 字段名按上游分叉：csas 用 think（传 enable_thinking 无效），opencode 用 enable_thinking
            payload["think" if self._is_csas else "enable_thinking"] = True
        if use_json:
            payload["response_format"] = {"type": "json_object"}
        if self._is_csas:
            # 排队队列以 request_id 为元素标识，便于与服务端日志对齐排障
            payload["request_id"] = request_id
            payload["telemetry"] = {
                "requestId": request_id,
                "chatId": task_id or request_id,
                "name": "",
                "pluginVersion": "2.6.0",
                "userInput": "",
                "chatType": "2",
                "extraInfo": {"type": "chat", "skipForm": True, "answeredSlots": None, "formCount": 0},
                "functionName": "技术方案生成",
                "ideName": "web",
                "ideVersion": "1.0",
            }
        return payload

    @staticmethod
    def _build_headers(api_key: str, task_id: str | None, request_id: str) -> dict:
        """组装请求头。token 与 Authorization 双头都传（csas 认 token，opencode 认 Bearer）。"""
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "token": api_key,
            # opencode 只要求该头存在，填 task_id 兼具排障价值；无任务上下文时回退 requestId
            "x-opencode-session": task_id or request_id,
        }

    def _call_llm(
        self,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
        use_json: bool = False,
        stream: bool = True,
        model: str | None = None,
        enable_thinking: bool = False,
        task_id: str | None = None,
    ) -> str:
        """带全局并发控制和限流退避的 LLM 调用。

        信号量在 LLM 请求期间持有（含重试），请求完成后释放。
        排队类错误（LlmQueueError）不在此处重试，直接抛给业务层做分钟级退避，
        避免占住信号量睡觉；429 限流与上游/网络错误做秒级退避重试。
        """
        request_id = uuid.uuid4().hex
        payload = self._build_payload(
            system_prompt, user_prompt, use_json, stream, model, enable_thinking, task_id, request_id,
        )
        headers = self._build_headers(api_key, task_id, request_id)
        timeout = httpx2.Timeout(self.settings.llm_timeout_seconds, connect=30.0)

        max_retries = self.settings.llm_rate_limit_max_retries
        base_delay = self.settings.llm_rate_limit_base_delay
        max_delay = self.settings.llm_rate_limit_max_delay

        semaphore = get_global_semaphore()
        semaphore.acquire()
        try:
            for attempt in range(1, max_retries + 1):
                try:
                    if stream:
                        return self._call_stream(payload, headers, timeout, request_id)
                    return self._call_non_stream(payload, headers, timeout, request_id)
                except LlmQueueError:
                    # 排队类错误直接抛出：业务层做分钟级退避，此处（持有信号量）不久睡
                    raise
                except LlmUpstreamError as exc:
                    delay = min(base_delay * (2 ** (attempt - 1)) + random.uniform(0, 1), max_delay)
                    logger.warning(
                        "LLM 上游错误 (requestId=%s, attempt=%s/%s): %s，等待 %.1fs 后重试",
                        request_id, attempt, max_retries, exc, delay,
                    )
                    if attempt < max_retries:
                        time_module.sleep(delay)
                        continue
                    raise
                except httpx2.HTTPStatusError as exc:
                    status_code = exc.response.status_code
                    if status_code == 429:
                        delay = self._calculate_backoff(exc.response, attempt, base_delay, max_delay)
                        logger.warning(
                            "LLM 请求被限流 (429, attempt=%s/%s)，等待 %.1fs 后重试",
                            attempt, max_retries, delay,
                        )
                        time_module.sleep(delay)
                        continue
                    logger.error(
                        "LLM 请求返回 HTTP %s (attempt=%s/%s)，URL=%s，响应体=%s",
                        status_code, attempt, max_retries, exc.request.url,
                        getattr(exc.response, "_text", repr(exc)),
                    )
                    raise
                except (httpx2.ConnectError, httpx2.ReadTimeout, httpx2.WriteTimeout) as exc:
                    delay = min(base_delay * (2 ** (attempt - 1)) + random.uniform(0, 1), max_delay)
                    logger.warning(
                        "LLM 请求网络错误 (attempt=%s/%s): %s，等待 %.1fs 后重试",
                        attempt, max_retries, exc, delay,
                    )
                    if attempt < max_retries:
                        time_module.sleep(delay)
                        continue
                    raise
            raise RuntimeError(f"LLM 请求在 {max_retries} 次重试后仍被限流")
        finally:
            semaphore.release()

    @staticmethod
    def _calculate_backoff(
        response: httpx2.Response,
        attempt: int,
        base_delay: float,
        max_delay: float,
    ) -> float:
        """计算退避时间：优先读 Retry-After，无则指数退避+随机抖动。"""
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                delay = float(retry_after)
            except ValueError:
                delay = base_delay * (2 ** (attempt - 1))
        else:
            delay = base_delay * (2 ** (attempt - 1)) + random.uniform(0, 1)
        return min(delay, max_delay)

    def _call_stream(self, payload: dict, headers: dict, timeout: httpx2.Timeout, request_id: str) -> str:
        """流式调用，按 SSE 规范分帧解析。

        以空行为帧分隔，帧内识别 event:/data: 行。
        queue_status 具名事件只记日志；queue_rejected 具名事件抛 LlmQueueError；
        混在数据帧里的上游错误（UPSTREAM_*）抛 LlmUpstreamError。
        """
        content_parts: list[str] = []
        # 排队位置去重状态：只在名次变化时打 INFO，避免 20s 心跳刷日志
        queue_state: dict = {"last_position": None}
        with httpx2.Client(timeout=timeout) as client:
            with client.stream(
                "POST",
                self._api_url,
                json=payload,
                headers=headers,
            ) as response:
                if response.status_code >= 400:
                    body = response.read()
                    body_text = body.decode("utf-8", errors="replace")
                    logger.error(
                        "LLM 流式请求返回 HTTP %s，URL=%s，响应体=%s",
                        response.status_code, self._api_url, body_text,
                    )
                    response.raise_for_status()
                frame_lines: list[str] = []
                done = False
                for line in response.iter_lines():
                    line = line.rstrip("\r")
                    if line:
                        frame_lines.append(line)
                        continue
                    # 空行 = 一帧结束
                    if not frame_lines:
                        continue
                    if self._handle_sse_frame(frame_lines, content_parts, request_id, queue_state):
                        done = True
                        break
                    frame_lines = []
                if not done and frame_lines:
                    # 连接关闭时冲刷尾部残余帧
                    self._handle_sse_frame(frame_lines, content_parts, request_id, queue_state)
        return "".join(content_parts)

    def _handle_sse_frame(
        self,
        lines: list[str],
        content_parts: list[str],
        request_id: str,
        queue_state: dict | None = None,
    ) -> bool:
        """处理一个 SSE 帧。返回 True 表示收到 [DONE] 应结束读取。

        排队/上游错误以异常抛出，由调用方按类型分档处理。
        """
        event = "message"
        data_lines: list[str] = []
        for line in lines:
            if line.startswith("event:"):
                event = line[len("event:"):].strip()
            elif line.startswith("data:"):
                value = line[len("data:"):]
                if value.startswith(" "):
                    value = value[1:]
                data_lines.append(value)
            # 忽略 id: / retry: / 注释行（: 开头）
        data = "\n".join(data_lines)

        if event == "queue_status":
            try:
                status = json.loads(data)
                position = status.get("position")
                if queue_state is None or position != queue_state.get("last_position"):
                    logger.info(
                        "LLM 排队中 (requestId=%s): position=%s queueSize=%s",
                        request_id, position, status.get("queueSize"),
                    )
                if queue_state is not None:
                    queue_state["last_position"] = position
            except json.JSONDecodeError:
                logger.debug("跳过无法解析的 queue_status 帧: %s", data[:80])
            return False

        if event == "queue_rejected":
            error = self._parse_error_payload(data)
            logger.warning(
                "LLM 排队被拒 (requestId=%s): %s %s",
                request_id, error["code"], error["message"],
            )
            raise LlmQueueError(error["code"], error["message"], error.get("trace_id"))

        # 无名事件：模型数据帧或结束标记
        if not data.strip():
            return False
        if data.strip() == "[DONE]":
            return True

        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            logger.debug("跳过无法解析的 SSE 数据帧: %s", data[:80])
            return False
        if isinstance(chunk, dict) and isinstance(chunk.get("error"), dict):
            # 流内上游错误（UPSTREAM_STREAM_ERROR / UPSTREAM_TIMEOUT 等），HTTP 恒 200 不代表成功
            error = chunk["error"]
            raise LlmUpstreamError(
                str(error.get("code", "UPSTREAM_ERROR")),
                str(error.get("message", "上游错误")),
                error.get("traceId") or error.get("trace_id"),
            )
        try:
            choices = chunk.get("choices") or [{}]
            if not choices:
                return False
            delta = choices[0].get("delta", {})
            text = delta.get("content")
            if text:
                content_parts.append(text)
        except (IndexError, AttributeError):
            logger.debug("跳过结构异常的 SSE 数据帧: %s", data[:80])
        return False

    @staticmethod
    def _parse_error_payload(data: str) -> dict:
        """解析 csas 统一错误体 {"error":{"code","message","traceId"}}。"""
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            payload = None
        error = payload.get("error") if isinstance(payload, dict) else None
        if not isinstance(error, dict):
            return {"code": "UNKNOWN", "message": data[:200], "trace_id": None}
        return {
            "code": str(error.get("code", "UNKNOWN")),
            "message": str(error.get("message", "")),
            "trace_id": error.get("traceId") or error.get("trace_id"),
        }

    @staticmethod
    def _raise_structured_error(response: httpx2.Response) -> None:
        """非流式错误体若为 csas 结构化错误（排队/上游），转为对应异常抛出。

        无法识别时静默返回，由调用方走 raise_for_status。
        """
        try:
            payload = response.json()
        except Exception:
            return
        error = payload.get("error") if isinstance(payload, dict) else None
        if not isinstance(error, dict):
            return
        code = str(error.get("code", ""))
        message = str(error.get("message", ""))
        trace_id = error.get("traceId") or error.get("trace_id")
        if code in (QUEUE_CODE_FULL, QUEUE_CODE_TIMEOUT, QUEUE_CODE_CANCELLED):
            raise LlmQueueError(code, message, trace_id)
        if code.startswith("UPSTREAM_"):
            raise LlmUpstreamError(code, message, trace_id)

    def _call_non_stream(self, payload: dict, headers: dict, timeout: httpx2.Timeout, request_id: str) -> str:
        payload["stream"] = False
        with httpx2.Client(timeout=timeout) as client:
            response = client.post(self._api_url, json=payload, headers=headers)
            if response.status_code >= 400:
                self._raise_structured_error(response)
            response.raise_for_status()
            model_payload = response.json()
            return model_payload["choices"][0]["message"]["content"]

    def _call_with_retries(self, page_no: int, label: str, operation: Callable[[], _T]) -> _T:
        """统一的 LLM 业务调用重试封装，按错误类型分档退避。

        - 排队错误（QUEUE_FULL/QUEUE_TIMEOUT）：分钟级退避（1/3/5 分钟 + ±20% 抖动），
          最多重试 3 次。退避发生在业务层，此时 _call_llm 已释放全局信号量，
          不会占住并发槽睡觉。
        - 排队取消等其他排队码：不重试，直接抛出。
        - 其他异常（网络/上游/解析）：秒级退避（2*attempt），最多 3 次尝试。
        两类预算独立计数：排队等待不消耗普通错误的重试次数。
        """
        regular_attempt = 0
        queue_attempt = 0
        while True:
            try:
                return operation()
            except LlmQueueError as exc:
                if not exc.retryable or queue_attempt >= len(_QUEUE_RETRY_DELAYS):
                    raise
                delay = _QUEUE_RETRY_DELAYS[queue_attempt] * random.uniform(0.8, 1.2)
                queue_attempt += 1
                logger.warning(
                    "LLM %s 排队被拒 (page=%s, %s)，%.1f 分钟后重新排队 (%s/%s)",
                    label, page_no, exc, delay / 60, queue_attempt, len(_QUEUE_RETRY_DELAYS),
                )
                time_module.sleep(delay)
            except Exception as exc:
                regular_attempt += 1
                if regular_attempt >= _REGULAR_MAX_ATTEMPTS:
                    raise
                delay = 2 * regular_attempt
                logger.warning(
                    "LLM %s 失败 (page=%s, attempt=%s/%s): %s: %s，%ss 后重试",
                    label, page_no, regular_attempt, _REGULAR_MAX_ATTEMPTS,
                    type(exc).__name__, exc, delay,
                )
                time_module.sleep(delay)

    def plan_single_page(
        self,
        api_key: str,
        requirement_text: str,
        page_no: int,
        page_name: str,
        svg_content: str,
        total_pages: int = 0,
        model: str | None = None,
        enable_thinking: bool = False,
        check_rules_text: str = "",
        page_generation_rules_text: str = "",
        custom_requirements: str = "",
        task_id: str | None = None,
    ) -> PagePlanResult:
        if not self.enabled or not api_key.strip():
            return self._plan_fallback_single(page_no, page_name, total_pages)

        def _operation() -> PagePlanResult:
            content = self._call_llm(
                api_key=api_key,
                system_prompt=self.prompt_builder.build_plan_system_prompt(
                    check_rules_text=check_rules_text,
                    page_generation_rules_text=page_generation_rules_text,
                    custom_requirements=custom_requirements,
                ),
                user_prompt=self.prompt_builder.build_plan_user_prompt(
                    requirement_text=requirement_text,
                    page_no=page_no,
                    page_name=page_name,
                    svg_content=svg_content,
                    page_generation_rules_text=page_generation_rules_text,
                    custom_requirements=custom_requirements,
                ),
                use_json=True,
                stream=True,
                model=model,
                enable_thinking=enable_thinking,
                task_id=task_id,
            )
            logger.info("LLM 页面规划返回 (page=%s): %s", page_no, content[:200])
            plan = self._parse_single_plan_response(content, page_no, page_name)
            if not plan.should_generate:
                logger.info("第 %s 页跳过，原因: %s", page_no, plan.skip_reason)
            return plan

        try:
            return self._call_with_retries(page_no, "页面规划", _operation)
        except Exception as exc:
            logger.warning("LLM 页面规划重试仍失败 (page=%s)，回退启发式逻辑: %s", page_no, exc)
            return self._plan_fallback_single(page_no, page_name, total_pages)

    def generate_page_svg(
        self,
        api_key: str,
        requirement_text: str,
        page_no: int,
        page_name: str,
        page_type: str,
        page_title: str,
        svg_content: str,
        model: str | None = None,
        enable_thinking: bool = False,
        check_rules_text: str = "",
        page_generation_rules_text: str = "",
        custom_requirements: str = "",
        task_id: str | None = None,
    ) -> PageGenerationResult:
        if not self.enabled or not api_key.strip():
            return self._generate_fallback(page_no, page_name)

        def _operation() -> PageGenerationResult:
            content = self._call_llm(
                api_key=api_key,
                system_prompt=self.prompt_builder.build_generate_system_prompt(
                    page_type,
                    check_rules_text=check_rules_text,
                    page_generation_rules_text=page_generation_rules_text,
                    custom_requirements=custom_requirements,
                ),
                user_prompt=self.prompt_builder.build_generate_user_prompt(
                    requirement_text=requirement_text,
                    page_no=page_no,
                    page_name=page_name,
                    page_type=page_type,
                    page_title=page_title,
                    svg_content=svg_content,
                    page_generation_rules_text=page_generation_rules_text,
                    custom_requirements=custom_requirements,
                ),
                model=model,
                enable_thinking=enable_thinking,
                task_id=task_id,
            )
            svg_text = self._extract_svg(content)
            if not svg_text:
                raise LlmInvalidOutputError("LLM 返回内容中未找到有效 SVG", raw_response=content)
            return PageGenerationResult(
                page_no=page_no,
                page_name=page_name,
                generated_svg=svg_text,
                decision_source="llm",
                raw_response_text=content,
            )

        try:
            return self._call_with_retries(page_no, "页面生成", _operation)
        except Exception as exc:
            raw_response = getattr(exc, "raw_response", None) or f"重试多次仍失败: {exc}"
            logger.warning("LLM 页面生成重试仍失败 (page=%s)，该页将不输出: %s", page_no, exc)
            return self._generate_failed(page_no, page_name, raw_response=raw_response)

    def generate_diagram_svg(
        self,
        api_key: str,
        requirement_text: str,
        page_no: int,
        page_name: str,
        page_title: str,
        model: str | None = None,
        enable_thinking: bool = False,
        check_rules_text: str = "",
        page_generation_rules_text: str = "",
        custom_requirements: str = "",
        task_id: str | None = None,
    ) -> PageGenerationResult:
        """生成单张图形 SVG（不依赖模板整页 SVG）。"""
        if not self.enabled or not api_key.strip():
            return self._generate_fallback_diagram(page_no, page_name)

        def _operation() -> PageGenerationResult:
            content = self._call_llm(
                api_key=api_key,
                system_prompt=self.prompt_builder.build_diagram_system_prompt(
                    check_rules_text=check_rules_text,
                    page_generation_rules_text=page_generation_rules_text,
                    custom_requirements=custom_requirements,
                ),
                user_prompt=self.prompt_builder.build_diagram_user_prompt(
                    requirement_text=requirement_text,
                    page_no=page_no,
                    page_name=page_name,
                    page_title=page_title,
                    page_generation_rules_text=page_generation_rules_text,
                    custom_requirements=custom_requirements,
                ),
                model=model,
                enable_thinking=enable_thinking,
                task_id=task_id,
            )
            svg_text = self._extract_svg(content)
            if not svg_text:
                raise LlmInvalidOutputError("LLM 返回内容中未找到有效 SVG", raw_response=content)
            return PageGenerationResult(
                page_no=page_no,
                page_name=page_name,
                generated_svg=svg_text,
                decision_source="llm",
                raw_response_text=content,
            )

        try:
            return self._call_with_retries(page_no, "图形生成", _operation)
        except Exception as exc:
            raw_response = getattr(exc, "raw_response", None) or f"重试多次仍失败: {exc}"
            logger.warning("LLM 图形生成重试仍失败 (diagram page=%s)，该页将不输出: %s", page_no, exc)
            return self._generate_failed(page_no, page_name, raw_response=raw_response)

    def _generate_fallback_diagram(self, page_no: int, page_name: str) -> PageGenerationResult:
        """LLM 未配置时的安全 fallback：返回一张占位示意图。"""
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 900 320" width="900" height="320">'
            '<rect x="50" y="80" width="120" height="40" fill="#ffcccc" stroke="#d32f2f"/>'
            '<text x="110" y="105" font-size="14" text-anchor="middle" fill="#333">产品A</text>'
            '<rect x="250" y="80" width="120" height="40" fill="#e3f2fd" stroke="#1976d2"/>'
            '<text x="310" y="105" font-size="14" text-anchor="middle" fill="#333">产品B</text>'
            '<line x1="170" y1="100" x2="250" y2="100" stroke="#1976d2" stroke-width="2" marker-end="url(#arrow)"/>'
            '<defs><marker id="arrow" markerWidth="10" markerHeight="10" refX="9" refY="3" orient="auto" markerUnits="strokeWidth">'
            '<path d="M0,0 L0,6 L9,3 z" fill="#1976d2"/></marker></defs>'
            '<text x="450" y="220" font-size="18" text-anchor="middle" fill="#999">（LLM 未配置，使用占位图形）</text>'
            '</svg>'
        )
        return PageGenerationResult(
            page_no=page_no,
            page_name=page_name,
            generated_svg=svg,
            decision_source="fallback",
            raw_response_text=None,
        )

    def generate_page_content(
        self,
        api_key: str,
        requirement_text: str,
        page_no: int,
        page_name: str,
        page_rule: dict,
        model: str | None = None,
        enable_thinking: bool = False,
        check_rules_text: str = "",
        page_generation_rules_text: str = "",
        custom_requirements: str = "",
        task_id: str | None = None,
    ) -> StructuredPageResult:
        """结构化内容生成：LLM 输出 JSON（文本/表格），不输出 SVG。"""
        if not self.enabled or not api_key.strip():
            return StructuredPageResult(
                page_no=page_no,
                should_generate=False,
                skip_reason="LLM 未配置或 API Key 为空",
                elements=[],
            )

        def _operation() -> StructuredPageResult:
            content = self._call_llm(
                api_key=api_key,
                system_prompt=build_structured_system_prompt(
                    check_rules_text=check_rules_text,
                    page_generation_rules_text=page_generation_rules_text,
                    custom_requirements=custom_requirements,
                ),
                user_prompt=build_structured_user_prompt(
                    requirement_text,
                    page_rule,
                    page_generation_rules_text=page_generation_rules_text,
                    custom_requirements=custom_requirements,
                ),
                use_json=True,
                stream=True,
                model=model,
                enable_thinking=enable_thinking,
                task_id=task_id,
            )
            logger.info("LLM 结构化生成返回 (page=%s): %s", page_no, content[:200])
            return self._parse_structured_result(content, page_no)

        try:
            return self._call_with_retries(page_no, "结构化生成", _operation)
        except Exception as exc:
            # 重试耗尽必须抛异常而不是返回"跳过"——LLM 故障与"模型主动判断不生成"
            # 语义不同，前者应记为页级失败，让任务状态能如实反映失败
            raise RuntimeError(f"LLM 结构化生成重试多次仍失败 (page={page_no}): {exc}") from exc

    @staticmethod
    def _parse_structured_result(content: str, page_no: int) -> StructuredPageResult:
        """解析 LLM 返回的结构化 JSON。"""
        cleaned = content.strip()
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].startswith("```"):
                lines = lines[:-1]
            cleaned = "\n".join(lines).strip()
        data = json.loads(cleaned)
        if isinstance(data, list):
            data = data[0] if data else {}
        if "page_no" not in data:
            data["page_no"] = page_no
        elements = []
        for element_data in data.get("elements", []):
            elements.append(GeneratedElement(
                id=str(element_data.get("id", "")),
                type=str(element_data.get("type", "text")),
                content=element_data.get("content"),
                headers=element_data.get("headers"),
                rows=element_data.get("rows"),
            ))
        return StructuredPageResult(
            page_no=int(data.get("page_no", page_no)),
            should_generate=bool(data.get("should_generate", True)),
            skip_reason=str(data.get("skip_reason", "")),
            elements=elements,
        )

    @staticmethod
    def _parse_single_plan_response(content: str, page_no: int, page_name: str) -> PagePlanResult:
        cleaned = content.strip()
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].startswith("```"):
                lines = lines[:-1]
            cleaned = "\n".join(lines).strip()
        data = json.loads(cleaned)
        if isinstance(data, list):
            data = data[0] if data else {}
        return PagePlanResult(
            page_no=page_no,
            page_name=page_name,
            should_generate=bool(data.get("should_generate", True)),
            skip_reason=str(data.get("skip_reason", "")),
            page_type=str(data.get("page_type", "content")),
            page_title=str(data.get("page_title", "")),
            decision_source="llm",
            raw_response_text=content,
        )

    @staticmethod
    def _plan_fallback_single(page_no: int, page_name: str, total_pages: int = 0) -> PagePlanResult:
        if page_no == 1:
            page_type = "cover"
        elif total_pages > 0 and page_no == total_pages:
            page_type = "end"
        elif "目录" in page_name or "toc" in page_name.lower():
            page_type = "toc"
        elif any(kw in page_name for kw in ["架构", "流程", "时序", "图"]):
            page_type = "diagram"
        else:
            page_type = "content"
        return PagePlanResult(
            page_no=page_no,
            page_name=page_name,
            should_generate=True,
            skip_reason="",
            page_type=page_type,
            page_title=page_name,
            decision_source="heuristic",
        )

    @staticmethod
    def _extract_svg(content: str) -> str | None:
        cleaned = content.strip()
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].startswith("```"):
                lines = lines[:-1]
            cleaned = "\n".join(lines).strip()
        match = re.search(r"<svg[\s>].*</svg>", cleaned, re.DOTALL | re.IGNORECASE)
        if match:
            return match.group(0).strip()
        if cleaned.startswith("<svg") or cleaned.startswith("<?xml"):
            return cleaned
        return None

    @staticmethod
    def _generate_fallback(page_no: int, page_name: str, raw_response: str | None = None) -> PageGenerationResult:
        return PageGenerationResult(
            page_no=page_no,
            page_name=page_name,
            generated_svg=None,
            decision_source="heuristic",
            raw_response_text=raw_response,
        )

    @staticmethod
    def _generate_failed(page_no: int, page_name: str, raw_response: str | None = None) -> PageGenerationResult:
        return PageGenerationResult(
            page_no=page_no,
            page_name=page_name,
            generated_svg=None,
            decision_source="failed",
            raw_response_text=raw_response,
        )
