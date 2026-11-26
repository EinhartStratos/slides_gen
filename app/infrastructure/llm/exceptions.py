"""LLM 调用相关的异常类型。

区分两类上游故障：
- LlmQueueError：csas 排队代理的排队类错误（队列满/排队超时/被取消），
  需要分钟级退避后重新排队，由业务层重试循环处理。
- LlmUpstreamError：上游模型本身的失败（流式推流异常/上游超时），
  秒级退避即可，在 _call_llm 内部按网络错误同等重试。
"""
from __future__ import annotations

# csas 排队代理的错误码（见 ref/ModelQueueFrontend.md §5）
QUEUE_CODE_FULL = "QUEUE_FULL"
QUEUE_CODE_TIMEOUT = "QUEUE_TIMEOUT"
QUEUE_CODE_CANCELLED = "QUEUE_CANCELLED"
UPSTREAM_CODE_TIMEOUT = "UPSTREAM_TIMEOUT"
UPSTREAM_CODE_STREAM_ERROR = "UPSTREAM_STREAM_ERROR"
UPSTREAM_CODE_NON_2XX = "UPSTREAM_NON_2XX"

# 可分钟级退避重试的排队错误码
RETRYABLE_QUEUE_CODES = (QUEUE_CODE_FULL, QUEUE_CODE_TIMEOUT)


class LlmQueueError(Exception):
    """排队类错误：请求未能进入上游模型调用阶段。

    HTTP 层表现：流式为 SSE 流内 queue_rejected 具名事件（HTTP 200），
    非流式为 429/408/409 + 结构化错误体。
    """

    def __init__(self, code: str, message: str, trace_id: str | None = None) -> None:
        self.code = code
        self.trace_id = trace_id
        super().__init__(f"{code}: {message}" + (f" (traceId={trace_id})" if trace_id else ""))

    @property
    def retryable(self) -> bool:
        return self.code in RETRYABLE_QUEUE_CODES


class LlmUpstreamError(Exception):
    """上游模型调用失败（非排队原因），可按秒级退避重试。"""

    def __init__(self, code: str, message: str, trace_id: str | None = None) -> None:
        self.code = code
        self.trace_id = trace_id
        super().__init__(f"{code}: {message}" + (f" (traceId={trace_id})" if trace_id else ""))


class LlmInvalidOutputError(Exception):
    """LLM 返回内容不符合预期（如未提取到 SVG），按普通错误秒级重试。"""

    def __init__(self, message: str, raw_response: str | None = None) -> None:
        self.raw_response = raw_response
        super().__init__(message)
