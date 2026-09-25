import json, os, sys, unittest
from unittest.mock import MagicMock

# Add derattler root and packages to path
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT_DIR, "web"))
sys.path.insert(0, os.path.join(ROOT_DIR, "worker"))

import importlib.util

# Helper to import handler from a path
def import_from_path(module_name, file_path):
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

if "boto3" not in sys.modules:
    try:
        import boto3
    except ImportError:
        mock_boto = MagicMock()
        sys.modules["boto3"] = mock_boto
        sys.modules["botocore"] = mock_boto
        sys.modules["botocore.config"] = mock_boto.config

if "botocore" not in sys.modules:
    try:
        import botocore
    except ImportError:
        mock_boto = MagicMock()
        sys.modules["botocore"] = mock_boto
        sys.modules["botocore.config"] = mock_boto.config

os.environ.setdefault("BUCKET", "test-bucket")
os.environ.setdefault("APP_TOKEN", "test-token")

worker_handler = import_from_path("worker_handler", os.path.join(ROOT_DIR, "worker", "handler.py"))
web_handler = import_from_path("web_handler", os.path.join(ROOT_DIR, "web", "handler.py"))


class PresetsTest(unittest.TestCase):
    def test_load_presets_from_json(self):
        self.assertTrue(hasattr(worker_handler, "load_presets"), "worker_handler must have load_presets")
        presets = worker_handler.load_presets()
        self.assertIsInstance(presets, dict)
        self.assertIn("handheld", presets)
        self.assertIn("mild", presets)
        self.assertIn("action", presets)
        self.assertIn("tripod", presets)
        self.assertIn("cinematic", presets)

        # Check testing variations
        self.assertIn("test_subtle_smooth", presets)
        self.assertIn("test_ultra_smooth", presets)
        self.assertIn("test_adaptive_fast", presets)
        self.assertIn("test_adaptive_gentle", presets)
        self.assertIn("test_high_accuracy", presets)
        self.assertIn("test_tripod_tight", presets)
        self.assertIn("test_no_zoom_wide", presets)

        # Verify each preset structure
        for key, p in presets.items():
            self.assertIn("label", p, f"Preset {key} missing 'label'")
            self.assertIn("description", p, f"Preset {key} missing 'description'")
            self.assertIn("category", p, f"Preset {key} missing 'category'")
            self.assertIn(p["category"], ("production", "testing"), f"Preset {key} has invalid category")
            # Check engine
            self.assertIn("engine", p, f"Preset {key} missing 'engine'")
            self.assertIn(p["engine"], ("vidstab", "deshake"), f"Preset {key} has invalid engine")
            if p["engine"] == "vidstab":
                validated = web_handler.validate_vidstab(p["params"])
                self.assertIsInstance(validated, dict)

    def test_presets_have_engine_and_fast_deshake_exists(self):
        presets = worker_handler.load_presets()
        self.assertIn("fast_deshake", presets)
        self.assertEqual(presets["fast_deshake"]["engine"], "deshake")
        self.assertEqual(presets["fast_deshake"]["params"]["edge"], "mirror")
        for key, p in presets.items():
            self.assertIn("engine", p, f"preset {key} missing engine")
            self.assertIn(p["engine"], ("vidstab", "deshake"))

    def test_all_presets_build_valid_filters(self):
        presets = worker_handler.load_presets()
        for key, p in presets.items():
            if p.get("engine") == "deshake":
                continue
            det, trf = worker_handler.build_vidstab_filters("sample.trf", p["params"])
            self.assertTrue(det.startswith("vidstabdetect="), f"Invalid det filter for {key}: {det}")
            self.assertTrue(trf.startswith("vidstabtransform="), f"Invalid trf filter for {key}: {trf}")
            self.assertIn("sample.trf", det)
            self.assertIn("sample.trf", trf)

    def test_presets_js_exists_and_matches_json(self):
        js_path = os.path.join(ROOT_DIR, "site", "presets.js")
        self.assertTrue(os.path.exists(js_path), f"presets.js does not exist at {js_path}")
        with open(js_path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("window.PRESETS", content)
        # Verify it contains keys from presets.json
        presets = worker_handler.load_presets()
        for key in presets:
            self.assertIn(f'"{key}"', content)

    def test_web_handler_load_presets_and_routes(self):
        self.assertTrue(hasattr(web_handler, "load_presets"), "web_handler must have load_presets")
        presets = web_handler.load_presets()
        self.assertIn("handheld", presets)
        self.assertIn("test_subtle_smooth", presets)

        # Test GET /presets (unauthenticated public or token authenticated)
        event_presets = {"requestContext": {"http": {"method": "GET"}}, "rawPath": "/presets", "headers": {}}
        res_presets = web_handler.handler(event_presets, None)
        self.assertEqual(res_presets["statusCode"], 200)
        data = json.loads(res_presets["body"])
        self.assertIn("handheld", data)
        self.assertIn("test_ultra_smooth", data)

    def test_benchmark_script_execution_and_html_generation(self):
        import tempfile, subprocess
        from scripts.benchmark_presets import process_preset, generate_html_viewer, load_presets

        d = tempfile.mkdtemp()
        src = os.path.join(d, "shaky.mp4")
        ffmpeg_bin = os.environ.get("FFMPEG", "ffmpeg")

        # Generate a 1.5s synthetic shaky clip
        subprocess.run([
            ffmpeg_bin, "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=1.5",
            "-vf", "crop=280:200:20+15*sin(n/2):20+10*cos(n/3)", "-pix_fmt", "yuv420p", src
        ], check=True, capture_output=True)

        presets = load_presets()
        results = []
        for pid in ("handheld", "test_subtle_smooth"):
            res = process_preset(src, pid, presets[pid], d, downscale=False)
            results.append(res)
            self.assertTrue(os.path.exists(os.path.join(d, res["stabilized_file"])))
            self.assertTrue(os.path.exists(os.path.join(d, res["comparison_file"])))
            self.assertGreater(res["stabilized_size_mb"], 0)
            self.assertGreater(res["comparison_size_mb"], 0)

        html_file = generate_html_viewer(results, d)
        self.assertTrue(os.path.exists(html_file))
        with open(html_file, "r", encoding="utf-8") as f:
            html = f.read()
        self.assertIn("derattler - Vidstab Configuration Benchmark", html)
        self.assertIn("handheld", html)
        self.assertIn("test_subtle_smooth", html)

    def test_parallel_benchmark_execution(self):
        import tempfile, subprocess
        from scripts.benchmark_presets import run_benchmark

        d = tempfile.mkdtemp()
        src1 = os.path.join(d, "shaky1.mp4")
        src2 = os.path.join(d, "shaky2.mp4")
        ffmpeg_bin = os.environ.get("FFMPEG", "ffmpeg")

        for s in (src1, src2):
            subprocess.run([
                ffmpeg_bin, "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=1.0",
                "-vf", "crop=280:200:20+15*sin(n/2):20+10*cos(n/3)", "-pix_fmt", "yuv420p", s
            ], check=True, capture_output=True)

        results = run_benchmark(
            inputs=[src1, src2],
            preset_ids=["handheld", "mild"],
            out_dir=d,
            duration=1.0,
            downscale=False,
            workers=2
        )
        self.assertEqual(len(results), 4)
        for r in results:
            self.assertTrue(os.path.exists(os.path.join(d, r["stabilized_file"])))
            self.assertTrue(os.path.exists(os.path.join(d, r["comparison_file"])))
        self.assertTrue(os.path.exists(os.path.join(d, "benchmark_results.json")))
        self.assertTrue(os.path.exists(os.path.join(d, "comparison_viewer.html")))

    def test_infra_cloudfront_routes_all_api_endpoints(self):
        main_tf_path = os.path.join(ROOT_DIR, "infra", "main.tf")
        with open(main_tf_path, "r", encoding="utf-8") as f:
            content = f.read()

        # CloudFront must route all web API endpoints to lambda-web-api so browser doesn't hit S3 403
        for endpoint in ("/jobs*", "/videos*", "/presets"):
            self.assertIn(
                f'path_pattern             = "{endpoint}"',
                content,
                f"Missing CloudFront ordered_cache_behavior for {endpoint} in infra/main.tf"
            )


if __name__ == "__main__":
    unittest.main()
