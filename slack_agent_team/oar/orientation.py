"""Without-a-Session Runtime Orientation Probes (@botiverse/oar orientation).

Answers setup, health, installation, capability-matrix, and model-catalog
questions across every supported runtime in one bounded, token-free call.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any

from slack_agent_team.oar.kernel import RUNTIME_CAPABILITIES, SessionCapabilities
from slack_agent_team.runtime.drivers import (
    CLAUDE_EFFORTS,
    CODEX_EFFORTS,
    DEFAULT_OPENAI_MODEL,
    OPENAI_EFFORTS,
)


@dataclass(frozen=True)
class InstallationProbe:
    runtime: str
    kind: str  # "available" | "missing" | "api_only"
    executable: str = ""
    version: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "runtime": self.runtime,
            "kind": self.kind,
            "executable": self.executable,
            "version": self.version,
        }


def _binary_version(binary_path: str, timeout: float = 2.5) -> str:
    if not binary_path:
        return ""
    try:
        proc = subprocess.run(
            [binary_path, "--version"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    output = (proc.stdout or proc.stderr or "").strip()
    first = next((ln.strip() for ln in output.splitlines() if ln.strip()), "")
    return first[:120]


def probe_runtime_installation(
    runtime: str, *, include_version: bool = False
) -> InstallationProbe:
    """Check whether a runtime's CLI harness is installed on this host."""
    key = str(runtime or "").strip().lower()
    if key == "openai":
        return InstallationProbe(runtime="openai", kind="api_only")
    binary_name = "claude" if key == "claude" else "codex" if key == "codex" else key
    resolved = shutil.which(binary_name) or ""
    if not resolved:
        return InstallationProbe(runtime=key, kind="missing")
    version = _binary_version(resolved) if include_version else ""
    return InstallationProbe(
        runtime=key,
        kind="available",
        executable=resolved,
        version=version,
    )


def probe_all_runtimes_orientation(
    *, include_versions: bool = False, environ: dict[str, str] | None = None
) -> dict[str, dict[str, Any]]:
    """Bounded orientation snapshot across all supported runtimes (OAR style)."""
    env = os.environ if environ is None else environ
    efforts_map: dict[str, list[str]] = {
        "claude": sorted(CLAUDE_EFFORTS),
        "codex": sorted(CODEX_EFFORTS),
        "openai": sorted(OPENAI_EFFORTS),
    }
    defaults_map: dict[str, str] = {
        "claude": "",
        "codex": "",
        "openai": DEFAULT_OPENAI_MODEL,
    }
    report: dict[str, dict[str, Any]] = {}
    for name in ("claude", "codex", "openai"):
        install = probe_runtime_installation(
            name, include_version=include_versions
        )
        caps: SessionCapabilities = RUNTIME_CAPABILITIES[name]
        auth_hint = "cli_managed"
        if name == "openai":
            has_key_or_proxy = bool(
                env.get("OPENAI_API_KEY") or env.get("OPENAI_BASE_URL")
            )
            auth_hint = "configured" if has_key_or_proxy else "missing_env"
        report[name] = {
            "installation": install.to_dict(),
            "auth_kind": auth_hint,
            "default_model": defaults_map[name],
            "valid_efforts": efforts_map[name],
            "capabilities": {
                "supports_steer": caps.supports_steer,
                "supports_queue": caps.supports_queue,
                "supports_withdraw": caps.supports_withdraw,
                "supports_native_compaction": caps.supports_native_compaction,
                "supports_local_tools": caps.supports_local_tools,
                "supports_mcp_tools": caps.supports_mcp_tools,
                "attribution_tier": caps.attribution_tier,
                "refused_options": sorted(caps.refused_options),
            },
        }
    return report
