"""freefall — Local-first, open-weights real-time desktop agent for macOS."""

from freefall.agent import AgentConfig, AgentResult, FreefallAgent
from freefall.client import FreefallClient, default_socket_path, find_core_binary
from freefall.protocol import (
    AXElement,
    AXRect,
    AXSnapshot,
    CapturedFrame,
    CoreConnectionError,
    CoreEvent,
    CoreNotFoundError,
    DisplayGeometry,
    FreefallError,
    FreefallRPCError,
    HealthStatus,
    PermissionsStatus,
    SafetyConfig,
    SafetyStatus,
)

__version__ = "0.1.0"

__all__ = [
    "AXElement",
    "AXRect",
    "AXSnapshot",
    "AgentConfig",
    "AgentResult",
    "CapturedFrame",
    "CoreConnectionError",
    "CoreEvent",
    "CoreNotFoundError",
    "DisplayGeometry",
    "FreefallAgent",
    "FreefallClient",
    "FreefallError",
    "FreefallRPCError",
    "HealthStatus",
    "PermissionsStatus",
    "SafetyConfig",
    "SafetyStatus",
    "__version__",
    "default_socket_path",
    "find_core_binary",
]
