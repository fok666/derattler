# derattler — personal video stabilization service

Date: 2026-09-08 · Status: approved, implemented, deployed

## Goal

Upload a shaky phone/camera clip in a browser, get a stabilized MP4 back, with a
quick before/after preview. Single user. Runs in AWS at ~zero idle cost. Code on
GitHub. Nothing to babysit.

## Non-goals (v1)

Multi-user accounts, per-job tuning knobs, real-time/streaming stabilization,
deep-learning stabilizers (need GPUs), CI/CD deploy pipeline, custom domain.

## Decisions

| Topic | Choice | Why |
|---|---|---|
| Algorithm | ffmpeg `vidstab` two-pass (`vidstabdetect` → `vidstabtransform`) | Classical, CPU-only, battle-tested, in a static ffmpeg binary. The awesome-list DL methods (DUT, DIFRINT, PWStableNet…) need a GPU and are research code. Gyroflow needs gyro logs phone MP4s don't carry. |
| Compute | Lambda, x86_64, 10 GB RAM (6 vCPU), 900 s timeout, 10 GB `/tmp` | Most serverless option, zero idle cost, no VPC/cluster/AMI. Ceiling: 15 min/job. x86_64 over arm64: vidstab's detector is single-threaded; measured 193 s vs 331 s on the same 22 s clip, and cheaper per clip despite the higher GB-s price. |
| Queue | S3 `ObjectCreated` → Lambda async invoke, reserved concurrency 2, retries 0 | Lambda's async queue *is* a queue (buffers + retries throttles for 6 h). No SQS to configure. |
| Job state | Derived from S3 object presence, no database | `in/{id}/…` = queued, `out/{id}/started` = processing, `out/{id}/stabilized.mp4` = done, `out/{id}/error.txt` = failed. |
| Web | One Lambda behind a Function URL (HTTPS, free) serving `index.html` + JSON API | No API Gateway, no CloudFront, no S3 website (HTTP-only). |
| UI | Single vanilla `index.html`, no build step | Native `<input type=file>`, `fetch`, `<video>`. |
| Upload | Browser → S3 direct via presigned POST, `content-length-range` 0–2 GB | Never streams video through Lambda; the POST policy enforces the size cap (presigned PUT can't). |
| Auth | Shared bearer token (Terraform var → Lambda env var), `hmac.compare_digest`, kept in `localStorage` | Public URL that lets anyone upload = someone else's compute bill. Cognito/IAM-SigV4 are overkill for one user. |
| Retention | S3 lifecycle: expire `in/` and `out/` after 7 days | Storage is the only recurring cost; downloads belong on your disk. |
| Cost guard | Reserved concurrency 2 + upload cap + AWS Budget alarm (`$10/mo`, email var) | Cheap insurance against surprises. |
| IaC | Terraform ≥1.16, single `infra/main.tf`, local state (gitignored) | Already installed and authed. |
| Packaging | Makefile downloads johnvansickle static ffmpeg (arm64, 51 MB, has libvidstab) into the worker zip | Verified the binary contains both vidstab filters. Avoids ECR + docker push. |
| Account | AWS `fok666` profile → account 511637446646, eu-west-1; GitHub `fok666/derattler`, private | Personal project, personal accounts. |

## Architecture

```
browser ──(1) GET / ───────────────► web Lambda (Function URL)
        ──(2) POST /jobs + token ──► web Lambda ──► presigned POST policy for in/{id}/{name}
        ──(3) POST video ──────────► S3 bucket  (in/{id}/{name})
                                        │ ObjectCreated (prefix in/)
                                        ▼
                                   worker Lambda  (ffmpeg vidstab, 2 pass)
                                        │ writes out/{id}/started
                                        │ writes out/{id}/stabilized.mp4, preview.mp4  |  error.txt
                                        ▼
        ──(4) GET /jobs + token ───► web Lambda ──► lists in/ + out/, returns status + presigned GET URLs
        ──(5) <video src=preview>, <a download=stabilized>
```

Two source files that matter: `web/handler.py` (+ `web/index.html`) and
`worker/handler.py`. Everything else is `infra/main.tf`, `Makefile`, `README.md`.

## Components

### S3 bucket `derattler-<account>`
- Private, SSE-S3, versioning off.
- CORS: allow `POST`/`GET` from the Function URL origin.
- Lifecycle: expire objects under `in/` and `out/` at 7 days; abort incomplete multipart at 1 day.
- Notification: `s3:ObjectCreated:*` on prefix `in/` → worker Lambda.

### Worker Lambda (`worker/handler.py`, Python 3.12, x86_64, 10240 MB, 900 s, 10 GB ephemeral)
1. Parse S3 event → `id`, key. Put `out/{id}/started`.
2. Download to `/tmp/in.ext`.
3. Pass 1: `ffmpeg -i in -vf vidstabdetect=shakiness=5:accuracy=15:result=/tmp/t.trf -f null -`
4. Pass 2: `ffmpeg -i in -vf vidstabtransform=input=/tmp/t.trf:smoothing=30:optzoom=1:interpol=bicubic,unsharp=5:5:0.8:3:3:0.4 -c:v libx264 -preset fast -crf 20 -c:a copy -movflags +faststart /tmp/stabilized.mp4`
5. Preview: first 15 s, original|stabilized `hstack`, 480 px tall, no audio → `/tmp/preview.mp4`.
6. Upload `stabilized.mp4`, `preview.mp4` to `out/{id}/`.
7. On any failure (non-zero exit, or subprocess timeout set to `remaining_time − 30 s`): put `out/{id}/error.txt` with the last 50 lines of ffmpeg stderr (or "timed out: clip too long for the 15-minute Lambda limit").
- Async invoke config: `maximum_retry_attempts = 0` (failures are deterministic; don't pay twice).
- Reserved concurrency: 2.
- ffmpeg auto-rotates by display-matrix metadata, so portrait phone clips stay portrait. HEVC input decodes fine; output is always H.264 so browsers can play it.

### Web Lambda (`web/handler.py`, Python 3.12, x86_64, 256 MB, 15 s)
Function URL, auth type NONE (we do our own), CORS handled by the URL config.
- `GET /` → `index.html` (embedded string), no auth.
- All `/jobs*` routes require `Authorization: Bearer <token>`; mismatch → 401.
- `POST /jobs {filename}` → `{id, url, fields}` from `generate_presigned_post` with conditions `["content-length-range", 0, 2147483648]` and exact key `in/{id}/{safe_filename}`. `id` = `time.strftime('%Y%m%d-%H%M%S')-<4 hex>` so listings sort chronologically.
- `GET /jobs` → list `in/` and `out/` once each, join by `id`, return `[{id, name, status, preview_url?, download_url?, error?}]` with 1-hour presigned GETs. Status precedence: `error.txt` → failed; `stabilized.mp4` → done; `started` → processing; else queued.
- `DELETE /jobs/{id}` → delete both prefixes. (Small, and useful when a preview looks wrong.)

### `web/index.html`
- Token prompt on first load (stored in `localStorage`); "Forget token" link.
- File input → `POST /jobs` → `FormData` POST to S3 with progress bar (`XMLHttpRequest.upload.onprogress`).
- Job list polled every 5 s while any job is queued/processing. Each row: name, status badge, `<video controls muted loop>` of preview when done, "Download" link, "Delete".
- ~150 lines, no dependencies.

### `infra/main.tf`
Provider (profile/region vars), bucket + CORS + lifecycle + notification, two IAM roles (web: `s3:GetObject/PutObject/DeleteObject/ListBucket` on the bucket; worker: `s3:GetObject/PutObject` on the bucket), two Lambdas from zips, Function URL, Lambda permission for S3, async invoke config, budget. Variables: `profile`, `region`, `app_token` (sensitive), `budget_email`. Output: the Function URL.

### `Makefile`
`make build` (fetch ffmpeg static if missing, zip both functions), `make deploy` (build + `terraform apply`), `make test`.

## Error handling summary
- Bad/absent token → 401, UI re-prompts.
- Upload > 2 GB or wrong key → S3 rejects the POST at the edge; UI shows the S3 error.
- ffmpeg failure → `error.txt` surfaced in the UI row.
- Lambda time limit → worker's own subprocess timeout fires first and writes `error.txt`; nothing is left stuck in "processing".
- Throttling above concurrency 2 → Lambda queues and retries the invoke automatically; UI shows "queued".

## Testing
One runnable check per non-trivial unit, stdlib `unittest`, no frameworks:
- `worker/test_worker.py`: synthesize a 3 s jittery clip with ffmpeg (`testsrc` + oscillating `crop` offsets), run the pipeline function, assert `stabilized.mp4` and `preview.mp4` exist and probe ≥ 1 video stream. Runs inside the Lambda base image via `make test` so it uses the exact static ffmpeg.
- `web/test_web.py`: status derivation from a fake listing (all four states) and 401 on a wrong token.

## Cost estimate (eu-west-1)
- Idle: ≈ $0 (a few GB of S3 for a week ≈ cents).
- Measured: 22 s of 1080x1920 30 fps → 193 s × 10 GB ≈ 1,930 GB-s ≈ $0.03 (x86_64). ≈ $0.09 per minute of 1080p video; egress ≈ $0.09/GB per download.
- 20 clips/month ≈ $1–2.

## Known ceilings (each marked `# ponytail:` in code)
- **15 min per job** — measured ≈ 1.5 min of 1080p (or ~20 s of 4K) per clip on x86_64; detection is single-threaded so more vCPUs don't help. Upgrade: same script in a Fargate Spot task started by EventBridge `RunTask`; nothing else changes.
- **State from S3 listing** — fine to a few hundred jobs within the 7-day window. Upgrade: DynamoDB table.
- **Fixed vidstab parameters** — `smoothing=30`, `shakiness=8`, `optzoom=1`. Upgrade: a strength select in the UI passed as S3 object metadata (`x-amz-meta-smoothing`) via the presigned POST fields.
- **Local Terraform state** — one laptop. Upgrade: S3 backend when a second machine or GitHub Actions deploy shows up.
- **Deploy from laptop** — `make deploy`. Upgrade: GitHub Actions with OIDC role, when pushing should deploy.

## Alternatives rejected
- **Fargate Spot / AWS Batch from day one** — no time limit and ~30 % cheaper compute, but adds cluster, task definition, two roles, VPC/subnet/SG, EventBridge rule with input transformer. Not worth it until the 15-min ceiling actually bites.
- **EC2 Spot + SQS worker** — cheapest per compute-hour but needs AMI/user-data, an autoscaler to scale to zero, and spot-interruption handling. Personal volume never amortizes that.
- **API Gateway + CloudFront + S3 static site** — three more services to get what a Function URL gives for free.
- **DynamoDB job table** — a second source of truth to keep in sync with S3.
