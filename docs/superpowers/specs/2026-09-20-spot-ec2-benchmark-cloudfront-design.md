# derattler — Spot EC2 Benchmark, S3 Static Web Hosting & CloudFront Architecture

Date: 2026-09-20 · Status: Proposed · Extends `2026-09-08-derattler-ec2-spot-design.md` and `2026-09-18-vidstab-parameter-controls-design.md`

## 1. Goal

Provide an automated, reproducible benchmarking system for FFmpeg `vidstab` configuration presets running on **one-shot AWS Spot EC2 instances**, hosting the entire static application and the interactive benchmark report on **S3 behind CloudFront**, with a **manual-only GitHub Actions workflow** triggering the benchmark via a dedicated Lambda function using **GitHub OIDC federation**.

## 2. Architecture Overview

```
                                      GitHub Actions (manual workflow_dispatch)
                                                        │ (OIDC federation)
                                                        ▼
                                           derattler-benchmark Lambda
                                                        │
                                                        ▼ (ec2.run_instances: spot)
                                              one-shot EC2 Spot Instance
                                                (c7a.large / AMD Genoa)
                                                        │
                      ┌─────────────────────────────────┼─────────────────────────────┐
                      │ pulls code & test-videos        │ parallel benchmark          │ uploads outputs
                      ▼                                 ▼                             ▼
                 S3: code/worker.zip               ffmpeg vidstab             S3: site/benchmarks/*
                 S3: test-videos/*.mp4             (4 parallel workers)       CloudFront invalidation
                                                                                      │
                                                                                      ▼
                      User Browser ───► CloudFront (Single Distribution) ─────────────┘
                                        ├── Default (/*)          ──► S3: site/ (Static UI)
                                        ├── /benchmarks/*         ──► S3: site/benchmarks/ (Results)
                                        └── /jobs* (API)          ──► Web Lambda Function URL (Pure API)
```

## 3. Component Details

### 3.1 CloudFront & S3 Web Hosting

1. **Primary S3 Storage Layout**:
   - `site/index.html`, `site/presets.js` — static web application frontend.
   - `site/benchmarks/` — latest benchmark results (`comparison_viewer.html`, `benchmark_results.json`, and comparison `.mp4` video files).
   - `site/benchmarks/history/{run_id}/` — archived historical benchmark runs.
   - `test-videos/` — test input segments (`VID_20260906_164424_*.mp4`, `VID_20260918_160116_*.mp4`) synced from local development.
   - `code/worker.zip` — packaged ffmpeg binary, `handler.py`, `benchmark_presets.py`, and `presets.json`.
   - `in/`, `long/`, `out/` — existing video job processing prefixes (7-day lifecycle rule).

2. **CloudFront Distribution**:
   - **Origin 1: S3 Bucket** (via Origin Access Control / OAC):
     - Blocks direct public access to S3; only CloudFront service principal can read `site/*`.
     - **Default Cache Behavior (`/*`)**: Points to S3 `site/` with default root object `index.html`. Gzip and Brotli compression enabled.
     - **Cache Behavior (`/benchmarks/*`)**: Points to S3 `site/benchmarks/` with range request support for progressive video seeking.
   - **Origin 2: Web Lambda Function URL**:
     - **Cache Behavior (`/jobs*`)**: Direct pass-through with `Managed-CachingDisabled` and `Managed-AllViewerExceptHostHeader`. Supports `GET`, `POST`, `DELETE`, and `OPTIONS`.
   - **Security Headers**:
     - Custom response headers policy: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Strict-Transport-Security: max-age=31536000`, `Referrer-Policy: strict-origin-when-cross-origin`.

### 3.2 Benchmark Lambda Dispatcher (`derattler-benchmark`)

- **Runtime**: Python 3.12, 128 MB RAM, 30s timeout.
- **Role**: Validates input parameters from GitHub Actions or test clients, writes initial status to S3, and starts the Spot EC2 instance.
- **Input Parameters**:
  ```json
  {
    "duration": 10.0,
    "workers": 4,
    "instance_type": "c7a.large",
    "presets": ["handheld", "mild", "action"],
    "segments": ["VID_20260906_164424_000.mp4", "VID_20260918_160116_000.mp4"]
  }
  ```
- **Execution**:
  1. Generates unique `run_id`: `benchmark-YYYYMMDD-HHMMSS-<token>`.
  2. Puts initial status `{"status": "launching", "run_id": run_id}` to `s3://$BUCKET/site/benchmarks/status.json`.
  3. Formats `BENCHMARK_USER_DATA` bash script template.
  4. Calls `ec2.run_instances` with Spot market options (`SpotInstanceType="one-time"`, `InstanceInitiatedShutdownBehavior="terminate"`), falling back once to on-demand if Spot capacity is unavailable.
  5. Returns JSON response:
     ```json
     {
       "status": "launched",
       "run_id": "benchmark-20260920-143000-abcd",
       "instance_id": "i-0123456789abcdef0",
       "cloudfront_url": "https://<distribution-id>.cloudfront.net/benchmarks/comparison_viewer.html",
       "log_command": "aws logs tail /derattler/benchmark --log-stream-names i-0123456789abcdef0 --follow"
     }
     ```

### 3.3 EC2 Spot Benchmark Runner (`user-data`)

- **Instance Config**: `c7a.large` (2 vCPU AMD Genoa) or requested type, Amazon Linux 2023.
- **Guards**:
  - `InstanceInitiatedShutdownBehavior = "terminate"`
  - `trap 'log "shutting down"; shutdown -h now' EXIT` ensures guaranteed self-termination and zero idle cost.
- **Logging**: Amazon CloudWatch agent ships `/var/log/cloud-init-output.log` live to `/derattler/benchmark` under stream `{instance_id}`.
- **Step-by-Step Execution**:
  1. Downloads and extracts `s3://$BUCKET/code/worker.zip` (`ffmpeg`, `handler.py`, `scripts/benchmark_presets.py`, `presets.json`).
  2. Syncs `s3://$BUCKET/test-videos/` to local `/tmp/tests/`.
  3. Starts background heartbeat loop updating `s3://$BUCKET/site/benchmarks/heartbeat` every 60 seconds.
  4. Runs `python3 scripts/benchmark_presets.py --inputs ... --duration {duration} --workers {workers} --out-dir /tmp/comparisons [presets]`.
  5. Uploads all comparison artifacts (`comparison_viewer.html`, `benchmark_results.json`, and `.mp4` comparison videos) to:
     - `s3://$BUCKET/site/benchmarks/` (live active viewer).
     - `s3://$BUCKET/site/benchmarks/history/{run_id}/` (permanent archive).
  6. Updates `s3://$BUCKET/site/benchmarks/status.json` with status `done`, elapsed time, and metrics.
  7. Calls `aws cloudfront create-invalidation --distribution-id $DISTRIBUTION_ID --paths "/benchmarks/*"` so fresh results are instantly available without waiting for CloudFront cache TTL.

### 3.4 GitHub Actions Workflow (`.github/workflows/benchmark.yml`)

- **Trigger**: Exclusively `on: workflow_dispatch` (manual only) with input fields:
  - `duration`: "Duration per segment in seconds (leave empty for full length)" (default: `10`)
  - `workers`: "Parallel encoding workers" (default: `4`)
  - `instance_type`: "EC2 instance type" (default: `c7a.large`)
  - `presets`: "Specific preset IDs or 'all'" (default: `all`)
- **Authentication**: Zero static secrets using `aws-actions/configure-aws-credentials@v4` with GitHub OIDC (`id-token: write`).
- **Execution Step**:
  ```bash
  aws lambda invoke \
    --function-name derattler-benchmark \
    --cli-binary-format raw-in-base64-out \
    --payload "$PAYLOAD" \
    response.json
  ```
- Displays summary in GitHub Actions step summary and job logs with direct CloudFront link to the benchmark report.

### 3.5 Web Lambda Decoupling & Static Hosting

- [web/handler.py](file:///Users/kornfer/projects/poc/derattler/web/handler.py):
  - Removed HTML template serving. Now serves only `/jobs` API routes with JSON responses.
  - All token checks remain intact.
- [web/index.html](file:///Users/kornfer/projects/poc/derattler/web/index.html):
  - Directly served from S3 via CloudFront at `/`.
  - Added header badge link to `/benchmarks/comparison_viewer.html`.
  - Automatically communicates with `/jobs` relative API path.

## 4. Terraform Resource Additions & Updates

1. `aws_cloudfront_distribution.cdn`:
   - S3 origin for `site/*` with `aws_cloudfront_origin_access_control.s3`.
   - Custom origin for Lambda Function URL for `/jobs*`.
2. `aws_s3_bucket_policy.cloudfront_oac`:
   - Grants `s3:GetObject` on `site/*` to CloudFront distribution.
3. `aws_cloudwatch_log_group.benchmark`:
   - `/derattler/benchmark` with 14-day retention.
4. `aws_iam_role.benchmark_lambda`:
   - IAM role allowing `ec2:RunInstances`, `ec2:CreateTags`, `iam:PassRole`, `s3:PutObject` on `site/benchmarks/*`.
5. `aws_iam_role.github_actions`:
   - IAM role assumed by GitHub OIDC provider (`repo:fok666/derattler:*`), permitted to invoke `derattler-benchmark`.

## 5. Verification Plan

1. **Automated Unit Tests**:
   - [tests/test_benchmark_lambda.py](file:///Users/kornfer/projects/poc/derattler/tests/test_benchmark_lambda.py): Verifies payload parsing, user-data rendering, and EC2 spot parameters.
   - [tests/test_presets.py](file:///Users/kornfer/projects/poc/derattler/tests/test_presets.py): All 6 preset tests pass.
   - [worker/test_worker.py](file:///Users/kornfer/projects/poc/derattler/worker/test_worker.py): All 6 worker tests pass.
   - [web/test_web.py](file:///Users/kornfer/projects/poc/derattler/web/test_web.py): API tests pass.
2. **Infrastructure Validation**:
   - `terraform validate` verifies syntax, OAC, origins, and IAM policy bindings.
3. **End-to-End Simulation**:
   - Synthetic benchmark run verifies user-data script execution and output artifact generation.
