<!-- SYNTHETIC-ONLY: fictional operator procedures for pilot acceptance. Do not apply to any real environment. -->
# Synthetic operator runbook

## Deploy order
1. Validate the `cobalt` feature flag.
2. Reload the `quartz` worker.
3. Confirm the `amber` health probe.

If the amber probe fails, roll back to the previous verified snapshot instead of retrying the reload.

## Data boundary
Accept only samples marked SYNTHETIC-ONLY. Reject anything that looks like a credential before ingest.

## Review metrics
Record ingest duration, retrieval hit rate, and asynchronous queue errors once per week.
