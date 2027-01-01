#!/usr/bin/env python3
"""Starts the Samsung Notes MCP server from a downloaded copy: python server.py [--http]"""

from pathlib import Path

from samsung_notes_mcp.server import *  # noqa: F401,F403  (tools stay callable as server.samsung_notes_...)
from samsung_notes_mcp.server import main

if __name__ == "__main__":
    main(secret_file=Path(__file__).resolve().parent / "http_secret.txt")
