"""End-to-end verification against a REAL server process started with scripts\\start.ps1.

    .venv\\Scripts\\python.exe tools\\live_verify.py

Everything stays on this machine: a temporary data folder, a temporary document folder and local receivers on 127.0.0.1
(no real e-mail, Telegram or account login). Writes artifacts/verification.json (never any secret value).
"""
import asyncio
import hashlib
import hmac
import http.server
import io
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
SYSTEM_PY = os.environ.get("LRH_UI_PYTHON", r"C:\Python314\python.exe")
checks = []


def check(name, cond, detail=""):
    checks.append({"name": name, "ok": bool(cond), "detail": str(detail)[:300]})
    print(("PASS " if cond else "FAIL ") + name + ((" :: " + str(detail)[:160]) if detail and not cond else ""))
    return bool(cond)


def free_port(preferred=8792):
    for port in (preferred, 0):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
            except OSError:
                continue
    raise RuntimeError("no free port")


# ------------------------------------------------------------------ sample corpus (generic content only)
def zip_bytes(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n, c in files.items():
            z.writestr(n, c)
    return buf.getvalue()


def pdf_bytes(text):
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>"]
    stream = "BT /F1 18 Tf 20 100 Td (%s) Tj ET" % text
    objs.append("<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))
    objs.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += ("%d 0 obj\n%s\nendobj\n" % (i, o)).encode("latin-1")
    xref = len(out)
    out += ("xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)).encode()
    for o in offs:
        out += ("%010d 00000 n \n" % o).encode()
    out += ("trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)).encode()
    return out


def make_corpus(d: Path):
    d.mkdir(parents=True)
    (d / "winding_guide.md").write_text("# Winding guide\nThe winding factor of a twelve slot eight pole machine is 0.866.\n\n"
                                         "## Cooling\nWater jacket cooling removes copper loss heat.\n", encoding="utf-8")
    (d / "sales.txt").write_text("Quarterly sales revenue grew by ten percent in the northern region.", encoding="utf-8")
    (d / "korean.md").write_text("# 권선 설계\n집중권 권선 설계에서는 슬롯 수와 극수의 조합이 중요합니다.\n", encoding="utf-8")
    (d / "page.html").write_text("<html><head><title>Maintenance page</title></head><body><nav>menu</nav>"
                                 "<p>Bearings should be greased every thousand hours.</p><script>alert(1)</script></body></html>", encoding="utf-8")
    (d / "table.csv").write_text("part,qty\nbolt,12\nwasher,40\n", encoding="utf-8")
    (d / "data.json").write_text(json.dumps({"title": "Spec", "voltage": "400 volts", "phases": 3}), encoding="utf-8")
    (d / "config.xml").write_text("<root><item>xmlmarker alpha</item></root>", encoding="utf-8")
    W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    (d / "report.docx").write_bytes(zip_bytes({"word/document.xml": '<w:document xmlns:w="%s"><w:body><w:p><w:r><w:t>docxmarker budget approved</w:t></w:r></w:p></w:body></w:document>' % W}))
    A = "http://schemas.openxmlformats.org/drawingml/2006/main"
    (d / "deck.pptx").write_bytes(zip_bytes({"ppt/slides/slide1.xml": '<p:sld xmlns:p="p" xmlns:a="%s"><a:p><a:r><a:t>pptxmarker roadmap</a:t></a:r></a:p></p:sld>' % A}))
    (d / "sheet.xlsx").write_bytes(zip_bytes({
        "xl/sharedStrings.xml": '<sst xmlns="x"><si><t>xlsxmarker</t></si><si><t>inventory</t></si></sst>',
        "xl/worksheets/sheet1.xml": '<worksheet xmlns="x"><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row></sheetData></worksheet>',
        "xl/workbook.xml": '<workbook xmlns="x" xmlns:r="r"><sheets><sheet name="Stock" sheetId="1" r:id="rId1"/></sheets></workbook>'}))
    (d / "hangul.hwpx").write_bytes(zip_bytes({"Contents/section0.xml": '<hs:sec xmlns:hs="hs" xmlns:hp="hp"><hp:p><hp:run><hp:t>한글문서마커 작성 완료</hp:t></hp:run></hp:p></hs:sec>'}))
    (d / "manual.pdf").write_bytes(pdf_bytes("pdfmarker installation manual"))


# ------------------------------------------------------------------ local receivers
class Receiver(http.server.BaseHTTPRequestHandler):
    log = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        Receiver.log.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, *a):
        pass


def ps(script, env, *args, timeout=120):
    return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "scripts" / script), *args],
                          capture_output=True, text=True, timeout=timeout, env=env, cwd=str(ROOT))


def main():
    started = time.time()
    tmp = Path(tempfile.mkdtemp(prefix="lrh_live_"))
    data, files = tmp / "data", tmp / "files"
    make_corpus(files / "kb")
    port = free_port(8792)
    base = "http://127.0.0.1:%d" % port
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.update({"LRH_DATA_DIR": str(data), "LRH_PORT": str(port), "LRH_ALLOWED_ROOTS": str(files), "LRH_SCHEDULER_ENABLED": "true"})
    receiver = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    threading.Thread(target=receiver.serve_forever, daemon=True).start()
    rport = receiver.server_address[1]
    results = {"base_url": base, "tmp": str(tmp)}
    admin = None
    try:
        had_env_file = (ROOT / ".env").exists()
        inst = ps("install.ps1", env, timeout=900)
        check("scripts\\install.ps1 installs the package and runs init", inst.returncode == 0 and (data / "secrets" / "admin_api_key.txt").exists(),
              inst.stdout[-300:] + inst.stderr[-300:])
        admin = (data / "secrets" / "admin_api_key.txt").read_text(encoding="utf-8").strip()
        read = (data / "secrets" / "read_api_key.txt").read_text(encoding="utf-8").strip()
        check("install/init output does not print the keys", admin not in inst.stdout and read not in inst.stdout)
        init2 = subprocess.run([str(VENV_PY), "-m", "local_rag_hub", "init"], capture_output=True, text=True, env=env, cwd=str(ROOT), timeout=120)
        check("init is idempotent and keeps the key files", init2.returncode == 0 and "already exist" in init2.stdout
              and (data / "secrets" / "admin_api_key.txt").read_text(encoding="utf-8").strip() == admin)
        if not had_env_file and (ROOT / ".env").exists():
            results["note_env"] = "install.ps1 created a .env from .env.example; removed after verification"

        started_proc = ps("start.ps1", env, timeout=90)
        check("scripts\\start.ps1 starts the real server", started_proc.returncode == 0, started_proc.stdout + started_proc.stderr)
        check("pid file written", (data / "server.pid").exists())
        hc = ps("health_check.ps1", env, timeout=60)
        check("scripts\\health_check.ps1 exit 0", hc.returncode == 0, hc.stdout + hc.stderr)

        H = {"Authorization": "Bearer " + admin}
        R = {"Authorization": "Bearer " + read}
        c = httpx.Client(base_url=base, timeout=60)
        check("/health without auth", c.get("/health").json()["status"] == "ok")
        r = c.get("/ready").json()
        check("/ready ready and key setup done", r["ready"] is True and r["needs_setup"] is False)
        ui = c.get("/ui/")
        check("UI served with Korean title", ui.status_code == 200 and "관리 콘솔" in ui.text)
        csp = ui.headers.get("content-security-policy", "")
        check("security headers on UI", "default-src 'self'" in csp and ui.headers.get("x-frame-options") == "DENY"
              and ui.headers.get("x-content-type-options") == "nosniff")
        check("API without key -> 401", c.get("/api/v1/sources").status_code == 401)
        check("read key cannot create source (403)", c.post("/api/v1/sources", json={"name": "x", "type": "local_folder", "endpoint": str(files)}, headers=R).status_code == 403)
        check("foreign Host header rejected", c.get("/health", headers={"Host": "evil.example.com"}).status_code == 400)

        caps = c.get("/api/v1/capabilities", headers=R).json()
        results["capabilities"] = {"parsers": {k: v["available"] for k, v in caps["parsers"].items()},
                                   "connectors": {k: v["available"] for k, v in caps["connectors"].items()},
                                   "embedding": caps["embedding"], "vector": caps["vector"], "credentials": caps["credentials"],
                                   "mcp": caps["mcp"]}
        check("credential backend on this PC is DPAPI", caps["credentials"]["backend"] == "dpapi")

        # ---- source CRUD + local folder preview / index
        src = c.post("/api/v1/sources", json={"name": "knowledge-base", "type": "local_folder", "endpoint": str(files / "kb"),
                                              "file_types": ["txt", "md", "html", "csv", "json", "xml", "docx", "pptx", "xlsx", "hwpx", "pdf"],
                                              "provenance": {"trust_level": "approved", "verification_policy": "internal"}}, headers=H)
        check("create source", src.status_code == 201, src.text)
        sid = src.json()["id"]
        check("secret in config rejected", c.post("/api/v1/sources", json={"name": "bad", "type": "local_folder", "endpoint": str(files / "kb"),
                                                                           "config": {"password": "x"}}, headers=H).status_code == 422)
        check("path outside allowed roots rejected at test time",
              c.post("/api/v1/sources/%s/test" % c.post("/api/v1/sources", json={"name": "outside", "type": "local_folder", "endpoint": str(tmp)},
                                                          headers=H).json()["id"], headers=H).json()["ok"] is False)
        t = c.post("/api/v1/sources/%s/test" % sid, headers=H).json()
        check("connection test ok", t["ok"] is True, t)
        pv = c.post("/api/v1/sources/%s/preview" % sid, json={"limit": 50}, headers=H).json()
        check("preview lists documents without content", len(pv["items"]) == 11 and all("data" not in i for i in pv["items"]), len(pv["items"]))

        def run_job(source_id):
            j = c.post("/api/v1/sources/%s/index" % source_id, headers=H).json()["jobs"][0]
            for _ in range(240):
                cur = c.get("/api/v1/jobs/" + j["id"], headers=R).json()
                if cur["status"] not in ("queued", "running"):
                    return cur
                time.sleep(0.5)
            return cur

        job = run_job(sid)
        results["first_job_stats"] = job["stats"]
        check("first index job succeeded with 11 new documents", job["status"] == "succeeded" and job["stats"]["new"] == 11 and job["stats"]["failed"] == 0, job)
        ev = c.get("/api/v1/jobs/%s/events" % job["id"], headers=R).json()["events"]
        stages = {e["stage"] for e in ev}
        check("job log has every pipeline stage", {"discover", "fetch", "parse", "normalize", "provenance", "hash", "chunk", "index"} <= stages, sorted(stages))
        poll = c.get("/api/v1/jobs/%s/events" % job["id"], params={"since_id": ev[-1]["id"]}, headers=R).json()
        check("event polling since_id returns nothing new", poll["events"] == [])

        def search(q, mode="hybrid", **kw):
            return c.get("/api/v1/search", params=dict({"q": q, "mode": mode, "top_k": 3}, **kw), headers=R).json()

        for mode in ("keyword", "similarity", "hybrid"):
            s = search("winding factor twelve slot eight pole", mode)
            top = s["results"][0] if s["results"] else None
            check("search %s finds the winding guide with citation" % mode,
                  top and top["citation"]["location"].endswith("winding_guide.md") and top["citation"]["verification_status"] == "verified"
                  and top["citation"]["trust_level"] == "approved" and top["citation"]["content_hash"] and top["citation"]["page_section"], top and top["citation"])
        check("hybrid is default mode", c.get("/api/v1/search", params={"q": "cooling"}, headers=R).json()["mode"] == "hybrid")
        check("Korean keyword search", "korean.md" in search("집중권 권선", "keyword")["results"][0]["citation"]["location"])
        for marker, fname in (("docxmarker", "report.docx"), ("pptxmarker", "deck.pptx"), ("xlsxmarker", "sheet.xlsx"),
                              ("한글문서마커", "hangul.hwpx"), ("pdfmarker", "manual.pdf"), ("xmlmarker", "config.xml"), ("400 volts", "data.json"),
                              ("greased", "page.html"), ("washer", "table.csv")):
            s = search(marker, "keyword")
            check("format %s indexed and searchable" % fname, s["results"] and s["results"][0]["citation"]["location"].endswith(fname),
                  s["results"][0]["citation"]["location"] if s["results"] else "no result")
        check("script/nav text of html not indexed", not search("alert", "keyword")["results"])

        # ---- incremental
        again = run_job(sid)
        check("second run: everything unchanged", again["stats"]["unchanged"] == 11 and again["stats"]["new"] == 0 and again["stats"]["chunks"] == 0, again["stats"])
        (files / "kb" / "winding_guide.md").write_text("# Winding guide\nRewritten: the zebra marker sentence replaces the old text.\n", encoding="utf-8")
        (files / "kb" / "sales.txt").unlink()
        third = run_job(sid)
        check("modified file -> updated, removed file -> deleted", third["stats"]["updated"] == 1 and third["stats"]["deleted"] == 1, third["stats"])
        check("new text searchable, old text and removed file gone", search("zebra marker", "keyword")["results"]
              and not search("twelve slot eight pole", "keyword")["results"] and not search("quarterly sales revenue", "keyword")["results"])

        vr = c.post("/api/v1/sources/%s/verify" % sid, json={"limit": 3}, headers=H).json()
        check("verify_source is a dry run with provenance scope note", vr["checked"] == 3 and "fact" in vr["scope"].lower())
        st = c.get("/api/v1/status", headers=R).json()
        check("status counts", st["sources"] >= 2 and st["documents"] == 10 and st["jobs"]["succeeded"] >= 3, st)

        # ---- credentials write-only and secrets never stored in clear
        sentinel = "LIVE-SENTINEL-" + hashlib.sha1(str(time.time()).encode()).hexdigest()[:12]
        cr = c.post("/api/v1/credentials", json={"label": "live-test", "kind": "token", "value": sentinel}, headers=H)
        check("credential created, response has no value", cr.status_code == 201 and sentinel not in cr.text)
        check("credential list has no value", sentinel not in c.get("/api/v1/credentials", headers=H).text)
        cred_file = data / "credentials.dpapi.json"
        check("DPAPI file exists and has no plaintext", cred_file.exists() and sentinel.encode() not in cred_file.read_bytes())
        time.sleep(1.0)
        blobs = b"".join(p.read_bytes() for p in data.glob("hub.sqlite3*"))
        check("sqlite DB (+wal) has no plaintext secret or API key", sentinel.encode() not in blobs and admin.encode() not in blobs and read.encode() not in blobs)

        # ---- notifications: real webhook to a local receiver, dry-run for telegram and email
        hm = c.post("/api/v1/credentials", json={"label": "hook-hmac", "kind": "secret", "value": "live-hmac-secret"}, headers=H).json()["id"]
        ch = c.post("/api/v1/channels", json={"name": "local-hook", "type": "webhook", "triggers": ["failed", "recovered"], "cooldown_sec": 1,
                                              "config": {"url": "http://127.0.0.1:%d/hook" % rport, "hmac_credential_id": hm}}, headers=H)
        check("webhook channel created (HTTP url gets a warning)", ch.status_code == 201 and ch.json()["warnings"], ch.text)
        cid = ch.json()["id"]
        real = c.post("/api/v1/channels/%s/test" % cid, json={"dry_run": False}, headers=H).json()
        check("real test send reaches the local receiver", real["status"] == "sent" and len(Receiver.log) == 1, real)
        body, hdr = Receiver.log[0]["body"], Receiver.log[0]["headers"]
        expected = hmac.new(b"live-hmac-secret", hdr["x-lrh-timestamp"].encode() + b"." + body, hashlib.sha256).hexdigest()
        check("webhook HMAC signature verifies", hdr["x-lrh-signature"] == "sha256=" + expected)
        tg_tok = c.post("/api/v1/credentials", json={"label": "bot", "kind": "token", "value": "123456:LIVE-FAKE-TOKEN-abcdefghijklmnopqrstu"}, headers=H).json()["id"]
        tg = c.post("/api/v1/channels", json={"name": "tg", "type": "telegram", "credential_id": tg_tok, "config": {"chat_id": "42"}}, headers=H).json()
        dry = c.post("/api/v1/channels/%s/test" % tg["id"], json={"dry_run": True}, headers=H)
        check("telegram dry-run masks the bot token and sends nothing", dry.status_code == 200 and "LIVE-FAKE-TOKEN" not in dry.text and dry.json()["status"] == "dry_run")
        mail_cred = c.post("/api/v1/credentials", json={"label": "smtp", "kind": "basic", "value": json.dumps({"username": "u", "password": "live-smtp-pw"})}, headers=H).json()["id"]
        em = c.post("/api/v1/channels", json={"name": "mail", "type": "email", "credential_id": mail_cred,
                                              "config": {"host": "smtp.example.com", "from": "hub@example.com", "to": ["ops@example.com"]}}, headers=H).json()
        edry = c.post("/api/v1/channels/%s/test" % em["id"], json={"dry_run": True}, headers=H)
        check("email dry-run sends nothing and hides secrets", edry.status_code == 200 and "live-smtp-pw" not in edry.text and edry.json()["status"] == "dry_run")
        before = len(Receiver.log)
        bad = c.patch("/api/v1/sources/" + sid, json={"endpoint": str(tmp / "not-allowed")}, headers=H).json()
        failed_job = run_job(sid)
        check("failing job -> failed status with clear reason", failed_job["status"] == "failed" and "allowed" in (failed_job["error"] or "").lower(), failed_job)
        time.sleep(0.5)
        events = [json.loads(x["body"]) for x in Receiver.log[before:]]
        check("failed event delivered to the local receiver", any(e["type"] == "failed" and e["source"]["name"] == "knowledge-base" for e in events), events)
        c.patch("/api/v1/sources/" + sid, json={"endpoint": str(files / "kb")}, headers=H)
        recovered_job = run_job(sid)
        time.sleep(0.5)
        events = [json.loads(x["body"]) for x in Receiver.log[before:]]
        check("recovery event delivered after the fix", recovered_job["status"] == "succeeded" and any(e["type"] == "recovered" for e in events), recovered_job["status"])
        payload_text = json.dumps(events) + " ".join(x["body"].decode() for x in Receiver.log)
        check("notification payloads contain no secrets or document text", all(s not in payload_text for s in (sentinel, "live-hmac-secret", admin, "zebra", "Rewritten")))
        nlog = c.get("/api/v1/notifications/log", headers=H).json()
        check("notification log recorded sent + dry_run", {"sent", "dry_run"} <= {r["status"] for r in nlog})

        # ---- schedules
        sch = c.post("/api/v1/schedules", json={"name": "nightly", "kind": "cron", "expr": "0 2 * * *", "source_id": sid}, headers=H)
        check("schedule created with next_run", sch.status_code == 201 and sch.json()["next_run"] > time.time())
        check("invalid cron rejected", c.post("/api/v1/schedules", json={"name": "x", "kind": "cron", "expr": "99 * * * *"}, headers=H).status_code == 422)

        # ---- logs
        logs = c.get("/api/v1/logs", params={"limit": 200}, headers=H).json()
        check("logs are redacted", all(sentinel not in x["message"] for x in logs))
        check("log export txt/json", c.get("/api/v1/logs/export", params={"fmt": "txt"}, headers=H).status_code == 200
              and isinstance(c.get("/api/v1/logs/export", params={"fmt": "json"}, headers=H).json(), list))

        # ---- skill client script against the live server
        cenv = dict(env, LRH_URL=base, LRH_API_KEY=read)
        cli = subprocess.run([sys.executable, "-I", str(ROOT / "skills" / "local-rag-hub" / "scripts" / "lrh_client.py"), "search", "zebra marker", "--mode", "keyword"],
                             capture_output=True, text=True, env=cenv, timeout=60, encoding="utf-8")
        check("skill client script searches the live server", cli.returncode == 0 and "winding_guide.md" in cli.stdout and read not in cli.stdout + cli.stderr, cli.stderr)
        h_cli = subprocess.run([sys.executable, "-I", str(ROOT / "skills" / "local-rag-hub" / "scripts" / "lrh_client.py"), "health"], capture_output=True, text=True, env=cenv, timeout=60)
        check("skill client health", h_cli.returncode == 0 and '"ok"' in h_cli.stdout)

        # ---- MCP over a real stdio transport
        results["mcp"] = asyncio.run(mcp_stdio_check(base, read, admin, sid, files))
        for k, v in results["mcp"].items():
            if isinstance(v, bool):
                check("MCP stdio: " + k, v)

        # ---- browser UI
        c.post("/api/v1/sources", json={"name": "<img src=x onerror=window.__xss=1>", "type": "local_folder", "endpoint": str(files / "kb")}, headers=H)
        shots = ROOT / "artifacts" / "screenshots"
        ui_env = dict(env, LRH_UI_KEY=admin)
        ui_run = subprocess.run([SYSTEM_PY, str(ROOT / "tools" / "ui_check.py"), base, str(shots)], capture_output=True, text=True, env=ui_env, timeout=240, encoding="utf-8")
        try:
            ui_res = json.loads(ui_run.stdout.strip().splitlines()[-1])
        except Exception:
            ui_res = {"ok": False, "error": (ui_run.stdout + ui_run.stderr)[-500:]}
        results["ui"] = ui_res
        check("browser: UI loads, every tab renders, no JS console errors", ui_res.get("ok") is True and not ui_res.get("console_errors") and not ui_res.get("page_errors"), json.dumps(ui_res)[:400])
        check("browser: untrusted source name shown as text, no XSS", ui_res.get("xss_triggered") is False and ui_res.get("xss_name_rendered_as_text") is True)
        check("browser: secret input cleared and never echoed", ui_res.get("secret_input_cleared") is True and ui_res.get("secret_in_page") is False)
        check("browser: mobile layout has no horizontal overflow", ui_res.get("mobile_overflow") is False)

        # ---- stop
        stop = ps("stop.ps1", env, timeout=60)
        check("scripts\\stop.ps1 stops the server", stop.returncode == 0, stop.stdout + stop.stderr)
        time.sleep(1.5)
        with socket.socket() as s:
            s.settimeout(1)
            check("port released after stop", s.connect_ex(("127.0.0.1", port)) != 0)
    finally:
        try:
            ps("stop.ps1", env, timeout=60)
        except Exception:
            pass
        receiver.shutdown()
        passed = sum(1 for x in checks if x["ok"])
        results.update({"generated": time.strftime("%Y-%m-%d %H:%M:%S"), "duration_sec": round(time.time() - started, 1),
                        "python": sys.version.split()[0], "platform": platform.platform(), "checks_passed": passed,
                        "checks_failed": len(checks) - passed, "checks": checks})
        (ROOT / "artifacts").mkdir(exist_ok=True)
        (ROOT / "artifacts" / "verification.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
        # scrub: make sure no secret value reached the verification file
        text = (ROOT / "artifacts" / "verification.json").read_text(encoding="utf-8")
        if admin and admin in text:
            raise SystemExit("admin key leaked into verification.json")
        shutil.rmtree(tmp, ignore_errors=True)
        if results.get("note_env") and (ROOT / ".env").exists():
            (ROOT / ".env").unlink()
        print("\n%d checks: %d passed, %d failed" % (len(checks), passed, len(checks) - passed))
    return 0 if all(x["ok"] for x in checks) else 1


async def mcp_stdio_check(base, read_key, admin_key, sid, files):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    out = {}

    def text_of(res):
        for block in res.content:
            t = getattr(block, "text", None)
            if t is not None:
                return t
        return ""

    for scope, key in (("read", read_key), ("admin", admin_key)):
        params = StdioServerParameters(command=str(VENV_PY), args=["-m", "local_rag_hub.mcp_server"],
                                       env={**os.environ, "LRH_URL": base, "LRH_API_KEY": key, "PYTHONPATH": ""})
        async with stdio_client(params) as (rd, wr):
            async with ClientSession(rd, wr) as session:
                await session.initialize()
                tools = sorted(t.name for t in (await session.list_tools()).tools)
                out["%s_tools" % scope] = tools == ["get_job", "list_sources", "run_index", "search", "verify_source"]
                found = json.loads(text_of(await session.call_tool("search", {"query": "zebra marker", "mode": "keyword"})))
                out["%s_search_with_citation" % scope] = bool(found["results"]) and found["results"][0]["citation"]["location"].endswith("winding_guide.md")
                src_list = json.loads(text_of(await session.call_tool("list_sources", {})))
                out["%s_list_sources" % scope] = any(s["id"] == sid for s in src_list["sources"])
                run = await session.call_tool("run_index", {"source_id": sid})
                if scope == "read":
                    out["read_run_index_refused"] = bool(getattr(run, "is_error", getattr(run, "isError", False))) and "admin" in text_of(run).lower()
                else:
                    job = json.loads(text_of(run))["jobs"][0]
                    out["admin_run_index_started"] = job["id"].startswith("job_")
                    for _ in range(120):
                        st = json.loads(text_of(await session.call_tool("get_job", {"job_id": job["id"]})))["job"]["status"]
                        if st not in ("queued", "running"):
                            break
                        await asyncio.sleep(0.5)
                    out["admin_get_job_finished"] = st == "succeeded"
                    ver = await session.call_tool("verify_source", {"source_id": sid, "limit": 2})
                    out["admin_verify_source"] = "scope" in text_of(ver)
    return out


if __name__ == "__main__":
    sys.exit(main())
