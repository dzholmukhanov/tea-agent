"""Core assistant package for tea-agent."""

from .auth import (
    AuthConfigError,
    AuthorizationError,
    AuthRouter,
    ExecutionContext,
    GroupRecord,
    ToolDefinition,
    UserRecord,
)
from .hitl import (
    ApprovalAuthorizationError,
    ApprovalError,
    ApprovalExpiredError,
    ApprovalStateError,
    HITLDecision,
    HITLStore,
    PendingApproval,
    build_approval_keyboard,
    evaluate_hitl_policy,
    parse_approval_callback,
)
from .security import (
    format_untrusted_tool_output,
    is_untrusted_tool,
    wrap_tool_result_if_untrusted,
    wrap_untrusted_content,
)

__all__ = [
    "ApprovalAuthorizationError",
    "ApprovalError",
    "ApprovalExpiredError",
    "ApprovalStateError",
    "AuthConfigError",
    "AuthRouter",
    "AuthorizationError",
    "ExecutionContext",
    "GroupRecord",
    "HITLDecision",
    "HITLStore",
    "PendingApproval",
    "ToolDefinition",
    "UserRecord",
    "build_approval_keyboard",
    "evaluate_hitl_policy",
    "format_untrusted_tool_output",
    "is_untrusted_tool",
    "parse_approval_callback",
    "wrap_tool_result_if_untrusted",
    "wrap_untrusted_content",
]
