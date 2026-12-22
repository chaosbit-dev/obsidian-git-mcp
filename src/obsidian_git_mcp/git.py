"""Git subprocess calls against the working clone.

Tokens reach git only through an in-memory credential helper: the helper is a shell function
passed with `-c credential.helper=...` that prints the token from an environment variable of
that one git process. Nothing is written to a file, the remote URL never carries a token, and
git's own error text is scrubbed of the token before it goes anywhere (VAULT-ID-006).
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

TOKEN_ENV = "OBSIDIAN_GIT_MCP_TOKEN"
CALLER_TRAILER = "Vault-Caller"

# Settings every git call runs with. The helper list is reset first so no system or user helper
# (osxkeychain, store) ever sees, or saves, a token.
_BASE_CONFIG = (
    "core.precomposeunicode=false",
    "core.quotepath=false",
    "credential.helper=",
    'credential.helper=!f() { test "$1" = get || exit 0; '
    f'printf "username=x-access-token\\npassword=%s\\n" "${TOKEN_ENV}"; }}; f',
    "advice.detachedHead=false",
    "gc.auto=0",
)


class GitError(Exception):
    """A git command failed. `output` is git's stderr with any token removed."""

    def __init__(self, args: Sequence[str], returncode: int, output: str) -> None:
        self.git_args = tuple(args)
        self.returncode = returncode
        self.output = output
        super().__init__(f"git {args[0] if args else ''} failed ({returncode})")


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    kind: str  # blob, tree, commit
    oid: str
    path: str  # repository-relative

    @property
    def is_symlink(self) -> bool:
        return self.mode == "120000"

    @property
    def is_file(self) -> bool:
        return self.kind == "blob" and self.mode in ("100644", "100755")


@dataclass(frozen=True)
class PathChange:
    path: str  # repository-relative
    added: int | None  # None for a binary file
    deleted: int | None
    renamed_from: str | None = None


@dataclass(frozen=True)
class LogEntry:
    commit: str
    time: int  # committer time, seconds since the epoch
    author_email: str
    trailer_caller: str | None
    subject: str
    changes: tuple[PathChange, ...]


@dataclass(frozen=True)
class CommitInfo:
    commit: str
    parents: tuple[str, ...]
    subject: str
    trailer_caller: str | None


@dataclass(frozen=True)
class RawChange:
    """One path a commit changed against its parent; an absent side's oid is None."""

    path: str  # repository-relative
    old_mode: str
    new_mode: str
    old_oid: str | None
    new_oid: str | None


_HEX = re.compile(r"[0-9a-f]{4,40}")
_ZEROS = re.compile(r"0+")
_STAT = re.compile(r"(\d+|-)\t(\d+|-)\t")
_HASH = re.compile(r"[0-9a-f]{40,64}")


def _malformed(why: str) -> GitError:
    return GitError(["log"], 0, f"unparseable git log output: {why}")


def parse_log(out: bytes) -> list[LogEntry]:
    """Parse `log_entries`' output: NUL-separated tokens in a fixed grammar.

    git writes no NUL inside a subject, trailer or path, so the tokens cannot be forged by
    their text: a header is exactly five tokens, and the stat tokens after it are read by
    position (a rename's two paths follow its empty-path stat token).
    """
    tokens = [t.decode("utf-8", "surrogateescape") for t in out.split(b"\0")]
    entries: list[LogEntry] = []
    i = 0
    while i < len(tokens):
        if not tokens[i].strip("\n"):
            i += 1
            continue
        if i + 5 > len(tokens):
            raise _malformed("a header is cut short")
        commit, stamp, email, subject, trailer = tokens[i : i + 5]
        commit = commit.lstrip("\n")
        if not _HASH.fullmatch(commit) or not stamp.isdigit():
            raise _malformed("a header does not start with a commit id and time")
        i += 5
        changes: list[PathChange] = []
        while i < len(tokens):
            token = tokens[i].lstrip("\n")
            found = _STAT.match(token)
            if found is None:
                break
            i += 1
            name = token[found.end() :]
            renamed_from = None
            if not name:  # a rename: old and new path follow
                if i + 2 > len(tokens):
                    raise _malformed("a rename is cut short")
                renamed_from, name = tokens[i], tokens[i + 1]
                i += 2
            added, deleted = found.group(1), found.group(2)
            changes.append(
                PathChange(
                    name,
                    int(added) if added.isdigit() else None,
                    int(deleted) if deleted.isdigit() else None,
                    renamed_from,
                )
            )
        callers = [line.strip() for line in trailer.splitlines() if line.strip()]
        entries.append(
            LogEntry(
                commit,
                int(stamp),
                email,
                callers[0] if callers else None,
                subject,
                tuple(changes),
            )
        )
    return entries


# @spec VAULT-ID-006
def _env(token: str | None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GIT_") or k in ("GIT_EXEC_PATH", "GIT_SSH_COMMAND")
    }
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
            "LC_ALL": "C",
        }
    )
    env.pop(TOKEN_ENV, None)
    if token is not None:
        env[TOKEN_ENV] = token
    return env


def run(
    cwd: str,
    args: Sequence[str],
    *,
    token: str | None = None,
    stdin: bytes | None = None,
    extra_env: dict[str, str] | None = None,
) -> bytes:
    """Run git in `cwd` and return stdout. Raises GitError with scrubbed stderr."""
    command = ["git"]
    for item in _BASE_CONFIG:
        command += ["-c", item]
    command += list(args)
    env = _env(token)
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(command, cwd=cwd, input=stdin, capture_output=True, env=env, check=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace")
        if token:
            err = err.replace(token, "***")
        raise GitError(list(args), proc.returncode, err)
    return proc.stdout


def _parse_diff_tree(tokens: list[str]) -> list[RawChange]:
    """Parse `diff-tree -r -z --no-renames` output, split at NUL, failing closed.

    The output is pairs of a `:<modes> <oids> <status>` line and a path, each ended by NUL,
    so only the final token may be empty. Anything else (an empty or unpaired token, a line
    that isn't five fields) means a truncated or unexpected stream, and a revert planned
    from it could miss a path, so it raises rather than returning what parsed.
    """
    if tokens and tokens[-1] == "":
        tokens = tokens[:-1]
    if len(tokens) % 2:
        raise _malformed("a diff-tree line has no path")
    changes: list[RawChange] = []
    for i in range(0, len(tokens), 2):
        meta = tokens[i].lstrip(":").split(" ")
        if len(meta) != 5 or not tokens[i].startswith(":"):
            raise _malformed("a diff-tree line is not five fields")
        if not tokens[i + 1]:
            raise _malformed("a diff-tree path is empty")
        old_oid, new_oid = (None if _ZEROS.fullmatch(o) else o for o in meta[2:4])
        changes.append(RawChange(tokens[i + 1], meta[0], meta[1], old_oid, new_oid))
    return changes


class Repo:
    """The working clone at `path`."""

    def __init__(self, path: str) -> None:
        self.path = path

    def git(
        self,
        *args: str,
        token: str | None = None,
        stdin: bytes | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> bytes:
        return run(self.path, args, token=token, stdin=stdin, extra_env=extra_env)

    def text(self, *args: str) -> str:
        return self.git(*args).decode("utf-8", "surrogateescape").strip()

    # reading ---------------------------------------------------------------------------------
    def head(self) -> str:
        return self.text("rev-parse", "--verify", "HEAD^{commit}")

    def tree(self, rev: str = "HEAD") -> list[TreeEntry]:
        out = self.git("ls-tree", "-r", "-z", "--full-tree", rev)
        entries: list[TreeEntry] = []
        for raw in out.split(b"\0"):
            if not raw:
                continue
            meta, _, path = raw.partition(b"\t")
            mode, kind, oid = meta.decode().split(" ")
            entries.append(TreeEntry(mode, kind, oid, path.decode("utf-8", "surrogateescape")))
        return entries

    def blobs(self, oids: Iterable[str]) -> dict[str, bytes]:
        wanted = list(dict.fromkeys(oids))
        if not wanted:
            return {}
        out = self.git("cat-file", "--batch", stdin=("\n".join(wanted) + "\n").encode())
        found: dict[str, bytes] = {}
        pos = 0
        for oid in wanted:
            nl = out.index(b"\n", pos)
            header = out[pos:nl].decode().split(" ")
            if len(header) < 3 or header[1] == "missing":
                raise GitError(["cat-file"], 1, f"object {oid} missing")
            size = int(header[2])
            start = nl + 1
            found[oid] = out[start : start + size]
            pos = start + size + 1
        return found

    def last_change_times(self) -> dict[str, int]:
        """Committer time of the newest commit that touched each path (first seen wins)."""
        out = self.git("log", "--format=%x01%ct", "--name-only", "-z", "--no-renames", "HEAD")
        times: dict[str, int] = {}
        for chunk in out.split(b"\x01"):
            if not chunk:
                continue
            stamp, _, rest = chunk.partition(b"\0")
            when = int(stamp.decode().strip())
            for raw in rest.split(b"\0"):
                path = raw.strip(b"\n").decode("utf-8", "surrogateescape")
                if path and path not in times:
                    times[path] = when
        return times

    def log_entries(self, path: str | None = None, rev: str = "HEAD") -> list[LogEntry]:
        """Every commit reachable from `rev`, newest first, with its changed paths and stat.

        With `path`, only the commits that touched it, following it across renames. A merge
        shows its changes against its first parent. Raises GitError if git's output does not
        parse, rather than returning a shorter history.
        """
        trailers = f"%(trailers:key={CALLER_TRAILER},valueonly)"
        fmt = f"--format=%H%x00%ct%x00%ae%x00%s%x00{trailers}"
        args = ["log", fmt, "--numstat", "-z", "--diff-merges=first-parent"]
        args += ["--follow", rev, "--", path] if path else ["--no-renames", rev]
        return parse_log(self.git(*args))

    @staticmethod
    def _hex(rev: str) -> str:
        """`rev` if it is 4-40 hex characters, so no option-looking text reaches git."""
        if not _HEX.fullmatch(rev):
            raise GitError(["rev-parse"], 1, "not a commit id")
        return rev

    def commit_candidates(self, prefix: str) -> list[str]:
        """The full ids of the commit objects `prefix` (4-40 hex characters) could mean."""
        out = self.text("rev-parse", f"--disambiguate={self._hex(prefix)}")
        ids = [line for line in out.splitlines() if line]
        if not ids:
            return []
        stdin = ("\n".join(ids) + "\n").encode()
        kinds = self.git("cat-file", "--batch-check=%(objecttype) %(objectname)", stdin=stdin)
        return [
            line.split(" ")[1]
            for line in kinds.decode().splitlines()
            if line.startswith("commit ")
        ]

    def is_ancestor(self, rev: str, head: str) -> bool:
        """True when commit `rev` is `head` or reachable from it."""
        try:
            self.git("merge-base", "--is-ancestor", self._hex(rev), self._hex(head))
        except GitError as exc:
            if exc.returncode == 1:
                return False
            raise
        return True

    def commit_info(self, rev: str) -> CommitInfo:
        """Full id, parents, subject and caller trailer of the commit `rev` (4-40 hex)."""
        trailers = f"%(trailers:key={CALLER_TRAILER},valueonly)"
        out = self.git("log", "-1", f"--format=%H%x00%P%x00%s%x00{trailers}", self._hex(rev), "--")
        tokens = out.decode("utf-8", "surrogateescape").split("\0")
        if len(tokens) != 4 or not _HASH.fullmatch(tokens[0]):
            raise _malformed("a commit header is not four tokens")
        callers = [line.strip() for line in tokens[3].splitlines() if line.strip()]
        return CommitInfo(
            tokens[0], tuple(tokens[1].split()), tokens[2], callers[0] if callers else None
        )

    def changed_paths(self, rev: str) -> list[RawChange]:
        """The paths `rev` changed against its single parent, a move as a delete and a create."""
        rev = self._hex(rev)
        out = self.git("diff-tree", "-r", "-z", "--no-renames", f"{rev}^", rev)
        tokens = out.decode("utf-8", "surrogateescape").split("\0")
        return _parse_diff_tree(tokens)

    def paths_touched_since(
        self, rev: str, paths: Sequence[str], head: str
    ) -> list[tuple[str, list[str]]]:
        """Commits in `rev..head`, newest first, each with those of `paths` it changed."""
        span = f"{self._hex(rev)}..{self._hex(head)}"
        out = self.git(
            "--literal-pathspecs",
            "log",
            "--format=%x01%H",
            "--name-only",
            "-z",
            "--no-renames",
            span,
            "--",
            *paths,
        )
        found: list[tuple[str, list[str]]] = []
        for chunk in out.decode("utf-8", "surrogateescape").split("\x01"):
            if not chunk:
                continue
            commit, _, rest = chunk.partition("\0")
            names = [n.strip("\n") for n in rest.split("\0")]
            found.append((commit.strip(), [n for n in names if n]))
        return found

    def newest_first(self, rev: str, head: str, commits: Iterable[str]) -> list[str]:
        """`commits`, which lie in `rev..head`, in the order `git log` lists that range."""
        wanted = set(commits)
        out = self.text("rev-list", f"{self._hex(rev)}..{self._hex(head)}")
        return [c for c in out.splitlines() if c in wanted]

    def path_blobs(self, rev: str, paths: Sequence[str]) -> dict[str, str | None]:
        """Each of `paths`' blob id at commit `rev` (4-40 hex), None where it is absent."""
        rev = self._hex(rev)
        found: dict[str, str | None] = dict.fromkeys(paths)
        if not paths:
            return found
        out = self.git("--literal-pathspecs", "ls-tree", "-z", "--full-tree", rev, "--", *paths)
        for raw in out.split(b"\0"):
            if not raw:
                continue
            meta, _, path = raw.partition(b"\t")
            _, kind, oid = meta.decode().split(" ")
            name = path.decode("utf-8", "surrogateescape")
            if kind == "blob" and name in found:
                found[name] = oid
        return found

    def merges_touching(
        self, rev: str, head: str, paths: Sequence[str]
    ) -> list[tuple[str, list[str]]]:
        """Merges in `rev..head`, newest first, whose diff against their first parent lists any
        of `paths`, each with those paths. A merge that left every path as its first parent
        had it lists none and is left out."""
        span = f"{self._hex(rev)}..{self._hex(head)}"
        out = self.git(
            "--literal-pathspecs",
            "log",
            "--merges",
            "--full-history",
            "--diff-merges=first-parent",
            "--format=%x01%H",
            "--name-only",
            "-z",
            "--no-renames",
            span,
            "--",
            *paths,
        )
        found: list[tuple[str, list[str]]] = []
        for chunk in out.decode("utf-8", "surrogateescape").split("\x01"):
            if not chunk:
                continue
            commit, _, rest = chunk.partition("\0")
            names = [n for n in (n.strip("\n") for n in rest.split("\0")) if n]
            if names:
                found.append((commit.strip(), names))
        return found

    # writing ---------------------------------------------------------------------------------
    def hash_blob(self, data: bytes) -> str:
        return self.git("hash-object", "-w", "--stdin", stdin=data).decode().strip()

    def blob_id(self, data: bytes) -> str:
        """The id `data` would have as a blob, without storing it."""
        return self.git("hash-object", "--stdin", stdin=data).decode().strip()

    def write_tree(self, base: str, changes: dict[str, tuple[str, str] | None]) -> str:
        """A tree: `base`'s tree with each path set to (mode, oid), or removed for None."""
        index = os.path.join(self.path, ".git", "obsidian-git-mcp.index")
        env = {"GIT_INDEX_FILE": index}
        try:
            self.git("read-tree", base, extra_env=env)
            lines = b""
            for path, entry in changes.items():
                raw = path.encode("utf-8", "surrogateescape")
                if entry is None:
                    lines += b"0 " + b"0" * 40 + b"\t" + raw + b"\0"
                else:
                    mode, oid = entry
                    lines += f"{mode} {oid}".encode() + b"\t" + raw + b"\0"
            if lines:
                self.git("update-index", "-z", "--index-info", stdin=lines, extra_env=env)
            return self.git("write-tree", extra_env=env).decode().strip()
        finally:
            if os.path.exists(index):
                os.unlink(index)

    def commit_tree(
        self,
        tree: str,
        parent: str,
        message: str,
        *,
        author: tuple[str, str],
        committer: tuple[str, str],
    ) -> str:
        env = {
            "GIT_AUTHOR_NAME": author[0],
            "GIT_AUTHOR_EMAIL": author[1],
            "GIT_COMMITTER_NAME": committer[0],
            "GIT_COMMITTER_EMAIL": committer[1],
        }
        out = self.git(
            "commit-tree", tree, "-p", parent, "-F", "-", stdin=message.encode(), extra_env=env
        )
        return out.decode().strip()
