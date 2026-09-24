# Streamlined Upload, Preview Slicing, Custom Profiles & Deshake Engine Design

**Date:** 2026-09-24  
**Status:** Approved  
**Scope:** Architecture, Backend API, Worker Pipeline, Frontend UI/UX, Dual-Engine (`vidstab` + `deshake`)

---

## 1. Executive Summary

Derattler's current workflow couples video upload with immediate job launch: the user picks a video, chooses a profile or generic preview mode, and waits for EC2 Spot instances to spin up without knowing whether the chosen stabilization parameters will work well on their footage.

This design introduces a streamlined, user-driven workflow:
1. **Stage First**: Videos are uploaded directly to S3 under `raw/` with zero compute and no automatic EC2 startup ($0 idle cost).
2. **Interactive Inspection & Scrubber**: Staged videos display in an embedded browser player with a timeline scrubber, allowing the user to select an exact 5-second sample window (or choose a random 5-second slice).
3. **On-Demand Previews with Custom Profiles**: Users can select built-in and user-created custom profiles to preview in parallel.
4. **Dual-Engine Support**: Introduces native ffmpeg `deshake` (1-pass fast filter) alongside libvidstab (2-pass high quality), including a built-in `fast_deshake` preset.
5. **Profile Management**: Users can create custom profiles for either engine, tune all parameters, export/download profiles as JSON, and import/upload profiles.
6. **One-Click Full Pass**: From any preview tile or staged video card, users can launch full video stabilization using their chosen profile.

---

## 2. Architecture & Data Flow

```text
Browser UI
  │
  ├─ 1. POST /videos (presigned upload) ─────────────────────────┐
  │                                                              ▼
  │  (Zero EC2/Worker compute)                         S3: raw/{video_id}/{filename}
  │                                                              │
  ├─ 2. Play / scrub video in browser player                     │
  │     Pick 5s window (e.g. 14.5s – 19.5s)                      │
  │     Select profiles (built-in + custom)                      │
  │                                                              │
  ├─ 3. POST /jobs (mode="preview", sample_start_s=14.5)         │
  │     API copies video: raw/ ──────────► S3: in/{job_id}/{filename}
  │                                               │
  │                                               ▼ (S3 ObjectCreated)
  │                                        Worker Lambda (derattler-worker)
  │                                               │ enqueues
  │                                               ▼
  │                                           SQS Queue
  │                                               │ polls
  │                                               ▼
  │                                     EC2 Spot Worker (r8a.large)
  │                                      ├─ ffmpeg -ss 14.5 -t 5.0 (sample_orig)
  │                                      ├─ vidstab passes (sample_{id}.mp4)
  │                                      └─ deshake 1-pass (sample_{id}.mp4)
  │                                               │ uploads
  │                                               ▼
  │                                        S3: out/{job_id}/
  │                                         ├── sample_orig.mp4
  │                                         ├── sample_{profile_id}.mp4...
  │                                         ├── preview_manifest.json
  │                                         └── previews_done
  │
  ├─ 4. Synchronized preview comparison grid
  │
  └─ 5. POST /jobs (mode="full", profile=chosen)
        API copies video ────────────────► S3: in/{job_id}/{filename}
                                                  │
                                                  ▼
                                           EC2 Spot Worker
                                            ├─ full pass (vidstab or deshake)
                                            └─ S3: out/{job_id}/stabilized.mp4
```

---

## 3. S3 Storage & Infrastructure

### 3.1 Object Prefixes
* `raw/{video_id}/{filename}`: Uploaded raw video assets awaiting preview or processing.
* `in/{job_id}/{filename}`: Active queued jobs. S3 `ObjectCreated` event on `in/` triggers the `derattler-worker` Lambda.
* `out/{job_id}/`: Processing outputs:
  * Preview jobs: `sample_orig.mp4`, `sample_{profile_id}.mp4`, `preview_manifest.json`, `previews_done`, `heartbeat`.
  * Full jobs: `stabilized.mp4`, `preview.mp4` (15s comparison clip), `heartbeat`, `started`.
  * Failure: `error.txt`.

### 3.2 S3 Lifecycle Rule (`infra/main.tf`)
Update the bucket lifecycle configuration:
```hcl
resource "aws_s3_bucket_lifecycle_configuration" "b" {
  bucket = aws_s3_bucket.b.id
  dynamic "rule" {
    for_each = toset(["in/", "out/", "raw/"])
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
All staged videos and intermediate files automatically expire after 7 days, maintaining zero residual storage cost.

---

## 4. API Contract (`web/handler.py`)

### 4.1 `POST /videos`
Requests presigned POST credentials to upload a video to `raw/`.
* **Request**:
  ```json
  {
    "filename": "vacation_walk.mp4",
    "duration": 65.2,
    "width": 1920,
    "height": 1080
  }
  ```
* **Response (200)**:
  ```json
  {
    "video_id": "20260924-153000-1a2b",
    "filename": "vacation_walk.mp4",
    "url": "https://s3.eu-west-1.amazonaws.com/bucket-name",
    "fields": {
      "key": "raw/20260924-153000-1a2b/vacation_walk.mp4",
      "x-amz-meta-duration": "65.2",
      "x-amz-meta-width": "1920",
      "x-amz-meta-height": "1080",
      "policy": "...",
      "x-amz-signature": "..."
    }
  }
  ```

### 4.2 `GET /videos`
Lists all currently staged raw videos.
* **Response (200)**:
  ```json
  [
    {
      "id": "20260924-153000-1a2b",
      "filename": "vacation_walk.mp4",
      "duration": 65.2,
      "width": 1920,
      "height": 1080,
      "created_at": "2026-09-24T15:30:00Z",
      "url": "https://...presigned_get_url..."
    }
  ]
  ```

### 4.3 `DELETE /videos/{id}`
Deletes `raw/{id}/...`. Returns 204 No Content.

### 4.4 `POST /jobs`
Dispatches a preview generation job or full stabilization job.
* **Preview Request**:
  ```json
  {
    "source_video_id": "20260924-153000-1a2b",
    "mode": "preview",
    "sample_start_s": 14.5,
    "sample_duration_s": 5.0,
    "downscale": false,
    "profiles": [
      {
        "id": "handheld",
        "engine": "vidstab",
        "label": "Handheld (Balanced)",
        "params": { "shakiness": 8, "accuracy": 10, "smoothing": 30, ... }
      },
      {
        "id": "fast_deshake",
        "engine": "deshake",
        "label": "Fast Deshake (1-Pass)",
        "params": { "rx": 64, "ry": 64, "edge": "mirror", "blocksize": 32, "contrast": 125, "search": 0 }
      },
      {
        "id": "custom_drone",
        "engine": "vidstab",
        "label": "Custom Drone",
        "params": { "shakiness": 6, "accuracy": 12, "smoothing": 60, ... }
      }
    ]
  }
  ```
  * Handler copies the file to `in/{job_id}/{filename}` with:
    * `x-amz-meta-source-video`: `video_id`
    * `x-amz-meta-mode`: `"preview"`
    * `x-amz-meta-sample-start`: `"14.5"` (or omitted for random)
    * `x-amz-meta-sample-duration`: `"5.0"`
  * Stores full profile configurations in S3 at `in/{job_id}/profiles.json`.
* **Full Pass Request**:
  ```json
  {
    "source_video_id": "20260924-153000-1a2b",
    "mode": "full",
    "downscale": false,
    "profile": {
      "id": "fast_deshake",
      "engine": "deshake",
      "params": { "rx": 64, "ry": 64, "edge": "mirror", "blocksize": 32, "contrast": 125, "search": 0 }
    }
  }
  ```
  * Handler copies file to `in/{job_id}/{filename}` with `x-amz-meta-mode="full"`, `x-amz-meta-engine="deshake"`, and `x-amz-meta-params=json_str`.
* **Response (200)**:
  ```json
  {
    "id": "20260924-153500-3c4d",
    "status": "queued",
    "name": "vacation_walk.mp4",
    "source_video_id": "20260924-153000-1a2b",
    "mode": "preview"
  }
  ```

### 4.5 `GET /jobs`
Lists active and completed jobs.
* When `status == "preview_ready"`, includes:
  * `orig_url`: presigned URL to `sample_orig.mp4`
  * `sample_start_s`: start time
  * `sample_duration_s`: duration (5.0s)
  * `previews`: array of `{ id, label, engine, params, url }`
* When `status == "done"`, includes:
  * `download_url`: presigned attachment URL for `stabilized.mp4`
  * `preview_url`: presigned URL for 15s comparison clip `preview.mp4`

---

## 5. Engines & Profiles

### 5.1 Dual Engines

#### Engine 1: `vidstab` (libvidstab)
* Two-pass filter:
  * Pass 1: `vidstabdetect=shakiness={shakiness}:accuracy={accuracy}:stepsize={stepsize}:tripod={tripod}:result={trf}`
  * Pass 2: `vidstabtransform=input={trf}:smoothing={smoothing}:optzoom={optzoom}:zoomspeed={zoomspeed}:maxshift={maxshift}:maxangle={maxangle}:crop={crop}:tripod={tripod}:interpol={interpol}`
* Parameter Boundaries:
  * `shakiness`: int `[1, 10]`
  * `accuracy`: int `[1, 15]`
  * `stepsize`: int `[1, 32]`
  * `optzoom`: int `0, 1, 2`
  * `zoomspeed`: float `[0.01, 1.0]`
  * `smoothing`: int `[0, 100]`
  * `maxshift`: int `[-1, 1000]`
  * `maxangle`: float `[-1.0, 3.14]`
  * `crop`: int `0, 1`
  * `tripod`: int `0, 1`
  * `interpol`: `"bicubic" | "bilinear" | "linear" | "no"`

#### Engine 2: `deshake` (native ffmpeg libavfilter)
* Single-pass filter:
  * Command: `deshake=rx={rx}:ry={ry}:edge={edge}:blocksize={blocksize}:contrast={contrast}:search={search}`
* Parameter Boundaries:
  * `rx`: int `[1, 64]` (maximum horizontal motion search extent)
  * `ry`: int `[1, 64]` (maximum vertical motion search extent)
  * `edge`: `"mirror" | "blank" | "original" | "clamp"`
  * `blocksize`: int in `[4, 8, 16, 32, 64]`
  * `contrast`: int `[1, 255]`
  * `search`: int `0` (exhaustive) or `1` (16x16)
* Benefits:
  * 1-pass execution: requires no detector step, cutting execution time by 50–70%.
  * Native in all standard ffmpeg builds.

### 5.2 Built-in Presets (`presets.json` & `site/presets.js`)
* `handheld`: `engine: "vidstab"`
* `mild`: `engine: "vidstab"`
* `action`: `engine: "vidstab"`
* `tripod`: `engine: "vidstab"`
* `cinematic`: `engine: "vidstab"`
* `fast_deshake`: `engine: "deshake"`:
  ```json
  "fast_deshake": {
    "label": "Fast Deshake (1-Pass)",
    "engine": "deshake",
    "description": "Fast 1-pass stabilization using ffmpeg native deshake filter.",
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

### 5.3 Custom Profile Storage & Export/Import
* **Browser Storage**: Saved in `localStorage["derattler_custom_profiles"]` as a JSON array of profile objects.
* **Export**: Triggered by **Download Profiles** button; creates an in-browser Blob and downloads `derattler-profiles.json`.
* **Import**: Triggered by **Upload Profiles** file picker; parses JSON, verifies schema and engine validation via `validate_profile`, merges into `localStorage`, and updates UI checklists and selectors.

---

## 6. Worker Execution Pipeline (`worker/handler.py` & `worker/sqs_worker.py`)

### 6.1 Slicing & Sampling
* When `mode == "preview"`:
  * Worker probes duration via `probe_duration(src)`.
  * If `sample-start` header is provided and non-empty:
    `start_s = min(max(0.0, float(sample_start)), max(0.0, total_duration - 5.0))`
  * Else:
    `start_s = round(random.uniform(0.0, max(0.0, total_duration - 5.0)), 2)`
  * Worker extracts `sample_orig.mp4` using `extract_sample(src, sample_orig, start_s, 5.0)`.

### 6.2 Multi-Profile Rendering
* For each profile in the job profile list:
  * If `profile["engine"] == "vidstab"`:
    * `_run("preview {id} pass 1 detect", [FFMPEG, "-y", "-i", sample_orig, "-vf", det_filter, "-f", "null", "-"], ...)`
    * `_run("preview {id} pass 2 transform", [FFMPEG, "-y", "-i", sample_orig, "-vf", trf_filter, ...], ...)`
  * If `profile["engine"] == "deshake"`:
    * `_run("preview {id} deshake", [FFMPEG, "-y", "-i", sample_orig, "-vf", deshake_filter, ...], ...)`
* Manifest `preview_manifest.json` is assembled with `sample_start_s`, duration, total video duration, and profiles list.
* Files uploaded to S3: `sample_orig.mp4`, `sample_{id}.mp4` for each profile, `preview_manifest.json`, and empty marker `previews_done`.

### 6.3 Full Stabilization
* When `mode == "full"`:
  * If `engine == "vidstab"`: 3-pass pipeline (detect $\rightarrow$ transform to `stabilized.mp4` $\rightarrow$ 15s side-by-side `preview.mp4`).
  * If `engine == "deshake"`: 2-pass pipeline (deshake to `stabilized.mp4` $\rightarrow$ 15s side-by-side `preview.mp4`).
* Uploads `stabilized.mp4` and `preview.mp4` to `out/{job_id}/`.

---

## 7. Frontend User Interface (`site/index.html`)

### 7.1 Sections & Workflow
1. **Upload Section**:
   * File input accepts `video/*`.
   * Displays detected resolution, duration, and downscale checkbox if 4K.
   * "Upload Video" button uploads to `raw/` with a visual progress bar.
2. **Staged Videos Section**:
   * List of uploaded videos waiting for preview or full pass.
   * Embedded HTML5 player with full playback and timeline scrubbing.
   * Sample Selector:
     * Radio: "Custom start time" vs "Random 5s slice".
     * Button: "Use Current Player Time" (syncs player `currentTime` into start time input).
     * Number input: `Start Time (s)`.
   * Profile Selection:
     * Checkboxes for all built-in profiles and custom profiles.
     * "Select All" / "Clear All" buttons.
   * Actions:
     * "Generate Previews" (calls `POST /jobs` with `mode="preview"`).
     * "Process Full Video Directly" (opens profile picker).
     * "Delete Video" (calls `DELETE /videos/{id}`).
3. **Custom Profile Manager & Fine Tuning**:
   * Engine switcher tab: `[ Vidstab (2-Pass) ]` | `[ Deshake (1-Pass) ]`.
   * Dynamically renders parameter sliders for the active engine.
   * Buttons: `Save As Profile`, `Download Profiles (.json)`, `Upload Profiles (.json)`, `Delete Profile`.
4. **Preview Matrix**:
   * Synchronized side-by-side grid playing `sample_orig.mp4` and each stabilized profile sample in loop.
   * Under each profile tile:
     * `Full Pass`: Starts full video processing using that profile.
     * `Customize`: Loads profile parameters into the Fine Tuning panel.
5. **Completed Jobs Section**:
   * Download button for `stabilized.mp4`.
   * Side-by-side 15s preview player.
   * Elapsed time and compute cost badges.

---

## 8. Verification & Testing Plan

### 8.1 Automated Unit Tests
* **API (`web/test_web.py`)**:
  * `test_create_staged_video_presigned_post`
  * `test_list_staged_videos`
  * `test_delete_staged_video`
  * `test_create_preview_job_with_start_time_and_profiles`
  * `test_create_full_job_with_deshake_engine`
  * `test_validate_profile_vidstab_and_deshake`
* **Worker (`worker/test_worker.py` & `worker/test_sqs_worker.py`)**:
  * `test_build_deshake_filter_formatting`
  * `test_generate_previews_with_explicit_start_time`
  * `test_generate_previews_with_mixed_engines`
  * `test_full_stabilization_with_deshake_engine`
  * `test_preview_manifest_schema`

### 8.2 End-to-End Local Testing
* Verify upload without triggering worker.
* Scrub video, set start time, and verify preview generation.
* Test custom profile creation, JSON download, and JSON upload roundtrip.
* Run full pass from preview tile and download output.
