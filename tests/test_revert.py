"""revert_change: one new commit undoing one commit the server made, through the same guards."""

from __future__ import annotations

import logging
import subprocess
from typing import TYPE_CHECKING, Any

import pytest

from obsidian_git_mcp.errors import VaultError
from obsidian_git_mcp.git import GitError, _parse_diff_tree
from obsidian_git_mcp.server import offered_tools
from obsidian_git_mcp.service import VaultService
from tests.conftest import (
    GUARD_WORD,
    OWNER,
    OWNER_EMAIL,
    SEED,
    FakeRefusals,
    FakeTokens,
    Remote,
    git,
    make_settings,
)
from tests.test_dry_run import link_note_texts, logged_audit, untouched

if TYPE_CHECKING:
    from pathlib import Path

    from obsidian_git_mcp.config import Settings
    from tests.conftest import Clock


def rev(service: VaultService, note: str) -> str:
    return str(service.read_note(OWNER, note)["revision"])


def edit(service: VaultService, note: str, body: str) -> str:
    return str(service.edit_note(OWNER, note, rev(service, note), body=body)["commit"])


def forge(remote: Remote, files: dict[str, str | None], verb: str = "edit") -> str:
    """A commit that looks like the server's (subject and trailer) but is made by someone else."""
    message = f"vault: {verb} forged\n\nVault-Caller: {OWNER_EMAIL}\n"
    return remote.mac_commit(files, message)


def fails(service: VaultService, commit: str, code: str, **kwargs: Any) -> VaultError:
    with pytest.raises(VaultError) as exc:
        service.revert_change(OWNER, commit, **kwargs)
    assert exc.value.code == code
    return exc.value


# @spec VAULT-TOOL-016, VAULT-REVERT-003
def test_reverts_an_edit(service: VaultService, remote: Remote) -> None:
    commit = edit(service, "ideas/Beta.md", "# Beta\n\nChanged.\n")
    assert remote.show("ideas/Beta.md") == "# Beta\n\nChanged.\n"
    before = remote.commits()

    result = service.revert_change(OWNER, commit)

    assert remote.show("ideas/Beta.md") == SEED["ideas/Beta.md"]
    assert remote.commits() == before + 1
    assert remote.head() == result["commit"]
    assert result["reverted"] == commit
    assert result["changed"] is True
    assert result["paths"] == ["ideas/Beta.md"]
    assert result["answered_from"] == commit
    assert "path" not in result
    assert "revision" not in result


# @spec VAULT-TOOL-016
def test_reverting_a_move_brings_the_link_rewrites_back(
    service: VaultService, remote: Remote
) -> None:
    moved = service.move_note(OWNER, "ideas/Beta.md", rev(service, "ideas/Beta.md"), "ideas/B2.md")
    assert moved["also_changed"]
    commit = str(moved["commit"])

    result = service.revert_change(OWNER, commit)

    for path in ("ideas/Beta.md", "ideas/Alpha.md", "notes/Gamma.md"):
        assert remote.show(path) == SEED[path]
    assert remote.show("ideas/B2.md") is None
    assert sorted(result["paths"]) == sorted(
        ["ideas/Beta.md", "ideas/B2.md", *moved["also_changed"]]
    )


# @spec VAULT-TOOL-016
def test_reverting_a_delete_returns_the_note_from_the_trash(
    service: VaultService, remote: Remote
) -> None:
    deleted = service.delete_note(OWNER, "notes/Gamma.md", rev(service, "notes/Gamma.md"))
    assert remote.show("notes/Gamma.md") is None

    service.revert_change(OWNER, str(deleted["commit"]))

    assert remote.show("notes/Gamma.md") == SEED["notes/Gamma.md"]
    assert not any(p.endswith("Gamma.md") and p != "notes/Gamma.md" for p in remote.files())


# @spec VAULT-TOOL-016
def test_reverting_a_create_removes_the_note(service: VaultService, remote: Remote) -> None:
    created = service.create_note(OWNER, "ideas/New.md", "# New\n")
    assert remote.show("ideas/New.md") == "# New\n"

    service.revert_change(OWNER, str(created["commit"]))

    assert "ideas/New.md" not in remote.files()


# @spec VAULT-REVERT-003, VAULT-REVERT-004, VAULT-ID-003, VAULT-WRITE-001
def test_the_revert_commit_has_the_caller_and_shows_as_a_revert(
    service: VaultService, remote: Remote
) -> None:
    commit = edit(service, "ideas/Beta.md", "# Beta\n")

    result = service.revert_change(OWNER, commit)

    last = remote.last_commit()
    assert last["author_email"] == OWNER.author_email
    assert last["author_name"] == OWNER.author_name
    assert last["message"].startswith(f"vault: revert {commit[:7]}\n")
    assert f"Vault-Caller: {OWNER_EMAIL}" in last["message"]
    assert "Beta" not in last["message"].split("Vault-Caller")[0].split("\n", 1)[0]
    newest = service.recent_changes(OWNER)["changes"][0]
    assert newest["commit"] == result["commit"]
    assert newest["verb"] == "revert"
    assert newest["caller"] == OWNER_EMAIL
    history = service.note_history(OWNER, "ideas/Beta.md")["changes"][0]
    assert history["verb"] == "revert"


# @spec VAULT-REVERT-001
def test_a_revert_can_itself_be_reverted(service: VaultService, remote: Remote) -> None:
    commit = edit(service, "ideas/Beta.md", "# Beta\n\nChanged.\n")
    first = service.revert_change(OWNER, commit)

    service.revert_change(OWNER, str(first["commit"]))

    assert remote.show("ideas/Beta.md") == "# Beta\n\nChanged.\n"


# @spec VAULT-TOOL-016
def test_a_full_id_and_an_unambiguous_prefix_both_resolve(
    service: VaultService, remote: Remote
) -> None:
    commit = edit(service, "ideas/Beta.md", "# Beta\n\nChanged.\n")
    service.revert_change(OWNER, commit.upper())  # case does not matter
    again = edit(service, "ideas/Beta.md", "# Beta\n\nAgain.\n")

    result = service.revert_change(OWNER, again[:10])

    assert result["reverted"] == again
    assert remote.show("ideas/Beta.md") == SEED["ideas/Beta.md"]


# @spec VAULT-REVERT-001
def test_an_unknown_or_malformed_commit_is_not_found(
    service: VaultService, remote: Remote
) -> None:
    tip = remote.head()
    for given in ("deadbeefdeadbeef", "abc", "--help", "HEAD", "", "zzzz"):
        fails(service, given, "not_found")
    assert remote.head() == tip


# @spec VAULT-REVERT-001
def test_a_commit_the_clone_holds_but_the_branch_lost_is_not_found(
    service: VaultService, remote: Remote
) -> None:
    commit = edit(service, "ideas/Beta.md", "# Beta\n\nChanged.\n")
    remote.force_push_rewrite()  # the amended tip replaces the server's commit

    fails(service, commit, "not_found")

    # the object is still in the clone, so it was the branch check that refused it
    assert service.repo.commit_candidates(commit[:10]) == [commit]


# @spec VAULT-REVERT-001, VAULT-ERR-002
def test_a_prefix_matching_two_commits_is_ambiguous(service: VaultService, remote: Remote) -> None:
    stream = "".join(
        f"commit refs/heads/main\ncommitter T <t@example.com> {1_700_000_000 + i} +0000\n"
        f"data 3\nc{i % 10}\n{'from refs/heads/main^0' + chr(10) if i == 0 else ''}\n"
        for i in range(2500)
    )
    subprocess.run(
        ["git", "fast-import", "--quiet"], cwd=remote.mac, input=stream.encode(), check=True
    )
    git(remote.mac, "push", "-q", "-f", "origin", "main")
    seen: dict[str, str] = {}
    prefix = ""
    for commit in git(remote.bare, "rev-list", "main").split():
        if commit[:4] in seen:
            prefix = commit[:4]
            break
        seen[commit[:4]] = commit
    assert prefix

    error = fails(service, prefix, "ambiguous")

    assert len(error.detail["candidates"]) >= 2


# @spec VAULT-REVERT-001
def test_a_commit_the_server_did_not_make_is_refused(
    service: VaultService, remote: Remote
) -> None:
    plain = remote.mac_commit({"ideas/Beta.md": "# Beta\n\nBy hand.\n"})
    tip = remote.head()

    fails(service, plain, "confinement")

    assert remote.head() == tip
    # a vault subject without the trailer is not the server's either
    untrailed = remote.mac_commit({"ideas/Beta.md": "# Beta\n\nAgain.\n"}, "vault: edit x\n")
    fails(service, untrailed, "confinement")


# @spec VAULT-REVERT-001
def test_a_merge_and_the_root_commit_are_refused(service: VaultService, remote: Remote) -> None:
    root = git(remote.bare, "rev-list", "--max-parents=0", "main").strip()
    fails(service, root, "confinement")
    message = f"vault: edit merged\n\nVault-Caller: {OWNER_EMAIL}\n"
    git(remote.mac, "checkout", "-q", "-b", "side")
    (remote.mac / "Side.md").write_text("# Side\n")
    git(remote.mac, "add", "Side.md")
    git(remote.mac, "commit", "-q", "-m", "side work")
    git(remote.mac, "checkout", "-q", "main")
    (remote.mac / "Main.md").write_text("# Main\n")
    git(remote.mac, "add", "Main.md")
    git(remote.mac, "commit", "-q", "-m", "main work")
    git(remote.mac, "merge", "-q", "--no-ff", "-m", message, "side")
    git(remote.mac, "push", "-q", "origin", "main")

    fails(service, remote.head(), "confinement")


# @spec VAULT-REVERT-001, VAULT-HIST-003
@pytest.mark.parametrize("path", ["data.txt", ".hidden/Secret.md", "ideas/pic.png"])
def test_a_commit_that_changed_a_path_history_would_not_show_is_refused(
    service: VaultService, remote: Remote, path: str
) -> None:
    commit = forge(remote, {path: "x\n", "ideas/Beta.md": "# Beta\n\nForged.\n"})

    fails(service, commit, "confinement")


# @spec VAULT-REVERT-001, VAULT-HIST-003
def test_a_commit_changing_a_path_outside_the_subdirectory_is_refused(
    remote: Remote,
    tmp_path: Path,
    tokens: FakeTokens,
    refusals: FakeRefusals,
    clock: Clock,
) -> None:
    settings = make_settings(remote, tmp_path / "sub", subdirectory="ideas")
    svc = VaultService(settings, tokens, refusals, clock=clock)
    svc.start()
    inside = forge(remote, {"ideas/Beta.md": "# Beta\n\nForged.\n"})
    outside = forge(remote, {"ideas/Alpha.md": "# A\n", "notes/Gamma.md": "# G\n"})
    none = forge(remote, {"notes/Twin.md": "# T\n"})

    fails(svc, outside, "confinement")
    fails(svc, none, "confinement")
    assert svc.revert_change(OWNER, inside)["paths"] == ["Beta.md"]


# @spec VAULT-REVERT-002
def test_a_later_commit_on_a_changed_path_is_stale(service: VaultService, remote: Remote) -> None:
    first = edit(service, "ideas/Beta.md", "# Beta\n\nOne.\n")
    second = edit(service, "ideas/Beta.md", "# Beta\n\nTwo.\n")
    tip = remote.head()

    error = fails(service, first, "stale_revision")

    assert error.detail["later_commits"] == [second]
    assert error.detail["paths"] == ["ideas/Beta.md"]
    assert remote.head() == tip
    # the latest commit has none after it, so it reverts
    service.revert_change(OWNER, second)


# @spec VAULT-REVERT-002
def test_a_later_commit_on_either_side_of_a_move_is_stale(
    service: VaultService, remote: Remote
) -> None:
    moved = service.move_note(OWNER, "ideas/Beta.md", rev(service, "ideas/Beta.md"), "ideas/B2.md")
    later = edit(service, "ideas/B2.md", "# Beta\n\nEdited after the move.\n")
    assert fails(service, str(moved["commit"]), "stale_revision").detail["later_commits"] == [
        later
    ]
    service.revert_change(OWNER, later)

    reborn = str(service.create_note(OWNER, "ideas/Beta.md", "# Reborn\n")["commit"])
    error = fails(service, str(moved["commit"]), "stale_revision")
    assert reborn in error.detail["later_commits"]
    assert "ideas/Beta.md" in error.detail["paths"]


def merge_side(remote: Remote, base: str, side: dict[str, str], resolved: dict[str, str]) -> str:
    """A merge on the Mac of a side branch forked at `base`; `resolved` sets the merged paths."""
    mac = remote.mac
    git(mac, "pull", "--rebase", "-q")
    git(mac, "checkout", "-q", "-b", "side", base)
    for path, text in side.items():
        (mac / path).write_text(text)
        git(mac, "add", path)
    git(mac, "commit", "-q", "-m", "side")
    git(mac, "checkout", "-q", remote.branch)
    git(mac, "merge", "-q", "-s", "ours", "--no-ff", "--no-commit", "side")
    for path, text in {**side, **resolved}.items():
        (mac / path).write_text(text)
        git(mac, "add", path)
    git(mac, "commit", "-q", "-m", "merge side")
    git(mac, "push", "-q", "origin", remote.branch)
    return remote.head()


def seed_commit(remote: Remote) -> str:
    return git(remote.bare, "rev-list", "--max-parents=0", remote.branch).strip()


# @spec VAULT-REVERT-002
def test_a_merge_that_kept_the_pre_commit_text_is_stale(
    service: VaultService, remote: Remote
) -> None:
    base = seed_commit(remote)
    commit = edit(service, "ideas/Beta.md", "# Beta\n\nChanged.\n")
    merge = merge_side(
        remote, base, {"Deep.md": "# Side\n"}, {"ideas/Beta.md": SEED["ideas/Beta.md"]}
    )

    error = fails(service, commit, "stale_revision")

    assert error.detail["later_commits"] == [merge]
    assert error.detail["paths"] == ["ideas/Beta.md"]
    assert remote.head() == merge


# @spec VAULT-REVERT-002
def test_the_merge_is_named_and_not_an_unrelated_commit_on_top_of_it(
    service: VaultService, remote: Remote
) -> None:
    base = seed_commit(remote)
    commit = edit(service, "ideas/Beta.md", "# Beta\n\nChanged.\n")
    merge = merge_side(
        remote, base, {"Deep.md": "# Side\n"}, {"ideas/Beta.md": SEED["ideas/Beta.md"]}
    )
    tip = remote.mac_commit({"Deep.md": "# On top\n"})

    error = fails(service, commit, "stale_revision")

    assert error.detail["later_commits"] == [merge]
    assert error.detail["paths"] == ["ideas/Beta.md"]
    assert remote.head() == tip


# @spec VAULT-REVERT-002
def test_a_merge_that_kept_an_older_text_does_not_lose_the_hand_edit(
    service: VaultService, remote: Remote
) -> None:
    base = seed_commit(remote)
    remote.mac_commit({"ideas/Beta.md": "# Beta\n\nBy hand.\n"})
    commit = edit(service, "ideas/Beta.md", "# Beta\n\nChanged.\n")
    merge = merge_side(
        remote, base, {"Deep.md": "# Side\n"}, {"ideas/Beta.md": SEED["ideas/Beta.md"]}
    )

    error = fails(service, commit, "stale_revision")

    assert error.detail["later_commits"] == [merge]
    assert remote.head() == merge
    assert remote.show("ideas/Beta.md") == SEED["ideas/Beta.md"]
    assert "By hand" not in (remote.show("ideas/Beta.md") or "")


# @spec VAULT-REVERT-002
def test_an_ordinary_merge_of_an_old_branch_is_not_stale(
    service: VaultService, remote: Remote
) -> None:
    base = seed_commit(remote)
    commit = edit(service, "ideas/Beta.md", "# Beta\n\nChanged.\n")
    merge_side(remote, base, {"Deep.md": "# Side\n"}, {})

    service.revert_change(OWNER, commit)

    assert remote.show("ideas/Beta.md") == SEED["ideas/Beta.md"]


# @spec VAULT-REVERT-002
def test_a_merge_conflict_resolved_to_the_commits_text_is_not_stale(
    service: VaultService, remote: Remote
) -> None:
    base = seed_commit(remote)
    text = "# Beta\n\nChanged.\n"
    commit = edit(service, "ideas/Beta.md", text)
    merge_side(remote, base, {"ideas/Beta.md": "# Beta\n\nSide.\n"}, {"ideas/Beta.md": text})

    service.revert_change(OWNER, commit)

    assert remote.show("ideas/Beta.md") == SEED["ideas/Beta.md"]


# @spec VAULT-REVERT-002
def test_a_change_back_to_the_commits_text_is_still_stale(
    service: VaultService, remote: Remote
) -> None:
    text = "# Beta\n\nChanged.\n"
    commit = edit(service, "ideas/Beta.md", text)
    middle = remote.mac_commit({"ideas/Beta.md": "# Beta\n\nElsewhere.\n"})
    last = remote.mac_commit({"ideas/Beta.md": text})

    error = fails(service, commit, "stale_revision")

    assert error.detail["later_commits"] == [last, middle]


# @spec VAULT-REVERT-002
def test_a_merge_edit_changed_back_by_a_merge_is_still_stale(
    service: VaultService, remote: Remote
) -> None:
    base = seed_commit(remote)
    text = "# Beta\n\nChanged.\n"
    commit = edit(service, "ideas/Beta.md", text)
    edited = merge_side(
        remote, base, {"Deep.md": "# Side\n"}, {"ideas/Beta.md": "# Beta\n\nIn the merge.\n"}
    )
    git(remote.mac, "branch", "-q", "-D", "side")
    restored = merge_side(remote, base, {"Deep.md": "# Again\n"}, {"ideas/Beta.md": text})

    error = fails(service, commit, "stale_revision")

    assert error.detail["later_commits"] == [restored, edited]
    assert error.detail["paths"] == ["ideas/Beta.md"]
    assert remote.head() == restored


# @spec VAULT-REVERT-002
def test_a_merge_changing_one_side_of_a_move_is_stale(
    service: VaultService, remote: Remote
) -> None:
    base = seed_commit(remote)
    moved = str(
        service.move_note(OWNER, "ideas/Beta.md", rev(service, "ideas/Beta.md"), "ideas/B2.md")[
            "commit"
        ]
    )
    merge = merge_side(remote, base, {"Deep.md": "# Side\n"}, {"ideas/Beta.md": "# Beta\n"})

    error = fails(service, moved, "stale_revision")

    assert error.detail["later_commits"] == [merge]
    assert "ideas/Beta.md" in error.detail["paths"]


# @spec VAULT-REVERT-002
def test_a_merge_changing_the_destination_of_a_move_is_stale(
    service: VaultService, remote: Remote
) -> None:
    base = seed_commit(remote)
    moved = str(
        service.move_note(OWNER, "ideas/Beta.md", rev(service, "ideas/Beta.md"), "ideas/B2.md")[
            "commit"
        ]
    )
    merge = merge_side(remote, base, {"Deep.md": "# Side\n"}, {"ideas/B2.md": "# Other\n"})

    error = fails(service, moved, "stale_revision")

    assert error.detail["later_commits"] == [merge]
    assert "ideas/B2.md" in error.detail["paths"]
    assert remote.head() == merge


# @spec VAULT-REVERT-002
def test_an_untouched_path_reverts(service: VaultService, remote: Remote) -> None:
    commit = edit(service, "ideas/Beta.md", "# Beta\n\nChanged.\n")
    remote.mac_commit({"Deep.md": "# Elsewhere\n"})

    result = service.revert_change(OWNER, commit)

    assert result["changed"] is True
    assert remote.show("ideas/Beta.md") == SEED["ideas/Beta.md"]


# @spec VAULT-REVERT-003, VAULT-REFUSE-006, VAULT-REFUSE-007
def test_a_revert_that_re_adds_guarded_text_is_refused_with_lines_only(
    service: VaultService, remote: Remote, caplog: pytest.LogCaptureFixture
) -> None:
    commit = edit(service, "notes/Legacy.md", "# Legacy\n")
    tip = remote.head()

    with caplog.at_level(logging.DEBUG):
        error = fails(service, commit, "refused_guard")

    assert error.detail["added_matches"] == 1
    assert error.detail["hits"] == [{"in": "content", "file": "notes/Legacy.md", "lines": [3]}]
    assert GUARD_WORD not in repr(error.detail)
    assert remote.head() == tip
    assert all(GUARD_WORD not in r.getMessage() for r in caplog.records)


# @spec VAULT-REVERT-003, VAULT-REFUSE-003, VAULT-REFUSE-004
def test_a_move_away_from_a_pinned_path_is_refused(service: VaultService, remote: Remote) -> None:
    text = SEED["ideas/Pinned.md"]
    commit = forge(remote, {"ideas/Pinned.md": None, "Elsewhere.md": text}, "move")

    fails(service, commit, "refused_pinned")


# @spec VAULT-REVERT-003, VAULT-REFUSE-003, VAULT-REFUSE-004
def test_a_move_onto_a_pinned_path_is_refused(service: VaultService, remote: Remote) -> None:
    remote.mac_commit({"ideas/Pinned.md": None})
    commit = forge(remote, {"Deep.md": None, "ideas/Pinned.md": "# New\n"}, "move")

    fails(service, commit, "refused_pinned")


# @spec VAULT-REVERT-003, VAULT-WRITE-008
def test_a_restore_over_the_size_cap_is_refused(
    remote: Remote,
    tmp_path: Path,
    tokens: FakeTokens,
    refusals: FakeRefusals,
    clock: Clock,
) -> None:
    settings = make_settings(remote, tmp_path / "small", size_cap_bytes=2_000)
    svc = VaultService(settings, tokens, refusals, clock=clock)
    svc.start()
    remote.mac_commit({"ideas/Big.md": "# Big\n" + "x" * 3_000 + "\n"})
    deleted = forge(remote, {"ideas/Big.md": None}, "delete")

    error = fails(svc, deleted, "too_large")

    assert error.detail["cap"] == 2_000


# @spec VAULT-DRY-001, VAULT-DRY-002, VAULT-DRY-003, VAULT-DRY-007, VAULT-REVERT-003
def test_a_dry_run_describes_the_revert_and_changes_nothing(
    service: VaultService, remote: Remote
) -> None:
    moved = service.move_note(OWNER, "ideas/Beta.md", rev(service, "ideas/Beta.md"), "ideas/B2.md")
    tip = remote.head()

    result = service.revert_change(OWNER, str(moved["commit"]), dry_run=True)

    untouched(service, remote, tip)
    assert result["dry_run"] is True
    assert result["changed"] is True
    assert result["also_changed"] == []
    assert result["verdict"] == {"guard": "ok", "size": "ok"}
    assert result["reverted"] == moved["commit"]
    assert "path" not in result and "revision" not in result
    actions = {f["path"]: f["action"] for f in result["files"]}
    assert actions["ideas/Beta.md"] == "create"
    assert actions["ideas/B2.md"] == "delete"
    assert actions["ideas/Alpha.md"] == "change"
    diff = next(f["diff"] for f in result["files"] if f["path"] == "ideas/Alpha.md")
    assert diff.startswith("--- a/ideas/Alpha.md")


# @spec VAULT-DRY-003, VAULT-REVERT-003
def test_a_revert_dry_run_cuts_one_diff_at_8000_characters(
    service: VaultService, remote: Remote
) -> None:
    created = service.create_note(OWNER, "ideas/Big.md", "x" * 20_000 + "\n")
    small = edit(service, "ideas/Beta.md", "# Beta\n\nSmall.\n")

    big = service.revert_change(OWNER, str(created["commit"]), dry_run=True)
    tiny = service.revert_change(OWNER, small, dry_run=True)

    (entry,) = big["files"]
    assert entry["action"] == "delete"
    assert len(entry["diff"]) == 8_000
    assert entry["truncated"] is True
    assert "truncated" not in tiny["files"][0]


# @spec VAULT-DRY-003, VAULT-REVERT-003
def test_a_revert_dry_run_cuts_all_diffs_at_32000_and_drops_no_file(
    service: VaultService, remote: Remote
) -> None:
    linking: dict[str, str | None] = dict(link_note_texts(8))
    remote.mac_commit(linking)
    moved = service.move_note(OWNER, "ideas/Beta.md", rev(service, "ideas/Beta.md"), "ideas/B2.md")
    assert len(moved["also_changed"]) >= 8

    result = service.revert_change(OWNER, str(moved["commit"]), dry_run=True)

    assert {f["path"] for f in result["files"]} == {
        "ideas/Beta.md",
        "ideas/B2.md",
        *moved["also_changed"],
    }
    assert sum(len(f["diff"]) for f in result["files"]) <= 32_000
    assert all(len(f["diff"]) <= 8_000 for f in result["files"])
    assert any(f.get("truncated") for f in result["files"])


# @spec VAULT-DRY-004, VAULT-DRY-007
def test_a_refused_dry_run_fails_the_same_way_and_leaves_the_clone_alone(
    service: VaultService, remote: Remote
) -> None:
    commit = edit(service, "notes/Legacy.md", "# Legacy\n")
    tip = remote.head()

    fails(service, commit, "refused_guard", dry_run=True)

    untouched(service, remote, tip)


# @spec VAULT-REVERT-001
def test_a_commit_that_changed_a_mode_is_refused(service: VaultService, remote: Remote) -> None:
    git(remote.mac, "pull", "-q", "--rebase")
    git(remote.mac, "update-index", "--chmod=+x", "ideas/Beta.md")
    git(remote.mac, "commit", "-q", "-m", f"vault: edit mode\n\nVault-Caller: {OWNER_EMAIL}\n")
    git(remote.mac, "push", "-q", "origin", "main")
    tip = remote.head()

    fails(service, tip, "confinement")

    assert remote.head() == tip


def make_executable(remote: Remote, path: str) -> None:
    git(remote.mac, "pull", "-q", "--rebase")
    git(remote.mac, "update-index", "--chmod=+x", path)
    git(remote.mac, "commit", "-q", "-m", "chmod by hand")
    git(remote.mac, "push", "-q", "origin", "main")


def mode_of(remote: Remote, path: str) -> str:
    return git(remote.bare, "ls-tree", remote.branch, "--", path).split()[0]


# @spec VAULT-TOOL-016, VAULT-REVERT-001
def test_an_edit_of_an_executable_note_can_be_reverted(
    service: VaultService, remote: Remote
) -> None:
    make_executable(remote, "ideas/Beta.md")
    commit = edit(service, "ideas/Beta.md", "# Beta\n\nChanged.\n")

    service.revert_change(OWNER, commit)

    assert remote.show("ideas/Beta.md") == SEED["ideas/Beta.md"]
    assert mode_of(remote, "ideas/Beta.md") == "100755"


# @spec VAULT-TOOL-016
def test_a_restored_executable_note_keeps_its_mode(service: VaultService, remote: Remote) -> None:
    make_executable(remote, "notes/Gamma.md")
    deleted = service.delete_note(OWNER, "notes/Gamma.md", rev(service, "notes/Gamma.md"))

    service.revert_change(OWNER, str(deleted["commit"]))

    assert remote.show("notes/Gamma.md") == SEED["notes/Gamma.md"]
    assert mode_of(remote, "notes/Gamma.md") == "100755"


# @spec VAULT-REVERT-003, VAULT-WRITE-007, VAULT-TOOL-016
def test_a_restore_under_what_is_now_a_file_is_refused(
    service: VaultService, remote: Remote
) -> None:
    service.create_note(OWNER, "ideas/fresh/x.md", "# X\n")
    deleted = service.delete_note(OWNER, "ideas/fresh/x.md", rev(service, "ideas/fresh/x.md"))
    remote.mac_commit({"ideas/fresh": "a plain file\n"}, "a file where the folder was")
    tip = remote.head()

    fails(service, str(deleted["commit"]), "confinement")
    fails(service, str(deleted["commit"]), "confinement", dry_run=True)

    untouched(service, remote, tip)
    assert remote.show("ideas/fresh") == "a plain file\n"


# @spec VAULT-REVERT-003, VAULT-WRITE-007, VAULT-TOOL-016
def test_a_restore_where_a_folder_now_is_is_refused(service: VaultService, remote: Remote) -> None:
    service.create_note(OWNER, "ideas/Q.md", "# Q\n")
    deleted = service.delete_note(OWNER, "ideas/Q.md", rev(service, "ideas/Q.md"))
    remote.mac_commit({"ideas/Q.md/inner.txt": "inside\n"}, "a folder where the note was")
    tip = remote.head()

    fails(service, str(deleted["commit"]), "confinement")

    untouched(service, remote, tip)
    assert remote.show("ideas/Q.md/inner.txt") == "inside\n"


# @spec VAULT-REVERT-003, VAULT-NAME-006
def test_a_restore_at_a_path_equivalent_to_a_note_is_refused(
    service: VaultService, remote: Remote
) -> None:
    deleted = service.delete_note(OWNER, "notes/Gamma.md", rev(service, "notes/Gamma.md"))
    service.create_note(OWNER, "notes/gamma.md", "# gamma\n")
    tip = remote.head()

    fails(service, str(deleted["commit"]), "confinement")

    untouched(service, remote, tip)
    assert "notes/Gamma.md" not in remote.files()


# @spec VAULT-REVERT-003, VAULT-NAME-006
def test_a_restore_into_a_folder_now_spelled_differently_is_refused(
    service: VaultService, remote: Remote
) -> None:
    service.create_note(OWNER, "ideas/fresh/x.md", "# X\n")
    deleted = service.delete_note(OWNER, "ideas/fresh/x.md", rev(service, "ideas/fresh/x.md"))
    service.create_note(OWNER, "ideas/FRESH/y.md", "# Y\n")
    tip = remote.head()

    fails(service, str(deleted["commit"]), "confinement")

    untouched(service, remote, tip)


# @spec VAULT-NAME-006, VAULT-WRITE-007
def test_create_and_move_still_refuse_a_taken_destination(
    service: VaultService, remote: Remote
) -> None:
    """The revert's free-path check is its own, so their shared guard has no exception."""
    tip = remote.head()
    beta = rev(service, "ideas/Beta.md")
    cases: list[tuple[Any, tuple[Any, ...], str | None]] = [
        (service.create_note, ("notes/gamma.md", "# g\n"), "notes/Gamma.md"),
        (service.create_note, ("Deep.md/x.md", "# x\n"), None),
        (service.move_note, ("ideas/Beta.md", beta, "notes/gamma.md"), "notes/Gamma.md"),
        (service.move_note, ("ideas/Beta.md", beta, "ideas/alpha.md"), "ideas/Alpha.md"),
        (service.move_note, ("ideas/Beta.md", beta, "Deep.md/Beta.md"), None),
    ]
    for call, args, existing in cases:
        with pytest.raises(VaultError) as exc:
            call(OWNER, *args)
        assert exc.value.code == "confinement"
        if existing is not None:
            assert exc.value.detail["existing"] == existing
        else:
            assert exc.value.detail["reason"] == "Deep.md is a file, not a folder"
    untouched(service, remote, tip)
    # a case-only move of the note itself is still allowed
    service.move_note(OWNER, "ideas/Beta.md", beta, "ideas/beta.md")
    assert "ideas/beta.md" in remote.files()


# @spec VAULT-TOOL-016, VAULT-NAME-006
def test_a_case_only_move_can_be_reverted(service: VaultService, remote: Remote) -> None:
    moved = service.move_note(
        OWNER, "notes/Gamma.md", rev(service, "notes/Gamma.md"), "notes/gamma.md"
    )

    service.revert_change(OWNER, str(moved["commit"]))

    assert remote.show("notes/Gamma.md") == SEED["notes/Gamma.md"]
    assert "notes/gamma.md" not in remote.files()


# @spec VAULT-WRITE-002, VAULT-REVERT-002
def test_a_revert_that_would_change_nothing_makes_no_commit(
    service: VaultService, remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = edit(service, "ideas/Beta.md", "# Beta\n\nChanged.\n")
    # No linear history reaches this for real: VAULT-REVERT-002 refuses any later commit on a
    # path the reverted commit changed, so the tip still holds that commit's new side of each
    # path; diff-tree lists only paths whose blob differs, a mode-only change is refused
    # (VAULT-REVERT-001) and the text round-trip is lossless, so restoring the old side always
    # differs. Hence the fake, to pin the VAULT-WRITE-002 response shape.
    monkeypatch.setattr(VaultService, "_changed", lambda self, snap, plan: False)

    result = service.revert_change(OWNER, commit)
    dry = service.revert_change(OWNER, commit, dry_run=True)

    assert remote.head() == commit
    assert result["changed"] is False
    assert result["paths"] == []
    assert "commit" not in result and "path" not in result and "revision" not in result
    assert dry["changed"] is False and dry["files"] == []


# @spec VAULT-WRITE-004
def test_a_moved_branch_reruns_the_whole_revert_against_the_new_tip(
    service: VaultService, remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = edit(service, "ideas/Beta.md", "# Beta\n\nChanged.\n")
    real = VaultService._push
    calls: list[str] = []

    def push(self: VaultService, c: str) -> bool:
        calls.append(c)
        if len(calls) == 1:
            remote.mac_commit({"Deep.md": "# Deep moved on\n"})
            return False
        return real(self, c)

    monkeypatch.setattr(VaultService, "_push", push)

    result = service.revert_change(OWNER, commit)

    assert len(calls) == 2 and calls[0] != calls[1]
    assert remote.head() == result["commit"]
    assert remote.show("Deep.md") == "# Deep moved on\n"  # the new tip's change survived
    assert remote.show("ideas/Beta.md") == SEED["ideas/Beta.md"]


# @spec VAULT-WRITE-004, VAULT-REVERT-002, VAULT-WRITE-006
def test_the_rerun_checks_staleness_again(
    service: VaultService, remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = edit(service, "ideas/Beta.md", "# Beta\n\nChanged.\n")
    calls: list[str] = []

    def push(self: VaultService, c: str) -> bool:
        calls.append(c)
        remote.mac_commit({"ideas/Beta.md": "# Beta\n\nBy hand meanwhile.\n"})
        return False

    monkeypatch.setattr(VaultService, "_push", push)

    fails(service, commit, "stale_revision")

    assert len(calls) == 1
    untouched(service, remote, remote.head())


# @spec VAULT-WRITE-005, VAULT-WRITE-006
def test_a_second_rejection_is_a_push_conflict(
    service: VaultService, remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = edit(service, "ideas/Beta.md", "# Beta\n\nChanged.\n")
    tip = remote.head()
    monkeypatch.setattr(VaultService, "_push", lambda self, c: False)

    fails(service, commit, "push_conflict")

    untouched(service, remote, tip)


# @spec VAULT-AUDIT-001, VAULT-AUDIT-002, VAULT-DRY-005
def test_no_log_line_holds_note_text_or_a_guard_pattern(
    service: VaultService, remote: Remote, caplog: pytest.LogCaptureFixture
) -> None:
    commit = edit(service, "ideas/Beta.md", "# Beta\n\nSecret sentence about the vault.\n")
    legacy = edit(service, "notes/Legacy.md", "# Legacy\n")

    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        service.revert_change(OWNER, commit, dry_run=True)
        done = service.revert_change(OWNER, commit)
        fails(service, legacy, "refused_guard")

    dry, real, refused = logged_audit(caplog)
    assert dry["tool"] == real["tool"] == refused["tool"] == "revert_change"
    assert dry["email"] == real["email"] == OWNER_EMAIL
    assert dry["dry_run"] is True
    assert dry["commit"] is None
    assert dry["outcome"] == "ok"
    assert dry["paths"] == ["ideas/Beta.md"]
    assert "dry_run" not in real
    assert real["commit"] == done["commit"]
    assert real["paths"] == ["ideas/Beta.md"]
    assert real["outcome"] == "ok"
    assert refused["commit"] is None
    assert refused["outcome"] == "refused_guard"
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "Secret sentence" not in text
    assert "Intro." not in text
    assert GUARD_WORD not in text
    assert "\\b" not in text


# @spec VAULT-ID-002, VAULT-TOOL-016
def test_only_a_write_mode_caller_is_offered_revert_change(settings: Settings) -> None:
    assert "revert_change" in offered_tools("write", settings)
    assert "revert_change" not in offered_tools("read", settings)


_META = ":100644 100644 " + "a" * 40 + " " + "b" * 40 + " M"


# @spec VAULT-REVERT-001, VAULT-TOOL-016
@pytest.mark.parametrize(
    "out",
    [
        f"{_META}\0ideas/Beta.md\0{_META}\0",  # unpaired: a line with no path
        f"{_META}\0\0{_META}\0notes/Gamma.md\0",  # an empty path mid-stream
        f"{_META}\0ideas/Beta.md\0\0notes/Gamma.md\0",  # an empty line mid-stream
        "100644 100644 x y M\0ideas/Beta.md\0",  # not a diff-tree line
        ":100644 " + "a" * 40 + " M\0ideas/Beta.md\0",  # four fields
    ],
)
def test_a_truncated_diff_tree_fails_closed(out: str) -> None:
    """A revert planned from part of a commit's paths could miss one, so parsing refuses."""
    with pytest.raises(GitError):
        _parse_diff_tree(out.split("\0"))


def test_diff_tree_parsing_reads_every_pair() -> None:
    out = f"{_META}\0ideas/Beta.md\0{_META}\0notes/Gamma.md\0"

    changes = _parse_diff_tree(out.split("\0"))

    assert [c.path for c in changes] == ["ideas/Beta.md", "notes/Gamma.md"]
    assert _parse_diff_tree([""]) == []  # empty output
