#!/usr/bin/env python3
"""Tiny Local RAG Hub client for agents (standard library only).

Environment: LRH_URL (default http://127.0.0.1:8792) and LRH_API_KEY (required except for `health`).
The API key is never printed. Output is JSON; errors go to stderr.
Exit codes: 0 ok, 1 request failed, 2 usage / missing configuration.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request


def configure_output():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass


class Client:
    def __init__(self, base, key):
        self.base, self.key = base.rstrip("/"), key

    def call(self, method, path, body=None, params=None, auth=True):
        url = self.base + path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if auth:
            headers["Authorization"] = "Bearer " + self.key
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            try:
                detail = json.loads(e.read().decode("utf-8"))
                detail = detail.get("error") or detail.get("detail") or detail
            except Exception:
                detail = ""
            raise SystemExit(fail("HTTP %d from %s %s: %s" % (e.code, method, path, detail)))
        except (urllib.error.URLError, OSError) as e:
            raise SystemExit(fail("cannot reach %s (%s)" % (self.base, type(e).__name__)))


def fail(message, code=1):
    print("error: " + message, file=sys.stderr)
    return code


def show(data):
    print(json.dumps(data, ensure_ascii=False, indent=2))


def build_parser():
    p = argparse.ArgumentParser(description="Local RAG Hub client (LRH_URL, LRH_API_KEY)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("health", help="GET /health (no key needed)")
    sub.add_parser("whoami", help="show the scope of the configured key")
    sub.add_parser("sources", help="list sources")
    a = sub.add_parser("add-source", help="create a source from a JSON file (admin key)")
    a.add_argument("json_file")
    x = sub.add_parser("index", help="start indexing (admin key)")
    x.add_argument("source_id", nargs="?")
    x.add_argument("--all", action="store_true", help="index every enabled source")
    v = sub.add_parser("verify", help="dry-run provenance verification (admin key)")
    v.add_argument("source_id")
    v.add_argument("--limit", type=int, default=5)
    j = sub.add_parser("job", help="job status")
    j.add_argument("job_id")
    j.add_argument("--events", action="store_true")
    s = sub.add_parser("search", help="search the knowledge base")
    s.add_argument("query")
    s.add_argument("--mode", choices=["keyword", "similarity", "hybrid"], default="hybrid")
    s.add_argument("--top-k", type=int, default=5)
    s.add_argument("--collection")
    s.add_argument("--min-trust", choices=["official", "approved", "general", "reference"])
    return p


def main(argv=None):
    configure_output()
    args = build_parser().parse_args(argv)
    base = os.environ.get("LRH_URL", "http://127.0.0.1:8792")
    key = os.environ.get("LRH_API_KEY", "")
    if args.cmd != "health" and not key:
        return fail("LRH_API_KEY is not set (ask the user for a key created with: python -m local_rag_hub gen-key)", 2)
    c = Client(base, key)
    if args.cmd == "health":
        show(c.call("GET", "/health", auth=False))
    elif args.cmd == "whoami":
        show(c.call("GET", "/api/v1/whoami"))
    elif args.cmd == "sources":
        show(c.call("GET", "/api/v1/sources"))
    elif args.cmd == "add-source":
        with open(args.json_file, "r", encoding="utf-8") as f:
            show(c.call("POST", "/api/v1/sources", body=json.load(f)))
    elif args.cmd == "index":
        if not args.all and not args.source_id:
            return fail("give a source_id or --all", 2)
        show(c.call("POST", "/api/v1/index", body={"source_id": None if args.all else args.source_id}))
    elif args.cmd == "verify":
        show(c.call("POST", "/api/v1/sources/%s/verify" % args.source_id, body={"limit": args.limit}))
    elif args.cmd == "job":
        out = {"job": c.call("GET", "/api/v1/jobs/%s" % args.job_id)}
        if args.events:
            out["events"] = c.call("GET", "/api/v1/jobs/%s/events" % args.job_id)["events"]
            out["failed_documents"] = c.call("GET", "/api/v1/jobs/%s/failed" % args.job_id)
        show(out)
    elif args.cmd == "search":
        params = {"q": args.query, "mode": args.mode, "top_k": args.top_k}
        if args.collection:
            params["collection"] = args.collection
        if args.min_trust:
            params["min_trust"] = args.min_trust
        show(c.call("GET", "/api/v1/search", params=params))
    return 0


if __name__ == "__main__":
    sys.exit(main())
