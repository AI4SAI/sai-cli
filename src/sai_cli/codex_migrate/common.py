"""Shared constants, cross-platform path/safety helpers, Zstd codec, locking, and SQLite utilities.

Python 3.9+ standard library only. Apache-2.0 License.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import os
import platform
import re
import shutil
import sqlite3
import stat
import subprocess
import time
import zipfile
from collections.abc import Iterator, Sequence
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

TOOL_VERSION = "1.1.0"
BUNDLE_SCHEMA = "sai-codex-migration-bundle/v1"
CATALOG_SCHEMA = "sai-research-data-catalog/v1"
JOURNAL_SCHEMA = "sai-codex-migration-journal/v2"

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
    "tui-thread-reference-capabilities", "migration-backups", ".sai-migrate.lock",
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
    """Actionable migration error carrying a machine-readable code and optional backup_dir."""

    def __init__(self, message: str, *, code: str = "migration_failed", backup_dir: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.backup_dir = backup_dir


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


def assert_safe_rel_path(raw: str, *, code: str = "unsafe_path") -> PurePosixPath:
    if not raw or raw.startswith(("/", "\\")) or "\x00" in raw or "\\" in raw or WIN_DRIVE_RE.match(raw):
        raise MigrationError(f"Unsafe relative path: {raw!r}", code=code)
    posix = PurePosixPath(raw)
    if not posix.parts or any(part in {"", ".", ".."} for part in posix.parts):
        raise MigrationError(f"Relative path escapes root: {raw!r}", code=code)
    return posix


def assert_path_within_roots(path: Path, allowed_roots: Sequence[Path], *, code: str = "unsafe_path") -> Path:
    """Ensure path stays strictly within allowed_roots with zero symlink/reparse components."""
    expanded = path.expanduser()
    if not expanded.is_absolute():
        raise MigrationError(f"Expected absolute target path: {path}", code=code)
    if ".." in expanded.parts:
        raise MigrationError(f"Target path contains traversal segments: {path}", code=code)

    matched_root: Path | None = None
    for root in allowed_roots:
        r_abs = root.expanduser().resolve()
        # Check prefix lexically first (before resolving potential symlink leaf), then verify components.
        try:
            rel_parts = expanded.relative_to(root.expanduser()).parts
            matched_root = root.expanduser()
            break
        except ValueError:
            try:
                rel_parts = expanded.relative_to(r_abs).parts
                matched_root = r_abs
                break
            except ValueError:
                continue

    if matched_root is None:
        raise MigrationError(f"Path outside authorized migration roots: {path}", code=code)

    if matched_root.exists() and is_link_or_reparse(matched_root):
        raise MigrationError(f"Authorized root is a symlink/junction: {matched_root}", code=code)

    cur = matched_root
    for part in rel_parts:
        cur = cur / part
        if cur.exists() or os.path.lexists(cur):
            if is_link_or_reparse(cur):
                raise MigrationError(f"Refusing to traverse symlink/junction path: {cur}", code=code)

    resolved_root = matched_root.resolve()
    resolved_target = expanded.resolve()
    if not resolved_target.is_relative_to(resolved_root):
        raise MigrationError(f"Resolved path escapes authorized root: {path}", code=code)
    return resolved_target


def ensure_private_dir(path: Path) -> None:
    """Create directory (and any missing parents) with explicit 0700 permissions regardless of umask."""
    missing: list[Path] = []
    cur = path
    while not cur.exists() and cur != cur.parent:
        missing.append(cur)
        cur = cur.parent
    for d in reversed(missing):
        d.mkdir(mode=0o700, exist_ok=True)
        if os.name != "nt":
            os.chmod(d, 0o700)
    if path.is_dir() and os.name != "nt":
        os.chmod(path, 0o700)


def private_file_mode(src_path: Path | None = None) -> int:
    """Return strict owner-only mode (0600 base, preserving owner exec bit as 0700; zero group/other bits)."""
    if src_path is None:
        return 0o600
    try:
        src_mode = stat.S_IMODE(src_path.stat().st_mode)
    except OSError:
        return 0o600
    return (src_mode & 0o700) | 0o600


def copy_file_private_readonly(src: Path, dst: Path, *, mode: int | None = None) -> tuple[int, str]:
    """Copy src -> dst via pure read-only open('rb') creating dst with strict private mode from byte 0."""
    target_mode = private_file_mode(src) if mode is None else ((mode & 0o700) | 0o600)
    ensure_private_dir(dst.parent)
    if dst.exists():
        dst.unlink()
    o_bin = getattr(os, "O_BINARY", 0)
    fd = os.open(str(dst), os.O_CREAT | os.O_EXCL | os.O_WRONLY | o_bin, target_mode)
    try:
        if os.name != "nt":
            os.fchmod(fd, target_mode)
        h = hashlib.sha256()
        total = 0
        with src.open("rb") as rfh:
            for block in iter(lambda: rfh.read(1024 * 1024), b""):
                h.update(block)
                view = memoryview(block)
                written = 0
                while written < len(view):
                    n = os.write(fd, view[written:])
                    if not n:
                        raise OSError(f"Short write copying {src} to {dst}")
                    written += n
                total += len(block)
        try:
            os.fsync(fd)
        except OSError:
            pass
    except Exception:
        os.close(fd)
        dst.unlink(missing_ok=True)
        raise
    os.close(fd)
    return total, h.hexdigest()


def write_bytes_atomic(path: Path, data: bytes, *, mode: int | None = None) -> None:
    if mode is not None:
        ensure_private_dir(path.parent)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    o_bin = getattr(os, "O_BINARY", 0)
    try:
        if mode is not None:
            tmp.unlink(missing_ok=True)
            fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY | o_bin, mode)
            try:
                if os.name != "nt":
                    os.fchmod(fd, mode)
                view = memoryview(data)
                written = 0
                while written < len(view):
                    n = os.write(fd, view[written:])
                    if not n:
                        raise OSError(f"Short write on {tmp}")
                    written += n
                try:
                    os.fsync(fd)
                except OSError:
                    pass
            finally:
                os.close(fd)
        else:
            with tmp.open("wb") as fh:
                fh.write(data)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
        os.replace(tmp, path)
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def append_jsonl_lines(path: Path, lines: Sequence[bytes]) -> None:
    """Append complete newline-terminated JSONL records with native unbuffered O_APPEND semantics."""
    if not lines:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    need_leading_nl = False
    if path.is_file():
        try:
            with path.open("rb") as rfh:
                rfh.seek(0, os.SEEK_END)
                if rfh.tell() > 0:
                    rfh.seek(-1, os.SEEK_END)
                    need_leading_nl = rfh.read(1) != b"\n"
        except OSError:
            pass
    with path.open("ab", buffering=0) as fh:
        for idx, raw_line in enumerate(lines):
            line = raw_line if raw_line.endswith(b"\n") else (raw_line + b"\n")
            if idx == 0 and need_leading_nl:
                line = b"\n" + line
            view = memoryview(line)
            written = 0
            while written < len(view):
                n = fh.write(view[written:])
                if not n:
                    raise OSError(f"Short write appending to {path}")
                written += n
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass


def write_json_atomic(path: Path, payload: Any, *, mode: int | None = None) -> None:
    write_bytes_atomic(path, (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), mode=mode)


@contextlib.contextmanager
def acquire_migration_lock(lock_path: Path, timeout_seconds: float = 30.0) -> Iterator[None]:
    """Cross-platform exclusive lock serializing live target mutations and rollbacks."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(lock_path) and is_link_or_reparse(lock_path):
        raise MigrationError(f"Migration lock path is a symlink: {lock_path}", code="unsafe_path")

    try:
        import fcntl
    except ImportError:
        fcntl = None

    if fcntl is not None:
        fh = lock_path.open("a+b")
        deadline = time.monotonic() + timeout_seconds
        try:
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise MigrationError(f"Timed out acquiring migration lock: {lock_path}", code="lock_timeout") from None
                    time.sleep(0.05)
            yield
        finally:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                fh.close()
        return

    # Windows fallback using exclusive lock file creation
    deadline = time.monotonic() + timeout_seconds
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise MigrationError(f"Timed out acquiring migration lock: {lock_path}", code="lock_timeout") from None
            time.sleep(0.05)
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)
        lock_path.unlink(missing_ok=True)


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


def sha256_stream(stream: BinaryIO, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    for block in iter(lambda: stream.read(chunk_size), b""):
        h.update(block)
    return h.hexdigest()


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    with path.open("rb") as stream:
        return sha256_stream(stream, chunk_size)


def is_migrated_copy_name(original: Path, candidate: Path) -> bool:
    prefix = f"{original.stem}.migrated-"
    if candidate.parent != original.parent or not candidate.name.startswith(prefix):
        return False
    if original.suffix:
        return candidate.suffix == original.suffix
    return "." not in candidate.name[len(prefix):] and len(candidate.name) > len(prefix)


def matching_migrated_copy(original: Path, digest: str) -> Path | None:
    """Find the copy retained by import when the original filename conflicted."""
    if not original.parent.is_dir():
        return None
    for sibling in sorted(original.parent.iterdir()):
        if (is_migrated_copy_name(original, sibling) and not is_link_or_reparse(sibling)
                and sibling.is_file() and sha256_file(sibling) == digest):
            return sibling
    return None


def ensure_safe_zip_member(name: str, info: zipfile.ZipInfo) -> PurePosixPath:
    if not name or name.startswith(("/", "\\")) or "\x00" in name or "\\" in name or WIN_DRIVE_RE.match(name):
        raise MigrationError(f"Unsafe archive member path: {name!r}", code="unsafe_bundle")
    trimmed = name.rstrip("/") if info.is_dir() else name
    if not trimmed:
        raise MigrationError(f"Unsafe archive directory member: {name!r}", code="unsafe_bundle")
    posix = PurePosixPath(trimmed)
    if any(part in {"", ".", ".."} for part in posix.parts):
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


def snapshot_sqlite(src: Path, dst: Path, *, readonly_source: bool = False) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    if readonly_source:
        sconn = open_sqlite_readonly(src)
    else:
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


def table_pk_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    rows = [r for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall() if r[5] > 0]
    rows.sort(key=lambda r: r[5])
    return [r[1] for r in rows]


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
