# Vidstab Filter Parameter Controls Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add UI controls and presets for FFmpeg `vidstab` filter parameters (shakiness, zoom, tolerance, desired output settings), validate them strictly on the web backend, transport them via S3 object metadata, and apply them across both Lambda and EC2 spot workers.

**Architecture:** The UI exposes smart presets and an expandable advanced settings panel, serializing the user's choices into a `vidstab` payload for `POST /jobs`. The web handler validates the parameters against strict boundaries and stores them as a compact JSON string in `x-amz-meta-vidstab` via an S3 presigned POST. Workers (both Lambda and EC2 spot) read the metadata, construct custom `vidstabdetect` and `vidstabtransform` filter graphs, and execute the video stabilization passes.

**Tech Stack:** Python 3.12, AWS Lambda, S3 presigned POST, EC2 Spot user-data (bash), FFmpeg with `libvidstab` (v2-pass), HTML5 / Vanilla JS / CSS.

**Spec:** `docs/superpowers/specs/2026-09-18-vidstab-parameter-controls-design.md`

## Global Constraints

- Python 3.12 compatibility with standard library and `boto3`.
- All `vidstab` parameter validation must occur in `web/handler.py` before presigned POST creation.
- S3 metadata header `x-amz-meta-vidstab` stores compacted JSON (<200 bytes).
- Both Lambda worker and EC2 spot instance (`USER_DATA`) must execute with the parsed parameter set.
- Existing behavior (such as `x-amz-meta-downscale` and 15-second side-by-side preview) must be preserved.

---

### Task 1: Backend Parameter Schema & Validation in `web/handler.py`

**Files:**
- Modify: `web/handler.py`
- Test: `web/test_web.py`

**Interfaces:**
- Consumes: `POST /jobs` JSON body with optional `vidstab` dict.
- Produces: `DEFAULT_VIDSTAB` dict, `validate_vidstab(data: dict) -> dict`, presigned POST with `fields["x-amz-meta-vidstab"]` and condition `{"x-amz-meta-vidstab": ...}`.

- [ ] **Step 1: Write the failing tests in `web/test_web.py`**

Add tests to `web/test_web.py`:
```python
class VidstabValidationTest(unittest.TestCase):
    def test_default_vidstab_applied_when_none(self):
        v = handler.validate_vidstab(None)
        self.assertEqual(v["shakiness"], 8)
        self.assertEqual(v["smoothing"], 30)
        self.assertEqual(v["optzoom"], 1)
        self.assertEqual(v["interpol"], "bicubic")

    def test_custom_valid_params(self):
        custom = {
            "shakiness": 4, "accuracy": 10, "stepsize": 8,
            "optzoom": 2, "zoomspeed": 0.15, "smoothing": 20,
            "maxshift": 50, "maxangle": 0.5, "crop": 1,
            "tripod": 0, "interpol": "bilinear"
        }
        v = handler.validate_vidstab(custom)
        self.assertEqual(v["shakiness"], 4)
        self.assertEqual(v["zoomspeed"], 0.15)
        self.assertEqual(v["maxshift"], 50)
        self.assertEqual(v["interpol"], "bilinear")

    def test_out_of_range_raises_value_error(self):
        with self.assertRaises(ValueError):
            handler.validate_vidstab({"shakiness": 0})
        with self.assertRaises(ValueError):
            handler.validate_vidstab({"shakiness": 11})
        with self.assertRaises(ValueError):
            handler.validate_vidstab({"accuracy": 16})
        with self.assertRaises(ValueError):
            handler.validate_vidstab({"optzoom": 3})
        with self.assertRaises(ValueError):
            handler.validate_vidstab({"zoomspeed": 1.5})
        with self.assertRaises(ValueError):
            handler.validate_vidstab({"smoothing": 101})
        with self.assertRaises(ValueError):
            handler.validate_vidstab({"maxshift": -2})
        with self.assertRaises(ValueError):
            handler.validate_vidstab({"interpol": "invalid"})

    def test_create_job_includes_vidstab_metadata(self):
        job = handler.create_job("test.mp4", "lambda", vidstab={"shakiness": 5})
        self.assertIn("x-amz-meta-vidstab", job["fields"])
        meta = json.loads(job["fields"]["x-amz-meta-vidstab"])
        self.assertEqual(meta["shakiness"], 5)
        self.assertEqual(meta["smoothing"], 30)

    def test_post_jobs_invalid_vidstab_returns_400(self):
        body = json.dumps({"filename": "a.mp4", "vidstab": {"shakiness": 99}})
        r = handler.handler({"rawPath": "/jobs", "requestContext": {"http": {"method": "POST"}},
                             "headers": {"authorization": "Bearer secret"}, "body": body}, None)
        self.assertEqual(r["statusCode"], 400)
        self.assertIn("error", json.loads(r["body"]))
```

- [ ] **Step 2: Run test to verify it fails**

Run: `docker run --rm --platform linux/amd64 -v "$PWD":/w -e FFMPEG=/w/build/ffmpeg-x86_64 -e AWS_DEFAULT_REGION=eu-west-1 --entrypoint sh public.ecr.aws/lambda/python:3.12 -c 'cd /w/web && python3.12 -m unittest -v'`
Expected: FAIL with `AttributeError: module 'handler' has no attribute 'validate_vidstab'`

- [ ] **Step 3: Implement validation and metadata generation in `web/handler.py`**

In `web/handler.py`:
1. Define `DEFAULT_VIDSTAB`:
```python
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
```
2. Implement `validate_vidstab(raw: dict | None) -> dict`:
- Validate types and bounds:
  - `shakiness`: int, 1..10
  - `accuracy`: int, 1..15
  - `stepsize`: int, 1..32
  - `optzoom`: int, {0, 1, 2}
  - `zoomspeed`: float, 0.01..1.0
  - `smoothing`: int, 0..100
  - `maxshift`: int, -1..1000
  - `maxangle`: float, -1.0..3.14
  - `crop`: int, {0, 1}
  - `tripod`: int, {0, 1}
  - `interpol`: str, {"bicubic", "bilinear", "linear", "no"}
3. Update `create_job(filename, backend=None, downscale=False, vidstab=None)`:
- Call `validated = validate_vidstab(vidstab)`.
- `vidstab_json = json.dumps(validated, separators=(',', ':'))`.
- `fields["x-amz-meta-vidstab"] = vidstab_json`.
- `conditions.append({"x-amz-meta-vidstab": vidstab_json})`.
4. Update `POST /jobs` routing in `handler()`:
- Wrap `create_job(...)` call in `try...except ValueError as e: return _resp(400, {"error": str(e)})`.

- [ ] **Step 4: Run test to verify it passes**

Run: `docker run --rm --platform linux/amd64 -v "$PWD":/w -e FFMPEG=/w/build/ffmpeg-x86_64 -e AWS_DEFAULT_REGION=eu-west-1 --entrypoint sh public.ecr.aws/lambda/python:3.12 -c 'cd /w/web && python3.12 -m unittest -v'`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add web/handler.py web/test_web.py
git commit -m "feat(web): add vidstab parameter validation and S3 metadata generation"
```

---

### Task 2: Worker Filter Builder & Pipeline Updates in `worker/handler.py`

**Files:**
- Modify: `worker/handler.py`
- Test: `worker/test_worker.py`

**Interfaces:**
- Consumes: S3 object metadata `vidstab` JSON string (from S3 `head_object` or argv on EC2).
- Produces: `DEFAULT_VIDSTAB`, `build_vidstab_filters(trf: str, params: dict | None, downscale: bool) -> tuple[str, str]`, updated `stabilize(...)`.

- [ ] **Step 1: Write the failing tests in `worker/test_worker.py`**

Add tests to `worker/test_worker.py`:
```python
class VidstabFilterTest(unittest.TestCase):
    def test_default_filter_strings(self):
        from handler import build_vidstab_filters, DEFAULT_VIDSTAB
        det, trf = build_vidstab_filters("t.trf", DEFAULT_VIDSTAB, downscale=False)
        self.assertEqual(det, "vidstabdetect=shakiness=8:accuracy=15:stepsize=6:tripod=0:result=t.trf")
        self.assertEqual(trf, "vidstabtransform=input=t.trf:smoothing=30:optzoom=1:crop=0:interpol=bicubic,unsharp=5:5:0.8:3:3:0.4")

    def test_custom_filters_adaptive_zoom_and_limits(self):
        from handler import build_vidstab_filters
        params = {
            "shakiness": 5, "accuracy": 10, "stepsize": 8,
            "optzoom": 2, "zoomspeed": 0.15, "smoothing": 20,
            "maxshift": 50, "maxangle": 0.5, "crop": 1,
            "tripod": 0, "interpol": "bilinear"
        }
        det, trf = build_vidstab_filters("t.trf", params, downscale=True)
        self.assertEqual(det, "vidstabdetect=shakiness=5:accuracy=10:stepsize=8:tripod=0:result=t.trf")
        self.assertIn(":zoomspeed=0.15", trf)
        self.assertIn(":maxshift=50", trf)
        self.assertIn(":maxangle=0.5", trf)
        self.assertIn(":crop=1", trf)
        self.assertIn(":interpol=bilinear", trf)
        self.assertIn(",scale=-2:1080,unsharp=", trf)

    def test_tripod_mode_filter(self):
        from handler import build_vidstab_filters
        params = {"tripod": 1, "smoothing": 30}  # smoothing should be forced to 0
        det, trf = build_vidstab_filters("t.trf", params, downscale=False)
        self.assertIn(":tripod=1:", det)
        self.assertIn(":smoothing=0:", trf)
        self.assertIn(":tripod=1:", trf)
```
Also update `UserDataTest`:
Check that `USER_DATA` contains `Metadata.vidstab` and passes `$VS` into `python3 handler.py`.

- [ ] **Step 2: Run test to verify it fails**

Run: `docker run --rm --platform linux/amd64 -v "$PWD":/w -e FFMPEG=/w/build/ffmpeg-x86_64 -e AWS_DEFAULT_REGION=eu-west-1 --entrypoint sh public.ecr.aws/lambda/python:3.12 -c 'cd /w/worker && python3.12 -m unittest -v'`
Expected: FAIL with `ImportError: cannot import name 'build_vidstab_filters' from 'handler'`

- [ ] **Step 3: Implement filter generation and parameter parsing in `worker/handler.py`**

1. Define `DEFAULT_VIDSTAB` in `worker/handler.py`.
2. Implement `build_vidstab_filters(trf: str, params: dict | None = None, downscale: bool = False) -> tuple[str, str]`:
   - Merge `params` with `DEFAULT_VIDSTAB`.
   - If `params["tripod"] == 1`: force `smoothing = 0`.
   - Construct `det = f"vidstabdetect=shakiness={p['shakiness']}:accuracy={p['accuracy']}:stepsize={p['stepsize']}:tripod={p['tripod']}:result={trf}"`
   - Construct `trf_filter = f"vidstabtransform=input={trf}:smoothing={p['smoothing']}:optzoom={p['optzoom']}:crop={p['crop']}:interpol={p['interpol']}"`
   - Append `:zoomspeed={p['zoomspeed']}` if `optzoom == 2`.
   - Append `:maxshift={p['maxshift']}` if `maxshift >= 0`.
   - Append `:maxangle={p['maxangle']}` if `maxangle >= 0`.
   - Append `:tripod=1` if `tripod == 1`.
   - Append `{scale},unsharp=5:5:0.8:3:3:0.4`.
   - Return `(det, trf_filter)`.
3. Update `stabilize(src, out, preview, deadline, downscale=False, vidstab=None)`:
   - Use `build_vidstab_filters`.
4. Update Lambda `handler(event, context)`:
   - Extract `Metadata.get("vidstab")`, parse with `json.loads` if present.
   - Pass to `stabilize(..., vidstab=vidstab_params)`.
5. Update `USER_DATA`:
   - Add `VS=$(aws s3api head-object --bucket $B --key "$K" --query Metadata.vidstab --output text 2>/dev/null)`
   - Run `FF_LOG=/tmp/ffmpeg.log timeout 6h python3 handler.py "$IN" stabilized.mp4 preview.mp4 21600 "$DS" "$VS" 2> err.txt`
6. Update `if __name__ == "__main__":` entry point:
   - Read `vidstab_json = sys.argv[6] if len(sys.argv) > 6 else None`
   - Parse `vidstab = json.loads(vidstab_json) if vidstab_json and vidstab_json != "None" else None`
   - Call `stabilize(sys.argv[1], sys.argv[2], sys.argv[3], time.monotonic() + float(sys.argv[4]), downscale=downscale, vidstab=vidstab)`.

- [ ] **Step 4: Run test to verify it passes**

Run: `docker run --rm --platform linux/amd64 -v "$PWD":/w -e FFMPEG=/w/build/ffmpeg-x86_64 -e AWS_DEFAULT_REGION=eu-west-1 --entrypoint sh public.ecr.aws/lambda/python:3.12 -c 'cd /w/worker && python3.12 -m unittest -v'`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add worker/handler.py worker/test_worker.py
git commit -m "feat(worker): add vidstab filter generator and parameter ingestion"
```

---

### Task 3: Modern UI Controls & Presets in `web/index.html`

**Files:**
- Modify: `web/index.html`

**Interfaces:**
- Consumes: User selections in UI.
- Produces: `POST /jobs` request payload with `vidstab` object.

- [ ] **Step 1: Add HTML markup & CSS for presets and advanced controls in `web/index.html`**

1. Preset buttons bar below file upload:
   - Presets: `Handheld (Default)`, `Mild Shake`, `Heavy Action`, `Virtual Tripod`, `Custom`.
2. `<details id="advDetails">` expandable "Advanced Settings":
   - Group 1: **Video Shakiness**
     - Shakiness (1–10) slider + output label
     - Accuracy (1–15) slider + output label
     - Step size (1–32) number input
   - Group 2: **Zoom Settings**
     - Zoom Mode select: `Optimal Static Zoom` (`1`), `Adaptive Dynamic Zoom` (`2`), `Disabled` (`0`)
     - Zoom Speed (0.01–1.0) slider + output label (toggled when Adaptive selected)
   - Group 3: **Tolerance & Smoothing**
     - Smoothing (0–100) slider + output label
     - Max Shift (-1..1000) number input (-1 = unlimited)
     - Max Angle (-1..3.14) number input (-1 = unlimited)
   - Group 4: **Output Settings**
     - Border handling select: `Crop to frame` (`0`), `Black borders` (`1`)
     - Interpolation select: `Bicubic` (`bicubic`), `Bilinear` (`bilinear`), `Linear` (`linear`), `No interpolation` (`no`)
     - Virtual Tripod checkbox (`tripod`)
3. Add CSS styling for:
   - Preset button group with active state styling.
   - 2-column or grid layout for advanced fieldsets.
   - Form controls (sliders with value badges, clean inputs).

- [ ] **Step 2: Add client-side logic to bind presets, inputs, and form submission**

1. Store `PRESETS` object with parameter values.
2. Preset click handler updates all inputs and slider value badges.
3. Form input `input` / `change` event listeners:
   - Mark preset button as "Custom".
   - Update live readout labels.
   - If zoom mode is not `2`, disable zoom speed.
   - If tripod is checked, set smoothing to `0` and disable smoothing slider.
4. Update `$('#up').onclick`:
   - Collect values from all inputs into a `vidstab` object.
   - Pass `vidstab` into `api('POST', '/jobs', { filename, backend, downscale, vidstab })`.
   - In catch block, display error message in `#msg`.

- [ ] **Step 3: Verify in browser and check for syntax errors**

Run unit tests and verify HTML is well-formed:
Run: `docker run --rm --platform linux/amd64 -v "$PWD":/w -e FFMPEG=/w/build/ffmpeg-x86_64 -e AWS_DEFAULT_REGION=eu-west-1 --entrypoint sh public.ecr.aws/lambda/python:3.12 -c 'cd /w/web && python3.12 -m unittest -v'`

- [ ] **Step 4: Commit**

```bash
git add web/index.html
git commit -m "feat(ui): add vidstab presets and advanced control settings"
```

---

### Task 4: Documentation & Integration Verification

**Files:**
- Modify: `README.md`

- [ ] **Step 1: Update `README.md`**

Update the limits and controls section to reflect the configurable vidstab parameters and `x-amz-meta-vidstab` metadata.

- [ ] **Step 2: Run entire test suite**

Run: `make test`
Verify both web and worker test suites pass without error.

- [ ] **Step 3: Commit**

```bash
git add README.md
git commit -m "docs: update README with vidstab filter controls documentation"
```
