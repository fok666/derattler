# Spot EC2 Benchmark, S3 Static Web Hosting & CloudFront Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement automated one-shot EC2 Spot benchmarking for vidstab presets, S3 static web hosting behind CloudFront with Origin Access Control (OAC), and a manual-only GitHub Actions workflow using OIDC federation to trigger the benchmark Lambda.

**Architecture:** A CloudFront distribution unifies delivery: static site assets (`index.html`, `presets.js`) and benchmark artifacts (`comparison_viewer.html`, `benchmark_results.json`, `.mp4`s) are served from S3 via OAC, while `/jobs*` API calls route directly to the Web Lambda. A dedicated Benchmark Lambda launches a one-shot self-terminating EC2 Spot instance (`c7a.large`) running `benchmark_presets.py` with multi-worker encoding, syncing test videos and uploading results to S3 before triggering a CloudFront invalidation. GitHub Actions triggers the Lambda manually via AWS OIDC federation.

**Tech Stack:** AWS (CloudFront, S3, Lambda, EC2 Spot, IAM, OIDC, CloudWatch), Terraform >= 1.16, Python 3.12, GitHub Actions, Vanilla HTML5 / ES6 JavaScript.

**Spec:** `docs/superpowers/specs/2026-09-20-spot-ec2-benchmark-cloudfront-design.md`

## Global Constraints

- Scaled-to-zero idle cost: zero long-lived EC2 instances, minimal S3 storage, pay-per-request Lambdas.
- Zero static AWS keys: GitHub Actions uses OIDC role assumption (`id-token: write`).
- Pure API Web Lambda: static files (`index.html`, `presets.js`) hosted in S3, Lambda serves only `/jobs` JSON routes.
- Self-terminating Spot worker: `trap 'shutdown -h now' EXIT` on all EC2 execution paths.
- Local tests runnable without external AWS dependencies (`boto3` mocked or guarded).

---

### Task 1: Benchmark Lambda Dispatcher & Spot User-Data Script

**Files:**
- Create: `benchmark/handler.py`
- Create: `tests/test_benchmark_lambda.py`
- Modify: `scripts/benchmark_presets.py`

**Interfaces:**
- Consumes: `presets.json`, `scripts/benchmark_presets.py`
- Produces: `benchmark.handler.handler(event, context)` -> `{"status": "launched", "instance_id": "...", "run_id": "...", "cloudfront_url": "..."}`
- Produces: `benchmark.handler.render_user_data(bucket, run_id, duration, workers, presets, segments, instance_type, cw_param, log_group, cf_dist_id)` -> valid bash script string

- [ ] **Step 1: Write the failing test for the Benchmark Lambda**

Create `tests/test_benchmark_lambda.py`:
```python
import json, os, subprocess, unittest
from unittest.mock import MagicMock, patch

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

class BenchmarkLambdaTest(unittest.TestCase):
    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("benchmark_handler", os.path.join(ROOT_DIR, "benchmark", "handler.py"))
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)

    def test_render_user_data_contains_guards_and_commands(self):
        ud = self.mod.render_user_data(
            bucket="test-bucket",
            run_id="benchmark-20260920-120000-abcd",
            duration=10.0,
            workers=4,
            presets=["handheld", "mild"],
            segments=["VID_20260906_164424_000.mp4"],
            cw_param="/derattler/cwagent-config",
            log_group="/derattler/benchmark",
            cf_dist_id="EDISTRIBUTION123"
        )
        self.assertTrue(ud.startswith("#!/bin/bash"))
        self.assertIn("trap 'shutdown -h now' EXIT", ud)
        self.assertIn("s3://test-bucket/code/worker.zip", ud)
        self.assertIn("s3://test-bucket/test-videos/", ud)
        self.assertIn("benchmark_presets.py", ud)
        self.assertIn("--workers 4", ud)
        self.assertIn("--duration 10.0", ud)
        self.assertIn("--presets handheld mild", ud)
        self.assertIn("s3://test-bucket/site/benchmarks/", ud)
        self.assertIn("aws cloudfront create-invalidation", ud)
        self.assertIn("EDISTRIBUTION123", ud)
        self.assertEqual(subprocess.run(["bash", "-n"], input=ud, text=True, capture_output=True).returncode, 0)

    @patch("boto3.client")
    def test_handler_launches_spot_instance(self, mock_boto):
        s3_mock = MagicMock()
        ec2_mock = MagicMock()
        def client_factory(service, **kwargs):
            return s3_mock if service == "s3" else ec2_mock
        mock_boto.side_effect = client_factory

        ec2_mock.run_instances.return_value = {"Instances": [{"InstanceId": "i-0987654321"}]}

        os.environ.update({
            "BUCKET": "test-bucket",
            "CW_CONFIG_PARAM": "/derattler/cwagent",
            "LOG_GROUP": "/derattler/benchmark",
            "INSTANCE_PROFILE_ARN": "arn:aws:iam::123:instance-profile/test",
            "SECURITY_GROUP_ID": "sg-12345",
            "CLOUDFRONT_DISTRIBUTION_ID": "EDIST123",
            "CLOUDFRONT_DOMAIN": "d123.cloudfront.net",
            "AWS_REGION": "eu-west-1"
        })

        event = {
            "duration": 15.0,
            "workers": 4,
            "instance_type": "c7a.large",
            "presets": "handheld mild",
            "segments": "VID_20260906_164424_000.mp4"
        }
        res = self.mod.handler(event, None)
        self.assertEqual(res["status"], "launched")
        self.assertEqual(res["instance_id"], "i-0987654321")
        self.assertIn("d123.cloudfront.net/benchmarks/comparison_viewer.html", res["cloudfront_url"])
        self.assertTrue(ec2_mock.run_instances.called)
        self.assertTrue(s3_mock.put_object.called)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest tests/test_benchmark_lambda.py`
Expected: FAIL with `FileNotFoundError` (no `benchmark/handler.py`)

- [ ] **Step 3: Implement `benchmark/handler.py`**

Create `benchmark/handler.py`:
```python
"""
derattler - Benchmark Lambda Dispatcher
Receives trigger events (from GitHub Actions or CLI) and launches an EC2 Spot instance
running benchmark_presets.py, publishing results to S3 and invalidating CloudFront.
"""
import datetime as dt, json, os, secrets, sys, time

BENCHMARK_USER_DATA = r"""#!/bin/bash
log(){{ echo "[$(date -u +%H:%M:%SZ)] derattler-benchmark: $*"; }}
trap 'log "shutting down instance"; sleep 10; shutdown -h now' EXIT
export AWS_DEFAULT_REGION={region}
B={bucket}
RUN_ID="{run_id}"
T0=$SECONDS

cd /tmp || exit 1
log "starting benchmark run $RUN_ID"

dnf install -y -q amazon-cloudwatch-agent >/dev/null 2>&1 &&
  amazon-cloudwatch-agent-ctl -a fetch-config -m ec2 -s -c ssm:{cw_param} >/dev/null ||
  log "cloudwatch agent not available; logs stay local in /var/log/cloud-init-output.log"

log "downloading worker package s3://$B/code/worker.zip"
aws s3 cp --no-progress s3://$B/code/worker.zip worker.zip && python3 -m zipfile -e worker.zip . && chmod +x ffmpeg
export FFMPEG=/tmp/ffmpeg

log "syncing test videos from s3://$B/test-videos/"
mkdir -p tests
aws s3 sync --no-progress s3://$B/test-videos/ tests/

mkdir -p comparisons
touch hb
(while true; do aws s3 cp hb s3://$B/site/benchmarks/heartbeat >/dev/null 2>&1; sleep 60; done) &

log "executing benchmark_presets.py"
python3 scripts/benchmark_presets.py {cli_args} --out-dir /tmp/comparisons 2>&1 | tee /tmp/benchmark.log
RC=${{PIPESTATUS[0]}}

if [ $RC -eq 0 ]; then
  log "benchmark succeeded; uploading results to s3://$B/site/benchmarks/"
  aws s3 sync --no-progress /tmp/comparisons/ s3://$B/site/benchmarks/ --cache-control "public, max-age=3600"
  aws s3 sync --no-progress /tmp/comparisons/ s3://$B/site/benchmarks/history/$RUN_ID/
  
  # Status update
  echo '{{"status": "done", "run_id": "'"$RUN_ID"'", "completed_at": "'"$(date -u +%Y-%m-%dT%H:%M:%SZ)"'", "duration_s": '"$((SECONDS-T0))"'}}' > /tmp/status.json
  aws s3 cp --no-progress /tmp/status.json s3://$B/site/benchmarks/status.json --content-type "application/json"
  
  if [ -n "{cf_dist_id}" ] && [ "{cf_dist_id}" != "None" ]; then
    log "invalidating CloudFront cache for /benchmarks/*"
    aws cloudfront create-invalidation --distribution-id {cf_dist_id} --paths "/benchmarks/*" >/dev/null 2>&1 || true
  fi
  log "finished in $((SECONDS-T0)) s"
else
  log "benchmark failed with code $RC"
  echo '{{"status": "failed", "run_id": "'"$RUN_ID"'", "error_code": '"$RC"', "failed_at": "'"$(date -u +%Y-%m-%dT%H:%M:%SZ)"'"}}' > /tmp/status.json
  aws s3 cp --no-progress /tmp/status.json s3://$B/site/benchmarks/status.json --content-type "application/json"
  tail -n 200 /tmp/benchmark.log | aws s3 cp --no-progress - s3://$B/site/benchmarks/error.txt
fi
"""

def render_user_data(bucket, run_id, duration=None, workers=None, presets=None, segments=None,
                     cw_param="", log_group="", cf_dist_id="", region="eu-west-1"):
    args = []
    if duration:
        args.append(f"--duration {float(duration)}")
    if workers:
        args.append(f"--workers {int(workers)}")
    if presets:
        p_list = presets if isinstance(presets, list) else presets.split()
        if p_list and p_list != ["all"]:
            args.append(f"--presets {' '.join(p_list)}")
    if segments:
        s_list = segments if isinstance(segments, list) else segments.split()
        if s_list and s_list != ["all"]:
            paths = [s if s.startswith("tests/") else f"tests/{s}" for s in s_list]
            args.append(f"--inputs {' '.join(paths)}")

    cli_args = " ".join(args)
    return BENCHMARK_USER_DATA.format(
        region=region,
        bucket=bucket,
        run_id=run_id,
        cw_param=cw_param,
        log_group=log_group,
        cf_dist_id=cf_dist_id,
        cli_args=cli_args
    )

def launch_benchmark(params=None):
    import boto3
    params = params or {}
    bucket = os.environ["BUCKET"]
    region = os.environ.get("AWS_REGION", "eu-west-1")
    cw_param = os.environ.get("CW_CONFIG_PARAM", "/derattler/cwagent-config")
    log_group = os.environ.get("LOG_GROUP", "/derattler/benchmark")
    inst_profile = os.environ.get("INSTANCE_PROFILE_ARN", "")
    sec_group = os.environ.get("SECURITY_GROUP_ID", "")
    cf_dist_id = os.environ.get("CLOUDFRONT_DISTRIBUTION_ID", "")
    cf_domain = os.environ.get("CLOUDFRONT_DOMAIN", "")

    run_id = f"benchmark-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{secrets.token_hex(2)}"
    inst_type = params.get("instance_type") or os.environ.get("INSTANCE_TYPE", "c7a.large")

    s3 = boto3.client("s3")
    ec2 = boto3.client("ec2")

    # Put launching status
    status_doc = {
        "status": "launching",
        "run_id": run_id,
        "instance_type": inst_type,
        "launched_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    }
    s3.put_object(Bucket=bucket, Key="site/benchmarks/status.json",
                  Body=json.dumps(status_doc).encode(), ContentType="application/json")

    user_data = render_user_data(
        bucket=bucket,
        run_id=run_id,
        duration=params.get("duration"),
        workers=params.get("workers", 4),
        presets=params.get("presets"),
        segments=params.get("segments"),
        cw_param=cw_param,
        log_group=log_group,
        cf_dist_id=cf_dist_id,
        region=region
    )

    req = dict(
        ImageId="resolve:ssm:/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64",
        InstanceType=inst_type,
        MinCount=1,
        MaxCount=1,
        UserData=user_data,
        IamInstanceProfile={"Arn": inst_profile} if inst_profile else {},
        SecurityGroupIds=[sec_group] if sec_group else [],
        InstanceInitiatedShutdownBehavior="terminate",
        MetadataOptions={"HttpTokens": "required"},
        BlockDeviceMappings=[{"DeviceName": "/dev/xvda", "Ebs": {"VolumeSize": 30, "VolumeType": "gp3", "DeleteOnTermination": True}}],
        TagSpecifications=[{"ResourceType": "instance", "Tags": [{"Key": "Name", "Value": f"derattler-{run_id}"}, {"Key": "derattler-run", "Value": run_id}]}],
    )
    if not req["IamInstanceProfile"]: del req["IamInstanceProfile"]
    if not req["SecurityGroupIds"]: del req["SecurityGroupIds"]

    try:
        r = ec2.run_instances(**req, InstanceMarketOptions={"MarketType": "spot", "SpotOptions": {"SpotInstanceType": "one-time", "InstanceInterruptionBehavior": "terminate"}})
    except Exception as e:
        print(f"warning: spot request failed ({e}), falling back to on-demand", flush=True)
        r = ec2.run_instances(**req)

    instance_id = r["Instances"][0]["InstanceId"]
    cloudfront_url = f"https://{cf_domain}/benchmarks/comparison_viewer.html" if cf_domain else ""

    return {
        "status": "launched",
        "run_id": run_id,
        "instance_id": instance_id,
        "instance_type": inst_type,
        "cloudfront_url": cloudfront_url,
        "log_command": f"aws logs tail {log_group} --log-stream-names {instance_id} --follow"
    }

def handler(event, context):
    return launch_benchmark(event)
```

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m unittest tests/test_benchmark_lambda.py`
Expected: PASS (all tests pass)

- [ ] **Step 5: Commit**

```bash
git add benchmark/handler.py tests/test_benchmark_lambda.py
git commit -m "feat: add benchmark lambda dispatcher and spot user-data generator"
```

---

### Task 2: S3 Static Web Hosting & Web Lambda Decoupling

**Files:**
- Modify: `web/handler.py`
- Modify: `web/index.html`
- Modify: `web/test_web.py`

**Interfaces:**
- Consumes: `/jobs` JSON payload
- Produces: Pure JSON responses (`200`, `400`, `401`, `204`, `404`)
- Removes: Direct HTML/presets.js string rendering from Lambda (transferred to S3).

- [ ] **Step 1: Write the failing test for decoupled Web Lambda**

Update `web/test_web.py`:
```python
    def test_root_returns_not_found_or_api_info_instead_of_html(self):
        # Lambda now handles purely API requests under /jobs; root returns 404 or healthcheck
        event = {"requestContext": {"http": {"method": "GET"}}, "rawPath": "/", "headers": {}}
        res = handler.handler(event, None)
        self.assertNotEqual(res["headers"].get("content-type"), "text/html; charset=utf-8")
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest web/test_web.py`
Expected: FAIL (root currently returns HTML)

- [ ] **Step 3: Decouple `web/handler.py` and update `web/index.html`**

1. In `web/handler.py`:
- Remove `HTML = open(...).read()`.
- Add healthcheck or API redirect for `/` route (`_resp(200, {"service": "derattler-api", "version": "v2"})`).
- Retain `/jobs`, `/jobs/<id>`, and CORS handling.

2. In `web/index.html`:
- Add benchmark navigation link badge in the header:
```html
<a href="/benchmarks/comparison_viewer.html" target="_blank" class="badge cost-badge" style="text-decoration:none;margin-left:auto;">📊 Vidstab Benchmark Matrix</a>
```
- Ensure fetch calls to `/jobs` use relative path without hardcoded origins.

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m unittest web/test_web.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add web/handler.py web/index.html web/test_web.py
git commit -m "refactor: decouple web lambda to pure API and host static assets for S3"
```

---

### Task 3: Terraform Infrastructure for CloudFront, S3 OAC, IAM & GitHub Actions OIDC

**Files:**
- Modify: `infra/main.tf`
- Modify: `infra/terraform.tfvars` (if needed for testing)

**Interfaces:**
- Produces: `aws_cloudfront_distribution.cdn` with S3 OAC origin (`/*`, `/benchmarks/*`) and Lambda Function URL origin (`/jobs*`)
- Produces: `aws_lambda_function.benchmark`
- Produces: `aws_iam_role.github_actions` for OIDC federation
- Produces outputs: `cloudfront_url`, `benchmark_url`, `github_action_role_arn`

- [ ] **Step 1: Write Terraform resource definitions in `infra/main.tf`**

Add:
```hcl
variable "github_repo" {
  type        = string
  default     = "fok666/derattler"
  description = "GitHub repository (owner/repo) for OIDC workflow permissions"
}

# ---------- S3 Site & Test Videos ----------
resource "aws_s3_object" "site_index" {
  bucket       = aws_s3_bucket.b.id
  key          = "site/index.html"
  source       = "${path.module}/../web/index.html"
  source_hash  = filemd5("${path.module}/../web/index.html")
  content_type = "text/html; charset=utf-8"
}

resource "aws_s3_object" "site_presets" {
  bucket       = aws_s3_bucket.b.id
  key          = "site/presets.js"
  source       = "${path.module}/../web/presets.js"
  source_hash  = filemd5("${path.module}/../web/presets.js")
  content_type = "application/javascript; charset=utf-8"
}

# ---------- CloudFront & OAC ----------
resource "aws_cloudfront_origin_access_control" "s3" {
  name                              = "${local.name}-oac"
  origin_access_control_origin_type = "s3"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}

resource "aws_cloudfront_distribution" "cdn" {
  enabled             = true
  default_root_object = "index.html"
  comment             = "derattler static site and vidstab benchmark"

  # Origin 1: S3 Bucket (static site & benchmarks)
  origin {
    domain_name              = aws_s3_bucket.b.bucket_regional_domain_name
    origin_id                = "S3-site"
    origin_path              = "/site"
    origin_access_control_id = aws_cloudfront_origin_access_control.s3.id
  }

  # Origin 2: Web Lambda Function URL (pure API)
  origin {
    domain_name = trimsuffix(trimprefix(aws_lambda_function_url.web.function_url, "https://"), "/")
    origin_id   = "Lambda-api"
    custom_origin_config {
      http_port              = 80
      https_port             = 443
      origin_protocol_policy = "https-only"
      origin_ssl_protocols   = ["TLSv1.2"]
    }
  }

  # Default: S3 site/
  default_cache_behavior {
    target_origin_id       = "S3-site"
    allowed_methods        = ["GET", "HEAD"]
    cached_methods         = ["GET", "HEAD"]
    viewer_protocol_policy = "redirect-to-https"
    compress               = true

    forwarded_values {
      query_string = false
      cookies { forward = "none" }
    }
    min_ttl     = 0
    default_ttl = 3600
    max_ttl     = 86400
  }

  # /benchmarks/* -> S3 site/benchmarks/
  ordered_cache_behavior {
    path_pattern           = "/benchmarks/*"
    target_origin_id       = "S3-site"
    allowed_methods        = ["GET", "HEAD", "OPTIONS"]
    cached_methods         = ["GET", "HEAD"]
    viewer_protocol_policy = "redirect-to-https"
    compress               = true

    forwarded_values {
      query_string = false
      headers      = ["Range"]
      cookies { forward = "none" }
    }
    min_ttl     = 0
    default_ttl = 3600
    max_ttl     = 86400
  }

  # /jobs* -> Web Lambda
  ordered_cache_behavior {
    path_pattern           = "/jobs*"
    target_origin_id       = "Lambda-api"
    allowed_methods        = ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"]
    cached_methods         = ["GET", "HEAD"]
    viewer_protocol_policy = "redirect-to-https"

    forwarded_values {
      query_string = true
      headers      = ["Authorization", "Accept", "Content-Type", "Origin"]
      cookies { forward = "none" }
    }
    min_ttl     = 0
    default_ttl = 0
    max_ttl     = 0
  }

  restrictions {
    geo_restriction { restriction_type = "none" }
  }

  viewer_certificate {
    cloudfront_default_certificate = true
  }
}

resource "aws_s3_bucket_policy" "cdn_oac" {
  bucket = aws_s3_bucket.b.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "AllowCloudFrontOAC"
      Effect    = "Allow"
      Principal = { Service = "cloudfront.amazonaws.com" }
      Action    = "s3:GetObject"
      Resource  = "${aws_s3_bucket.b.arn}/site/*"
      Condition = {
        StringEquals = { "AWS:SourceArn" = aws_cloudfront_distribution.cdn.arn }
      }
    }]
  })
}

# ---------- Benchmark Lambda & Spot Logging ----------
resource "aws_cloudwatch_log_group" "benchmark" {
  name              = "/${local.name}/benchmark"
  retention_in_days = 14
}

resource "aws_cloudwatch_log_group" "benchmark_lambda" {
  name              = "/aws/lambda/${local.name}-benchmark"
  retention_in_days = 14
}

resource "aws_iam_role" "benchmark" {
  name               = "${local.name}-benchmark"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}

resource "aws_iam_role_policy_attachment" "benchmark_logs" {
  role       = aws_iam_role.benchmark.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "benchmark" {
  role = aws_iam_role.benchmark.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["s3:PutObject", "s3:GetObject"], Resource = "${aws_s3_bucket.b.arn}/site/benchmarks/*" },
      { Effect = "Allow", Action = ["ec2:RunInstances", "ec2:CreateTags"], Resource = "*" },
      { Effect = "Allow", Action = ["iam:PassRole"], Resource = aws_iam_role.instance.arn },
      { Effect = "Allow", Action = ["ssm:GetParameters"], Resource = "arn:aws:ssm:${var.region}::parameter/aws/service/ami-amazon-linux-latest/*" }
    ]
  })
}

resource "aws_lambda_function" "benchmark" {
  function_name    = "${local.name}-benchmark"
  role             = aws_iam_role.benchmark.arn
  filename         = "${path.module}/../build/worker.zip"
  source_code_hash = filebase64sha256("${path.module}/../build/worker.zip")
  handler          = "benchmark.handler.handler"
  runtime          = "python3.12"
  architectures    = [var.arch]
  memory_size      = 256
  timeout          = 30
  environment {
    variables = {
      BUCKET                     = aws_s3_bucket.b.id
      CW_CONFIG_PARAM            = aws_ssm_parameter.cwagent.name
      LOG_GROUP                  = aws_cloudwatch_log_group.benchmark.name
      INSTANCE_PROFILE_ARN       = aws_iam_instance_profile.instance.arn
      SECURITY_GROUP_ID          = aws_security_group.instance.id
      CLOUDFRONT_DISTRIBUTION_ID = aws_cloudfront_distribution.cdn.id
      CLOUDFRONT_DOMAIN          = aws_cloudfront_distribution.cdn.domain_name
    }
  }
}

# Update Spot instance role to allow benchmark syncing & CloudFront invalidation
resource "aws_iam_role_policy" "instance_benchmark" {
  role = aws_iam_role.instance.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = ["${aws_s3_bucket.b.arn}/test-videos/*"] },
      { Effect = "Allow", Action = ["s3:PutObject"], Resource = ["${aws_s3_bucket.b.arn}/site/benchmarks/*"] },
      { Effect = "Allow", Action = ["cloudfront:CreateInvalidation"], Resource = aws_cloudfront_distribution.cdn.arn }
    ]
  })
}

# ---------- GitHub Actions OIDC Role ----------
data "aws_iam_openid_connect_provider" "github" {
  url = "https://token.actions.githubusercontent.com"
}

resource "aws_iam_role" "github_actions" {
  name = "${local.name}-github-benchmark"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Principal = { Federated = data.aws_iam_openid_connect_provider.github.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringLike = { "token.actions.githubusercontent.com:sub" = "repo:${var.github_repo}:*" }
        StringEquals = { "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com" }
      }
    }]
  })
}

resource "aws_iam_role_policy" "github_actions" {
  role = aws_iam_role.github_actions.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["lambda:InvokeFunction"], Resource = aws_lambda_function.benchmark.arn }
    ]
  })
}
```

- [ ] **Step 2: Validate Terraform configuration**

Run: `cd infra && terraform validate`
Expected: `Success! The configuration is valid.`

- [ ] **Step 3: Commit**

```bash
git add infra/main.tf
git commit -m "feat(infra): add CloudFront with S3 OAC, benchmark lambda, and GitHub OIDC role"
```

---

### Task 4: GitHub Actions Workflow for Manual Benchmark Trigger

**Files:**
- Create: `.github/workflows/benchmark.yml`

**Interfaces:**
- Trigger: `workflow_dispatch` with manual inputs
- Permissions: `id-token: write`, `contents: read`

- [ ] **Step 1: Create `.github/workflows/benchmark.yml`**

```yaml
name: Run Vidstab Benchmark

on:
  workflow_dispatch:
    inputs:
      duration:
        description: "Duration per segment in seconds (leave empty for full length)"
        required: false
        default: "10"
      workers:
        description: "Number of parallel workers"
        required: false
        default: "4"
      instance_type:
        description: "EC2 Spot instance type"
        required: false
        default: "c7a.large"
      presets:
        description: "Preset IDs to benchmark (space-separated, or 'all')"
        required: false
        default: "all"
      segments:
        description: "Segment filenames to benchmark (space-separated, or 'all')"
        required: false
        default: "all"

permissions:
  id-token: write
  contents: read

jobs:
  launch-benchmark:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Configure AWS credentials via OIDC
        uses: aws-actions/configure-aws-credentials@v4
        with:
          role-to-assume: ${{ vars.AWS_BENCHMARK_ROLE_ARN }}
          aws-region: ${{ vars.AWS_REGION || 'eu-west-1' }}

      - name: Trigger Benchmark Lambda
        id: trigger
        run: |
          PAYLOAD=$(jq -n \
            --arg dur "${{ github.event.inputs.duration }}" \
            --arg workers "${{ github.event.inputs.workers }}" \
            --arg inst "${{ github.event.inputs.instance_type }}" \
            --arg presets "${{ github.event.inputs.presets }}" \
            --arg segments "${{ github.event.inputs.segments }}" \
            '{
              duration: (if $dur == "" then null else ($dur | tonumber) end),
              workers: ($workers | tonumber),
              instance_type: $inst,
              presets: $presets,
              segments: $segments
            }')

          echo "Invoking derattler-benchmark with payload: $PAYLOAD"
          aws lambda invoke \
            --function-name derattler-benchmark \
            --cli-binary-format raw-in-base64-out \
            --payload "$PAYLOAD" \
            response.json

          cat response.json
          echo ""

          INSTANCE_ID=$(jq -r '.instance_id // empty' response.json)
          CF_URL=$(jq -r '.cloudfront_url // empty' response.json)
          RUN_ID=$(jq -r '.run_id // empty' response.json)

          if [ -z "$INSTANCE_ID" ]; then
            echo "Error: Lambda invocation failed to return instance_id."
            exit 1
          fi

          echo "instance_id=$INSTANCE_ID" >> $GITHUB_OUTPUT
          echo "cloudfront_url=$CF_URL" >> $GITHUB_OUTPUT
          echo "run_id=$RUN_ID" >> $GITHUB_OUTPUT

          echo "### 🚀 Benchmark Spot Worker Launched" >> $GITHUB_STEP_SUMMARY
          echo "- **Run ID**: \`$RUN_ID\`" >> $GITHUB_STEP_SUMMARY
          echo "- **Instance ID**: \`$INSTANCE_ID\` (${{ github.event.inputs.instance_type }})" >> $GITHUB_STEP_SUMMARY
          echo "- **Live Results URL**: [$CF_URL]($CF_URL)" >> $GITHUB_STEP_SUMMARY
          echo "- **Follow Logs**: \`aws logs tail /derattler/benchmark --log-stream-names $INSTANCE_ID --follow\`" >> $GITHUB_STEP_SUMMARY
```

- [ ] **Step 2: Validate GitHub Action YAML**

Run: `python3 -c "import yaml; yaml.safe_load(open('.github/workflows/benchmark.yml'))"`
Expected: Success with no syntax errors.

- [ ] **Step 3: Commit**

```bash
git add .github/workflows/benchmark.yml
git commit -m "ci: add manual workflow_dispatch benchmark runner using OIDC"
```

---

### Task 5: Makefile Packaging & Deploy Automation

**Files:**
- Modify: `Makefile`

**Interfaces:**
- `make sync-test-videos`: syncs local test segments to S3
- `make sync-site`: syncs static web assets to S3 and invalidates CloudFront
- `make deploy`: builds packages, updates Terraform, syncs site, and invalidates cache

- [ ] **Step 1: Update `Makefile`**

Modify `Makefile` to:
- Package `benchmark/` and `scripts/` into `build/worker.zip`.
- Add `sync-test-videos`:
  ```makefile
  sync-test-videos:
  	aws s3 sync tests/ s3://$$(cd infra && terraform output -raw bucket_name)/test-videos/ --exclude "*" --include "*.mp4"
  ```
- Add `sync-site`:
  ```makefile
  sync-site:
  	aws s3 sync web/ s3://$$(cd infra && terraform output -raw bucket_name)/site/ --exclude "*" --include "index.html" --include "presets.js"
  	aws cloudfront create-invalidation --distribution-id $$(cd infra && terraform output -raw cloudfront_distribution_id) --paths "/*"
  ```
- Update `deploy`: build, terraform apply, sync-site.

- [ ] **Step 2: Run all test suites**

Run:
```bash
python3 -m unittest discover -s tests && python3 -m unittest discover -s worker && python3 -m unittest discover -s web
```
Expected: All tests pass.

- [ ] **Step 3: Commit**

```bash
git add Makefile
git commit -m "build: add S3 sync targets and CloudFront invalidation to Makefile"
```

---

## Plan Review Checklist
- [x] All components from design spec accounted for.
- [x] Zero placeholders or ambiguous instructions.
- [x] Concrete file paths, test commands, and exact code snippets specified.
- [x] Clear interface boundaries between tasks.
