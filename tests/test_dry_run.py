"""dry_run on every write tool: the real call minus the commit and the push."""

from __future__ import annotations

import inspect
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from obsidian_git_mcp.errors import VaultError
from obsidian_git_mcp.server import ARCHIVE_TOOL, READ_TOOLS, WRITE_TOOLS
from obsidian_git_mcp.service import AUDIT_LOGGER, VaultService
from tests.conftest import (
    GUARD_WORD,
    OWNER,
    OWNER_EMAIL,
    READER,
    SEED,
    FakeRefusals,
    FakeTokens,
    Remote,
    git,
    make_settings,
)
from tests.test_audit import app_for, mcp_session

if TYPE_CHECKING:
    from obsidian_git_mcp.config import Settings
    from tests.conftest import AccessKeys


def blob(remote: Remote, path: str) -> str:
    return git(remote.bare, "rev-parse", f"{remote.branch}:{path}").strip()


def untouched(service: VaultService, remote: Remote, tip: str) -> None:
    """The clone is as the call's fetch and reset left it, and the remote has not moved."""
    work = service.settings.workdir
    assert remote.head() == tip
    assert git(Path(work), "rev-parse", "HEAD").strip() == tip
    assert git(Path(work), "status", "--porcelain", "--ignored") == ""


def logged_audit(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    return [json.loads(r.getMessage()) for r in caplog.records if r.name == AUDIT_LOGGER]


MOVE = "move_note"


def link_note_texts(count: int) -> dict[str, str]:
    """`count` notes that each link to ideas/Beta, with a long body so each diff is big."""
    filler = "".join(f"line {i} see [[ideas/Beta]] here\n" for i in range(400))
    return {f"many/N{i:02}.md": f"# N{i}\n\n{filler}" for i in range(count)}


# --- VAULT-DRY-001/002: nothing written, a full description returned -------------------------


# @spec VAULT-DRY-001, VAULT-DRY-002
def test_create_note_dry_run_diffs_against_empty_and_writes_nothing(
    service: VaultService, remote: Remote
) -> None:
    tip = remote.head()
    res = service.create_note(OWNER, "ideas/New.md", "# New\n", {"a": 1}, dry_run=True)
    assert res["dry_run"] is True
    assert res["changed"] is True
    assert res["path"] == "ideas/New.md"
    assert res["revision"] is None
    assert res["answered_from"] == tip
    assert res["also_changed"] == []
    assert res["verdict"] == {"guard": "ok", "size": "ok"}
    assert "commit" not in res
    (entry,) = res["files"]
    assert entry["path"] == "ideas/New.md"
    assert entry["action"] == "create"
    assert entry["diff"].startswith("--- a/ideas/New.md\n+++ b/ideas/New.md\n")
    assert "+# New\n" in entry["diff"]
    untouched(service, remote, tip)
    assert remote.show("ideas/New.md") is None


# @spec VAULT-DRY-001, VAULT-DRY-002
def test_edit_note_dry_run_with_fields_only(service: VaultService, remote: Remote) -> None:
    tip = remote.head()
    rev = blob(remote, "notes/Gamma.md")
    res = service.edit_note(OWNER, "notes/Gamma.md", rev, fields={"status": "done"}, dry_run=True)
    assert res["revision"] == rev
    (entry,) = res["files"]
    assert entry["action"] == "change"
    assert "-status: reference\n" in entry["diff"]
    assert "+status: done\n" in entry["diff"]
    untouched(service, remote, tip)


# @spec VAULT-DRY-002
def test_append_under_a_heading_and_replace_in_note(service: VaultService, remote: Remote) -> None:
    tip = remote.head()
    res = service.append_to_note(
        OWNER, "ideas/Beta.md", "added line", under_heading="Notes", dry_run=True
    )
    assert "+added line\n" in res["files"][0]["diff"]
    rev = blob(remote, "ideas/Beta.md")
    res = service.replace_in_note(OWNER, "ideas/Beta.md", rev, "Intro.", "Opening.", dry_run=True)
    assert "-Intro.\n" in res["files"][0]["diff"]
    assert "+Opening.\n" in res["files"][0]["diff"]
    untouched(service, remote, tip)


# @spec VAULT-DRY-002
def test_move_note_dry_run_lists_rewritten_notes_with_diffs(
    service: VaultService, remote: Remote
) -> None:
    tip = remote.head()
    res = service.move_note(
        OWNER, "ideas/Beta.md", blob(remote, "ideas/Beta.md"), "elsewhere/Beta2.md", dry_run=True
    )
    assert res["path"] == "elsewhere/Beta2.md"
    assert res["revision"] == blob(remote, "ideas/Beta.md")
    assert res["also_changed"]
    assert "ambiguous_links" in res
    by_path = {f["path"]: f for f in res["files"]}
    assert [f["path"] for f in res["files"]] == sorted(by_path)
    assert by_path["ideas/Beta.md"]["action"] == "rename"
    assert by_path["ideas/Beta.md"]["renamed_to"] == "elsewhere/Beta2.md"
    dest = by_path["elsewhere/Beta2.md"]
    assert dest["action"] == "rename"
    assert dest["renamed_from"] == "ideas/Beta.md"
    assert dest["diff"] == ""  # a pure rename: no real edit shows
    for other in res["also_changed"]:
        assert by_path[other]["action"] == "change"
        assert by_path[other]["diff"]
    untouched(service, remote, tip)


# @spec VAULT-DRY-002
def test_move_note_dry_run_matches_the_real_call(service: VaultService, remote: Remote) -> None:
    rev = blob(remote, "ideas/Beta.md")
    dry = service.move_note(OWNER, "ideas/Beta.md", rev, "elsewhere/Beta2.md", dry_run=True)
    real = service.move_note(OWNER, "ideas/Beta.md", rev, "elsewhere/Beta2.md")
    assert dry["also_changed"] == real["also_changed"]
    assert dry["revision"] == rev
    assert dry["path"] == real["path"]
    assert blob(remote, "elsewhere/Beta2.md") == real["revision"]


# @spec VAULT-DRY-002, VAULT-WRITE-002
def test_move_to_the_same_path_would_change_nothing(service: VaultService, remote: Remote) -> None:
    tip = remote.head()
    res = service.move_note(
        OWNER, "ideas/Beta.md", blob(remote, "ideas/Beta.md"), "ideas/Beta.md", dry_run=True
    )
    assert res["dry_run"] is True
    assert res["changed"] is False
    assert res["files"] == []
    assert res["note"] == "nothing would change, so no commit was made"
    assert res["verdict"] == {"guard": "ok", "size": "ok"}
    untouched(service, remote, tip)


# @spec VAULT-DRY-002
def test_delete_note_dry_run_reports_the_trash_rename_and_dangling_links(
    service: VaultService, remote: Remote
) -> None:
    tip = remote.head()
    rev = blob(remote, "ideas/Beta.md")
    dry = service.delete_note(OWNER, "ideas/Beta.md", rev, dry_run=True)
    assert dry["dangling_links"] > 0
    paths = {f["path"]: f for f in dry["files"]}
    assert paths["ideas/Beta.md"]["action"] == "rename"
    assert paths[dry["path"]]["renamed_from"] == "ideas/Beta.md"
    untouched(service, remote, tip)
    real = service.delete_note(OWNER, "ideas/Beta.md", rev)
    assert real["dangling_links"] == dry["dangling_links"]
    assert real["path"] == dry["path"]


# @spec VAULT-DRY-002
def test_archive_note_dry_run_with_fields(service: VaultService, remote: Remote) -> None:
    tip = remote.head()
    res = service.archive_note(
        OWNER,
        "notes/Gamma.md",
        blob(remote, "notes/Gamma.md"),
        {"status": "archived"},
        dry_run=True,
    )
    assert res["path"] == "archive/notes/Gamma.md"
    dest = next(f for f in res["files"] if f["path"] == "archive/notes/Gamma.md")
    assert dest["action"] == "rename"
    assert "+status: archived\n" in dest["diff"]
    assert "-status: reference\n" in dest["diff"]
    untouched(service, remote, tip)


# @spec VAULT-DRY-002
def test_crlf_note_diffs_faithfully(service: VaultService, remote: Remote) -> None:
    remote.mac_commit({"crlf.md": "# T\r\nline one\r\nline two\r\n"})
    tip = remote.head()
    res = service.replace_in_note(
        OWNER, "crlf.md", blob(remote, "crlf.md"), "line one", "line 1", dry_run=True
    )
    diff = res["files"][0]["diff"]
    assert "-line one\r\n" in diff
    assert "+line 1\r\n" in diff
    untouched(service, remote, tip)


# @spec VAULT-DRY-002
def test_note_without_a_trailing_newline(service: VaultService, remote: Remote) -> None:
    remote.mac_commit({"bare.md": "no newline"})
    res = service.append_to_note(OWNER, "bare.md", "more", dry_run=True)
    assert "No newline at end of file" in res["files"][0]["diff"]


# @spec VAULT-DRY-002
def test_non_ascii_path(service: VaultService, remote: Remote) -> None:
    tip = remote.head()
    res = service.create_note(OWNER, "idées/Café ☕.md", "# Café\n", dry_run=True)
    assert res["path"] == "idées/Café ☕.md"
    assert res["files"][0]["path"] == "idées/Café ☕.md"
    assert "b/idées/Café ☕.md" in res["files"][0]["diff"]
    untouched(service, remote, tip)


# --- VAULT-DRY-003: caps ---------------------------------------------------------------------


# @spec VAULT-DRY-003
def test_one_diff_is_cut_at_8000_characters(service: VaultService, remote: Remote) -> None:
    res = service.create_note(OWNER, "ideas/Big.md", "x" * 20_000 + "\n", dry_run=True)
    (entry,) = res["files"]
    assert len(entry["diff"]) == 8_000
    assert entry["truncated"] is True


# @spec VAULT-DRY-003
def test_a_small_diff_is_not_marked_truncated(service: VaultService) -> None:
    res = service.create_note(OWNER, "ideas/Small.md", "x\n", dry_run=True)
    assert "truncated" not in res["files"][0]


# @spec VAULT-DRY-003
def test_all_diffs_are_cut_at_32000_and_no_entry_is_dropped(
    service: VaultService, remote: Remote
) -> None:
    remote.mac_commit(link_note_texts(8))
    res = service.move_note(
        OWNER, "ideas/Beta.md", blob(remote, "ideas/Beta.md"), "elsewhere/Beta2.md", dry_run=True
    )
    assert len(res["also_changed"]) >= 8
    changed = {f["path"] for f in res["files"]}
    assert set(res["also_changed"]) <= changed
    assert sum(len(f["diff"]) for f in res["files"]) <= 32_000
    assert all(len(f["diff"]) <= 8_000 for f in res["files"])
    cut = [f for f in res["files"] if f.get("truncated")]
    assert cut
    assert res["files"][-1]["diff"] == "" or res["files"][-1].get("truncated")


# --- VAULT-DRY-004: the same failures, the same order ----------------------------------------


def fail(call: Any, *args: Any, **kwargs: Any) -> VaultError:
    with pytest.raises(VaultError) as exc:
        call(*args, **kwargs)
    return exc.value


def same_failure(tool: Any, *args: Any, code: str, **kwargs: Any) -> VaultError:
    dry = fail(tool, *args, dry_run=True, **kwargs)
    real = fail(tool, *args, **kwargs)
    assert dry.code == real.code == code
    assert dry.detail == real.detail
    return dry


# @spec VAULT-DRY-004
def test_dry_run_fails_as_the_real_call_does(
    service: VaultService,
    remote: Remote,
    refusals: FakeRefusals,
    settings: Settings,
    tmp_path: Path,
) -> None:
    tip = remote.head()
    beta = blob(remote, "ideas/Beta.md")
    same_failure(
        service.edit_note, OWNER, "ideas/Beta.md", "0" * 40, body="x", code="stale_revision"
    )
    same_failure(
        service.create_note, OWNER, "ideas/New.md", f"{GUARD_WORD}\n", code="refused_guard"
    )
    same_failure(
        service.delete_note, OWNER, "README.md", blob(remote, "README.md"), code="refused_pinned"
    )
    same_failure(
        service.delete_note,
        OWNER,
        "ideas/Pinned.md",
        blob(remote, "ideas/Pinned.md"),
        code="refused_pinned",
    )
    same_failure(service.append_to_note, OWNER, "Nope.md", "x", code="not_found")
    same_failure(service.append_to_note, OWNER, "Twin", "x", code="ambiguous")
    same_failure(service.create_note, OWNER, "../escape.md", "x", code="confinement")
    same_failure(service.move_note, OWNER, "ideas/Beta.md", beta, "../out.md", code="confinement")
    untouched(service, remote, tip)

    refusals.unreadable.add("guards.yaml")
    same_failure(
        service.create_note, OWNER, "ideas/New.md", "x", code="refusal_source_unavailable"
    )
    refusals.unreadable.clear()

    small = VaultService(
        make_settings(remote, tmp_path / "small", size_cap_bytes=100),
        FakeTokens(),
        FakeRefusals(),
    )
    small.start()
    same_failure(small.create_note, OWNER, "ideas/New.md", "x" * 500, code="too_large")
    untouched(small, remote, tip)


# @spec VAULT-DRY-004
def test_a_dry_run_guard_refusal_names_lines_never_text(service: VaultService) -> None:
    err = fail(service.create_note, OWNER, "ideas/New.md", f"ok\n{GUARD_WORD}\n", dry_run=True)
    assert err.code == "refused_guard"
    assert GUARD_WORD not in repr(err.detail)


# --- VAULT-DRY-005: audit --------------------------------------------------------------------


# @spec VAULT-DRY-005
def test_dry_run_audit_line_and_no_diff_or_body_in_any_log(
    service: VaultService, remote: Remote, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    body = "distinctive-body-text-4417\n"
    service.create_note(OWNER, "ideas/New.md", body, {"fm": "distinctive-fm-5528"}, dry_run=True)
    fail(service.create_note, OWNER, "ideas/New2.md", f"{GUARD_WORD}\n", dry_run=True)
    ok, failed = logged_audit(caplog)
    assert ok["dry_run"] is True
    assert ok["commit"] is None
    assert ok["outcome"] == "ok"
    assert ok["email"] == OWNER_EMAIL
    assert failed["dry_run"] is True
    assert failed["commit"] is None
    assert failed["paths"] == []
    assert failed["outcome"] == "refused_guard"
    everything = "\n".join(r.getMessage() + repr(vars(r)) for r in caplog.records)
    assert "distinctive-body-text-4417" not in everything
    assert "distinctive-fm-5528" not in everything
    assert GUARD_WORD not in everything


# @spec VAULT-DRY-005
def test_real_call_audit_line_has_no_dry_run_key(
    service: VaultService, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    service.create_note(OWNER, "ideas/New.md", "x\n")
    (entry,) = logged_audit(caplog)
    assert "dry_run" not in entry
    assert entry["commit"]


# --- VAULT-DRY-006: no new tool, read tools untouched ----------------------------------------


# @spec VAULT-DRY-006
async def test_only_write_tools_take_dry_run(
    settings: Settings, service: VaultService, access_keys: AccessKeys
) -> None:
    app = app_for(settings, service, access_keys)
    async with mcp_session(app, access_keys.token(OWNER_EMAIL)) as session:
        tools = {t.name: t for t in (await session.list_tools()).tools}
    assert set(tools) == {*READ_TOOLS, *WRITE_TOOLS, ARCHIVE_TOOL}
    for name, tool in tools.items():
        has = "dry_run" in tool.input_schema["properties"]
        assert has is (name in {*WRITE_TOOLS, ARCHIVE_TOOL}), name

    app = app_for(settings, service, access_keys)
    async with mcp_session(app, access_keys.token(READER.email)) as session:
        reader_tools = {t.name for t in (await session.list_tools()).tools}
    assert reader_tools == set(READ_TOOLS)


# @spec VAULT-DRY-006
async def test_archive_tool_is_absent_without_an_archive_folder(
    remote: Remote, tmp_path: Path, access_keys: AccessKeys
) -> None:
    settings = make_settings(remote, tmp_path / "noarchive", archive_folder=None)
    svc = VaultService(settings, FakeTokens(), FakeRefusals())
    svc.start()
    app = app_for(settings, svc, access_keys)
    async with mcp_session(app, access_keys.token(OWNER_EMAIL)) as session:
        names = {t.name for t in (await session.list_tools()).tools}
    assert ARCHIVE_TOOL not in names
    assert set(WRITE_TOOLS) <= names


# @spec VAULT-DRY-006
async def test_dry_run_through_the_server_changes_nothing(
    settings: Settings, service: VaultService, remote: Remote, access_keys: AccessKeys
) -> None:
    tip = remote.head()
    app = app_for(settings, service, access_keys)
    async with mcp_session(app, access_keys.token(OWNER_EMAIL)) as session:
        result = await session.call_tool(
            "create_note", {"path": "ideas/New.md", "body": "# New\n", "dry_run": True}
        )
    assert not result.is_error
    assert result.structured_content["dry_run"] is True
    assert remote.head() == tip


def test_read_service_methods_take_no_dry_run() -> None:
    for name in ("search_notes", "read_note", "list_notes", "recent_changes", "note_history"):
        assert "dry_run" not in inspect.signature(getattr(VaultService, name)).parameters


# --- VAULT-DRY-007: the clone is left as the call's reset left it ----------------------------


# @spec VAULT-DRY-007
def test_a_read_after_dry_runs_sees_only_committed_content(
    service: VaultService, remote: Remote
) -> None:
    tip = remote.head()
    service.read_note(OWNER, "ideas/Beta.md")
    service.append_to_note(OWNER, "ideas/Beta.md", "dry text", dry_run=True)
    service.move_note(
        OWNER, "ideas/Beta.md", blob(remote, "ideas/Beta.md"), "x/Beta.md", dry_run=True
    )
    fail(service.append_to_note, OWNER, "ideas/Beta.md", GUARD_WORD, dry_run=True)
    untouched(service, remote, tip)
    res = service.read_note(OWNER, "ideas/Beta.md")
    assert "dry text" not in json.dumps(res)
    assert not (Path(service.settings.workdir) / "x").exists()
    assert SEED["ideas/Beta.md"].split("\n")[0] in json.dumps(res)


# @spec VAULT-DRY-002
def test_diff_keeps_unicode_as_committed_and_survives_invalid_bytes(
    service: VaultService, remote: Remote
) -> None:
    nfd = "café\n"  # decomposed: must not be normalised in the diff
    remote.mac_commit({"uni.md": nfd})
    tip = remote.head()
    res = service.append_to_note(OWNER, "uni.md", "more", dry_run=True)
    assert res["files"][0]["diff"].count("café") == 1
    (remote.mac / "raw.md").write_bytes(b"bad \xff byte\n")
    git(remote.mac, "add", "raw.md")
    git(remote.mac, "commit", "-q", "-m", "raw")
    git(remote.mac, "push", "-q", "origin", remote.branch)
    res = service.append_to_note(OWNER, "raw.md", "more", dry_run=True)
    json.dumps(res)  # a response must always serialise
    assert tip != remote.head()


# @spec VAULT-DRY-002
def test_dry_run_predicts_the_real_delete_and_archive(
    service: VaultService, remote: Remote
) -> None:
    rev = blob(remote, "notes/Gamma.md")
    dry = service.archive_note(OWNER, "notes/Gamma.md", rev, {"status": "x"}, dry_run=True)
    real = service.archive_note(OWNER, "notes/Gamma.md", rev, {"status": "x"})
    assert dry["path"] == real["path"]
    assert dry["also_changed"] == real["also_changed"]
    assert dry["revision"] == rev
    assert real["revision"] == blob(remote, real["path"])
    rev = blob(remote, "ideas/Beta.md")
    dry = service.delete_note(OWNER, "ideas/Beta.md", rev, dry_run=True)
    real = service.delete_note(OWNER, "ideas/Beta.md", rev)
    assert dry["also_changed"] == real["also_changed"]
    assert dry["revision"] == rev
    assert real["revision"] == blob(remote, real["path"])
