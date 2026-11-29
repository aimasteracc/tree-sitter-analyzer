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
adds those three directories to `.git/info/exclude` when they are not
already listed. This repository's `.gitignore` also ignores `.tsa/`.
