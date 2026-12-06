"""Open Agent Runtime (OAR) layer inspired by @botiverse/oar.

Provides:
- ``SessionKernel``, ``RecordEnvelope``, ``ControlOutcome``, ``UnsupportedOptionError``,
  ``FailureClass``, ``failure_advice``, ``RUNTIME_CAPABILITIES``, ``validate_session_options``
- ``fold_session_view``, ``fold_tool_activity``, ``fold_usage``
- ``probe_runtime_installation``, ``probe_all_runtimes_orientation``
- ``ScriptedRuntime``, ``ScriptedSession``, ``ScriptedTurnResult``, ``ScriptedToolCall``
"""

from slack_agent_team.oar.kernel import (
    RUNTIME_CAPABILITIES,
    ControlAction,
    ControlOutcome,
    FailureAdvice,
    FailureClass,
    RecordEnvelope,
    RejectionCode,
    SessionCapabilities,
    SessionKernel,
    UnsupportedOptionError,
    classify_failure_class,
    failure_advice,
    redact_payload,
    validate_session_options,
)
from slack_agent_team.oar.observe import (
    SessionView,
    ToolActivityView,
    UsageView,
    fold_session_view,
    fold_tool_activity,
    fold_usage,
)
from slack_agent_team.oar.orientation import (
    InstallationProbe,
    probe_all_runtimes_orientation,
    probe_runtime_installation,
)
from slack_agent_team.oar.testing import (
    ScriptedRuntime,
    ScriptedSession,
    ScriptedToolCall,
    ScriptedTurnResult,
)

__all__ = [
    "ControlAction",
    "ControlOutcome",
    "FailureAdvice",
    "FailureClass",
    "InstallationProbe",
    "RUNTIME_CAPABILITIES",
    "RecordEnvelope",
    "RejectionCode",
    "ScriptedRuntime",
    "ScriptedSession",
    "ScriptedToolCall",
    "ScriptedTurnResult",
    "SessionCapabilities",
    "SessionKernel",
    "SessionView",
    "ToolActivityView",
    "UnsupportedOptionError",
    "UsageView",
    "classify_failure_class",
    "failure_advice",
    "fold_session_view",
    "fold_tool_activity",
    "fold_usage",
    "probe_all_runtimes_orientation",
    "probe_runtime_installation",
    "redact_payload",
    "validate_session_options",
]
