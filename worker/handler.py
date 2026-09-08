"""S3 ObjectCreated(in/{id}/{name}) -> ffmpeg vidstab two-pass -> out/{id}/{stabilized,preview}.mp4 | error.txt"""
import os, shutil, subprocess, time, urllib.parse

FFMPEG = os.environ.get("FFMPEG", os.path.join(os.path.dirname(os.path.abspath(__file__)), "ffmpeg"))
# ponytail: fixed strength; pass smoothing via x-amz-meta-smoothing on the upload when a knob is wanted
SHAKINESS, SMOOTHING = 8, 30
MARGIN_S = 60  # keep this much of the Lambda budget for uploading results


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
    job = key.split("/")[1]
    outp = f"out/{job}/"
    s3.put_object(Bucket=bucket, Key=outp + "started", Body=b"")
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
