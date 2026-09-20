#!/usr/bin/env python3
"""
benchmark_presets.py - Apply vidstab configurations to video segments and produce
labeled side-by-side comparison videos and an interactive HTML report.
"""
import argparse, concurrent.futures, glob, json, os, subprocess, sys, threading, time

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PRINT_LOCK = threading.Lock()


def _log_thread(msg):
    with _PRINT_LOCK:
        print(msg, flush=True)
FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
PRESETS_FILE = os.path.join(ROOT_DIR, "presets.json")


def load_presets():
    with open(PRESETS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def run_cmd(cmd, description=""):
    t0 = time.monotonic()
    p = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    elapsed = time.monotonic() - t0
    if p.returncode != 0:
        raise RuntimeError(f"{description} failed (rc={p.returncode}):\n{p.stderr[-2000:]}")
    return elapsed


def process_preset(input_file, preset_id, preset_data, out_dir, duration=None, downscale=True):
    base_name = os.path.splitext(os.path.basename(input_file))[0]
    trf_file = os.path.join(out_dir, f"{base_name}_{preset_id}.trf")
    stab_file = os.path.join(out_dir, f"{base_name}_{preset_id}_stabilized.mp4")
    comp_file = os.path.join(out_dir, f"{base_name}_{preset_id}_comparison.mp4")

    p = preset_data["params"]
    shakiness = p["shakiness"]
    accuracy = p["accuracy"]
    stepsize = p["stepsize"]
    tripod = p["tripod"]
    smoothing = 0 if tripod == 1 else p["smoothing"]
    optzoom = p["optzoom"]
    zoomspeed = p.get("zoomspeed", 0.25)
    maxshift = p.get("maxshift", -1)
    maxangle = p.get("maxangle", -1.0)
    crop = p.get("crop", 0)
    interpol = p.get("interpol", "bicubic")

    # Pass 1 filter: scale to 1080p if downscale to make motion search efficient
    det_scale = "scale=-2:1080," if downscale else ""
    det_filter = f"{det_scale}vidstabdetect=shakiness={shakiness}:accuracy={accuracy}:stepsize={stepsize}:tripod={tripod}:result={trf_file}"

    # Pass 2 filter
    trf_parts = [
        f"input={trf_file}",
        f"smoothing={smoothing}",
        f"optzoom={optzoom}",
    ]
    if optzoom == 2:
        trf_parts.append(f"zoomspeed={zoomspeed}")
    if maxshift >= 0:
        trf_parts.append(f"maxshift={maxshift}")
    if maxangle >= 0:
        trf_parts.append(f"maxangle={maxangle}")
    trf_parts.append(f"crop={crop}")
    if tripod == 1:
        trf_parts.append("tripod=1")
    trf_parts.append(f"interpol={interpol}")

    trf_scale = "scale=-2:1080," if downscale else ""
    trf_filter = f"{trf_scale}vidstabtransform={':'.join(trf_parts)},unsharp=5:5:0.8:3:3:0.4"

    dur_args = ["-t", str(duration)] if duration else []

    # 1. Detect Pass
    cmd_det = [
        FFMPEG, "-y", *dur_args, "-i", input_file,
        "-vf", det_filter,
        "-f", "null", "-"
    ]
    t_det = run_cmd(cmd_det, f"Detect pass for {preset_id}")

    # 2. Transform Pass
    cmd_trf = [
        FFMPEG, "-y", *dur_args, "-i", input_file,
        "-vf", trf_filter,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-movflags", "+faststart", stab_file
    ]
    t_trf = run_cmd(cmd_trf, f"Transform pass for {preset_id}")

    # 3. Labeled Side-by-Side Comparison Pass
    # Clean text label for display
    label_txt = f"{preset_data.get('label', preset_id)} (s={smoothing}, z={optzoom})"
    # Escape colon and single quotes in text for drawtext
    escaped_label = label_txt.replace(":", "\\:").replace("'", "\\'")

    comp_filter = (
        f"[0:v]scale=-2:720,setsar=1,"
        f"drawtext=text='ORIGINAL':fontcolor=white:fontsize=22:x=20:y=20:box=1:boxcolor=black@0.65[orig];"
        f"[1:v]scale=-2:720,setsar=1,"
        f"drawtext=text='{escaped_label}':fontcolor=white:fontsize=22:x=20:y=20:box=1:boxcolor=black@0.65[stab];"
        f"[orig][stab]hstack"
    )

    cmd_comp = [
        FFMPEG, "-y", *dur_args, "-i", input_file, "-i", stab_file,
        "-filter_complex", comp_filter,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-movflags", "+faststart", comp_file
    ]
    t_comp = run_cmd(cmd_comp, f"Comparison pass for {preset_id}")

    # Clean up intermediate trf file
    if os.path.exists(trf_file):
        try:
            os.remove(trf_file)
        except OSError:
            pass

    stab_size = os.path.getsize(stab_file) if os.path.exists(stab_file) else 0
    comp_size = os.path.getsize(comp_file) if os.path.exists(comp_file) else 0

    return {
        "segment": base_name,
        "preset_id": preset_id,
        "label": preset_data.get("label", preset_id),
        "category": preset_data.get("category", "production"),
        "description": preset_data.get("description", ""),
        "params": p,
        "time_detect_s": round(t_det, 2),
        "time_transform_s": round(t_trf, 2),
        "time_comparison_s": round(t_comp, 2),
        "total_time_s": round(t_det + t_trf + t_comp, 2),
        "stabilized_file": os.path.relpath(stab_file, out_dir),
        "comparison_file": os.path.relpath(comp_file, out_dir),
        "stabilized_size_mb": round(stab_size / 1e6, 2),
        "comparison_size_mb": round(comp_size / 1e6, 2),
    }


def generate_html_viewer(results, out_dir):
    html_file = os.path.join(out_dir, "comparison_viewer.html")
    results_json = json.dumps(results, indent=2)

    html_content = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>derattler - Vidstab Configuration Benchmark & Comparison</title>
  <style>
    :root {{
      --bg: #0f1117;
      --card-bg: #1a1d27;
      --text: #e6e8ee;
      --muted: #8b92a5;
      --accent: #4f8cff;
      --accent-hover: #3a75e6;
      --border: #2a2e3d;
      --tag-prod: #234d31;
      --tag-prod-text: #73e696;
      --tag-test: #4a3410;
      --tag-test-text: #f0b043;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      margin: 0; padding: 2rem;
      background: var(--bg); color: var(--text);
      line-height: 1.5;
    }}
    .container {{ max-width: 1200px; margin: 0 auto; }}
    header {{ margin-bottom: 2rem; border-bottom: 1px solid var(--border); padding-bottom: 1rem; }}
    h1 {{ margin: 0 0 .4rem; font-size: 1.8rem; font-weight: 600; }}
    p.subtitle {{ margin: 0; color: var(--muted); font-size: 0.95rem; }}
    
    .selectors-row {{
      display: flex; gap: 1rem; flex-wrap: wrap; align-items: center;
      background: var(--card-bg); padding: 1rem; border-radius: 8px; border: 1px solid var(--border);
      margin-bottom: 1.5rem;
    }}
    .selector-group {{ display: flex; flex-direction: column; gap: 0.3rem; }}
    .selector-group label {{ font-size: 0.8rem; text-transform: uppercase; color: var(--muted); letter-spacing: 0.05em; font-weight: 600; }}
    select {{
      background: #252a38; color: #fff; border: 1px solid var(--border);
      padding: 0.5rem 0.8rem; border-radius: 6px; font-size: 0.95rem; cursor: pointer; outline: none;
    }}
    select:focus {{ border-color: var(--accent); }}

    .preview-card {{
      background: var(--card-bg); border: 1px solid var(--border); border-radius: 8px;
      padding: 1.2rem; margin-bottom: 1.5rem;
    }}
    .video-wrap {{ position: relative; width: 100%; border-radius: 6px; overflow: hidden; background: #000; }}
    video {{ width: 100%; max-height: 600px; display: block; }}

    .preset-info {{
      margin-top: 1rem; display: grid; grid-template-columns: 2fr 1fr; gap: 1.5rem;
    }}
    @media(max-width: 768px) {{ .preset-info {{ grid-template-columns: 1fr; }} }}
    .info-title {{ font-size: 1.2rem; font-weight: 600; margin-bottom: 0.3rem; display: flex; align-items: center; gap: 0.6rem; }}
    .tag {{ font-size: 0.75rem; padding: 0.15rem 0.6rem; border-radius: 1rem; text-transform: uppercase; font-weight: 700; }}
    .tag-production {{ background: var(--tag-prod); color: var(--tag-prod-text); }}
    .tag-testing {{ background: var(--tag-test); color: var(--tag-test-text); }}
    .info-desc {{ color: var(--muted); font-size: 0.9rem; margin-bottom: 0.8rem; }}

    .params-table, .metrics-table {{
      width: 100%; border-collapse: collapse; font-size: 0.85rem;
    }}
    .params-table th, .params-table td, .metrics-table th, .metrics-table td {{
      padding: 0.4rem 0.6rem; text-align: left; border-bottom: 1px solid var(--border);
    }}
    .params-table th, .metrics-table th {{ color: var(--muted); font-weight: 500; }}
    .params-table td {{ font-family: monospace; }}

    .section-title {{ font-size: 1.2rem; font-weight: 600; margin: 2rem 0 1rem; }}
    .all-results-card {{
      background: var(--card-bg); border: 1px solid var(--border); border-radius: 8px; overflow-x: auto;
    }}
    .matrix-table {{ width: 100%; border-collapse: collapse; font-size: 0.85rem; }}
    .matrix-table th, .matrix-table td {{ padding: 0.6rem 0.8rem; text-align: left; border-bottom: 1px solid var(--border); }}
    .matrix-table th {{ background: #222634; color: var(--muted); font-weight: 600; }}
    .matrix-table tr:hover td {{ background: #232837; cursor: pointer; }}
    .matrix-table .num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  </style>
</head>
<body>
<div class="container">
  <header>
    <h1>derattler - Vidstab Configuration Benchmark & Matrix</h1>
    <p class="subtitle">Side-by-side comparison of best-practice FFmpeg & vidstab parameter presets across representative 20s test segments.</p>
  </header>

  <div class="selectors-row">
    <div class="selector-group">
      <label for="segSelect">Video Segment</label>
      <select id="segSelect"></select>
    </div>
    <div class="selector-group">
      <label for="presetSelect">Configuration Preset</label>
      <select id="presetSelect"></select>
    </div>
  </div>

  <div class="preview-card">
    <div class="video-wrap">
      <video id="player" controls autoplay loop playsinline></video>
    </div>
    <div class="preset-info">
      <div>
        <div class="info-title">
          <span id="presetTitle">Preset Name</span>
          <span id="presetBadge" class="tag"></span>
        </div>
        <div id="presetDesc" class="info-desc"></div>
        <table class="params-table" id="paramsTable">
          <thead><tr><th>Parameter</th><th>Value</th><th>Meaning</th></tr></thead>
          <tbody id="paramsBody"></tbody>
        </table>
      </div>
      <div>
        <h4 style="margin: 0 0 0.5rem; color: var(--muted); font-size: 0.85rem; text-transform: uppercase;">Benchmark Performance</h4>
        <table class="metrics-table">
          <tr><th>Pass 1 (Motion Detection)</th><td id="mDetect" class="num">-</td></tr>
          <tr><th>Pass 2 (Transform + Encode)</th><td id="mTrans" class="num">-</td></tr>
          <tr><th>Comparison Render</th><td id="mComp" class="num">-</td></tr>
          <tr><th>Total Processing Time</th><td id="mTotal" class="num" style="font-weight: 600; color: #fff;">-</td></tr>
          <tr><th>Stabilized Size</th><td id="mStabSize" class="num">-</td></tr>
        </table>
      </div>
    </div>
  </div>

  <div class="section-title">All Configuration Runs Matrix</div>
  <div class="all-results-card">
    <table class="matrix-table" id="matrixTable">
      <thead>
        <tr>
          <th>Segment</th>
          <th>Preset</th>
          <th>Category</th>
          <th class="num">Shakiness</th>
          <th class="num">Accuracy</th>
          <th class="num">Smoothing</th>
          <th>Zoom Mode</th>
          <th class="num">Total Time</th>
          <th class="num">Output Size</th>
        </tr>
      </thead>
      <tbody id="matrixBody"></tbody>
    </table>
  </div>
</div>

<script>
const DATA = {results_json};

const PARAM_DESCRIPTIONS = {{
  shakiness: "Search area radius for shaking (1-10)",
  accuracy: "Motion vector accuracy & block size (1-15)",
  stepsize: "Search grid stepsize (smaller = finer grid)",
  optzoom: "0=no zoom, 1=static zoom, 2=adaptive dynamic zoom",
  zoomspeed: "Speed of adaptive zoom frame adjustments",
  smoothing: "Number of frames for lowpass motion trajectory",
  maxshift: "Max pixels translation correction limit (-1=unlimited)",
  maxangle: "Max radians rotation correction limit (-1=unlimited)",
  crop: "0=keep borders, 1=crop borders with black padding",
  tripod: "1=virtual tripod fixed reference, 0=smoothing trajectory",
  interpol: "Interpolation filter (bicubic, bilinear, linear, no)"
}};

const segSelect = document.getElementById('segSelect');
const presetSelect = document.getElementById('presetSelect');
const player = document.getElementById('player');
const presetTitle = document.getElementById('presetTitle');
const presetBadge = document.getElementById('presetBadge');
const presetDesc = document.getElementById('presetDesc');
const paramsBody = document.getElementById('paramsBody');
const matrixBody = document.getElementById('matrixBody');

// Unique segments and presets
const segments = [...new Set(DATA.map(d => d.segment))];
const presets = [...new Set(DATA.map(d => d.preset_id))];

segments.forEach(s => {{
  const opt = document.createElement('option');
  opt.value = s; opt.textContent = s;
  segSelect.appendChild(opt);
}});

presets.forEach(pid => {{
  const item = DATA.find(d => d.preset_id === pid);
  const opt = document.createElement('option');
  opt.value = pid;
  opt.textContent = (item ? item.label : pid);
  presetSelect.appendChild(opt);
}});

function renderCurrent() {{
  const curSeg = segSelect.value;
  const curPreset = presetSelect.value;
  const item = DATA.find(d => d.segment === curSeg && d.preset_id === curPreset) || DATA[0];
  if (!item) return;

  player.src = item.comparison_file;
  presetTitle.textContent = item.label;
  presetBadge.textContent = item.category;
  presetBadge.className = 'tag tag-' + item.category;
  presetDesc.textContent = item.description;

  // Render params table
  paramsBody.innerHTML = '';
  for (const [k, v] of Object.entries(item.params)) {{
    const row = document.createElement('tr');
    row.innerHTML = `<td><strong>${{k}}</strong></td><td>${{v}}</td><td style="color:var(--muted)">${{PARAM_DESCRIPTIONS[k] || ''}}</td>`;
    paramsBody.appendChild(row);
  }}

  // Metrics
  document.getElementById('mDetect').textContent = item.time_detect_s + ' s';
  document.getElementById('mTrans').textContent = item.time_transform_s + ' s';
  document.getElementById('mComp').textContent = item.time_comparison_s + ' s';
  document.getElementById('mTotal').textContent = item.total_time_s + ' s';
  document.getElementById('mStabSize').textContent = item.stabilized_size_mb + ' MB';
}}

function renderMatrix() {{
  matrixBody.innerHTML = '';
  DATA.forEach(item => {{
    const tr = document.createElement('tr');
    const zoomText = item.params.optzoom === 2 ? `Adaptive (${{item.params.zoomspeed}})` : (item.params.optzoom === 1 ? 'Static' : 'None');
    tr.innerHTML = `
      <td>${{item.segment}}</td>
      <td><strong>${{item.label}}</strong></td>
      <td><span class="tag tag-${{item.category}}">${{item.category}}</span></td>
      <td class="num">${{item.params.shakiness}}</td>
      <td class="num">${{item.params.accuracy}}</td>
      <td class="num">${{item.params.smoothing}}</td>
      <td>${{zoomText}}</td>
      <td class="num">${{item.total_time_s}} s</td>
      <td class="num">${{item.stabilized_size_mb}} MB</td>
    `;
    tr.onclick = () => {{
      segSelect.value = item.segment;
      presetSelect.value = item.preset_id;
      renderCurrent();
      window.scrollTo({{ top: 0, behavior: 'smooth' }});
    }};
    matrixBody.appendChild(tr);
  }});
}}

segSelect.onchange = renderCurrent;
presetSelect.onchange = renderCurrent;

renderCurrent();
renderMatrix();
</script>
</body>
</html>
"""
    with open(html_file, "w", encoding="utf-8") as f:
        f.write(html_content)
    return html_file


def run_benchmark(inputs, preset_ids=None, out_dir=None, duration=None, downscale=True, workers=None):
    if out_dir is None:
        out_dir = os.path.join(ROOT_DIR, "tests", "comparisons")
    os.makedirs(out_dir, exist_ok=True)
    all_presets = load_presets()
    if not preset_ids:
        preset_ids = list(all_presets.keys())

    if workers is None:
        workers = min(4, os.cpu_count() or 1)
    workers = max(1, int(workers))

    tasks = []
    for inp in inputs:
        for pid in preset_ids:
            tasks.append((inp, pid, all_presets[pid]))

    total_runs = len(tasks)
    _log_thread(f"Starting benchmark: {len(inputs)} segment(s) x {len(preset_ids)} preset(s) = {total_runs} combinations using {workers} parallel worker(s).")

    completed_count = 0
    t_start = time.monotonic()

    def _worker_task(item):
        nonlocal completed_count
        inp, pid, p_data = item
        base = os.path.basename(inp)
        _log_thread(f" [->] Starting {base} with {p_data.get('label', pid)}...")
        res = process_preset(inp, pid, p_data, out_dir, duration=duration, downscale=downscale)
        with _PRINT_LOCK:
            completed_count += 1
            cur = completed_count
        _log_thread(f" [{cur}/{total_runs}] Done {base} with {p_data.get('label', pid)} in {res['total_time_s']}s (detect: {res['time_detect_s']}s, transform: {res['time_transform_s']}s, comp: {res['time_comparison_s']}s)")
        return res

    results_map = {}
    if workers > 1 and len(tasks) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            future_to_task = {executor.submit(_worker_task, task): task for task in tasks}
            for future in concurrent.futures.as_completed(future_to_task):
                task = future_to_task[future]
                res = future.result()
                results_map[(task[0], task[1])] = res
    else:
        for task in tasks:
            res = _worker_task(task)
            results_map[(task[0], task[1])] = res

    # Keep deterministic order matching input task sequence
    results = [results_map[(t[0], t[1])] for t in tasks]

    # Save results JSON
    results_path = os.path.join(out_dir, "benchmark_results.json")
    with open(results_path, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)

    # Generate HTML viewer
    html_path = generate_html_viewer(results, out_dir)
    elapsed_total = round(time.monotonic() - t_start, 1)

    _log_thread(f"\n=======================================================")
    _log_thread(f"Benchmark finished in {elapsed_total} s across {workers} parallel worker(s).")
    _log_thread(f"Results JSON: {results_path}")
    _log_thread(f"Interactive HTML Comparison Viewer: {html_path}")
    _log_thread(f"=======================================================")

    return results


def main():
    parser = argparse.ArgumentParser(description="Run vidstab presets benchmark on segments.")
    parser.add_argument("--inputs", nargs="+", help="Input video files (defaults to representative 003 segments)")
    parser.add_argument("--presets", nargs="+", help="Specific preset IDs to benchmark (default: all)")
    parser.add_argument("--duration", type=float, default=None, help="Limit to N seconds per clip (default: full segment)")
    parser.add_argument("--out-dir", default=os.path.join(ROOT_DIR, "tests", "comparisons"), help="Output directory")
    parser.add_argument("--no-downscale", action="store_true", help="Disable 1080p downscaling (warning: raw 4K is extremely slow)")
    parser.add_argument("--workers", "-w", type=int, default=min(4, os.cpu_count() or 1), help="Number of parallel encoding workers (default: min(4, CPU cores))")
    args = parser.parse_args()

    all_presets = load_presets()

    raw_inputs = args.inputs
    inputs = []
    if raw_inputs:
        for item in raw_inputs:
            if os.path.exists(item) and os.path.isfile(item):
                inputs.append(item)
            else:
                clean_name = os.path.basename(item)
                pattern = item if "*" in item else f"*{clean_name}*"
                matches = glob.glob(item) or glob.glob(os.path.join("tests", pattern)) or glob.glob(os.path.join(ROOT_DIR, "tests", pattern))
                matches = [m for m in matches if m.lower().endswith((".mp4", ".mov", ".mkv")) and os.path.isfile(m)]
                if matches:
                    inputs.extend(matches)

    # Deduplicate while preserving order
    seen = set()
    inputs = [x for x in inputs if not (x in seen or seen.add(x))]

    if not inputs:
        if raw_inputs:
            print(f"Warning: Specified input pattern(s) {raw_inputs} didn't match any files. Scanning tests/ directory...", file=sys.stderr)
        candidates = glob.glob("tests/*.mp4") or glob.glob(os.path.join(ROOT_DIR, "tests", "*.mp4"))
        inputs = sorted(set(candidates))

    if not inputs:
        print("Error: No test video files found in tests/ directory.", file=sys.stderr)
        sys.exit(1)

    target_preset_ids = args.presets or list(all_presets.keys())
    if target_preset_ids == ["all"]:
        target_preset_ids = list(all_presets.keys())
    target_preset_ids = ["handheld" if p == "default" else p for p in target_preset_ids]
    for pid in target_preset_ids:
        if pid not in all_presets:
            print(f"Error: preset '{pid}' not in presets.json", file=sys.stderr)
            sys.exit(1)

    run_benchmark(
        inputs=inputs,
        preset_ids=target_preset_ids,
        out_dir=args.out_dir,
        duration=args.duration,
        downscale=not args.no_downscale,
        workers=args.workers
    )


if __name__ == "__main__":
    main()
