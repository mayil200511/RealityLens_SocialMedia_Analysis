# Analysis jobs, settings, and worker

Stage 5 provides a separate simulated worker.
It does not collect source data or run sentiment, engagement, or optional
analysis algorithms.

## Job lifecycle

Jobs move through `pending`, `running`, and then either `completed` or `failed`.
An explicit Start Analysis consumes the reviewed draft and inserts a `pending`
job. Draft creation and updates alone do not create a job. The worker also
claims legacy `awaiting_execution` rows because those rows were created only
by the previous explicit start flow.

The worker claims one pending row in a short transaction, changes it to
`running`, increments its persisted attempt count, assigns a unique lease token
and heartbeat timestamp, and commits before calling the processor. On
PostgreSQL, the claim uses `SELECT FOR UPDATE SKIP LOCKED`, so another worker
skips a row already being claimed. The processing function runs without a
database lock. A later short transaction stores the result and marks the job
`completed` only if the worker still holds a fresh lease.

The current processor returns only a simulated test result. It identifies the
query and selected options and explicitly says that no source was queried and
no algorithm ran. It invents no sentiment, engagement, or comparison values.

## Stage 6.2.2 configuration groundwork

The `AnalysisDraft` model stores an authenticated owner's original query,
confirmed interpretation snapshot, versioned configuration snapshot, revision,
timestamps, and nullable consumption time. Its default expiration is 15 minutes
after creation. It stores no source comments or article content.

`ConfirmedAnalysisConfiguration` is the canonical versioned schema for the
upcoming review flow. It fixes YouTube and News RSS as required sources, allows
Wikipedia only as optional background context, keeps Sentiment and Engagement
enabled, and limits optional analyses to Topic, Aspect-Based Sentiment, and
Trend. YouTube sampling uses the existing defaults and application limits.

Stage 6.2.2 added the model, schemas, status, and migration. Stage 6.2.3 adds
owner-scoped draft creation, retrieval, and complete configuration replacement.
Starting atomically consumes the draft and adds its complete job snapshot to the
worker's pending queue. The worker claims pending jobs and legacy started
`awaiting_execution` rows; stale recovery examines running jobs.

Migration `20261201_0004` follows `20261201_0003` and retains the ownership
guard. Downgrade refuses to proceed if any draft or legacy
`awaiting_execution` job remains. Migration `20261201_0005` adds the nullable
canonical job configuration snapshot; downgrade refuses if any job contains
one.

## Database models

- `AnalysisJob` stores owner, query, selected configuration, lifecycle
  timestamps, heartbeat, lease token, safe error summary, and attempt count.
- `AnalysisResult` stores one JSON result per job. Its unique job constraint
  prevents duplicate result rows.
- `UserSettings` stores each user's sampling and analysis preferences as JSON.

The existing settings and result models were reused. The job model gained a
  durable `attempt_count` and a constraint for the five allowed statuses. No raw
comments or article bodies are stored. Future collectors should keep raw source
content in memory only while processing and discard it before persisting a
result; this stage creates no raw-content table.

## API endpoints

All endpoints below require `Authorization: Bearer <access_token>`.

### Start an analysis

Create and review a draft first, then submit its current revision to:

`POST /api/v1/analysis-drafts/{draft_id}/start`

```json
{
  "expected_revision": 1
}
```

The verified owner, unexpired unconsumed draft, current revision, and complete
saved configuration are checked. A conditional update consumes the draft only
when ID, owner, expiry, unconsumed state, and expected revision all match. The
same transaction inserts one `pending` job with the canonical
versioned `configuration_snapshot`, then commits once. Insert or commit failure
rolls back both changes, leaving the draft retryable. The worker polls this
shared database queue; no separate dispatch message is required. A second start or stale revision returns `409`; missing
and non-owned drafts both return `404`, and expired drafts return `410`.

Successful response (`202`):

```json
{"data":{"job_id":"<uuid>","status":"pending"}}
```

The snapshot preserves the original query, confirmed interpretation, subjects,
contexts and aspects, interpretation version, required YouTube and News RSS,
optional Wikipedia context, required Sentiment and Engagement, optional
analysis selections, YouTube sampling, and configuration version. Existing
`source_config` and `technique_config` remain compatibility projections;
`configuration_snapshot` is authoritative.

`POST /api/v1/analyses` is closed and returns `409 analysis_draft_required`.
Draft review and the Start endpoint are the only supported job creation flow.
No collection or analysis runs in this stage.

### Create and review an analysis draft

All draft endpoints require a verified user's access token.

- `POST /api/v1/analysis-drafts` accepts a `configuration` containing a
  confirmed interpretation and versioned analysis configuration. The owner
  comes from the token. YouTube and News RSS are fixed as required; only
  Wikipedia background context is optional. Sentiment and Engagement are
  mandatory. Sampling defaults come from the authenticated user's settings
  when omitted and are checked against application limits. The server sets
  revision 1 and expiry to 15 minutes after creation.
- `GET /api/v1/analysis-drafts/{draft_id}` returns the full configuration and
  current revision only for the owner. Missing and non-owned drafts both return
  404; expired drafts return 410 and consumed drafts return 409.
- `PUT /api/v1/analysis-drafts/{draft_id}` accepts a complete replacement
  configuration and `expected_revision`. It preserves the original query and
  interpretation, atomically increments the revision only when the expected
  revision is current, and does not extend expiry. A stale revision returns 409.

Creating, retrieving, and updating a draft does not create an analysis job,
start the worker, or call collectors. Only the explicit Start endpoint adds a
pending job to the shared worker queue.

### List and retrieve jobs

- `GET /api/v1/analyses?limit=20&offset=0` lists only the caller's jobs.
- `GET /api/v1/analyses/{job_id}` returns one caller-owned job, including its
  current status.
- `GET /api/v1/analyses/{job_id}/result` returns the stored result after
  completion. It returns `409` while the result is unavailable and `404` for a
  job the caller does not own or that does not exist.

Job ownership is included in every repository query. Other users' jobs and
results are not disclosed.

### Read and update settings

- `GET /api/v1/users/me/settings` returns or creates the caller's defaults.
- `PUT /api/v1/users/me/settings` replaces the complete preference document.

Default settings:

```json
{
  "youtube_sampling": {
    "max_relevant_videos": 5,
    "comments_per_video": 100,
    "max_target_comments": 500
  },
  "analysis": {
    "sentiment_enabled": true,
    "engagement_enabled": true,
    "optional_techniques": {
      "keyword_extraction": false,
      "topic_identification": false,
      "aspect_based_sentiment": false,
      "emotion_analysis": false,
      "trend_analysis": false,
      "text_similarity": false
    }
  }
}
```

The video preference is a per-confirmed-subject maximum (hard cap 5); the worker
supports at most five subjects and 25 unique videos per job. The target comment
count is a job-wide maximum (hard cap 500) allocated fairly across subjects.
Per-video comments are capped at 100.
Defaults are controlled by `REALITYLENS_YOUTUBE_MAX_RELEVANT_VIDEOS_LIMIT`,
`REALITYLENS_YOUTUBE_COMMENTS_PER_VIDEO_LIMIT`, and
`REALITYLENS_YOUTUBE_MAX_TARGET_COMMENTS_LIMIT`.

## Worker and retries

Run the API and worker as separate processes. The API never starts a worker.
Install the package from the project root, configure the dedicated database,
and apply migrations through the protected process in `MIGRATIONS.md`. Then
start the worker from the project root:

```powershell
python -m pip install -e ".[dev]"
python -m app.worker.runner
```

The standalone worker command requires PostgreSQL. The worker polls at
`REALITYLENS_WORKER_POLL_INTERVAL_SECONDS` (default 2 seconds). `Ctrl+C` or a
termination signal stops it after its current job finishes. Tests call the same
worker service with SQLite; SQLite ignores row locks and those tests do not
prove PostgreSQL multi-worker concurrency.

Each job gets at most `REALITYLENS_ANALYSIS_JOB_MAX_ATTEMPTS` attempts (default
2). A processing exception stores a generic safe error summary; stack traces,
exception text, and secrets are not returned through the API. A retry returns
the job to `pending`; reaching the attempt limit marks it `failed`. Completed
jobs are never claimed again, and the unique result constraint plus a single
completion transaction prevents duplicate results.

While processing, a worker renews the heartbeat every
`REALITYLENS_ANALYSIS_JOB_HEARTBEAT_INTERVAL_SECONDS` (default 30). The
interval must be shorter than `REALITYLENS_ANALYSIS_JOB_STALE_AFTER_SECONDS`
(default 300). Recovery uses the last heartbeat (or `started_at` for legacy
rows without one). Each claim receives a new lease token. Heartbeat, completion,
and failure updates require that token and a non-expired lease, so a worker from
an earlier attempt cannot change the job after reclamation. Transactions stay
short while processing happens outside them.

Heartbeat exceptions make lease validity unknown and stop further renewal; the
worker skips completion and failure updates in that case. Processors receive a
`lease_lost` event on the claimed job and can poll it to stop long-running work
cooperatively. Heartbeat shutdown waits at most
`REALITYLENS_ANALYSIS_JOB_HEARTBEAT_SHUTDOWN_TIMEOUT_SECONDS` (default 2
seconds), then logs a generic warning and leaves the thread daemonized so it
cannot keep the process alive indefinitely.

## Migration

Revision `20261201_0001` creates the initial application schema only when none
of its application table names already exist. It also creates the
`realitylens_schema_ownership` record with a generated ownership UUID, expected
database and schema names, and only a digest of the configured migration
ownership token. Its downgrade verifies those fields before dropping any
application table and removes the record last. A revision row in
`alembic_version` is not accepted as proof of ownership. Revision
`20261201_0002` adds `analysis_jobs.attempt_count` with default zero
and a check constraint for the four job statuses. Upgrade converts any existing
`queued` rows to `pending` before adding the constraint. Downgrade removes the
constraint, maps `pending` back to `queued`, and drops `attempt_count`; the
attempt history is therefore discarded by downgrade. Revision
`20261201_0003` adds nullable heartbeat and lease-token fields. Revisions 0002
and 0003 also require the ownership marker before modifying schema. Migrations
were not executed as part of Stage 5.2. A database created by an earlier
unmarked initial migration will fail closed and needs a separately reviewed
ownership-marking procedure before these revisions can run.
A complete database clone that includes its ownership record and is operated
with the same ownership token cannot be distinguished from the original solely
through data stored inside that clone; external controls are required.

## Run and test

From the project root:

```powershell
python -m uvicorn app.main:app --app-dir backend --reload
python -m pytest
```

Tests use isolated in-memory SQLite and no real source or email services.

## Current limitations

- Source names are configuration only; YouTube, News RSS, and Wikipedia
  collectors are not implemented.
- Results are simulated; analysis algorithms and AI summaries are not present.
- SQLite tests cover serial worker behavior, not PostgreSQL locking behavior.
- A worker process crash can leave a job running until its heartbeat expires.
- Retry limits are application-wide settings, not per-job overrides.
