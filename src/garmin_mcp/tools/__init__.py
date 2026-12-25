"""Tool modules. Each one exposes ``register(mcp, garmin)``."""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

from ..session import GarminSession
from . import activities, body, health, performance, profile, training, workout_edit

MODULES = (profile, activities, health, performance, body, training)
# Tools that change the account; registered only when writing is switched on.
WRITE_MODULES = (workout_edit,)


def register_all(mcp: MCPServer, garmin: GarminSession, *, write: bool = False) -> None:
    for module in MODULES + (WRITE_MODULES if write else ()):
        module.register(mcp, garmin)
