"""S3 ObjectCreated(in/{id}/{name}) -> ffmpeg vidstab two-pass -> out/{id}/{stabilized,preview}.mp4 | error.txt"""
import json, os, shutil, subprocess, time, urllib.parse
try:
    import boto3
except ImportError:
    boto3 = None

FFMPEG = os.environ.get("FFMPEG", os.path.join(os.path.dirname(os.path.abspath(__file__)), "ffmpeg") if os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "ffmpeg")) else (shutil.which("ffmpeg") or "ffmpeg"))
MARGIN_S = 60  # keep this much of the Lambda budget for uploading results
FF_LOG = os.environ.get("FF_LOG", "/tmp/ffmpeg.log")  # EC2 tails this into the instance log

DEFAULT_VIDSTAB = {
    "shakiness": 8,
    "accuracy": 15,
    "stepsize": 6,
    "optzoom": 1,
    "zoomspeed": 0.25,
    "smoothing": 30,
    "maxshift": -1,
    "maxangle": -1.0,
    "crop": 0,
    "tripod": 0,
    "interpol": "bicubic",
}


def load_presets(path=None):
    """Load vidstab presets from JSON file with automatic search in package and project paths."""
    candidates = [
        path,
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "presets.json"),
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "presets.json"),
    ]
    for c in candidates:
        if c and os.path.exists(c):
            try:
                with open(c, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                _log(f"warning: failed to load presets from {c}: {e}")
    return {
        "handheld": {"label": "Handheld (Balanced)", "category": "production", "description": "Default", "params": DEFAULT_VIDSTAB}
    }


def build_vidstab_filters(trf, params=None, downscale=False):
    p = dict(DEFAULT_VIDSTAB)
    if params:
        p.update(params)
    if p.get("tripod") == 1:
        p["smoothing"] = 0

    det = f"vidstabdetect=shakiness={p['shakiness']}:accuracy={p['accuracy']}:stepsize={p['stepsize']}:tripod={p['tripod']}:result={trf}"

    trf_parts = [
        f"input={trf}",
        f"smoothing={p['smoothing']}",
        f"optzoom={p['optzoom']}",
    ]
    if p["optzoom"] == 2:
        trf_parts.append(f"zoomspeed={p['zoomspeed']}")
    if p["maxshift"] >= 0:
        trf_parts.append(f"maxshift={p['maxshift']}")
    if p["maxangle"] >= 0:
        trf_parts.append(f"maxangle={p['maxangle']}")
    trf_parts.append(f"crop={p['crop']}")
    if p.get("tripod") == 1:
        trf_parts.append("tripod=1")
    trf_parts.append(f"interpol={p['interpol']}")

    scale = ",scale=-2:1080" if downscale else ""
    trf_filter = f"vidstabtransform={':'.join(trf_parts)}{scale},unsharp=5:5:0.8:3:3:0.4"
    return det, trf_filter


def _log(msg):
    print(f"[{time.strftime('%H:%M:%SZ', time.gmtime())}] derattler: {msg}", flush=True)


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



def _run(name, cmd, timeout):
    """One ffmpeg pass. Its stderr goes to FF_LOG (tailed live on EC2); a failure raises with what that pass complained about."""
    _log(f"{name}: started, {timeout:.0f} s of budget left")
    t0 = time.monotonic()
    with open(FF_LOG, "a") as f:
        at = f.tell()
        p = subprocess.run([cmd[0], "-hide_banner", "-stats_period", "30", *cmd[1:]],
                           stdout=subprocess.DEVNULL, stderr=f, timeout=timeout)
    _log(f"{name}: {'done' if not p.returncode else f'failed (rc={p.returncode})'} in {time.monotonic() - t0:.0f} s")
    if p.returncode:
        with open(FF_LOG) as f:
            f.seek(at)
            # drop the periodic progress lines so error.txt shows only what ffmpeg complained about
            raise RuntimeError("\n".join(l for l in f.read().splitlines() if not l.startswith(("frame=", "size=")))[-4000:])


def stabilize(src, out, preview, deadline, downscale=False, vidstab=None):
    """Two-pass vidstab: src -> H.264 `out`; plus a 15 s original|stabilized `preview`. Gives up at `deadline` (time.monotonic)."""
    trf = out + ".trf"
    left = lambda: max(1.0, deadline - time.monotonic())
    det_filter, trf_filter = build_vidstab_filters(trf, vidstab, downscale=downscale)
    _run("pass 1/3 detect shake", [FFMPEG, "-y", "-i", src,
          "-vf", det_filter,
          "-f", "null", "-"], left())
    _run("pass 2/3 stabilize + encode", [FFMPEG, "-y", "-i", src,
          "-vf", trf_filter,
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
          "-c:a", "aac", "-movflags", "+faststart", out], left())
    _run("pass 3/3 preview", [FFMPEG, "-y", "-t", "15", "-i", src, "-t", "15", "-i", out,
          "-filter_complex", "[0:v]scale=-2:480,setsar=1[a];[1:v]scale=-2:480,setsar=1[b];[a][b]hstack",
          "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p",
          "-movflags", "+faststart", preview], left())


def handler(event, context):
    import boto3
    s3 = boto3.client("s3")
    rec = event["Records"][0]["s3"]
    bucket, key = rec["bucket"]["name"], urllib.parse.unquote_plus(rec["object"]["key"])
    prefix, job = key.split("/")[:2]
    outp = f"out/{job}/"
    _log(f"job {job}: {key} ({rec['object'].get('size', 0) / 1e6:.0f} MB) -> {'spot instance' if prefix == 'long' else 'this Lambda'}")
    s3.put_object(Bucket=bucket, Key=outp + "started", Body=b"")
    if prefix == "long":  # too long for Lambda: enqueue to SQS, ensure EC2 workers are running
        try:
            enqueue_and_ensure(bucket, key, job)
        except Exception as e:
            _log(f"job {job}: enqueue failed: {e}")
            s3.put_object(Bucket=bucket, Key=outp + "error.txt", Body=f"could not enqueue the job: {e}".encode()[:4000])
        return
    work = f"/tmp/{job}"
    os.makedirs(work, exist_ok=True)
    src, out, prev = f"{work}/in{os.path.splitext(key)[1]}", f"{work}/stabilized.mp4", f"{work}/preview.mp4"
    # ponytail: 15 min hard ceiling per clip; run this same file in a Fargate Spot task when it bites
    deadline = time.monotonic() + context.get_remaining_time_in_millis() / 1000 - MARGIN_S
    try:
        s3.download_file(bucket, key, src)
        meta = s3.head_object(Bucket=bucket, Key=key).get("Metadata", {})
        downscale = meta.get("downscale") == "1080p"
        vidstab = None
        if "vidstab" in meta:
            try:
                vidstab = json.loads(meta["vidstab"])
            except Exception as e:
                _log(f"job {job}: bad vidstab metadata: {e}")
        stabilize(src, out, prev, deadline, downscale=downscale, vidstab=vidstab)
        _log(f"job {job}: uploading results")
        for f in (out, prev):
            s3.upload_file(f, bucket, outp + os.path.basename(f), ExtraArgs={"ContentType": "video/mp4"})
        _log(f"job {job}: done, {deadline - time.monotonic():.0f} s of budget to spare")
    except subprocess.TimeoutExpired:
        _log(f"job {job}: hit the Lambda deadline; tell the user to tick 'long video'")
        s3.put_object(Bucket=bucket, Key=outp + "error.txt", Body=b"timed out: clip too long for the 15-minute Lambda limit")
    except Exception as e:  # ffmpeg failure, bad input, S3 hiccup: surface it in the UI, never retry
        _log(f"job {job}: failed: {str(e)[-500:]}")
        s3.put_object(Bucket=bucket, Key=outp + "error.txt", Body=str(e).encode()[:4000])
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":  # EC2 path: python3 handler.py IN OUT PREVIEW SECONDS [DOWNSCALE] [VIDSTAB_JSON] -> only the failure reason on stderr
    import sys
    try:
        downscale = len(sys.argv) > 5 and sys.argv[5] == "1080p"
        vidstab = None
        if len(sys.argv) > 6 and sys.argv[6] and sys.argv[6] != "None":
            try:
                vidstab = json.loads(sys.argv[6])
            except Exception as e:
                _log(f"warning: failed to parse vidstab json: {e}")
        stabilize(sys.argv[1], sys.argv[2], sys.argv[3], time.monotonic() + float(sys.argv[4]),
                  downscale=downscale, vidstab=vidstab)
    except Exception as e:
        sys.exit(str(e) or repr(e))
