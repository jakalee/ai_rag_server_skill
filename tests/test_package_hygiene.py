"""Slice 10: agent skill, PowerShell scripts, docs and repository hygiene (no secrets, no personal data)."""
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / "skills" / "local-rag-hub"
SCRIPTS = ROOT / "scripts"
PS = shutil.which("powershell") or shutil.which("pwsh")
needs_ps = pytest.mark.skipif(PS is None, reason="PowerShell not available")

SKIP_DIRS = {".venv", ".git", "data", "artifacts", "__pycache__", ".pytest_cache", "node_modules", "build", "dist"}


def text_files():
    for p in ROOT.rglob("*"):
        if p.is_file() and not (set(p.relative_to(ROOT).parts) & SKIP_DIRS) and p.suffix.lower() in (
                ".py", ".md", ".txt", ".ps1", ".cmd", ".toml", ".html", ".js", ".css", ".json", ".example", ".xml", ".yml", ".yaml"):
            yield p


# ====================================================================== skill
def test_skill_frontmatter_and_size():
    text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    assert m, "missing YAML front matter"
    fm = dict(line.split(":", 1) for line in m.group(1).splitlines() if ":" in line)
    assert fm["name"].strip() == "local-rag-hub"
    desc = fm["description"].strip()
    assert 60 < len(desc) <= 1024 and "RAG" in desc
    assert len(text.splitlines()) < 500


def test_skill_covers_required_topics():
    text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    for topic in ("설치", "서버 시작", "health", "source", "검색", "citation", "job", "보안", "admin", "LRH_API_KEY",
                  "출처 검증", "references/", "scripts/lrh_client.py"):
        assert topic.lower() in text.lower(), topic
    assert "사실" in text and "8792" in text


def test_skill_references_and_script_exist():
    for rel in ("references/api.md", "references/security.md", "references/connectors.md", "scripts/lrh_client.py"):
        assert (SKILL / rel).is_file(), rel
    assert "8791" not in (SKILL / "SKILL.md").read_text(encoding="utf-8")


def test_client_script_help_and_no_third_party_imports():
    src = (SKILL / "scripts" / "lrh_client.py").read_text(encoding="utf-8")
    assert "import requests" not in src and "import httpx" not in src          # stdlib only: works anywhere
    r = subprocess.run([sys.executable, "-I", str(SKILL / "scripts" / "lrh_client.py"), "--help"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and "search" in r.stdout and "health" in r.stdout
    r2 = subprocess.run([sys.executable, "-I", str(SKILL / "scripts" / "lrh_client.py"), "search", "x"], capture_output=True, text=True,
                        timeout=30, env={"SYSTEMROOT": "C:\\Windows"})
    assert r2.returncode == 2 and "LRH_API_KEY" in r2.stderr


# ====================================================================== PowerShell scripts
PS_FILES = ["install.ps1", "start.ps1", "stop.ps1", "health_check.ps1", "register_task.ps1", "install_skill.ps1"]


@needs_ps
@pytest.mark.parametrize("name", PS_FILES)
def test_powershell_scripts_parse(name):
    path = SCRIPTS / name
    assert path.is_file(), name
    cmd = ("$e=$null; [void][System.Management.Automation.Language.Parser]::ParseFile('%s',[ref]$null,[ref]$e); "
           "if($e -and $e.Count){ $e | ForEach-Object { $_.Message }; exit 1 } else { exit 0 }" % str(path).replace("'", "''"))
    r = subprocess.run([PS, "-NoProfile", "-NonInteractive", "-Command", cmd], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr


def test_cmd_wrappers_exist_and_use_safe_flags():
    for name in ("install.cmd", "start.cmd", "stop.cmd", "health_check.cmd"):
        t = (SCRIPTS / name).read_text(encoding="utf-8", errors="replace")
        assert "-NoProfile" in t and "-ExecutionPolicy Bypass" in t and "-File" in t, name


def test_scripts_block_pythonpath_leak_and_use_port_8792():
    for name in ("install.ps1", "start.ps1"):
        t = (SCRIPTS / name).read_text(encoding="utf-8")
        assert re.search(r"PYTHONPATH", t) and re.search(r"Remove-Item\s+Env:\\?PYTHONPATH|PYTHONPATH\s*=\s*\$null|PYTHONPATH\s*=\s*''", t), name
    assert "8792" in (SCRIPTS / "health_check.ps1").read_text(encoding="utf-8")
    for p in SCRIPTS.iterdir():
        assert "8791" not in p.read_text(encoding="utf-8", errors="ignore") and "8887" not in p.read_text(encoding="utf-8", errors="ignore")


def test_register_task_script_does_not_register_unless_asked():
    t = (SCRIPTS / "register_task.ps1").read_text(encoding="utf-8")
    assert "[switch]$Register" in t and re.search(r"if\s*\(\s*\$Register\s*\)", t)
    assert t.count("Register-ScheduledTask") + t.count("schtasks /Create") >= 1


@needs_ps
def test_register_task_writes_xml_without_registering(tmp_path):
    out = tmp_path / "task.xml"
    r = subprocess.run([PS, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPTS / "register_task.ps1"),
                        "-OutFile", str(out), "-WithWatchdog"], capture_output=True, text=True, timeout=60, cwd=str(ROOT))
    assert r.returncode == 0, r.stdout + r.stderr
    raw = out.read_bytes()
    assert raw[:2] in (b"\xff\xfe", b"\xfe\xff"), "Task Scheduler XML must be UTF-16 as declared in its header"
    xml = raw.decode("utf-16")
    assert "<Task" in xml and "UTF-16" in xml and "pythonw.exe" in xml and "serve --task-host" in xml
    for field in ("<Delay>PT10S</Delay>", "<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>",
                  "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>", "<RestartOnFailure>", "<Count>3</Count>",
                  "<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>"):
        assert field in xml
    watchdog = out.with_suffix(".watchdog.xml").read_text(encoding="utf-16")
    assert "<Interval>PT1M</Interval>" in watchdog and "server watchdog" in watchdog
    assert "not registered" in (r.stdout + r.stderr).lower() or "-Register" in (r.stdout + r.stderr)


@needs_ps
def test_install_skill_previews_then_copies_and_never_overwrites(tmp_path):
    target = tmp_path / "agent_skills"
    base = [PS, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPTS / "install_skill.ps1"), "-Target", str(target)]
    pre = subprocess.run(base, capture_output=True, text=True, timeout=60, cwd=str(ROOT))
    assert pre.returncode == 0 and "SKILL.md" in pre.stdout and not target.exists()          # preview only
    applied = subprocess.run(base + ["-Apply"], capture_output=True, text=True, timeout=60, cwd=str(ROOT))
    assert applied.returncode == 0, applied.stdout + applied.stderr
    installed = target / "local-rag-hub" / "SKILL.md"
    assert installed.is_file()
    installed.write_text("USER EDIT", encoding="utf-8")
    again = subprocess.run(base + ["-Apply"], capture_output=True, text=True, timeout=60, cwd=str(ROOT))
    assert again.returncode != 0 and "exist" in (again.stdout + again.stderr).lower()
    assert installed.read_text(encoding="utf-8") == "USER EDIT"
    nothing = subprocess.run([PS, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                              str(SCRIPTS / "install_skill.ps1")], capture_output=True, text=True, timeout=60, cwd=str(ROOT))
    assert nothing.returncode != 0                                                         # -Target is mandatory


# ====================================================================== docs and licence
def test_readme_is_korean_and_complete():
    t = (ROOT / "README.md").read_text(encoding="utf-8")
    for section in ("5분 설치", "관리 UI", "local_folder", "public_web", "authenticated_web", "webdav", "ftp", "google_drive",
                    "email", "sql", "보안", "백업", "복원", "Claude", "Hermes", "Dify", "MCP", "출처 검증", "8792"):
        assert section in t, section
    assert re.search(r"사실 (확인|검증)", t), "must explain provenance verification vs factual verification"
    assert "Claude Code" in t and re.search(r"도움|assist", t), "AI assistance disclosure"
    assert "STEP" not in t


def test_dify_guide_and_notices_exist():
    assert (ROOT / "docs" / "dify.md").is_file()
    dify = (ROOT / "docs" / "dify.md").read_text(encoding="utf-8")
    assert "External Knowledge" in dify and "/api/v1/search" in dify
    lic = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in lic and "Permission is hereby granted" in lic
    notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    for dep in ("FastAPI", "Uvicorn", "httpx", "pytest", "pypdf", "paramiko", "Playwright", "ChromaDB", "sentence-transformers", "mcp"):
        assert dep.lower() in notices.lower(), dep
    assert "trademark" in notices.lower() or "상표" in notices
    assert "Claude Code" in notices or "Claude Code" in (ROOT / "README.md").read_text(encoding="utf-8")


def test_requirements_files_are_ranged_not_open():
    for name in ("requirements.txt", "requirements-optional.txt"):
        lines = [l.strip() for l in (ROOT / name).read_text(encoding="utf-8").splitlines() if l.strip() and not l.startswith("#")]
        assert lines
        for l in lines:
            assert re.search(r">=.*,<|==", l), "unbounded requirement: " + l


# ====================================================================== repository hygiene
def test_gitignore_blocks_runtime_data_and_secrets():
    g = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for pat in ("data/", "logs/", "secrets/", ".env", "*.db", "*.sqlite3", ".venv/", "*.dpapi"):
        assert pat in g, pat


FORBIDDEN = [re.compile(p, re.I) for p in (
    r"j" + r"mag", r"must" + r"ang", r"jak" + r"al", r"emi" + r"emc", r"C:\\Users\\admin", r"D:\\Hermes",
    r"192\.168\.\d+\.\d+", r"synology",
)]
SECRET_PATTERNS = [re.compile(p) for p in (
    r"lrh_(?:admin|read)_[A-Za-z0-9_\-]{24,}", r"\bbot\d{6,}:[A-Za-z0-9_\-]{20,}", r"AKIA[0-9A-Z]{16}", r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    r"ghp_[A-Za-z0-9]{30,}", r"xox[abp]-[A-Za-z0-9-]{20,}",
)]


def test_no_personal_or_company_data_in_repo():
    offenders = []
    for p in text_files():
        if p.name == "test_package_hygiene.py":
            continue
        content = p.read_text(encoding="utf-8", errors="ignore")
        for pat in FORBIDDEN:
            if pat.search(content):
                offenders.append("%s: %s" % (p.relative_to(ROOT), pat.pattern))
    assert not offenders, offenders


def test_no_secret_looking_strings_in_repo():
    offenders = []
    for p in text_files():
        if p.name == "test_package_hygiene.py":
            continue
        content = p.read_text(encoding="utf-8", errors="ignore")
        for pat in SECRET_PATTERNS:
            if pat.search(content):
                offenders.append("%s: %s" % (p.relative_to(ROOT), pat.pattern))
    assert not offenders, offenders


def test_no_todo_stubs_or_fake_success_in_source():
    bad = []
    for p in (ROOT / "src").rglob("*.py"):
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"\bTODO\b|\bFIXME\b|NotImplementedError\(\s*\)|raise NotImplementedError$", line):
                if "def " in line or "Connector" in p.name or True:
                    bad.append("%s:%d %s" % (p.name, i, line.strip()))
    # base-class contract methods raise NotImplementedError by design; nothing else may
    bad = [b for b in bad if not b.startswith("base.py")]
    assert not bad, bad
