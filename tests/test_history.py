"""recent_changes and note_history: the vault's git log as tool results (VAULT-HIST-001..006)."""

from __future__ import annotations

import datetime
import json
import logging
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from obsidian_git_mcp.errors import VaultError
from obsidian_git_mcp.git import GitError, parse_log
from obsidian_git_mcp.server import READ_TOOLS, WRITE_TOOLS, build_app
from obsidian_git_mcp.service import VaultService
from tests.conftest import HOST, OWNER, OWNER_EMAIL, READER, READER_EMAIL, git, make_settings

if TYPE_CHECKING:
    from pathlib import Path

    from obsidian_git_mcp.config import Settings
    from tests.conftest import AccessKeys, Clock, FakeRefusals, FakeTokens, Remote

NEW_TOOLS = {"recent_changes", "note_history"}


def revision(service: VaultService, note: str) -> str:
    return str(service.read_note(OWNER, note)["revision"])


def changes(result: dict[str, Any]) -> list[dict[str, Any]]:
    return list(result["changes"])


# @spec VAULT-HIST-001, VAULT-HIST-004
def test_recent_changes_lists_a_write_with_its_caller_verb_paths_and_stat(
    service: VaultService,
) -> None:
    service.create_note(OWNER, "ideas/New.md", "one\ntwo\n")

    result = service.recent_changes(OWNER)

    newest = changes(result)[0]
    assert newest["caller"] == OWNER_EMAIL
    assert newest["verb"] == "create"
    assert newest["paths"] == ["ideas/New.md"]
    assert newest["stat"] == {"ideas/New.md": {"added": 2, "deleted": 0}}
    assert len(newest["commit"]) == 40
    assert newest["time"].endswith("Z")
    assert set(newest) == {"commit", "time", "caller", "verb", "paths", "stat"}
    assert result["commit"] == newest["commit"]


# @spec VAULT-HIST-001
def test_recent_changes_is_newest_first_and_never_carries_a_body(
    service: VaultService,
) -> None:
    service.create_note(OWNER, "ideas/New.md", "SECRET BODY")
    service.append_to_note(OWNER, "ideas/New.md", "MORE TEXT")

    result = service.recent_changes(OWNER)

    assert [c["verb"] for c in changes(result)[:2]] == ["append", "create"]
    assert "SECRET BODY" not in json.dumps(result)
    assert "MORE TEXT" not in json.dumps(result)


# @spec VAULT-HIST-004
def test_a_mac_commit_has_a_null_verb_and_its_caller_is_the_author_email(
    service: VaultService, remote: Remote
) -> None:
    remote.mac_commit({"notes/Mac.md": "from the mac\n"}, "mac edit")

    newest = changes(service.recent_changes(OWNER))[0]

    assert newest["verb"] is None
    assert newest["caller"] == "mac@example.com"
    assert newest["paths"] == ["notes/Mac.md"]


# @spec VAULT-HIST-001
def test_recent_changes_with_nothing_in_range_returns_an_empty_page(
    service: VaultService,
) -> None:
    result = service.recent_changes(
        OWNER, since=datetime.datetime(2999, 1, 1, tzinfo=datetime.UTC)
    )

    assert result["changes"] == []
    assert result["total"] == 0
    assert result["page"] == 1


# @spec VAULT-HIST-001
def test_since_keeps_only_commits_at_or_after_it(service: VaultService) -> None:
    service.create_note(OWNER, "ideas/New.md", "x\n")

    past = datetime.datetime(2000, 1, 1)  # naive: taken as UTC
    assert service.recent_changes(OWNER, since=past)["total"] == 2
    future = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=1)
    assert service.recent_changes(OWNER, since=future)["total"] == 0


# @spec VAULT-HIST-001
def test_caller_filter_narrows_to_one_caller(
    service: VaultService, remote: Remote, clock: Clock
) -> None:
    service.create_note(OWNER, "ideas/New.md", "x\n")
    remote.mac_commit({"notes/Mac.md": "m\n"})
    clock.advance(10_000)

    mine = service.recent_changes(OWNER, caller_filter=OWNER_EMAIL)
    mac = service.recent_changes(OWNER, caller_filter="MAC@example.com")

    assert [c["paths"] for c in changes(mine)] == [["ideas/New.md"]]
    assert [c["paths"] for c in changes(mac)] == [["notes/Mac.md"]]


# @spec VAULT-HIST-001
def test_folder_filter_narrows_commits_and_paths(service: VaultService, remote: Remote) -> None:
    remote.mac_commit({"ideas/A2.md": "a\n", "notes/N2.md": "n\n"})

    result = service.recent_changes(OWNER, folder="ideas")

    assert changes(result)[0]["paths"] == ["ideas/A2.md"]
    assert all(p.startswith("ideas/") for c in changes(result) for p in c["paths"])


# @spec VAULT-HIST-003
def test_a_commit_touching_only_invisible_paths_is_omitted(
    service: VaultService, remote: Remote
) -> None:
    before = service.recent_changes(OWNER)["total"]
    remote.mac_commit({"image.png": "x", ".hidden/More.md": "h\n", "ideas/.dot/N.md": "d\n"})

    result = service.recent_changes(OWNER)

    assert result["total"] == before


# @spec VAULT-HIST-003
def test_only_visible_paths_of_a_mixed_commit_are_shown(
    service: VaultService, remote: Remote
) -> None:
    remote.mac_commit({"notes/Seen.md": "s\n", "notes/skip.txt": "t\n", ".hidden/H.md": "h\n"})

    assert changes(service.recent_changes(OWNER))[0]["paths"] == ["notes/Seen.md"]


# @spec VAULT-HIST-003
def test_only_paths_inside_the_vault_subdirectory_are_shown(
    remote: Remote,
    tmp_path: Path,
    tokens: FakeTokens,
    refusals: FakeRefusals,
    clock: Clock,
) -> None:
    settings = make_settings(remote, tmp_path / "work", subdirectory="ideas")
    svc = VaultService(settings, tokens, refusals, clock=clock)
    svc.start()
    remote.mac_commit({"ideas/Inside.md": "i\n", "notes/Outside.md": "o\n"})
    remote.mac_commit({"notes/OnlyOutside.md": "o\n"})

    result = svc.recent_changes(OWNER)

    assert changes(result)[0]["paths"] == ["Inside.md"]
    assert all(not p.startswith("notes") for c in changes(result) for p in c["paths"])


# @spec VAULT-HIST-003
def test_a_deleted_note_shows_at_its_trash_path(service: VaultService) -> None:
    service.delete_note(OWNER, "notes/Gamma.md", revision(service, "notes/Gamma.md"))

    newest = changes(service.recent_changes(OWNER))[0]

    assert newest["verb"] == "delete"
    assert "trash/notes/Gamma.md" in newest["paths"]


# @spec VAULT-HIST-003, VAULT-TOOL-011
def test_a_configured_trash_folder_is_shown_too(
    remote: Remote,
    tmp_path: Path,
    tokens: FakeTokens,
    refusals: FakeRefusals,
    clock: Clock,
) -> None:
    settings = make_settings(remote, tmp_path / "work", trash_folder="bin")
    svc = VaultService(settings, tokens, refusals, clock=clock)
    svc.start()
    svc.delete_note(OWNER, "notes/Gamma.md", revision(svc, "notes/Gamma.md"))

    assert "bin/notes/Gamma.md" in changes(svc.recent_changes(OWNER))[0]["paths"]


# @spec VAULT-HIST-005
def test_limit_defaults_to_50_and_is_capped_at_200(service: VaultService, remote: Remote) -> None:
    git(remote.mac, "pull", "--rebase", "-q")
    for i in range(210):
        (remote.mac / "bulk.md").write_text(f"{i}\n")
        git(remote.mac, "add", "bulk.md")
        git(remote.mac, "commit", "-q", "-m", f"bulk {i}")
    git(remote.mac, "push", "-q", "origin", remote.branch)

    default = service.recent_changes(OWNER)
    capped = service.recent_changes(OWNER, limit=5000)

    assert len(changes(default)) == 50
    assert len(changes(capped)) == 200
    assert default["total"] == capped["total"] == 211


# @spec VAULT-HIST-005
def test_pages_walk_the_entries_and_a_page_past_the_end_is_empty(
    service: VaultService,
) -> None:
    for name in ("A", "B", "C"):
        service.create_note(OWNER, f"ideas/{name}1.md", "x\n")

    first = service.recent_changes(OWNER, limit=2, page=1)
    second = service.recent_changes(OWNER, limit=2, page=2)
    beyond = service.recent_changes(OWNER, limit=2, page=99)

    assert [len(changes(r)) for r in (first, second)] == [2, 2]
    assert first["total"] == second["total"] == beyond["total"] == 4
    assert (first["page"], second["page"], beyond["page"]) == (1, 2, 99)
    assert beyond["changes"] == []
    assert not {c["commit"] for c in changes(first)} & {c["commit"] for c in changes(second)}


# @spec VAULT-HIST-002
def test_note_history_lists_the_commits_that_touched_the_note(service: VaultService) -> None:
    service.append_to_note(OWNER, "ideas/Beta.md", "more\n")
    service.create_note(OWNER, "ideas/Other.md", "x\n")
    service.append_to_note(OWNER, "ideas/Beta.md", "again\n")

    result = service.note_history(OWNER, "Beta")

    assert result["path"] == "ideas/Beta.md"
    assert [c["verb"] for c in changes(result)] == ["append", "append", None]
    assert result["total"] == 3
    assert result["page"] == 1
    assert all(c["caller"] for c in changes(result))


# @spec VAULT-HIST-002
def test_note_history_follows_a_rename(service: VaultService) -> None:
    service.move_note(OWNER, "ideas/Beta.md", revision(service, "ideas/Beta.md"), "ideas/Gone.md")

    result = service.note_history(OWNER, "ideas/Gone.md")

    assert [c["verb"] for c in changes(result)] == ["move", None]
    assert "ideas/Gone.md" in changes(result)[0]["paths"]
    assert changes(result)[-1]["paths"] == ["ideas/Beta.md"]


# @spec VAULT-HIST-002, VAULT-NAME-004
def test_note_history_of_an_ambiguous_name_fails_listing_the_paths(
    service: VaultService,
) -> None:
    with pytest.raises(VaultError) as raised:
        service.note_history(OWNER, "Twin")

    assert raised.value.code == "ambiguous"
    assert set(raised.value.detail["candidates"]) == {"ideas/Twin.md", "notes/Twin.md"}


# @spec VAULT-HIST-002, VAULT-NAME-003
def test_note_history_of_a_missing_note_is_not_found(service: VaultService) -> None:
    with pytest.raises(VaultError) as raised:
        service.note_history(OWNER, "Nowhere")

    assert raised.value.code == "not_found"


# @spec VAULT-HIST-002, VAULT-HIST-005
def test_note_history_pages_like_recent_changes(service: VaultService) -> None:
    for i in range(3):
        service.append_to_note(OWNER, "ideas/Beta.md", f"{i}\n")

    result = service.note_history(OWNER, "Beta", limit=2, page=2)

    assert len(changes(result)) == 2
    assert result["total"] == 4
    assert result["page"] == 2


# @spec VAULT-REFUSE-010
def test_both_tools_are_served_while_a_refusal_source_is_down(
    service: VaultService, refusals: FakeRefusals
) -> None:
    refusals.unreadable.update(refusals.text)
    with pytest.raises(VaultError) as raised:
        service.create_note(OWNER, "ideas/New.md", "x\n")
    assert raised.value.code == "refusal_source_unavailable"

    assert service.recent_changes(OWNER)["total"] >= 1
    assert service.note_history(OWNER, "Beta")["total"] >= 1


# @spec VAULT-HIST-006, VAULT-AUDIT-002
def test_no_filter_value_or_commit_text_reaches_a_log_line(
    service: VaultService, remote: Remote, caplog: pytest.LogCaptureFixture
) -> None:
    remote.mac_commit({"notes/Mac.md": "m\n"}, "COMMITTEXT-9137")
    caplog.set_level(logging.DEBUG)

    service.recent_changes(
        OWNER,
        since=datetime.datetime(2000, 1, 1),
        caller_filter="FILTERCALLER-5521@example.com",
        folder="FILTERFOLDER-7740",
    )
    service.recent_changes(OWNER, caller_filter="mac@example.com")
    service.note_history(OWNER, "Gamma")

    text = caplog.text
    assert "recent_changes" in text and "note_history" in text
    for secret in ("COMMITTEXT-9137", "FILTERCALLER-5521", "FILTERFOLDER-7740", "2000-01-01"):
        assert secret not in text
    audit = [json.loads(r.getMessage()) for r in caplog.records if r.name.endswith("audit")]
    mine = [e for e in audit if e["tool"] in NEW_TOOLS]
    assert [e["tool"] for e in mine] == ["recent_changes", "recent_changes", "note_history"]
    assert [e["count"] for e in mine] == [0, 1, 1]


async def tools_for(
    settings: Settings, service: VaultService, access_keys: AccessKeys, email: str
) -> set[str]:
    app = build_app(settings, service, access_transport=access_keys.transport())
    headers = {"Cf-Access-Jwt-Assertion": access_keys.token(email)}
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url=f"https://{HOST}", headers=headers
        ) as http,
        Client(
            streamable_http_client(f"https://{HOST}/mcp", http_client=http), mode="legacy"
        ) as client,
    ):
        return {tool.name for tool in (await client.list_tools()).tools}


# @spec VAULT-ID-002
async def test_a_read_caller_and_a_write_caller_both_see_both_tools(
    settings: Settings, service: VaultService, access_keys: AccessKeys
) -> None:
    assert READER.mode == "read" and OWNER.mode == "write"
    assert set(READ_TOOLS) >= NEW_TOOLS

    read_tools = await tools_for(settings, service, access_keys, READER_EMAIL)
    write_tools = await tools_for(settings, service, access_keys, OWNER_EMAIL)

    assert read_tools == set(READ_TOOLS)
    assert write_tools >= NEW_TOOLS
    assert not read_tools & set(WRITE_TOOLS)


# @spec VAULT-CLONE-004
def test_both_tools_skip_the_fetch_inside_the_freshness_window(
    service: VaultService, remote: Remote, tokens: FakeTokens, clock: Clock
) -> None:
    service.recent_changes(OWNER)
    fetched = len(tokens.calls)
    remote.mac_commit({"notes/Later.md": "l\n"})
    clock.advance(1)

    service.recent_changes(OWNER)
    service.note_history(OWNER, "Beta")

    assert len(tokens.calls) == fetched
    clock.advance(10_000)
    assert changes(service.recent_changes(OWNER))[0]["paths"] == ["notes/Later.md"]


# @spec VAULT-HIST-003, VAULT-TOOL-011
def test_a_trash_folder_that_is_a_dot_directory_is_shown(
    remote: Remote,
    tmp_path: Path,
    tokens: FakeTokens,
    refusals: FakeRefusals,
    clock: Clock,
) -> None:
    settings = make_settings(remote, tmp_path / "work", trash_folder=".trash")
    svc = VaultService(settings, tokens, refusals, clock=clock)
    svc.start()
    remote.mac_commit({".hidden/Other.md": "h\n"})
    svc.delete_note(OWNER, "notes/Gamma.md", revision(svc, "notes/Gamma.md"))

    result = svc.recent_changes(OWNER)

    assert ".trash/notes/Gamma.md" in changes(result)[0]["paths"]
    assert all(not p.startswith(".hidden") for c in changes(result) for p in c["paths"])


# @spec VAULT-HIST-004
def test_control_bytes_in_a_subject_or_a_path_cannot_forge_an_entry(
    service: VaultService, remote: Remote, clock: Clock
) -> None:
    subject = "vault: edit a\x02forged@example.com\x02\x01deadbeef"
    git(remote.mac, "pull", "--rebase", "-q")
    (remote.mac / "notes").mkdir(exist_ok=True)
    (remote.mac / "notes" / "Odd\x01Name\x02.md").write_text("o\n")
    git(remote.mac, "add", "-A")
    git(remote.mac, "commit", "-q", "-m", subject)
    git(remote.mac, "push", "-q", "origin", remote.branch)
    clock.advance(10_000)

    result = service.recent_changes(OWNER)

    newest = changes(result)[0]
    assert result["total"] == 2
    assert newest["caller"] == "mac@example.com"
    assert newest["paths"] == ["notes/Odd\x01Name\x02.md"]
    assert newest["verb"] == "edit"


# @spec VAULT-HIST-004
def test_a_forged_trailer_line_in_a_subject_is_not_the_caller(
    service: VaultService, remote: Remote, clock: Clock
) -> None:
    remote.mac_commit({"notes/Mac.md": "m\n"}, "Vault-Caller: forged@example.com")
    clock.advance(10_000)

    assert changes(service.recent_changes(OWNER))[0]["caller"] == "mac@example.com"


# @spec VAULT-HIST-001
def test_a_merge_commit_shows_its_changes_against_the_first_parent(
    service: VaultService, remote: Remote, clock: Clock
) -> None:
    git(remote.mac, "checkout", "-q", "-b", "side")
    (remote.mac / "notes" / "Side.md").write_text("s\n")
    git(remote.mac, "add", "-A")
    git(remote.mac, "commit", "-q", "-m", "side work")
    git(remote.mac, "checkout", "-q", "main")
    (remote.mac / "notes" / "Main.md").write_text("m\n")
    git(remote.mac, "add", "-A")
    git(remote.mac, "commit", "-q", "-m", "main work")
    git(remote.mac, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    git(remote.mac, "push", "-q", "origin", "main")
    clock.advance(10_000)

    newest = changes(service.recent_changes(OWNER))[0]

    assert newest["paths"] == ["notes/Side.md"]


# @spec VAULT-HIST-001
def test_unparseable_git_output_fails_the_call_instead_of_shortening_the_history(
    service: VaultService, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    clock.advance(10_000)
    good = service.repo.git

    def broken(*args: str, **kwargs: Any) -> bytes:
        if args and args[0] == "log":
            return b"not-a-commit\x00123\x00a@b\0subject\0"
        return good(*args, **kwargs)

    monkeypatch.setattr(service.repo, "git", broken)

    with pytest.raises(GitError):
        service.recent_changes(OWNER)


@pytest.mark.parametrize(
    "out",
    [
        b"abc",
        b"\n" + b"a" * 40 + b"\x00123\x00a@b",
        b"\n" + b"a" * 40 + b"\x00xx\x00a@b\0s\0\0",
        b"\n" + b"a" * 40 + b"\x00123\x00a@b\0s\0\x00\n1\t0\t\x00only-old",
    ],
)
def test_parse_log_rejects_malformed_output(out: bytes) -> None:
    with pytest.raises(GitError):
        parse_log(out)


def test_parse_log_reads_renames_binary_files_and_commits_without_changes() -> None:
    h1, h2 = "a" * 40, "b" * 40
    out = (
        f"{h1}\x00100\x00a@b\x00subject\x00Me <m@x>\n\x00\n-\t-\tbin.md\x00"
        "\n1\t2\t\x00old.md\x00new.md\x00"
        f"\n{h2}\x00200\x00c@d\x00empty\x00\x00"
    ).encode()

    first, second = parse_log(out)

    assert [(c.path, c.added, c.deleted, c.renamed_from) for c in first.changes] == [
        ("bin.md", None, None, None),
        ("new.md", 1, 2, "old.md"),
    ]
    assert first.trailer_caller == "Me <m@x>"
    assert second.changes == ()
    assert (second.commit, second.time, second.trailer_caller) == (h2, 200, None)


# @spec VAULT-HIST-005
@pytest.mark.parametrize(("limit", "page"), [(0, 1), (-5, 1), (50, 0), (50, -3)])
def test_a_limit_or_page_below_one_is_treated_as_one(
    service: VaultService, limit: int, page: int
) -> None:
    service.create_note(OWNER, "ideas/New.md", "x\n")

    result = service.recent_changes(OWNER, limit=limit, page=page)

    assert result["page"] == 1
    assert len(changes(result)) == (1 if limit < 1 else 2)
    assert result["total"] == 2
