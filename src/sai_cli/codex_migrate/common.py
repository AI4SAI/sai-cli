"""Shared constants, cross-platform path/safety helpers, Zstd codec, and SQLite utilities.

Python 3.9+ standard library only. Apache-2.0 License.
"""

from __future__ import annotations

import hashlib
import importlib
import os
import platform
import re
import shutil
import sqlite3
import stat
import subprocess
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

TOOL_VERSION = "1.0.0"
BUNDLE_SCHEMA = "sai-codex-migration-bundle/v1"
CATALOG_SCHEMA = "sai-research-data-catalog/v1"
JOURNAL_SCHEMA = "sai-codex-migration-journal/v1"

FILE_ATTRIBUTE_REPARSE_POINT = 0x400
DEFAULT_CHUNK_MB = 48
DEFAULT_JOBS = 8

UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
ORDINAL_BYTES_RE = re.compile(rb'"ordinal"\s*:\s*(\d+)')
WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:(?:[\\/]|$)")
UNSAFE_DIR_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')

CRED_KEYWORDS = ("secret", "token", "credential", "passwd", "password", "oauth", "apikey", "api_key")
CRED_SUFFIXES = (".key", ".pem", ".p12", ".pfx", ".kdbx", ".jks")
EXCL_TOP_CREDS = {"auth.json", ".env", "mcp-oauth-locks", "installation_id"}
EXCL_TOP_CONFIG = {
    "config.toml", "hooks.json", "hooks", ".codex-global-state.json",
    "models.json", "version.json", ".personality_migration", ".sandbox_migration",
}
EXCL_TOP_OFFICIAL = {"plugins", "packages"}
EXCL_TOP_RUNTIME = {
    "log", "tmp", ".tmp", "shell_snapshots", "rollout-migrations", "recovery",
    "worktrees", "app-server-control", "app-server-daemon", "thread-writer-locks",
    "tui-thread-reference-capabilities", "migration-backups",
}
SKIP_WALK_DIRS = {".git", "node_modules", "__pycache__"}
STORED_EXTS = {".zst", ".zip", ".gz", ".xz", ".bz2", ".png", ".jpg", ".jpeg", ".webp", ".pdf", ".mp4"}

EXCL_STATE_TABLES = {
    "_sqlx_migrations", "sqlite_sequence", "remote_control_enrollments",
    "external_agent_config_imports", "backfill_state",
    "rollout_migration_state", "rollout_migration_skipped_rollouts",
}
EXCL_MEM_TABLES = {"_sqlx_migrations", "sqlite_sequence", "jobs", "consolidation_progress"}
EXCL_SYS_TABLES = {"_sqlx_migrations", "sqlite_sequence"}


class MigrationError(RuntimeError):
    """Actionable migration error carrying a machine-readable code."""

    def __init__(self, message: str, *, code: str = "migration_failed") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def is_windows_path(value: str) -> bool:
    t = value.strip()
    return bool(t and (WIN_DRIVE_RE.match(t) or t.startswith(("\\\\", "//?/", "//./"))))


def normalize_match_path(raw: str) -> str:
    text = raw.strip().replace("\\", "/")
    if text.lower().startswith("//?/unc/"):
        text = "//" + text[8:]
    elif text.startswith("//?/"):
        text = text[4:]
    while "//" in text[2:]:
        text = text[:2] + text[2:].replace("//", "/")
    if len(text) > 1 and not re.match(r"^[A-Za-z]:/$", text):
        text = text.rstrip("/")
    if is_windows_path(raw) or re.match(r"^[A-Za-z]:", text) or text.startswith("//"):
        return text.casefold()
    return text


def path_relative_suffix(path_str: str, prefix_str: str) -> str | None:
    norm_p, norm_pre = normalize_match_path(path_str), normalize_match_path(prefix_str)
    if not norm_pre:
        return None
    if norm_p == norm_pre:
        return ""
    sep = norm_pre if norm_pre.endswith("/") else norm_pre + "/"
    if not norm_p.startswith(sep):
        return None
    cleaned = path_str.strip().replace("\\", "/")
    if cleaned.lower().startswith("//?/unc/"):
        cleaned = "//" + cleaned[8:]
    elif cleaned.startswith("//?/"):
        cleaned = cleaned[4:]
    return cleaned.rstrip("/")[len(sep) :].lstrip("/")


def safe_dir_name(label: str, fallback: str) -> str:
    cleaned = UNSAFE_DIR_RE.sub("_", (label or "").strip()).strip(" .")
    return fallback if (not cleaned or cleaned in {".", ".."}) else cleaned


def slugify_id(label: str, fallback: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "-", (label or "").strip().lower()).strip("-") or fallback


def is_link_or_reparse(path: Path) -> bool:
    """Detect POSIX symlinks and Windows NTFS junctions before opening."""
    try:
        st = path.lstat()
    except OSError:
        return True
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT)


def is_credential_name(name: str) -> bool:
    low = name.lower()
    return (
        low in EXCL_TOP_CREDS
        or low.startswith(("auth.json.", ".env."))
        or low.endswith(CRED_SUFFIXES)
        or any(k in low for k in CRED_KEYWORDS)
    )


def classify_sqlite_db(filename: str) -> str | None:
    low = filename.lower()
    if not low.endswith(".sqlite"):
        return None
    for kind, prefixes in (
        ("state", ("state_", "state.sqlite")),
        ("thread_history", ("thread_history_", "thread_history.sqlite")),
        ("memories", ("memories",)),
        ("goals", ("goals",)),
    ):
        if low.startswith(prefixes):
            return kind
    return None


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(chunk_size), b""):
            h.update(block)
    return h.hexdigest()


def ensure_safe_zip_member(name: str, info: zipfile.ZipInfo) -> PurePosixPath:
    if name.startswith(("/", "\\")) or "\x00" in name or WIN_DRIVE_RE.match(name):
        raise MigrationError(f"Unsafe archive member path: {name!r}", code="unsafe_bundle")
    posix = PurePosixPath(name)
    if ".." in posix.parts:
        raise MigrationError(f"Archive member escapes staging root: {name!r}", code="unsafe_bundle")
    mode = info.external_attr >> 16
    if mode and stat.S_ISLNK(mode):
        raise MigrationError(f"Archive contains forbidden symbolic link: {name!r}", code="unsafe_bundle")
    return posix


def parse_rollout_ids(filename: str) -> tuple[str | None, str | None]:
    stem = filename[:-4] if filename.endswith(".zst") else filename
    stem = stem[:-6] if stem.endswith(".jsonl") else stem
    uuids = UUID_RE.findall(stem)
    if not uuids:
        return None, None
    if len(uuids) >= 2 and stem.endswith(f"{uuids[-2]}_{uuids[-1]}"):
        return uuids[-2].lower(), uuids[-1].lower()
    return uuids[-1].lower(), uuids[-1].lower()


def open_sqlite_readonly(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri()
    try:
        return sqlite3.connect(uri + "?mode=ro", uri=True, timeout=30.0)
    except sqlite3.OperationalError:
        return sqlite3.connect(uri + "?mode=ro&immutable=1", uri=True, timeout=30.0)


def snapshot_sqlite(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    try:
        sconn = sqlite3.connect(str(src), timeout=30.0)
    except sqlite3.OperationalError:
        sconn = open_sqlite_readonly(src)
    dconn = sqlite3.connect(str(dst))
    try:
        sconn.backup(dconn)
        dconn.commit()
    finally:
        dconn.close()
        sconn.close()


def table_names(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()]


def table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()]


def default_codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser()


def default_agents_skills_dir() -> Path:
    return Path.home() / ".agents" / "skills"


def default_device_label() -> str:
    sys_name = platform.system().lower()
    return "windows-pc" if sys_name.startswith("win") else ("macos-host" if sys_name == "darwin" else "linux-host")


class ZstdCodec:
    """Zero-mandatory-dependency Zstd codec with automatic backend detection."""

    def __init__(self, preferred_backend: str | None = None) -> None:
        self.backend = preferred_backend or self._detect_backend()

    @staticmethod
    def _detect_backend() -> str:
        for mod_name in ("compression.zstd", "zstandard", "pyzstd"):
            try:
                importlib.import_module(mod_name)
                return mod_name
            except Exception:
                continue
        for tool in ("zstd", "unzstd"):
            if shutil.which(tool):
                return f"{tool}-cli"
        return "none"

    @property
    def can_decompress(self) -> bool:
        return self.backend != "none"

    @property
    def can_compress(self) -> bool:
        return self.backend in {"compression.zstd", "zstandard", "pyzstd", "zstd-cli"}

    def _run_py_stream(self, src: Path, dst: Path, *, compress: bool) -> None:
        mod = importlib.import_module(self.backend)
        if self.backend == "zstandard":
            ctx = mod.ZstdCompressor() if compress else mod.ZstdDecompressor()
            with src.open("rb") as r, dst.open("wb") as w:
                ctx.copy_stream(r, w)
        else:
            open_r = src.open("rb") if compress else mod.open(src, "rb")
            open_w = mod.open(dst, "wb") if compress else dst.open("wb")
            with open_r as r, open_w as w:
                shutil.copyfileobj(r, w, length=1024 * 1024)

    def decompress_file(self, src: Path, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if self.backend in {"compression.zstd", "zstandard", "pyzstd"}:
            self._run_py_stream(src, dst, compress=False)
            return
        if self.backend in {"zstd-cli", "unzstd-cli"}:
            cmd = ["zstd", "-dc", "--", str(src)] if self.backend == "zstd-cli" else ["unzstd", "-c", "--", str(src)]
            with dst.open("wb") as w:
                proc = subprocess.run(cmd, stdout=w, stderr=subprocess.PIPE, check=False)
            if proc.returncode != 0:
                raise MigrationError(
                    f"Failed to decompress {src.name}: {proc.stderr.decode('utf-8', errors='replace').strip()}",
                    code="zstd_decompress_failed",
                )
            return
        raise MigrationError(
            f"Cannot decompress {src.name}: no Zstd backend found. "
            "Install `zstd` (e.g. `apt install zstd` / `winget install facebook.zstd`) or `pip install zstandard`.",
            code="zstd_unavailable",
        )

    def compress_file(self, src: Path, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if self.backend in {"compression.zstd", "zstandard", "pyzstd"}:
            self._run_py_stream(src, dst, compress=True)
            return
        if self.backend == "zstd-cli":
            with dst.open("wb") as w:
                proc = subprocess.run(["zstd", "-c", "--", str(src)], stdout=w, stderr=subprocess.PIPE, check=False)
            if proc.returncode != 0:
                raise MigrationError(
                    f"Failed to compress {src.name}: {proc.stderr.decode('utf-8', errors='replace').strip()}",
                    code="zstd_compress_failed",
                )
            return
        raise MigrationError("No Zstd encoder available.", code="zstd_unavailable")
