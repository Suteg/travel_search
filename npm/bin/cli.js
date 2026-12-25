#!/usr/bin/env node
"use strict";

const { spawn } = require("node:child_process");
const { accessSync, constants, statSync } = require("node:fs");
const { basename, delimiter, join } = require("node:path");
const { version } = require("../package.json");

// Unix npm bins are symlinks, so argv[1] is the bin name. Windows cmd shims
// pass this file instead; the viajante.js / mcp.js entries set VIAJANTE_BIN.
const name = process.env.VIAJANTE_BIN || basename(process.argv[1] || "").replace(/\.js$/i, "");
const mcp = name !== "viajante";
const spec = mcp ? `viajante[mcp,browser]==${version}` : `viajante==${version}`;
const bin = mcp ? "viajante-mcp" : "viajante";
const args = ["--from", spec, bin, ...process.argv.slice(2)];

function onPath(command) {
  for (const dir of (process.env.PATH || "").split(delimiter)) {
    if (!dir) continue;
    const file = join(dir, command);
    try {
      accessSync(file, constants.X_OK);
      if (statSync(file).isFile()) return file;
    } catch {}
  }
  return null;
}

// An MCP session lasts for hours. Where Node can replace itself with uvx, it does not stay
// behind holding 40 MB to forward an exit code. A failed execve aborts, so look first.
const uvx =
  process.platform !== "win32" && typeof process.execve === "function" ? onPath("uvx") : null;
if (uvx) {
  process.execve(uvx, [uvx, ...args], process.env);
}
const child = spawn("uvx", args, { stdio: "inherit" });
child.on("error", (err) => {
  if (err && err.code === "ENOENT") {
    console.error(
      [
        "viajante needs uv on PATH (and Python 3.10+; uv installs Python for you if it is missing).",
        "Install uv on macOS or Linux: curl -LsSf https://astral.sh/uv/install.sh | sh",
        'Install uv on Windows, in PowerShell: powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"',
        "Then open a new terminal and run this command again. Details: https://docs.astral.sh/uv/",
      ].join("\n"),
    );
    process.exit(1);
  }
  throw err;
});
child.on("exit", (code, signal) => {
  if (signal) {
    process.kill(process.pid, signal);
    return;
  }
  process.exit(code ?? 1);
});
