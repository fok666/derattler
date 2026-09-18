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


def validate_vidstab(raw):
    if raw is None:
        return dict(DEFAULT_VIDSTAB)
    if not isinstance(raw, dict):
        raise ValueError("vidstab parameters must be an object")

    res = dict(DEFAULT_VIDSTAB)
    for k, v in raw.items():
        if k not in DEFAULT_VIDSTAB:
            raise ValueError(f"unknown vidstab parameter: {k}")
        res[k] = v

    if not isinstance(res["shakiness"], int) or isinstance(res["shakiness"], bool) or not (1 <= res["shakiness"] <= 10):
        raise ValueError("shakiness must be an integer between 1 and 10")
    if not isinstance(res["accuracy"], int) or isinstance(res["accuracy"], bool) or not (1 <= res["accuracy"] <= 15):
        raise ValueError("accuracy must be an integer between 1 and 15")
    if not isinstance(res["stepsize"], int) or isinstance(res["stepsize"], bool) or not (1 <= res["stepsize"] <= 32):
        raise ValueError("stepsize must be an integer between 1 and 32")
    if not isinstance(res["optzoom"], int) or isinstance(res["optzoom"], bool) or res["optzoom"] not in (0, 1, 2):
        raise ValueError("optzoom must be 0, 1, or 2")
    if not isinstance(res["zoomspeed"], (int, float)) or isinstance(res["zoomspeed"], bool) or not (0.01 <= float(res["zoomspeed"]) <= 1.0):
        raise ValueError("zoomspeed must be a number between 0.01 and 1.0")
    res["zoomspeed"] = float(res["zoomspeed"])
    if not isinstance(res["smoothing"], int) or isinstance(res["smoothing"], bool) or not (0 <= res["smoothing"] <= 100):
        raise ValueError("smoothing must be an integer between 0 and 100")
    if not isinstance(res["maxshift"], int) or isinstance(res["maxshift"], bool) or not (-1 <= res["maxshift"] <= 1000):
        raise ValueError("maxshift must be an integer between -1 and 1000")
    if not isinstance(res["maxangle"], (int, float)) or isinstance(res["maxangle"], bool) or not (-1.0 <= float(res["maxangle"]) <= 3.14):
        raise ValueError("maxangle must be a number between -1.0 and 3.14")
    res["maxangle"] = float(res["maxangle"])
    if not isinstance(res["crop"], int) or isinstance(res["crop"], bool) or res["crop"] not in (0, 1):
        raise ValueError("crop must be 0 or 1")
    if not isinstance(res["tripod"], int) or isinstance(res["tripod"], bool) or res["tripod"] not in (0, 1):
        raise ValueError("tripod must be 0 or 1")
    if res["interpol"] not in ("bicubic", "bilinear", "linear", "no"):
        raise ValueError("interpol must be 'bicubic', 'bilinear', 'linear', or 'no'")

    return res


def create_job(filename, backend=None, downscale=False, vidstab=None):
    name = UNSAFE.sub("_", os.path.basename(filename))[-100:] or "video"
    job_id = f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{secrets.token_hex(2)}"
    prefix = "long" if backend == "ec2" else "in"  # long/ -> spot instance, in/ -> Lambda (see worker)
    fields = {}
    conditions: list = [["content-length-range", 0, MAX_BYTES]]
    if downscale:  # worker reads this object metadata and scales the stabilized output to 1080p
        fields["x-amz-meta-downscale"] = "1080p"
        conditions.append({"x-amz-meta-downscale": "1080p"})
    validated_vs = validate_vidstab(vidstab)
    vs_json = json.dumps(validated_vs, separators=(',', ':'))
    fields["x-amz-meta-vidstab"] = vs_json
    conditions.append({"x-amz-meta-vidstab": vs_json})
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
        try:
            return _resp(200, create_job(str(body.get("filename", "video")), body.get("backend"),
                                         bool(body.get("downscale")), body.get("vidstab")))
        except ValueError as e:
            return _resp(400, {"error": str(e)})
    m = re.fullmatch(r"/jobs/(\d{8}-\d{6}-[0-9a-f]{4})", path)
    if method == "DELETE" and m:
        delete_job(m.group(1))
        return _resp(204)
    return _resp(404, {"error": "not found"})
