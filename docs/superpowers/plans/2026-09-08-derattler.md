# derattler Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A personal, near-zero-idle-cost AWS service that stabilizes uploaded videos with ffmpeg vidstab and serves results through a one-page web UI.

**Architecture:** Browser uploads straight to S3 via presigned POST; the S3 event invokes a worker Lambda (arm64, static ffmpeg in the zip) that writes `stabilized.mp4` + a side-by-side `preview.mp4` (or `error.txt`) under `out/{id}/`. A web Lambda behind a Function URL serves `index.html` and a three-route JSON API whose job status is derived purely from which S3 objects exist. Terraform (one file) owns the infra; a Makefile builds the zips.

**Tech Stack:** Python 3.12 (stdlib + boto3), ffmpeg 7 static (johnvansickle, arm64, libvidstab), Terraform ≥ 1.16 with hashicorp/aws ~> 6, vanilla HTML/JS, Docker (tests only), GNU make.

**Spec:** `docs/superpowers/specs/2026-09-08-derattler-design.md`

## Global Constraints

- AWS profile `fok666`, account `511637446646`, region `eu-west-1`. GitHub repo `fok666/derattler`, private.
- Lambda: python3.12, x86_64 (arm64 measured 1.7x slower on vidstab's single-threaded detector). Worker 10240 MB / 900 s / 10 GB ephemeral / reserved concurrency 2 / async retries 0. Web 256 MB / 15 s.
- Upload cap `2147483648` bytes via presigned-POST `content-length-range`. Presigned URLs expire in 3600 s.
- S3 lifecycle: expire at 7 days, abort multipart at 1 day. CloudWatch log retention 14 days.
- Auth: header `Authorization: Bearer <APP_TOKEN>` compared with `hmac.compare_digest`. `GET /` is the only unauthenticated route.
- vidstab: `shakiness=8:accuracy=15`, `smoothing=30:optzoom=1:interpol=bicubic`, `unsharp=5:5:0.8:3:3:0.4`. Output `libx264 -preset fast -crf 20 -pix_fmt yuv420p -c:a aac -movflags +faststart`. Preview: first 15 s, `hstack` original|stabilized, each `scale=-2:480,setsar=1`, no audio.
- Job id: `YYYYMMDD-HHMMSS-xxxx` (4 hex). Job status precedence: `error.txt` → failed; `stabilized.mp4` → done; `started` older than 16 min → failed ("timed out"); `started` → processing; else queued.
- Ponytail: no new dependencies, stdlib `unittest`, every deliberate ceiling gets a `# ponytail:` comment naming the upgrade path.
- Tests run inside `public.ecr.aws/lambda/python:3.12` (arm64) via `make test`; never require ffmpeg on the host.
- Commit after every task with `Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>`.

---

## File structure

| Path | Responsibility |
|---|---|
| `Makefile` | `build` (fetch ffmpeg, zip functions), `test` (docker), `deploy` (build + terraform apply), `clean` |
| `worker/handler.py` | S3 event → download → `stabilize()` → upload results / `error.txt` |
| `worker/test_worker.py` | synthesizes a jittery clip, runs `stabilize()`, asserts outputs are H.264 with the expected dimensions |
| `web/handler.py` | Function URL router: `GET /`, `GET/POST /jobs`, `DELETE /jobs/{id}`; `derive()` status logic |
| `web/index.html` | the UI, embedded into the web zip and served by `GET /` |
| `web/test_web.py` | `derive()` state table, 401 on bad token, 200 on `/` without token |
| `infra/main.tf` | bucket + CORS + lifecycle + notification, roles, two Lambdas, Function URL, budget, log groups, output |
| `README.md` | deploy in five commands, cost, ceilings |

---

### Task 1: Worker — stabilize pipeline + build/test plumbing

**Files:**
- Create: `worker/handler.py`, `worker/test_worker.py`, `Makefile`

**Interfaces:**
- Produces: `worker.handler.stabilize(src: str, out: str, preview: str, deadline: float) -> None` (raises `RuntimeError` with ffmpeg's last 50 stderr lines, or `subprocess.TimeoutExpired`), `worker.handler.FFMPEG: str`, `worker.handler.handler(event, context)`.
- Makefile targets `build/ffmpeg`, `build/web.zip`, `build/worker.zip`, `build`, `test`, `deploy`, `clean`.

- [ ] **Step 1: Write the Makefile** (test target needs `build/ffmpeg`; web zip target is used in Task 4 but costs nothing to define now)

```make
FFMPEG_URL = https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-arm64-static.tar.xz
PY_IMG     = public.ecr.aws/lambda/python:3.12
.PHONY: build test deploy clean

build: build/web.zip build/worker.zip

build/ffmpeg:                       # static arm64 ffmpeg with libvidstab, ~51 MB
	mkdir -p build/ff
	curl -fL $(FFMPEG_URL) | tar -xJ -C build/ff --strip-components=1
	mv build/ff/ffmpeg $@ && rm -rf build/ff

build/web.zip: web/handler.py web/index.html
	rm -f $@ && cd web && zip -q ../$@ handler.py index.html

build/worker.zip: worker/handler.py build/ffmpeg
	rm -f $@ && zip -qj $@ worker/handler.py build/ffmpeg

test: build/ffmpeg                  # same runtime image and ffmpeg binary as production
	docker run --rm --platform linux/arm64 -v "$(CURDIR)":/w -e FFMPEG=/w/build/ffmpeg -e AWS_DEFAULT_REGION=eu-west-1 \
	  --entrypoint sh $(PY_IMG) -c 'cd /w/web && python3.12 -m unittest -v && cd /w/worker && python3.12 -m unittest -v'

deploy: build
	cd infra && terraform init -input=false && terraform apply

clean:
	rm -rf build
```

- [ ] **Step 2: Write the failing test** `worker/test_worker.py`

```python
import subprocess, tempfile, time, unittest
from handler import FFMPEG, stabilize


class StabilizeTest(unittest.TestCase):
    def test_pipeline_produces_h264_output_and_side_by_side_preview(self):
        d = tempfile.mkdtemp()
        src, out, prev = f"{d}/shaky.mp4", f"{d}/stabilized.mp4", f"{d}/preview.mp4"
        # 3 s test pattern viewed through an oscillating crop window = synthetic camera shake
        subprocess.run([FFMPEG, "-y", "-f", "lavfi", "-i", "testsrc=size=400x300:rate=25:duration=3",
                        "-vf", "crop=320:240:40+30*sin(n/2):30+20*cos(n/3)", "-pix_fmt", "yuv420p", src],
                       check=True, capture_output=True)
        stabilize(src, out, prev, deadline=time.monotonic() + 120)
        for path, dims in ((out, "320x240"), (prev, "1280x480")):  # preview = two 640x480 panes
            info = subprocess.run([FFMPEG, "-i", path], capture_output=True, text=True).stderr
            self.assertIn("Video: h264", info, path)
            self.assertIn(dims, info, path)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 3: Run it to verify it fails**

Run: `make test` (the web half is skipped for now: `docker run ... -c 'cd /w/worker && python3.12 -m unittest -v'`)
Expected: `ModuleNotFoundError: No module named 'handler'`

- [ ] **Step 4: Write `worker/handler.py`**

```python
"""S3 ObjectCreated(in/{id}/{name}) -> ffmpeg vidstab two-pass -> out/{id}/{stabilized,preview}.mp4 | error.txt"""
import os, shutil, subprocess, time, urllib.parse

FFMPEG = os.environ.get("FFMPEG", os.path.join(os.path.dirname(os.path.abspath(__file__)), "ffmpeg"))
# ponytail: fixed strength; pass smoothing via x-amz-meta-smoothing on the upload when a knob is wanted
SHAKINESS, SMOOTHING = 8, 30
MARGIN_S = 60  # keep this much of the Lambda budget for uploading results


def _run(cmd, timeout):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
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
          "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p",
          "-c:a", "aac", "-movflags", "+faststart", out], left())
    _run([FFMPEG, "-y", "-t", "15", "-i", src, "-t", "15", "-i", out,
          "-filter_complex", "[0:v]scale=-2:480,setsar=1[a];[1:v]scale=-2:480,setsar=1[b];[a][b]hstack",
          "-an", "-c:v", "libx264", "-preset", "fast", "-crf", "24", "-pix_fmt", "yuv420p",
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
```

- [ ] **Step 5: Run the test to verify it passes**

Run: `make test` (worker half)
Expected: `test_pipeline_produces_h264_output_and_side_by_side_preview ... ok`

- [ ] **Step 6: Commit**

```bash
git add Makefile worker/
git commit -m "feat: worker lambda running ffmpeg vidstab two-pass with side-by-side preview"
```

---

### Task 2: Web Lambda — router, presigned upload, status derivation

**Files:**
- Create: `web/handler.py`, `web/test_web.py`

**Interfaces:**
- Consumes: S3 layout `in/{id}/{name}`, `out/{id}/{started|stabilized.mp4|preview.mp4|error.txt}` from Task 1.
- Produces: `web.handler.derive(out: dict[str, datetime], now: datetime) -> tuple[str, str | None]`; `web.handler.handler(event, context)` for Function URL payload v2; JSON shapes: `POST /jobs {"filename"}` → `{"id","url","fields"}`; `GET /jobs` → `[{"id","name","status","preview_url"?,"download_url"?,"error"?}]`; `DELETE /jobs/{id}` → 204.
- Reads `web/index.html` at import time (created in Task 3; for this task's test a placeholder file is created in Step 1 and overwritten in Task 3).

- [ ] **Step 1: Write the failing test** `web/test_web.py`, plus a placeholder page so the module imports

```bash
echo '<!doctype html><title>derattler</title>placeholder' > web/index.html
```

```python
import datetime as dt, os, unittest

os.environ.update(BUCKET="test-bucket", APP_TOKEN="secret", AWS_DEFAULT_REGION="eu-west-1")
import handler  # noqa: E402  (needs env above)

NOW = dt.datetime(2026, 9, 8, 12, 0, tzinfo=dt.timezone.utc)
ago = lambda minutes: NOW - dt.timedelta(minutes=minutes)


class DeriveTest(unittest.TestCase):
    def test_every_state(self):
        self.assertEqual(handler.derive({}, NOW), ("queued", None))
        self.assertEqual(handler.derive({"started": ago(1)}, NOW), ("processing", None))
        self.assertEqual(handler.derive({"started": ago(3), "stabilized.mp4": ago(0), "preview.mp4": ago(0)}, NOW), ("done", None))
        self.assertEqual(handler.derive({"started": ago(3), "error.txt": ago(0)}, NOW), ("failed", None))
        status, err = handler.derive({"started": ago(20)}, NOW)
        self.assertEqual(status, "failed")
        self.assertIn("timed out", err)


def event(method, path, auth=None):
    return {"rawPath": path, "requestContext": {"http": {"method": method}},
            "headers": {"authorization": auth} if auth else {}}


class RouterTest(unittest.TestCase):
    def test_wrong_token_is_401(self):
        self.assertEqual(handler.handler(event("GET", "/jobs", "Bearer nope"), None)["statusCode"], 401)

    def test_missing_token_is_401(self):
        self.assertEqual(handler.handler(event("GET", "/jobs"), None)["statusCode"], 401)

    def test_root_serves_html_without_token(self):
        r = handler.handler(event("GET", "/"), None)
        self.assertEqual(r["statusCode"], 200)
        self.assertIn("text/html", r["headers"]["content-type"])
        self.assertIn("derattler", r["body"])

    def test_unknown_route_is_404(self):
        self.assertEqual(handler.handler(event("GET", "/nope", "Bearer secret"), None)["statusCode"], 404)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify it fails**

Run: `make test`
Expected: `ModuleNotFoundError: No module named 'handler'` in the web half.

- [ ] **Step 3: Write `web/handler.py`**

```python
"""Function URL handler: serves index.html and a 3-route JSON API. Job state lives in S3 object names, nothing else."""
import base64, datetime as dt, hmac, json, os, re, secrets, time
import boto3

BUCKET, TOKEN = os.environ["BUCKET"], os.environ["APP_TOKEN"]
MAX_BYTES = 2 * 1024 ** 3
URL_TTL = 3600
STALE_S = 16 * 60  # worker hard limit is 15 min; "processing" longer than this means the worker died
JOB_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{4}")
UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
s3 = boto3.client("s3")
HTML = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html"), encoding="utf-8").read()


def derive(out, now):
    """out = {filename: LastModified} under out/{id}/. Returns (status, error_text_or_None). Pure."""
    if "error.txt" in out:
        return "failed", None  # caller fetches the text
    if "stabilized.mp4" in out:
        return "done", None
    if "started" in out:
        if (now - out["started"]).total_seconds() > STALE_S:
            return "failed", "timed out: worker died before reporting (clip too long for the 15-minute limit?)"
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
            j = jobs.setdefault(p[1], {"id": p[1], "name": "?", "out": {}})
            if p[0] == "in":
                j["name"] = p[2]
            else:
                j["out"][p[2]] = o["LastModified"]
    result = []
    for j in sorted(jobs.values(), key=lambda j: j["id"], reverse=True):
        status, err = derive(j["out"], now)
        r = {"id": j["id"], "name": j["name"], "status": status}
        if status == "failed":
            r["error"] = err or s3.get_object(Bucket=BUCKET, Key=f"out/{j['id']}/error.txt")["Body"].read().decode()[:4000]
        if status == "done":
            r["preview_url"] = _presign(f"out/{j['id']}/preview.mp4")
            r["download_url"] = _presign(f"out/{j['id']}/stabilized.mp4",
                                         ResponseContentDisposition=f'attachment; filename="stabilized-{os.path.splitext(j["name"])[0]}.mp4"')
        result.append(r)
    return result


def create_job(filename):
    name = UNSAFE.sub("_", os.path.basename(filename))[-100:] or "video"
    job_id = f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{secrets.token_hex(2)}"
    post = s3.generate_presigned_post(BUCKET, f"in/{job_id}/{name}",
                                      Conditions=[["content-length-range", 0, MAX_BYTES]], ExpiresIn=URL_TTL)
    return {"id": job_id, **post}


def delete_job(job_id):
    for prefix in (f"in/{job_id}/", f"out/{job_id}/"):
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
        return _resp(200, create_job(str(body.get("filename", "video"))))
    m = re.fullmatch(r"/jobs/(\d{8}-\d{6}-[0-9a-f]{4})", path)
    if method == "DELETE" and m:
        delete_job(m.group(1))
        return _resp(204)
    return _resp(404, {"error": "not found"})
```

- [ ] **Step 4: Run to verify it passes**

Run: `make test`
Expected: all 5 web tests `ok`, worker test still `ok`.

- [ ] **Step 5: Commit**

```bash
git add web/handler.py web/test_web.py web/index.html
git commit -m "feat: web lambda with token auth, presigned upload, S3-derived job status"
```

---

### Task 3: Web UI

**Files:**
- Modify: `web/index.html` (replace placeholder)

**Interfaces:**
- Consumes the JSON API from Task 2 exactly. Token kept in `localStorage.token`; the S3 form POST must append `file` last.

- [ ] **Step 1: Write `web/index.html`**

```html
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>derattler</title>
<style>
  body{font:15px/1.45 system-ui,sans-serif;max-width:900px;margin:2rem auto;padding:0 1rem;color:#222;background:#f6f6f4}
  h1{font-weight:600;margin:0 0 1rem}h1 small{color:#888;font-weight:400;font-size:.6em;margin-left:.5rem}
  .card{background:#fff;border:1px solid #e2e2df;border-radius:8px;padding:1rem;margin:1rem 0}
  .row{display:flex;gap:.8rem;align-items:center;flex-wrap:wrap}
  progress{width:100%;height:8px}
  .badge{padding:.1em .7em;border-radius:1em;font-size:.85em;background:#eee}
  .done{background:#d9f2dd}.failed{background:#f8d7da}.processing,.queued{background:#fff3cd}
  .id{color:#999;font-size:.85em}
  video{width:100%;max-height:360px;background:#000;border-radius:6px;margin-top:.6rem}
  pre{white-space:pre-wrap;color:#a33;font-size:.85em;margin:.5rem 0 0}
  button,a.btn{font:inherit;padding:.35em .9em;border:1px solid #ccc;border-radius:6px;background:#fff;color:#222;text-decoration:none;cursor:pointer}
  button:hover,a.btn:hover{background:#f0f0f0}#up{background:#222;color:#fff;border-color:#222}
  .right{margin-left:auto}a.muted{color:#999;font-size:.85em}
  small{color:#888}
</style>
</head>
<body>
<h1>derattler <small>video de-shaker</small></h1>
<div class="card row">
  <input type="file" id="file" accept="video/*">
  <button id="up">Stabilize</button>
  <span id="msg"></span>
  <a href="#" id="forget" class="right muted">forget token</a>
  <progress id="prog" value="0" max="100" hidden></progress>
</div>
<div id="jobs"></div>
<script>
const $ = s => document.querySelector(s);
const esc = s => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let token = localStorage.getItem('token') || '';
const tok = () => token || (token = prompt('Access token') || '', localStorage.setItem('token', token), token);

async function api(method, path, body) {
  const r = await fetch(path, {method, headers: {authorization: 'Bearer ' + tok(), 'content-type': 'application/json'},
                               body: body && JSON.stringify(body)});
  if (r.status === 401) { localStorage.removeItem('token'); token = ''; throw new Error('wrong token, reload to retry'); }
  if (!r.ok) throw new Error(await r.text());
  return r.status === 204 ? null : r.json();
}

$('#forget').onclick = e => { e.preventDefault(); localStorage.removeItem('token'); location.reload(); };

$('#up').onclick = async () => {
  const f = $('#file').files[0];
  if (!f) return;
  $('#msg').textContent = '';
  try {
    const job = await api('POST', '/jobs', {filename: f.name});
    const fd = new FormData();
    for (const [k, v] of Object.entries(job.fields)) fd.append(k, v);
    fd.append('file', f);                       // S3 requires the file field last
    await new Promise((ok, ko) => {
      const x = new XMLHttpRequest();
      x.open('POST', job.url);
      x.upload.onprogress = e => { $('#prog').hidden = false; $('#prog').value = 100 * e.loaded / e.total; };
      x.onload = () => x.status < 300 ? ok() : ko(new Error('S3 rejected upload: ' + x.status + ' ' + x.responseText.replace(/<[^>]+>/g, ' ').trim().slice(0, 200)));
      x.onerror = () => ko(new Error('upload failed (network / CORS)'));
      x.send(fd);
    });
    $('#file').value = '';
    $('#msg').textContent = 'uploaded, queued';
    refresh();
  } catch (e) { $('#msg').textContent = e.message; }
  finally { $('#prog').hidden = true; }
};

async function refresh() {
  let jobs;
  try { jobs = await api('GET', '/jobs'); }
  catch (e) { $('#jobs').innerHTML = `<div class="card">${esc(e.message)}</div>`; return; }
  $('#jobs').innerHTML = jobs.map(j => `
    <div class="card">
      <div class="row"><b>${esc(j.name)}</b><span class="badge ${j.status}">${j.status}</span><span class="id">${j.id}</span>
        ${j.download_url ? `<a class="btn" href="${esc(j.download_url)}">Download</a>` : ''}
        <button class="right" data-del="${j.id}">Delete</button></div>
      ${j.preview_url ? `<video src="${esc(j.preview_url)}" controls muted loop autoplay playsinline></video><small>left: original · right: stabilized · first 15 s</small>` : ''}
      ${j.error ? `<pre>${esc(j.error)}</pre>` : ''}
    </div>`).join('') || '<div class="card"><small>No jobs yet. Pick a shaky video above.</small></div>';
  document.querySelectorAll('[data-del]').forEach(b => b.onclick = async () => {
    if (confirm('Delete ' + b.dataset.del + '?')) { await api('DELETE', '/jobs/' + b.dataset.del); refresh(); }
  });
  if (jobs.some(j => j.status === 'queued' || j.status === 'processing')) setTimeout(refresh, 5000);
}
refresh();
</script>
</body>
</html>
```

- [ ] **Step 2: Verify the page is served and the tests still pass**

Run: `make test`
Expected: all tests `ok` (the `test_root_serves_html_without_token` now serves the real page).
Also: `python3 -c "import html.parser,sys; html.parser.HTMLParser().feed(open('web/index.html').read()); print('parsed')"` → `parsed`.

- [ ] **Step 3: Commit**

```bash
git add web/index.html
git commit -m "feat: single-page UI with upload progress, polling, preview and download"
```

---

### Task 4: Terraform + README

**Files:**
- Create: `infra/main.tf`, `README.md`

**Interfaces:**
- Consumes `build/web.zip`, `build/worker.zip` from the Makefile. Env vars `BUCKET`, `APP_TOKEN` for the web Lambda (Task 2 reads them).
- Produces: output `url` (the Function URL).

- [ ] **Step 1: Write `infra/main.tf`**

```hcl
terraform {
  required_version = ">= 1.16"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.0" }
  }
  # ponytail: local state, one laptop; S3 backend when a second machine or CI deploys
}

variable "profile"      { default = "fok666" }
variable "region"       { default = "eu-west-1" }
variable "app_token"    { sensitive = true }   # any long random string; the UI prompts for it
variable "budget_email" { default = "" }       # empty disables the $10/month account-wide budget alarm

provider "aws" {
  profile = var.profile
  region  = var.region
}

data "aws_caller_identity" "me" {}

locals {
  name   = "derattler"
  bucket = "derattler-${data.aws_caller_identity.me.account_id}"
}

# ---------- storage ----------
resource "aws_s3_bucket" "b" {
  bucket        = local.bucket
  force_destroy = true
}

resource "aws_s3_bucket_lifecycle_configuration" "b" {
  bucket = aws_s3_bucket.b.id
  rule {
    id     = "expire-everything"
    status = "Enabled"
    filter {}
    expiration { days = 7 }
    abort_incomplete_multipart_upload { days_after_initiation = 1 }
  }
}

resource "aws_s3_bucket_cors_configuration" "b" {
  bucket = aws_s3_bucket.b.id
  cors_rule {
    allowed_methods = ["POST", "GET"]
    allowed_origins = [trimsuffix(aws_lambda_function_url.web.function_url, "/")]
    allowed_headers = ["*"]
    expose_headers  = ["ETag"]
    max_age_seconds = 3600
  }
}

resource "aws_s3_bucket_notification" "b" {
  bucket = aws_s3_bucket.b.id
  lambda_function {
    lambda_function_arn = aws_lambda_function.worker.arn
    events              = ["s3:ObjectCreated:*"]
    filter_prefix       = "in/"
  }
  depends_on = [aws_lambda_permission.s3]
}

# ---------- iam ----------
data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "web" {
  name               = "${local.name}-web"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}

resource "aws_iam_role" "worker" {
  name               = "${local.name}-worker"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}

resource "aws_iam_role_policy_attachment" "web_logs" {
  role       = aws_iam_role.web.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy_attachment" "worker_logs" {
  role       = aws_iam_role.worker.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "web" {
  role = aws_iam_role.web.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["s3:ListBucket"], Resource = aws_s3_bucket.b.arn },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"], Resource = "${aws_s3_bucket.b.arn}/*" },
    ]
  })
}

resource "aws_iam_role_policy" "worker" {
  role = aws_iam_role.worker.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = "${aws_s3_bucket.b.arn}/in/*" },
      { Effect = "Allow", Action = ["s3:PutObject"], Resource = "${aws_s3_bucket.b.arn}/out/*" },
    ]
  })
}

# ---------- lambdas ----------
resource "aws_cloudwatch_log_group" "web" {
  name              = "/aws/lambda/${local.name}-web"
  retention_in_days = 14
}

resource "aws_cloudwatch_log_group" "worker" {
  name              = "/aws/lambda/${local.name}-worker"
  retention_in_days = 14
}

resource "aws_lambda_function" "web" {
  function_name    = "${local.name}-web"
  role             = aws_iam_role.web.arn
  filename         = "${path.module}/../build/web.zip"
  source_code_hash = filebase64sha256("${path.module}/../build/web.zip")
  handler          = "handler.handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  memory_size      = 256
  timeout          = 15
  environment {
    variables = { BUCKET = aws_s3_bucket.b.id, APP_TOKEN = var.app_token }
  }
  depends_on = [aws_cloudwatch_log_group.web, aws_iam_role_policy_attachment.web_logs]
}

resource "aws_lambda_function_url" "web" {
  function_name      = aws_lambda_function.web.function_name
  authorization_type = "NONE" # the function checks its own bearer token
}

resource "aws_lambda_permission" "url" {
  statement_id           = "public-url"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.web.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_function" "worker" {
  function_name    = "${local.name}-worker"
  role             = aws_iam_role.worker.arn
  filename         = "${path.module}/../build/worker.zip"
  source_code_hash = filebase64sha256("${path.module}/../build/worker.zip")
  handler          = "handler.handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  memory_size      = 10240 # 6 vCPU; ffmpeg scales with it
  timeout          = 900   # ponytail: 15 min ceiling per clip, Fargate Spot when it bites
  reserved_concurrent_executions = 2
  ephemeral_storage { size = 10240 }
  depends_on = [aws_cloudwatch_log_group.worker, aws_iam_role_policy_attachment.worker_logs]
}

resource "aws_lambda_function_event_invoke_config" "worker" {
  function_name          = aws_lambda_function.worker.function_name
  maximum_retry_attempts = 0 # failures are deterministic; the worker reports them itself
}

resource "aws_lambda_permission" "s3" {
  statement_id  = "s3-in-prefix"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.worker.function_name
  principal     = "s3.amazonaws.com"
  source_arn    = aws_s3_bucket.b.arn
}

# ---------- cost guard ----------
resource "aws_budgets_budget" "b" {
  count        = var.budget_email == "" ? 0 : 1
  name         = local.name
  budget_type  = "COST"
  limit_amount = "10"
  limit_unit   = "USD"
  time_unit    = "MONTHLY"
  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.budget_email]
  }
}

output "url" {
  value = aws_lambda_function_url.web.function_url
}
```

- [ ] **Step 2: Validate**

Run: `make build && cd infra && terraform init -input=false && terraform validate && terraform fmt -check`
Expected: `Success! The configuration is valid.` and `fmt -check` prints nothing (run `terraform fmt` if it does).

- [ ] **Step 3: Write `README.md`**

```markdown
# derattler

Personal video de-shaker on AWS. Upload a clip, get a stabilized MP4 and a
side-by-side preview back. ffmpeg `vidstab` in a Lambda, one page of HTML,
one Terraform file. Idle cost ≈ $0; about $0.05 per 2-minute 1080p clip.

## Deploy

    printf 'app_token = "%s"\nbudget_email = "you@example.com"\n' "$(openssl rand -hex 24)" > infra/terraform.tfvars
    make deploy          # downloads static ffmpeg, zips, terraform apply (profile fok666, eu-west-1)

Open the printed `url`, paste the `app_token` when prompted, pick a video.

## Develop

    make test            # unit tests inside the Lambda python:3.12 arm64 image (needs Docker)
    make deploy          # after any change

## Limits (deliberate, see `# ponytail:` comments)

- 15 min per clip (Lambda). ≈ 2–3 min of 1080p or ~40 s of 4K. Longer → `error.txt`. Upgrade: same worker in Fargate Spot.
- 2 GB per upload. Files vanish after 7 days.
- Fixed strength (`smoothing=30`). Upgrade: pass `x-amz-meta-smoothing` on upload.
- Terraform state is local to this machine.

## Tear down

    cd infra && terraform destroy
```

- [ ] **Step 4: Commit**

```bash
git add infra/main.tf README.md
git commit -m "feat: terraform for bucket, lambdas, function url, budget; README"
```

---

### Task 5: Deploy and smoke test

**Files:** none new (fix-ups committed if needed).

- [ ] **Step 1: Create tfvars and deploy**

```bash
printf 'app_token = "%s"\n' "$(openssl rand -hex 24)" > infra/terraform.tfvars
make deploy      # answer yes; budget_email left empty until the user supplies one
```
Expected: `Apply complete!` and an `url` output. If `reserved_concurrent_executions` or `memory_size = 10240` is rejected by account limits, note it, lower it (memory 3008), redeploy, and report.

- [ ] **Step 2: API smoke test**

```bash
URL=$(cd infra && terraform output -raw url); TOKEN=$(sed -n 's/app_token = "\(.*\)"/\1/p' infra/terraform.tfvars)
curl -s -o /dev/null -w '%{http_code}\n' "$URL"                                   # 200
curl -s -o /dev/null -w '%{http_code}\n' "$URL/jobs"                              # 401
curl -s -H "authorization: Bearer $TOKEN" "$URL/jobs"                             # []
```

- [ ] **Step 3: End-to-end with a synthetic shaky clip**

```bash
docker run --rm --platform linux/arm64 -v "$PWD/build":/b --entrypoint /b/ffmpeg public.ecr.aws/lambda/python:3.12 -y \
  -f lavfi -i testsrc=size=640x480:rate=30:duration=8 -vf "crop=560:420:40+30*sin(n/2):30+20*cos(n/3)" -pix_fmt yuv420p /b/shaky.mp4
J=$(curl -s -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' -d '{"filename":"shaky.mp4"}' "$URL/jobs")
python3 - "$J" <<'EOF'
import json, subprocess, sys
j = json.loads(sys.argv[1]); args = ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}\n"]
for k, v in j["fields"].items(): args += ["-F", f"{k}={v}"]
subprocess.run(args + ["-F", "file=@build/shaky.mp4", j["url"]], check=True)   # 204
EOF
sleep 60; curl -s -H "authorization: Bearer $TOKEN" "$URL/jobs" | python3 -m json.tool   # status: done, preview_url, download_url
```
Then download `download_url` and confirm `ffmpeg -i` shows `h264` `560x420`.

- [ ] **Step 4: Commit any fix-ups**

---

### Task 6: GitHub

- [ ] **Step 1: Create the private repo and push**

```bash
gh repo create fok666/derattler --private --source=. --remote=origin --push --description "Personal serverless video stabilizer (ffmpeg vidstab on Lambda)"
```
Expected: repo URL printed; `git status` clean; `.gitignore` keeps `infra/*.tfvars`, `infra/*.tfstate*`, `build/` out.

---

## Self-review

- **Spec coverage:** upload/presigned POST + cap (T2/T3), queue via S3→Lambda async retries 0 + concurrency 2 (T4), worker two-pass + preview + error.txt + own timeout (T1), S3-derived state incl. stale detection (T2), Function URL + HTML + 3 routes + DELETE (T2/T3/T4), token auth (T2), lifecycle 7 d (T4), CORS (T4), budget (T4), log retention (T4), Makefile + static ffmpeg (T1), README (T4), tests (T1/T2), GitHub (T6). Cost estimate: README. Nothing uncovered.
- **Placeholders:** none; the only "placeholder" is the literal stub `index.html` in T2 that T3 overwrites.
- **Type consistency:** `stabilize(src, out, preview, deadline)` matches T1 test; `derive(out, now) -> (status, err)` matches T2 test; JSON keys `id/name/status/preview_url/download_url/error` used identically in T2 and T3; env `BUCKET`/`APP_TOKEN` in T2 and T4; zip paths `build/web.zip`/`build/worker.zip` in T1 Makefile and T4.
