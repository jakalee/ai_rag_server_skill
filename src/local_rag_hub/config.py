"""Settings, defaults and bind-safety rules."""
import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

SEARCH_MODES = ("keyword", "similarity", "hybrid")
DEFAULT_FILE_TYPES = ["txt", "md", "html", "json", "csv", "xml", "pdf", "docx", "pptx", "xlsx", "hwpx", "hwp"]


class ConfigError(ValueError):
    pass


def is_loopback(host: str) -> bool:
    h = (host or "").strip().strip("[]")
    if h.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


@dataclass
class Settings:
    data_dir: Path = field(default_factory=lambda: Path("data"))
    host: str = "127.0.0.1"
    port: int = 8792
    default_search_mode: str = "hybrid"
    default_file_types: List[str] = field(default_factory=lambda: list(DEFAULT_FILE_TYPES))
    allowed_roots: List[Path] = field(default_factory=list)       # local_folder connector allow-list
    max_file_size_mb: int = 50
    log_retention_days: int = 30
    log_max_rows: int = 50000
    log_max_mb: int = 20
    min_free_mb: int = 200
    embedding_backend: str = "hash"                                # hash | sentence-transformers
    vector_backend: str = "sqlite"                                 # sqlite | chroma
    scheduler_enabled: bool = True
    job_workers: int = 1
    password_backend: str = "argon2-cffi"
    public_origin: str = ""

    def __post_init__(self):
        self.data_dir = Path(self.data_dir)
        self.allowed_roots = [Path(p) for p in self.allowed_roots]
        if self.default_search_mode not in SEARCH_MODES:
            raise ConfigError("default_search_mode must be one of %s" % ", ".join(SEARCH_MODES))
        if not (0 < int(self.port) < 65536):
            raise ConfigError("port out of range")
        if self.job_workers < 1:
            raise ConfigError("job_workers must be positive")
        if self.public_origin:
            from urllib.parse import urlsplit
            origin = urlsplit(self.public_origin)
            if origin.scheme != "https" or not origin.hostname or origin.username or origin.password or origin.path or origin.query or origin.fragment:
                raise ConfigError("LRH_PUBLIC_ORIGIN must be an HTTPS origin without a path")

    # derived paths
    @property
    def sqlite_path(self) -> Path:
        return self.data_dir / "hub.sqlite3"

    @property
    def chroma_path(self) -> Path:
        return self.data_dir / "chroma"

    @property
    def credentials_path(self) -> Path:
        return self.data_dir / "credentials.dpapi.json"

    @property
    def profiles_dir(self) -> Path:
        return self.data_dir / "profiles"

    @property
    def secrets_dir(self) -> Path:
        return self.data_dir / "secrets"

    @classmethod
    def from_env(cls, env: Optional[dict] = None) -> "Settings":
        env = os.environ if env is None else env
        kw = {}
        if env.get("LRH_HOST"):
            kw["host"] = env["LRH_HOST"]
        if env.get("LRH_PORT"):
            kw["port"] = int(env["LRH_PORT"])
        if env.get("LRH_DATA_DIR"):
            kw["data_dir"] = Path(env["LRH_DATA_DIR"])
        for name, key in (("password_backend", "LRH_PASSWORD_BACKEND"), ("public_origin", "LRH_PUBLIC_ORIGIN")):
            if env.get(key):
                kw[name] = env[key]
        if env.get("LRH_DEFAULT_SEARCH_MODE"):
            kw["default_search_mode"] = env["LRH_DEFAULT_SEARCH_MODE"]
        if env.get("LRH_ALLOWED_ROOTS"):
            kw["allowed_roots"] = [Path(p) for p in env["LRH_ALLOWED_ROOTS"].split(os.pathsep) if p]
        if env.get("LRH_DEFAULT_FILE_TYPES"):
            kw["default_file_types"] = [t.strip().lower().lstrip(".") for t in env["LRH_DEFAULT_FILE_TYPES"].split(",") if t.strip()]
        for name, key in (("max_file_size_mb", "LRH_MAX_FILE_SIZE_MB"), ("log_retention_days", "LRH_LOG_RETENTION_DAYS"),
                          ("log_max_rows", "LRH_LOG_MAX_ROWS"), ("job_workers", "LRH_JOB_WORKERS"),
                          ("log_max_mb", "LRH_LOG_MAX_MB"), ("min_free_mb", "LRH_MIN_FREE_MB")):
            if env.get(key):
                kw[name] = int(env[key])
        for name, key in (("embedding_backend", "LRH_EMBEDDING_BACKEND"), ("vector_backend", "LRH_VECTOR_BACKEND")):
            if env.get(key):
                kw[name] = env[key]
        if env.get("LRH_SCHEDULER_ENABLED"):
            kw["scheduler_enabled"] = env["LRH_SCHEDULER_ENABLED"].strip().lower() in ("1", "true", "yes", "on")
        return cls(**kw)


def load_env_file(path: Path, env: Optional[dict] = None) -> dict:
    """Parse KEY=VALUE lines (no export, no interpolation) and merge into env without overriding existing keys."""
    env = os.environ if env is None else env
    path = Path(path)
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return env


def validate_bind(settings: Settings, has_admin_key: bool, has_admin_account: bool = False) -> None:
    if not is_loopback(settings.host) and not (has_admin_key and has_admin_account):
        raise ConfigError("non-loopback binding requires an administrator account and an admin API key")
