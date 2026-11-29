# Collector uv floor and full clone

Status: intended behavior for #1975.

The NO1-006B receipt records the uv that produced it (`uv 0.12.3`).
A later contract run may use a newer uv. The check is a floor: the live
`uv --version` must be greater than or equal to the version recorded on the
receipt. It is not an exact string match.

`tool_lock_sha256` stays bound to `git show <receipt commit>:uv.lock`.
`tool_export_sha256` is recomputed with `uv export` only when the live uv
release equals the recorded release. A newer uv is not required to reproduce
those bytes.

Contract tests that read `git show <commit>:<path>` need the full git
history. The Development clone line in each README says not to pass
`--depth`.
