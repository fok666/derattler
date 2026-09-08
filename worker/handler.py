"""S3 ObjectCreated(in/{id}/{name}) -> ffmpeg vidstab two-pass -> out/{id}/{stabilized,preview}.mp4 | error.txt"""
import os, shutil, subprocess, time, urllib.parse

FFMPEG = os.environ.get("FFMPEG", os.path.join(os.path.dirname(os.path.abspath(__file__)), "ffmpeg"))
# ponytail: fixed strength; pass smoothing via x-amz-meta-smoothing on the upload when a knob is wanted
SHAKINESS, SMOOTHING = 8, 30
MARGIN_S = 60  # keep this much of the Lambda budget for uploading results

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
timeout 6h python3 handler.py "$IN" stabilized.mp4 preview.mp4 21600 2> err.txt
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


def _run(cmd, timeout):
    p = subprocess.run([cmd[0], "-hide_banner", *cmd[1:]], capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError("\n".join(p.stderr.splitlines()[-50:]))


def stabilize(src, out, preview, deadline):
    """Two-pass vidstab: src -> H.264 `out`; plus a 15 s original|stabilized `preview`. Gives up at `deadline` (time.monotonic)."""
    trf = out + ".trf"
    left = lambda: max(1.0, deadline - time.monotonic())
    _run([FFMPEG, "-y", "-i", src,
          "-vf", f"vidstabdetect=shakiness={SHAKINESS}:accuracy=15:result={trf}",
          "-f", "null", "-"], left())
    _run([FFMPEG, "-y", "-i", src,
          "-vf", f"vidstabtransform=input={trf}:smoothing={SMOOTHING}:optzoom=1:interpol=bicubic,unsharp=5:5:0.8:3:3:0.4",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
          "-c:a", "aac", "-movflags", "+faststart", out], left())
    _run([FFMPEG, "-y", "-t", "15", "-i", src, "-t", "15", "-i", out,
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
    s3.put_object(Bucket=bucket, Key=outp + "started", Body=b"")
    if prefix == "long":  # too long for Lambda: hand it to a spot instance and return
        try:
            launch(bucket, key, job)
        except Exception as e:
            s3.put_object(Bucket=bucket, Key=outp + "error.txt", Body=f"could not start the spot instance: {e}".encode()[:4000])
        return
    work = f"/tmp/{job}"
    os.makedirs(work, exist_ok=True)
    src, out, prev = f"{work}/in{os.path.splitext(key)[1]}", f"{work}/stabilized.mp4", f"{work}/preview.mp4"
    # ponytail: 15 min hard ceiling per clip; run this same file in a Fargate Spot task when it bites
    deadline = time.monotonic() + context.get_remaining_time_in_millis() / 1000 - MARGIN_S
    try:
        s3.download_file(bucket, key, src)
        stabilize(src, out, prev, deadline)
        for f in (out, prev):
            s3.upload_file(f, bucket, outp + os.path.basename(f), ExtraArgs={"ContentType": "video/mp4"})
    except subprocess.TimeoutExpired:
        s3.put_object(Bucket=bucket, Key=outp + "error.txt", Body=b"timed out: clip too long for the 15-minute Lambda limit")
    except Exception as e:  # ffmpeg failure, bad input, S3 hiccup: surface it in the UI, never retry
        s3.put_object(Bucket=bucket, Key=outp + "error.txt", Body=str(e).encode()[:4000])
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":  # EC2 path: python3 handler.py IN OUT PREVIEW SECONDS -> only the failure reason on stderr
    import sys
    try:
        stabilize(sys.argv[1], sys.argv[2], sys.argv[3], time.monotonic() + float(sys.argv[4]))
    except Exception as e:
        sys.exit(str(e) or repr(e))
