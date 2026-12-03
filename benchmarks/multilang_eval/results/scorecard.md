# TSA multi-language evaluation

- Commit: `42782af76634deacf881cb7c47ad62cfbf404659`
- Machine: Linux-6.12.113+-x86_64-with-glibc2.39 cpus=4
- Python: 3.12.3
- Token estimate: response bytes / 4 (tokens_bytes_div_4), not a tokenizer count.

## Fixture scorecard

| Language | Tier | Cold index s | RSS MiB | Warm p50 ms | Warm p95 ms | Precision | Recall | Trust | Lies | Claims | Exact | Silent wrong | Resp bytes | Grep+read bytes | Bytes / correct caller |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| bash | index_admitted | 0.243 | 40.1 | 2.5 | 2.9 | — | 0.0% | — | 0 | 0 | 2 | 0 | 2508 | 267 | — |
| c | pipeline_registered | 0.263 | 40.5 | 3.7 | 4.8 | 100.0% | 100.0% | 100.0% | 0 | 6 | 6 | 0 | 4188 | 461 | 1047.0 |
| cpp | pipeline_registered | 0.263 | 41.8 | 3.8 | 4.8 | 100.0% | 100.0% | 100.0% | 0 | 5 | 5 | 0 | 4469 | 612 | 1117.2 |
| csharp | pipeline_registered | 0.263 | 42.5 | 4.0 | 5.2 | 100.0% | 100.0% | 100.0% | 0 | 5 | 5 | 0 | 3803 | 852 | 760.6 |
| css | data_markup | 0.222 | 37.9 | 67.3 | 71.2 | — | — | — | 0 | 0 | 0 | 0 | 1047 | 89 | — |
| go | pipeline_registered | 0.242 | 40.2 | 4.1 | 6.1 | 100.0% | 100.0% | 100.0% | 0 | 5 | 5 | 0 | 4663 | 694 | 932.6 |
| html | data_markup | 0.223 | 37.9 | 66.9 | 67.8 | — | — | — | 0 | 0 | 0 | 0 | 1068 | 136 | — |
| java | pipeline_registered | 0.263 | 40.6 | 3.6 | 4.4 | 100.0% | 100.0% | 100.0% | 0 | 6 | 5 | 0 | 3933 | 862 | 786.6 |
| javascript | pipeline_registered | 0.263 | 40.5 | 3.9 | 4.7 | 100.0% | 100.0% | 100.0% | 0 | 5 | 5 | 0 | 4935 | 666 | 987.0 |
| json | scaffold | 0.223 | 37.8 | 67.5 | 69.2 | — | — | — | 0 | 0 | 0 | 0 | 1064 | 101 | — |
| kotlin | pipeline_registered | 0.242 | 41.5 | 4.2 | 5.6 | 100.0% | 66.7% | 100.0% | 0 | 2 | 2 | 0 | 5233 | 720 | 1308.2 |
| lua | index_admitted | 0.242 | 39.9 | 3.4 | 3.8 | 100.0% | 100.0% | 100.0% | 0 | 1 | 6 | 0 | 6411 | 486 | 1602.8 |
| markdown | data_markup | 0.222 | 37.8 | 67.8 | 69.5 | — | — | — | 0 | 0 | 0 | 0 | 1049 | 60 | — |
| php | pipeline_registered | 0.242 | 40.8 | 4.1 | 4.6 | 100.0% | 100.0% | 100.0% | 0 | 4 | 5 | 0 | 4972 | 797 | 994.4 |
| python | pipeline_registered | 0.263 | 40.8 | 4.2 | 5.6 | 100.0% | 100.0% | 100.0% | 0 | 5 | 5 | 0 | 4867 | 576 | 973.4 |
| ruby | pipeline_registered | 0.243 | 41.2 | 3.8 | 5.3 | 100.0% | 100.0% | 100.0% | 0 | 5 | 5 | 0 | 4857 | 542 | 971.4 |
| rust | pipeline_registered | 0.242 | 41.0 | 4.0 | 4.4 | 100.0% | 100.0% | 100.0% | 0 | 4 | 5 | 0 | 4938 | 757 | 987.6 |
| scala | index_admitted | 0.242 | 41.9 | 2.4 | 3.2 | — | 0.0% | — | 0 | 0 | 1 | 0 | 2529 | 729 | — |
| sql | data_markup | 0.222 | 37.8 | 66.8 | 67.8 | — | — | — | 0 | 0 | 0 | 0 | 1047 | 197 | — |
| swift | pipeline_registered | 0.243 | 41.8 | 4.3 | 5.7 | 100.0% | 100.0% | 100.0% | 0 | 4 | 5 | 0 | 5002 | 754 | 1000.4 |
| typescript | pipeline_registered | 0.263 | 41.2 | 4.2 | 5.1 | 100.0% | 100.0% | 100.0% | 0 | 5 | 5 | 0 | 5007 | 818 | 1001.4 |
| yaml | data_markup | 0.222 | 37.9 | 65.9 | 66.5 | — | — | — | 0 | 0 | 0 | 0 | 1052 | 72 | — |

## Other tools on the same fixtures

| Language | Callees exact | Symbol search | Text search | Dead: unused listed | Dead: live listed | Plan rename | Parse errors |
|---|---|---|---|---|---|---|---|
| bash | False | True | True | False | False | refused:validation | 0 |
| c | True | True | True | True | False | refused:validation | 0 |
| cpp | True | True | True | True | False | refused:validation | 0 |
| csharp | True | True | True | False | False | refused:validation | 0 |
| css | None | None | True | None | None | None | 0 |
| go | True | True | True | True | False | refused:validation | 0 |
| html | None | None | True | None | None | None | 0 |
| java | True | True | True | False | False | refused:validation | 0 |
| javascript | True | True | True | True | False | refused:validation | 0 |
| json | None | None | True | None | None | None | 0 |
| kotlin | True | True | True | True | False | refused:validation | 1 |
| lua | True | True | True | True | False | refused:validation | 0 |
| markdown | None | None | True | None | None | None | 0 |
| php | True | True | True | True | False | refused:validation | 0 |
| python | True | True | True | True | False | mentions_lib | 0 |
| ruby | True | True | True | True | False | refused:validation | 0 |
| rust | True | True | True | True | False | refused:validation | 0 |
| scala | False | True | True | False | False | refused:validation | 0 |
| sql | None | None | True | None | None | None | 0 |
| swift | True | True | True | True | False | refused:validation | 0 |
| typescript | True | True | True | True | False | refused:validation | 0 |
| yaml | None | None | True | None | None | None | 0 |

## Adversarial

| Language | Check | Pass | Detail |
|---|---|---|---|
| bash | line_shift | True |  |
| bash | rename | True |  |
| bash | decoy_same_name | True |  |
| c | line_shift | True |  |
| c | rename | True |  |
| c | decoy_same_name | True |  |
| c | recursion | True | rec |
| cpp | line_shift | True |  |
| cpp | rename | True |  |
| cpp | decoy_same_name | True |  |
| cpp | recursion | True | rec |
| csharp | line_shift | True |  |
| csharp | rename | True |  |
| csharp | decoy_same_name | True |  |
| csharp | recursion | True | rec |
| go | line_shift | True |  |
| go | rename | True |  |
| go | decoy_same_name | True |  |
| go | recursion | True | rec |
| java | line_shift | True |  |
| java | rename | True |  |
| java | decoy_same_name | True |  |
| java | recursion | True | rec |
| javascript | line_shift | True |  |
| javascript | rename | True |  |
| javascript | decoy_same_name | True |  |
| javascript | recursion | True | rec |
| lua | line_shift | True |  |
| lua | rename | True |  |
| lua | decoy_same_name | True |  |
| lua | recursion | True | rec |
| php | line_shift | True |  |
| php | rename | True |  |
| php | decoy_same_name | True |  |
| php | recursion | True | rec |
| python | line_shift | True |  |
| python | rename | True |  |
| python | decoy_same_name | True |  |
| python | recursion | True | rec |
| python | huge_file | True | index_s=0.707 wall_s=1.190 |
| ruby | line_shift | True |  |
| ruby | rename | True |  |
| ruby | decoy_same_name | True |  |
| ruby | recursion | True | rec |
| rust | line_shift | True |  |
| rust | rename | True |  |
| rust | decoy_same_name | True |  |
| rust | recursion | True | rec |
| scala | line_shift | True |  |
| scala | rename | True |  |
| scala | decoy_same_name | True |  |
| scala | recursion | True |  |
| swift | line_shift | True |  |
| swift | rename | True |  |
| swift | decoy_same_name | True |  |
| swift | recursion | True | rec |
| typescript | line_shift | True |  |
| typescript | rename | True |  |
| typescript | decoy_same_name | True |  |
| typescript | recursion | True | rec |
| python+go | mixed_language_same_name | True | completeness=complete reported=['alpha', 'beta', 'metric', 'same', '测量'] |

## Pinned repositories

Agreement is one intra-file function against an independent regex scan. A caller in another file stays in `unverified_extra`. `confirmed_misses` counts names that scan found when TSA said `complete` and left them out. A line is a confirmed false caller only when the reported line and the next 40 lines do not contain the call.

| Repo | Language | Commit | Cold index s | RSS MiB | Warm p50 ms | Agreement | Confirmed misses | Confirmed false callers | Resp bytes |
|---|---|---|---:|---:|---:|---|---:|---:|---:|
| py-requests | python | `3c7baaa05ab4` | 1.535 | 69.2 | 6.4 | True | 0 | 0 | 8049 |
| js-express | javascript | `43fca52d28a4` | 1.836 | 83.9 | 3.8 | False | 0 | 0 | 7964 |
| ts-zod | typescript | `d40c32991043` | 9.022 | 318.8 | 10.4 | True | 0 | 0 | 8400 |
| ts-lowdb | typescript | `8a6fce9b72f7` | 0.344 | 43.2 | 4.9 | True | 0 | 0 | 5833 |
| go-gin | go | `eb4d4b52e5a0` | 2.524 | 87.0 | 5.9 | False | 0 | 0 | 4981 |
| rust-ripgrep | rust | `3e85c6c148fd` | 3.672 | 139.0 | 3.4 | True | 0 | 0 | 6338 |
| java-petclinic | java | `6b2ad3e46f08` | 0.728 | 58.3 | 3.3 | False | 0 | 0 | 10915 |
| cs-newtonsoft | csharp | `52fa3aef1f2c` | 8.237 | 334.1 | 3.7 | False | 0 | 0 | 9571 |
| c-redis | c | `15d19442c4cd` | 17.985 | 387.3 | 49.2 | False | 0 | 0 | 7555 |
| cpp-fmt | cpp | `4a2bc149a30e` | 3.269 | 103.1 | 22.2 | True | 0 | 0 | 11383 |
| ruby-sinatra | ruby | `2e3f79139154` | 1.958 | 101.0 | 5.8 | False | 0 | 0 | 12605 |
| php-monolog | php | `6d4cf3a1199b` | 1.697 | 96.1 | — | no_intra_file_sample | None | None | None |
| kt-ktlint | kotlin | `ca1de370e032` | 4.473 | 311.5 | 2.7 | True | 0 | 0 | 3408 |
| swift-alamofire | swift | `d0c82bba2866` | 3.391 | 142.6 | 10.0 | True | 0 | 0 | 7140 |
| scala-cask | scala | `872dfbe8766a` | 0.645 | 45.4 | 6.8 | False | 0 | 0 | 4061 |
| bash-bats | bash | `8b3fb2506ec3` | 0.222 | 36.8 | — | None | None | None | None |
| lua-penlight | lua | `eef9c81a7c62` | 1.434 | 76.1 | 3.3 | True | 0 | 0 | 8496 |
| html-h5bp | html | `257742f715f4` | 0.283 | 41.0 | — | no_intra_file_sample | None | None | None |
| css-pico | css | `a07563ddc856` | 0.283 | 41.0 | — | no_intra_file_sample | None | None | None |
| sql-pagila | sql | `6ea53f812254` | 0.242 | 40.5 | — | no_intra_file_sample | None | None | None |
| yaml-compose-spec | yaml | `6b3a2a93e77c` | 0.222 | 37.7 | — | no_intra_file_sample | None | None | None |
| md-commonmark | markdown | `8a5f7646e9f6` | 0.324 | 42.9 | — | no_intra_file_sample | None | None | None |
| json-schema-tests | json | `e2a68a15cd49` | 0.344 | 45.1 | — | no_intra_file_sample | None | None | None |
