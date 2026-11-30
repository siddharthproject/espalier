"""The middle layer between Semantic OS and coding agents: adapters, fences, and the sos tools.

Built with Semantic OS itself: design/agent_run.mmd, design/guard.mmd, design/mcp.mmd.
"""
from semantic_os.agents.agent_run import AGENTS, AgentError, AgentRun, run_agent
from semantic_os.agents.guard import Verdict, guard
from semantic_os.agents.mcp import TOOLS, handle

__all__ = ["AGENTS", "AgentError", "AgentRun", "TOOLS", "Verdict", "guard", "handle", "run_agent"]
