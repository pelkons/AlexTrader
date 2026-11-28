"""MCP server (stdio) that gives a sandboxed Hermes analyst the two things it may do outside its folder.

The analyst's terminal and files live in a Docker container that sees only the run folder, so it cannot
read the database, the limits or the code. `trader research` (market facts) and `trader check` (a dry run
of the risk engine on a draft report) run here, on the host, with fixed arguments and nothing else.

Run with the Hermes venv's python (it has `mcp`):  python trader_tools.py
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path

try:
    from mcp.server.mcpserver import MCPServer as FastMCP  # mcp >= 2
except ImportError:
    from mcp.server.fastmcp import FastMCP  # mcp 1.x

ROOT = Path(__file__).resolve().parents[2]
TRADER = os.environ.get("TRADER_BIN", str(ROOT / ".venv" / "bin" / "trader"))
SYMBOL = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
SCREENS = {"day_gainers", "day_losers", "most_actives", "growth_technology_stocks", "undervalued_growth_stocks",
           "aggressive_small_caps", "small_cap_gainers", "undervalued_large_caps"}
MAX_REPORT_BYTES = 200_000

mcp = FastMCP("trader-tools")


def _run(args: list[str], timeout: int = 300) -> str:
    env = dict(os.environ, PATH=f"{ROOT / '.venv' / 'bin'}:{os.environ.get('PATH', '')}")
    try:
        proc = subprocess.run([TRADER, *args], capture_output=True, text=True, timeout=timeout, env=env, cwd=ROOT,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return "ERROR: timeout"
    return (proc.stdout + proc.stderr).strip()[:60_000]


@mcp.tool()
def trader_research(what: str, symbols: list[str] | None = None) -> str:
    """Read-only market facts. what='market' (indexes, VIX, sectors), 'stock' (symbols: tickers), or
    'screen' (symbols: one screener name such as day_gainers, most_actives, undervalued_large_caps)."""
    if what == "market":
        return _run(["research", "market"])
    if what == "stock":
        syms = symbols or []
        if not syms or len(syms) > 20 or not all(SYMBOL.match(s) for s in syms):
            return "ERROR: give 1-20 tickers like AAPL or BRK.B"
        return _run(["research", "stock", *syms])
    if what == "screen":
        name = (symbols or ["most_actives"])[0]
        if name not in SCREENS:
            return f"ERROR: unknown screener, use one of {sorted(SCREENS)}"
        return _run(["research", "screen", name])
    return "ERROR: what must be market, stock or screen"


@mcp.tool()
def trader_check(report_json: str) -> str:
    """Validate a draft report.json (pass its full text) and show what the risk engine would do with each
    decision right now. Writes nothing."""
    if len(report_json.encode()) > MAX_REPORT_BYTES:
        return "ERROR: report too large"
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        f.write(report_json)
        path = f.name
    try:
        return _run(["check", path])
    finally:
        os.unlink(path)


if __name__ == "__main__":
    mcp.run()
