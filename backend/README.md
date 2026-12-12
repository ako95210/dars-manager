# Phase 1 backend prototype

## Studio V3 (3.0.0 beta)

The V3 Studio exposes four independent tools at `#tools`: montage,
transcription, subtitles and short audio excerpts. The corresponding API is
`/api/studio`. Social publication is outside this release. A French walkthrough
is served at `/guide-v3.html`; the existing V2 video remains available.

Deploy API and worker together. Startup applies migration `20261130_0015`
for persistent batches, rows, steps and accepted quotes. Human review releases
the worker; other rows continue. Periodic reconciliation dispatches the next
step even if a completion notification was lost.

Limits default to 20 rows per batch (`DARSM_STUDIO_MAX_ROWS`, capped at 20),
the existing upload limit (`DARSM_STUDIO_MAX_UPLOAD_BYTES` overrides it), and
four hours per source. Media uses the existing temporary storage and retention
policy. Expired inputs require reimport; they never trigger automatic paid
transcription. Archive staging needs writable space in `TMPDIR`; the beta
compose mounts `/workspaces` for this purpose rather than its small `/tmp`.

Every launch references a time-limited quote with frozen operations, providers,
models and unit prices. Before an external request, the worker durably reserves
the request's maximum units against the accepted ceiling. Successful responses
are checkpointed. An uncertain provider outcome stops for investigation rather
than automatically repeating a potentially billed call. Whisper's legacy
repetition-repair subrequests are disabled for Studio jobs.

Supplied TXT is aligned to locally recognized acoustic word anchors. This is
not phoneme-level forced alignment: uncertain phrases are flagged for review.
Supplied SRT/VTT retains its timings; compatible saved JSON reuses prior cues
without ASR. AI corrections remain suggestions until human review. Short clips
target at most 179 seconds and are checked again after audio adjustments.

Studio `.dars` archives use schema 4 and include sources, options, documents and
available outputs with checksums. Completed projects restore their outputs;
unfinished projects restore as drafts with reusable text. Cost consent is never
restored and import starts no processing. The legacy schema 1–3 archive routes
remain supported. Export archives before temporary media expires.

Validation:

```bash
.venv/bin/python -m unittest discover -s backend/tests -p 'test_*.py'
npm --prefix frontend run build
```

## Original pipeline

This prototype validates the temporary upload, Whisper, audio export, cover and
static-video pipeline before the production UI is built.

The default workspace is `/dev/shm/dars-manager-beta`. It must remain temporary
and must not be backed up.

## Database migrations

The API applies Alembic migrations automatically at startup. They can also be
run explicitly before an administrative operation:

```bash
python -m backend.manage migrate
```

Create an administrator with `create-user --admin`, or promote an existing
account explicitly:

```bash
python -m backend.manage set-role client@example.com admin
```

Job progress and completed artifact metadata are persisted in PostgreSQL. Redis
is reserved for queue coordination and transient worker signals; it is not the
source of truth for a job. Audio, images, transcripts and videos are never
stored in Redis or PostgreSQL.

## Temporary media storage

Uploads use a storage contract independent from the processing API. In local
development, `DARSM_MEDIA_BACKEND=local` writes under `DARSM_MEDIA_ROOT`. In
production, set `DARSM_MEDIA_BACKEND=s3` and configure `DARSM_S3_BUCKET`,
`DARSM_S3_REGION` and standard AWS credentials. `DARSM_S3_ENDPOINT_URL` can
target another S3-compatible provider.

The browser first reserves an asset, uploads it with a short-lived target, then
asks the API to validate its exact size. Source media expires after seven days
by default (`DARSM_MEDIA_RETENTION_SECONDS=604800`). Configure the bucket with a
matching lifecycle rule and CORS permissions for browser `POST` requests.
Expired metadata is purged when the API starts; the bucket lifecycle remains the
independent safety net if the API is unavailable at the expiration time.

Every source and generated artifact receives a SHA-256 digest. The worker
recomputes the source digest after download and rejects an object that changed
after a previous verification.

Run periodic metering and deletion independently from the API with:

```bash
python -m backend.maintenance
```

The service records cumulative storage in millionths of a decimal GB-month,
then purges expired objects. Set `DARSM_STORAGE_PROVIDER`,
`DARSM_STORAGE_MODEL`, `DARSM_STORAGE_GB_MONTH_USD` and
`DARSM_STORAGE_PRICE_SOURCE_URL` from the selected provider's invoice. An S3
deployment refuses to start without an explicit GB-month rate; request charges
will be added separately when the final provider is selected.

## Separate worker

Set `DARSM_EXECUTION_BACKEND=worker` on the API, then run the worker as a
separate process:

```bash
python -m backend.worker
```

PostgreSQL owns the durable queue state, worker lease, attempt count and
progress. Redis wakes workers quickly, while periodic database polling recovers
from a lost notification. Workers download source assets into their own
ephemeral workspace and upload every output through `MediaStorage`; they never
depend on the API filesystem.

## Cloud transcription

The beta compose file uses `DARSM_TRANSCRIPTION_BACKEND=openai` and
`whisper-1`. Only the worker receives `OPENAI_API_KEY`; the browser and API
never expose it. The API quotes the audio duration before launch, then each
encoded fragment is recorded as confirmed usage with its provider request ID.
The initial estimate remains in the ledger with the `reconciled` status.
Paid transcription responses are checkpointed in temporary object storage, so
a worker retry can continue through rendering without paying for the same
fragment again.

The worker then sends only the timestamped transcript to the configured
semantic analyzer (`DARSM_SEMANTIC_ANALYSIS_BACKEND=openai`). The structured
response must cover every transcript segment exactly once and is converted into
content-based subchapters, titles and descriptions. Its token usage is quoted,
confirmed and reconciled separately from transcription. Existing completed
courses can be reanalyzed from their stored transcript without retranscribing
the audio.

Long inputs are converted to mono 16 kHz WAV and split into nine-minute
fragments by default. Tune `DARSM_TRANSCRIPTION_CHUNK_SECONDS` and
`DARSM_TRANSCRIPTION_CHUNK_MAX_BYTES` if the provider contract changes. Local
development keeps `DARSM_TRANSCRIPTION_BACKEND=local` and can select
`DARSM_LOCAL_WHISPER_MODEL=base` without an API key.

The server defaults remain configurable, but a newly created audio job can
override them independently with `transcription_mode` (`cloud` or `local`) and
`chaptering_mode` (`ai` or `local`). Local transcription uses `faster-whisper`
on the worker CPU; local chaptering uses deterministic lexical-cohesion topic
boundaries and content keywords. Only selected cloud stages create provider
usage entries.

## V3 audio adjustment Lab

The Lab keeps the source `audio_selection` and its corrected subtitle tracks
unchanged. `POST /api/jobs/{course}/audio-adjustments/inspect` queues an
`audio_inspection` job (waveform and proposed silence ranges). Posting the edit
settings to `/audio-adjustments` queues a separate `audio_adjustment` job and
produces `selection_audio`. Both jobs use the existing worker and media TTL.

Edits use ordered keep ranges in the selected audio's coordinates, gain,
optional peak normalization, fades, and an optional owned voice upload before
or after the excerpt. Processing streams decoded blocks, supports cancellation
and bounds memory without storing a full-course PCM copy. It does not call AI.
The resulting timeline remaps corrected subtitles after the existing course
selection. Video and archive requests explicitly accept an
`audio_adjustment_job_id` linked to their `audio_export_job_id`.

Archives containing an edit use schema 3 and include the original selection,
adjusted audio, imported voice and edit metadata. Older archives remain
supported. Import validates bounds and durations, rebuilds the timeline, and
creates fresh owned jobs and subtitle references. No database migration or
additional dependency is required. API and worker must be updated together.

Focused validation:

```bash
python -m unittest backend.tests.test_audio_adjustments backend.tests.test_audio_adjustment_api
npm --prefix frontend run build
```

## Run the API

```bash
python -m pip install -r backend/requirements.txt
TMPDIR=/dev/shm DARSM_TEMP_ROOT=/dev/shm/dars-manager-beta \
  uvicorn backend.app.main:app --reload
```

## Run the pipeline directly

```bash
python backend/run_spike.py path/to/audio.aac --cpu-threads 4
```

Use an existing analysis to validate the downstream stages without rerunning
Whisper:

```bash
python backend/run_spike.py path/to/audio.aac --analysis path/to/analysis.json
```

Artifacts are deleted at the end unless `--keep` is passed.
