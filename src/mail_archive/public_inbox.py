"""Incremental ingestion of public-inbox v1 Git repositories."""

from __future__ import annotations

import hashlib
import logging
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .parser import parse_message

LOG = logging.getLogger("mail_archive")


class GitError(RuntimeError):
    pass


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", f"--git-dir={repo}", *args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    if proc.returncode:
        raise GitError(proc.stderr.decode("utf-8", "replace").strip())
    return proc.stdout.decode("ascii", "strict").strip()


def _commits(repo: Path, revision: str) -> Iterator[str]:
    proc = subprocess.Popen(
        ["git", f"--git-dir={repo}", "rev-list", "--reverse", "--topo-order", revision],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        yield line.decode("ascii").strip()
    stderr = proc.communicate()[1]
    if proc.returncode:
        raise GitError(stderr.decode("utf-8", "replace").strip())


class BlobReader:
    """Read many blobs through one cat-file process instead of spawning per mail."""

    def __init__(self, repo: Path):
        self.proc = subprocess.Popen(
            ["git", f"--git-dir={repo}", "cat-file", "--batch"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    def read(self, object_name: str) -> bytes:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(object_name.encode("ascii") + b"\n")
        self.proc.stdin.flush()
        header = self.proc.stdout.readline().rstrip(b"\n")
        if header.endswith(b" missing"):
            raise GitError(f"missing Git object {object_name}")
        try:
            _oid, object_type, size = header.split()
            length = int(size)
        except ValueError as exc:
            raise GitError(f"invalid cat-file response: {header!r}") from exc
        if object_type != b"blob":
            raise GitError(f"{object_name} is {object_type.decode()}, not a blob")
        data = self.proc.stdout.read(length)
        if len(data) != length or self.proc.stdout.read(1) != b"\n":
            raise GitError(f"short read for {object_name}")
        return data

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        self.proc.wait()
        if self.proc.returncode:
            stderr = self.proc.stderr.read().decode("utf-8", "replace") if self.proc.stderr else ""
            raise GitError(stderr.strip() or "git cat-file failed")

    def __enter__(self) -> "BlobReader":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


def ensure_schema(conn) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS public_inbox_cursors (
            source_id bigint PRIMARY KEY REFERENCES import_sources(id) ON DELETE CASCADE,
            repository_path text NOT NULL, ref text NOT NULL, last_commit char(40),
            commits_seen bigint NOT NULL DEFAULT 0,
            messages_inserted bigint NOT NULL DEFAULT 0,
            errors bigint NOT NULL DEFAULT 0,
            updated_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (repository_path, ref)
        )
    """)
    conn.commit()


def _source(conn, repo: Path, ref: str) -> tuple[int, str | None, int, int, int]:
    canonical = str(repo.resolve())
    key = hashlib.sha256(f"public-inbox\0{canonical}\0{ref}".encode()).hexdigest()
    row = conn.execute("select id from import_sources where source_key=%s", (key,)).fetchone()
    if row:
        source_id = row[0]
    else:
        stat = repo.stat()
        source_id = conn.execute(
            """insert into import_sources(source_key,path,size_bytes,modified_at)
               values(%s,%s,%s,%s) returning id""",
            (key, canonical, stat.st_size, datetime.fromtimestamp(stat.st_mtime, timezone.utc)),
        ).fetchone()[0]
    conn.execute(
        """insert into public_inbox_cursors(source_id,repository_path,ref)
           values(%s,%s,%s) on conflict(repository_path,ref) do nothing""",
        (source_id, canonical, ref),
    )
    cursor = conn.execute(
        """select last_commit,commits_seen,messages_inserted,errors
           from public_inbox_cursors where source_id=%s""", (source_id,)
    ).fetchone()
    conn.commit()
    return source_id, cursor[0], cursor[1], cursor[2], cursor[3]


def ingest(conn, repo: Path, ref: str, batch_size: int, save_message) -> None:
    if batch_size < 1:
        raise ValueError("batch size must be positive")
    repo = repo.resolve()
    if not repo.is_dir():
        raise FileNotFoundError(repo)
    ensure_schema(conn)
    head = _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    source_id, previous, seen, inserted, errors = _source(conn, repo, ref)
    if previous == head:
        LOG.info("unchanged; skipping public-inbox %s (%s)", repo, ref)
        return
    if previous:
        try:
            _git(repo, "merge-base", "--is-ancestor", previous, head)
        except GitError as exc:
            raise GitError(
                f"public-inbox history was rewritten for {repo} {ref}; "
                "remove its cursor only after reviewing provenance"
            ) from exc
    revision = f"{previous}..{head}" if previous else head
    pending = 0
    with BlobReader(repo) as blobs:
        for commit in _commits(repo, revision):
            sequence = seen
            try:
                raw = blobs.read(f"{commit}:m")
                with conn.transaction():
                    inserted += bool(save_message(conn, source_id, sequence, parse_message(raw)))
            except Exception as exc:
                errors += 1
                conn.execute(
                    """insert into import_errors(source_id,source_sequence,error_type,error_message)
                       values(%s,%s,%s,%s)""",
                    (source_id, sequence, type(exc).__name__, str(exc)[:4000]),
                )
                LOG.warning("%s commit %s: %s", repo, commit, exc)
            seen += 1
            pending += 1
            conn.execute(
                """update public_inbox_cursors set last_commit=%s,commits_seen=%s,
                   messages_inserted=%s,errors=%s,updated_at=now() where source_id=%s""",
                (commit, seen, inserted, errors, source_id),
            )
            if pending >= batch_size:
                conn.execute(
                    """update import_sources set messages_seen=%s,messages_inserted=%s,
                       errors=%s,completed_at=null where id=%s""",
                    (seen, inserted, errors, source_id),
                )
                conn.commit()
                pending = 0
    conn.execute(
        """update import_sources set messages_seen=%s,messages_inserted=%s,errors=%s,
           completed_at=now() where id=%s""", (seen, inserted, errors, source_id)
    )
    conn.commit()
    LOG.info("%s: %d commits seen, %d new messages, %d errors", repo, seen, inserted, errors)
