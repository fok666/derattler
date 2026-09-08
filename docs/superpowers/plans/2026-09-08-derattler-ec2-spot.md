# derattler v2 — Spot EC2 for Long Videos Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Clips too long for Lambda run on a one-shot, self-terminating EC2 Spot instance, chosen automatically in the browser with a manual override.

**Architecture:** The browser estimates the clip's compute (duration × pixels) and posts `backend: "ec2"` or `"lambda"`; the web Lambda maps that to the S3 prefix `long/` or `in/`. The existing worker Lambda receives both prefixes: `in/` runs ffmpeg inline as today, `long/` calls `RunInstances` with a bash user-data that pulls the same `worker.zip` from `s3://bucket/code/`, heartbeats `out/{id}/started`, runs `handler.stabilize()`, uploads results or `error.txt`, and shuts the instance down (terminate).

**Tech Stack:** Python 3.12 (Lambda) / Python 3.9 stdlib (AL2023 instance), ffmpeg 7 static x86_64, AWS CLI v2 (preinstalled on AL2023), Terraform ~> 6, vanilla JS.

**Spec:** `docs/superpowers/specs/2026-09-08-derattler-ec2-spot-design.md`

## Global Constraints

- Instance: `c7a.large` (Terraform `var.instance_type`), AMI `resolve:ssm:/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64`, 30 GB gp3 root at `/dev/xvda`, IMDSv2 required, no key pair, spot `one-time` + `terminate`, `InstanceInitiatedShutdownBehavior=terminate`; on spot `ClientError` retry once on-demand.
- S3 prefixes: Lambda jobs `in/{id}/{name}`, EC2 jobs `long/{id}/{name}`, results `out/{id}/…`, code `code/worker.zip`. Lifecycle expires only `in/`, `long/`, `out/` (7 days).
- Heartbeat: instance re-puts `out/{id}/started` every 60 s. Web stale rule stays 16 min; message: `worker stopped reporting (Lambda 15-minute limit hit, or the spot instance was reclaimed)`.
- Runaway guard: `timeout 6h` around the Python call; `trap 'shutdown -h now' EXIT`.
- Instance IAM: `s3:GetObject` on `long/*` and `code/*`, `s3:PutObject` on `out/*`. Worker Lambda IAM adds `ec2:RunInstances`, `ec2:CreateTags`, `iam:PassRole` (instance role), `ssm:GetParameters` on the AMI alias parameter.
- Browser routing constant: `LAMBDA_BUDGET_MPS = 140` megapixel-seconds (measured 193 s per 22 s × 2.07 MP on Lambda x86_64 ⇒ ≈ 200 MP·s fit in 840 s; 70 % margin). Unknown metadata ⇒ EC2.
- Job JSON gains `backend: "lambda" | "ec2"`. `POST /jobs` body gains optional `backend`.
- `import boto3` stays inside functions in `worker/handler.py` so the instance's Python (no boto3) can import the module.
- Tests: stdlib `unittest` inside the Lambda image via `make test`. Commit after every task with `Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>`.

---

## File structure

| Path | Change |
|---|---|
| `worker/handler.py` | `USER_DATA` template, `launch()`, `handler()` branches on prefix |
| `worker/test_worker.py` | user-data rendering + `bash -n` syntax check |
| `web/handler.py` | `create_job(filename, backend)`, scan `long/`, `backend` field, stale message |
| `web/test_web.py` | prefix mapping test, stale message assertion |
| `web/index.html` | metadata probe, checkbox, backend badge |
| `infra/main.tf` | code object, per-prefix lifecycle, second notification, instance role/profile/SG, Lambda IAM + env, `instance_type` var, profile default `default` (user's change) |
| `README.md` | long jobs, cost, guard; profile comes from tfvars |

---

### Task 1: Worker — launch spot instance for `long/` keys

**Files:**
- Modify: `worker/handler.py`
- Modify: `worker/test_worker.py`

**Interfaces:**
- Produces: `USER_DATA: str` (format fields `bucket`, `key`, `job`, `code_key`, `region`), `launch(bucket: str, key: str, job: str) -> None`. Env consumed by `launch`: `INSTANCE_TYPE`, `INSTANCE_PROFILE_ARN`, `SECURITY_GROUP_ID`, `CODE_KEY`, `AWS_REGION`.

- [ ] **Step 1: Add the failing test** to `worker/test_worker.py` (keep the existing test)

```python
class UserDataTest(unittest.TestCase):
    def test_user_data_renders_job_and_guards(self):
        import handler
        ud = handler.USER_DATA.format(bucket="b", key="long/20260908-000000-abcd/x.mp4", job="20260908-000000-abcd",
                                      code_key="code/worker.zip", region="eu-west-1")
        self.assertTrue(ud.startswith("#!/bin/bash"))
        for needle in ("s3://$B/code/worker.zip", 'K="long/20260908-000000-abcd/x.mp4"', "O=out/20260908-000000-abcd",
                       "timeout 6h", "trap 'shutdown -h now' EXIT", "$O/started", "AWS_DEFAULT_REGION=eu-west-1",
                       "handler.stabilize("):
            self.assertIn(needle, ud)
        self.assertEqual(subprocess.run(["bash", "-n"], input=ud, text=True, capture_output=True).returncode, 0, "bash syntax")
```

- [ ] **Step 2: Run to verify it fails**

Run: `make test`
Expected: `AttributeError: module 'handler' has no attribute 'USER_DATA'`

- [ ] **Step 3: Implement** — add after `MARGIN_S = 60` in `worker/handler.py`:

```python
# ---- long jobs: one-shot spot instance running this same file ----
USER_DATA = """#!/bin/bash
# derattler long-job worker. Runs once; the instance terminates on shutdown (InstanceInitiatedShutdownBehavior=terminate).
trap 'shutdown -h now' EXIT
export AWS_DEFAULT_REGION={region}
B={bucket}; K="{key}"; O=out/{job}
cd /tmp || exit 1
aws s3 cp s3://$B/{code_key} worker.zip && python3 -m zipfile -e worker.zip . && chmod +x ffmpeg
touch hb; (while true; do aws s3 cp hb s3://$B/$O/started >/dev/null 2>&1; sleep 60; done) &
IN=in.${{K##*.}}
aws s3 cp "s3://$B/$K" "$IN" || {{ echo "download failed: s3://$B/$K" > err.txt; aws s3 cp err.txt s3://$B/$O/error.txt; exit 1; }}
timeout 6h python3 -c "import handler, time; handler.stabilize('$IN', 'stabilized.mp4', 'preview.mp4', time.monotonic() + 6 * 3600)" 2> err.txt
rc=$?
if [ $rc -eq 0 ]; then
  aws s3 cp stabilized.mp4 s3://$B/$O/stabilized.mp4 --content-type video/mp4
  aws s3 cp preview.mp4 s3://$B/$O/preview.mp4 --content-type video/mp4
else
  [ $rc -eq 124 ] && echo "timed out after 6 h" >> err.txt
  tail -c 4000 err.txt | aws s3 cp - s3://$B/$O/error.txt
fi
"""


def launch(bucket, key, job):
    """Start a one-shot spot instance for a long job; fall back to on-demand once if spot has no capacity."""
    import boto3
    ec2 = boto3.client("ec2")
    params = dict(
        ImageId="resolve:ssm:/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64",
        InstanceType=os.environ["INSTANCE_TYPE"], MinCount=1, MaxCount=1,
        UserData=USER_DATA.format(bucket=bucket, key=key, job=job, code_key=os.environ["CODE_KEY"], region=os.environ["AWS_REGION"]),
        IamInstanceProfile={"Arn": os.environ["INSTANCE_PROFILE_ARN"]},
        SecurityGroupIds=[os.environ["SECURITY_GROUP_ID"]],
        InstanceInitiatedShutdownBehavior="terminate",
        MetadataOptions={"HttpTokens": "required"},
        BlockDeviceMappings=[{"DeviceName": "/dev/xvda", "Ebs": {"VolumeSize": 30, "VolumeType": "gp3", "DeleteOnTermination": True}}],
        TagSpecifications=[{"ResourceType": "instance", "Tags": [{"Key": "Name", "Value": f"derattler-{job}"}, {"Key": "derattler-job", "Value": job}]}],
    )
    try:
        ec2.run_instances(**params, InstanceMarketOptions={"MarketType": "spot", "SpotOptions": {"SpotInstanceType": "one-time", "InstanceInterruptionBehavior": "terminate"}})
    except ec2.exceptions.ClientError as e:
        # ponytail: any spot ClientError falls back to on-demand once; narrow to specific codes when one shows up in error.txt
        print(f"spot launch failed ({e.response['Error']['Code']}), falling back to on-demand")
        ec2.run_instances(**params)
```

and change the start of `handler()`:

```python
def handler(event, context):
    import boto3
    s3 = boto3.client("s3")
    rec = event["Records"][0]["s3"]
    bucket, key = rec["bucket"]["name"], urllib.parse.unquote_plus(rec["object"]["key"])
    prefix, job = key.split("/")[:2]
    outp = f"out/{job}/"
    s3.put_object(Bucket=bucket, Key=outp + "started", Body=b"")
    if prefix == "long":  # too long for Lambda: hand it to a spot instance and return
        try:
            launch(bucket, key, job)
        except Exception as e:
            s3.put_object(Bucket=bucket, Key=outp + "error.txt", Body=f"could not start the spot instance: {e}".encode()[:4000])
        return
    work = f"/tmp/{job}"
    ... (unchanged from here)
```

- [ ] **Step 4: Run to verify it passes**

Run: `make test`
Expected: 2 worker tests `ok`.

- [ ] **Step 5: Commit**

```bash
git add worker/
git commit -m "feat: worker launches a one-shot spot instance for long/ jobs"
```

---

### Task 2: Web — backend routing, `long/` listing, stale message

**Files:**
- Modify: `web/handler.py`
- Modify: `web/test_web.py`

**Interfaces:**
- Produces: `create_job(filename: str, backend: str | None) -> dict` where `backend == "ec2"` ⇒ key prefix `long/`, anything else ⇒ `in/`. Job JSON gains `"backend"`. `derive()` unchanged except the stale message text.

- [ ] **Step 1: Update tests** in `web/test_web.py`

Change the env line to include fake credentials (presigning is local but needs a key pair):
```python
os.environ.update(BUCKET="test-bucket", APP_TOKEN="secret", AWS_DEFAULT_REGION="eu-west-1",
                  AWS_ACCESS_KEY_ID="AKIATEST", AWS_SECRET_ACCESS_KEY="testsecret")
```
Change the stale assertion: `self.assertIn("stopped reporting", err)`.
Add:
```python
class CreateJobTest(unittest.TestCase):
    def test_backend_picks_prefix(self):
        self.assertTrue(handler.create_job("a b.mp4", "ec2")["fields"]["key"].startswith("long/"))
        self.assertTrue(handler.create_job("a b.mp4", "lambda")["fields"]["key"].startswith("in/"))
        self.assertTrue(handler.create_job("a b.mp4", None)["fields"]["key"].endswith("/a_b.mp4"))
```

- [ ] **Step 2: Run to verify it fails**

Run: `make test`
Expected: `TypeError: create_job() takes 1 positional argument but 2 were given` and the stale-message assertion failing.

- [ ] **Step 3: Implement** in `web/handler.py`

`derive()` stale branch:
```python
            return "failed", "worker stopped reporting (Lambda 15-minute limit hit, or the spot instance was reclaimed)"
```
`list_jobs()` inner loop:
```python
            j = jobs.setdefault(p[1], {"id": p[1], "name": "?", "backend": "lambda", "out": {}})
            if p[0] in ("in", "long"):
                j["name"], j["backend"] = p[2], "ec2" if p[0] == "long" else "lambda"
            elif p[0] == "out":
                j["out"][p[2]] = o["LastModified"]
```
and the result dict: `r = {"id": j["id"], "name": j["name"], "backend": j["backend"], "status": status}`.

`create_job`:
```python
def create_job(filename, backend=None):
    name = UNSAFE.sub("_", os.path.basename(filename))[-100:] or "video"
    job_id = f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{secrets.token_hex(2)}"
    prefix = "long" if backend == "ec2" else "in"  # long/ → spot instance, in/ → Lambda (see worker)
    post = s3.generate_presigned_post(BUCKET, f"{prefix}/{job_id}/{name}",
                                      Conditions=[["content-length-range", 0, MAX_BYTES]], ExpiresIn=URL_TTL)
    return {"id": job_id, "backend": "ec2" if prefix == "long" else "lambda", **post}
```
`delete_job` prefixes: `(f"in/{job_id}/", f"long/{job_id}/", f"out/{job_id}/")`.
Router POST: `return _resp(200, create_job(str(body.get("filename", "video")), body.get("backend")))`.

- [ ] **Step 4: Run to verify it passes**

Run: `make test`
Expected: 6 web tests `ok`.

- [ ] **Step 5: Commit**

```bash
git add web/handler.py web/test_web.py
git commit -m "feat: web routes jobs to long/ (spot EC2) or in/ (Lambda) by backend"
```

---

### Task 3: UI — metadata estimate, checkbox, backend badge

**Files:**
- Modify: `web/index.html`

- [ ] **Step 1: Edit the upload card** — replace the `<div class="card row">` contents with:

```html
  <input type="file" id="file" accept="video/*">
  <label><input type="checkbox" id="long"> long video (spot EC2)</label>
  <button id="up">Stabilize</button>
  <span id="msg"></span>
  <a href="#" id="forget" class="right muted">forget token</a>
  <progress id="prog" value="0" max="100" hidden></progress>
```

- [ ] **Step 2: Add the probe** after the `$('#forget').onclick` line:

```js
// Lambda fits ≈ 200 megapixel·seconds (measured 193 s for 22 s × 1080×1920); 140 leaves a 30 % margin.
const LAMBDA_BUDGET_MPS = 140;
$('#file').onchange = () => {
  const f = $('#file').files[0];
  if (!f) return;
  const v = document.createElement('video');
  const url = URL.createObjectURL(f);
  const decide = (mps, why) => {
    $('#long').checked = mps == null || mps > LAMBDA_BUDGET_MPS;
    $('#msg').textContent = why + ($('#long').checked ? ' → spot EC2' : ' → Lambda');
    URL.revokeObjectURL(url);
  };
  v.preload = 'metadata';
  v.onloadedmetadata = () => decide(v.duration * v.videoWidth * v.videoHeight / 1e6, `${Math.round(v.duration)} s @ ${v.videoWidth}x${v.videoHeight}`);
  v.onerror = () => decide(null, 'could not read metadata');
  v.src = url;
};
```

- [ ] **Step 3: Send the backend and show it** — in the upload handler:
```js
    const job = await api('POST', '/jobs', {filename: f.name, backend: $('#long').checked ? 'ec2' : 'lambda'});
```
and in the job row template, after the status badge:
```js
<span class="badge">${j.backend}</span>
```

- [ ] **Step 4: Verify**

Run: `python3 -c "import html.parser; html.parser.HTMLParser().feed(open('web/index.html').read()); print('parsed')"` and `make test` (the `GET /` test serves the new page).

- [ ] **Step 5: Commit**

```bash
git add web/index.html
git commit -m "feat: UI estimates clip size and pre-selects spot EC2 for long videos"
```

---

### Task 4: Terraform + README, deploy

**Files:**
- Modify: `infra/main.tf`, `README.md`

- [ ] **Step 1: Variables** — after `variable "arch"`:
```hcl
variable "instance_type" { default = "c7a.large" } # long jobs: fastest single thread per $; spot ≈ $0.047/h in eu-west-1
```
Keep the user's `variable "profile" { default = "default" }` (profile now comes from terraform.tfvars).

- [ ] **Step 2: Storage** — replace the lifecycle resource and add the code object; add the second notification block:
```hcl
resource "aws_s3_bucket_lifecycle_configuration" "b" {
  bucket = aws_s3_bucket.b.id
  dynamic "rule" {
    for_each = toset(["in/", "long/", "out/"]) # code/ must survive
    content {
      id     = "expire-${trimsuffix(rule.value, "/")}"
      status = "Enabled"
      filter { prefix = rule.value }
      expiration { days = 7 }
      abort_incomplete_multipart_upload { days_after_initiation = 1 }
    }
  }
}

resource "aws_s3_object" "worker_code" { # pulled by spot instances; same zip the Lambda runs
  bucket = aws_s3_bucket.b.id
  key    = "code/worker.zip"
  source = "${path.module}/../build/worker.zip"
  source_hash = filemd5("${path.module}/../build/worker.zip") # not etag: multipart uploads never match a plain md5
}
```
In `aws_s3_bucket_notification.b` add:
```hcl
  lambda_function {
    lambda_function_arn = aws_lambda_function.worker.arn
    events              = ["s3:ObjectCreated:*"]
    filter_prefix       = "long/"
  }
```

- [ ] **Step 3: Instance IAM + network** — after the worker role policy:
```hcl
# ---------- spot instances for long jobs ----------
data "aws_iam_policy_document" "ec2_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "instance" {
  name               = "${local.name}-instance"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_role_policy" "instance" {
  role = aws_iam_role.instance.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = ["${aws_s3_bucket.b.arn}/long/*", "${aws_s3_bucket.b.arn}/code/*"] },
      { Effect = "Allow", Action = ["s3:PutObject"], Resource = "${aws_s3_bucket.b.arn}/out/*" },
    ]
  })
}

resource "aws_iam_instance_profile" "instance" {
  name = "${local.name}-instance"
  role = aws_iam_role.instance.name
}

data "aws_vpc" "default" { default = true }

resource "aws_security_group" "instance" {
  name        = "${local.name}-instance"
  description = "derattler spot worker: no ingress"
  vpc_id      = data.aws_vpc.default.id
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}
```
Worker Lambda policy statements to add:
```hcl
      { Effect = "Allow", Action = ["ec2:RunInstances", "ec2:CreateTags"], Resource = "*" },
      { Effect = "Allow", Action = ["iam:PassRole"], Resource = aws_iam_role.instance.arn },
      { Effect = "Allow", Action = ["ssm:GetParameters"], Resource = "arn:aws:ssm:${var.region}::parameter/aws/service/ami-amazon-linux-latest/*" },
```
Worker Lambda gets:
```hcl
  environment {
    variables = {
      INSTANCE_TYPE        = var.instance_type
      INSTANCE_PROFILE_ARN = aws_iam_instance_profile.instance.arn
      SECURITY_GROUP_ID    = aws_security_group.instance.id
      CODE_KEY             = aws_s3_object.worker_code.key
    }
  }
```
If `aws iam get-role --role-name AWSServiceRoleForEC2Spot` reports NoSuchEntity, also add:
```hcl
resource "aws_iam_service_linked_role" "spot" { aws_service_name = "spot.amazonaws.com" }
```

- [ ] **Step 4: README** — replace the Deploy comment `(profile fok666, eu-west-1)` with `(profile/region from infra/terraform.tfvars)`, add `profile = "fok666"` to the printf example, and add under Limits:
```markdown
- Long clips run on a one-shot `c7a.large` spot instance (≈ $0.047/h; a 10-min 1080p clip ≈ 1 h ≈ $0.05). The browser
  pre-ticks "long video" from the file's duration × resolution; toggle it if the guess is wrong. Hard cap 6 h per job; the
  instance terminates itself. If spot is reclaimed the job shows "failed" after 16 min of silence: tick the box and upload again.
```

- [ ] **Step 5: Validate and deploy**

Run: `make build && cd infra && terraform fmt && terraform validate && cd .. && make deploy` (auto-approve in the session).
Expected: `Apply complete`, ~8 added / 3 changed (lifecycle replaced, notification, worker lambda env + policy).

- [ ] **Step 6: Commit and push**

```bash
git add infra/main.tf README.md
git commit -m "feat: terraform for spot-instance long jobs; profile moves to tfvars"
git push
```

---

### Task 5: End-to-end on the live stack

- [ ] **Step 1: Force the 22 s sample through EC2** — `POST /jobs {"filename": "...", "backend": "ec2"}`, upload via the presigned POST (expect 204), key starts with `long/`.
- [ ] **Step 2: Observe** — within ~10 s the worker Lambda log shows the launch; `aws ec2 describe-instances --filters Name=tag:derattler-job,Values=<id>` shows `pending/running` with `InstanceLifecycle: spot`; `out/<id>/started` LastModified refreshes every ~60 s once booted; job goes `done` in ~3 min; instance state becomes `shutting-down/terminated`.
- [ ] **Step 3: Verify output** — download via `download_url`, probe with ffmpeg: `h264 1080x1920`, duration 22 s; preview `540x480`.
- [ ] **Step 4: Failure path** — upload `README.md` as `bogus-long.mp4` with `backend: "ec2"`: expect `failed` with `moov atom not found` in the error and the instance terminated; delete the job.
- [ ] **Step 5: Confirm no instances left running** — `describe-instances` with state `pending,running` returns nothing.

---

## Self-review

- **Spec coverage:** routing (T2/T3), `long/` prefix + notification (T2/T4), launch with spot→on-demand fallback (T1), code delivery via `code/worker.zip` (T4 + user-data in T1), heartbeat + stale message (T1/T2), 6 h guard + trap + terminate (T1), IAM/SG/IMDSv2/no key pair (T1/T4), lifecycle scoping (T4), README (T4), e2e (T5). Service-linked role handled conditionally in T4.
- **Placeholders:** the only `...` is the explicit "unchanged from here" marker in T1 Step 3 pointing at existing code.
- **Consistency:** `USER_DATA` fields `bucket/key/job/code_key/region` match `launch()`; env names `INSTANCE_TYPE/INSTANCE_PROFILE_ARN/SECURITY_GROUP_ID/CODE_KEY` match T4; `backend` values `"ec2"/"lambda"` match T2/T3; prefixes `in/long/out/code` match T2/T4.
