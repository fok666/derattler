"""S3 ObjectCreated(in/{id}/{name}) -> ffmpeg vidstab two-pass -> out/{id}/{stabilized,preview}.mp4 | error.txt"""
import json, os, shutil, subprocess, time, urllib.parse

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


# ---- long jobs: one-shot spot instance running this same file ----
# Everything this script prints goes to /var/log/cloud-init-output.log, which the CloudWatch
# agent ships to the log group in {cw_param}, one stream per instance id.
USER_DATA = r"""#!/bin/bash
# derattler long-job worker. Runs once; the instance terminates on shutdown (InstanceInitiatedShutdownBehavior=terminate).
log(){{ echo "[$(date -u +%H:%M:%SZ)] derattler: $*"; }}
trap 'log "shutting down"; sleep 10; shutdown -h now' EXIT  # sleep: let the CloudWatch agent flush the last lines
export AWS_DEFAULT_REGION={region}
B={bucket}; K="{key}"; O=out/{job}; T0=$SECONDS
cd /tmp || exit 1
log "job {job} starting"
dnf install -y -q amazon-cloudwatch-agent >/dev/null 2>&1 &&
  amazon-cloudwatch-agent-ctl -a fetch-config -m ec2 -s -c ssm:{cw_param} >/dev/null ||
  log "no CloudWatch agent; this log stays in /var/log/cloud-init-output.log"
aws s3 cp --no-progress s3://$B/{code_key} worker.zip && python3 -m zipfile -e worker.zip . && chmod +x ffmpeg
touch hb; aws s3 cp hb s3://$B/$O/started >/dev/null 2>&1
(while true; do aws s3 cp hb s3://$B/$O/heartbeat >/dev/null 2>&1; sleep 60; done) &
IN=in.${{K##*.}}
log "downloading s3://$B/$K"
aws s3 cp --no-progress "s3://$B/$K" "$IN" || {{ echo "download failed: s3://$B/$K" > err.txt; aws s3 cp --no-progress err.txt s3://$B/$O/error.txt; exit 1; }}
log "input $(du -h "$IN" | cut -f1) in $((SECONDS-T0)) s; ffmpeg progress follows every 30 s"
DS=$(aws s3api head-object --bucket $B --key "$K" --query Metadata.downscale --output text 2>/dev/null)
VS=$(aws s3api head-object --bucket $B --key "$K" --query Metadata.vidstab --output text 2>/dev/null)
touch ffmpeg.log; (tail -F -n +1 ffmpeg.log 2>/dev/null | tr '\r' '\n') &
FF_LOG=/tmp/ffmpeg.log timeout 6h python3 handler.py "$IN" stabilized.mp4 preview.mp4 21600 "$DS" "$VS" 2> err.txt
rc=$?
if [ $rc -eq 0 ]; then
  log "uploading results"
  aws s3 cp --no-progress stabilized.mp4 s3://$B/$O/stabilized.mp4 --content-type video/mp4
  aws s3 cp --no-progress preview.mp4 s3://$B/$O/preview.mp4 --content-type video/mp4
  log "done in $((SECONDS-T0)) s"
else
  [ $rc -eq 124 ] && echo "timed out after 6 h" >> err.txt
  log "failed (rc=$rc) after $((SECONDS-T0)) s: $(tail -c 300 err.txt)"
  tail -c 4000 err.txt | aws s3 cp --no-progress - s3://$B/$O/error.txt
fi
"""


def launch(bucket, key, job):
    """Start a one-shot spot instance for a long job; fall back to on-demand once if spot has no capacity."""
    import boto3
    ec2 = boto3.client("ec2")
    params = dict(
        ImageId="resolve:ssm:/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64",
        InstanceType=os.environ["INSTANCE_TYPE"], MinCount=1, MaxCount=1,
        UserData=USER_DATA.format(bucket=bucket, key=key, job=job, code_key=os.environ["CODE_KEY"],
                                  region=os.environ["AWS_REGION"], cw_param=os.environ["CW_CONFIG_PARAM"]),
        IamInstanceProfile={"Arn": os.environ["INSTANCE_PROFILE_ARN"]},
        SecurityGroupIds=[os.environ["SECURITY_GROUP_ID"]],
        InstanceInitiatedShutdownBehavior="terminate",
        MetadataOptions={"HttpTokens": "required"},
        BlockDeviceMappings=[{"DeviceName": "/dev/xvda", "Ebs": {"VolumeSize": 30, "VolumeType": "gp3", "DeleteOnTermination": True}}],
        TagSpecifications=[{"ResourceType": "instance", "Tags": [{"Key": "Name", "Value": f"derattler-{job}"}, {"Key": "derattler-job", "Value": job}]}],
    )
    try:
        r = ec2.run_instances(**params, InstanceMarketOptions={"MarketType": "spot", "SpotOptions": {"SpotInstanceType": "one-time", "InstanceInterruptionBehavior": "terminate"}})
    except ec2.exceptions.ClientError as e:
        # ponytail: any spot ClientError falls back to on-demand once; narrow to specific codes when one shows up in error.txt
        _log(f"job {job}: spot launch failed ({e.response['Error']['Code']}), falling back to on-demand")
        r = ec2.run_instances(**params)
    iid = r["Instances"][0]["InstanceId"]
    _log(f"job {job}: {iid} ({os.environ['INSTANCE_TYPE']}) launched -- "
         f"aws logs tail {os.environ['LOG_GROUP']} --log-stream-names {iid} --follow")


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
    if prefix == "long":  # too long for Lambda: hand it to a spot instance and return
        try:
            launch(bucket, key, job)
        except Exception as e:
            _log(f"job {job}: launch failed: {e}")
            s3.put_object(Bucket=bucket, Key=outp + "error.txt", Body=f"could not start the spot instance: {e}".encode()[:4000])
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
