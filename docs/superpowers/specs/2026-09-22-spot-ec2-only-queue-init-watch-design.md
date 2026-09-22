# derattler — Spot EC2 Only Architecture & Queue Handler Initialization Watch

Date: 2026-09-22 · Status: draft · Extends `2026-09-20-ec2-queue-concurrency-design.md`

## Goal

Unify all video stabilization processing on SQS-driven Spot EC2 instances (regardless of clip duration) and retire in-Lambda ffmpeg execution. Downsize the worker Lambda to a lightweight queue handler and scaler. Enhance `ensure_workers()` to watch for instance initialization (via a 90-second launch window and instance state checks) to prevent premature scale-out launches while newly-booted instances are starting up.

## Decisions

| Topic | Choice | Why |
|---|---|---|
| Execution Backend | Spot EC2 exclusively for all clips | Faster and cheaper per clip than 10 GB Lambda; simplifies the architecture by having a single processing engine. |
| Ingestion Prefix | Unified `in/{job_id}/{name}` | Eliminates the `long/` vs `in/` split. All clips enter the same SQS queue. |
| Worker Lambda Role | Queue handler & scaler only (no ffmpeg execution in Lambda) | Lambda only receives S3 `ObjectCreated`, writes `out/{job_id}/started`, enqueues to SQS, and calls `ensure_workers()`. |
| Worker Lambda Sizing | 256 MB RAM, 60s timeout, default 512 MB disk | No longer running ffmpeg or downloading full videos in Lambda; drastically reduces Lambda compute and idle costs. |
| Initialization Watching | Non-blocking guard in `ensure_workers()` using `LaunchTime` and instance state | If any worker instance is in `pending` state OR was launched within `INITIALIZING_WINDOW_S = 90` seconds, extra instance launches are deferred so the booting instance has time to initialize and process queued jobs. |
| UI Controls | Remove "long video (spot EC2)" toggle | All uploads run on Spot EC2. Compute estimation and pricing reflect EC2 Spot rate ($0.047/h + 50s boot). |
| Backward Compatibility | Support existing `long/` artifacts during listing and cleanup | `list_jobs()` and `delete_job()` handle legacy `long/` prefixes gracefully. |

## Flow

```text
browser: upload → POST /jobs (backend: "ec2") → presigned POST to s3://bucket/in/{id}/{name}

S3 ObjectCreated in/ → worker Lambda (queue handler):
  1. put out/{id}/started
  2. sqs.send_message(queue, {bucket, key, job_id})
  3. ensure_workers():
     - ec2.describe_instances(tag:derattler-role=worker, state=pending|running)
     - for each instance: check state and (now - LaunchTime < 90s)
     - if any instance is initializing:
         log status and skip launching new instances
     - else if pending_messages > active_vcpus AND instance_count < MAX_INSTANCES:
         ec2.run_instances(spot, user-data → sqs_worker.py)

EC2 instance boots (~50s):
  USER_DATA: download worker.zip → unzip → install CW agent → python3 sqs_worker.py $QUEUE_URL $BUCKET $REGION → shutdown

sqs_worker.py main loop:
  - polls SQS, executes up to os.cpu_count() concurrent jobs pinned to CPU cores
  - downloads s3://bucket/in/{id}/{name}
  - runs handler.stabilize(...)
  - uploads stabilized.mp4 and preview.mp4 to out/{id}/
  - deletes message, exits after idle period (~40s)
```

## Changes by File

### `worker/handler.py`

- **Lambda handler (`handler`)**:
  - Remove all inline video downloading, ffmpeg processing, and error handling for `in/`.
  - Always write `out/{job_id}/started`, enqueue job to SQS via `enqueue_and_ensure(bucket, key, job)`.
- **`ensure_workers(queue_url)`**:
  - Introduce `INITIALIZING_WINDOW_S = 90`.
  - Query EC2 for instances with `tag:derattler-role=worker` and state in `["pending", "running"]`.
  - Identify whether any instance is currently initializing:
    - State is `"pending"`, or
    - `(now - instance["LaunchTime"]).total_seconds() < INITIALIZING_WINDOW_S`
  - Sum active vCPUs across all instances (defaulting `CpuOptions` core/thread counts to 2 if missing).
  - If `initializing_count > 0`: log that an instance is booting and return without launching additional instances.
  - If `pending_messages > active_vcpus` and `instance_count < max_instances`: launch a new Spot worker instance.
- **Keep video functions for EC2 daemon**:
  - Retain `build_vidstab_filters`, `stabilize`, `_run`, `load_presets`, and CLI entry point for `sqs_worker.py` and local tests.

### `worker/sqs_worker.py`

- Ensure job handling functions seamlessly with keys under `in/` (and legacy `long/`).

### `infra/main.tf`

- **`aws_lambda_function.worker`**:
  - `memory_size`: 10240 &rarr; 256.
  - `timeout`: 900 &rarr; 60.
  - Remove `ephemeral_storage { size = 10240 }`.
- **`aws_s3_bucket_notification.b`**:
  - Remove the notification block for `filter_prefix = "long/"`. Retain only `in/`.
- **`aws_s3_bucket_lifecycle_configuration.b`**:
  - Remove `long/` from the lifecycle expiration rule prefixes (retain `in/`, `out/`).
- **`aws_iam_role_policy.instance`**:
  - Replace `${aws_s3_bucket.b.arn}/long/*` with `${aws_s3_bucket.b.arn}/in/*` in `s3:GetObject`.

### `web/handler.py`

- **`create_job()`**:
  - Always set prefix to `in/` and backend to `"ec2"`.
- **`estimate_job()` / `calculate_actual()`**:
  - Update defaults so all jobs calculate based on EC2 Spot rates ($0.047/h + 50s boot).
- **`list_jobs()`**:
  - Treat `in/` as `"ec2"` backend.
- **`delete_job()`**:
  - Clean up `in/{job_id}/`, `out/{job_id}/`, and legacy `long/{job_id}/`.

### `site/index.html`

- Remove the `long video (spot EC2)` checkbox element and label.
- Remove duration/resolution threshold checking (`LAMBDA_BUDGET_MPS`).
- Update the compute and cost estimate line to always show `spot EC2` with corresponding time and cost formulas.
- In `#up.onclick`: always submit `backend: 'ec2'`.

### Tests

- **`worker/test_worker.py`**:
  - Update `EnqueueTest` and add tests for initialization watching:
    - Verifies that when an instance is in `pending` state, `ensure_workers` does not launch an extra instance.
    - Verifies that when an instance has `(now - LaunchTime) < 90s`, `ensure_workers` does not launch an extra instance.
    - Verifies that when an existing instance is older than 90s and `pending > active_vcpus`, `ensure_workers` launches an extra instance up to `max_instances`.
- **`web/test_web.py`**:
  - Update tests to verify that `create_job` always outputs `in/` and `backend: "ec2"`.
  - Update estimate tests for unified EC2 pricing.

### `README.md`

- Update architecture documentation and limits section to reflect that all clips are processed by Spot EC2 instances and Lambda acts as the queue handler.
