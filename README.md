# video derattler

Personal video de-shaker on AWS. Upload a clip, get a stabilized MP4 and a
side-by-side preview back. ffmpeg `vidstab` in a Lambda (short clips) or on
SQS-driven EC2 Spot instances (long clips, up to one job per CPU core).
One page of HTML, one Terraform file. Idle cost ≈ $0; about $0.09 per minute
of 1080p video.

## Deploy

    printf 'profile = "your-aws-profile"\napp_token = "%s"\nbudget_email = "you@example.com"\n' "$(openssl rand -hex 24)" > infra/terraform.tfvars
    make deploy          # downloads static ffmpeg, zips, terraform apply (profile/region from infra/terraform.tfvars)

Open the printed `url`, paste the `app_token` when prompted, pick a video.

## Develop

    make test            # unit tests inside the Lambda python:3.12 arm64 image (needs Docker)
    make deploy          # after any change

## Logs

    make logs                                          # follow the spot instance: /derattler/instance, one stream per instance id
    make logs GROUP=/aws/lambda/derattler-worker       # which job went where, and the launched instance id
    make logs SINCE=6h GROUP=/aws/lambda/derattler-web # upload/status requests

Spot instances install the CloudWatch agent at boot and ship `/var/log/cloud-init-output.log`
(everything user-data prints) to `/derattler/instance`. Each ffmpeg pass logs start and elapsed
time, and ffmpeg's own progress line lands there every 30 s, so a slow job shows where it is
instead of going quiet for an hour. Retention 14 days. If the agent fails to install the job
still runs; the log then only exists on the instance.

## Limits (deliberate, see `# ponytail:` comments)

- 15 min per clip (Lambda). Measured: a 22 s 1080x1920 30 fps clip takes ~190 s on x86_64 with 10 GB,
  so the ceiling is ≈ 1.5 min of 1080p per clip (4K: ~20 s). Longer → `error.txt`. Upgrade: same worker in Fargate Spot.
- x86_64 by default: vidstab's detector is single-threaded and ran 1.7x faster than arm64 (193 s vs 331 s), which also
  makes it cheaper per clip. `make ARCH=arm64 deploy` switches.
- Long clips run on SQS-driven EC2 Spot instances (default `r8a.large`, ≈ $0.047/h). Each instance
  processes up to one job per CPU core concurrently (CPU-pinned, nice=1). Up to 3 instances scale out
  when queue depth exceeds active vCPU capacity; instances self-terminate after ~40s idle. Hard cap
  6 h per job. If spot is reclaimed the SQS message becomes visible again and another instance picks
  it up. The browser pre-ticks "long video" from the file's duration × resolution; toggle it if wrong.
- 2 GB per upload. Files vanish after 7 days.
- Configurable vidstab parameters: presets (Handheld, Mild Shake, Heavy Action, Virtual Tripod) and advanced tuning (shakiness, accuracy, zoom mode & speed, smoothing, max shift/angle, border crop, interpolation) passed via validated `x-amz-meta-vidstab` metadata on upload.
- Terraform state is local to this machine.

## Tear down

    cd infra && terraform destroy
