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


EC2_SPOT_RATE_PER_SEC = 0.047 / 3600  # c7a.large / r8a.large spot rate
EC2_BOOT_TIME_S = 50


def parse_created_dt(job_id):
    if not job_id or not isinstance(job_id, str) or len(job_id) < 15:
        return None
    try:
        return dt.datetime.strptime(job_id[:15], "%Y%m%d-%H%M%S").replace(tzinfo=dt.timezone.utc)
    except Exception:
        return None


def parse_created_at(job_id):
    t = parse_created_dt(job_id)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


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


def calculate_actual(backend, out, now, job_id=None):
    if "started" not in out and "heartbeat" not in out:
        return None, None

    # If this is an EC2 job without a separate heartbeat marker,
    # the legacy worker was overwriting out["started"] every 60 seconds.
    # In that case, use job creation time as start time so the timer doesn't reset.
    if backend == "ec2" and "heartbeat" not in out and job_id:
        t_start = parse_created_dt(job_id) or out.get("started")
    else:
        t_start = out.get("started") or out.get("heartbeat")

    if not t_start:
        return None, None

    if "stabilized.mp4" in out:
        dur = max(1, int((out["stabilized.mp4"] - t_start).total_seconds()))
    elif "error.txt" in out:
        dur = max(1, int((out["error.txt"] - t_start).total_seconds()))
    else:
        dur = max(0, int((now - t_start).total_seconds()))

    cost = round((dur + EC2_BOOT_TIME_S) * EC2_SPOT_RATE_PER_SEC, 4)
    return dur, cost


def derive(out, now):
    """out = {filename: LastModified} under out/{id}/. Returns (status, error_text_or_None). Pure."""
    if "stabilized.mp4" in out:
        return "done", None
    if "previews_done" in out:
        return "preview_ready", None
    if "error.txt" in out:
        return "failed", None  # caller fetches the text
    last_ping = out.get("heartbeat") or out.get("started")
    if last_ping:
        if (now - last_ping).total_seconds() > STALE_S:
            return "failed", "worker stopped reporting (spot instance was reclaimed or interrupted)"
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
            j = jobs.setdefault(p[1], {"id": p[1], "name": "?", "backend": "ec2", "out": {}, "meta": None, "size": 0})
            if p[0] in ("in", "long"):
                if p[2] != "profiles.json" and not p[2].endswith(".json") and not p[2].startswith("meta_"):
                    j["name"], j["backend"] = p[2], "ec2"
                    j["size"] = o.get("Size", 0)
            elif p[0] == "out":
                j["out"][p[2]] = o["LastModified"]
                if p[2].startswith("source_"):
                    j["source_job_id"] = p[2][len("source_"):]
                if p[2].startswith("meta_"):
                    m = re.match(r"meta_(\d+)s_(\d+)x(\d+)(_ds)?", p[2])
                    if m:
                        j["meta"] = {
                            "duration": int(m.group(1)),
                            "width": int(m.group(2)),
                            "height": int(m.group(3)),
                            "downscale": bool(m.group(4)),
                        }
    result = []
    for j in sorted(jobs.values(), key=lambda j: j["id"], reverse=True):
        status, err = derive(j["out"], now)
        meta = j.get("meta") or {}
        est_dur, est_cost = estimate_job(
            j["backend"],
            duration_s=meta.get("duration"),
            width=meta.get("width"),
            height=meta.get("height"),
            downscale=meta.get("downscale", False),
            file_size=j.get("size"),
        )
        act_dur, act_cost = calculate_actual(j["backend"], j["out"], now, job_id=j["id"])
        r = {
            "id": j["id"],
            "name": j["name"],
            "backend": j["backend"],
            "status": status,
            "created_at": parse_created_at(j["id"]),
            "estimated_duration_s": est_dur,
            "estimated_cost_usd": est_cost,
            "actual_duration_s": act_dur,
            "actual_cost_usd": act_cost if status == "done" else None,
        }
        if "source_job_id" in j:
            r["source_job_id"] = j["source_job_id"]
        if status == "failed":
            r["error"] = err or s3.get_object(Bucket=BUCKET, Key=f"out/{j['id']}/error.txt")["Body"].read().decode()[:4000]
        if status == "preview_ready":
            manifest = None
            if "preview_manifest.json" in j["out"]:
                try:
                    obj = s3.get_object(Bucket=BUCKET, Key=f"out/{j['id']}/preview_manifest.json")
                    manifest = json.loads(obj["Body"].read().decode())
                except Exception:
                    manifest = None
            r["orig_url"] = _presign(f"out/{j['id']}/sample_orig.mp4")
            r["sample_start_s"] = manifest.get("sample_start_s", 0.0) if manifest else 0.0
            r["sample_duration_s"] = manifest.get("sample_duration_s", 5.0) if manifest else 5.0
            previews = []
            if manifest and "profiles" in manifest:
                for p in manifest["profiles"]:
                    pid = p["id"]
                    previews.append({
                        "id": pid,
                        "label": p.get("label", pid),
                        "engine": p.get("engine", "vidstab"),
                        "params": p.get("params"),
                        "url": _presign(f"out/{j['id']}/sample_{pid}.mp4")
                    })
            else:
                for k in sorted(j["out"].keys()):
                    m = re.match(r"^sample_([a-zA-Z0-9_-]+)\.mp4$", k)
                    if m and m.group(1) != "orig":
                        pid = m.group(1)
                        previews.append({
                            "id": pid,
                            "label": pid,
                            "url": _presign(f"out/{j['id']}/{k}")
                        })
            r["previews"] = previews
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
            except Exception:
                pass
    return {
        "handheld": {"label": "Handheld (Balanced)", "category": "production", "description": "Default", "params": DEFAULT_VIDSTAB}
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


DEFAULT_DESHAKE = {
    "rx": 64,
    "ry": 64,
    "edge": "mirror",
    "blocksize": 32,
    "contrast": 125,
    "search": 0,
}


def validate_deshake(raw):
    if raw is None:
        return dict(DEFAULT_DESHAKE)
    if not isinstance(raw, dict):
        raise ValueError("deshake parameters must be an object")

    res = dict(DEFAULT_DESHAKE)
    for k, v in raw.items():
        if k not in DEFAULT_DESHAKE:
            raise ValueError(f"unknown deshake parameter: {k}")
        res[k] = v

    if not isinstance(res["rx"], int) or isinstance(res["rx"], bool) or not (1 <= res["rx"] <= 64):
        raise ValueError("rx must be an integer between 1 and 64")
    if not isinstance(res["ry"], int) or isinstance(res["ry"], bool) or not (1 <= res["ry"] <= 64):
        raise ValueError("ry must be an integer between 1 and 64")
    if res["edge"] not in ("mirror", "blank", "original", "clamp"):
        raise ValueError("edge must be 'mirror', 'blank', 'original', or 'clamp'")
    if res["blocksize"] not in (4, 8, 16, 32, 64):
        raise ValueError("blocksize must be 4, 8, 16, 32, or 64")
    if not isinstance(res["contrast"], int) or isinstance(res["contrast"], bool) or not (1 <= res["contrast"] <= 255):
        raise ValueError("contrast must be an integer between 1 and 255")
    if res["search"] not in (0, 1):
        raise ValueError("search must be 0 (exhaustive) or 1 (16x16)")

    return res


def validate_profile(prof):
    if not isinstance(prof, dict):
        raise ValueError("profile must be an object")
    engine = prof.get("engine", "vidstab")
    if engine not in ("vidstab", "deshake"):
        raise ValueError(f"unknown engine: {engine}")

    raw_params = prof.get("params", {})
    if engine == "vidstab":
        validated_params = validate_vidstab(raw_params)
    elif engine == "deshake":
        validated_params = validate_deshake(raw_params)

    res = dict(prof)
    res["engine"] = engine
    res["params"] = validated_params
    return res


def validate_profiles(profiles):
    if not profiles:
        return ["handheld", "mild", "action"]
    if isinstance(profiles, str):
        profiles = [p.strip() for p in profiles.split(",") if p.strip()]
    if not isinstance(profiles, list):
        raise ValueError("profiles must be a list of strings")
    known = set(load_presets().keys())
    for p in profiles:
        if p not in known:
            raise ValueError(f"unknown profile: {p}")
    return profiles


def create_job(filename, backend=None, downscale=False, vidstab=None, duration=None, width=None, height=None,
               mode=None, profiles=None):
    name = UNSAFE.sub("_", os.path.basename(filename))[-100:] or "video"
    job_id = f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{secrets.token_hex(2)}"
    prefix = "in"  # all clips go to in/ -> SQS -> spot instance
    fields = {}
    conditions: list = [["content-length-range", 0, MAX_BYTES]]
    if downscale:  # worker reads this object metadata and scales the stabilized output to 1080p
        fields["x-amz-meta-downscale"] = "1080p"
        conditions.append({"x-amz-meta-downscale": "1080p"})
    if mode == "preview":
        valid_profiles = validate_profiles(profiles)
        prof_str = ",".join(valid_profiles)
        fields["x-amz-meta-mode"] = "preview"
        conditions.append({"x-amz-meta-mode": "preview"})
        fields["x-amz-meta-profiles"] = prof_str
        conditions.append({"x-amz-meta-profiles": prof_str})
    else:
        validated_vs = validate_vidstab(vidstab)
        vs_json = json.dumps(validated_vs, separators=(',', ':'))
        fields["x-amz-meta-vidstab"] = vs_json
        conditions.append({"x-amz-meta-vidstab": vs_json})

    if duration is not None and width is not None and height is not None:
        try:
            dur_int = max(1, int(round(float(duration))))
            w_int, h_int = int(width), int(height)
            ds_tag = "_ds" if downscale else ""
            meta_key = f"out/{job_id}/meta_{dur_int}s_{w_int}x{h_int}{ds_tag}"
            s3.put_object(Bucket=BUCKET, Key=meta_key, Body=b"")
        except Exception:
            pass

    post = s3.generate_presigned_post(BUCKET, f"{prefix}/{job_id}/{name}", Fields=fields,
                                      Conditions=conditions, ExpiresIn=URL_TTL)
    return {"id": job_id, "backend": "ec2", **post}


def create_staged_video(filename, duration=None, width=None, height=None):
    name = UNSAFE.sub("_", os.path.basename(filename))[-100:] or "video"
    vid_id = f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{secrets.token_hex(2)}"
    prefix = f"raw/{vid_id}"
    fields = {}
    conditions = [["content-length-range", 0, MAX_BYTES]]
    if duration is not None:
        dur_str = str(int(round(float(duration))))
        fields["x-amz-meta-duration"] = dur_str
        conditions.append({"x-amz-meta-duration": dur_str})
    if width is not None:
        w_str = str(int(width))
        fields["x-amz-meta-width"] = w_str
        conditions.append({"x-amz-meta-width": w_str})
    if height is not None:
        h_str = str(int(height))
        fields["x-amz-meta-height"] = h_str
        conditions.append({"x-amz-meta-height": h_str})

    if duration is not None and width is not None and height is not None:
        try:
            meta_key = f"{prefix}/meta_{int(round(float(duration)))}s_{int(width)}x{int(height)}"
            s3.put_object(Bucket=BUCKET, Key=meta_key, Body=b"")
        except Exception:
            pass

    post = s3.generate_presigned_post(BUCKET, f"{prefix}/{name}", Fields=fields,
                                      Conditions=conditions, ExpiresIn=URL_TTL)
    return {"video_id": vid_id, "filename": name, **post}


def list_staged_videos():
    videos = {}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix="raw/"):
        for o in page.get("Contents", []):
            parts = o["Key"].split("/", 2)
            if len(parts) != 3 or not JOB_ID.fullmatch(parts[1]):
                continue
            vid_id, fname = parts[1], parts[2]
            v = videos.setdefault(vid_id, {
                "id": vid_id, "name": "?", "size": 0, "created_at": parse_created_at(vid_id),
                "duration": None, "width": None, "height": None, "url": ""
            })
            if fname.startswith("meta_"):
                m = re.match(r"meta_(\d+)s_(\d+)x(\d+)", fname)
                if m:
                    v["duration"] = int(m.group(1))
                    v["width"] = int(m.group(2))
                    v["height"] = int(m.group(3))
            else:
                v["name"] = fname
                v["size"] = o.get("Size", 0)
                v["url"] = _presign(o["Key"])

    result = [v for v in videos.values() if v["url"]]
    return sorted(result, key=lambda x: x["id"], reverse=True)


def delete_staged_video(video_id):
    if not isinstance(video_id, str) or not JOB_ID.fullmatch(video_id):
        raise ValueError(f"invalid video ID: {video_id}")
    keys = [{"Key": o["Key"]} for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=f"raw/{video_id}/")
            for o in page.get("Contents", [])]
    if keys:
        s3.delete_objects(Bucket=BUCKET, Delete={"Objects": keys})


def dispatch_job(source_id, mode="preview", sample_start_s=None, sample_duration_s=5.0, downscale=False,
                 profiles=None, profile=None, vidstab=None):
    if not isinstance(source_id, str) or not JOB_ID.fullmatch(source_id):
        raise ValueError(f"invalid source ID: {source_id}")

    src_key = None
    for prefix in (f"raw/{source_id}/", f"in/{source_id}/"):
        resp = s3.list_objects_v2(Bucket=BUCKET, Prefix=prefix)
        for obj in resp.get("Contents", []):
            fname = os.path.basename(obj["Key"])
            if not fname.startswith("meta_"):
                src_key = obj["Key"]
                break
        if src_key:
            break

    if not src_key:
        raise ValueError(f"source {source_id} file not found or expired")

    filename = os.path.basename(src_key)
    new_job_id = f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{secrets.token_hex(2)}"
    dst_key = f"in/{new_job_id}/{filename}"

    meta = {"source-job": source_id}
    if downscale:
        meta["downscale"] = "1080p"

    if mode == "preview":
        meta["mode"] = "preview"
        if sample_start_s is not None and str(sample_start_s).strip() != "":
            meta["sample-start"] = str(sample_start_s)
        if sample_duration_s:
            meta["sample-duration"] = str(sample_duration_s)

        if profiles:
            validated_profiles = []
            for p in profiles:
                if isinstance(p, dict):
                    validated_profiles.append(validate_profile(p))
                elif isinstance(p, str):
                    known = load_presets()
                    if p in known:
                        pr = dict(known[p])
                        pr["id"] = p
                        validated_profiles.append(pr)
                    else:
                        raise ValueError(f"unknown profile: {p}")
            if any(isinstance(p, dict) for p in profiles):
                s3.put_object(
                    Bucket=BUCKET,
                    Key=f"out/{new_job_id}/profiles.json",
                    Body=json.dumps(validated_profiles).encode("utf-8"),
                    ContentType="application/json"
                )
            meta["profiles"] = ",".join(p.get("id", str(p)) if isinstance(p, dict) else str(p) for p in validated_profiles)
        else:
            meta["profiles"] = "handheld,mild,action"
    else:
        meta["mode"] = "full"
        if profile and isinstance(profile, dict):
            vp = validate_profile(profile)
            meta["engine"] = vp["engine"]
            meta["params"] = json.dumps(vp["params"], separators=(',', ':'))
        elif vidstab:
            meta["engine"] = "vidstab"
            validated_vs = validate_vidstab(vidstab)
            meta["params"] = json.dumps(validated_vs, separators=(',', ':'))
            meta["vidstab"] = meta["params"]

    s3.copy_object(
        Bucket=BUCKET,
        CopySource={"Bucket": BUCKET, "Key": src_key},
        Key=dst_key,
        Metadata=meta,
        MetadataDirective="REPLACE"
    )
    s3.put_object(Bucket=BUCKET, Key=f"out/{new_job_id}/source_{source_id}", Body=b"")
    return {"id": new_job_id, "status": "queued", "name": filename, "source_id": source_id, "source_job_id": source_id, "backend": "ec2", "mode": mode}


def reapply_job(source_job_id, backend=None, downscale=False, vidstab=None, mode=None, profiles=None, profile=None,
                sample_start_s=None, sample_duration_s=5.0):
    return dispatch_job(source_job_id, mode=mode or "full", sample_start_s=sample_start_s, sample_duration_s=sample_duration_s,
                        downscale=downscale, profiles=profiles, profile=profile, vidstab=vidstab)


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
        return _resp(200, {"service": "derattler-api", "version": "1.0", "status": "ok"})
    if method == "GET" and path == "/presets":
        return _resp(200, load_presets())
    if not hmac.compare_digest(event.get("headers", {}).get("authorization", ""), "Bearer " + TOKEN):
        return _resp(401, {"error": "bad token"})
    if method == "GET" and path == "/videos":
        return _resp(200, list_staged_videos())
    if method == "POST" and path == "/videos":
        raw = event.get("body") or "{}"
        body = json.loads(base64.b64decode(raw) if event.get("isBase64Encoded") else raw)
        try:
            return _resp(200, create_staged_video(str(body.get("filename", "video")),
                                                  duration=body.get("duration"),
                                                  width=body.get("width"),
                                                  height=body.get("height")))
        except ValueError as e:
            return _resp(400, {"error": str(e)})
    m_vid = re.fullmatch(r"/videos/(\d{8}-\d{6}-[0-9a-f]{4})", path)
    if method == "DELETE" and m_vid:
        try:
            delete_staged_video(m_vid.group(1))
            return _resp(204)
        except ValueError as e:
            return _resp(400, {"error": str(e)})
    if method == "GET" and path == "/jobs":
        return _resp(200, list_jobs())
    if method == "POST" and path == "/jobs":
        raw = event.get("body") or "{}"
        body = json.loads(base64.b64decode(raw) if event.get("isBase64Encoded") else raw)
        try:
            src_id = body.get("source_video_id") or body.get("source_id") or body.get("source_job_id")
            if src_id:
                return _resp(200, dispatch_job(src_id,
                                               mode=body.get("mode", "preview" if body.get("profiles") else "full"),
                                               sample_start_s=body.get("sample_start_s"),
                                               sample_duration_s=body.get("sample_duration_s", 5.0),
                                               downscale=bool(body.get("downscale")),
                                               profiles=body.get("profiles"),
                                               profile=body.get("profile"),
                                               vidstab=body.get("vidstab")))
            return _resp(200, create_job(str(body.get("filename", "video")), body.get("backend"),
                                         bool(body.get("downscale")), body.get("vidstab"),
                                         duration=body.get("duration"), width=body.get("width"),
                                         height=body.get("height"), mode=body.get("mode"),
                                         profiles=body.get("profiles")))
        except ValueError as e:
            return _resp(400, {"error": str(e)})
    m = re.fullmatch(r"/jobs/(\d{8}-\d{6}-[0-9a-f]{4})", path)
    if method == "DELETE" and m:
        delete_job(m.group(1))
        return _resp(204)
    return _resp(404, {"error": "not found"})
