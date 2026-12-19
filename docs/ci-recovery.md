# Recovering runner failures

Native Install Qualification binds each build, matrix report and attestation
to the same run, attempt and commit. In Actions choose **Re-run all jobs**
for that workflow. From a terminal use `gh run rerun RUN_ID`. A partial
retry cannot use earlier build outputs. Do not carry evidence across
attempts or overwrite earlier artifacts.

The default-branch runner recovery workflow should request a complete
native run when an axis never acquired a runner and its aggregation failed.
For CI it should retry only failed jobs. Keep the newest-run and attempt
limits for both workflows. Failures from an executed test cannot be retried
automatically. A partial native retry that lacks the build job may be
recovered only when a download step failed and no other primary step failed.
