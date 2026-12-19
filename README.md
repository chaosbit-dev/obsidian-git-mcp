# obsidian-git-mcp

[![License: MIT](https://img.shields.io/badge/license-MIT-10B981)](LICENSE)
[![CI](https://img.shields.io/github/actions/workflow/status/chaosbit-dev/obsidian-git-mcp/build-push.yml?branch=main&label=CI)](https://github.com/chaosbit-dev/obsidian-git-mcp/actions/workflows/build-push.yml)
[![Version](https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2Fchaosbit-dev%2Fobsidian-git-mcp%2Fmain%2Fpyproject.toml&query=%24.project.version&label=version&prefix=v)](pyproject.toml)
[![Python](https://img.shields.io/python/required-version-toml?tomlFilePath=https%3A%2F%2Fraw.githubusercontent.com%2Fchaosbit-dev%2Fobsidian-git-mcp%2Fmain%2Fpyproject.toml)](pyproject.toml)
[![Coverage](https://img.shields.io/endpoint?url=https%3A%2F%2Fchaosbit-dev.github.io%2Fobsidian-git-mcp%2Fcoverage.json)](.github/workflows/coverage.yml)

An MCP server that reads and edits an Obsidian vault kept in git, from any MCP client, behaving like Obsidian: moves and renames keep links working, deletes go to a trash folder, and every change is one commit.

Status: under construction.


## Tools

Read tools, offered to every caller:

- `search_notes`, `read_note`, `list_notes`: find and read notes. `search_notes` and
  `list_notes` also take `modified_since` (keep notes last committed at or after that instant; no
  zone means UTC), `has_fields` (keep notes whose parsed frontmatter holds every named key, even
  with a null value) and `missing_fields` (keep notes whose parsed frontmatter holds none of
  them). They combine with `query`, `folder` and `fields`, and `total` counts after every filter.
- `recent_changes(since?, caller?, folder?, limit=50, page=1)`: the commits that changed notes, newest first. Each entry has the commit id, UTC time, caller, verb (null for a commit not made by this server), paths and a per-path diff stat; never a body or a diff. Returns `total` and `page`; `limit` is capped at 200.
- `note_history(note, limit=50, page=1)`: the same entries for the commits that touched one note (resolved as `read_note` does), following renames.

Write tools, offered to callers of mode `write`: `create_note`, `append_to_note`, `edit_note`, `replace_in_note`, `move_note`, `delete_note`, `revert_change` and, when an archive folder is configured, `archive_note`. Every write tool takes an optional `dry_run` (default false): it runs the whole call, refusals included, up to the commit and then stops, changing nothing. It returns `dry_run: true`, `changed`, `path`, `revision` (the note's current one, null for a new note), `answered_from`, `also_changed`, `verdict` (`guard` and `size`, both `ok`) and `files`: per file its `path`, `action` (`create`, `change`, `rename` or `delete`) and a unified `diff`, capped at 8,000 characters each and 32,000 in all (a cut diff has `truncated: true`; no file or other note is ever left out). `revert_change` (`commit`, a full id or unambiguous prefix of a commit this server made) makes one new commit restoring each path that commit changed and deleting one it created, fails `stale_revision` if a later commit changed any of those paths, and fails `confinement` for a commit that changed a file's mode, a symbolic link or a submodule (it restores note text only, executable notes included), or when a path it would restore is no longer free (a parent is now a file, a folder is there, or a note or folder exists at an equivalent spelling); it returns `commit`, `reverted`, `changed` and `paths`, and its dry run has no `path` or `revision`. A call that would fail fails the same way with the same code.
