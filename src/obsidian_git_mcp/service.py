"""The vault: one git clone, serialised tool calls, and the write rules."""

from __future__ import annotations

import datetime
import difflib
import json
import logging
import os
import posixpath
import re
import shutil
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from obsidian_git_mcp import frontmatter, links, refusal_lists, sections
from obsidian_git_mcp.errors import StartupError, VaultError
from obsidian_git_mcp.git import (
    CALLER_TRAILER,
    GitError,
    LogEntry,
    RawChange,
    Repo,
    TreeEntry,
    run,
)
from obsidian_git_mcp.names import (
    Index,
    check_linkable,
    confine,
    is_hidden,
    is_note_path,
    key,
    looks_like_path,
    name_of,
    resolve_or_fail,
    under,
)

if TYPE_CHECKING:
    from obsidian_git_mcp.config import Identity, Settings
    from obsidian_git_mcp.ports import RefusalReader, TokenSource

AUDIT_LOGGER = "obsidian_git_mcp.audit"

Fields = Mapping[str, Any]
Result = dict[str, Any]
_Outcome = tuple[Result, list[str], int, str | None]

log = logging.getLogger(__name__)
audit_log = logging.getLogger(AUDIT_LOGGER)

# Every commit carries the caller as author and the server (the GitHub App) as committer.
COMMITTER = ("obsidian-git-mcp", "obsidian-git-mcp@users.noreply.github.com")
SEARCH_CAP = 100
LIST_CAP = 500
HISTORY_DEFAULT = 50
HISTORY_CAP = 200
DRY_FILE_CAP = 8_000
DRY_TOTAL_CAP = 32_000
_VERB_SUBJECT = re.compile(r"vault: (\S+) ")
_PUSH_REJECTED = ("[rejected]", "non-fast-forward", "fetch first", "stale info")
_VERBS = {
    "create_note": "create",
    "append_to_note": "append",
    "edit_note": "edit",
    "replace_in_note": "replace",
    "move_note": "move",
    "delete_note": "delete",
    "archive_note": "archive",
    "revert_change": "revert",
}
_REVERT_ID = re.compile(r"[0-9a-f]{4,40}")
# A revert restores note text only, so it refuses a commit that touched a symbolic link or a
# submodule, or changed a file's mode. Both note modes (`TreeEntry.is_file`) are revertable.
_UNREVERTABLE_MODES = frozenset({"120000", "160000"})


def _text(data: bytes) -> str:
    return data.decode("utf-8", "surrogateescape")


def _bytes(text: str) -> bytes:
    return text.encode("utf-8", "surrogateescape")


def _clean(text: str) -> str:
    """Text safe to put in a response, whatever bytes the note held."""
    return _bytes(text).decode("utf-8", "replace")


class Snapshot:
    """The vault as the clone holds it at one commit."""

    def __init__(self, repo: Repo, settings: Settings) -> None:
        self.repo = repo
        self.commit = repo.head()
        sub = settings.subdirectory.strip("/")
        self.prefix = sub + "/" if sub else ""
        self.trash = settings.trash_folder.strip("/")
        self.entries: dict[str, TreeEntry] = {}
        for entry in repo.tree(self.commit):
            if entry.path.startswith(self.prefix):
                self.entries[entry.path[len(self.prefix) :]] = entry
        self.by_key = {key(p): p for p in self.entries}
        self.notes = sorted(
            p
            for p, e in self.entries.items()
            if e.is_file and is_note_path(p) and not is_hidden(p)
        )
        self.resolvable = [p for p in self.notes if not under(p, self.trash)]
        self.index = Index(self.resolvable)
        self.dirs: dict[str, str] = {}
        for p in self.entries:
            parts = p.split("/")[:-1]
            for i in range(1, len(parts) + 1):
                d = "/".join(parts[:i])
                self.dirs.setdefault(key(d), d)
        self._texts: dict[str, str] = {}

    def repo_path(self, path: str) -> str:
        return self.prefix + path

    def oid(self, path: str) -> str:
        return self.entries[path].oid

    def load(self, paths: list[str]) -> None:
        missing = [p for p in paths if p not in self._texts]
        blobs = self.repo.blobs(self.entries[p].oid for p in missing)
        for p in missing:
            self._texts[p] = _text(blobs[self.entries[p].oid])

    def text(self, path: str) -> str:
        if path not in self._texts:
            self.load([path])
        return self._texts[path]

    def symlink_on(self, path: str) -> str | None:
        """The symlink entry `path` is, or passes through, if any."""
        parts = path.split("/")
        for i in range(1, len(parts) + 1):
            found = self.by_key.get(key("/".join(parts[:i])))
            if found is not None and self.entries[found].is_symlink:
                return found
        return None


@dataclass
class Plan:
    """What a changing call would do to the vault, before it is committed."""

    tool: str
    target: str
    files: dict[str, str | None] = field(default_factory=dict)  # vault path -> text; None deletes
    source: str | None = None  # the note moved away from, for move/delete/archive
    also_changed: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)
    reverted: str | None = None  # the commit a revert undoes; such a plan has no target note
    modes: dict[str, str] = field(default_factory=dict)  # vault path -> mode for a new path


class VaultService:
    """Every tool is a method taking the caller's identity first.

    Every result dict carries `commit`: the commit it was answered from (read) or
    made (write; absent when a write changed nothing, with `changed: False` and
    `answered_from` naming the commit the call was answered from).
    Failures raise VaultError.
    """

    def __init__(
        self,
        settings: Settings,
        tokens: TokenSource,
        refusals: RefusalReader,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.tokens = tokens
        self.refusals = refusals
        self.clock = clock
        self.repo = Repo(settings.workdir)
        self._lock = threading.Lock()
        self._last_fetch: float | None = None
        self._failing_since: float | None = None

    # lifecycle ---------------------------------------------------------------
    # @spec VAULT-CLONE-001, VAULT-CLONE-002
    def start(self) -> None:
        """Wipe the workdir and clone (VAULT-CLONE-001/002)."""
        with self._lock:
            try:
                self._clone()
            except (GitError, OSError):
                raise StartupError("the initial clone of the vault failed") from None

    # @spec VAULT-CLONE-009
    def healthy(self) -> bool:
        """False once fetching has failed for longer than the unhealthy period."""
        since = self._failing_since
        if since is None:
            return True
        return self.clock() - since <= self.settings.unhealthy_after_seconds

    def _wipe(self) -> None:
        workdir = self.settings.workdir
        os.makedirs(workdir, exist_ok=True)
        for name in os.listdir(workdir):
            path = os.path.join(workdir, name)
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path)
            else:
                os.unlink(path)

    def _clone(self) -> None:
        """Delete the clone and make a full clone of the branch (raises GitError)."""
        self._wipe()
        token = self.tokens.vault_token("read")
        run(
            self.settings.workdir,
            [
                "clone",
                "--quiet",
                "--no-tags",
                "--single-branch",
                "--branch",
                self.settings.branch,
                "--config",
                "core.precomposeunicode=false",
                "--",
                self.settings.remote_url,
                ".",
            ],
            token=token,
        )

    # the clone ---------------------------------------------------------------
    def _fetch_failed(self) -> VaultError:
        if self._failing_since is None:
            self._failing_since = self.clock()
        return VaultError(
            "fetch_failed",
            {"branch": self.settings.branch, "reason": "the vault's remote could not be fetched"},
        )

    def _fetched(self) -> None:
        self._last_fetch = self.clock()
        self._failing_since = None

    def _corrupt(self) -> bool:
        if not os.path.isdir(os.path.join(self.settings.workdir, ".git")):
            return True
        try:
            self.repo.git("rev-parse", "--verify", "HEAD^{tree}")
            self.repo.git("ls-files", "-z")
            self.repo.git("fsck", "--connectivity-only", "--no-dangling", "--no-progress")
        except GitError:
            return True
        return False

    def _reclone(self) -> None:
        log.warning("the clone is corrupt; cloning again")
        try:
            self._clone()
        except (GitError, OSError):
            raise self._fetch_failed() from None

    def _reset_to_remote(self) -> None:
        self.repo.git("reset", "--hard", "--quiet", f"refs/remotes/origin/{self.settings.branch}")
        self.repo.git("clean", "-ffdxq")

    # @spec VAULT-CLONE-004, VAULT-CLONE-005, VAULT-CLONE-006, VAULT-CLONE-007, VAULT-ID-004
    def _sync(self, *, write: bool) -> None:
        """Fetch the remote branch and reset the clone hard to it, unless a read is fresh."""
        if (
            not write
            and self._last_fetch is not None
            and self.clock() - self._last_fetch < self.settings.freshness_seconds
        ):
            return
        branch = self.settings.branch
        try:
            token = self.tokens.vault_token("read")
            self.repo.git(
                "fetch",
                "--quiet",
                "--no-tags",
                "--prune",
                "origin",
                f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
                token=token,
            )
        except GitError:
            if not self._corrupt():
                raise self._fetch_failed() from None
            self._reclone()
        try:
            self._reset_to_remote()
            self.repo.head()
        except GitError:
            self._reclone()
        self._fetched()

    def _snapshot(self) -> Snapshot:
        try:
            snap = Snapshot(self.repo, self.settings)
            snap.load(snap.notes)
        except GitError:
            self._reclone()
            self._fetched()
            snap = Snapshot(self.repo, self.settings)
            snap.load(snap.notes)
        return snap

    def _reset_quietly(self) -> None:
        try:
            self._reset_to_remote()
        except GitError:
            log.warning("could not reset the clone after a failed call")

    # audit -------------------------------------------------------------------
    # @spec VAULT-AUDIT-001, VAULT-AUDIT-002
    def _audit(
        self,
        caller: Identity,
        tool: str,
        paths: list[str],
        count: int,
        commit: str | None,
        outcome: str,
        *,
        dry_run: bool = False,
    ) -> None:
        """One line per tool call. Never a body, a field value, a query or a guard pattern."""
        entry = {
            "time": datetime.datetime.now(datetime.UTC).isoformat(),
            "email": caller.email,
            "tool": tool,
            "paths": [_clean(p) for p in paths],
            "count": count,
            "commit": commit,
            "outcome": outcome,
        }
        if dry_run:
            entry["dry_run"] = True
        audit_log.info(json.dumps(entry, ensure_ascii=False))

    def _call(
        self,
        caller: Identity,
        tool: str,
        body: Callable[[], _Outcome],
        *,
        dry_run: bool = False,
    ) -> Result:
        """Run a tool body and write its audit line, success or failure.

        A failed call logs no paths: it read or changed none, and a refused path may itself
        hold guarded text (VAULT-REFUSE-007).
        """
        try:
            result, paths, count, commit = body()
        except VaultError as exc:
            self._audit(caller, tool, [], 0, None, exc.code, dry_run=dry_run)
            raise
        except Exception:
            self._audit(caller, tool, [], 0, None, "error", dry_run=dry_run)
            raise
        self._audit(caller, tool, paths, count, commit, "ok", dry_run=dry_run)
        return result

    # read tools --------------------------------------------------------------
    def _read(self) -> Snapshot:
        self._sync(write=False)
        return self._snapshot()

    # @spec VAULT-SEARCH-001, VAULT-SEARCH-002, VAULT-SEARCH-003, VAULT-SEARCH-004
    # @spec VAULT-SEARCH-005, VAULT-SEARCH-006, VAULT-SEARCH-008, VAULT-CLONE-008
    # @spec VAULT-SEARCH-009, VAULT-SEARCH-010, VAULT-SEARCH-011, VAULT-SEARCH-012
    def search_notes(
        self,
        caller: Identity,
        query: str | None = None,
        folder: str | None = None,
        fields: Fields | None = None,
        limit: int = 25,
        page: int = 1,
        modified_since: datetime.datetime | None = None,
        has_fields: list[str] | None = None,
        missing_fields: list[str] | None = None,
    ) -> Result:
        """`{"notes": [{path, name, frontmatter, revision, lines}], "total", "commit"}`."""

        def body() -> _Outcome:
            terms = [t.casefold() for t in (query or "").split()]
            with self._lock:
                snap = self._read()
                scored: list[tuple[int, str, dict[str, Any]]] = []
                pool = self._candidates(
                    snap, folder, fields, modified_since, has_fields, missing_fields
                )
                for path in pool:
                    text = snap.text(path)
                    haystack = (name_of(path) + "\n" + text).casefold()
                    if not all(t in haystack for t in terms):
                        continue
                    matched = sum(1 for t in set(terms) if t in haystack)
                    entry = self._note_entry(snap, path)
                    entry["lines"] = [
                        _clean(line)
                        for line in text.splitlines()
                        if any(t in line.casefold() for t in terms)
                    ][:3]
                    scored.append((matched, path, entry))
                scored.sort(key=lambda item: (-item[0], item[1]))
                notes = _page([e for _, _, e in scored], limit, page, SEARCH_CAP)
                result = {"notes": notes, "total": len(scored), "commit": snap.commit}
            returned = [n["path"] for n in notes]
            return result, returned, len(returned), None

        return self._call(caller, "search_notes", body)

    # @spec VAULT-TOOL-001, VAULT-NAME-001, VAULT-NAME-002, VAULT-NAME-003, VAULT-NAME-004
    # @spec VAULT-NAME-005, VAULT-FM-004, VAULT-CLONE-008
    def read_note(self, caller: Identity, note: str) -> Result:
        """`{path, frontmatter, frontmatter_unparsed, body, revision, links_to, linked_from,
        commit}`."""

        def body() -> _Outcome:
            with self._lock:
                snap = self._read()
                path = resolve_or_fail(snap.index, note)
                text = snap.text(path)
                fm, unparsed, note_body = frontmatter.read(text)
                links_to = self._targets(snap, path) - {path}
                linked_from = [
                    other
                    for other in snap.resolvable
                    if other != path and path in self._targets(snap, other)
                ]
                result = {
                    "path": _clean(path),
                    "frontmatter": _clean(fm) if isinstance(fm, str) else fm,
                    "frontmatter_unparsed": unparsed,
                    "body": _clean(note_body),
                    "revision": snap.oid(path),
                    "links_to": sorted(_clean(p) for p in links_to),
                    "linked_from": [_clean(p) for p in linked_from],
                    "commit": snap.commit,
                }
            return result, [path], 1, None

        return self._call(caller, "read_note", body)

    # @spec VAULT-SEARCH-002, VAULT-SEARCH-003, VAULT-SEARCH-005, VAULT-SEARCH-007
    # @spec VAULT-SEARCH-008, VAULT-CLONE-008
    # @spec VAULT-SEARCH-009, VAULT-SEARCH-010, VAULT-SEARCH-011, VAULT-SEARCH-012
    def list_notes(
        self,
        caller: Identity,
        folder: str | None = None,
        fields: Fields | None = None,
        limit: int = 100,
        page: int = 1,
        modified_since: datetime.datetime | None = None,
        has_fields: list[str] | None = None,
        missing_fields: list[str] | None = None,
    ) -> Result:
        """`{"notes": [{path, name, frontmatter, revision}], "total", "commit"}`."""

        def body() -> _Outcome:
            with self._lock:
                snap = self._read()
                times = self.repo.last_change_times()
                matching = self._candidates(
                    snap, folder, fields, modified_since, has_fields, missing_fields, times
                )
                ordered = sorted(matching, key=lambda p: (-times.get(snap.repo_path(p), 0), p))
                notes = _page([self._note_entry(snap, p) for p in ordered], limit, page, LIST_CAP)
                result = {"notes": notes, "total": len(ordered), "commit": snap.commit}
            returned = [n["path"] for n in notes]
            return result, returned, len(returned), None

        return self._call(caller, "list_notes", body)

    # @spec VAULT-HIST-001, VAULT-HIST-003, VAULT-HIST-004, VAULT-HIST-005, VAULT-HIST-006
    # @spec VAULT-CLONE-004
    def recent_changes(
        self,
        caller: Identity,
        since: datetime.datetime | None = None,
        caller_filter: str | None = None,
        folder: str | None = None,
        limit: int = HISTORY_DEFAULT,
        page: int = 1,
    ) -> Result:
        """`{"changes": [{commit, time, caller, verb, paths, stat}], "total", "page", "commit"}`.

        Never logs `since`, the caller filter or `folder` (VAULT-HIST-006).
        """

        def body() -> _Outcome:
            with self._lock:
                self._sync(write=False)
                head = self.repo.head()
            # The commits are immutable: reading them needs no lock, so a long history does
            # not hold up the writes.
            log_entries = self.repo.log_entries(rev=head)
            entries = self._history(log_entries, since, caller_filter, folder)
            return self._history_result(entries, limit, page, head)

        return self._call(caller, "recent_changes", body)

    # @spec VAULT-HIST-002, VAULT-HIST-003, VAULT-HIST-004, VAULT-HIST-005, VAULT-HIST-006
    # @spec VAULT-NAME-001, VAULT-NAME-002, VAULT-NAME-003, VAULT-NAME-004, VAULT-CLONE-004
    def note_history(
        self, caller: Identity, note: str, limit: int = HISTORY_DEFAULT, page: int = 1
    ) -> Result:
        """`{"path", "changes": [...as recent_changes], "total", "page", "commit"}`."""

        def body() -> _Outcome:
            with self._lock:
                snap = self._read()
                path = resolve_or_fail(snap.index, note)
            log_entries = self.repo.log_entries(snap.repo_path(path), rev=snap.commit)
            entries = self._history(log_entries, None, None, None)
            result, paths, count, commit = self._history_result(entries, limit, page, snap.commit)
            result["path"] = _clean(path)
            return result, paths, count, commit

        return self._call(caller, "note_history", body)

    def _history(
        self,
        log_entries: list[LogEntry],
        since: datetime.datetime | None,
        who: str | None,
        folder: str | None,
    ) -> list[dict[str, Any]]:
        """The history entries of the commits that changed a visible note, newest first."""
        folder = (folder or "").strip("/")
        floor = None
        if since is not None:
            floor = (since if since.tzinfo else since.replace(tzinfo=datetime.UTC)).timestamp()
        found: list[dict[str, Any]] = []
        for entry in log_entries:
            if floor is not None and entry.time < floor:
                continue
            by = entry.trailer_caller or entry.author_email
            if who is not None and by.casefold() != who.casefold():
                continue
            paths: list[str] = []
            stat: dict[str, dict[str, int | None]] = {}
            for change in entry.changes:
                path = self._shown(change.path)
                if path is None or not under(path, folder):
                    continue
                paths.append(_clean(path))
                stat[_clean(path)] = {"added": change.added, "deleted": change.deleted}
            if not paths:
                continue
            verb = _VERB_SUBJECT.match(entry.subject)
            found.append(
                {
                    "commit": entry.commit,
                    "time": datetime.datetime.fromtimestamp(entry.time, datetime.UTC).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    ),
                    "caller": _clean(by),
                    "verb": verb.group(1) if verb else None,
                    "paths": paths,
                    "stat": stat,
                }
            )
        return found

    # @spec VAULT-HIST-003
    def _shown(self, repo_path: str) -> str | None:
        """The vault path of `repo_path` if history shows it, else None.

        Shown: `.md` paths inside the vault subdirectory and outside dot-directories, and paths
        in the trash even when it is a dot-directory. `revert_change` uses the same rule.
        """
        prefix = self._prefix()
        if not repo_path.startswith(prefix):
            return None
        path = repo_path[len(prefix) :]
        if not is_note_path(path):
            return None
        trash = self.settings.trash_folder.strip("/")
        if is_hidden(path) and not (trash and under(path, trash)):
            return None
        return path

    def _history_result(
        self, entries: list[dict[str, Any]], limit: int, page: int, head: str
    ) -> _Outcome:
        shown = _page(entries, limit, page, HISTORY_CAP)
        result = {
            "changes": shown,
            "total": len(entries),
            "page": max(1, int(page)),
            "commit": head,
        }
        returned = list(dict.fromkeys(p for e in shown for p in e["paths"]))
        return result, returned, len(shown), None

    def _candidates(
        self,
        snap: Snapshot,
        folder: str | None,
        fields: Fields | None,
        modified_since: datetime.datetime | None = None,
        has_fields: list[str] | None = None,
        missing_fields: list[str] | None = None,
        times: Mapping[str, int] | None = None,
    ) -> list[str]:
        folder = (folder or "").strip("/")
        if folder and under(folder, snap.trash):
            pool = [p for p in snap.notes if under(p, folder)]
        else:
            pool = [p for p in snap.resolvable if under(p, folder)]
        if modified_since is not None:
            if times is None:
                times = self.repo.last_change_times()
            floor = (
                modified_since
                if modified_since.tzinfo
                else modified_since.replace(tzinfo=datetime.UTC)
            ).timestamp()
            pool = [p for p in pool if times.get(snap.repo_path(p), 0) >= floor]
        if not (fields or has_fields or missing_fields):
            return pool
        kept = []
        for path in pool:
            fm, unparsed, _ = frontmatter.read(snap.text(path))
            if unparsed or not isinstance(fm, dict):
                continue
            if fields and not all(_field_matches(fm, k, v) for k, v in fields.items()):
                continue
            if has_fields and not all(k in fm for k in has_fields):
                continue
            if missing_fields and any(k in fm for k in missing_fields):
                continue
            kept.append(path)
        return kept

    def _note_entry(self, snap: Snapshot, path: str) -> dict[str, Any]:
        fm, unparsed, _ = frontmatter.read(snap.text(path))
        return {
            "path": _clean(path),
            "name": _clean(name_of(path)),
            "frontmatter": _clean(fm) if isinstance(fm, str) else fm,
            "frontmatter_unparsed": unparsed,
            "revision": snap.oid(path),
        }

    def _targets(self, snap: Snapshot, path: str) -> set[str]:
        """The resolvable notes `path` links to, unambiguously."""
        found = set()
        for link in links.find_links(snap.text(path)):
            if link.is_self:
                continue
            res = links.resolve(link, path, snap.index)
            if res.target is not None:
                found.add(res.target)
        return found

    # write tools -------------------------------------------------------------
    # Each returns `{path, revision, commit, changed, also_changed: [paths], ...}`.

    # @spec VAULT-TOOL-002, VAULT-NAME-006, VAULT-NAME-007, VAULT-REFUSE-004
    def create_note(
        self,
        caller: Identity,
        path: str,
        body: str,
        fields: Fields | None = None,
        dry_run: bool = False,
    ) -> Result:
        def check() -> None:
            confine(path)
            check_linkable(path)
            self._check_size(path, frontmatter.with_fields(body, fields))

        def plan(snap: Snapshot, lists: refusal_lists.Lists) -> Plan:
            dest = self._destination(snap, path)
            if lists.pinned(dest):
                raise VaultError("refused_pinned", {"path": dest})
            return Plan("create_note", dest, {dest: frontmatter.with_fields(body, fields)})

        return self._change(caller, "create_note", check, plan, dry_run=dry_run)

    # @spec VAULT-TOOL-003, VAULT-SECT-001, VAULT-SECT-002, VAULT-SECT-003
    def append_to_note(
        self,
        caller: Identity,
        note: str,
        text: str,
        under_heading: str | None = None,
        dry_run: bool = False,
    ) -> Result:
        def plan(snap: Snapshot, lists: refusal_lists.Lists) -> Plan:
            path = self._source(snap, note)
            parts = frontmatter.split(snap.text(path))
            new_body = sections.append(parts.body, text, under_heading)
            return Plan("append_to_note", path, {path: parts.head + new_body})

        return self._change(
            caller, "append_to_note", lambda: self._check_arg(note), plan, dry_run=dry_run
        )

    # @spec VAULT-TOOL-004, VAULT-FM-001, VAULT-FM-002, VAULT-FM-003, VAULT-FM-004
    def edit_note(
        self,
        caller: Identity,
        note: str,
        revision: str,
        body: str | None = None,
        section: str | None = None,
        fields: Fields | None = None,
        dry_run: bool = False,
    ) -> Result:
        def plan(snap: Snapshot, lists: refusal_lists.Lists) -> Plan:
            path = self._source(snap, note)
            parts = frontmatter.split(snap.text(path))
            new_body = parts.body
            if body is not None:
                if section is not None:
                    new_body = sections.replace(parts.body, body, section)
                else:
                    new_body = body
            self._check_revision(snap, path, revision)
            new = parts.head + new_body
            if fields:
                new = self._set_fields(path, new, fields)
            return Plan("edit_note", path, {path: new})

        return self._change(
            caller, "edit_note", lambda: self._check_arg(note), plan, dry_run=dry_run
        )

    # @spec VAULT-TOOL-014, VAULT-TOOL-015, VAULT-WRITE-003
    def replace_in_note(
        self,
        caller: Identity,
        note: str,
        revision: str,
        old: str,
        new: str,
        dry_run: bool = False,
    ) -> Result:
        def plan(snap: Snapshot, lists: refusal_lists.Lists) -> Plan:
            path = self._source(snap, note)
            parts = frontmatter.split(snap.text(path))
            matches = parts.body.count(old) if old else 0
            if matches == 0:
                raise VaultError("not_found", {"note": path, "what": "old text"})
            if matches > 1:
                raise VaultError("ambiguous", {"note": path, "matches": matches})
            self._check_revision(snap, path, revision)
            new_body = parts.body.replace(old, new, 1)
            return Plan("replace_in_note", path, {path: parts.head + new_body})

        return self._change(
            caller, "replace_in_note", lambda: self._check_arg(note), plan, dry_run=dry_run
        )

    # @spec VAULT-TOOL-005, VAULT-TOOL-006, VAULT-NAME-006, VAULT-NAME-007, VAULT-REFUSE-003
    # @spec VAULT-LINK-004, VAULT-LINK-005, VAULT-LINK-006, VAULT-LINK-007, VAULT-LINK-008
    def move_note(
        self,
        caller: Identity,
        note: str,
        revision: str,
        new_path: str,
        dry_run: bool = False,
    ) -> Result:
        """Also returns `ambiguous_links`: links left alone because they were already ambiguous."""

        def check() -> None:
            self._check_arg(note)
            confine(new_path, what="new_path")
            check_linkable(new_path, what="new_path")
            for folder in (self.settings.trash_folder, self.settings.archive_folder):
                if folder and under(new_path, folder):
                    raise VaultError(
                        "confinement",
                        {
                            "new_path": new_path,
                            "reason": "only delete_note and archive_note move notes there",
                        },
                    )

        def plan(snap: Snapshot, lists: refusal_lists.Lists) -> Plan:
            source: str | None = None
            failure: VaultError | None = None
            try:
                source = self._source(snap, note, include_trash=True)
            except VaultError as exc:
                if exc.code == "confinement":
                    raise
                failure = exc
            dest = self._destination(snap, new_path, moving=source)
            if failure is not None:
                raise failure
            assert source is not None
            self._check_revision(snap, source, revision)
            for p in (source, dest):
                if lists.pinned(p):
                    raise VaultError("refused_pinned", {"note": p})
            if dest == source:
                return Plan("move_note", source, {}, extra={"ambiguous_links": []})
            return self._move_plan(snap, "move_note", source, dest, snap.text(source))

        return self._change(caller, "move_note", check, plan, dry_run=dry_run)

    # @spec VAULT-TOOL-007, VAULT-TOOL-008, VAULT-TOOL-010, VAULT-TOOL-011, VAULT-REFUSE-003
    # @spec VAULT-LINK-008, VAULT-LINK-009
    def delete_note(
        self, caller: Identity, note: str, revision: str, dry_run: bool = False
    ) -> Result:
        """Also returns `dangling_links`: how many links now point at the trashed note."""
        trash = self.settings.trash_folder.strip("/")

        def check() -> None:
            self._check_arg(note)
            if looks_like_path(note) and under(note, trash):
                raise VaultError(
                    "confinement", {"note": note, "reason": "the note is already in the trash"}
                )

        def plan(snap: Snapshot, lists: refusal_lists.Lists) -> Plan:
            source = self._source(snap, note)
            self._check_revision(snap, source, revision)
            if lists.pinned(source):
                raise VaultError("refused_pinned", {"note": source})
            dest = self._free_path(snap, f"{trash}/{source}")
            dangling = 0
            for other in snap.resolvable:
                if other == source:
                    continue
                for link in links.find_links(snap.text(other)):
                    if link.is_self:
                        continue
                    res = links.resolve(link, other, snap.index)
                    if res.target == source:
                        dangling += 1
            return Plan(
                "delete_note",
                dest,
                {source: None, dest: snap.text(source)},
                source=source,
                extra={"dangling_links": dangling},
            )

        return self._change(caller, "delete_note", check, plan, dry_run=dry_run)

    # @spec VAULT-TOOL-009, VAULT-TOOL-010, VAULT-REFUSE-003
    # @spec VAULT-LINK-004, VAULT-LINK-005, VAULT-LINK-008
    def archive_note(
        self,
        caller: Identity,
        note: str,
        revision: str,
        fields: Fields | None = None,
        dry_run: bool = False,
    ) -> Result:
        archive = (self.settings.archive_folder or "").strip("/")

        def check() -> None:
            if not archive:
                raise VaultError("confinement", {"reason": "no archive folder is configured"})
            self._check_arg(note)

        def plan(snap: Snapshot, lists: refusal_lists.Lists) -> Plan:
            source = self._source(snap, note)
            if under(source, archive):
                raise VaultError(
                    "confinement", {"note": source, "reason": "the note is already archived"}
                )
            self._check_revision(snap, source, revision)
            text = snap.text(source)
            if fields:
                text = self._set_fields(source, text, fields)
            if lists.pinned(source):
                raise VaultError("refused_pinned", {"note": source})
            dest = self._free_path(snap, f"{archive}/{source}")
            return self._move_plan(snap, "archive_note", source, dest, text)

        return self._change(caller, "archive_note", check, plan, dry_run=dry_run)

    # @spec VAULT-TOOL-016, VAULT-REVERT-001, VAULT-REVERT-002, VAULT-REVERT-003
    # @spec VAULT-REVERT-004, VAULT-TOOL-012, VAULT-DRY-002, VAULT-ID-002
    def revert_change(self, caller: Identity, commit: str, dry_run: bool = False) -> Result:
        """Undo one commit this server made, in one new commit.

        Returns `{"commit", "reverted", "changed", "paths"}`: no `path` and no `revision`,
        since there is no target note.
        """
        wanted = commit.strip().lower()

        def check() -> None:
            if not _REVERT_ID.fullmatch(wanted):
                raise VaultError("not_found", {"reason": "commit is not a 4-40 character hex id"})

        def plan(snap: Snapshot, lists: refusal_lists.Lists) -> Plan:
            found = [c for c in self.repo.commit_candidates(wanted) if self._on_branch(c, snap)]
            if not found:
                raise VaultError("not_found", {"reason": "no commit on the branch matches"})
            if len(found) > 1:
                raise VaultError("ambiguous", {"candidates": sorted(found)})
            info = self.repo.commit_info(found[0])
            if (
                len(info.parents) != 1
                or _VERB_SUBJECT.match(info.subject) is None
                or info.trailer_caller is None
            ):
                raise VaultError(
                    "confinement", {"reason": "the commit is not one this server made"}
                )
            changes = self.repo.changed_paths(info.commit)
            vault_paths: list[str] = []
            for change in changes:
                path = self._shown(change.path)  # VAULT-HIST-003, as history shows paths
                if (
                    path is None
                    or any(
                        mode in _UNREVERTABLE_MODES
                        for mode, oid in (
                            (change.old_mode, change.old_oid),
                            (change.new_mode, change.new_oid),
                        )
                        if oid is not None
                    )
                    or (
                        change.old_oid is not None
                        and change.new_oid is not None
                        and change.old_mode != change.new_mode
                    )
                ):
                    raise VaultError(
                        "confinement",
                        {"reason": "the commit changed a path a revert may not touch"},
                    )
                vault_paths.append(path)
            if not vault_paths:
                raise VaultError("confinement", {"reason": "the commit changed no note"})
            self._check_restored(snap, vault_paths, changes)
            # The loop above adds one entry per change or refuses, so these are all of `changes`.
            repo_paths = [snap.repo_path(p) for p in vault_paths]
            later = self.repo.paths_touched_since(info.commit, repo_paths, snap.commit)
            # The log lists a merge that left a path as neither parent had it, but no path for
            # it. It counts all the same, by what it changed against its first parent.
            if any(not paths for _, paths in later):
                merged = dict(self.repo.merges_touching(info.commit, snap.commit, repo_paths))
                later = [(c, paths or merged.get(c) or repo_paths) for c, paths in later]
            # A merge that kept one parent's text of a path is invisible to the log above, and a
            # path reset to a text from before the commit's parent is no later commit at all.
            # So a path is also stale when its text at the tip is not the one the commit left.
            # `new_oid` is a full id, or None where the commit left no file, as in `path_blobs`.
            left = {c.path: c.new_oid for c in changes}
            now = self.repo.path_blobs(snap.commit, list(left))
            drifted = [path for path, oid in left.items() if now[path] != oid]
            stale_paths = {p for _, paths in later for p in paths} | set(drifted)
            if stale_paths:
                merges = (
                    self.repo.merges_touching(info.commit, snap.commit, drifted) if drifted else []
                )
                ids = {c for c, _ in later} | {c for c, _ in merges}
                named = {p for _, paths in [*later, *merges] for p in paths}
                if any(path not in named for path in drifted):
                    ids.add(snap.commit)  # no commit names it: the tip
                ordered = self.repo.newest_first(info.commit, snap.commit, ids)
                raise VaultError(
                    "stale_revision",
                    {
                        "reverted": info.commit,
                        "later_commits": ordered or [snap.commit],
                        "paths": sorted({_clean(p[len(snap.prefix) :]) for p in stale_paths}),
                    },
                )
            for path in vault_paths:
                if lists.pinned(path):
                    raise VaultError("refused_pinned", {"note": path})
            blobs = self.repo.blobs(c.old_oid for c in changes if c.old_oid is not None)
            files: dict[str, str | None] = {
                path: _text(blobs[c.old_oid]) if c.old_oid is not None else None
                for path, c in zip(vault_paths, changes, strict=True)
            }
            modes = {
                path: c.old_mode
                for path, c in zip(vault_paths, changes, strict=True)
                if c.old_oid is not None and c.old_mode is not None
            }
            return Plan("revert_change", "", files, reverted=info.commit, modes=modes)

        return self._change(caller, "revert_change", check, plan, dry_run=dry_run)

    # @spec VAULT-REVERT-003, VAULT-NAME-006, VAULT-WRITE-007, VAULT-TOOL-016
    def _check_restored(
        self, snap: Snapshot, vault_paths: list[str], changes: list[RawChange]
    ) -> None:
        """A path a revert brings back must be free, as a created note's would be.

        VAULT-REVERT-003 runs a created note's resolution on each file a revert writes: it may
        not pass through a symbolic link (VAULT-WRITE-007) or be equivalent to an existing
        note (VAULT-NAME-006). Writing a path whose parent is now a file, or where a folder now
        is, would drop that entry from the tree, so the revert would change a path the reverted
        commit never changed (VAULT-TOOL-016). A path the same revert deletes counts as free,
        so reverting a case-only move works. This mirrors `_destination` rather than calling
        it, so the guard create_note and move_note share keeps no exception for this caller.
        """
        freed = frozenset(
            path for path, c in zip(vault_paths, changes, strict=True) if c.old_oid is None
        )
        for path, change in zip(vault_paths, changes, strict=True):
            if change.old_oid is None or path in snap.entries:
                continue
            if snap.symlink_on(path) is not None:
                raise VaultError(
                    "confinement", {"path": path, "reason": "passes through a symbolic link"}
                )
            if key(path) in snap.dirs:
                raise VaultError(
                    "confinement",
                    {"path": path, "reason": "a folder now exists at this path"},
                )
            parts = path.split("/")
            for i in range(1, len(parts)):
                existing = snap.by_key.get(key("/".join(parts[:i])))
                if existing is not None and existing not in freed:
                    raise VaultError(
                        "confinement",
                        {"path": path, "reason": f"{existing} is a file, not a folder"},
                    )
            folder = _respell(snap, "/".join(parts[:-1]))
            dest = f"{folder}/{parts[-1]}" if folder else parts[-1]
            if dest != path:
                raise VaultError(
                    "confinement",
                    {
                        "path": path,
                        "existing": dest,
                        "reason": "an equivalent folder is now spelled differently",
                    },
                )
            clash = snap.by_key.get(key(path))
            if clash is not None and clash not in freed:
                raise VaultError(
                    "confinement",
                    {
                        "path": path,
                        "existing": clash,
                        "reason": "a note exists at an equivalent path",
                    },
                )

    def _on_branch(self, commit: str, snap: Snapshot) -> bool:
        return self.repo.is_ancestor(commit, snap.commit)

    # write helpers -----------------------------------------------------------
    def _check_arg(self, note: str) -> None:
        """A note argument naming a path must be a confined one (VAULT-WRITE-007)."""
        if "/" in note or "\\" in note or (is_note_path(note) and note.startswith(".")):
            confine(note, what="note")

    # @spec VAULT-WRITE-008, VAULT-WRITE-009
    def _check_size(self, path: str, text: str) -> None:
        size = len(_bytes(text))
        if size > self.settings.size_cap_bytes:
            raise VaultError(
                "too_large", {"path": path, "size": size, "cap": self.settings.size_cap_bytes}
            )

    # @spec VAULT-WRITE-003, VAULT-ERR-003
    def _check_revision(self, snap: Snapshot, path: str, revision: str) -> None:
        current = snap.oid(path)
        if revision != current:
            raise VaultError(
                "stale_revision", {"note": path, "given": revision, "current_revision": current}
            )

    def _set_fields(self, path: str, text: str, fields: Fields) -> str:
        try:
            return frontmatter.set_fields(text, fields)
        except frontmatter.FrontmatterUnparsed:
            raise VaultError(
                "frontmatter_unparsed",
                {"note": path, "reason": "the note's frontmatter does not parse as YAML"},
            ) from None

    def _source(self, snap: Snapshot, note: str, *, include_trash: bool = False) -> str:
        """The existing note a changing call targets."""
        if looks_like_path(note):
            if snap.symlink_on(note) is not None:
                raise VaultError(
                    "confinement", {"note": note, "reason": "passes through a symbolic link"}
                )
            if include_trash:
                for p in snap.notes:
                    if key(p) in (key(note), key(note + ".md")):
                        return p
        return resolve_or_fail(snap.index, note)

    # @spec VAULT-NAME-006, VAULT-WRITE-007
    def _destination(
        self,
        snap: Snapshot,
        path: str,
        *,
        moving: str | None = None,
    ) -> str:
        """Where a created or moved note will live, spelled with existing folders' case."""
        if snap.symlink_on(path) is not None:
            raise VaultError(
                "confinement", {"path": path, "reason": "passes through a symbolic link"}
            )
        parts = path.split("/")
        for i in range(1, len(parts)):
            existing = snap.by_key.get(key("/".join(parts[:i])))
            if existing is not None:
                raise VaultError(
                    "confinement", {"path": path, "reason": f"{existing} is a file, not a folder"}
                )
        folder = _respell(snap, "/".join(parts[:-1]))
        dest = f"{folder}/{parts[-1]}" if folder else parts[-1]
        clash = snap.by_key.get(key(dest))
        if clash is not None and clash != moving:
            raise VaultError(
                "confinement",
                {"path": path, "existing": clash, "reason": "a note exists at an equivalent path"},
            )
        return dest

    def _free_path(self, snap: Snapshot, path: str) -> str:
        """`path`, or the first of `name 1.md`, `name 2.md`... that is free (VAULT-TOOL-010)."""
        folder, base = posixpath.split(path)
        folder = _respell(snap, folder)
        stem, ext = base[:-3], base[-3:]
        candidate = f"{folder}/{base}" if folder else base
        n = 0
        while key(candidate) in snap.by_key:
            n += 1
            name = f"{stem} {n}{ext}"
            candidate = f"{folder}/{name}" if folder else name
        return candidate

    def _move_plan(self, snap: Snapshot, tool: str, source: str, dest: str, text: str) -> Plan:
        """Move `source` to `dest` holding `text`, rewriting links so they keep working."""
        new_paths = [p for p in snap.resolvable if p != source]
        if not is_hidden(dest) and not under(dest, snap.trash):
            new_paths.append(dest)
        new_index = Index(new_paths)
        files: dict[str, str | None] = {source: None}
        also: list[str] = []
        ambiguous: list[dict[str, str]] = []
        notes = list(snap.resolvable)
        if source not in snap.resolvable:
            notes.append(source)
        for note in notes:
            old_text = text if note == source else snap.text(note)
            here = dest if note == source else note
            edits: list[tuple[int, int, str]] = []
            for link in links.find_links(old_text):
                if link.is_self:
                    continue
                before = links.resolve(link, note, snap.index)
                if before.ambiguous:
                    if source in before.candidates:
                        written = old_text[link.start : link.end]
                        ambiguous.append({"path": _clean(here), "link": _clean(written)})
                    continue
                if before.target is None:
                    continue
                expected = dest if before.target == source else before.target
                if new_index.path(expected) != expected:
                    continue
                after = links.resolve(link, here, new_index)
                if after.target == expected:
                    continue
                rewritten = links.rewrite_target(link, expected, here, new_index)
                edits.append((link.start, link.end, rewritten))
            new_text = old_text
            for start, end, replacement in sorted(edits, reverse=True):
                new_text = new_text[:start] + replacement + new_text[end:]
            if note == source:
                files[dest] = new_text
            elif new_text != old_text:
                files[note] = new_text
                also.append(note)
        return Plan(
            tool,
            dest,
            files,
            source=source,
            also_changed=also,
            extra={"ambiguous_links": ambiguous},
        )

    def _message(self, plan: Plan) -> str:
        """`vault: <verb> <paths>`, then the other notes changed (VAULT-WRITE-001)."""
        verb = _VERBS[plan.tool]
        pre = self._prefix()
        if plan.reverted is not None:
            lines = [f"vault: {verb} {plan.reverted[:7]}", "", "Paths restored:"]
            lines += [f"- {pre}{p}" for p in sorted(plan.files)]
            lines.append("")
            return "\n".join(lines)
        if plan.source is not None and plan.source != plan.target:
            head = f"vault: {verb} {pre}{plan.source} -> {pre}{plan.target}"
        else:
            head = f"vault: {verb} {pre}{plan.target}"
        lines = [head, ""]
        if plan.also_changed:
            lines.append("Links rewritten in:")
            lines += [f"- {pre}{p}" for p in plan.also_changed]
            lines.append("")
        return "\n".join(lines)

    def _prefix(self) -> str:
        sub = self.settings.subdirectory.strip("/")
        return sub + "/" if sub else ""

    # @spec VAULT-REFUSE-006, VAULT-REFUSE-007, VAULT-REFUSE-008
    def _guard(self, snap: Snapshot, plan: Plan, lists: refusal_lists.Lists, message: str) -> None:
        """Refuse a call that would raise the guard match count.

        Reports the count and where the added matches are (file and line numbers, `path`,
        `message`), never a pattern, a matched text or a line's text. A path that matches a
        guard is never named: a path hit says only that a path matched, and a content hit in a
        file whose path matches carries, instead of `file`, that file's 1-based `position` in
        the call's affected files sorted alphabetically by vault path (str order, which is
        UTF-8 byte order). The refusal then says so (`position_order`) and lists those files
        as `affected`, each path that matches a guard as `None`, so the caller can resolve a
        position even for a file it did not name (a move that rewrites links).
        """
        if not lists.guards:
            return
        before = after = 0
        path_hit = False
        hits: list[dict[str, object]] = []
        moved = self._moved_source(snap, plan)
        affected = sorted(plan.files)
        # a path is withheld when its repo path or its vault path matches a guard
        withheld = {p for p in affected if lists.matches(snap.repo_path(p)) or lists.matches(p)}
        for path, new in plan.files.items():
            repo_path = snap.repo_path(path)
            old = snap.text(path) if path in snap.entries else None
            in_path = lists.matches(repo_path)
            if old is not None:
                before += lists.matches(old) + in_path
            if new is not None:
                after += lists.matches(new) + in_path
                # hits compare a file with what it held before; a moved note held its source's
                # text and path, so a move between matching paths or of held text adds no hit
                base, base_path = old, in_path if old is not None else 0
                if old is None and moved is not None and path == plan.target:
                    base, base_path = snap.text(moved), lists.matches(snap.repo_path(moved))
                if in_path > base_path:
                    path_hit = True
                lines = self._added_lines(lists, base, new)
                if lines:
                    hit: dict[str, object] = {"in": "content"}
                    if path in withheld:
                        hit["position"] = affected.index(path) + 1
                    else:
                        hit["file"] = path
                    hit["lines"] = lines[:20]
                    if len(lines) > 20:
                        hit["truncated"] = True
                    hits.append(hit)
        # the message names every changed path, and the paths are already counted above
        named = sum(lists.matches(snap.repo_path(p)) for p in plan.files)
        in_message = max(0, lists.matches(message) - named)
        after += in_message
        # a path hit names no path, since the path itself holds the match (VAULT-REFUSE-007)
        if path_hit:
            hits.append({"in": "path"})
        if in_message:
            hits.append({"in": "message"})
        if after > before:
            detail: dict[str, object] = {"added_matches": after - before, "hits": hits}
            if any("position" in hit for hit in hits):
                detail["position_order"] = "alphabetical"
                detail["affected"] = [None if p in withheld else p for p in affected]
            raise VaultError("refused_guard", detail)

    @staticmethod
    def _moved_source(snap: Snapshot, plan: Plan) -> str | None:
        """The source when `plan` moves an existing note to its target, a path not yet used."""
        source, dest = plan.source, plan.target
        if (
            source is None
            or source == dest
            or source not in snap.entries
            or dest in snap.entries
            or source not in plan.files
            or plan.files[source] is not None
            or plan.files.get(dest) is None
        ):
            return None
        return source

    @staticmethod
    def _added_lines(lists: refusal_lists.Lists, old: str | None, new: str) -> list[int]:
        """1-based lines of `new` holding a match beyond the same line text matching in `old`."""
        held: Counter[str] = Counter()
        if old is not None:
            for line, count in zip(old.split("\n"), lists.line_matches(old), strict=True):
                if count:
                    held[line] += 1
        added: list[int] = []
        for number, (line, count) in enumerate(
            zip(new.split("\n"), lists.line_matches(new), strict=True), start=1
        ):
            if not count:
                continue
            if held[line] > 0:
                held[line] -= 1
            else:
                added.append(number)
        return added

    def _finish_checks(
        self, snap: Snapshot, plan: Plan, lists: refusal_lists.Lists, message: str
    ) -> None:
        """The checks every changing call shares, after its own (VAULT-ERR-002 order)."""
        self._guard(snap, plan, lists, message)
        # @spec VAULT-REFUSE-010
        if lists.unavailable:
            raise VaultError(
                "refusal_source_unavailable",
                {"reason": "a configured refusal source cannot be read now"},
            )
        for path, new in plan.files.items():
            if new is not None:
                self._check_size(path, new)

    # @spec VAULT-REFUSE-005
    def _warn_unmatched_pins(self, snap: Snapshot, lists: refusal_lists.Lists) -> None:
        notes = {key(p) for p in snap.notes}
        for pin in lists.pins:
            if key(pin.strip("/")) not in notes:
                log.warning("pinned path names no note: %s", pin)

    def _changed(self, snap: Snapshot, plan: Plan) -> bool:
        for path, new in plan.files.items():
            if new is None:
                if path in snap.entries:
                    return True
            elif path not in snap.entries or snap.text(path) != new:
                return True
        return False

    def _commit(
        self, snap: Snapshot, plan: Plan, caller: Identity, message: str
    ) -> tuple[str, dict[str, str]]:
        changes: dict[str, tuple[str, str] | None] = {}
        oids: dict[str, str] = {}
        moved_mode = "100644"
        if plan.source is not None and plan.source in snap.entries:
            moved_mode = snap.entries[plan.source].mode
        for path, new in plan.files.items():
            repo_path = snap.repo_path(path)
            if new is None:
                changes[repo_path] = None
                continue
            oid = self.repo.hash_blob(_bytes(new))
            oids[path] = oid
            if path in snap.entries:
                mode = snap.entries[path].mode
            else:
                mode = plan.modes.get(path, moved_mode)
            changes[repo_path] = (mode, oid)
        tree = self.repo.write_tree(snap.commit, changes)
        commit = self.repo.commit_tree(
            tree,
            snap.commit,
            f"{message}\n{CALLER_TRAILER}: {caller.email}\n",
            author=(caller.author_name, caller.author_email),
            committer=COMMITTER,
        )
        return commit, oids

    def _push(self, commit: str) -> bool:
        """Push `commit` to the branch. False when the branch moved (VAULT-WRITE-004)."""
        branch = self.settings.branch
        token = self.tokens.vault_token("write")
        try:
            self.repo.git(
                "push", "--quiet", "origin", f"{commit}:refs/heads/{branch}", token=token
            )
        except GitError as exc:
            if any(marker in exc.output for marker in _PUSH_REJECTED):
                return False
            raise VaultError(
                "push_conflict", {"reason": "the push failed", "branch": branch}
            ) from None
        self.repo.git("update-ref", f"refs/remotes/origin/{branch}", commit)
        self._reset_to_remote()
        return True

    # @spec VAULT-DRY-001, VAULT-DRY-002, VAULT-DRY-003, VAULT-DRY-007
    def _dry_outcome(self, snap: Snapshot, plan: Plan) -> _Outcome:
        """What a real call would do, as diffs; nothing is written, the clone is reset."""
        changed = self._changed(snap, plan)
        if plan.reverted is not None:
            revert: Result = {
                "dry_run": True,
                "changed": changed,
                "reverted": plan.reverted,
                "answered_from": snap.commit,
                "also_changed": [],
                "files": self._dry_files(snap, plan) if changed else [],
                "verdict": {"guard": "ok", "size": "ok"},
            }
            if not changed:
                revert["note"] = "nothing would change, so no commit was made"
            self._reset_quietly()
            paths = list(plan.files) if changed else []
            return revert, paths, len(paths), None
        revision: str | None = None
        noted = plan.source if plan.source is not None else plan.target
        if noted in snap.entries:
            revision = snap.oid(noted)
        result: Result = {
            **plan.extra,
            "dry_run": True,
            "changed": changed,
            "path": _clean(plan.target),
            "revision": revision,
            "answered_from": snap.commit,
            "also_changed": [_clean(p) for p in plan.also_changed] if changed else [],
            "files": self._dry_files(snap, plan) if changed else [],
            "verdict": {"guard": "ok", "size": "ok"},
        }
        if not changed:
            result["note"] = "nothing would change, so no commit was made"
        # The clone is left as this call's fetch and reset left it (VAULT-DRY-007).
        self._reset_quietly()
        paths = list(plan.files) if changed else []
        return result, paths, len(paths), None

    # @spec VAULT-DRY-002, VAULT-DRY-003
    def _dry_files(self, snap: Snapshot, plan: Plan) -> list[dict[str, Any]]:
        """One entry per file in sorted path order, diffs capped per file and in total."""
        budget = DRY_TOTAL_CAP
        out: list[dict[str, Any]] = []
        for path in sorted(plan.files):
            new = plan.files[path]
            entry: dict[str, Any] = {"path": _clean(path)}
            old_path = path
            if new is None:
                if plan.source == path:
                    entry["action"] = "rename"
                    entry["renamed_to"] = _clean(plan.target)
                    new_text = None
                else:
                    entry["action"] = "delete"
                    new_text = ""
            else:
                new_text = new
                if plan.source is not None and path == plan.target:
                    entry["action"] = "rename"
                    entry["renamed_from"] = _clean(plan.source)
                    old_path = plan.source
                elif path in snap.entries:
                    entry["action"] = "change"
                else:
                    entry["action"] = "create"
            if new_text is None:
                diff = ""  # the content moves with the destination's entry
            else:
                old = snap.text(old_path) if old_path in snap.entries else ""
                diff = _unified(path, old_path, old, new_text)
            diff = _clean(diff)  # only re-spells bytes that are not UTF-8, as for any response
            room = min(DRY_FILE_CAP, budget)
            if len(diff) > room:
                diff = diff[:room]
                entry["truncated"] = True
            budget -= len(diff)
            entry["diff"] = diff
            out.append(entry)
        return out

    def _revert_outcome(
        self, snap: Snapshot, plan: Plan, caller: Identity, message: str
    ) -> _Outcome | None:
        """A real revert: its result, or None when the branch moved and the call runs again."""
        if not self._changed(snap, plan):
            unchanged: Result = {
                "changed": False,
                "reverted": plan.reverted,
                "paths": [],
                "answered_from": snap.commit,
                "note": "nothing would change, so no commit was made",
            }
            return unchanged, [], 0, None
        commit, _ = self._commit(snap, plan, caller, message)
        if not self._push(commit):
            return None
        paths = list(plan.files)
        result: Result = {
            "commit": commit,
            "reverted": plan.reverted,
            "changed": True,
            "paths": [_clean(p) for p in paths],
            "answered_from": snap.commit,
        }
        return result, paths, len(paths), commit

    # @spec VAULT-CLONE-003, VAULT-ID-003, VAULT-ID-005, VAULT-REFUSE-001, VAULT-REFUSE-009
    # @spec VAULT-WRITE-001, VAULT-WRITE-002, VAULT-WRITE-004, VAULT-WRITE-005, VAULT-WRITE-006
    # @spec VAULT-TOOL-012, VAULT-ERR-001, VAULT-ERR-002, VAULT-ERR-004
    def _change(
        self,
        caller: Identity,
        tool: str,
        check: Callable[[], None],
        plan_for: Callable[[Snapshot, refusal_lists.Lists], Plan],
        *,
        dry_run: bool = False,
    ) -> Result:
        """A changing call: static checks, then up to two fetch-plan-commit-push attempts.

        A dry run makes one attempt and stops short of the commit (VAULT-DRY-001).
        """

        def body() -> _Outcome:
            check()
            with self._lock:
                try:
                    for _attempt in range(2):
                        self._sync(write=True)
                        snap = self._snapshot()
                        lists = refusal_lists.read(self.settings, self.refusals)
                        self._warn_unmatched_pins(snap, lists)
                        plan = plan_for(snap, lists)
                        message = self._message(plan)
                        self._finish_checks(snap, plan, lists, message)
                        if dry_run:
                            return self._dry_outcome(snap, plan)
                        if plan.reverted is not None:
                            done = self._revert_outcome(snap, plan, caller, message)
                            if done is not None:
                                return done
                            continue
                        if not self._changed(snap, plan):
                            unchanged: Result = {
                                "path": _clean(plan.target),
                                "revision": snap.oid(plan.target),
                                "changed": False,
                                "answered_from": snap.commit,
                                "also_changed": [],
                                "note": "nothing would change, so no commit was made",
                                **plan.extra,
                            }
                            return unchanged, [], 0, None
                        commit, oids = self._commit(snap, plan, caller, message)
                        if self._push(commit):
                            paths = list(plan.files)
                            result: Result = {
                                "path": _clean(plan.target),
                                "revision": oids[plan.target],
                                "commit": commit,
                                "changed": True,
                                "also_changed": [_clean(p) for p in plan.also_changed],
                                **plan.extra,
                            }
                            return result, paths, len(paths), commit
                    raise VaultError(
                        "push_conflict",
                        {
                            "reason": "the branch moved during both attempts",
                            "branch": self.settings.branch,
                        },
                    )
                except BaseException:
                    self._reset_quietly()
                    raise

        return self._call(caller, tool, body, dry_run=dry_run)


def _lines(text: str) -> list[str]:
    """`text` split after each newline only (a lone carriage return is not a line break)."""
    parts = text.split("\n")
    last = parts.pop()
    return [f"{p}\n" for p in parts] + ([last] if last else [])


def _unified(path: str, old_path: str, old: str, new: str) -> str:
    """A unified diff keeping each line's own ending, so a CRLF note diffs faithfully."""
    lines = difflib.unified_diff(
        _lines(old),
        _lines(new),
        fromfile=f"a/{old_path}",
        tofile=f"b/{path}",
    )
    return "".join(
        line if line.endswith("\n") else f"{line}\n\\ No newline at end of file\n"
        for line in lines
    )


def _respell(snap: Snapshot, folder: str) -> str:
    """`folder` with each component spelled as an existing equivalent folder spells it."""
    if not folder:
        return folder
    parts = folder.split("/")
    out: list[str] = []
    for part in parts:
        existing = snap.dirs.get(key("/".join([*out, part])))
        out.append(existing.split("/")[-1] if existing else part)
    return "/".join(out)


def _as_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    return str(value)


def _field_matches(fm: Mapping[str, Any], name: str, wanted: Any) -> bool:
    if name not in fm:
        return False
    value = fm[name]
    if isinstance(value, list):
        return any(_as_text(item) == _as_text(wanted) for item in value)
    return _as_text(value) == _as_text(wanted)


def _page(items: list[dict[str, Any]], limit: int, page: int, cap: int) -> list[dict[str, Any]]:
    size = max(1, min(int(limit), cap))
    start = (max(1, int(page)) - 1) * size
    return items[start : start + size]
