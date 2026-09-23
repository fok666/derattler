# Preview Mode & Profile Re-Application Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement a 5-second multi-profile preview mode and profile re-application for existing files across the API, worker, and frontend.

**Architecture:** 
1. **API Lambda (`web/handler.py`)**: Adds `mode` and `profiles` to presigned POST uploads. Adds `source_job_id` handling via S3 server-side copy for re-running on existing files. Updates status derivation to report `preview_ready` with presigned URLs for each profile's preview video.
2. **EC2 Worker (`worker/handler.py`, `worker/sqs_worker.py`)**: Detects `mode == "preview"`, measures duration, extracts a 5-second slice from a random offset, stabilizes it across selected presets using ffmpeg `vidstab`, and uploads `sample_orig.mp4`, `sample_{profile}.mp4`, `preview_manifest.json`, and `previews_done`.
3. **Frontend (`site/index.html`)**: Adds Preview Mode toggle and multi-select preset checkboxes. Renders a synchronized multi-pane video comparison grid for preview jobs. Provides 1-click "Start Full Pass" and "Customize Settings" buttons, plus a "Re-run / Adjust" workflow for any existing job without re-uploading.

**Tech Stack:** Python 3.12/3.14, boto3, ffmpeg with libvidstab, Vanilla ES6 JavaScript, HTML5 Video.

**Spec:** [`docs/superpowers/specs/2026-09-23-preview-mode-design.md`](file:///Users/kornfer/projects/poc/derattler/docs/superpowers/specs/2026-09-23-preview-mode-design.md)

## Global Constraints
- Python 3.12+ compatible; no external dependencies beyond `boto3`.
- Tests must pass using Python standard `unittest` and mocks.
- S3 keys must adhere strictly to `in/{job_id}/{filename}` and `out/{job_id}/...`.
- S3 `copy_object` must be used for re-applying profiles to avoid transferring video bytes through Lambda.
- All frontend changes must be vanilla HTML/CSS/JS with zero build steps and full XSS escaping via `esc()`.

---

### Task 1: API Lambda - Preview Job Creation & Presigned POST Metadata

**Files:**
- Modify: `web/handler.py:236-263`
- Test: `web/test_web.py`

**Interfaces:**
- Consumes: `validate_vidstab` from `web/handler.py`, presets from `load_presets()`.
- Produces: `create_job(filename, backend=None, downscale=False, vidstab=None, duration=None, width=None, height=None, mode=None, profiles=None)` returning S3 presigned post dict with `x-amz-meta-mode` and `x-amz-meta-profiles`.

- [ ] **Step 1: Write the failing tests in `web/test_web.py`**

Add tests to `web/test_web.py`:
```python
    def test_create_preview_job_includes_preview_metadata_fields(self):
        res = handler.create_job("clip.mp4", mode="preview", profiles=["handheld", "mild"])
        fields = res["fields"]
        self.assertEqual(fields.get("x-amz-meta-mode"), "preview")
        self.assertEqual(fields.get("x-amz-meta-profiles"), "handheld,mild")

    def test_create_preview_job_validates_profiles(self):
        with self.assertRaises(ValueError) as ctx:
            handler.create_job("clip.mp4", mode="preview", profiles=["invalid_preset_xyz"])
        self.assertIn("unknown profile", str(ctx.exception).lower())
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest web/test_web.py`
Expected: FAIL (`TypeError: create_job() got an unexpected keyword argument 'mode'`)

- [ ] **Step 3: Update `create_job` and `handler` in `web/handler.py`**

Support `mode` ("full" or "preview") and `profiles` (list of strings). Validate profile names against `load_presets()`. When `mode == "preview"`, default `profiles` to `["handheld", "mild", "action"]` if empty, and add `x-amz-meta-mode` and `x-amz-meta-profiles` to S3 fields and conditions:
```python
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
```
Update `create_job(...)`:
```python
def create_job(filename, backend=None, downscale=False, vidstab=None, duration=None, width=None, height=None,
               mode=None, profiles=None):
    ...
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
```
And update `handler` `POST /jobs` body parsing:
```python
mode = body.get("mode", "full")
profiles = body.get("profiles")
return _resp(200, create_job(str(body.get("filename", "video")), body.get("backend"),
                             bool(body.get("downscale")), body.get("vidstab"),
                             duration=body.get("duration"), width=body.get("width"),
                             height=body.get("height"), mode=mode, profiles=profiles))
```

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m unittest web/test_web.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
GIT_CONFIG_GLOBAL=/dev/null git add web/handler.py web/test_web.py
GIT_CONFIG_GLOBAL=/dev/null git commit -m "feat(api): support preview mode and profile selection in create_job"
```

---

### Task 2: API Lambda - Re-Apply to Existing File & Status Derivation for Previews

**Files:**
- Modify: `web/handler.py:87-160`, `web/handler.py:270-302`
- Test: `web/test_web.py`

**Interfaces:**
- Consumes: `s3.copy_object`, `s3.list_objects_v2`, `JOB_ID`.
- Produces:
  - `reapply_job(source_job_id, backend=None, downscale=False, vidstab=None, mode=None, profiles=None)`
  - `derive(out, now)` extended with `"preview_ready"`.
  - `list_jobs()` returning preview presigned URLs (`orig_url`, `previews`).

- [ ] **Step 1: Write the failing tests in `web/test_web.py`**

Add tests in `web/test_web.py`:
```python
    def test_derive_returns_preview_ready_when_previews_done_exists(self):
        out = {"started": NOW, "previews_done": NOW}
        status, err = handler.derive(out, NOW)
        self.assertEqual(status, "preview_ready")

    def test_reapply_job_copies_s3_object_with_new_metadata(self):
        handler.s3.list_objects_v2.return_value = {
            "Contents": [{"Key": "in/20260920-120000-abcd/myvideo.mp4"}]
        }
        handler.s3.head_object.return_value = {"Metadata": {}}
        res = handler.reapply_job("20260920-120000-abcd", vidstab={"shakiness": 5})
        self.assertEqual(res["status"], "queued")
        self.assertEqual(res["name"], "myvideo.mp4")
        self.assertEqual(res["source_job_id"], "20260920-120000-abcd")
        handler.s3.copy_object.assert_called()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest web/test_web.py`
Expected: FAIL (`AttributeError: module 'handler' has no attribute 'reapply_job'`)

- [ ] **Step 3: Implement `reapply_job` and update `derive` & `list_jobs` in `web/handler.py`**

Implement `reapply_job`:
```python
def reapply_job(source_job_id, backend=None, downscale=False, vidstab=None, mode=None, profiles=None):
    if not JOB_ID.fullmatch(source_job_id):
        raise ValueError(f"invalid source job ID: {source_job_id}")
    # Find existing input object
    resp = s3.list_objects_v2(Bucket=BUCKET, Prefix=f"in/{source_job_id}/")
    contents = resp.get("Contents", [])
    if not contents:
        raise ValueError(f"source job {source_job_id} input file not found or expired")
    src_key = contents[0]["Key"]
    filename = os.path.basename(src_key)
    
    new_job_id = f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{secrets.token_hex(2)}"
    dst_key = f"in/{new_job_id}/{filename}"
    
    meta = {"source-job": source_job_id}
    if downscale:
        meta["downscale"] = "1080p"
    if mode == "preview":
        meta["mode"] = "preview"
        meta["profiles"] = ",".join(validate_profiles(profiles))
    else:
        validated_vs = validate_vidstab(vidstab)
        meta["vidstab"] = json.dumps(validated_vs, separators=(',', ':'))
        
    s3.copy_object(
        Bucket=BUCKET,
        CopySource={"Bucket": BUCKET, "Key": src_key},
        Key=dst_key,
        Metadata=meta,
        MetadataDirective="REPLACE"
    )
    return {"id": new_job_id, "status": "queued", "name": filename, "source_job_id": source_job_id, "backend": "ec2"}
```
Update `derive(out, now)`:
```python
def derive(out, now):
    if "error.txt" in out:
        return "failed", None
    if "stabilized.mp4" in out:
        return "done", None
    if "previews_done" in out:
        return "preview_ready", None
    last_ping = out.get("heartbeat") or out.get("started")
    if last_ping:
        if (now - last_ping).total_seconds() > STALE_S:
            return "failed", "worker stopped reporting"
        return "processing", None
    return "queued", None
```
Update `list_jobs()`:
When `status == "preview_ready"`, read `out/{id}/preview_manifest.json` if available (or list `sample_*.mp4`), extract presigned URLs for `orig_url` and each `sample_{profile}.mp4`.
Wire `POST /jobs` to check if `body.get("source_job_id")` is present and invoke `reapply_job(...)`.

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m unittest web/test_web.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
GIT_CONFIG_GLOBAL=/dev/null git add web/handler.py web/test_web.py
GIT_CONFIG_GLOBAL=/dev/null git commit -m "feat(api): implement reapply_job and preview_ready status derivation"
```

---

### Task 3: Worker - Duration Probing, 5-Second Sample Extraction & Multi-Profile Preview Generation

**Files:**
- Modify: `worker/handler.py:210-261`
- Test: `worker/test_worker.py`

**Interfaces:**
- Consumes: `FFMPEG`, `build_vidstab_filters`, `load_presets()`, `_run()`.
- Produces:
  - `probe_duration(src) -> float`
  - `extract_sample(src, dst, start_s, duration_s=5.0)`
  - `generate_previews(src, workdir, outp, bucket, profiles, downscale=False, deadline=None, s3=None)`

- [ ] **Step 1: Write the failing tests in `worker/test_worker.py`**

Add tests in `worker/test_worker.py`:
```python
    def test_extract_sample_produces_5s_clip(self):
        d = tempfile.mkdtemp()
        src, sample = f"{d}/shaky.mp4", f"{d}/sample.mp4"
        subprocess.run([FFMPEG, "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=8",
                        "-pix_fmt", "yuv420p", src], check=True, capture_output=True)
        handler.extract_sample(src, sample, start_s=1.0, duration_s=5.0)
        dur = handler.probe_duration(sample)
        self.assertAlmostEqual(dur, 5.0, delta=0.5)

    def test_generate_previews_creates_manifest_and_profiles(self):
        d = tempfile.mkdtemp()
        src = f"{d}/shaky.mp4"
        subprocess.run([FFMPEG, "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=6",
                        "-vf", "crop=300:220:10+5*sin(n/2):10+5*cos(n/3)", "-pix_fmt", "yuv420p", src],
                       check=True, capture_output=True)
        mock_s3 = MagicMock()
        handler.generate_previews(src, d, "out/job-test/", "test-bucket",
                                  profiles=["handheld", "mild"], deadline=time.monotonic() + 120, s3=mock_s3)
        self.assertTrue(os.path.exists(f"{d}/sample_orig.mp4"))
        self.assertTrue(os.path.exists(f"{d}/sample_handheld.mp4"))
        self.assertTrue(os.path.exists(f"{d}/sample_mild.mp4"))
        self.assertTrue(os.path.exists(f"{d}/preview_manifest.json"))
        # Verify S3 upload calls for manifest and previews_done marker
        uploaded_keys = [call.args[2] for call in mock_s3.upload_file.call_args_list]
        self.assertIn("out/job-test/preview_manifest.json", uploaded_keys)
        mock_s3.put_object.assert_any_call(Bucket="test-bucket", Key="out/job-test/previews_done", Body=b"")
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest worker/test_worker.py`
Expected: FAIL (`AttributeError: module 'handler' has no attribute 'probe_duration'`)

- [ ] **Step 3: Implement `probe_duration`, `extract_sample`, and `generate_previews` in `worker/handler.py`**

Implement helper functions:
```python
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

def generate_previews(src, workdir, outp, bucket, profiles, downscale=False, deadline=None, s3=None):
    if deadline is None:
        deadline = time.monotonic() + 3600
    left = lambda: max(1.0, deadline - time.monotonic())
    
    total_dur = probe_duration(src)
    if total_dur > 5.5:
        start_s = round(random.uniform(0.0, total_dur - 5.0), 2)
    else:
        start_s = 0.0

    orig_sample = os.path.join(workdir, "sample_orig.mp4")
    extract_sample(src, orig_sample, start_s, 5.0)

    all_presets = load_presets()
    manifest_profiles = []
    
    for prof_id in profiles:
        prof_data = all_presets.get(prof_id)
        if not prof_data:
            continue
        params = prof_data.get("params", prof_data)
        label = prof_data.get("label", prof_id)
        
        trf = os.path.join(workdir, f"sample_{prof_id}.trf")
        out_prof = os.path.join(workdir, f"sample_{prof_id}.mp4")
        
        det_filter, trf_filter = build_vidstab_filters(trf, params, downscale=downscale)
        _run(f"preview {prof_id} pass 1 detect", [FFMPEG, "-y", "-i", orig_sample, "-vf", det_filter, "-f", "null", "-"], left())
        _run(f"preview {prof_id} pass 2 transform", [FFMPEG, "-y", "-i", orig_sample, "-vf", trf_filter,
              "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
              "-c:a", "aac", "-movflags", "+faststart", out_prof], left())
        
        manifest_profiles.append({"id": prof_id, "label": label, "params": params})

    manifest = {
        "sample_start_s": start_s,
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
```

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m unittest worker/test_worker.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
GIT_CONFIG_GLOBAL=/dev/null git add worker/handler.py worker/test_worker.py
GIT_CONFIG_GLOBAL=/dev/null git commit -m "feat(worker): implement probe_duration, extract_sample and generate_previews"
```

---

### Task 4: Worker - SQS Worker Daemon Integration

**Files:**
- Modify: `worker/sqs_worker.py:100-128`
- Test: `worker/test_sqs_worker.py`

**Interfaces:**
- Consumes: `meta["mode"]`, `meta["profiles"]`, `handler.generate_previews`.
- Produces: branches execution in `process_job` to call `generate_previews` when `mode == "preview"`.

- [ ] **Step 1: Write the failing tests in `worker/test_sqs_worker.py`**

Add test in `worker/test_sqs_worker.py`:
```python
    @patch("sqs_worker.handler.generate_previews")
    @patch("sqs_worker.handler.stabilize")
    def test_process_job_calls_generate_previews_when_mode_is_preview(self, mock_stab, mock_prev):
        mock_s3 = MagicMock()
        mock_s3.head_object.return_value = {"Metadata": {"mode": "preview", "profiles": "handheld,action"}}
        with patch("sqs_worker.boto3.client", return_value=mock_s3):
            msg = {"Body": json.dumps({"job_id": "test-job", "key": "in/test-job/video.mp4"}), "ReceiptHandle": "rh"}
            sqs_worker.process_job(msg, 0, "q-url", "bucket", "eu-west-1")
            mock_prev.assert_called_once()
            mock_stab.assert_not_called()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest worker/test_sqs_worker.py`
Expected: FAIL (assertion error: `mock_prev.assert_called_once()` not called)

- [ ] **Step 3: Update `sqs_worker.process_job`**

In `sqs_worker.process_job`:
```python
        meta = s3.head_object(Bucket=bucket, Key=key).get("Metadata", {})
        downscale = meta.get("downscale") == "1080p"
        mode = meta.get("mode", "full")
        deadline = time.monotonic() + JOB_DEADLINE_S

        if mode == "preview":
            profiles_raw = meta.get("profiles", "handheld,mild,action")
            profiles = [p.strip() for p in profiles_raw.split(",") if p.strip()]
            handler._log(f"job {job_id}: generating previews for profiles: {profiles}")
            handler.generate_previews(src, workdir, outp, bucket, profiles, downscale=downscale, deadline=deadline, s3=s3)
        else:
            vidstab = None
            if "vidstab" in meta:
                try:
                    vidstab = json.loads(meta["vidstab"])
                except Exception as e:
                    handler._log(f"job {job_id}: bad vidstab metadata: {e}")
            handler.stabilize(src, out, preview, deadline, downscale=downscale, vidstab=vidstab)
            handler._log(f"job {job_id}: uploading results")
            for f in (out, preview):
                s3.upload_file(f, bucket, outp + os.path.basename(f), ExtraArgs={"ContentType": "video/mp4"})
```

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m unittest worker/test_sqs_worker.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
GIT_CONFIG_GLOBAL=/dev/null git add worker/sqs_worker.py worker/test_sqs_worker.py
GIT_CONFIG_GLOBAL=/dev/null git commit -m "feat(worker): branch process_job for preview mode in sqs_worker"
```

---

### Task 5: Frontend - Preview Mode Controls & Multi-Select UI

**Files:**
- Modify: `site/index.html`

**Interfaces:**
- Consumes: `#file`, `#up`, `#downscale`.
- Produces:
  - Preview Mode checkbox (`#previewMode`)
  - Profiles multi-select container (`#previewProfilesWrap`) with checkboxes for presets
  - Dynamic button label ("Stabilize" vs "Generate 5s Previews")
  - `POST /jobs` payload containing `mode: 'preview'` and `profiles: [...]` when enabled.

- [ ] **Step 1: Add HTML markup & CSS for Preview Mode toggle and profile checkboxes in `site/index.html`**

Add CSS styles:
```css
  .preview-profiles{display:flex;gap:.8rem;align-items:center;flex-wrap:wrap;margin-top:.6rem;padding:.5rem .8rem;background:#f0f4f9;border-radius:6px;border:1px solid #d2e3fc}
  .preview-profiles label{font-size:.85em;cursor:pointer;display:inline-flex;align-items:center;gap:.3rem}
```
Add markup under the main upload row:
```html
<label id="previewWrap" style="font-size:.9em;cursor:pointer;display:inline-flex;align-items:center;gap:.4rem;">
  <input type="checkbox" id="previewMode"> <b>Preview Mode</b> <small>(test 5s sample first)</small>
</label>
<div id="previewProfilesWrap" class="preview-profiles" hidden>
  <span style="font-weight:600;font-size:.85em;color:#1a73e8;">Compare Profiles:</span>
  <label><input type="checkbox" name="prevProf" value="handheld" checked> Handheld</label>
  <label><input type="checkbox" name="prevProf" value="mild" checked> Mild</label>
  <label><input type="checkbox" name="prevProf" value="action" checked> Heavy Action</label>
  <label><input type="checkbox" name="prevProf" value="tripod"> Virtual Tripod</label>
  <label><input type="checkbox" name="prevProf" value="cinematic"> Cinematic Float</label>
</div>
```

- [ ] **Step 2: Wire events to toggle visibility and update upload button text**

In `<script>`:
```javascript
$('#previewMode').onchange = () => {
  const isPrev = $('#previewMode').checked;
  $('#previewProfilesWrap').hidden = !isPrev;
  $('#up').textContent = isPrev ? 'Generate 5s Previews' : 'Stabilize';
};
```

- [ ] **Step 3: Update `#up.onclick` to pass preview mode parameters to `POST /jobs`**

Read checked profiles:
```javascript
const isPreview = $('#previewMode').checked;
const payload = {
  filename: f.name,
  backend: 'ec2',
  downscale: !$('#dsWrap').hidden && $('#downscale').checked,
  mode: isPreview ? 'preview' : 'full'
};
if (isPreview) {
  const profs = Array.from(document.querySelectorAll('input[name="prevProf"]:checked')).map(el => el.value);
  if (profs.length === 0) throw new Error('Please select at least one profile for preview');
  payload.profiles = profs;
} else {
  payload.vidstab = getVidstabParams();
}
```

- [ ] **Step 4: Manual validation via browser or node script test**

Verify markup renders cleanly, toggle switches button text, and selected profiles are collected.

- [ ] **Step 5: Commit**

```bash
GIT_CONFIG_GLOBAL=/dev/null git add site/index.html
GIT_CONFIG_GLOBAL=/dev/null git commit -m "feat(ui): add preview mode toggle and profile multi-select checkboxes"
```

---

### Task 6: Frontend - Synchronized Preview Video Grid & Profile Selection Actions

**Files:**
- Modify: `site/index.html`

**Interfaces:**
- Consumes: `j.status === "preview_ready"`, `j.orig_url`, `j.previews`, `j.sample_start_s`.
- Produces:
  - Render card with synchronized video grid (`.preview-grid`)
  - "Start Full Pass" button per profile invoking `POST /jobs` with `{ source_job_id, vidstab }`
  - "Customize Settings" button populating sliders and scrolling to settings.

- [ ] **Step 1: Add preview grid styles in `site/index.html`**

```css
.preview-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:1rem;margin-top:1rem}
.preview-pane{background:#fff;border:1px solid #ddd;border-radius:6px;padding:.6rem;display:flex;flex-direction:column}
.preview-pane video{margin-top:0;max-height:200px}
.preview-pane-header{display:flex;justify-content:space-between;align-items:center;margin-bottom:.4rem;font-size:.85em}
.preview-actions{display:flex;gap:.4rem;margin-top:.6rem}
.preview-actions button{flex:1;font-size:.8em;padding:.3em .4em}
```

- [ ] **Step 2: Update `createCard` and `updateCard` to render preview grid**

When `j.status === "preview_ready"`:
1. Render sample start/end badge (e.g. `Sample: 00:14 – 00:19`).
2. Render `.preview-grid`:
   - First pane: Original 5s video (`j.orig_url`).
   - Sibling panes: One pane per item in `j.previews`:
     - Header: profile label.
     - Video: `preview.url`, autoplay, loop, muted, playsinline.
     - Actions:
       - `<button class="btn-full-pass" data-profile="${p.id}">Start Full Pass</button>`
       - `<button class="btn-tweak" data-profile="${p.id}">Customize</button>`
3. Synchronize playback across videos:
```javascript
function syncVideos(grid) {
  const vids = grid.querySelectorAll('video');
  vids.forEach(v => {
    v.onplay = () => vids.forEach(o => { if (o !== v && o.paused) o.play(); });
    v.onpause = () => vids.forEach(o => { if (o !== v && !o.paused) o.pause(); });
    v.ontimeupdate = () => {
      if (Math.abs(vids[0].currentTime - v.currentTime) > 0.3) {
        vids.forEach(o => { if (o !== v) o.currentTime = v.currentTime; });
      }
    };
  });
}
```

- [ ] **Step 3: Handle "Start Full Pass" and "Customize" click events**

Clicking `.btn-full-pass`:
```javascript
const profParams = PRESETS[profId]?.params;
await api('POST', '/jobs', {
  source_job_id: j.id,
  mode: 'full',
  vidstab: profParams,
  downscale: !$('#dsWrap').hidden && $('#downscale').checked
});
refresh();
```
Clicking `.btn-tweak`:
Loads `PRESETS[profId].params` into sliders, activates "Editing Existing File" targeting `j.id`.

- [ ] **Step 4: Commit**

```bash
GIT_CONFIG_GLOBAL=/dev/null git add site/index.html
GIT_CONFIG_GLOBAL=/dev/null git commit -m "feat(ui): render synchronized preview grid with full-pass actions"
```

---

### Task 7: Frontend - Re-Apply to Existing File UI

**Files:**
- Modify: `site/index.html`

**Interfaces:**
- Consumes: any completed/failed job in `jobs`.
- Produces:
  - "Re-run / Adjust" button on job cards.
  - Active target banner (`#reapplyBanner`): *"Re-applying to `{name}` (source: `{id}`)"*.
  - Action button switches to **"Re-Stabilize Existing File"** without file upload.
  - Clear/cancel mode button.

- [ ] **Step 1: Add Re-Apply banner and state management in `site/index.html`**

Markup in upload card:
```html
<div id="reapplyBanner" class="row" style="background:#fff3cd;padding:.5rem .8rem;border-radius:6px;border:1px solid #ffeeba;margin-bottom:.8rem;" hidden>
  <span>Editing existing file: <b id="reapplyFilename"></b> (<span id="reapplySourceId" class="id"></span>)</span>
  <button type="button" id="reapplyCancelBtn" class="right" style="padding:.2em .6em;font-size:.8em;">Cancel</button>
</div>
```

- [ ] **Step 2: Add "Re-run / Adjust" button to all completed and failed job cards**

In `createCard`:
```javascript
const reapplyBtn = `<button data-reapply="${esc(j.id)}" data-name="${esc(j.name)}">Re-run / Adjust</button>`;
```

- [ ] **Step 3: Wire Re-apply button click event and submission**

Click handler:
```javascript
let currentReapplySource = null;

function setReapplyMode(sourceJobId, filename, vidstabParams) {
  currentReapplySource = { id: sourceJobId, name: filename };
  $('#reapplyFilename').textContent = filename;
  $('#reapplySourceId').textContent = sourceJobId;
  $('#reapplyBanner').hidden = false;
  $('#file').disabled = true;
  $('#up').textContent = 'Re-Stabilize Existing File';
  if (vidstabParams) {
    applyCustomParams(vidstabParams);
  }
  $('#advDetails').open = true;
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

function cancelReapplyMode() {
  currentReapplySource = null;
  $('#reapplyBanner').hidden = true;
  $('#file').disabled = false;
  $('#up').textContent = $('#previewMode').checked ? 'Generate 5s Previews' : 'Stabilize';
}
$('#reapplyCancelBtn').onclick = cancelReapplyMode;
```
When `#up` is clicked while in reapply mode:
```javascript
if (currentReapplySource) {
  const isPreview = $('#previewMode').checked;
  const payload = {
    source_job_id: currentReapplySource.id,
    mode: isPreview ? 'preview' : 'full',
    downscale: !$('#dsWrap').hidden && $('#downscale').checked
  };
  if (isPreview) {
    payload.profiles = Array.from(document.querySelectorAll('input[name="prevProf"]:checked')).map(el => el.value);
  } else {
    payload.vidstab = getVidstabParams();
  }
  await api('POST', '/jobs', payload);
  cancelReapplyMode();
  refresh();
  return;
}
```

- [ ] **Step 4: Commit**

```bash
GIT_CONFIG_GLOBAL=/dev/null git add site/index.html
GIT_CONFIG_GLOBAL=/dev/null git commit -m "feat(ui): implement re-apply profile and custom settings workflow for existing files"
```

---

### Task 8: Verification & End-to-End Suite

**Files:**
- Modify: `tests/test_presets.py`, `tests/`
- Test: Full unit test discovery across web, worker, and site tests

- [ ] **Step 1: Fix `tests/test_presets.py` MagicMock import**

Ensure `from unittest.mock import MagicMock` is present in `tests/test_presets.py` so the test suite runs cleanly.

- [ ] **Step 2: Run all test suites**

```bash
python3 -m unittest discover -s web
python3 -m unittest discover -s worker
python3 -m unittest tests/test_presets.py
```
Expected: All suites PASS.

- [ ] **Step 3: Commit final test adjustments**

```bash
GIT_CONFIG_GLOBAL=/dev/null git add tests/
GIT_CONFIG_GLOBAL=/dev/null git commit -m "test: verify complete preview mode and re-application test suite"
```
