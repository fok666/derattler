# derattler

Personal video de-shaker on AWS. Upload a clip, get a stabilized MP4 and a
side-by-side preview back. ffmpeg `vidstab` in a Lambda, one page of HTML,
one Terraform file. Idle cost ≈ $0; about $0.09 per minute of 1080p video.

## Deploy

    printf 'profile = "your-aws-profile"\napp_token = "%s"\nbudget_email = "you@example.com"\n' "$(openssl rand -hex 24)" > infra/terraform.tfvars
    make deploy          # downloads static ffmpeg, zips, terraform apply (profile/region from infra/terraform.tfvars)

Open the printed `url`, paste the `app_token` when prompted, pick a video.

## Develop

    make test            # unit tests inside the Lambda python:3.12 arm64 image (needs Docker)
    make deploy          # after any change

## Limits (deliberate, see `# ponytail:` comments)

- 15 min per clip (Lambda). Measured: a 22 s 1080x1920 30 fps clip takes ~190 s on x86_64 with 10 GB,
  so the ceiling is ≈ 1.5 min of 1080p per clip (4K: ~20 s). Longer → `error.txt`. Upgrade: same worker in Fargate Spot.
- x86_64 by default: vidstab's detector is single-threaded and ran 1.7x faster than arm64 (193 s vs 331 s), which also
  makes it cheaper per clip. `make ARCH=arm64 deploy` switches.
- Long clips run on a one-shot `c7a.large` spot instance (≈ $0.047/h). Measured: the 22 s 1080p clip took 70 s of processing
  plus ~50 s boot, ≈ 3× realtime, so a 10-min clip ≈ 35 min ≈ $0.03. The browser
  pre-ticks "long video" from the file's duration × resolution; toggle it if the guess is wrong. Hard cap 6 h per job; the
  instance terminates itself. If spot is reclaimed the job shows "failed" after 16 min of silence: tick the box and upload again.
- 2 GB per upload. Files vanish after 7 days.
- Fixed strength (`smoothing=30`). Upgrade: pass `x-amz-meta-smoothing` on upload.
- Terraform state is local to this machine.

## Tear down

    cd infra && terraform destroy
