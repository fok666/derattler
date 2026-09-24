# Streamlined Upload, Preview Slicing, Custom Profiles & Deshake Engine Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Streamline derattler by decoupling video upload (staged in S3 `raw/` with zero compute) from processing, providing an embedded player with a 5-second sample scrubber, enabling custom profile creation/export/import, and adding 1-pass ffmpeg `deshake` engine support alongside `vidstab`.

**Architecture:** 
1. Direct browser presigned POST to S3 `raw/{video_id}/{filename}` (no EC2 worker spun up).
2. Staged video list in UI with HTML5 playback and start-time scrubber for on-demand 5s preview slice.
3. Dual-engine profile system (`vidstab` 2-pass quality and `deshake` 1-pass fast) with browser `localStorage` management and JSON download/upload.
4. On-demand preview dispatching: `POST /jobs` copies from `raw/` to `in/{job_id}/` triggering SQS and Spot worker to render preview samples or full video.

**Tech Stack:** Python 3.12 (AWS Lambda), boto3, ffmpeg with libvidstab + native deshake, Vanilla ES6+ HTML/CSS/JS, Terraform.

**Spec:** [`docs/superpowers/specs/2026-09-24-streamlined-workflow-design.md`](file:///Users/kornfer/projects/poc/derattler/docs/superpowers/specs/2026-09-24-streamlined-workflow-design.md)

## Global Constraints

- Python Lambda runtime is `python3.12` (arm64 or x86_64).
- No new external pip dependencies in Lambda runtime; use standard library and `boto3`.
- S3 upload for raw videos must use `raw/{video_id}/{filename}` to avoid triggering `in/` notification.
- ffmpeg command calls must continue writing stderr to `FF_LOG` and honor timeouts.
- Custom profiles must support JSON import/export and survive in browser `localStorage`.
- All tests must run locally via `python3 web/test_web.py` and `python3 worker/test_worker.py` / `python3 worker/test_sqs_worker.py`.

---

### Task 1: Presets & Schema Updates (`presets.json` & `site/presets.js`)

**Files:**
- Modify: `presets.json`
- Modify: `site/presets.js`
- Test: `tests/test_presets.py`

**Interfaces:**
- Consumes: None
- Produces: `presets.json` and `site/presets.js` with `"engine": "vidstab"` for existing presets and `"fast_deshake"` with `"engine": "deshake"`.

- [x] **Step 1: Write the failing test**

Edit `tests/test_presets.py` to assert that all presets have an `"engine"` property (`vidstab` or `deshake`), and that `fast_deshake` exists with valid parameters.
```python
    def test_presets_have_engine_and_fast_deshake_exists(self):
        presets = load_presets()
        self.assertIn("fast_deshake", presets)
        self.assertEqual(presets["fast_deshake"]["engine"], "deshake")
        self.assertEqual(presets["fast_deshake"]["params"]["edge"], "mirror")
        for key, p in presets.items():
            self.assertIn("engine", p, f"preset {key} missing engine")
            self.assertIn(p["engine"], ("vidstab", "deshake"))
```

- [x] **Step 2: Run test to verify it fails**

Run: `PYTHONPATH=. python3 tests/test_presets.py`
Expected: FAIL with `AssertionError: 'fast_deshake' not found in ...` or `KeyError: 'engine'`

- [x] **Step 3: Update `presets.json` and `site/presets.js`**

Add `"engine": "vidstab"` to all existing presets, and add `fast_deshake`:
```json
  "fast_deshake": {
    "label": "Fast Deshake (1-Pass)",
    "engine": "deshake",
    "description": "Fast 1-pass stabilization using ffmpeg native deshake filter. Ideal for quick turnaround.",
    "category": "production",
    "params": {
      "rx": 64,
      "ry": 64,
      "edge": "mirror",
      "blocksize": 32,
      "contrast": 125,
      "search": 0
    }
  }
```

- [x] **Step 4: Run test to verify it passes**

Run: `PYTHONPATH=. python3 tests/test_presets.py`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add presets.json site/presets.js tests/test_presets.py
git commit -m "feat(presets): add engine field to all presets and add fast_deshake preset"
```

---

### Task 2: Dual Engine Filter Building & Profile Validation

**Files:**
- Modify: `web/handler.py`
- Modify: `worker/handler.py`
- Test: `web/test_web.py`
- Test: `worker/test_worker.py`

**Interfaces:**
- Consumes: `presets.json`
- Produces: 
  - `web/handler.py`: `validate_profile(raw)` supporting `vidstab` and `deshake`
  - `worker/handler.py`: `build_deshake_filter(params=None, downscale=False)`

- [x] **Step 1: Write the failing tests**

In `web/test_web.py`:
```python
    def test_validate_profile_deshake(self):
        valid = {
            "id": "test_ds",
            "engine": "deshake",
            "label": "My Deshake",
            "params": {"rx": 32, "ry": 32, "edge": "clamp", "blocksize": 16, "contrast": 100, "search": 1}
        }
        res = handler.validate_profile(valid)
        self.assertEqual(res["engine"], "deshake")
        self.assertEqual(res["params"]["rx"], 32)

    def test_validate_profile_deshake_invalid(self):
        with self.assertRaises(ValueError):
            handler.validate_profile({"engine": "deshake", "params": {"rx": 999}})  # rx max 64
        with self.assertRaises(ValueError):
            handler.validate_profile({"engine": "deshake", "params": {"edge": "invalid_edge"}})
```

In `worker/test_worker.py`:
```python
    def test_build_deshake_filter(self):
        params = {"rx": 64, "ry": 64, "edge": "mirror", "blocksize": 32, "contrast": 125, "search": 0}
        f = handler.build_deshake_filter(params, downscale=False)
        self.assertEqual(f, "deshake=rx=64:ry=64:edge=mirror:blocksize=32:contrast=125:search=0")

        f_ds = handler.build_deshake_filter(params, downscale=True)
        self.assertEqual(f_ds, "deshake=rx=64:ry=64:edge=mirror:blocksize=32:contrast=125:search=0,scale=-2:1080")
```

- [x] **Step 2: Run tests to verify they fail**

Run: `python3 web/test_web.py` and `python3 worker/test_worker.py`
Expected: FAIL (`AttributeError: module 'handler' has no attribute 'validate_profile'` / `build_deshake_filter`)

- [x] **Step 3: Implement `validate_profile` and `build_deshake_filter`**

In `web/handler.py`:
Define `DEFAULT_DESHAKE` and implement `validate_profile(raw)` handling both `"vidstab"` (delegating to `validate_vidstab`) and `"deshake"` (validating `rx`, `ry`, `edge`, `blocksize`, `contrast`, `search`). Also handle fallback where raw is just parameters.

In `worker/handler.py`:
Define `DEFAULT_DESHAKE` and implement `build_deshake_filter(params=None, downscale=False)`.

- [x] **Step 4: Run tests to verify they pass**

Run: `python3 web/test_web.py` and `python3 worker/test_worker.py`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add web/handler.py web/test_web.py worker/handler.py worker/test_worker.py
git commit -m "feat(engine): add deshake filter builder and dual-engine profile validation"
```

---

### Task 3: Worker Preview Slicing & Dual Engine Execution

**Files:**
- Modify: `worker/handler.py`
- Modify: `worker/sqs_worker.py`
- Test: `worker/test_worker.py`
- Test: `worker/test_sqs_worker.py`

**Interfaces:**
- Consumes: `build_vidstab_filters`, `build_deshake_filter`
- Produces:
  - `generate_previews(src, workdir, outp, bucket, profiles, downscale=False, start_s=None, deadline=None, s3=None)`
  - `stabilize_deshake(src, out, preview, deadline, downscale=False, params=None)`

- [x] **Step 1: Write the failing tests**

In `worker/test_worker.py`:
Add test for `generate_previews` with explicit start time and mixed engines (`vidstab` + `deshake`):
```python
    @mock.patch("subprocess.run")
    def test_generate_previews_explicit_start_and_deshake(self, mock_run):
        # mock ffprobe duration and successful ffmpeg passes
        ...
```
Add test for `stabilize_deshake` verifying single pass stabilization + 15s preview.

- [x] **Step 2: Run test to verify it fails**

Run: `python3 worker/test_worker.py`
Expected: FAIL

- [x] **Step 3: Implement preview slicing with explicit `sample_start_s` and dual-engine full stabilization**

In `worker/handler.py`:
1. Update `generate_previews`:
   - Accept optional `start_s` (float or None).
   - If `start_s is not None and start_s >= 0`:
     `start_s = min(start_s, max(0.0, total_dur - 5.0))`
   - Else: pick random offset between 0 and `max(0.0, total_dur - 5.0)`.
   - Iterate through `profiles`:
     - If `engine == "deshake"`: run `deshake` 1-pass filter on `sample_orig.mp4`.
     - If `engine == "vidstab"`: run 2-pass `vidstab`.
   - Include `engine` and `params` in `preview_manifest.json`.
2. Add `stabilize_deshake(src, out, preview, deadline, downscale=False, params=None)`:
   - Pass 1/2: run `deshake` on `src` $\rightarrow$ `out`.
   - Pass 2/2: run 15s side-by-side preview on `src` + `out` $\rightarrow$ `preview`.

In `worker/sqs_worker.py`:
Update `process_job`:
- For `mode == "preview"`: read `sample-start` metadata and `in/{job_id}/profiles.json` if available.
- For `mode == "full"`: check `meta.get("engine")`. If `"deshake"`, call `handler.stabilize_deshake()`, else `handler.stabilize()`.

- [x] **Step 4: Run tests to verify they pass**

Run: `python3 worker/test_worker.py` and `python3 worker/test_sqs_worker.py`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add worker/handler.py worker/sqs_worker.py worker/test_worker.py worker/test_sqs_worker.py
git commit -m "feat(worker): implement explicit preview start time slicing and dual engine execution"
```

---

### Task 4: Web Lambda Staged Videos & Decoupled Jobs API

**Files:**
- Modify: `web/handler.py`
- Test: `web/test_web.py`

**Interfaces:**
- Consumes: S3 `raw/`, `in/`, `out/`
- Produces:
  - `POST /videos`: presigned POST to `raw/{id}/{name}`
  - `GET /videos`: list staged videos with presigned GET playback URLs
  - `DELETE /videos/{id}`: delete from `raw/`
  - `POST /jobs`: copy from `raw/` to `in/` with preview/full options and profile definitions

- [x] **Step 1: Write the failing tests**

In `web/test_web.py`:
```python
    def test_create_video_staged_upload(self):
        resp = self.handle("POST", "/videos", {"filename": "clip.mp4", "duration": 40.0, "width": 1920, "height": 1080})
        self.assertEqual(resp["statusCode"], 200)
        body = json.loads(resp["body"])
        self.assertIn("video_id", body)
        self.assertTrue(body["fields"]["key"].startswith("raw/"))

    def test_list_videos(self):
        resp = self.handle("GET", "/videos")
        self.assertEqual(resp["statusCode"], 200)

    def test_create_preview_job_from_staged_video(self):
        # mock s3.list_objects_v2 for raw/{id}
        ...
```

- [x] **Step 2: Run tests to verify they fail**

Run: `python3 web/test_web.py`
Expected: FAIL with 404 for `/videos`

- [x] **Step 3: Implement `/videos` routes and update `/jobs` handling**

In `web/handler.py`:
1. Implement `create_staged_video(filename, duration, width, height)` returning presigned POST for `raw/{id}/{name}`.
2. Implement `list_staged_videos()` listing objects under `raw/` and generating presigned GET URLs for browser playback.
3. Implement `delete_staged_video(video_id)` deleting `raw/{video_id}/`.
4. Update `create_job` / `reapply_job` to support `source_video_id` (looking in `raw/{source_video_id}/` first, then `in/{source_video_id}/` for backwards compatibility).
5. For preview jobs: write `in/{job_id}/profiles.json` if custom profile objects are passed, and set `x-amz-meta-sample-start`.
6. For full jobs: set `x-amz-meta-engine` and `x-amz-meta-params`.
7. Register `/videos` in `handler(event, context)`.

- [x] **Step 4: Run tests to verify they pass**

Run: `python3 web/test_web.py`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add web/handler.py web/test_web.py
git commit -m "feat(api): add staged video upload endpoints and decouple job execution"
```

---

### Task 5: Infrastructure Lifecycle Configuration Update

**Files:**
- Modify: `infra/main.tf`

**Interfaces:**
- Consumes: AWS S3 lifecycle
- Produces: 7-day expiration for `raw/` prefix

- [x] **Step 1: Update lifecycle rule in `infra/main.tf`**

Update `toset(["in/", "out/"])` to `toset(["in/", "out/", "raw/"])` so uploaded raw videos expire in 7 days like all job artifacts:
```hcl
resource "aws_s3_bucket_lifecycle_configuration" "b" {
  bucket = aws_s3_bucket.b.id
  dynamic "rule" {
    for_each = toset(["in/", "out/", "raw/"]) # code/ must survive
    content {
      id     = "expire-${trimsuffix(rule.value, "/")}"
      status = "Enabled"
      filter { prefix = rule.value }
      expiration { days = 7 }
      abort_incomplete_multipart_upload { days_after_initiation = 1 }
    }
  }
}
```

- [x] **Step 2: Validate Terraform syntax**

Run: `cd infra && terraform validate`
Expected: Success

- [x] **Step 3: Commit**

```bash
git add infra/main.tf
git commit -m "infra: add raw/ prefix to S3 lifecycle 7-day expiration"
```

---

### Task 6: Frontend Staged Upload, Video Scrubber & Preview Controls

**Files:**
- Modify: `site/index.html`

**Interfaces:**
- Consumes: `/videos` API, `/jobs` API
- Produces:
  - File picker uploading directly to `raw/`
  - Staged video player card with timeline scrubber
  - Start-time selector ("Current Player Time" vs "Random 5s")
  - Profile selection checkboxes for preview generation

- [x] **Step 1: Add staged video upload logic in `site/index.html`**

Update upload handler:
- User selects video $\rightarrow$ calls `POST /videos` with metadata.
- Posts form data to S3 `raw/` with progress bar.
- On upload completion, refreshes staged video list.

- [x] **Step 2: Add Staged Video Card with HTML5 player and scrubber**

In `site/index.html`:
- Render each staged video in a card with an embedded `<video controls src="${presigned_url}">`.
- Display controls for Preview generation:
  - Start Time input: number input in seconds, default `0.0`.
  - Button `[ Use Current Player Time ]`: on click, reads `video.currentTime`, rounds to 1 decimal place, and populates the start time input.
  - Checkbox `[ ] Random 5s Slice`: disables start time input when checked.
  - Profile selector checkboxes: displays built-in profiles and any custom profiles from `localStorage`.
  - Button `[ 🚀 Generate Previews ]`: calls `POST /jobs` with `source_video_id`, `sample_start_s`, and profile list.
  - Button `[ Delete Video ]`: calls `DELETE /videos/{id}`.

- [x] **Step 3: Verify in browser / syntax check**

Verify scripts and HTML structure load without errors.

- [x] **Step 4: Commit**

```bash
git add site/index.html
git commit -m "feat(ui): add staged video upload card, video scrubber, and preview controls"
```

---

### Task 7: Frontend Custom Profile Manager & Fine Tuning UI

**Files:**
- Modify: `site/index.html`

**Interfaces:**
- Consumes: `localStorage["derattler_custom_profiles"]`
- Produces:
  - Engine switcher (`vidstab` vs `deshake`)
  - Sliders for both engines
  - "Save As Profile" button
  - "Download Profiles" (.json export)
  - "Upload Profiles" (.json file import)

- [x] **Step 1: Add dual-engine controls to Advanced Settings in `site/index.html`**

- Add tab/toggle: `Engine: [ Vidstab (2-Pass) ] [ Deshake (1-Pass) ]`.
- Show vidstab parameter fieldsets when `vidstab` is active.
- Show deshake fieldsets (`rx`, `ry`, `edge`, `blocksize`, `contrast`, `search`) when `deshake` is active.

- [x] **Step 2: Implement Profile Management functions**

- `loadCustomProfiles()`: reads from `localStorage`.
- `saveCustomProfile(name, engine, params)`: writes to `localStorage` and adds option to UI checklists.
- `exportProfiles()`: creates a Blob of all custom profiles and triggers browser download of `derattler-profiles.json`.
- `importProfiles(file)`: parses JSON file, validates schema with `validate_profile`, merges into `localStorage`, and updates UI.
- `deleteCustomProfile(id)`: deletes from `localStorage`.

- [x] **Step 3: Update Preview Matrix actions**

- Ensure Preview grid displays engine badge (`vidstab` vs `deshake`) on each preview tile.
- "Full Pass" button launches full stabilization using that tile's exact engine and parameters.
- "Customize" button switches to that engine, loads the parameters into the fine-tuning sliders, and opens the details pane.

- [x] **Step 4: Commit**

```bash
git add site/index.html
git commit -m "feat(ui): add dual-engine custom profile manager with JSON export/import"
```

---

### Task 8: End-to-End Test Suite Verification & Package Build

**Files:**
- Modify: `Makefile` (if needed for package files)
- Test: All suites

**Interfaces:**
- Consumes: All modules
- Produces: Passing test suites, clean build packages

- [x] **Step 1: Run all unit tests**

Run:
```bash
python3 web/test_web.py
python3 worker/test_worker.py
python3 worker/test_sqs_worker.py
PYTHONPATH=. python3 tests/test_presets.py
```
Expected: All tests PASS with zero errors.

- [x] **Step 2: Validate local build artifacts**

Run: `make build` (or verify zip packaging includes `presets.json` and updated handlers).

- [x] **Step 3: Commit any final test adjustments**

```bash
git commit -am "test: verify complete dual-engine staged preview pipeline"
```
