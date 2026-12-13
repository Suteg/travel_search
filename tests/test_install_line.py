"""The MCP install line agrees across the copies AGENTS.md names; agent pages match their source.

Offline. Reads the checked-in files only. The per-agent pages in landing/agents/ are
generated from prompts.json; the sync test rebuilds them in memory and compares.
"""

from __future__ import annotations

import _isolate  # noqa: F401
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / "landing" / "agents"
sys.path.insert(0, str(ROOT / "scripts"))

import build_agent_pages  # noqa: E402

# The copies AGENTS.md keeps "on that same order": primary npx first, no-Node uvx second.
# The landing picker now copies a pointer, so its install lines live on the generated pages.
COPIES = (
    "README.md",
    "llms.txt",
    "src/viajante/mcp_guide.py",
    ".cursor/skills/viajante/SKILL.md",
    "landing/agents/chatgpt-desktop.txt",
    "landing/agents/claude-code.txt",
    "landing/agents/guide.txt",
)
# The `-p` lookahead skips the CLI line `npx -y -p @viajante/mcp viajante airports`.
NPX = re.compile(r"npx\b(?![^\n]*?\s-p\s)[\s\S]{0,60}?@viajante/mcp\b")
UVX = re.compile(r"uvx\b[\s\S]{0,120}?viajante\[mcp\][\s\S]{0,40}?viajante-mcp\b")


def _all_pages() -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted(AGENTS.glob("*.txt")))


class InstallLineAgreementTest(unittest.TestCase):
    def test_copies_name_the_same_install_in_the_same_order(self) -> None:
        for rel in COPIES:
            with self.subTest(copy=rel):
                text = (ROOT / rel).read_text(encoding="utf-8")
                npx = NPX.search(text)
                if npx is None:
                    self.fail("primary `npx -y @viajante/mcp` install is missing")
                self.assertNotIn("@viajante/mcp@", text, "the install line must not pin a version")
                uvx = UVX.search(text)
                if uvx is None:
                    self.fail("no-Node `uvx --from viajante[mcp] viajante-mcp` is missing")
                self.assertLess(npx.start(), uvx.start(), "npx must come before uvx")

    def test_agent_pages_are_generated_from_prompts_json(self) -> None:
        data = json.loads((AGENTS / "prompts.json").read_text(encoding="utf-8"))
        ids = [agent["id"] for agent in data["agents"]]
        self.assertEqual(len(ids), len(set(ids)))
        for agent in data["agents"]:
            with self.subTest(agent=agent["id"]):
                page = (AGENTS / f"{agent['id']}.txt").read_text(encoding="utf-8")
                self.assertEqual(
                    page,
                    build_agent_pages.render(agent, data),
                    "run: python3 scripts/build_agent_pages.py",
                )
        self.assertEqual(
            (AGENTS / "index.txt").read_text(encoding="utf-8"),
            build_agent_pages.index(data["agents"]),
        )

    def test_landing_points_each_picker_entry_at_its_page(self) -> None:
        text = (ROOT / "landing/index.html").read_text(encoding="utf-8")
        data = json.loads((AGENTS / "prompts.json").read_text(encoding="utf-8"))
        ids = {agent["id"] for agent in data["agents"]}
        mapped = set(re.findall(r"'[^']+': '([a-z0-9-]+)'", text))
        self.assertEqual(mapped, ids, "every page is linked from the picker and none is orphaned")
        self.assertIn("https://viajante.felipebasurto.com/agents/", text)

    def test_landing_asks_web_or_desktop_before_copying(self) -> None:
        text = (ROOT / "landing/index.html").read_text(encoding="utf-8")
        names = re.findall(r'data-name="([^"]+)"', text)
        self.assertEqual(
            names,
            [
                "Claude",
                "ChatGPT",
                "Grok Bot",
                "Muse",
                "Hermes Agent",
                "Terminal or editor",
                "Instinct",
            ],
        )
        self.assertEqual(text.count('data-surface="web"'), 2)
        self.assertEqual(text.count('data-surface="desktop"'), 2)
        self.assertEqual(text.count(">Web</button>"), 2)
        self.assertEqual(text.count(">Desktop app</button>"), 2)
        self.assertIn('aria-expanded="false"', text)
        self.assertIn('aria-pressed="false"', text)
        pages = _all_pages()
        self.assertEqual(pages.count("You are ChatGPT on the web"), 1)
        self.assertEqual(pages.count("You cannot connect a local MCP server"), 1)
        self.assertEqual(pages.count("You are the ChatGPT desktop app"), 1)
        self.assertIn("select MCP servers, then Add server", pages)
        self.assertIn('command "npx" and args ["-y", "@viajante/mcp"]', pages)
        self.assertEqual(pages.count("You are Claude on claude.ai"), 1)
        self.assertEqual(pages.count("You are Claude Desktop"), 1)
        self.assertIn("claude_desktop_config.json", pages)
        self.assertIn("releases/latest/download/viajante.mcpb", pages)
        self.assertNotIn("not published as a desktop extension", pages)
        self.assertIn("Install in Hermes Agent", text)

    def test_pages_never_send_a_python_fallback_to_mcp_clients(self) -> None:
        # The pip / Python-script path failed on Windows; only the code sandbox keeps it.
        data = json.loads((AGENTS / "prompts.json").read_text(encoding="utf-8"))
        for agent in data["agents"]:
            if agent.get("code") or not agent.get("mcp"):
                continue
            with self.subTest(agent=agent["id"]):
                page = (AGENTS / f"{agent['id']}.txt").read_text(encoding="utf-8")
                self.assertNotIn("pip install", page)
                self.assertIn("do not write Python", page)

    def test_landing_offers_each_terminal_and_editor_once_with_its_own_page(self) -> None:
        text = (ROOT / "landing/index.html").read_text(encoding="utf-8")
        tools = {
            "claudecode": "Claude Code",
            "codex": "Codex",
            "gemini": "Gemini CLI",
            "cursor": "Cursor",
            "vscode": "VS Code",
            "zed": "Zed",
            "goose": "Goose",
            "opencode": "OpenCode",
        }
        pages = _all_pages()
        for surface, label in tools.items():
            with self.subTest(tool=label):
                self.assertEqual(text.count(f'data-surface="{surface}" data-restore="{label}"'), 1)
                self.assertIn(f"'Terminal or editor|{surface}'", text)
        self.assertIn("/plugin install viajante@viajante", pages)
        self.assertIn("codex mcp add viajante -- npx -y @viajante/mcp", pages)
        self.assertIn("gemini mcp add -s user viajante npx -y @viajante/mcp", pages)
        self.assertIn("~/.cursor/mcp.json", pages)
        self.assertIn('"context_servers":{"viajante"', pages)
        self.assertIn('goose session --with-extension "npx -y @viajante/mcp"', pages)
        self.assertIn('"mcp":{"servers":{"viajante":{"type":"local"', pages)

    def test_landing_installs_agree_with_the_client_docs(self) -> None:
        docs = (ROOT / "docs/clients.md").read_text(encoding="utf-8")
        for command in (
            "codex mcp add viajante -- npx -y @viajante/mcp",
            "gemini mcp add -s user viajante npx -y @viajante/mcp",
            "/plugin install viajante@viajante",
            "~/.cursor/mcp.json",
            'goose session --with-extension "npx -y @viajante/mcp"',
        ):
            self.assertIn(command, docs)


if __name__ == "__main__":
    unittest.main()
