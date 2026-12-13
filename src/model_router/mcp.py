"""Stdlib JSON-RPC 2.0 MCP (Model Context Protocol) client (stdio + HTTP).

Loads server definitions from `~/.config/model-router/mcp.json` and
`<workspace>/.monti/mcp.json`:
  {
    "mcpServers": {
      "my-stdio": { "command": "npx", "args": ["-y", "@modelcontextprotocol/server-foo"] },
      "my-http":  { "url": "http://127.0.0.1:9000/mcp" }
    }
  }
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MCP_PROTOCOL_VERSION = "2024-11-05"
MCP_TIMEOUT_S = 30.0
MCP_OUTPUT_LIMIT = 24000


def _config_root() -> Path:
    override = os.environ.get("MODEL_ROUTER_CONFIG_DIR")
    return Path(override) if override else (Path.home() / ".config" / "model-router")


@dataclass
class MCPServerConfig:
    name: str
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class MCPToolSpec:
    server: str
    name: str
    qualified_name: str  # mcp__<server>__<name>
    description: str
    input_schema: dict[str, Any]

    def to_openai_tool(self) -> dict:
        schema = self.input_schema if isinstance(self.input_schema, dict) else {
            "type": "object", "properties": {},
        }
        return {
            "type": "function",
            "function": {
                "name": self.qualified_name,
                "description": f"[MCP:{self.server}] {self.description}".strip(),
                "parameters": schema,
            },
        }


def _safe_name(raw: str) -> str:
    return "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in raw)


def load_mcp_configs(
    workspace: Path,
    *,
    config_root: Path | None = None,
    trust_workspace: bool = False,
) -> list[MCPServerConfig]:
    """Load global MCP specs and, when explicitly approved, workspace specs."""
    cfg = config_root or _config_root()
    ws = workspace.resolve()
    paths = [cfg / "mcp.json"]
    if trust_workspace:
        paths.append(ws / ".monti" / "mcp.json")
    merged: dict[str, MCPServerConfig] = {}
    for path in paths:
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(raw, dict):
            continue
        servers = raw.get("mcpServers") or raw.get("servers") or {}
        if not isinstance(servers, dict):
            continue
        for name, spec in servers.items():
            if not isinstance(spec, dict):
                continue
            cmd = str(spec.get("command") or "").strip()
            url = str(spec.get("url") or "").strip()
            if not cmd and not url:
                continue
            args = [str(a) for a in (spec.get("args") or []) if a is not None]
            env = {str(k): str(v) for k, v in (spec.get("env") or {}).items()}
            headers = {str(k): str(v) for k, v in (spec.get("headers") or {}).items()}
            merged[str(name)] = MCPServerConfig(
                name=str(name), command=cmd, args=args, env=env,
                url=url, headers=headers,
            )
    return [merged[k] for k in sorted(merged)]


class _StdioConnection:
    """Line-delimited JSON-RPC 2.0 with bounded reads and cooperative cancellation."""

    def __init__(
        self,
        cfg: MCPServerConfig,
        cwd: Path,
        *,
        cancel_event: threading.Event | None = None,
        timeout: float = MCP_TIMEOUT_S,
    ):
        self.cfg = cfg
        self.cwd = cwd
        self.timeout = timeout
        self._cancel_event = cancel_event
        self._closed = threading.Event()
        self._lock = threading.Lock()
        self._next_id = 1
        self._proc: subprocess.Popen | None = None
        self._responses: queue.Queue[bytes | None] = queue.Queue()
        self._reader: threading.Thread | None = None

    def _read_stdout(self, stream) -> None:
        try:
            for line in iter(stream.readline, b""):
                self._responses.put(line)
        finally:
            self._responses.put(None)

    def start(self) -> None:
        from . import __version__

        env: dict[str, str] = {
            k: v for k, v in (
                ("PATH", os.environ.get("PATH")),
                ("HOME", os.environ.get("HOME")),
                ("USER", os.environ.get("USER")),
                ("LANG", os.environ.get("LANG")),
                ("LC_ALL", os.environ.get("LC_ALL")),
                ("TERM", os.environ.get("TERM")),
                ("TMPDIR", os.environ.get("TMPDIR")),
                ("PYTHONPATH", os.environ.get("PYTHONPATH")),
                ("VIRTUAL_ENV", os.environ.get("VIRTUAL_ENV")),
            ) if v is not None
        }
        env.update(self.cfg.env)
        self._proc = subprocess.Popen(
            [self.cfg.command, *self.cfg.args],
            cwd=str(self.cwd),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self._reader = threading.Thread(
            target=self._read_stdout,
            args=(self._proc.stdout,),
            name=f"monti-mcp-{self.cfg.name}",
            daemon=True,
        )
        self._reader.start()
        self.request("initialize", {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "monti", "version": __version__},
        })
        self.notify("notifications/initialized", {})

    def notify(self, method: str, params: dict) -> None:
        if self._proc is None or self._proc.stdin is None:
            return
        line = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n"
        with self._lock:
            self._proc.stdin.write(line.encode("utf-8"))
            self._proc.stdin.flush()

    def request(self, method: str, params: dict) -> dict:
        if self._proc is None or self._proc.stdin is None:
            raise RuntimeError(f"MCP server {self.cfg.name} is not running")
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
            msg = json.dumps({
                "jsonrpc": "2.0", "id": req_id, "method": method, "params": params,
            }) + "\n"
            try:
                self._proc.stdin.write(msg.encode("utf-8"))
                self._proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise RuntimeError(f"MCP server {self.cfg.name} is not writable: {exc}") from None
            deadline = time.monotonic() + self.timeout
            while True:
                if self._closed.is_set():
                    raise RuntimeError(f"MCP server {self.cfg.name} was closed")
                if self._cancel_event is not None and self._cancel_event.is_set():
                    raise InterruptedError(f"MCP request cancelled: {self.cfg.name}")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"MCP server {self.cfg.name} timed out after {self.timeout:g}s")
                try:
                    raw_line = self._responses.get(timeout=min(0.05, remaining))
                except queue.Empty:
                    continue
                if raw_line is None:
                    raise RuntimeError(f"MCP server {self.cfg.name} closed stdout")
                try:
                    data = json.loads(raw_line.decode("utf-8", "replace"))
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict) and data.get("id") == req_id:
                    if "error" in data and data["error"]:
                        raise RuntimeError(str(data["error"]))
                    return data.get("result") or {}

    def close(self) -> None:
        self._closed.set()
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
            proc.terminate()
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
                proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
        finally:
            self._proc = None
            if self._reader is not None:
                self._reader.join(timeout=1)
            self._reader = None


class _HttpConnection:
    """JSON-RPC 2.0 over HTTP POST (Streamable HTTP MCP)."""

    def __init__(
        self,
        cfg: MCPServerConfig,
        *,
        cancel_event: threading.Event | None = None,
        timeout: float = MCP_TIMEOUT_S,
    ):
        self.cfg = cfg
        self.timeout = timeout
        self._cancel_event = cancel_event
        self._next_id = 1
        self._session_id: str | None = None

    def _check_cancelled(self) -> None:
        if self._cancel_event is not None and self._cancel_event.is_set():
            raise InterruptedError(f"MCP request cancelled: {self.cfg.name}")

    def start(self) -> None:
        from . import __version__

        self.request("initialize", {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "monti", "version": __version__},
        })

    def request(self, method: str, params: dict) -> dict:
        self._check_cancelled()
        req_id = self._next_id
        self._next_id += 1
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self.cfg.headers,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        body = json.dumps({
            "jsonrpc": "2.0", "id": req_id, "method": method, "params": params,
        }).encode("utf-8")
        req = urllib.request.Request(self.cfg.url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    self._session_id = sid
                raw = resp.read().decode("utf-8", "replace").strip()
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"MCP HTTP {exc.code} from {self.cfg.name}") from None
        self._check_cancelled()
        if raw.startswith("data:") or "\ndata:" in raw:
            for line in raw.splitlines():
                if line.startswith("data:"):
                    raw = line[5:].strip()
                    break
        data = json.loads(raw) if raw else {}
        if isinstance(data, dict) and data.get("error"):
            raise RuntimeError(str(data["error"]))
        return (data.get("result") if isinstance(data, dict) else {}) or {}

    def close(self) -> None:
        pass


class MCPManager:
    """Lifecycle manager and tool registry for configured MCP servers."""

    def __init__(
        self,
        configs: list[MCPServerConfig] | None = None,
        *,
        workspace: Path,
        cancel_event: threading.Event | None = None,
        connection_timeout: float = MCP_TIMEOUT_S,
    ):
        self.configs = list(configs or [])
        self.workspace = workspace.resolve()
        self.cancel_event = cancel_event
        self.connection_timeout = connection_timeout
        self._conns: dict[str, _StdioConnection | _HttpConnection] = {}
        self._tools: dict[str, MCPToolSpec] = {}
        self.errors: dict[str, str] = {}

    def connect_all(self) -> None:
        for cfg in self.configs:
            if cfg.name in self._conns:
                continue
            conn: _StdioConnection | _HttpConnection | None = None
            try:
                conn = (
                    _StdioConnection(
                        cfg,
                        self.workspace,
                        cancel_event=self.cancel_event,
                        timeout=self.connection_timeout,
                    )
                    if cfg.command else
                    _HttpConnection(
                        cfg,
                        cancel_event=self.cancel_event,
                        timeout=self.connection_timeout,
                    )
                )
                conn.start()
                listed = conn.request("tools/list", {})
                self._conns[cfg.name] = conn
                for item in listed.get("tools") or []:
                    if not isinstance(item, dict) or not item.get("name"):
                        continue
                    tname = str(item["name"])
                    qname = f"mcp__{_safe_name(cfg.name)}__{_safe_name(tname)}"
                    self._tools[qname] = MCPToolSpec(
                        server=cfg.name,
                        name=tname,
                        qualified_name=qname,
                        description=str(item.get("description") or ""),
                        input_schema=item.get("inputSchema") or {
                            "type": "object", "properties": {},
                        },
                    )
            except InterruptedError:
                if conn is not None:
                    conn.close()
                raise
            except Exception as exc:  # noqa: BLE001 — one broken MCP server never breaks Monti
                if conn is not None:
                    conn.close()
                self.errors[cfg.name] = str(exc)

    def openai_tools(self) -> list[dict]:
        return [spec.to_openai_tool() for spec in self._tools.values()]

    def has_tool(self, qualified_name: str) -> bool:
        return qualified_name in self._tools

    def tool_spec(self, qualified_name: str) -> MCPToolSpec | None:
        return self._tools.get(qualified_name)

    def call_tool(self, qualified_name: str, arguments: dict) -> str:
        spec = self._tools.get(qualified_name)
        if spec is None:
            raise ValueError(f"unknown MCP tool: {qualified_name}")
        conn = self._conns.get(spec.server)
        if conn is None:
            raise RuntimeError(f"MCP server not connected: {spec.server}")
        result = conn.request("tools/call", {
            "name": spec.name,
            "arguments": arguments or {},
        })
        parts: list[str] = []
        for item in result.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            else:
                parts.append(json.dumps(item))
        text = "\n".join(parts) if parts else json.dumps(result)
        if len(text) > MCP_OUTPUT_LIMIT:
            return text[:MCP_OUTPUT_LIMIT] + "\n[output truncated]"
        return text

    def summary(self) -> str:
        if not self.configs:
            return ("No MCP servers configured. Add ~/.config/model-router/mcp.json "
                    "or .monti/mcp.json.")
        lines = ["MCP servers:"]
        for cfg in self.configs:
            if cfg.name in self._conns:
                tools = [t.name for t in self._tools.values() if t.server == cfg.name]
                lines.append(f"  ● {cfg.name}: {len(tools)} tool(s)"
                             + (f" ({', '.join(tools[:6])})" if tools else ""))
            else:
                err = self.errors.get(cfg.name, "disconnected")
                lines.append(f"  ○ {cfg.name}: {err}")
        return "\n".join(lines)

    def close(self) -> None:
        for conn in list(self._conns.values()):
            conn.close()
        self._conns.clear()
        self._tools.clear()
