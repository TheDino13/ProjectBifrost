"""
Project Bifrost — Sandboxed Model Context Protocol (MCP) Server for AI Agents.

Zero third-party dependencies (Python standard library only) for minimal attack surface.
Enforces strict read-only by default, optional human-approved `propose` mode,
URL/endpoint allowlisting, SSRF blocking, secret redaction, rate limiting, and audit logging.
"""

__version__ = "2.0.0"
