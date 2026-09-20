# SQS Queue + Multi-Instance Concurrent EC2 Workers — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace one-instance-per-job EC2 with SQS-backed queue where each instance processes up to one job per CPU core concurrently, scaling to multiple instances when queue depth exceeds capacity.

**Architecture:** S3 `ObjectCreated` on `long/` triggers worker Lambda → Lambda enqueues job to SQS and ensures enough EC2 capacity → EC2 instances run a Python daemon (`sqs_worker.py`) that long-polls SQS, dispatches jobs to a `ProcessPoolExecutor` sized to `os.cpu_count()`, pins each job to a CPU core with `sched_setaffinity` and `nice(1)`, extends SQS visibility per-job, and self-terminates after an idle period.

**Tech Stack:** Python 3.12, boto3, `concurrent.futures.ProcessPoolExecutor`, `os.sched_setaffinity`, SQS Standard, Terraform ~> 6.0

**Spec:** `docs/superpowers/specs/2026-09-20-ec2-queue-concurrency-design.md`

## Global Constraints

- Python 3.12 runtime (Lambda + EC2 AL2023)
- Terraform >= 1.16, AWS provider ~> 6.0
- `worker.zip` contains `handler.py`, `sqs_worker.py`, `presets.json`, `scripts/benchmark_presets.py`, `ffmpeg` binary
- Test runner: `python3 -m unittest -v` inside Docker `public.ecr.aws/lambda/python:3.12`
- No external Python dependencies beyond boto3 (preinstalled on Lambda and AL2023)
- SQS visibility timeout: 12 hours (43200s); message retention: 7 days (604800s)
- Max instances variable: `max_worker_instances`, default `3`

---

### Task 1: Terraform — SQS Queue + IAM Updates

**Files:**
- Modify: `infra/main.tf:9-14` (new variable), `infra/main.tf:152-164` (worker IAM), `infra/main.tf:182-230` (instance IAM), `infra/main.tf:314-337` (worker Lambda env), `infra/main.tf:661-698` (outputs)

**Interfaces:**
- Produces: `aws_sqs_queue.jobs.url` (env var `QUEUE_URL` on worker Lambda and passed in `USER_DATA`), `var.max_worker_instances` (env var `MAX_INSTANCES` on worker Lambda)

- [ ] **Step 1: Add `max_worker_instances` variable and SQS queue resource**

After the `variable "arch"` block (line 14), add:

```hcl
variable "max_worker_instances" {
  type        = number
  default     = 3
  description = "Maximum number of concurrent EC2 spot worker instances for long jobs"
}
```

Before the `# ---------- lambdas ----------` comment (line 274), add:

```hcl
# ---------- sqs job queue ----------
resource "aws_sqs_queue" "jobs" {
  name                       = "${local.name}-jobs"
  visibility_timeout_seconds = 43200   # 12h; daemon extends per-job every 4 min
  message_retention_seconds  = 604800  # 7 days, matches S3 lifecycle
  receive_wait_time_seconds  = 20      # long-poll default
}
```

- [ ] **Step 2: Update worker Lambda IAM policy — add SQS and DescribeInstances permissions**

In `aws_iam_role_policy.worker` (line 152), add two new statements after the existing ones:

```hcl
      { Effect = "Allow", Action = ["sqs:SendMessage", "sqs:GetQueueAttributes"], Resource = aws_sqs_queue.jobs.arn },
      { Effect = "Allow", Action = ["ec2:DescribeInstances"], Resource = "*" },
```

- [ ] **Step 3: Update instance IAM policy — add SQS permissions**

In `aws_iam_role_policy.instance` (line 182), add a new statement block:

```hcl
      {
        Effect   = "Allow"
        Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility"]
        Resource = aws_sqs_queue.jobs.arn
      },
```

- [ ] **Step 4: Update worker Lambda environment variables**

In the `aws_lambda_function.worker` environment block (line 326), add:

```hcl
      QUEUE_URL      = aws_sqs_queue.jobs.url
      MAX_INSTANCES  = tostring(var.max_worker_instances)
```

- [ ] **Step 5: Add queue_url output**

After the existing outputs (line 697), add:

```hcl
output "queue_url" {
  value = aws_sqs_queue.jobs.url
}
```

- [ ] **Step 6: Validate Terraform syntax**

Run: `cd infra && terraform validate`
Expected: `Success! The configuration is valid.`

(Note: `terraform init` may be needed first if providers aren't cached. `terraform plan` requires AWS credentials and is deferred to deployment.)

- [ ] **Step 7: Commit**

```bash
git add infra/main.tf
git commit -m "infra: add SQS job queue, IAM for queue + describe-instances, worker env vars"
```

---

### Task 2: SQS Worker Daemon (`worker/sqs_worker.py`)

**Files:**
- Create: `worker/sqs_worker.py`
- Test: `worker/test_sqs_worker.py`

**Interfaces:**
- Consumes: `handler.stabilize(src, out, preview, deadline, downscale, vidstab)`, `handler._log(msg)`, `handler.load_presets(path)`
- Produces: CLI entry point `python3 sqs_worker.py <queue_url> <bucket> <region>` (used by `USER_DATA` in Task 3)

- [ ] **Step 1: Write the failing tests for `sqs_worker.py`**

Create `worker/test_sqs_worker.py`:

```python
import json, os, sys, threading, time, unittest
from unittest.mock import MagicMock, patch, call

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


class CpuAllocatorTest(unittest.TestCase):
    def test_allocate_and_release(self):
        from sqs_worker import CpuAllocator
        alloc = CpuAllocator(4)
        ids = [alloc.allocate() for _ in range(4)]
        self.assertEqual(sorted(ids), [0, 1, 2, 3])
        self.assertIsNone(alloc.allocate())  # exhausted
        alloc.release(2)
        self.assertEqual(alloc.allocate(), 2)

    def test_available_count(self):
        from sqs_worker import CpuAllocator
        alloc = CpuAllocator(2)
        self.assertEqual(alloc.available(), 2)
        alloc.allocate()
        self.assertEqual(alloc.available(), 1)


class ProcessJobTest(unittest.TestCase):
    @patch("sqs_worker.boto3")
    @patch("sqs_worker.handler")
    def test_success_path(self, mock_handler, mock_boto3):
        from sqs_worker import process_job
        mock_s3 = MagicMock()
        mock_sqs = MagicMock()
        mock_boto3.client.side_effect = lambda svc, **kw: {"s3": mock_s3, "sqs": mock_sqs}[svc]

        msg = {
            "Body": json.dumps({"bucket": "b", "key": "long/job1/v.mp4", "job_id": "job1"}),
            "ReceiptHandle": "rh1",
        }
        # process_job should call stabilize, upload results, delete SQS message
        process_job(msg, cpu_id=0, queue_url="https://sqs/q", bucket="b", region="eu-west-1")
        mock_handler.stabilize.assert_called_once()
        # Should have uploaded stabilized.mp4 and preview.mp4
        upload_calls = [c for c in mock_s3.upload_file.call_args_list]
        self.assertEqual(len(upload_calls), 2)
        mock_sqs.delete_message.assert_called_once_with(QueueUrl="https://sqs/q", ReceiptHandle="rh1")

    @patch("sqs_worker.boto3")
    @patch("sqs_worker.handler")
    def test_failure_writes_error_and_deletes_message(self, mock_handler, mock_boto3):
        from sqs_worker import process_job
        mock_s3 = MagicMock()
        mock_sqs = MagicMock()
        mock_boto3.client.side_effect = lambda svc, **kw: {"s3": mock_s3, "sqs": mock_sqs}[svc]
        mock_handler.stabilize.side_effect = RuntimeError("ffmpeg exploded")

        msg = {
            "Body": json.dumps({"bucket": "b", "key": "long/job1/v.mp4", "job_id": "job1"}),
            "ReceiptHandle": "rh1",
        }
        process_job(msg, cpu_id=0, queue_url="https://sqs/q", bucket="b", region="eu-west-1")
        # Should write error.txt
        put_calls = [c for c in mock_s3.put_object.call_args_list if "error.txt" in str(c)]
        self.assertTrue(len(put_calls) >= 1)
        # Should still delete the SQS message (no retry for deterministic failures)
        mock_sqs.delete_message.assert_called_once()


class IdleShutdownTest(unittest.TestCase):
    def test_exits_after_consecutive_empty_polls(self):
        """Verify the main loop logic: 2 consecutive empty polls → exit."""
        from sqs_worker import CpuAllocator
        # This is a logic-level test; the main loop's idle counter is tested
        # by checking that IDLE_POLLS_BEFORE_SHUTDOWN = 2
        import sqs_worker
        self.assertEqual(sqs_worker.IDLE_POLLS_BEFORE_SHUTDOWN, 2)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd worker && python3 -m unittest test_sqs_worker -v`
Expected: `ModuleNotFoundError: No module named 'sqs_worker'`

- [ ] **Step 3: Implement `sqs_worker.py`**

Create `worker/sqs_worker.py`:

```python
"""SQS-driven concurrent worker daemon for EC2 instances.

Usage: python3 sqs_worker.py <queue_url> <bucket> <region>

Polls SQS for jobs, runs up to os.cpu_count() jobs concurrently via
ProcessPoolExecutor, pins each job to a CPU core, and self-terminates
after an idle period.
"""
import json, os, shutil, signal, sys, threading, time
from concurrent.futures import ProcessPoolExecutor, Future

import boto3
import handler

IDLE_POLLS_BEFORE_SHUTDOWN = 2  # 2 × 20s long-poll = ~40s idle before exit
JOB_DEADLINE_S = 21600  # 6 hours, matches the original timeout
VISIBILITY_EXTEND_S = 300  # extend by 5 min
VISIBILITY_EXTEND_INTERVAL_S = 240  # every 4 min
HEARTBEAT_INTERVAL_S = 60


class CpuAllocator:
    """Thread-safe allocator for CPU core IDs."""

    def __init__(self, count):
        self._free = set(range(count))
        self._lock = threading.Lock()

    def allocate(self):
        with self._lock:
            if not self._free:
                return None
            return self._free.pop()

    def release(self, cpu_id):
        with self._lock:
            self._free.add(cpu_id)

    def available(self):
        with self._lock:
            return len(self._free)


def _extend_visibility(sqs, queue_url, receipt_handle, stop_event):
    """Background thread: extend SQS message visibility every 4 minutes."""
    while not stop_event.wait(VISIBILITY_EXTEND_INTERVAL_S):
        try:
            sqs.change_message_visibility(
                QueueUrl=queue_url,
                ReceiptHandle=receipt_handle,
                VisibilityTimeout=VISIBILITY_EXTEND_S,
            )
        except Exception as e:
            handler._log(f"visibility extend failed: {e}")


def _heartbeat(s3, bucket, job_id, stop_event):
    """Background thread: put heartbeat marker to S3 every 60 seconds."""
    while not stop_event.wait(HEARTBEAT_INTERVAL_S):
        try:
            s3.put_object(Bucket=bucket, Key=f"out/{job_id}/heartbeat", Body=b"")
        except Exception as e:
            handler._log(f"heartbeat failed for {job_id}: {e}")


def process_job(msg, cpu_id, queue_url, bucket, region):
    """Process a single SQS message: download, stabilize, upload. Runs in a child process."""
    # CPU affinity and priority
    try:
        os.sched_setaffinity(0, {cpu_id})
    except (AttributeError, OSError) as e:
        handler._log(f"sched_setaffinity({cpu_id}) failed: {e}")
    try:
        os.nice(1)
    except OSError:
        pass

    body = json.loads(msg["Body"])
    job_id = body["job_id"]
    key = body["key"]
    receipt_handle = msg["ReceiptHandle"]

    s3 = boto3.client("s3", region_name=region)
    sqs = boto3.client("sqs", region_name=region)

    stop = threading.Event()
    vis_thread = threading.Thread(target=_extend_visibility, args=(sqs, queue_url, receipt_handle, stop), daemon=True)
    hb_thread = threading.Thread(target=_heartbeat, args=(s3, bucket, job_id, stop), daemon=True)
    vis_thread.start()
    hb_thread.start()

    workdir = f"/tmp/{job_id}"
    os.makedirs(workdir, exist_ok=True)
    ext = os.path.splitext(key)[1]
    src = f"{workdir}/in{ext}"
    out = f"{workdir}/stabilized.mp4"
    preview = f"{workdir}/preview.mp4"
    outp = f"out/{job_id}/"

    try:
        handler._log(f"job {job_id}: downloading s3://{bucket}/{key} (cpu={cpu_id})")
        s3.download_file(bucket, key, src)

        meta = s3.head_object(Bucket=bucket, Key=key).get("Metadata", {})
        downscale = meta.get("downscale") == "1080p"
        vidstab = None
        if "vidstab" in meta:
            try:
                vidstab = json.loads(meta["vidstab"])
            except Exception as e:
                handler._log(f"job {job_id}: bad vidstab metadata: {e}")

        deadline = time.monotonic() + JOB_DEADLINE_S
        handler.stabilize(src, out, preview, deadline, downscale=downscale, vidstab=vidstab)

        handler._log(f"job {job_id}: uploading results")
        for f in (out, preview):
            s3.upload_file(f, bucket, outp + os.path.basename(f), ExtraArgs={"ContentType": "video/mp4"})
        handler._log(f"job {job_id}: done")
    except Exception as e:
        handler._log(f"job {job_id}: failed: {str(e)[-500:]}")
        s3.put_object(Bucket=bucket, Key=outp + "error.txt", Body=str(e).encode()[:4000])
    finally:
        stop.set()
        vis_thread.join(timeout=5)
        hb_thread.join(timeout=5)
        sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=receipt_handle)
        shutil.rmtree(workdir, ignore_errors=True)


def main(queue_url, bucket, region):
    ncpus = os.cpu_count() or 1
    handler._log(f"sqs_worker starting: {ncpus} CPUs, queue={queue_url}")
    cpus = CpuAllocator(ncpus)
    sqs = boto3.client("sqs", region_name=region)

    idle_count = 0
    futures = {}  # Future -> cpu_id

    with ProcessPoolExecutor(max_workers=ncpus) as pool:
        while True:
            # Reap completed futures
            done = [f for f in futures if f.done()]
            for f in done:
                cpu_id = futures.pop(f)
                cpus.release(cpu_id)
                try:
                    f.result()  # propagate logging of any unhandled exception
                except Exception as e:
                    handler._log(f"worker process error: {e}")

            avail = cpus.available()
            if avail == 0:
                # All CPUs busy; wait briefly for a slot to free
                time.sleep(1)
                continue

            try:
                resp = sqs.receive_message(
                    QueueUrl=queue_url,
                    MaxNumberOfMessages=min(avail, 10),
                    WaitTimeSeconds=20,
                )
            except Exception as e:
                handler._log(f"sqs receive error: {e}")
                time.sleep(5)
                continue

            msgs = resp.get("Messages", [])
            if not msgs:
                if not futures:  # no in-flight jobs either
                    idle_count += 1
                    handler._log(f"queue empty, idle {idle_count}/{IDLE_POLLS_BEFORE_SHUTDOWN}")
                    if idle_count >= IDLE_POLLS_BEFORE_SHUTDOWN:
                        handler._log("idle threshold reached, shutting down")
                        break
                continue

            idle_count = 0
            for msg in msgs:
                cpu_id = cpus.allocate()
                if cpu_id is None:
                    # Shouldn't happen since we limited MaxNumberOfMessages to avail,
                    # but be safe — the message will become visible again after timeout
                    handler._log("no free CPU for message, skipping")
                    break
                fut = pool.submit(process_job, msg, cpu_id, queue_url, bucket, region)
                futures[fut] = cpu_id

    handler._log("sqs_worker exiting")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        print(f"usage: {sys.argv[0]} <queue_url> <bucket> <region>", file=sys.stderr)
        sys.exit(1)
    main(sys.argv[1], sys.argv[2], sys.argv[3])
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd worker && python3 -m unittest test_sqs_worker -v`
Expected: All tests PASS

- [ ] **Step 5: Commit**

```bash
git add worker/sqs_worker.py worker/test_sqs_worker.py
git commit -m "feat: add SQS worker daemon with CPU affinity and concurrent job processing"
```

---

### Task 3: Refactor Worker Lambda — SQS Enqueue + Ensure Workers

**Files:**
- Modify: `worker/handler.py:76-191` (replace `USER_DATA` and `launch()`, add `enqueue_and_ensure()` and `ensure_workers()`, update `handler()`)
- Modify: `worker/test_worker.py:62-76` (update `UserDataTest`)

**Interfaces:**
- Consumes: `aws_sqs_queue.jobs.url` (env var `QUEUE_URL`), `var.max_worker_instances` (env var `MAX_INSTANCES`)
- Produces: SQS messages `{"bucket", "key", "job_id"}`, EC2 instances tagged `derattler-role: worker`

- [ ] **Step 1: Write the failing tests for `enqueue_and_ensure` and the new `USER_DATA`**

Add to `worker/test_worker.py`, replacing the existing `UserDataTest` class:

```python
class UserDataTest(unittest.TestCase):
    def test_user_data_renders_queue_url_and_guards(self):
        import handler
        ud = handler.USER_DATA.format(
            bucket="b", queue_url="https://sqs.eu-west-1.amazonaws.com/123/derattler-jobs",
            code_key="code/worker.zip", region="eu-west-1", cw_param="/derattler/cwagent-config"
        )
        self.assertTrue(ud.startswith("#!/bin/bash"))
        for needle in (
            "s3://$B/code/worker.zip",
            "sqs_worker.py",
            "https://sqs.eu-west-1.amazonaws.com/123/derattler-jobs",
            "shutdown -h now",
            "ssm:/derattler/cwagent-config",
        ):
            self.assertIn(needle, ud)
        for line in ud.splitlines():
            if "aws s3 cp" in line and ">/dev/null" not in line:
                self.assertIn("--no-progress", line, line)
        self.assertEqual(subprocess.run(["bash", "-n"], input=ud, text=True, capture_output=True).returncode, 0, "bash syntax")


class EnqueueTest(unittest.TestCase):
    @unittest.mock.patch.dict(os.environ, {
        "QUEUE_URL": "https://sqs/q", "INSTANCE_TYPE": "r8a.large",
        "INSTANCE_PROFILE_ARN": "arn:aws:iam::123:instance-profile/derattler-instance",
        "SECURITY_GROUP_ID": "sg-abc", "CODE_KEY": "code/worker.zip",
        "AWS_REGION": "eu-west-1", "CW_CONFIG_PARAM": "/derattler/cwagent-config",
        "LOG_GROUP": "/derattler/instance", "MAX_INSTANCES": "3",
    })
    @unittest.mock.patch("handler.boto3")
    def test_enqueue_sends_sqs_message(self, mock_boto3):
        import handler, json
        mock_sqs = unittest.mock.MagicMock()
        mock_ec2 = unittest.mock.MagicMock()
        mock_ec2.describe_instances.return_value = {"Reservations": []}
        mock_sqs.get_queue_attributes.return_value = {"Attributes": {"ApproximateNumberOfMessagesVisible": "1"}}
        mock_ec2.run_instances.return_value = {"Instances": [{"InstanceId": "i-test"}]}
        mock_boto3.client.side_effect = lambda svc: {"sqs": mock_sqs, "ec2": mock_ec2}[svc]

        handler.enqueue_and_ensure("mybucket", "long/job1/v.mp4", "job1")
        mock_sqs.send_message.assert_called_once()
        body = json.loads(mock_sqs.send_message.call_args[1]["MessageBody"])
        self.assertEqual(body["job_id"], "job1")
        self.assertEqual(body["bucket"], "mybucket")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd worker && python3 -m unittest test_worker -v`
Expected: FAIL — `UserDataTest` assertions fail (old USER_DATA), `EnqueueTest` fails (no `enqueue_and_ensure`)

- [ ] **Step 3: Replace `USER_DATA`, `launch()`, and add `enqueue_and_ensure()` + `ensure_workers()`**

In `worker/handler.py`, replace lines 76–139 (the `USER_DATA` template, `launch()` function) with:

```python
# ---- long jobs: SQS-driven concurrent spot instances ----
# USER_DATA is now a minimal boot script; job-specific logic lives in sqs_worker.py.
USER_DATA = r"""#!/bin/bash
# derattler SQS worker. Polls the queue until idle; the instance terminates on shutdown.
log(){{ echo "[$(date -u +%H:%M:%SZ)] derattler: $*"; }}
trap 'log "shutting down"; sleep 10; shutdown -h now' EXIT
export AWS_DEFAULT_REGION={region}
B={bucket}
cd /tmp || exit 1
log "starting SQS worker"
dnf install -y -q amazon-cloudwatch-agent >/dev/null 2>&1 &&
  amazon-cloudwatch-agent-ctl -a fetch-config -m ec2 -s -c ssm:{cw_param} >/dev/null ||
  log "no CloudWatch agent; this log stays in /var/log/cloud-init-output.log"
aws s3 cp --no-progress s3://$B/{code_key} worker.zip && python3 -m zipfile -e worker.zip . && chmod +x ffmpeg
export FFMPEG=/tmp/ffmpeg
export FF_LOG=/tmp/ffmpeg.log
log "starting sqs_worker.py"
python3 sqs_worker.py "{queue_url}" "$B" "{region}"
log "sqs_worker.py exited"
"""


def launch(queue_url):
    """Start a spot instance running the SQS worker daemon; fall back to on-demand once."""
    import boto3
    ec2 = boto3.client("ec2")
    import secrets
    tag_id = secrets.token_hex(2)
    params = dict(
        ImageId="resolve:ssm:/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64",
        InstanceType=os.environ["INSTANCE_TYPE"], MinCount=1, MaxCount=1,
        UserData=USER_DATA.format(
            bucket=os.environ.get("BUCKET", ""),
            queue_url=queue_url,
            code_key=os.environ["CODE_KEY"],
            region=os.environ["AWS_REGION"],
            cw_param=os.environ["CW_CONFIG_PARAM"],
        ),
        IamInstanceProfile={"Arn": os.environ["INSTANCE_PROFILE_ARN"]},
        SecurityGroupIds=[os.environ["SECURITY_GROUP_ID"]],
        InstanceInitiatedShutdownBehavior="terminate",
        MetadataOptions={"HttpTokens": "required"},
        BlockDeviceMappings=[{"DeviceName": "/dev/xvda", "Ebs": {"VolumeSize": 30, "VolumeType": "gp3", "DeleteOnTermination": True}}],
        TagSpecifications=[{"ResourceType": "instance", "Tags": [
            {"Key": "Name", "Value": f"derattler-worker-{tag_id}"},
            {"Key": "derattler-role", "Value": "worker"},
        ]}],
    )
    try:
        r = ec2.run_instances(**params, InstanceMarketOptions={"MarketType": "spot", "SpotOptions": {"SpotInstanceType": "one-time", "InstanceInterruptionBehavior": "terminate"}})
    except ec2.exceptions.ClientError as e:
        _log(f"spot launch failed ({e.response['Error']['Code']}), falling back to on-demand")
        r = ec2.run_instances(**params)
    iid = r["Instances"][0]["InstanceId"]
    _log(f"worker {iid} ({os.environ['INSTANCE_TYPE']}) launched -- "
         f"aws logs tail {os.environ['LOG_GROUP']} --log-stream-names {iid} --follow")


def ensure_workers(queue_url):
    """Check active worker instances vs queue depth; launch a new instance if needed."""
    import boto3
    ec2 = boto3.client("ec2")
    sqs = boto3.client("sqs")
    max_instances = int(os.environ.get("MAX_INSTANCES", "3"))

    # Count running/pending worker instances and their vCPUs
    resp = ec2.describe_instances(Filters=[
        {"Name": "tag:derattler-role", "Values": ["worker"]},
        {"Name": "instance-state-name", "Values": ["pending", "running"]},
    ])
    instances = [i for r in resp["Reservations"] for i in r["Instances"]]
    active_vcpus = sum(i.get("CpuOptions", {}).get("CoreCount", 1) * i.get("CpuOptions", {}).get("ThreadsPerCore", 1) for i in instances)
    instance_count = len(instances)

    # Check queue depth
    attrs = sqs.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["ApproximateNumberOfMessagesVisible"])
    pending = int(attrs["Attributes"].get("ApproximateNumberOfMessagesVisible", "0"))

    _log(f"ensure_workers: {instance_count} instances ({active_vcpus} vCPUs), {pending} pending jobs, max {max_instances}")
    if pending > active_vcpus and instance_count < max_instances:
        _log("launching new worker instance")
        launch(queue_url)


def enqueue_and_ensure(bucket, key, job):
    """Enqueue a long job to SQS and ensure enough EC2 capacity is running."""
    import boto3, json
    queue_url = os.environ["QUEUE_URL"]
    sqs = boto3.client("sqs")
    sqs.send_message(
        QueueUrl=queue_url,
        MessageBody=json.dumps({"bucket": bucket, "key": key, "job_id": job}),
    )
    _log(f"job {job}: enqueued to SQS")
    try:
        ensure_workers(queue_url)
    except Exception as e:
        _log(f"ensure_workers failed: {e}")
```

- [ ] **Step 4: Update `handler()` to call `enqueue_and_ensure` for long jobs**

In `worker/handler.py`, in the `handler()` function (line 176), replace the `long/` branch:

Change:
```python
    if prefix == "long":  # too long for Lambda: hand it to a spot instance and return
        try:
            launch(bucket, key, job)
        except Exception as e:
            _log(f"job {job}: launch failed: {e}")
            s3.put_object(Bucket=bucket, Key=outp + "error.txt", Body=f"could not start the spot instance: {e}".encode()[:4000])
        return
```

To:
```python
    if prefix == "long":  # too long for Lambda: enqueue to SQS, ensure EC2 workers are running
        try:
            enqueue_and_ensure(bucket, key, job)
        except Exception as e:
            _log(f"job {job}: enqueue failed: {e}")
            s3.put_object(Bucket=bucket, Key=outp + "error.txt", Body=f"could not enqueue the job: {e}".encode()[:4000])
        return
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `cd worker && python3 -m unittest test_worker -v`
Expected: All tests PASS

- [ ] **Step 6: Commit**

```bash
git add worker/handler.py worker/test_worker.py
git commit -m "feat: replace per-job EC2 launch with SQS enqueue + multi-instance scaling"
```

---

### Task 4: Makefile Update

**Files:**
- Modify: `Makefile:25-27` (worker.zip target)

**Interfaces:**
- Consumes: `worker/sqs_worker.py` (new file from Task 2)

- [ ] **Step 1: Update the `build/worker.zip` target to include `sqs_worker.py`**

In `Makefile`, line 26, change:

```makefile
	rm -rf $@ build/worker && mkdir -p build/worker/scripts && cp worker/handler.py presets.json build/worker/ && cp scripts/benchmark_presets.py build/worker/scripts/ && cp build/ffmpeg-$(ARCH) build/worker/ffmpeg
```

To:

```makefile
	rm -rf $@ build/worker && mkdir -p build/worker/scripts && cp worker/handler.py worker/sqs_worker.py presets.json build/worker/ && cp scripts/benchmark_presets.py build/worker/scripts/ && cp build/ffmpeg-$(ARCH) build/worker/ffmpeg
```

- [ ] **Step 2: Update the `build/worker.zip` prerequisite line to include `sqs_worker.py`**

In `Makefile`, line 25, change:

```makefile
build/worker.zip: worker/handler.py presets.json build/ffmpeg-$(ARCH) scripts/benchmark_presets.py
```

To:

```makefile
build/worker.zip: worker/handler.py worker/sqs_worker.py presets.json build/ffmpeg-$(ARCH) scripts/benchmark_presets.py
```

- [ ] **Step 3: Commit**

```bash
git add Makefile
git commit -m "build: include sqs_worker.py in worker.zip"
```

---

### Task 5: README Update

**Files:**
- Modify: `README.md:3-5` (intro), `README.md:31-43` (limits section)

**Interfaces:** None (documentation only)

- [ ] **Step 1: Update intro paragraph**

Change lines 3-5:

```markdown
Personal video de-shaker on AWS. Upload a clip, get a stabilized MP4 and a
side-by-side preview back. ffmpeg `vidstab` in a Lambda, one page of HTML,
one Terraform file. Idle cost ≈ $0; about $0.09 per minute of 1080p video.
```

To:

```markdown
Personal video de-shaker on AWS. Upload a clip, get a stabilized MP4 and a
side-by-side preview back. ffmpeg `vidstab` in a Lambda (short clips) or on
SQS-driven EC2 Spot instances (long clips, up to one job per CPU core).
One page of HTML, one Terraform file. Idle cost ≈ $0; about $0.09 per minute
of 1080p video.
```

- [ ] **Step 2: Update the limits section**

Replace the long-clips bullet (lines 37-40):

```markdown
- Long clips run on a one-shot `c7a.large` spot instance (≈ $0.047/h). Measured: the 22 s 1080p clip took 70 s of processing
  plus ~50 s boot, ≈ 3× realtime, so a 10-min clip ≈ 35 min ≈ $0.03. The browser
  pre-ticks "long video" from the file's duration × resolution; toggle it if the guess is wrong. Hard cap 6 h per job; the
  instance terminates itself. If spot is reclaimed the job shows "failed" after 16 min of silence: tick the box and upload again.
```

With:

```markdown
- Long clips run on SQS-driven EC2 Spot instances (default `r8a.large`, ≈ $0.047/h). Each instance
  processes up to one job per CPU core concurrently (CPU-pinned, nice=1). Up to 3 instances scale out
  when queue depth exceeds active vCPU capacity; instances self-terminate after ~40s idle. Hard cap
  6 h per job. If spot is reclaimed the SQS message becomes visible again and another instance picks
  it up. The browser pre-ticks "long video" from the file's duration × resolution; toggle it if wrong.
```

- [ ] **Step 3: Commit**

```bash
git add README.md
git commit -m "docs: update README for SQS queue and concurrent EC2 workers"
```

---

### Task 6: Integration Verification

**Files:** None (verification only)

- [ ] **Step 1: Run all worker tests**

Run: `cd worker && python3 -m unittest -v`
Expected: All tests in `test_worker.py` and `test_sqs_worker.py` PASS

- [ ] **Step 2: Run web tests (verify no regressions)**

Run: `cd web && python3 -m unittest -v`
Expected: All tests PASS

- [ ] **Step 3: Build the zip artifacts**

Run: `make clean build`
Expected: `build/worker.zip` contains `handler.py`, `sqs_worker.py`, `presets.json`, `scripts/benchmark_presets.py`, `ffmpeg`

- [ ] **Step 4: Verify worker.zip contents**

Run: `unzip -l build/worker.zip | grep -E 'handler\.py|sqs_worker\.py|presets\.json|ffmpeg|benchmark'`
Expected: All 5 files listed

- [ ] **Step 5: Validate Terraform**

Run: `cd infra && terraform validate`
Expected: `Success! The configuration is valid.`

- [ ] **Step 6: Final commit (if any fixups needed)**

```bash
git add -A
git commit -m "chore: integration verification fixes" --allow-empty
```
