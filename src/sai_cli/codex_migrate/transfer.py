"""Multi-stream parallel chunked SSH upload with SHA-256 verification and resume."""

from __future__ import annotations

import hashlib
import json
import shlex
import subprocess
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .common import (
    DEFAULT_CHUNK_MB,
    DEFAULT_JOBS,
    MigrationError,
    is_link_or_reparse,
    sha256_file,
)

if TYPE_CHECKING:
    SshRunner = Callable[[list[str], bytes | None], tuple[int, bytes, bytes]]
else:
    SshRunner = Any


def default_ssh_runner(cmd: list[str], stdin_bytes: bytes | None = None) -> tuple[int, bytes, bytes]:
    proc = subprocess.run(cmd, input=stdin_bytes, capture_output=True, check=False)
    return proc.returncode, proc.stdout, proc.stderr


def ssh_base_cmd(target: str, ssh_opts: Sequence[str]) -> list[str]:
    cmd = [
        "ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
        "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4",
    ]
    for opt in ssh_opts:
        cmd.extend(["-o", opt])
    cmd.append(target)
    return cmd


def remote_python_cmd(target: str, ssh_opts: Sequence[str], script: str, args: Sequence[str]) -> list[str]:
    joined = " ".join(shlex.quote(a) for a in args)
    return [*ssh_base_cmd(target, ssh_opts), f"python3 -c {shlex.quote(script)} {joined}"]


_REMOTE_PROBE_PY = (
    "import hashlib,json,os,sys; from pathlib import Path\n"
    "d,name,tid,sz,sha=Path(os.path.expanduser(sys.argv[1])),sys.argv[2],sys.argv[3],int(sys.argv[4]),sys.argv[5]\n"
    "d.mkdir(parents=True,exist_ok=True)\n"
    "try: os.chmod(d,0o700)\n"
    "except OSError: pass\n"
    "fp=d/name\n"
    "if fp.is_file() and not fp.is_symlink() and fp.stat().st_size==sz:\n"
    " h=hashlib.sha256()\n"
    " with fp.open('rb') as f:\n"
    "  for b in iter(lambda:f.read(1048576),b''): h.update(b)\n"
    " if h.hexdigest()==sha:\n"
    "  print(json.dumps({'already_complete':True,'remote_path':str(fp),'existing_parts':{}})); raise SystemExit(0)\n"
    "cd=d/f'chunks-{tid}'; cd.mkdir(parents=True,exist_ok=True); ex={}\n"
    "for p in cd.glob('part-*'):\n"
    " if p.name.endswith(('.tmp','.sha256')) or not p.is_file() or p.is_symlink(): continue\n"
    " sf=cd/(p.name+'.sha256')\n"
    " ex[p.name]={'size':p.stat().st_size,'sha256':sf.read_text('utf-8').strip() if sf.is_file() else ''}\n"
    "print(json.dumps({'already_complete':False,'remote_path':str(fp),'chunks_dir':str(cd),'existing_parts':ex}))\n"
)

_REMOTE_RECV_PY = (
    "import hashlib,json,os,sys; from pathlib import Path\n"
    "cd,name,sz,sha=Path(os.path.expanduser(sys.argv[1])),sys.argv[2],int(sys.argv[3]),sys.argv[4]\n"
    "cd.mkdir(parents=True,exist_ok=True); tmp=cd/(name+'.tmp'); h=hashlib.sha256(); n=0\n"
    "with tmp.open('wb') as o:\n"
    " for b in iter(lambda:sys.stdin.buffer.read(1048576),b''): o.write(b); h.update(b); n+=len(b)\n"
    "got=h.hexdigest()\n"
    "if n!=sz or got!=sha:\n"
    " tmp.unlink(missing_ok=True); print(json.dumps({'ok':False,'written':n,'sha256':got})); raise SystemExit(2)\n"
    "(cd/(name+'.sha256')).write_text(got+'\\n','utf-8'); os.replace(tmp,cd/name)\n"
    "print(json.dumps({'ok':True,'written':n,'sha256':got}))\n"
)

_REMOTE_ASSEMBLE_PY = (
    "import hashlib,json,os,shutil,sys; from pathlib import Path\n"
    "d,name,tid,cnt,sz,sha,clean=Path(os.path.expanduser(sys.argv[1])),sys.argv[2],sys.argv[3],int(sys.argv[4]),int(sys.argv[5]),sys.argv[6],sys.argv[7]=='1'\n"
    "cd=d/f'chunks-{tid}'; fp=d/name; tmp=d/(name+'.assembling'); h=hashlib.sha256(); total=0\n"
    "with tmp.open('wb') as o:\n"
    " for i in range(cnt):\n"
    "  p=cd/f'part-{i:05d}'\n"
    "  if not p.is_file() or p.is_symlink(): raise SystemExit(f'Missing {p.name}')\n"
    "  with p.open('rb') as f:\n"
    "   for b in iter(lambda:f.read(1048576),b''): o.write(b); h.update(b); total+=len(b)\n"
    "got=h.hexdigest()\n"
    "if total!=sz or got!=sha:\n"
    " tmp.unlink(missing_ok=True); print(json.dumps({'ok':False,'size':total,'sha256':got})); raise SystemExit(2)\n"
    "try: os.chmod(tmp,0o600)\n"
    "except OSError: pass\n"
    "os.replace(tmp,fp)\n"
    "if clean and cd.is_dir(): shutil.rmtree(cd,ignore_errors=True)\n"
    "print(json.dumps({'ok':True,'remote_path':str(fp),'size':total,'sha256':got}))\n"
)


def upload_bundle(
    *,
    bundle_path: Path,
    target: str,
    remote_dir: str = "~/agent-move/incoming",
    jobs: int = DEFAULT_JOBS,
    chunk_bytes: int = DEFAULT_CHUNK_MB * 1024 * 1024,
    ssh_opts: Sequence[str] = (),
    expected_sha256: str | None = None,
    cleanup_chunks: bool = True,
    max_retries: int = 3,
    ssh_runner: SshRunner | None = None,
    progress_stream: Any = None,
) -> dict[str, Any]:
    """Upload bundle via parallel resumable SSH chunks with per-chunk and final SHA-256 checks."""
    bundle = bundle_path.expanduser()
    if not bundle.is_file() or is_link_or_reparse(bundle):
        raise MigrationError(f"Bundle file not found or invalid: {bundle}", code="bundle_not_found")
    if not 1 <= jobs <= 32:
        raise MigrationError("--jobs must be between 1 and 32", code="invalid_argument")
    if chunk_bytes < 1024:
        raise MigrationError("Chunk size must be at least 1024 bytes", code="invalid_argument")

    runner = ssh_runner or default_ssh_runner
    total_size = bundle.stat().st_size
    bundle_sha = expected_sha256 or sha256_file(bundle)
    transfer_id = bundle_sha[:12]

    rc, out, err = runner(remote_python_cmd(target, ssh_opts, _REMOTE_PROBE_PY, [remote_dir, bundle.name, transfer_id, str(total_size), bundle_sha]), None)
    if rc != 0:
        raise MigrationError(f"Remote probe on {target} failed: {err.decode('utf-8', errors='replace').strip()}", code="ssh_failed")
    probe = json.loads(out.decode("utf-8"))
    if probe.get("already_complete"):
        return {
            "ok": True, "action": "upload", "target": target, "remote_path": probe["remote_path"],
            "bundle_bytes": total_size, "bundle_sha256": bundle_sha, "chunks_total": 0,
            "chunks_reused": 0, "chunks_uploaded": 0, "resumed": True, "already_complete": True, "elapsed_seconds": 0.0,
        }

    chunks_dir = probe["chunks_dir"]
    existing_parts: dict[str, dict[str, Any]] = probe.get("existing_parts", {})
    chunks = [(0, 0, 0)] if total_size == 0 else [
        (i, off, min(chunk_bytes, total_size - off)) for i, off in enumerate(range(0, total_size, chunk_bytes))
    ]
    started = time.monotonic()

    def _send_one(item: tuple[int, int, int]) -> tuple[bool, int]:
        idx, offset, length = item
        part_name = f"part-{idx:05d}"
        with bundle.open("rb") as fh:
            fh.seek(offset)
            data = fh.read(length)
        part_sha = hashlib.sha256(data).hexdigest()
        prev = existing_parts.get(part_name)
        if prev and prev.get("size") == length and prev.get("sha256") == part_sha:
            return True, length
        last_err = ""
        for attempt in range(1, max_retries + 1):
            c_rc, c_out, c_err = runner(remote_python_cmd(target, ssh_opts, _REMOTE_RECV_PY, [chunks_dir, part_name, str(length), part_sha]), data)
            if c_rc == 0:
                try:
                    if json.loads(c_out.decode("utf-8")).get("ok"):
                        return False, length
                except Exception:
                    pass
            last_err = c_err.decode("utf-8", errors="replace").strip() or c_out.decode("utf-8", errors="replace").strip()
            if attempt < max_retries:
                time.sleep(min(2.0 * attempt, 5.0))
        raise MigrationError(f"Chunk {part_name} upload failed after {max_retries} attempts: {last_err}", code="chunk_upload_failed")

    reused = uploaded = done_bytes = 0
    with ThreadPoolExecutor(max_workers=min(jobs, len(chunks))) as pool:
        for fut in as_completed([pool.submit(_send_one, item) for item in chunks]):
            was_reused, size = fut.result()
            done_bytes += size
            reused += int(was_reused)
            uploaded += int(not was_reused)
            if progress_stream is not None:
                pct = (done_bytes / total_size * 100.0) if total_size else 100.0
                mb_s = (done_bytes / 1048576.0) / max(time.monotonic() - started, 0.001)
                progress_stream.write(f"\rUploading: {reused + uploaded}/{len(chunks)} chunks ({pct:5.1f}%, {mb_s:.1f} MB/s)")
                progress_stream.flush()
    if progress_stream is not None:
        progress_stream.write("\n")
        progress_stream.flush()

    a_rc, a_out, a_err = runner(
        remote_python_cmd(target, ssh_opts, _REMOTE_ASSEMBLE_PY, [remote_dir, bundle.name, transfer_id, str(len(chunks)), str(total_size), bundle_sha, "1" if cleanup_chunks else "0"]),
        None,
    )
    if a_rc != 0:
        raise MigrationError(
            f"Remote reassembly failed: {a_err.decode('utf-8', errors='replace').strip() or a_out.decode('utf-8', errors='replace').strip()}",
            code="reassemble_failed",
        )
    assembled = json.loads(a_out.decode("utf-8"))
    if not assembled.get("ok"):
        raise MigrationError("Remote reassembled SHA-256 verification failed", code="reassemble_checksum_mismatch")

    return {
        "ok": True, "action": "upload", "target": target, "remote_path": assembled["remote_path"],
        "bundle_bytes": total_size, "bundle_sha256": bundle_sha, "chunks_total": len(chunks),
        "chunks_reused": reused, "chunks_uploaded": uploaded, "resumed": reused > 0,
        "already_complete": False, "elapsed_seconds": round(time.monotonic() - started, 3),
    }
