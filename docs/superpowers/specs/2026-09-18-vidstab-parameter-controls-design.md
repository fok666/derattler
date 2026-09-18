# derattler — Vidstab Filter Parameter Controls Design

Date: 2026-09-18 · Status: approved, ready for implementation · Extends `2026-09-08-derattler-design.md`

## Goal

Provide intuitive UI controls and presets for tuning FFmpeg `vidstab` stabilization filters based on video shakiness, zoom behavior, motion tolerance, and output settings. Validate all parameters strictly on the web backend, transport them through S3 object metadata, and pass them to FFmpeg in both the Lambda and EC2 spot workers.

## Decisions

| Topic | Choice | Why |
|---|---|---|
| UI Layout | Smart Presets bar + expandable `<details>` "Advanced Settings" section | Gives quick 1-click presets for common situations (Handheld, Action, Tripod) while granting power users full granular control over all parameters. |
| Parameter Scope | Shakiness, Accuracy, Stepsize, Zoom Mode, Zoom Speed, Smoothing, Max Shift, Max Angle, Crop/Border, Interpolation, Tripod Lock, Downscale | Directly covers all four requested dimensions (shakiness, zoom, tolerance, desired output settings) while keeping controls focused on vidstab and output formatting. |
| Transport Mechanism | Unified JSON string in `x-amz-meta-vidstab` S3 user metadata | Eliminates 10+ separate presigned POST policy conditions; keeps all stabilization settings bundled together in a single compact (<200 bytes) header. |
| Backend Validation | Strict validation in `web/handler.py` before presigned POST creation | Rejects out-of-range or malicious parameter strings immediately with HTTP 400; normalizes defaults so workers always receive complete, guaranteed valid parameters. |
| Worker Execution | Lambda parses metadata via `boto3`; EC2 parses metadata passed via AWS CLI query in `USER_DATA` | Both runtimes share the exact same filter generation logic and defaults without requiring extra network calls or dependencies on the EC2 instance. |

## Parameter Specification & Presets

### Parameter Schema

| Category | Parameter | Type | Valid Range / Allowed Values | Default | Description |
|---|---|---|---|---|---|
| Shakiness | `shakiness` | integer | `1` to `10` | `8` | Search radius and sensitivity for motion vectors. Higher = larger shake / faster motion. |
| Shakiness | `accuracy` | integer | `1` to `15` | `15` | Pixel block analysis density in detection pass. |
| Shakiness | `stepsize` | integer | `1` to `32` | `6` | Search step size for motion detection blocks. |
| Zoom | `optzoom` | integer | `0`, `1`, `2` | `1` | `0` = Disabled (no zoom), `1` = Optimal static zoom, `2` = Adaptive dynamic zoom. |
| Zoom | `zoomspeed` | float | `0.01` to `1.0` | `0.25` | Percent zoom change per frame (active when `optzoom=2`). |
| Tolerance | `smoothing` | integer | `0` to `100` | `30` | Number of past and future frames used for motion smoothing. `0` for static lock. |
| Tolerance | `maxshift` | integer | `-1` to `1000` | `-1` | Max pixels to translate per frame (`-1` = unlimited). |
| Tolerance | `maxangle` | float | `-1.0` to `3.14` | `-1.0` | Max radians to rotate per frame (`-1.0` = unlimited). |
| Output | `crop` | integer | `0`, `1` | `0` | `0` = Keep borders / stretch, `1` = Fill borders with black. |
| Output | `tripod` | integer | `0`, `1` | `0` | `1` = Virtual tripod mode (locks camera; sets tripod in detect & transform, sets smoothing=0). |
| Output | `interpol` | string | `bicubic`, `bilinear`, `linear`, `no` | `bicubic` | Subpixel transformation interpolation quality. |
| Output | `downscale` | boolean | `true`, `false` | `false` (or auto `true` if 4K) | Downscale 4K input to 1080p output. |

### Smart Presets

1. **Default / Handheld Smooth**:
   `{ shakiness: 8, accuracy: 15, stepsize: 6, optzoom: 1, zoomspeed: 0.25, smoothing: 30, maxshift: -1, maxangle: -1.0, crop: 0, tripod: 0, interpol: "bicubic" }`
2. **Mild Shake / Quick Pan**:
   `{ shakiness: 4, accuracy: 10, stepsize: 6, optzoom: 1, zoomspeed: 0.25, smoothing: 15, maxshift: -1, maxangle: -1.0, crop: 0, tripod: 0, interpol: "bicubic" }`
3. **Heavy Action / Running**:
   `{ shakiness: 10, accuracy: 15, stepsize: 6, optzoom: 2, zoomspeed: 0.25, smoothing: 45, maxshift: -1, maxangle: -1.0, crop: 0, tripod: 0, interpol: "bicubic" }`
4. **Virtual Tripod (Lock)**:
   `{ shakiness: 8, accuracy: 15, stepsize: 6, optzoom: 1, zoomspeed: 0.25, smoothing: 0, maxshift: -1, maxangle: -1.0, crop: 0, tripod: 1, interpol: "bicubic" }`

## Flow & Architecture

```
1. Browser:
   - User picks video file and selects preset or customizes sliders in "Advanced Settings".
   - Browser calls POST /jobs with:
     { filename, backend, downscale, vidstab: { ... } }

2. Web Lambda (web/handler.py):
   - validate_vidstab(body.get("vidstab")): validates and clamps values, applies defaults.
   - S3 presigned POST generated with:
     fields["x-amz-meta-vidstab"] = compact JSON string
     conditions.append({"x-amz-meta-vidstab": compact JSON string})
     (and existing downscale condition)
   - Returns { id, backend, url, fields } to browser.

3. S3 Upload:
   - Browser appends job.fields to FormData and POSTs video file to S3.
   - S3 sets Metadata["vidstab"] on the uploaded object.

4. Worker Execution:
   - Lambda Worker (worker/handler.py):
     - s3.head_object() reads Metadata["vidstab"].
     - Calls stabilize(src, out, prev, deadline, downscale, vidstab_params).
   - EC2 Spot Worker (USER_DATA in worker/handler.py):
     - aws s3api head-object queries Metadata.vidstab into $VS.
     - Invokes: python3 handler.py "$IN" stabilized.mp4 preview.mp4 21600 "$DS" "$VS"
     - handler.py parses $VS JSON and runs stabilize().

5. FFmpeg Filters Generation:
   - Pass 1:
     vidstabdetect=shakiness={shakiness}:accuracy={accuracy}:stepsize={stepsize}:tripod={tripod}:result={trf}
   - Pass 2:
     vidstabtransform=input={trf}:smoothing={smoothing}:optzoom={optzoom}:crop={crop}:interpol={interpol}
     [+ :zoomspeed={zoomspeed} if optzoom==2]
     [+ :maxshift={maxshift} if maxshift>=0]
     [+ :maxangle={maxangle} if maxangle>=0]
     [+ :tripod=1 if tripod==1]
     ,{scale},unsharp=5:5:0.8:3:3:0.4
   - Pass 3:
     Preview generation remains 15 s side-by-side hstack.
```

## Changes by File

- **`web/handler.py`**:
  - Add `DEFAULT_VIDSTAB` dictionary and `validate_vidstab(raw: dict) -> dict`.
  - Update `create_job(filename, backend=None, downscale=False, vidstab=None)` to accept and validate vidstab parameters, generating `x-amz-meta-vidstab` in `Fields` and `Conditions`.
  - Update `handler()` route handler for `POST /jobs` to pass `body.get("vidstab")` and return 400 on `ValueError`.
- **`web/test_web.py`**:
  - Test valid vidstab parameters populate `x-amz-meta-vidstab` in presigned POST fields.
  - Test out-of-range or invalid types raise validation errors or return HTTP 400.
  - Test default fallback when `vidstab` is omitted.
- **`worker/handler.py`**:
  - Add `DEFAULT_VIDSTAB` and `build_vidstab_filters(trf: str, params: dict, downscale: bool) -> tuple[str, str]`.
  - Update `stabilize(...)` to accept `vidstab_params: dict = None`.
  - Update Lambda `handler()` to extract and parse `x-amz-meta-vidstab` from `head_object`.
  - Update `USER_DATA` template to fetch `VS` via `aws s3api head-object` and pass it to `handler.py`.
  - Update `__main__` entrypoint to parse `sys.argv[6]` JSON.
- **`worker/test_worker.py`**:
  - Unit test `build_vidstab_filters` across different configurations (default, adaptive zoom speed, max limits, tripod mode).
  - Test `stabilize` with custom vidstab parameters.
  - Update `test_user_data_renders_job_and_guards` to verify `Metadata.vidstab` extraction and argv passing.
- **`web/index.html`**:
  - Add modern preset buttons: `Handheld (Default)`, `Mild Shake`, `Heavy Action`, `Virtual Tripod`.
  - Add `<details>` expandable "Advanced Settings" section with sliders, selects, numeric inputs, and live value readouts grouped into:
    - Video Shakiness (shakiness, accuracy, step size)
    - Zoom Settings (zoom mode, adaptive zoom speed)
    - Tolerance & Smoothing (smoothing frames, max shift, max angle)
    - Output Settings (border handling, interpolation, tripod lock, 4K downscale)
  - Bind inputs to state and auto-switch preset button to "Custom" when adjusted.
  - Pass `vidstab` object in `api('POST', '/jobs', ...)`.
- **`README.md`**:
  - Update line 42 from "Fixed strength (`smoothing=30`). Upgrade: pass `x-amz-meta-smoothing` on upload" to document the new parameter controls and `x-amz-meta-vidstab` metadata support.

## Verification Plan

### Automated Tests
- `make test` executes tests in the Lambda Python 3.12 / Linux container with static FFmpeg:
  - `web/test_web.py`:
    - Tests `validate_vidstab` with valid inputs, invalid ranges, bad types, and defaults.
    - Tests `create_job` presigned POST conditions and fields with `x-amz-meta-vidstab`.
    - Tests `POST /jobs` HTTP 400 response on invalid input.
  - `worker/test_worker.py`:
    - Tests `build_vidstab_filters` output strings for detect and transform passes.
    - Tests `stabilize` pipeline with custom parameters on synthetic test pattern video.
    - Tests `USER_DATA` bash syntax and string interpolation.

### Manual / Browser Verification
- Open `web/index.html` in browser.
- Verify preset buttons update all slider/select inputs and value readouts immediately.
- Verify adjusting any slider marks the "Custom" preset active.
- Verify dynamic zoom speed input enables/disables depending on zoom mode selection.
- Verify tripod mode disables/sets smoothing to 0.
