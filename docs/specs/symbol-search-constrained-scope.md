# Symbol search under a constrained index

Status: intended behavior for #2014.

`--full-index-exclude-pattern` (and any other partial source scope) means
the snapshot cannot certify the whole repository. Symbol search still
searches the indexed subset.

The answer keeps `success: true`. `completeness` is `incomplete` and
`completeness_reason` is `INDEX_SCOPE_INCOMPLETE`. `source_evidence.reason`
stays `CONSTRAINED_INDEX_SCOPE`. An indexed name is returned. A name that
is not in the indexed subset is an empty result, not the certification
error.

This does not add `CONSTRAINED_INDEX_SCOPE` to the global coordinate
fallback set. Other tools keep failing closed when the scope cannot
certify a project-wide claim.
