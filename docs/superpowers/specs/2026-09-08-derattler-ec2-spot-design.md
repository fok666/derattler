# derattler v2 — spot EC2 for long videos

Date: 2026-09-08 · Status: approved, implemented, deployed · Extends `2026-09-08-derattler-design.md`

## Goal

Clips longer than the Lambda ceiling (≈ 1.5 min of 1080p) get stabilized on a
one-shot **EC2 Spot instance** instead of failing. Same code, same UI, same S3
layout. Idle cost stays ≈ $0.

## Decisions

| Topic | Choice | Why |
|---|---|---|
| Long-job compute | One EC2 Spot instance **per job**, launched by the existing worker Lambda, self-terminating | No cluster, no container image, no ASG. Literally "spot EC2". Fargate Spot would need ECR + ECS + EventBridge input transformer and runs on slower cores. AWS Batch is three more services for one user. |
| Instance | `c7a.large` (2 vCPU AMD Genoa, 4 GB), 30 GB gp3 root, Amazon Linux 2023 x86_64 via the public SSM AMI alias | vidstab's detector is single-threaded, so the fastest core per dollar wins; more vCPUs would not help. Spot ≈ $0.047/h in eu-west-1 today (on-demand $0.10). Terraform variable. |
| Spot fallback | Spot first; if `RunInstances` fails for capacity/price, retry once on-demand | A $0.10/h fallback beats a stuck job. |
| Code delivery | Terraform uploads the same `build/worker.zip` (ffmpeg + `handler.py`) to `s3://bucket/code/worker.zip`; user-data pulls it with the preinstalled AWS CLI | Zero image builds. `stabilize()` is pure stdlib; the S3 glue on the instance is bash + `aws s3 cp`, so no boto3 install. |
| Routing | Browser reads `duration × width × height` from the file's metadata; if the estimate exceeds ~70 % of the Lambda budget it pre-ticks a **"long video (spot EC2)"** checkbox. The user can toggle it. Unknown metadata → EC2. | Auto by default, explicit escape hatch when the estimate is wrong. |
| S3 layout | Lambda jobs stay `in/{id}/{name}`; EC2 jobs use `long/{id}/{name}`. Output unchanged: `out/{id}/…` | The prefix *is* the routing. One extra `lambda_function` block in the bucket notification. |
| Liveness | Instance re-puts `out/{id}/started` every 60 s (heartbeat). Web keeps the 16-minute stale rule; message becomes backend-neutral | A reclaimed spot instance surfaces as "failed: worker stopped reporting" instead of hanging forever. Lambda jobs unchanged. |
| Runaway guard | `timeout 6h` around ffmpeg, `trap shutdown EXIT`, `InstanceInitiatedShutdownBehavior=terminate`, spot `one-time` + `terminate` on interruption | Worst case for a stuck instance is bounded by the budget alarm, which still needs your email. |
| Security | Instance role: `GetObject` on `long/*` and `code/*`, `PutObject` on `out/*`. SG with no ingress. IMDSv2 required. No key pair. | Nothing listens; nothing to SSH into. |

## Flow

```
browser: pick file → read metadata → estimate → checkbox → POST /jobs {filename, backend}
web Lambda: key = (long|in)/{id}/{name} → presigned POST
S3 ObjectCreated long/ → worker Lambda → put out/{id}/started → ec2.run_instances(spot, user-data)
                                                                     │
instance boots (~60 s) ─ aws s3 cp code/worker.zip ─ heartbeat loop ─┘
  aws s3 cp long/{id}/{name} → python3 -c "handler.stabilize(...)" → aws s3 cp stabilized.mp4 + preview.mp4 → out/{id}/
  on error: tail of stderr → out/{id}/error.txt
  always: shutdown -h now  (= terminate)
web Lambda GET /jobs: lists in/, long/, out/ → status + backend badge
```

## Changes by file

- `worker/handler.py` — `handler()` branches on `long/` → `launch(bucket, key, job)`; `USER_DATA` bash template; `launch()` tries spot then on-demand. Env: `INSTANCE_TYPE`, `INSTANCE_PROFILE_ARN`, `SECURITY_GROUP_ID`, `CODE_KEY`.
- `worker/test_worker.py` — one new test: rendered user-data contains bucket/key/job id, the heartbeat, the `trap`, and the 6 h timeout.
- `web/handler.py` — `create_job(filename, backend)`, scan `long/` as input, `backend` in job JSON, stale message text.
- `web/test_web.py` — one new test: `create_job(..., "ec2")` yields a `long/` key; `"lambda"` yields `in/` (presigning is local, fake credentials in env).
- `web/index.html` — metadata probe (`<video>` + `URL.createObjectURL`), checkbox, backend badge, threshold constant with the measured basis in a comment.
- `infra/main.tf` — `aws_s3_object` code/worker.zip; lifecycle rules scoped to `in/`, `long/`, `out/` (so `code/` never expires); second notification block; instance role + profile + SG (default VPC data source); worker Lambda IAM: `ec2:RunInstances`, `ec2:CreateTags`, `iam:PassRole`, `ssm:GetParameters` on the AMI alias; new vars `instance_type`; worker env vars.
- `README.md` — how long jobs run, cost, the 6 h guard.

## Cost

- Idle: unchanged ≈ $0 (code/worker.zip ≈ 25 MB ≈ $0.0006/month).
- Long job, measured on the 22 s 1080x1920 clip: launch → terminated in 2.3 min (≈ 50 s boot, 70 s processing ≈ 3× realtime; Lambda x86_64 needed 193 s). A 10-min 1080p clip ≈ 35 min ≈ $0.03 spot, plus ≈ $0.01 EBS and egress on download.

## Known ceilings (ponytail)

- **One instance per job, no queue** — 20 uploads = 20 instances (account default spot vCPU quota applies). Upgrade: SQS + a single long-lived spot worker when volume appears.
- **6 h hard cap per job** — ≈ 1 h of 1080p. Upgrade: raise the constant.
- **Spot reclaim = job fails** after 16 min of silence; re-tick the box and upload again. Upgrade: dispatcher retries on the interruption notice.
- **Browser estimate** ignores frame rate and codec; the checkbox is the override.

## Alternatives rejected

- **Fargate Spot** — spec v1's stated upgrade path, but needs ECR image + ECS cluster + task definition + EventBridge `RunTask` transformer, and its vCPUs are Lambda-class (slow single thread). EC2-per-job is fewer resources and ~2× faster per job.
- **AWS Batch / ASG spot fleet** — managed retries and queues, but for one user the fleet is idle 99 % of the time and the config is 3× the size.
- **Always EC2, drop Lambda** — 60 s boot + $0.05 minimum for a 10 s clip; Lambda's 1 s start still wins for short clips.
