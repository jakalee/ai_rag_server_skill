"""MCP server (stdio): a thin, key-scoped client of the Local RAG Hub REST API.

Tools: search, list_sources, run_index, get_job, verify_source. run_index and verify_source execute work on the
server and therefore need an admin API key; with a read key they are refused before any request is made.
Configuration: LRH_URL (default http://127.0.0.1:8792) and LRH_API_KEY. The key is never printed or logged.
"""
import argparse
import asyncio
import functools
import json
import os
import sys
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import List, Optional

import httpx
from starlette.responses import JSONResponse, Response

from .errors import CapabilityError, HubError
from .security import redact, redact_text

MAX_TEXT = 1200


class McpToolError(Exception):
    """A tool failed in a way the user should read (permission, not found, invalid input)."""


class HubClient:
    def __init__(self, base_url: str, api_key: str, client: Optional[httpx.Client] = None, timeout: float = 60.0):
        self.base_url = base_url.rstrip("/")
        self._key = api_key
        self._client = client or httpx.Client(base_url=self.base_url, timeout=timeout)
        self._scope: Optional[str] = None

    def __repr__(self) -> str:
        return "HubClient(base_url=%r)" % self.base_url

    def request(self, method: str, path: str, params=None, json_body=None):
        try:
            resp = self._client.request(method, "/api/v1" + path, params=params, json=json_body,
                                        headers={"Authorization": "Bearer " + self._key})
        except httpx.HTTPError as e:
            raise McpToolError("Local RAG Hub is not reachable at %s (%s)" % (self.base_url, type(e).__name__))
        if resp.status_code in (200, 201, 202):
            return resp.json()
        try:
            body = resp.json()
            detail = body.get("error") or body.get("detail") or ""
        except ValueError:
            detail = ""
        if resp.status_code == 401:
            raise McpToolError("authentication failed: the API key was rejected (check LRH_API_KEY)")
        if resp.status_code == 403:
            raise McpToolError("admin API key required for this operation")
        if resp.status_code == 404:
            raise McpToolError("not found")
        if resp.status_code in (422, 501, 502, 409):
            raise McpToolError(str(detail) or "request rejected (HTTP %d)" % resp.status_code)
        raise McpToolError("server error (HTTP %d)" % resp.status_code)

    def scope(self) -> str:
        if self._scope is None:
            self._scope = self.request("GET", "/whoami")["scope"]
        return self._scope

    def require_admin(self, tool: str) -> None:
        if self.scope() != "admin":
            raise McpToolError("%s needs an admin API key; the configured key only has %r scope" % (tool, self.scope()))


def _imports():
    try:
        from mcp.server.mcpserver import MCPServer as Server
        from mcp.server.mcpserver.exceptions import ToolError
    except ImportError:
        try:
            from mcp.server.fastmcp import FastMCP as Server
            from mcp.server.fastmcp.exceptions import ToolError
        except ImportError:
            raise CapabilityError("the MCP server needs the optional package 'mcp' (pip install mcp)", ["mcp"])
    return Server, ToolError


def build_server(client: HubClient, **options):
    Server, ToolError = _imports()
    server = Server("local-rag-hub", **options)

    def guarded(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            try:
                return await asyncio.to_thread(fn, *args, **kwargs)
            except (McpToolError, HubError, ValueError) as e:
                raise ToolError(redact_text(str(e))) from None
            except KeyError:
                raise ToolError("not found") from None
        return wrapper

    @server.tool()
    @guarded
    def search(query: str, mode: str = "hybrid", top_k: int = 5, collection: Optional[str] = None,
               min_trust: Optional[str] = None, verification: Optional[List[str]] = None) -> dict:
        """Search the knowledge base (mode: keyword | similarity | hybrid). Every result carries a citation with the
        original location, section, dates, content hash, trust level and verification status. A 'verified' status
        means the source passed provenance checks; it does not prove the content is true."""
        body = {"query": query, "mode": mode, "top_k": top_k, "collection": collection, "min_trust": min_trust,
                "verification": verification}
        res = client.request("POST", "/search", json_body={k: v for k, v in body.items() if v is not None})
        for r in res["results"]:
            if len(r["text"]) > MAX_TEXT:
                r["text"] = r["text"][:MAX_TEXT] + " ..."
        return res

    @server.tool()
    @guarded
    def list_sources() -> dict:
        """List configured sources with type, collection, enabled flag, trust/verification policy and last job status."""
        rows = client.request("GET", "/sources")
        return {"sources": [{"id": s["id"], "name": s["name"], "type": s["type"], "collection": s["collection"],
                             "enabled": s["enabled"], "last_status": s["last_status"], "last_job_id": s["last_job_id"],
                             "trust_level": s["provenance"]["trust_level"],
                             "verification_policy": s["provenance"]["verification_policy"], "warnings": s["warnings"]}
                            for s in rows]}

    @server.tool()
    @guarded
    def run_index(source_id: Optional[str] = None) -> dict:
        """Start indexing one source (or all enabled sources when source_id is omitted). Requires an admin key."""
        client.require_admin("run_index")
        result = client.request("POST", "/index", json_body={"source_id": source_id})
        return {**result, "job_id": result["jobs"][0]["id"] if result["jobs"] else None}

    @server.tool()
    @guarded
    def cancel_job(job_id: str) -> dict:
        """Request cancellation at the next safe checkpoint. Requires an admin API key."""
        client.require_admin("cancel_job")
        return client.request("POST", "/jobs/%s/cancel" % job_id)

    @server.tool()
    @guarded
    def get_job(job_id: str, include_events: bool = False, events_limit: int = 50) -> dict:
        """Get the status and statistics of a job; optionally its first step events (discover/fetch/parse/.../index)."""
        out = {"job": client.request("GET", "/jobs/%s" % job_id)}
        if include_events:
            ev = client.request("GET", "/jobs/%s/events" % job_id, params={"limit": max(1, min(events_limit, 500))})
            out["events"] = ev["events"]
            out["failed_documents"] = client.request("GET", "/jobs/%s/failed" % job_id)
        return out

    @server.tool()
    @guarded
    def verify_source(source_id: str, limit: int = 5) -> dict:
        """Dry-run provenance verification on a sample of a source (nothing is indexed). Requires an admin key."""
        client.require_admin("verify_source")
        return client.request("POST", "/sources/%s/verify" % source_id, json_body={"limit": limit})

    return server


class InProcessClient:
    """The HTTP transport uses the server's existing services and per-request API identity."""

    def __init__(self, hub):
        self.hub = hub
        self.principal = ContextVar("mcp_principal")

    def require_admin(self, tool):
        if not self.principal.get().allows("admin"):
            raise McpToolError(f"{tool} requires an admin API key")

    def request(self, method, path, params=None, json_body=None):
        body = json_body or {}
        segments = path.strip("/").split("/")
        hub = self.hub
        if path == "/search":
            return redact(hub.search.search(**body))
        if path == "/sources":
            return redact(hub.sources.list())
        if path == "/index":
            return {"jobs": hub.jobs.submit(body.get("source_id"), trigger="manual")}
        if segments[0] == "sources" and len(segments) == 3 and segments[2] == "verify":
            return redact(hub.verify_source(segments[1], limit=max(1, min(body["limit"], 50))))
        job = hub.jobs.get(segments[1])
        if job is None:
            raise KeyError(segments[1])
        match segments[2:]:
            case []:
                return redact(job)
            case ["events"]:
                return {"events": redact(hub.jobs.events(job["id"], limit=params["limit"]))}
            case ["failed"]:
                return redact(hub.jobs.failed_documents(job["id"]))
            case ["cancel"]:
                return {"cancelled": hub.jobs.cancel(job["id"])}
        raise KeyError(path)


class McpHttp:
    def __init__(self, hub):
        self.client = InProcessClient(hub)
        self.sdk = None
        self.available = False
        try:
            from mcp.server.transport_security import TransportSecuritySettings
            transport_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
            Server, _ = _imports()
            # FastMCP v1 sets transport options on the server; MCPServer v2 sets them on the app.
            server = build_server(self.client, **(
                {"stateless_http": True, "json_response": True, "transport_security": transport_security}
                if Server.__name__ == "FastMCP" else {}))
            self.sdk = (server.streamable_http_app() if Server.__name__ == "FastMCP" else
                        server.streamable_http_app(stateless_http=True, json_response=True,
                                                   transport_security=transport_security))
        except (ImportError, CapabilityError):
            pass

    @asynccontextmanager
    async def lifespan(self, app):
        if not self.sdk:
            yield
            return
        async with self.sdk.router.lifespan_context(self.sdk):
            self.available = True
            try:
                yield
            finally:
                self.available = False

    def response(self, request, principal):
        if not self.available:
            return JSONResponse({"error": "Streamable HTTP MCP is unavailable"}, status_code=503)
        sdk, identity = self.sdk, self.client.principal

        class TransportResponse(Response):
            async def __call__(self, scope, receive, send):
                token = identity.set(principal)
                try:
                    await sdk(dict(request.scope, root_path=""), request.receive, send)
                finally:
                    identity.reset(token)

        return TransportResponse()


def http_server(hub):
    return McpHttp(hub)


def list_tool_names(server) -> List[str]:
    tools = asyncio.run(server.list_tools())
    tools = getattr(tools, "tools", tools)
    return [t.name for t in tools]


def call_tool(server, name: str, args: Optional[dict] = None) -> dict:
    """In-process tool call used by tests and scripts; returns the parsed JSON result."""
    try:
        res = asyncio.run(server.call_tool(name, args or {}))
    except Exception as e:
        if type(e).__name__ in ("ToolError", "UnexpectedToolError"):
            raise McpToolError(str(e).split(": ", 1)[-1] if "Error executing tool" in str(e) else str(e))
        raise
    if isinstance(res, tuple):
        res = res[0]
    content = getattr(res, "content", res)
    structured = getattr(res, "structured_content", None) or getattr(res, "structuredContent", None)
    if structured:
        return structured.get("result", structured) if isinstance(structured, dict) and set(structured) == {"result"} else structured
    for block in content:
        text = getattr(block, "text", None)
        if text is not None:
            return json.loads(text)
    raise McpToolError("tool returned no content")


def main(argv: Optional[List[str]] = None, env: Optional[dict] = None) -> int:
    env = os.environ if env is None else env
    p = argparse.ArgumentParser(prog="local-rag-hub-mcp", description="MCP (stdio) server for Local RAG Hub")
    p.add_argument("--check", action="store_true", help="validate configuration and exit")
    args = p.parse_args(sys.argv[1:] if argv is None else argv)
    key, url = env.get("LRH_API_KEY"), env.get("LRH_URL", "http://127.0.0.1:8792")
    if not key:
        print("error: LRH_API_KEY is not set (create one with: python -m local_rag_hub gen-key --scope read)", file=sys.stderr)
        return 2
    if args.check:
        print("MCP server configuration ok for %s (API key present, not shown)" % url)
        return 0
    server = build_server(HubClient(url, key))
    server.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
