# video derattler

Personal video de-shaker on AWS. Upload a clip, get a stabilized MP4 and a
side-by-side preview back. ffmpeg `vidstab` running on SQS-driven EC2 Spot instances
(up to one job per CPU core). A lightweight Lambda queue handler manages SQS
and watches instance initialization before scaling out extra Spot instances.
Static frontend on S3 behind CloudFront, automated preset benchmarking via GitHub Actions.
Idle cost ≈ $0; about $0.0016 per minute of 1080p video.

## Architecture

```text
Browser ──► CloudFront (OAC)
             ├── /*            ──► S3 (site/ static UI)
             ├── /jobs*        ──► Web Lambda Function URL (API)
             └── /benchmarks/* ──► S3 (site/benchmarks/ viewer & videos)

Processing Pipeline:
Upload (S3 in/) ──► Worker Lambda (Queue Handler)
                          │ enqueues
                          ▼
                      SQS Queue
                          │ polls (up to 1 job per CPU core)
                          ▼
                 EC2 Spot Worker (r8a.large)
                          │ ffmpeg vidstab (CPU-pinned, nice=1)
                          ▼
                    S3 (out/) ──► Preview & stabilized MP4
```

## Deploy

```bash
printf 'profile = "your-aws-profile"\napp_token = "%s"\nbudget_email = "you@example.com"\n' "$(openssl rand -hex 24)" > infra/terraform.tfvars
make deploy          # downloads static ffmpeg, builds zips, runs terraform apply
```

Open the printed `url`, paste the `app_token` when prompted, and pick a video.

## Develop & Operations

```bash
make test              # unit tests inside Lambda python:3.12 container (needs Docker)
make sync-site         # fast-sync site/ to S3 and invalidate CloudFront cache (no Terraform run)
make sync-test-videos  # sync sample clips from tests/ to S3 test-videos/ prefix
make deploy            # build packages and apply Terraform changes
make clean             # remove build/ artifacts
```

## Presets & Benchmarking

Five built-in vidstab presets are available in the UI and via metadata:
- `handheld`: Balanced default for walking and general camera movement.
- `mild`: Light compensation for slow pans and minimal jitter.
- `action`: Aggressive stabilization with dynamic zoom for high-movement footage.
- `tripod`: Extreme stabilization locking camera position like a virtual tripod.
- `cinematic`: Smooth cinematic motion mimicking a dolly or crane track.

### Automated Preset Benchmark

An automated benchmark pipeline evaluates presets on one-shot EC2 Spot instances:
- **Trigger**: Run the **Benchmark Vidstab Presets** workflow from GitHub Actions (`workflow_dispatch`) with configurable duration, worker count, instance type, and segments.
- **Federation**: Authenticates to AWS via GitHub Actions OIDC federation (no long-lived credentials).
- **Interactive Viewer**: Results, metrics, and side-by-side video comparisons are published to S3 and viewable at `https://<cloudfront-url>/benchmarks/comparison_viewer.html`.

## Logs

```bash
make logs                                               # follow worker Spot instance: /derattler/instance (one stream per instance id)
make logs GROUP=/derattler/benchmark                    # follow Spot benchmark runner
make logs GROUP=/aws/lambda/derattler-worker            # queue handler and scale-out decisions
make logs SINCE=6h GROUP=/aws/lambda/derattler-web      # upload/status API requests
make logs GROUP=/aws/lambda/derattler-benchmark         # benchmark dispatcher Lambda
```

Spot instances install the CloudWatch agent at boot and ship `/var/log/cloud-init-output.log`
(everything user-data prints) to `/derattler/instance` or `/derattler/benchmark`. Each ffmpeg
pass logs start and elapsed time, and ffmpeg's own progress line lands there every 30 s, so a slow
job shows progress instead of going quiet. Retention is 14 days.

## Limits & Design Details (see `# ponytail:` comments)

- **Execution**: All clips run on SQS-driven EC2 Spot instances (default `r8a.large`, ≈ $0.047/h).
  Each instance processes up to one job per CPU core concurrently (CPU-pinned via `sched_setaffinity`, `nice=1`).
- **Autoscaling**: Up to 3 Spot instances scale out when queue depth exceeds active vCPU capacity.
  The worker Lambda watches instance initialization (90s window + pending check) to prevent premature scale-out.
- **Scale-to-Zero**: Worker instances self-terminate after ~40s idle (2 consecutive empty SQS long-polls).
- **Fault Tolerance**: Hard cap 6 h per job. If a Spot instance is reclaimed, the SQS message becomes
  visible again and another instance picks it up.
- **Architecture**: `x86_64` by default: vidstab's detector is single-threaded and ran 1.7x faster than
  arm64 (193 s vs 331 s), making it cheaper per clip. `make ARCH=arm64 deploy` switches.
- **Storage & Cleanup**: 2 GB per upload. S3 lifecycle rules automatically delete `in/` and `out/` files after 7 days.
- **Security**: CloudFront Origin Access Control (OAC) prevents direct S3 bucket access; CloudFront enforces security headers (`X-Content-Type-Options`, `X-Frame-Options: DENY`, `Strict-Transport-Security`, `Referrer-Policy`).
- **State**: Terraform state is local to this repository.

## Tear down

```bash
cd infra && terraform destroy
```
