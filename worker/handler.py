"""S3 ObjectCreated(in/{id}/{name}) / EventBridge -> SQS queue -> EC2 spot worker -> out/{id}/..."""
import datetime as dt, json, os, random, re, shutil, subprocess, tempfile, time, urllib.parse
try:
    import boto3
except ImportError:
    boto3 = None

FFMPEG = os.environ.get("FFMPEG", os.path.join(os.path.dirname(os.path.abspath(__file__)), "ffmpeg") if os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "ffmpeg")) else (shutil.which("ffmpeg") or "ffmpeg"))
MARGIN_S = 60  # keep margin for uploading results
FF_LOG = os.environ.get("FF_LOG", os.path.join(tempfile.gettempdir(), "ffmpeg.log"))  # EC2 tails this into the instance log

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


DEFAULT_DESHAKE = {
    "rx": 64,
    "ry": 64,
    "edge": "mirror",
    "blocksize": 32,
    "contrast": 125,
    "search": 0,
}


def build_deshake_filter(params=None, downscale=False):
    p = dict(DEFAULT_DESHAKE)
    if params:
        p.update(params)
    parts = [
        f"rx={p['rx']}",
        f"ry={p['ry']}",
        f"edge={p['edge']}",
        f"blocksize={p['blocksize']}",
        f"contrast={p['contrast']}",
        f"search={p['search']}",
    ]
    scale = ",scale=-2:1080" if downscale else ""
    return f"deshake={':'.join(parts)}{scale}"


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
dnf install -y -q amazon-cloudwatch-agent python3-boto3 >/dev/null 2>&1 || (dnf install -y -q amazon-cloudwatch-agent python3-pip >/dev/null 2>&1 && pip3 install -q boto3)
if ! python3 -c "import boto3" >/dev/null 2>&1; then
  dnf install -y -q python3-pip >/dev/null 2>&1 && pip3 install -q boto3
fi
amazon-cloudwatch-agent-ctl -a fetch-config -m ec2 -s -c ssm:{cw_param} >/dev/null 2>&1 ||
  log "no CloudWatch agent; this log stays in /var/log/cloud-init-output.log"
aws s3 cp --no-progress s3://$B/{code_key} worker.zip && python3 -m zipfile -e worker.zip . && chmod +x ffmpeg
export FFMPEG=/tmp/ffmpeg
export FF_LOG=/tmp/ffmpeg.log
touch /tmp/ffmpeg.log && (stdbuf -oL tail -F -n +1 /tmp/ffmpeg.log 2>/dev/null | stdbuf -oL tr '\r' '\n') &
log "starting sqs_worker.py"
python3 sqs_worker.py "{queue_url}" "$B" "{region}"
log "sqs_worker.py exited"
"""


def launch(queue_url, bucket=None):
    """Start a spot instance running the SQS worker daemon; fall back to on-demand once."""
    ec2 = boto3.client("ec2")
    import secrets
    tag_id = secrets.token_hex(2)
    b = bucket or os.environ.get("BUCKET", "")
    params = dict(
        ImageId="resolve:ssm:/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64",
        InstanceType=os.environ["INSTANCE_TYPE"], MinCount=1, MaxCount=1,
        UserData=USER_DATA.format(
            bucket=b,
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


INITIALIZING_WINDOW_S = 90  # instances launched within 90s are still booting / initializing user-data


def ensure_workers(queue_url, bucket=None):
    """Check active worker instances vs queue depth; launch a new instance if needed, watching initialization."""
    ec2 = boto3.client("ec2")
    sqs = boto3.client("sqs")
    max_instances = int(os.environ.get("MAX_INSTANCES", "3"))

    now = dt.datetime.now(dt.timezone.utc)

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

    # Check queue depth (visible + orphaned in-flight if no active workers)
    attrs = sqs.get_queue_attributes(
        QueueUrl=queue_url,
        AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"]
    )
    visible = int(attrs["Attributes"].get("ApproximateNumberOfMessages", "0"))
    not_visible = int(attrs["Attributes"].get("ApproximateNumberOfMessagesNotVisible", "0"))
    # If workers are already active, in-flight messages are being worked on; only visible messages need new workers.
    # If 0 active vCPUs, any in-flight message is orphaned from a terminated worker, so count it as pending.
    pending = visible if active_vcpus > 0 else (visible + not_visible)

    _log(f"ensure_workers: {instance_count} instances ({active_vcpus} vCPUs, {len(initializing)} initializing), "
         f"{pending} pending jobs ({visible} visible, {not_visible} in-flight), max {max_instances}")

    if initializing:
        _log(f"waiting for initializing worker(s) {initializing} before launching extra instances")
        return

    if pending > active_vcpus and instance_count < max_instances:
        _log("launching new worker instance")
        launch(queue_url, bucket=bucket)


def enqueue_and_ensure(bucket, key, job):
    """Enqueue a job to SQS and ensure enough EC2 capacity is running."""
    queue_url = os.environ["QUEUE_URL"]
    sqs = boto3.client("sqs")
    sqs.send_message(
        QueueUrl=queue_url,
        MessageBody=json.dumps({"bucket": bucket, "key": key, "job_id": job}),
    )
    _log(f"job {job}: enqueued to SQS")
    try:
        ensure_workers(queue_url, bucket=bucket)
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


def stabilize_deshake(src, out, preview, deadline, downscale=False, params=None):
    """Single-pass deshake: src -> H.264 `out`; plus a 15 s original|stabilized `preview`. Gives up at `deadline`."""
    left = lambda: max(1.0, deadline - time.monotonic())
    flt = build_deshake_filter(params, downscale=downscale)
    _run("pass 1/2 deshake + encode", [FFMPEG, "-y", "-i", src,
          "-vf", flt,
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
          "-c:a", "aac", "-movflags", "+faststart", out], left())
    _run("pass 2/2 preview", [FFMPEG, "-y", "-t", "15", "-i", src, "-t", "15", "-i", out,
          "-filter_complex", "[0:v]scale=-2:480,setsar=1[a];[1:v]scale=-2:480,setsar=1[b];[a][b]hstack",
          "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p",
          "-movflags", "+faststart", preview], left())


def probe_duration(src):
    cmd = [FFMPEG, "-i", src]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.?\d*)", p.stderr)
    if m:
        h, m_, s = float(m.group(1)), float(m.group(2)), float(m.group(3))
        return h * 3600 + m_ * 60 + s
    return 0.0


def extract_sample(src, dst, start_s, duration_s=5.0):
    cmd = [FFMPEG, "-y", "-ss", str(max(0.0, start_s)), "-t", str(duration_s), "-i", src,
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac",
           "-movflags", "+faststart", dst]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)


def generate_previews(src, workdir, outp, bucket, profiles, downscale=False, start_s=None, deadline=None, s3=None):
    if deadline is None:
        deadline = time.monotonic() + 3600
    left = lambda: max(1.0, deadline - time.monotonic())

    total_dur = probe_duration(src)
    max_start = max(0.0, total_dur - 5.0)
    if start_s is not None and float(start_s) >= 0:
        actual_start_s = round(min(max(0.0, float(start_s)), max_start), 2)
    elif total_dur > 5.5:
        actual_start_s = round(random.uniform(0.0, max_start), 2)
    else:
        actual_start_s = 0.0

    orig_sample = os.path.join(workdir, "sample_orig.mp4")
    extract_sample(src, orig_sample, actual_start_s, 5.0)

    all_presets = load_presets()
    manifest_profiles = []

    for item in profiles:
        if isinstance(item, dict):
            prof_id = item.get("id", "custom")
            engine = item.get("engine", "vidstab")
            params = item.get("params", {})
            label = item.get("label", prof_id)
        else:
            prof_id = str(item)
            prof_data = all_presets.get(prof_id)
            if not prof_data:
                continue
            engine = prof_data.get("engine", "vidstab")
            params = prof_data.get("params", prof_data)
            label = prof_data.get("label", prof_id)

        out_prof = os.path.join(workdir, f"sample_{prof_id}.mp4")

        if engine == "deshake":
            ds_filter = build_deshake_filter(params, downscale=downscale)
            _run(f"preview {prof_id} deshake", [FFMPEG, "-y", "-i", orig_sample, "-vf", ds_filter,
                  "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                  "-c:a", "aac", "-movflags", "+faststart", out_prof], left())
        else:
            trf = os.path.join(workdir, f"sample_{prof_id}.trf")
            det_filter, trf_filter = build_vidstab_filters(trf, params, downscale=downscale)
            _run(f"preview {prof_id} pass 1 detect", [FFMPEG, "-y", "-i", orig_sample, "-vf", det_filter, "-f", "null", "-"], left())
            _run(f"preview {prof_id} pass 2 transform", [FFMPEG, "-y", "-i", orig_sample, "-vf", trf_filter,
                  "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                  "-c:a", "aac", "-movflags", "+faststart", out_prof], left())

        manifest_profiles.append({"id": prof_id, "label": label, "engine": engine, "params": params})

    manifest = {
        "sample_start_s": actual_start_s,
        "sample_duration_s": 5.0,
        "total_duration_s": total_dur,
        "profiles": manifest_profiles
    }
    manifest_path = os.path.join(workdir, "preview_manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f)

    if s3 is not None:
        s3.upload_file(orig_sample, bucket, outp + "sample_orig.mp4", ExtraArgs={"ContentType": "video/mp4"})
        for p in manifest_profiles:
            p_file = os.path.join(workdir, f"sample_{p['id']}.mp4")
            if os.path.exists(p_file):
                s3.upload_file(p_file, bucket, outp + f"sample_{p['id']}.mp4", ExtraArgs={"ContentType": "video/mp4"})
        s3.upload_file(manifest_path, bucket, outp + "preview_manifest.json", ExtraArgs={"ContentType": "application/json"})
        s3.put_object(Bucket=bucket, Key=outp + "previews_done", Body=b"")


def handler(event, context):
    records = event.get("Records") if isinstance(event, dict) else None
    if records and isinstance(records, list) and len(records) > 0 and "s3" in records[0]:
        s3 = boto3.client("s3")
        rec = records[0]["s3"]
        bucket, key = rec["bucket"]["name"], urllib.parse.unquote_plus(rec["object"]["key"])
        if not os.environ.get("BUCKET"):
            os.environ["BUCKET"] = bucket
        parts = key.split("/")
        job = parts[1] if len(parts) > 1 else key
        filename = parts[2] if len(parts) > 2 else os.path.basename(key)
        if filename.startswith("meta_") or filename == "profiles.json" or filename.endswith(".json"):
            _log(f"ignoring non-video object: {key}")
            return
        outp = f"out/{job}/"
        _log(f"job {job}: {key} ({rec['object'].get('size', 0) / 1e6:.0f} MB) -> enqueuing to SQS for spot instance")
        s3.put_object(Bucket=bucket, Key=outp + "started", Body=b"")
        try:
            enqueue_and_ensure(bucket, key, job)
        except Exception as e:
            _log(f"job {job}: enqueue failed: {e}")
            s3.put_object(Bucket=bucket, Key=outp + "error.txt", Body=f"could not enqueue the job: {e}".encode()[:4000])
        return

    # Non-S3 trigger (EventBridge Spot eviction, EC2 termination, scheduled sweeper, or direct recovery)
    detail_type = event.get("detail-type") if isinstance(event, dict) else type(event).__name__
    _log(f"triggered by system event ({detail_type or 'direct'}), checking queue depth...")
    queue_url = os.environ.get("QUEUE_URL")
    bucket = os.environ.get("BUCKET")
    if queue_url:
        try:
            ensure_workers(queue_url, bucket=bucket)
        except Exception as e:
            _log(f"ensure_workers failed: {e}")
    else:
        _log("warning: QUEUE_URL not set in environment")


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
