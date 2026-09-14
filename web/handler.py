"""Function URL handler: serves index.html and a 3-route JSON API. Job state lives in S3 object names, nothing else."""
import base64, datetime as dt, hmac, json, os, re, secrets, time
import boto3
from botocore.config import Config

BUCKET, TOKEN = os.environ["BUCKET"], os.environ["APP_TOKEN"]
MAX_BYTES = 2 * 1024 ** 3
URL_TTL = 3600
STALE_S = 16 * 60  # worker hard limit is 15 min; "processing" longer than this means the worker died
JOB_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{4}")
UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
REGION = os.environ.get("AWS_REGION", "eu-west-1")
# regional endpoint + SigV4: the global s3.amazonaws.com answers 307 for a fresh non-us-east-1 bucket, which breaks browser POSTs
s3 = boto3.client("s3", region_name=REGION, endpoint_url=f"https://s3.{REGION}.amazonaws.com", config=Config(signature_version="s3v4"))
HTML = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html"), encoding="utf-8").read()


def derive(out, now):
    """out = {filename: LastModified} under out/{id}/. Returns (status, error_text_or_None). Pure."""
    if "error.txt" in out:
        return "failed", None  # caller fetches the text
    if "stabilized.mp4" in out:
        return "done", None
    if "started" in out:
        if (now - out["started"]).total_seconds() > STALE_S:
            return "failed", "worker stopped reporting (Lambda 15-minute limit hit, or the spot instance was reclaimed)"
        return "processing", None
    return "queued", None


def _presign(key, **params):
    return s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": key, **params}, ExpiresIn=URL_TTL)


def list_jobs():
    # ponytail: one full-bucket listing per poll; fine for hundreds of 7-day jobs, DynamoDB when it isn't
    now, jobs = dt.datetime.now(dt.timezone.utc), {}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET):
        for o in page.get("Contents", []):
            p = o["Key"].split("/", 2)
            if len(p) != 3 or not JOB_ID.fullmatch(p[1]):
                continue
            j = jobs.setdefault(p[1], {"id": p[1], "name": "?", "backend": "lambda", "out": {}})
            if p[0] in ("in", "long"):
                j["name"], j["backend"] = p[2], "ec2" if p[0] == "long" else "lambda"
            elif p[0] == "out":
                j["out"][p[2]] = o["LastModified"]
    result = []
    for j in sorted(jobs.values(), key=lambda j: j["id"], reverse=True):
        status, err = derive(j["out"], now)
        r = {"id": j["id"], "name": j["name"], "backend": j["backend"], "status": status}
        if status == "failed":
            r["error"] = err or s3.get_object(Bucket=BUCKET, Key=f"out/{j['id']}/error.txt")["Body"].read().decode()[:4000]
        if status == "done":
            r["preview_url"] = _presign(f"out/{j['id']}/preview.mp4")
            r["download_url"] = _presign(f"out/{j['id']}/stabilized.mp4",
                                         ResponseContentDisposition=f'attachment; filename="stabilized-{os.path.splitext(j["name"])[0]}.mp4"')
        result.append(r)
    return result


def create_job(filename, backend=None, downscale=False):
    name = UNSAFE.sub("_", os.path.basename(filename))[-100:] or "video"
    job_id = f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{secrets.token_hex(2)}"
    prefix = "long" if backend == "ec2" else "in"  # long/ -> spot instance, in/ -> Lambda (see worker)
    fields = {}
    conditions: list = [["content-length-range", 0, MAX_BYTES]]
    if downscale:  # worker reads this object metadata and scales the stabilized output to 1080p
        fields["x-amz-meta-downscale"] = "1080p"
        conditions.append({"x-amz-meta-downscale": "1080p"})
    post = s3.generate_presigned_post(BUCKET, f"{prefix}/{job_id}/{name}", Fields=fields,
                                      Conditions=conditions, ExpiresIn=URL_TTL)
    return {"id": job_id, "backend": "ec2" if prefix == "long" else "lambda", **post}


def delete_job(job_id):
    for prefix in (f"in/{job_id}/", f"long/{job_id}/", f"out/{job_id}/"):
        keys = [{"Key": o["Key"]} for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=prefix)
                for o in page.get("Contents", [])]
        if keys:
            s3.delete_objects(Bucket=BUCKET, Delete={"Objects": keys})


def _resp(code, body=None):
    return {"statusCode": code, "headers": {"content-type": "application/json"}, "body": json.dumps(body) if body is not None else ""}


def handler(event, context):
    method, path = event["requestContext"]["http"]["method"], event["rawPath"]
    if method == "GET" and path == "/":
        return {"statusCode": 200, "headers": {"content-type": "text/html; charset=utf-8"}, "body": HTML}
    if not hmac.compare_digest(event.get("headers", {}).get("authorization", ""), "Bearer " + TOKEN):
        return _resp(401, {"error": "bad token"})
    if method == "GET" and path == "/jobs":
        return _resp(200, list_jobs())
    if method == "POST" and path == "/jobs":
        raw = event.get("body") or "{}"
        body = json.loads(base64.b64decode(raw) if event.get("isBase64Encoded") else raw)
        return _resp(200, create_job(str(body.get("filename", "video")), body.get("backend"), bool(body.get("downscale"))))
    m = re.fullmatch(r"/jobs/(\d{8}-\d{6}-[0-9a-f]{4})", path)
    if method == "DELETE" and m:
        delete_job(m.group(1))
        return _resp(204)
    return _resp(404, {"error": "not found"})
