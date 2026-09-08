# derattler

Personal video de-shaker on AWS. Upload a clip, get a stabilized MP4 and a
side-by-side preview back. ffmpeg `vidstab` in a Lambda, one page of HTML,
one Terraform file. Idle cost ≈ $0; about $0.05 per 2-minute 1080p clip.

## Deploy

    printf 'app_token = "%s"\nbudget_email = "you@example.com"\n' "$(openssl rand -hex 24)" > infra/terraform.tfvars
    make deploy          # downloads static ffmpeg, zips, terraform apply (profile fok666, eu-west-1)

Open the printed `url`, paste the `app_token` when prompted, pick a video.

## Develop

    make test            # unit tests inside the Lambda python:3.12 arm64 image (needs Docker)
    make deploy          # after any change

## Limits (deliberate, see `# ponytail:` comments)

- 15 min per clip (Lambda). ≈ 2–3 min of 1080p or ~40 s of 4K. Longer → `error.txt`. Upgrade: same worker in Fargate Spot.
- 2 GB per upload. Files vanish after 7 days.
- Fixed strength (`smoothing=30`). Upgrade: pass `x-amz-meta-smoothing` on upload.
- Terraform state is local to this machine.

## Tear down

    cd infra && terraform destroy
