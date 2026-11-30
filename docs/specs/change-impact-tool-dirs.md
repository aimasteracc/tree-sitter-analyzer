# Change impact ignores TSA tool directories

Status: intended behavior for #1971.

`--change-impact` reports user changes. These directories are written by
TSA itself and are not user changes:

- `.tsa/`
- `.ast-cache/`
- `.tree-sitter-cache/`

They are omitted from `changed_files` and from the diff stat, including
untracked files. A file in one of them is not mapped to a test by basename.

The first time TSA creates `.tsa/config.json` inside a git checkout, it
adds those three directories to the exclude file git actually reads when
they are not already listed. In a linked worktree, `.git` is a file, and
the file git reads is the common directory's `info/exclude`. Existing
bytes in that file are preserved, including contents that are not UTF-8.
This repository's `.gitignore` also ignores `.tsa/`.
