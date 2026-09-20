# derattler — SQS Queue + Multi-Instance Concurrent EC2 Workers

Date: 2026-09-20 · Status: approved · Extends `2026-09-08-derattler-ec2-spot-design.md`

## Goal

Replace the current one-instance-per-job EC2 model with a queued,
multi-instance architecture where each instance processes up to one job per CPU
core concurrently. Jobs are polled from SQS as they arrive. Instances scale up
when queue depth exceeds active vCPU capacity and scale to zero when the queue
empties.

## Decisions

| Topic | Choice | Why |
|---|---|---|
| Queue | Amazon SQS Standard queue (`derattler-jobs`) | Built-in long-polling, visibility timeout, no polling delay. Standard (not FIFO) because job ordering doesn't matter. |
| Concurrency engine | Python `concurrent.futures.ProcessPoolExecutor` in `sqs_worker.py` | Tested Python > fragile bash PID tracking. Co-located with `handler.py` in the same `worker.zip`. |
| CPU affinity | `os.sched_setaffinity(0, {cpu_id})` per job process | Prevents core contention between concurrent ffmpeg instances. Each job pinned to a dedicated core. |
| Process priority | `os.nice(1)` per job process | Keeps CW agent and SQS polling responsive under full CPU load. |
| Multi-instance scaling | Worker Lambda checks running `derattler-role=worker` instances vs queue depth; launches up to `MAX_INSTANCES` (default 3) Spot instances | Proportional scaling without ASG complexity. Each Lambda invocation (one per upload) can add one instance. |
| Idle shutdown | Daemon exits after 2 consecutive empty SQS long-polls (≈40s idle); `USER_DATA` trap triggers `shutdown -h now` → terminate | Scale-to-zero; no warm-idle billing. |
| Visibility management | Background thread per job extends SQS visibility by 300s every 4 minutes | Prevents re-delivery of in-flight jobs that run 10–60 min. |
| Failure policy | On error: write `out/{id}/error.txt`, delete SQS message, no retry | Matches existing `maximum_retry_attempts = 0` — failures are deterministic (bad input, ffmpeg crash). |

## Flow

```
browser: upload → POST /jobs {backend: "ec2"} → presigned POST to s3://bucket/long/{id}/{name}

S3 ObjectCreated long/ → worker Lambda:
  1. put out/{id}/started
  2. sqs.send_message(queue, {bucket, key, job_id})
  3. ensure_workers():
     - ec2.describe_instances(tag:derattler-role=worker, state=pending|running) → count instances, sum vCPUs
     - sqs.get_queue_attributes(ApproximateNumberOfMessagesVisible) → pending
     - if pending > active_vcpus AND instances < MAX_INSTANCES:
         ec2.run_instances(spot, user-data → sqs_worker.py)

EC2 instance boots (~50s):
  USER_DATA: download worker.zip → unzip → install CW agent → python3 sqs_worker.py $QUEUE_URL $BUCKET $REGION → shutdown

sqs_worker.py main loop:
  N = os.cpu_count()                    # e.g. 2 for r8a.large
  pool = ProcessPoolExecutor(max_workers=N)
  free_cpus = {0, 1, ..., N-1}
  while True:
    msgs = sqs.receive_message(MaxNumberOfMessages=min(len(free_cpus), 10), WaitTimeSeconds=20)
    if no msgs and no active jobs:
      idle_count += 1
      if idle_count >= 2: break         # ≈40s idle → exit → shutdown
    else:
      idle_count = 0
    for msg in msgs:
      cpu = free_cpus.pop()
      pool.submit(process_job, msg, cpu)

process_job(msg, cpu_id):
  os.sched_setaffinity(0, {cpu_id})
  os.nice(1)
  workdir = /tmp/{job_id}/
  start visibility-extend thread (every 4 min, +300s)
  start heartbeat thread (every 60s, put out/{job_id}/heartbeat)
  s3.download(key → workdir/in.ext)
  handler.stabilize(src, out, preview, deadline, downscale, vidstab)
  s3.upload(stabilized.mp4, preview.mp4 → out/{job_id}/)
  sqs.delete_message(receipt_handle)
  stop threads, cleanup workdir, release cpu_id

web Lambda GET /jobs: unchanged — reads out/{id}/ markers from S3
```

## Changes by file

### New file: `worker/sqs_worker.py`

~150–200 lines. Entry point: `python3 sqs_worker.py <queue_url> <bucket> <region>`.

- Discovers `os.cpu_count()`, maintains free-CPU set.
- Main loop: SQS long-poll → dispatch to `ProcessPoolExecutor`.
- `process_job()`: CPU pin, nice, isolated `/tmp/{job_id}/` workspace, download → `handler.stabilize()` → upload. Background threads for visibility extension and heartbeat.
- Idle shutdown: 2 consecutive empty polls → clean exit.
- Imports `handler.stabilize`, `handler.build_vidstab_filters`, `handler._log` from co-located `handler.py`.

### Modified: `worker/handler.py`

- `handler()` for `long/` prefix: calls `enqueue_and_ensure(bucket, key, job)` instead of `launch(bucket, key, job)`.
- New `enqueue_and_ensure(bucket, key, job)`: sends SQS message `{"bucket", "key", "job_id"}`, then calls `ensure_workers()`.
- New `ensure_workers()`: `ec2.describe_instances` for `derattler-role=worker` in `pending|running`, `sqs.get_queue_attributes` for queue depth, launches a Spot instance if `pending > active_vcpus` and `instances < MAX_INSTANCES`.
- `launch()` refactored: new minimal `USER_DATA` (~10 lines bash: download zip, unzip, CW agent, `python3 sqs_worker.py`, shutdown trap). Tags: `derattler-role: worker`, no per-job tag.
- Old `USER_DATA` template (30+ lines of per-job bash) removed.
- `__main__` CLI path and `stabilize()` — unchanged.

### Modified: `worker/test_worker.py`

- `UserDataTest`: updated assertions for new minimal `USER_DATA` (checks `sqs_worker.py` invocation, queue URL placeholder, shutdown trap).
- New `SqsWorkerTest` class: tests CPU affinity assignment/release, idle shutdown after 2 empty polls, message handling flow (mocking boto3).
- `StabilizeTest`, `VidstabFilterTest` — unchanged.

### Modified: `infra/main.tf`

New resources:
- `aws_sqs_queue.jobs` — Standard queue, `visibility_timeout_seconds = 43200`, `message_retention_seconds = 604800`, `receive_wait_time_seconds = 20`.
- `variable "max_worker_instances"` — default `3`.

Modified resources:
- `aws_iam_role_policy.worker` — add `sqs:SendMessage`, `sqs:GetQueueAttributes` on queue ARN; add `ec2:DescribeInstances`.
- `aws_iam_role_policy.instance` — add `sqs:ReceiveMessage`, `sqs:DeleteMessage`, `sqs:ChangeMessageVisibility` on queue ARN.
- `aws_lambda_function.worker` environment — add `QUEUE_URL`, `MAX_INSTANCES`.

New output:
- `output "queue_url"`.

### Modified: `Makefile`

- `build/worker.zip` target: add `worker/sqs_worker.py` to the copied files.

### Modified: `README.md`

- Update architecture description: SQS queue, multi-instance scaling, per-CPU-core concurrency.

### Unchanged

- `web/handler.py` — job status derivation reads `out/{id}/` markers from S3; the daemon writes the same markers.
- `web/test_web.py` — no changes needed.
- `site/index.html` — UI polls `/jobs` as before.
- `benchmark/handler.py` — separate dispatch path, untouched.
- `.github/workflows/benchmark.yml` — untouched.

## SQS Message Format

```json
{
  "bucket": "derattler-123456789012",
  "key": "long/20260920-181200-abcd/video.mp4",
  "job_id": "20260920-181200-abcd"
}
```

## Cost

- **Idle**: +$0/month (SQS free tier: 1M requests/month; queue exists at no charge).
- **Per job**: unchanged compute cost. SQS adds ~$0.0000004 per job (SendMessage + ReceiveMessage + DeleteMessage + ChangeMessageVisibility × heartbeats).
- **Multi-instance scenario**: 10 jobs queued → up to 3 instances × 2 vCPUs = 6 concurrent jobs. Remaining 4 queued, picked up as slots free. Total wall-clock time roughly halved vs sequential.

## Known ceilings (ponytail)

- **MAX_INSTANCES = 3** — account Spot vCPU quota still applies. Raise the variable for more parallelism.
- **6h hard cap per job** — unchanged from the original design. The SQS visibility timeout (12h) exceeds this; the daemon extends it every 4 min.
- **Spot reclaim** — kills the process; SQS message becomes visible again after visibility timeout expires. Another instance (or a new one launched by the next upload trigger) picks it up. This is an improvement over the current design where reclaim = permanent failure.
- **No priority queue** — all jobs are equal. First-come-first-served from SQS.
- **Race on ensure_workers()** — two concurrent Lambda invocations could both see 0 instances and both launch. Bounded by `MAX_INSTANCES` check, and the extra instance will just drain the queue faster then idle-terminate. Acceptable for a personal tool.

## Alternatives rejected

- **S3-only queue (no SQS)** — atomic claim via conditional PUT is fragile; no built-in visibility timeout; requires S3 listing as poll mechanism.
- **ASG with SQS backlog** — managed scaling but 3× infrastructure, sluggish scale-in (5–15 min cooldowns), violates scale-to-zero simplicity.
- **CloudWatch alarm → Lambda dispatcher** — 60s+ evaluation delay on first job; harder proportional scaling.
- **Bash background processes** — fragile PID tracking, no visibility extension, no CPU affinity, hard to test.
