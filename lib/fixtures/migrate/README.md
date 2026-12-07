Fixtures for lib/test_migrate.py. Two packs are built from ../sample-pack.json by the test:

- `answered`: Q-1 open (never synced), Q-2 open (synced Dec 1), Q-3 decided. Its answers sit in all three places
  migrate reads: an ArtifactData dump (`outbox/read/responses/Q-1.json`, newest, with an upload id that only
  existed on the old artifact), ingest answers (`outbox/responses-Q-*.json`) and log rows (`decisions.jsonl`,
  including a default row, which is not an answer and is skipped).
- `closed`: every card decided, with an artifact_url; nothing to queue.
