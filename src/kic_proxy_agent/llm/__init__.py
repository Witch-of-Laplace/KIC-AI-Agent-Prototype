"""LLM Role 인터페이스 및 Mock/Real 백엔드 계층."""

from kic_proxy_agent.llm.claude_cli import ClaudeCLIError, ClaudeCLIQuotaError
from kic_proxy_agent.llm.client import (
    AgentLLMClient,
    MockAgentLLMClient,
    retry_with_backoff,
    validate_citations_deterministic,
    wrap_untrusted_document,
)
from kic_proxy_agent.llm.real_client import RealAgentLLMClient, make_llm_client
from kic_proxy_agent.llm.runtime import (
    CostTracker,
    LangfuseTracer,
    LLMCallRecord,
    ModelRole,
    RawLLMResponse,
    ResponseCache,
    estimate_cost,
)

__all__ = [
    "AgentLLMClient",
    "ClaudeCLIError",
    "ClaudeCLIQuotaError",
    "CostTracker",
    "LLMCallRecord",
    "LangfuseTracer",
    "MockAgentLLMClient",
    "ModelRole",
    "RawLLMResponse",
    "RealAgentLLMClient",
    "ResponseCache",
    "estimate_cost",
    "make_llm_client",
    "retry_with_backoff",
    "validate_citations_deterministic",
    "wrap_untrusted_document",
]
