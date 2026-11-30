# Unresolved callers are not NOT_FOUND

Status: intended behavior for #2015 (follow-up to #1969).

When a symbol is defined and `--callers` lists no resolved caller, the
verdict is `REVIEW` if any of these is non-zero:

- unresolved inbound sites
- name-only sites
- unlisted module-level call sites

`completeness` stays incomplete or unknown. `NOT_FOUND` remains the
answer only when the symbol is not defined, or it is defined and there
is no unresolved, name-only, or unlisted evidence.

A defined symbol that already has resolved callers stays `INFO`.
