"""The middle layer between Espalier and coding agents: adapters, fences, and the Espalier tools.

Built with Espalier itself: design/agent_run.mmd, design/guard.mmd, design/mcp.mmd.
"""
from espalier.agents.agent_run import AGENTS, AgentError, AgentRun, run_agent
from espalier.agents.guard import Verdict, guard
from espalier.agents.mcp import TOOLS, handle

__all__ = ["AGENTS", "AgentError", "AgentRun", "TOOLS", "Verdict", "guard", "handle", "run_agent"]
