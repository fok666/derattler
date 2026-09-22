# Spot EC2 Only Architecture & Queue Handler Initialization Watch Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Unify video processing on Spot EC2 instances for all clips, downsize the worker Lambda to a lightweight queue handler, and enhance `ensure_workers()` to watch for instance initialization to prevent premature scaling.

**Architecture:** All clip uploads target `in/{job_id}/{name}` and trigger the downsized `derattler-worker` Lambda. The Lambda writes `out/{id}/started`, pushes a job message to SQS, and invokes `ensure_workers()`. `ensure_workers()` checks EC2 worker instance states and `LaunchTime` (< 90s window); if any instance is initializing, scaling is paused so the booting instance can process messages. An instance pool running `sqs_worker.py` on Spot EC2 executes jobs concurrently, and idle instances terminate automatically.

**Tech Stack:** Python 3.12, AWS Lambda, SQS, EC2 Spot (r8a.large), Terraform (AWS Provider ~> 6.0), Vanilla JS/HTML frontend.

**Spec:** `docs/superpowers/specs/2026-09-22-spot-ec2-only-queue-init-watch-design.md`

## Global Constraints

- Target AWS Region is `eu-west-1`.
- Spot instance role tag is `derattler-role: worker`.
- Default instance type is `r8a.large` (2 vCPUs).
- `INITIALIZING_WINDOW_S = 90`.
- Worker Lambda memory: 256 MB; timeout: 60s.
- No ffmpeg processing inside AWS Lambda.

---

### Task 1: Worker Queue Handler & Initialization Watch

**Files:**
- Modify: `worker/handler.py`
- Test: `worker/test_worker.py`

**Interfaces:**
- Consumes: S3 `ObjectCreated` event for `in/{job_id}/{filename}`.
- Produces: `handler(event, context)` enqueuing to SQS; `ensure_workers(queue_url)` with 90s initialization window check.

- [ ] **Step 1: Write unit tests for initialization watching and unified enqueueing**

In `worker/test_worker.py`, add test cases to `EnqueueTest`:
```python
    @unittest.mock.patch.dict(os.environ, {
        "QUEUE_URL": "https://sqs/q", "INSTANCE_TYPE": "r8a.large",
        "INSTANCE_PROFILE_ARN": "arn:aws:iam::123:instance-profile/derattler-instance",
        "SECURITY_GROUP_ID": "sg-abc", "CODE_KEY": "code/worker.zip",
        "AWS_REGION": "eu-west-1", "CW_CONFIG_PARAM": "/derattler/cwagent-config",
        "LOG_GROUP": "/derattler/instance", "MAX_INSTANCES": "3",
    })
    @unittest.mock.patch("handler.boto3")
    def test_ensure_workers_suppresses_launch_when_instance_pending(self, mock_boto3):
        import datetime as dt, handler
        mock_sqs = unittest.mock.MagicMock()
        mock_ec2 = unittest.mock.MagicMock()
        mock_ec2.describe_instances.return_value = {"Reservations": [{
            "Instances": [{
                "InstanceId": "i-pending",
                "State": {"Name": "pending"},
                "LaunchTime": dt.datetime.now(dt.timezone.utc),
                "CpuOptions": {"CoreCount": 1, "ThreadsPerCore": 2},
            }]
        }]}
        mock_sqs.get_queue_attributes.return_value = {"Attributes": {"ApproximateNumberOfMessagesVisible": "5"}}
        mock_boto3.client.side_effect = lambda svc: {"sqs": mock_sqs, "ec2": mock_ec2}[svc]

        handler.ensure_workers("https://sqs/q")
        mock_ec2.run_instances.assert_not_called()

    @unittest.mock.patch.dict(os.environ, {
        "QUEUE_URL": "https://sqs/q", "INSTANCE_TYPE": "r8a.large",
        "INSTANCE_PROFILE_ARN": "arn:aws:iam::123:instance-profile/derattler-instance",
        "SECURITY_GROUP_ID": "sg-abc", "CODE_KEY": "code/worker.zip",
        "AWS_REGION": "eu-west-1", "CW_CONFIG_PARAM": "/derattler/cwagent-config",
        "LOG_GROUP": "/derattler/instance", "MAX_INSTANCES": "3",
    })
    @unittest.mock.patch("handler.boto3")
    def test_ensure_workers_suppresses_launch_when_instance_recently_launched(self, mock_boto3):
        import datetime as dt, handler
        mock_sqs = unittest.mock.MagicMock()
        mock_ec2 = unittest.mock.MagicMock()
        # Instance is running but booted only 30 seconds ago (< 90s window)
        mock_ec2.describe_instances.return_value = {"Reservations": [{
            "Instances": [{
                "InstanceId": "i-recent",
                "State": {"Name": "running"},
                "LaunchTime": dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=30),
                "CpuOptions": {"CoreCount": 1, "ThreadsPerCore": 2},
            }]
        }]}
        mock_sqs.get_queue_attributes.return_value = {"Attributes": {"ApproximateNumberOfMessagesVisible": "5"}}
        mock_boto3.client.side_effect = lambda svc: {"sqs": mock_sqs, "ec2": mock_ec2}[svc]

        handler.ensure_workers("https://sqs/q")
        mock_ec2.run_instances.assert_not_called()

    @unittest.mock.patch.dict(os.environ, {
        "QUEUE_URL": "https://sqs/q", "INSTANCE_TYPE": "r8a.large",
        "INSTANCE_PROFILE_ARN": "arn:aws:iam::123:instance-profile/derattler-instance",
        "SECURITY_GROUP_ID": "sg-abc", "CODE_KEY": "code/worker.zip",
        "AWS_REGION": "eu-west-1", "CW_CONFIG_PARAM": "/derattler/cwagent-config",
        "LOG_GROUP": "/derattler/instance", "MAX_INSTANCES": "3",
    })
    @unittest.mock.patch("handler.boto3")
    def test_ensure_workers_launches_when_running_instance_is_mature_and_queue_deep(self, mock_boto3):
        import datetime as dt, handler
        mock_sqs = unittest.mock.MagicMock()
        mock_ec2 = unittest.mock.MagicMock()
        # Instance is running and was launched 120 seconds ago (> 90s window)
        mock_ec2.describe_instances.return_value = {"Reservations": [{
            "Instances": [{
                "InstanceId": "i-mature",
                "State": {"Name": "running"},
                "LaunchTime": dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=120),
                "CpuOptions": {"CoreCount": 1, "ThreadsPerCore": 2},
            }]
        }]}
        mock_sqs.get_queue_attributes.return_value = {"Attributes": {"ApproximateNumberOfMessagesVisible": "5"}}
        mock_ec2.run_instances.return_value = {"Instances": [{"InstanceId": "i-new"}]}
        mock_boto3.client.side_effect = lambda svc: {"sqs": mock_sqs, "ec2": mock_ec2}[svc]

        handler.ensure_workers("https://sqs/q")
        mock_ec2.run_instances.assert_called_once()
```

- [ ] **Step 2: Run test to verify failure**

Run: `mkdir -p build/tmp && TMPDIR=$(pwd)/build/tmp FF_LOG=$(pwd)/build/tmp/ff.log python3 -m unittest worker/test_worker.py -v`
Expected: FAIL (AttributeError or assertion failure because `ensure_workers` doesn't check `LaunchTime` or state).

- [ ] **Step 3: Implement initialization watching and simplify Lambda handler**

In `worker/handler.py`:
1. Define `INITIALIZING_WINDOW_S = 90`.
2. Update `ensure_workers(queue_url)`:
```python
INITIALIZING_WINDOW_S = 90  # instances launched within 90s are still booting / initializing user-data


def ensure_workers(queue_url):
    """Check active worker instances vs queue depth; launch a new instance if needed, watching initialization."""
    ec2 = boto3.client("ec2")
    sqs = boto3.client("sqs")
    max_instances = int(os.environ.get("MAX_INSTANCES", "3"))

    now = dt.datetime.now(dt.timezone.utc) if "dt" in globals() else __import__("datetime").datetime.now(__import__("datetime").timezone.utc)

    # Count running/pending worker instances and their vCPUs
    resp = ec2.describe_instances(Filters=[
        {"Name": "tag:derattler-role", "Values": ["worker"]},
        {"Name": "instance-state-name", "Values": ["pending", "running"]},
    ])
    instances = [i for r in resp["Reservations"] for i in r["Instances"]]
    active_vcpus = sum(i.get("CpuOptions", {}).get("CoreCount", 1) * i.get("CpuOptions", {}).get("ThreadsPerCore", 2) for i in instances)
    instance_count = len(instances)

    # Check for instances that are still initializing (state == 'pending' or LaunchTime < INITIALIZING_WINDOW_S)
    initializing = []
    for i in instances:
        state_name = i.get("State", {}).get("Name", "")
        launch_time = i.get("LaunchTime")
        age_s = (now - launch_time).total_seconds() if launch_time else 999
        if state_name == "pending" or age_s < INITIALIZING_WINDOW_S:
            initializing.append((i.get("InstanceId"), state_name, age_s))

    # Check queue depth
    attrs = sqs.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["ApproximateNumberOfMessagesVisible"])
    pending = int(attrs["Attributes"].get("ApproximateNumberOfMessagesVisible", "0"))

    _log(f"ensure_workers: {instance_count} instances ({active_vcpus} vCPUs, {len(initializing)} initializing), {pending} pending jobs, max {max_instances}")

    if initializing:
        _log(f"waiting for initializing worker(s) {initializing} before launching extra instances")
        return

    if pending > active_vcpus and instance_count < max_instances:
        _log("launching new worker instance")
        launch(queue_url)
```
3. Update `handler(event, context)` in `worker/handler.py`:
```python
def handler(event, context):
    import boto3
    s3 = boto3.client("s3")
    rec = event["Records"][0]["s3"]
    bucket, key = rec["bucket"]["name"], urllib.parse.unquote_plus(rec["object"]["key"])
    parts = key.split("/")
    job = parts[1] if len(parts) > 1 else key
    outp = f"out/{job}/"
    _log(f"job {job}: {key} ({rec['object'].get('size', 0) / 1e6:.0f} MB) -> enqueuing to SQS for spot instance")
    s3.put_object(Bucket=bucket, Key=outp + "started", Body=b"")
    try:
        enqueue_and_ensure(bucket, key, job)
    except Exception as e:
        _log(f"job {job}: enqueue failed: {e}")
        s3.put_object(Bucket=bucket, Key=outp + "error.txt", Body=f"could not enqueue the job: {e}".encode()[:4000])
```

- [ ] **Step 4: Run test to verify it passes**

Run: `mkdir -p build/tmp && TMPDIR=$(pwd)/build/tmp FF_LOG=$(pwd)/build/tmp/ff.log python3 -m unittest worker/test_worker.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
GIT_CONFIG_GLOBAL=/dev/null git add worker/handler.py worker/test_worker.py
GIT_CONFIG_GLOBAL=/dev/null git commit -m "feat(worker): watch instance initialization in queue handler and unify SQS enqueueing"
```

---

### Task 2: Web API Handler Updates

**Files:**
- Modify: `web/handler.py`
- Test: `web/test_web.py`

**Interfaces:**
- Consumes: HTTP request `POST /jobs`, `GET /jobs`, `DELETE /jobs/{id}`.
- Produces: `create_job` always returning prefix `in/` and backend `"ec2"`; `estimate_job` and `calculate_actual` using EC2 rates.

- [ ] **Step 1: Update unit tests in `web/test_web.py`**

Update `test_backend_picks_prefix` and add test verifying unified `in/` and `ec2` routing:
```python
    def test_backend_always_picks_in_prefix_and_ec2(self):
        self.assertTrue(handler.create_job("a b.mp4", "ec2")["fields"]["key"].startswith("in/"))
        self.assertEqual(handler.create_job("a b.mp4", "ec2")["backend"], "ec2")
        self.assertTrue(handler.create_job("a b.mp4", None)["fields"]["key"].startswith("in/"))
        self.assertEqual(handler.create_job("a b.mp4", None)["backend"], "ec2")
        self.assertTrue(handler.create_job("a b.mp4", "lambda")["fields"]["key"].startswith("in/"))
        self.assertEqual(handler.create_job("a b.mp4", "lambda")["backend"], "ec2")
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest web/test_web.py -v`
Expected: FAIL (because `backend == 'ec2'` currently produces `long/` and `lambda` produces `in/` with backend `lambda`).

- [ ] **Step 3: Update `web/handler.py`**

1. In `create_job()`:
   Always use `prefix = "in"`, backend = `"ec2"`.
2. In `estimate_job()`:
   Always calculate with EC2 Spot pricing ($0.047/h + 50s boot):
```python
def estimate_job(backend="ec2", duration_s=None, width=None, height=None, downscale=False, file_size=None):
    if duration_s is not None and width is not None and height is not None:
        if downscale and (width >= 3840 or height >= 2160):
            effective_mps = (duration_s * (width * height + 1920 * 1080) / 2) / 1e6
        else:
            effective_mps = (duration_s * width * height) / 1e6
    elif file_size:
        dur = file_size / (1.875 * 1024 * 1024)
        effective_mps = (dur * 1920 * 1080) / 1e6
    else:
        effective_mps = (30 * 1920 * 1080) / 1e6

    est_duration_s = max(60, round(EC2_BOOT_TIME_S + effective_mps * 1.53))
    est_cost_usd = round(est_duration_s * EC2_SPOT_RATE_PER_SEC, 4)
    return est_duration_s, est_cost_usd
```
3. In `calculate_actual()`:
   Always calculate using EC2 rate:
```python
    dur = max(0, int((now - t_start).total_seconds())) if "stabilized.mp4" not in out and "error.txt" not in out else max(1, int(((out.get("stabilized.mp4") or out.get("error.txt")) - t_start).total_seconds()))
    cost = round((dur + EC2_BOOT_TIME_S) * EC2_SPOT_RATE_PER_SEC, 4)
    return dur, cost
```
4. In `list_jobs()`:
   Default `j = jobs.setdefault(p[1], {"id": p[1], "name": "?", "backend": "ec2", "out": {}, "meta": None, "size": 0})`.
   When `p[0] in ("in", "long")`: set `j["backend"] = "ec2"`.

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m unittest web/test_web.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
GIT_CONFIG_GLOBAL=/dev/null git add web/handler.py web/test_web.py
GIT_CONFIG_GLOBAL=/dev/null git commit -m "feat(web): unify job routing to in/ prefix and spot EC2 backend"
```

---

### Task 3: Frontend UI (`site/index.html`)

**Files:**
- Modify: `site/index.html`

**Interfaces:**
- Consumes: User file selection and upload button click.
- Produces: Direct POST to `/jobs` with `backend: 'ec2'`, displaying Spot EC2 duration and cost estimates.

- [ ] **Step 1: Remove "long video" checkbox and update estimation logic**

1. In `site/index.html`:
   - Remove line: `<label><input type="checkbox" id="long"> long video (spot EC2)</label>`.
   - Update `estimateCompute`:
```javascript
function estimateCompute(duration, width, height, downscale) {
  let effectiveMps;
  if (downscale && (width >= 3840 || height >= 2160)) {
    effectiveMps = (duration * (width * height + 1920 * 1080) / 2) / 1e6;
  } else {
    effectiveMps = (duration * width * height) / 1e6;
  }
  const dur = Math.max(60, Math.round(50 + effectiveMps * 1.53));
  const cost = dur * (0.047 / 3600);
  return { dur, cost };
}
```
   - Update `updateUploadEstimate`:
```javascript
function updateUploadEstimate() {
  if (!currentVideoMeta) return;
  const { duration, width, height } = currentVideoMeta;
  const ds = !$('#dsWrap').hidden && $('#downscale').checked;
  const est = estimateCompute(duration, width, height, ds);
  $('#msg').innerHTML = `${Math.round(duration)}s @ ${width}x${height} &rarr; <b>Spot EC2</b> &middot; Est: ~${fmtDuration(est.dur)} &middot; Est. cost: ~${fmtCost(est.cost)}`;
}
```
   - In `#file.onchange`:
     Remove `LAMBDA_BUDGET_MPS` check and `$('#long').checked = ...`.
   - In `#up.onclick`:
     Change `backend: $('#long').checked ? 'ec2' : 'lambda'` to `backend: 'ec2'`.

- [ ] **Step 2: Commit**

```bash
GIT_CONFIG_GLOBAL=/dev/null git add site/index.html
GIT_CONFIG_GLOBAL=/dev/null git commit -m "feat(site): remove long video toggle and unify UI on Spot EC2"
```

---

### Task 4: Infrastructure & Terraform Configuration

**Files:**
- Modify: `infra/main.tf`
- Modify: `README.md`

**Interfaces:**
- Consumes: Terraform AWS provider.
- Produces: Downsized worker Lambda resource (256MB, 60s), S3 notifications filtered strictly on `in/`.

- [ ] **Step 1: Update `infra/main.tf`**

1. In `aws_s3_bucket_lifecycle_configuration.b`:
   Change `for_each = toset(["in/", "long/", "out/"])` to `for_each = toset(["in/", "out/"])`.
2. In `aws_s3_bucket_notification.b`:
   Remove the second `lambda_function` block that filters on `long/`. Only keep `filter_prefix = "in/"`.
3. In `aws_iam_role_policy.instance`:
   In `s3:GetObject` statement, change `"${aws_s3_bucket.b.arn}/long/*"` to `"${aws_s3_bucket.b.arn}/in/*"`.
4. In `aws_lambda_function.worker`:
   Change:
   - `memory_size = 256`
   - `timeout = 60`
   - Remove `ephemeral_storage { size = 10240 }`.

- [ ] **Step 2: Format and validate Terraform**

Run:
```bash
cd infra && TF_CLI_CONFIG_FILE=/dev/null terraform fmt
```

- [ ] **Step 3: Update `README.md`**

Update `README.md` architecture description and limits section to reflect that all clips are processed by Spot EC2 instances via SQS, and Lambda is purely the queue handler / scaler.

- [ ] **Step 4: Commit**

```bash
GIT_CONFIG_GLOBAL=/dev/null git add infra/main.tf README.md
GIT_CONFIG_GLOBAL=/dev/null git commit -m "feat(infra): downsize worker lambda and clean up S3 notifications and IAM for spot-only architecture"
```

---

### Task 5: Full Test Suite & End-to-End Validation

**Files:**
- Modify: (as needed for any regressions)

- [ ] **Step 1: Run web tests**

Run: `python3 -m unittest discover -s web -v`
Expected: ALL PASS.

- [ ] **Step 2: Run worker tests**

Run: `mkdir -p build/tmp && TMPDIR=$(pwd)/build/tmp FF_LOG=$(pwd)/build/tmp/ff.log python3 -m unittest test_worker.VidstabFilterTest test_worker.UserDataTest test_worker.EnqueueTest test_sqs_worker.CpuAllocatorTest test_sqs_worker.IdleShutdownTest -v`
Expected: ALL PASS.

- [ ] **Step 3: Commit any test adjustments**

```bash
GIT_CONFIG_GLOBAL=/dev/null git status
```
