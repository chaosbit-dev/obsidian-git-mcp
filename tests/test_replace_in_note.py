"""replace_in_note: replace the one exact occurrence of a string in a note's body."""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING, Any

import pytest

from obsidian_git_mcp.errors import VaultError
from obsidian_git_mcp.service import AUDIT_LOGGER, VaultService
from tests.conftest import GUARD_WORD, OWNER, SEED, git, make_settings

if TYPE_CHECKING:
    from pathlib import Path

    from tests.conftest import Clock, FakeRefusals, FakeTokens, Remote


def blob(remote: Remote, path: str) -> str:
    """The git blob id of `path` at the remote branch's tip: what `revision` must equal."""
    return git(remote.bare, "rev-parse", f"{remote.branch}:{path}").strip()


def fails(code: str, service: VaultService, *args: Any) -> VaultError:
    with pytest.raises(VaultError) as exc:
        service.replace_in_note(OWNER, *args)
    assert exc.value.code == code
    return exc.value


def seed_note(service: VaultService, remote: Remote, path: str, text: str) -> str:
    service.create_note(OWNER, path, text)
    return blob(remote, path)


# @spec VAULT-TOOL-014
def test_replaces_the_one_occurrence_and_keeps_everything_else(
    service: VaultService, remote: Remote
) -> None:
    rev = blob(remote, "notes/Gamma.md")

    result = service.replace_in_note(
        OWNER, "notes/Gamma.md", rev, "See [[Alpha]]", "Look at [[Alpha]]"
    )

    assert result["changed"] is True
    assert remote.show("notes/Gamma.md") == SEED["notes/Gamma.md"].replace(
        "See [[Alpha]]", "Look at [[Alpha]]"
    )


# @spec VAULT-TOOL-014
def test_works_on_a_note_without_frontmatter(service: VaultService, remote: Remote) -> None:
    rev = blob(remote, "ideas/Beta.md")

    service.replace_in_note(OWNER, "ideas/Beta.md", rev, "Intro.", "Introduction.")

    assert remote.show("ideas/Beta.md") == SEED["ideas/Beta.md"].replace("Intro.", "Introduction.")


# @spec VAULT-TOOL-014
def test_works_on_a_note_with_unparseable_frontmatter(
    service: VaultService, remote: Remote
) -> None:
    rev = blob(remote, "ideas/Broken.md")

    service.replace_in_note(OWNER, "ideas/Broken.md", rev, "# Broken", "# Fixed")

    assert remote.show("ideas/Broken.md") == SEED["ideas/Broken.md"].replace("# Broken", "# Fixed")


# @spec VAULT-TOOL-014
def test_line_endings_are_not_normalised(service: VaultService, remote: Remote) -> None:
    text = "---\r\nstatus: x\r\n---\r\nline one\r\nline two\r\n"
    remote.mac_commit({"notes/Crlf.md": text})
    service.read_note(OWNER, "notes/Crlf.md")  # pick up the operator's commit
    rev = blob(remote, "notes/Crlf.md")

    service.replace_in_note(OWNER, "notes/Crlf.md", rev, "line two", "line 2")

    # `git()` reads in text mode and would fold CRLF, so compare the blob's bytes by id.
    expected = text.replace("line two", "line 2").encode()
    hashed = subprocess.run(
        ["git", "hash-object", "--stdin"], input=expected, capture_output=True, check=True
    ).stdout.decode()
    assert blob(remote, "notes/Crlf.md") == hashed.strip()


# @spec VAULT-TOOL-014
def test_multi_line_old_matches(service: VaultService, remote: Remote) -> None:
    rev = seed_note(service, remote, "notes/Multi.md", "# M\n\nfirst\nsecond\nthird\n")

    service.replace_in_note(OWNER, "notes/Multi.md", rev, "first\nsecond\n", "one\n")

    assert remote.show("notes/Multi.md") == "# M\n\none\nthird\n"


# @spec VAULT-TOOL-014
def test_empty_new_deletes_the_match(service: VaultService, remote: Remote) -> None:
    rev = seed_note(service, remote, "notes/Del.md", "# D\n\nkeep drop keep\n")

    service.replace_in_note(OWNER, "notes/Del.md", rev, " drop", "")

    assert remote.show("notes/Del.md") == "# D\n\nkeep keep\n"


# @spec VAULT-TOOL-014
def test_new_equal_to_old_makes_no_commit(service: VaultService, remote: Remote) -> None:
    rev = blob(remote, "notes/Gamma.md")
    commits = remote.commits()

    result = service.replace_in_note(OWNER, "notes/Gamma.md", rev, "# Gamma", "# Gamma")

    assert result["changed"] is False
    assert remote.commits() == commits


# @spec VAULT-TOOL-015
def test_empty_old_is_not_found(service: VaultService, remote: Remote) -> None:
    fails("not_found", service, "notes/Gamma.md", blob(remote, "notes/Gamma.md"), "", "x")


# @spec VAULT-TOOL-015
def test_absent_old_is_not_found_and_changes_nothing(
    service: VaultService, remote: Remote
) -> None:
    commits = remote.commits()

    fails("not_found", service, "notes/Gamma.md", blob(remote, "notes/Gamma.md"), "nope", "x")

    assert remote.commits() == commits


# @spec VAULT-TOOL-014, VAULT-TOOL-015
def test_old_only_in_frontmatter_is_not_found(service: VaultService, remote: Remote) -> None:
    assert "status: reference" not in SEED["notes/Gamma.md"].split("---\n", 2)[2]
    fails(
        "not_found",
        service,
        "notes/Gamma.md",
        blob(remote, "notes/Gamma.md"),
        "status: reference",
        "x",
    )


# @spec VAULT-TOOL-015
def test_matching_is_case_sensitive(service: VaultService, remote: Remote) -> None:
    fails("not_found", service, "notes/Gamma.md", blob(remote, "notes/Gamma.md"), "# gamma", "x")


# @spec VAULT-TOOL-015
def test_two_matches_are_ambiguous_with_the_count(service: VaultService, remote: Remote) -> None:
    rev = blob(remote, "ideas/Beta.md")
    commits = remote.commits()

    err = fails("ambiguous", service, "ideas/Beta.md", rev, "## Dup", "## X")

    assert err.detail["matches"] == 2
    assert "## X" not in str(err.detail)
    assert remote.commits() == commits


# @spec VAULT-TOOL-015
def test_overlapping_matches_are_counted_as_str_count_does(
    service: VaultService, remote: Remote
) -> None:
    rev = seed_note(service, remote, "notes/Aaaa.md", "# A\n\naaaa\naa\n")

    err = fails("ambiguous", service, "notes/Aaaa.md", rev, "aa", "b")

    assert err.detail["matches"] == "aaaa\naa".count("aa")


# @spec VAULT-TOOL-015
def test_overlapping_input_with_one_non_overlapping_match_is_replaced(
    service: VaultService, remote: Remote
) -> None:
    rev = seed_note(service, remote, "notes/Aaa.md", "# A\n\naaa\n")

    service.replace_in_note(OWNER, "notes/Aaa.md", rev, "aa", "b")

    assert remote.show("notes/Aaa.md") == "# A\n\nba\n"


# @spec VAULT-WRITE-003
def test_stale_revision_returns_the_current_revision(
    service: VaultService, remote: Remote
) -> None:
    commits = remote.commits()

    err = fails("stale_revision", service, "notes/Gamma.md", "0" * 40, "# Gamma", "# G")

    assert err.detail["current_revision"] == blob(remote, "notes/Gamma.md")
    assert remote.commits() == commits


# @spec VAULT-WRITE-003, VAULT-TOOL-015
def test_a_bad_old_wins_over_a_bad_revision(service: VaultService) -> None:
    fails("not_found", service, "notes/Gamma.md", "0" * 40, "nope", "x")
    fails("ambiguous", service, "ideas/Beta.md", "0" * 40, "## Dup", "x")


# @spec VAULT-WRITE-003
def test_stale_revision_wins_over_no_change(service: VaultService) -> None:
    fails("stale_revision", service, "notes/Gamma.md", "0" * 40, "# Gamma", "# Gamma")


# @spec VAULT-TOOL-014
def test_a_new_that_adds_a_guarded_word_is_refused(service: VaultService, remote: Remote) -> None:
    rev = blob(remote, "notes/Gamma.md")

    fails("refused_guard", service, "notes/Gamma.md", rev, "# Gamma", f"# {GUARD_WORD}")

    assert remote.show("notes/Gamma.md") == SEED["notes/Gamma.md"]


# @spec VAULT-TOOL-014
def test_a_result_over_the_size_cap_is_too_large(
    remote: Remote, tmp_path: Path, tokens: FakeTokens, refusals: FakeRefusals, clock: Clock
) -> None:
    svc = VaultService(
        make_settings(remote, tmp_path / "work", size_cap_bytes=500), tokens, refusals, clock=clock
    )
    svc.start()
    rev = blob(remote, "notes/Gamma.md")

    with pytest.raises(VaultError) as exc:
        svc.replace_in_note(OWNER, "notes/Gamma.md", rev, "# Gamma", "x" * 1000)

    assert exc.value.code == "too_large"


# @spec VAULT-TOOL-014
def test_a_path_outside_the_vault_is_confinement(service: VaultService) -> None:
    fails("confinement", service, "../outside.md", "0" * 40, "a", "b")


# @spec VAULT-AUDIT-002
def test_the_audit_line_never_carries_old_or_new(
    service: VaultService, remote: Remote, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    rev = blob(remote, "notes/Gamma.md")

    service.replace_in_note(OWNER, "notes/Gamma.md", rev, "See [[Alpha]]", "ZZQQ-secret-new")

    assert [r for r in caplog.records if r.name == AUDIT_LOGGER], "no audit line was written"
    assert "ZZQQ-secret-new" not in caplog.text
    assert "See [[Alpha]]" not in caplog.text


# @spec VAULT-AUDIT-002
def test_failing_calls_never_log_old_or_new(
    service: VaultService, remote: Remote, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    rev = blob(remote, "notes/Gamma.md")
    beta = blob(remote, "ideas/Beta.md")

    fails("not_found", service, "notes/Gamma.md", rev, "ABSENT-old-text", "ZZQQ-new-one")
    fails("ambiguous", service, "ideas/Beta.md", beta, "## Dup", "ZZQQ-new-two")
    fails("refused_guard", service, "notes/Gamma.md", rev, "# Gamma", f"ZZQQ-{GUARD_WORD}")

    assert len([r for r in caplog.records if r.name == AUDIT_LOGGER]) == 3
    assert "ABSENT-old-text" not in caplog.text
    assert "ZZQQ" not in caplog.text
    assert "## Dup" not in caplog.text
