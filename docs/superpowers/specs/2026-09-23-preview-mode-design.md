# Preview Mode & Profile Re-Application Design Specification

## Overview
This specification details the addition of **Preview Mode** and **Profile Re-Application** to `derattler`.

- **Preview Mode**: Instead of processing an entire video immediately, users can upload a video and extract a random 5-second sample to evaluate selected stabilization profiles side-by-side. The user can visually compare the original shaky clip against multiple profiles (e.g. Handheld, Mild, Action, Tripod, Cinematic) and initiate a full pass on the chosen profile.
- **Profile Re-Application**: Users can re-apply a profile (with standard or customized settings) to any previously uploaded video in S3 without re-uploading the file.

---

## 1. Storage & Data Model

### S3 Object Conventions
All jobs maintain the existing prefix convention:
- Uploads / Sources: `in/{job_id}/{filename}` (retained for 7 days via S3 lifecycle rules).
- Outputs: `out/{job_id}/...`

### Metadata on `in/{job_id}/{filename}`
- `x-amz-meta-mode`: `"preview"` or `"full"` (default: `"full"`).
- `x-amz-meta-profiles`: Comma-separated list of profile IDs to evaluate (e.g. `"handheld,mild,action"`). Required if `mode == "preview"`.
- `x-amz-meta-vidstab`: JSON string of validated vidstab parameters (for full passes).
- `x-amz-meta-downscale`: `"1080p"` (optional).
- `x-amz-meta-source-job`: ID of the source job if created from an existing file (optional).

### Output Artifacts in `out/{job_id}/`

#### For Full Passes (`mode == "full"`)
- `started`, `heartbeat`
- `stabilized.mp4`: Full stabilized video.
- `preview.mp4`: 15-second side-by-side (original | stabilized) comparison.
- `meta_{dur}s_{w}x{h}{_ds}`: Resolution and duration metadata.
- `error.txt`: Error log if failed.

#### For Preview Passes (`mode == "preview"`)
- `started`, `heartbeat`
- `sample_orig.mp4`: 5-second clip of the original video starting at a random offset.
- `sample_{profile_id}.mp4`: 5-second stabilized video for each tested profile.
- `preview_manifest.json`: JSON payload documenting:
  ```json
  {
    "sample_start_s": 14.5,
    "sample_duration_s": 5.0,
    "profiles": [
      {
        "id": "handheld",
        "label": "Handheld (Balanced)",
        "params": { ... }
      }
    ]
  }
  ```
- `previews_done`: Marker file indicating preview processing completed.
- `error.txt`: Error log if failed.

---

## 2. API Endpoints (`web/handler.py`)

### `POST /jobs`
Handles two modes of creation:

1. **Initial Upload (with or without preview mode)**:
   - Body:
     ```json
     {
       "filename": "my_video.mp4",
       "mode": "preview",
       "profiles": ["handheld", "mild", "action"],
       "downscale": false,
       "duration": 60,
       "width": 1920,
       "height": 1080
     }
     ```
   - Logic: Generates `job_id`, pre-signs S3 upload POST policy with `x-amz-meta-mode` and `x-amz-meta-profiles` in fields/conditions.

2. **Re-Apply to Existing File**:
   - Body:
     ```json
     {
       "source_job_id": "20260923-120000-abcd",
       "mode": "full",
       "vidstab": { ... },
       "downscale": false
     }
     ```
   - Logic:
     - Finds the original object under `in/{source_job_id}/`.
     - Generates a new `job_id`.
     - Calls `s3.copy_object` to copy the source file into `in/{job_id}/{filename}` with updated metadata.
     - S3 ObjectCreated triggers the worker Lambda, which enqueues to SQS and ensures worker capacity.
     - Returns `{"id": job_id, "status": "queued", "name": filename, "source_job_id": source_job_id}`.

### `GET /jobs`
Derived job status list:
- If `out/{id}/previews_done` exists: `status = "preview_ready"`.
  - Body contains presigned URLs:
    - `orig_url`: presigned URL to `sample_orig.mp4`.
    - `previews`: list of `{ "id": profile_id, "label": label, "url": presigned_url, "params": params }`.
    - `sample_start_s`: start offset of the 5s sample.
- If `out/{id}/stabilized.mp4` exists: `status = "done"`.
- If `out/{id}/error.txt` exists: `status = "failed"`.
- If `out/{id}/started` or `out/{id}/heartbeat`: `status = "processing"`.
- Otherwise: `status = "queued"`.

---

## 3. Worker Processing Pipeline (`worker/handler.py`, `worker/sqs_worker.py`)

1. **Metadata Inspection**:
   - Reads `mode` and `profiles` from S3 object metadata.
2. **Preview Generation**:
   - If `mode == "preview"`:
     - Probes video duration using `ffprobe` (or `ffmpeg -i`).
     - Computes start offset:
       If duration $> 5$s, $ss = \text{random.uniform}(0, \text{duration} - 5.0)$, else $ss = 0.0$.
     - Cuts `sample_orig.mp4` (5 seconds, keyframe-aligned):
       `ffmpeg -y -ss {ss} -t 5 -i {src} -c:v libx264 -preset veryfast -crf 20 -c:a aac -movflags +faststart sample_orig.mp4`
     - For each profile in `profiles`:
       - Run pass 1: `vidstabdetect` on `sample_orig.mp4` -> `sample_{profile}.trf`.
       - Run pass 2: `vidstabtransform` on `sample_orig.mp4` -> `sample_{profile}.mp4`.
     - Generate `preview_manifest.json`.
     - Upload `sample_orig.mp4`, `sample_*.mp4`, `preview_manifest.json`, and `previews_done` to `out/{job_id}/`.
3. **Full Pass**:
   - If `mode == "full"`: retains existing two-pass full stabilization + 15s preview logic.

---

## 4. Frontend UI & UX (`site/index.html`)

1. **Upload Card**:
   - Adds `[x] Preview Mode (test 5s sample first)` toggle.
   - Shows profile checkboxes (`Handheld`, `Mild`, `Heavy Action`, `Virtual Tripod`, `Cinematic Float`).
   - Button text switches between `Stabilize` and `Generate 5s Previews`.
2. **Preview Results Card**:
   - Status badge: `preview ready`.
   - Displays offset info: e.g. `Sample: 00:15 - 00:20`.
   - Grid layout showing the original 5s clip and each profile's stabilized 5s clip.
   - Playback synchronization: videos play/loop muted in sync.
   - Per-profile actions:
     - **Start Full Pass**: Directly sends `POST /jobs` referencing `source_job_id`.
     - **Customize Settings**: Populates the Advanced Settings accordion with the profile's parameters and activates "Editing Existing File" mode.
3. **Re-Applying to Any File**:
   - Full job cards include a **"Re-run / Adjust"** button.
   - Clicking it scrolls to the top form in "Editing Existing File" mode (banner displaying target filename and source job ID).
   - Clicking **"Re-Stabilize Existing File"** posts with `source_job_id` and custom vidstab parameters without re-uploading.
