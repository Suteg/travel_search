"""Write the per-agent setup pages from landing/agents/prompts.json.

One source, many pages: each page is the agent's own setup text plus the shared
setup check and usage rules. Run after editing prompts.json:

    python3 scripts/build_agent_pages.py

Offline. The pages are checked in; tests/test_install_line.py fails when they drift.
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / "landing" / "agents"
BASE_URL = "https://viajante.felipebasurto.com/agents"


def render(agent: dict, shared: dict) -> str:
    parts = [f"viajante setup for {agent['label']}", "", agent["body"].strip()]
    if agent.get("mcp"):
        parts += ["", shared["setup"], "", shared["use"]]
    if agent.get("code"):
        parts += ["", shared["code"]]
    return "\n".join(parts) + "\n"


def index(agents: list[dict]) -> str:
    lines = [
        "viajante setup pages",
        "",
        "Pick the line that matches where you are, open its page, and follow it.",
        "",
    ]
    for agent in agents:
        lines.append(f"{agent['label']}: {BASE_URL}/{agent['id']}.txt")
    lines += [
        "",
        f"Guide: {BASE_URL}/guide.txt",
        f"Troubleshooting: {BASE_URL}/troubleshooting.txt",
    ]
    return "\n".join(lines) + "\n"


def main() -> None:
    data = json.loads((AGENTS / "prompts.json").read_text(encoding="utf-8"))
    agents = data["agents"]
    ids = [agent["id"] for agent in agents]
    if len(ids) != len(set(ids)):
        raise SystemExit("duplicate agent id in prompts.json")
    for agent in agents:
        (AGENTS / f"{agent['id']}.txt").write_text(render(agent, data), encoding="utf-8")
    (AGENTS / "index.txt").write_text(index(agents), encoding="utf-8")
    print(f"wrote {len(agents)} pages + index.txt")


if __name__ == "__main__":
    main()
