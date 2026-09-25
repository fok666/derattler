import datetime as dt, json, os, sys, unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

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

os.environ.update(BUCKET="test-bucket", APP_TOKEN="secret", AWS_DEFAULT_REGION="eu-west-1",
                  AWS_ACCESS_KEY_ID="AKIATEST", AWS_SECRET_ACCESS_KEY="testsecret")
import handler  # noqa: E402  (needs env above)


def _mock_presigned_post(bucket, key, Fields=None, Conditions=None, ExpiresIn=3600):
    fields = {"key": key}
    if Fields:
        fields.update(Fields)
    return {"url": f"https://{bucket}.s3.amazonaws.com", "fields": fields}


if hasattr(handler.s3, "generate_presigned_post") and isinstance(handler.s3.generate_presigned_post, MagicMock):
    handler.s3.generate_presigned_post.side_effect = _mock_presigned_post

NOW = dt.datetime(2026, 9, 8, 12, 0, tzinfo=dt.timezone.utc)
ago = lambda minutes: NOW - dt.timedelta(minutes=minutes)


class VidstabValidationTest(unittest.TestCase):
    def test_default_vidstab_applied_when_none_or_empty(self):
        v = handler.validate_vidstab(None)
        self.assertEqual(v["shakiness"], 8)
        self.assertEqual(v["smoothing"], 30)
        self.assertEqual(v["optzoom"], 1)
        self.assertEqual(v["zoomspeed"], 0.25)
        self.assertEqual(v["interpol"], "bicubic")
        self.assertEqual(v["crop"], 0)
        self.assertEqual(v["tripod"], 0)

        v2 = handler.validate_vidstab({})
        self.assertEqual(v2, v)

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
            handler.validate_vidstab({"stepsize": 0})
        with self.assertRaises(ValueError):
            handler.validate_vidstab({"optzoom": 3})
        with self.assertRaises(ValueError):
            handler.validate_vidstab({"zoomspeed": 1.5})
        with self.assertRaises(ValueError):
            handler.validate_vidstab({"smoothing": 101})
        with self.assertRaises(ValueError):
            handler.validate_vidstab({"maxshift": -2})
        with self.assertRaises(ValueError):
            handler.validate_vidstab({"maxangle": 4.0})
        with self.assertRaises(ValueError):
            handler.validate_vidstab({"crop": 2})
        with self.assertRaises(ValueError):
            handler.validate_vidstab({"tripod": 2})
        with self.assertRaises(ValueError):
            handler.validate_vidstab({"interpol": "invalid"})

    def test_bad_types_raise_value_error(self):
        with self.assertRaises(ValueError):
            handler.validate_vidstab({"shakiness": "high"})
        with self.assertRaises(ValueError):
            handler.validate_vidstab("not a dict")


class DualEngineValidationTest(unittest.TestCase):
    def test_validate_profile_vidstab(self):
        p = {"engine": "vidstab", "label": "My Vidstab", "params": {"shakiness": 5, "smoothing": 20}}
        res = handler.validate_profile(p)
        self.assertEqual(res["engine"], "vidstab")
        self.assertEqual(res["params"]["shakiness"], 5)
        self.assertEqual(res["params"]["smoothing"], 20)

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
        self.assertEqual(res["params"]["edge"], "clamp")

    def test_validate_profile_deshake_invalid(self):
        with self.assertRaises(ValueError):
            handler.validate_profile({"engine": "deshake", "params": {"rx": 999}})  # rx max 64
        with self.assertRaises(ValueError):
            handler.validate_profile({"engine": "deshake", "params": {"edge": "invalid_edge"}})
        with self.assertRaises(ValueError):
            handler.validate_profile({"engine": "unknown_engine", "params": {}})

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


class DeriveTest(unittest.TestCase):
    def test_every_state(self):
        self.assertEqual(handler.derive({}, NOW), ("queued", None))
        self.assertEqual(handler.derive({"started": ago(1)}, NOW), ("processing", None))
        self.assertEqual(handler.derive({"started": ago(3), "stabilized.mp4": ago(0), "preview.mp4": ago(0)}, NOW), ("done", None))
        self.assertEqual(handler.derive({"started": ago(3), "error.txt": ago(0)}, NOW), ("failed", None))
        self.assertEqual(handler.derive({"started": ago(3), "stabilized.mp4": ago(0), "error.txt": ago(0)}, NOW), ("done", None))
        self.assertEqual(handler.derive({"started": ago(3), "previews_done": ago(0), "error.txt": ago(0)}, NOW), ("preview_ready", None))
        status, err = handler.derive({"started": ago(20)}, NOW)
        self.assertEqual(status, "failed")
        self.assertIn("spot instance was reclaimed or interrupted", err)


class TimestampAndCostEstimationTest(unittest.TestCase):
    def test_parse_created_at(self):
        self.assertEqual(handler.parse_created_at("20260908-111049-acda"), "2026-09-08T11:10:49Z")
        self.assertIsNone(handler.parse_created_at("invalid-id"))
        self.assertIsNone(handler.parse_created_at(None))

    def test_estimate_job_ec2(self):
        dur, cost = handler.estimate_job("ec2", duration_s=22, width=1080, height=1920)
        self.assertEqual(dur, 120)
        self.assertAlmostEqual(cost, 0.0016, places=4)

        dur_long, cost_long = handler.estimate_job("ec2", duration_s=600, width=1080, height=1920)
        self.assertEqual(dur_long, 1954)
        self.assertAlmostEqual(cost_long, 0.0255, places=4)

    def test_estimate_job_downscale_4k(self):
        dur_raw, _ = handler.estimate_job("ec2", duration_s=20, width=3840, height=2160, downscale=False)
        dur_ds, _ = handler.estimate_job("ec2", duration_s=20, width=3840, height=2160, downscale=True)
        self.assertLess(dur_ds, dur_raw)

    def test_calculate_actual_done(self):
        out = {"started": ago(3), "stabilized.mp4": ago(0)}
        dur_e, cost_e = handler.calculate_actual("ec2", out, NOW)
        self.assertEqual(dur_e, 180)
        self.assertAlmostEqual(cost_e, (180 + 50) * (0.047 / 3600), places=4)

    def test_calculate_actual_processing_and_queued(self):
        out_proc = {"started": ago(1)}
        dur, cost = handler.calculate_actual("ec2", out_proc, NOW)
        self.assertEqual(dur, 60)
        self.assertAlmostEqual(cost, (60 + 50) * (0.047 / 3600), places=4)

        out_queued = {}
        dur_q, cost_q = handler.calculate_actual("ec2", out_queued, NOW)
        self.assertIsNone(dur_q)
        self.assertIsNone(cost_q)

    def test_calculate_actual_ec2_with_heartbeat(self):
        # New worker pattern: started is written once (5 mins ago), heartbeat is updated every 60s (30s ago)
        out = {"started": ago(5), "heartbeat": ago(0.5)}
        dur, cost = handler.calculate_actual("ec2", out, NOW, job_id="20260908-115000-abcd")
        self.assertEqual(dur, 300)
        self.assertAlmostEqual(cost, (300 + 50) * (0.047 / 3600), places=4)

    def test_calculate_actual_ec2_legacy_fallback_uses_created_time(self):
        # Legacy worker pattern: started was overwritten 10s ago, but job was created 10 mins ago
        out = {"started": ago(0.16)}  # ~10s ago
        job_id = "20260908-115000-abcd"  # 10 minutes ago relative to NOW (12:00:00)
        dur, cost = handler.calculate_actual("ec2", out, NOW, job_id=job_id)
        self.assertEqual(dur, 600)
        self.assertAlmostEqual(cost, (600 + 50) * (0.047 / 3600), places=4)


def event(method, path, auth=None):
    return {"rawPath": path, "requestContext": {"http": {"method": method}},
            "headers": {"authorization": auth} if auth else {}}


class RouterTest(unittest.TestCase):
    def test_wrong_token_is_401(self):
        self.assertEqual(handler.handler(event("GET", "/jobs", "Bearer nope"), None)["statusCode"], 401)

    def test_missing_token_is_401(self):
        self.assertEqual(handler.handler(event("GET", "/jobs"), None)["statusCode"], 401)

    def test_root_returns_api_status_without_token(self):
        r = handler.handler(event("GET", "/"), None)
        self.assertEqual(r["statusCode"], 200)
        self.assertIn("application/json", r["headers"]["content-type"])
        body = json.loads(r["body"])
        self.assertEqual(body.get("service"), "derattler-api")
        self.assertEqual(body.get("status"), "ok")

    def test_presets_route(self):
        r = handler.handler(event("GET", "/presets"), None)
        self.assertEqual(r["statusCode"], 200)
        body = json.loads(r["body"])
        self.assertIn("handheld", body)

    def test_unknown_route_is_404(self):
        self.assertEqual(handler.handler(event("GET", "/nope", "Bearer secret"), None)["statusCode"], 404)


class CreateJobTest(unittest.TestCase):
    def test_backend_always_picks_in_prefix_and_ec2(self):
        self.assertTrue(handler.create_job("a b.mp4", "ec2")["fields"]["key"].startswith("in/"))
        self.assertEqual(handler.create_job("a b.mp4", "ec2")["backend"], "ec2")
        self.assertTrue(handler.create_job("a b.mp4", "lambda")["fields"]["key"].startswith("in/"))
        self.assertEqual(handler.create_job("a b.mp4", "lambda")["backend"], "ec2")
        self.assertTrue(handler.create_job("a b.mp4", None)["fields"]["key"].startswith("in/"))
        self.assertEqual(handler.create_job("a b.mp4", None)["backend"], "ec2")
        self.assertTrue(handler.create_job("a b.mp4", None)["fields"]["key"].endswith("/a_b.mp4"))

    @patch.object(handler.s3, "put_object")
    def test_create_job_saves_metadata_marker(self, mock_put):
        job = handler.create_job("a.mp4", "lambda", duration=22, width=1080, height=1920, downscale=False)
        mock_put.assert_called_once()
        key = mock_put.call_args[1]["Key"]
        self.assertTrue(key.startswith(f"out/{job['id']}/meta_22s_1080x1920"))

    @patch.object(handler.s3, "put_object")
    def test_create_job_saves_downscale_in_metadata_marker(self, mock_put):
        job = handler.create_job("a.mp4", "lambda", duration=20, width=3840, height=2160, downscale=True)
        key = mock_put.call_args[1]["Key"]
        self.assertTrue(key.endswith("_ds"))


class ListJobsTest(unittest.TestCase):
    @patch.object(handler.s3, "get_paginator")
    def test_list_jobs_returns_timestamps_and_cost_estimates(self, mock_paginator):
        job_id = "20260908-115700-acda"
        mock_page = {
            "Contents": [
                {"Key": f"in/{job_id}/myvideo.mp4", "Size": 50000000, "LastModified": NOW},
                {"Key": f"out/{job_id}/meta_22s_1080x1920", "LastModified": NOW},
                {"Key": f"out/{job_id}/started", "LastModified": ago(3)},
                {"Key": f"out/{job_id}/stabilized.mp4", "LastModified": ago(0)},
                {"Key": f"out/{job_id}/preview.mp4", "LastModified": ago(0)},
            ]
        }
        paginator_instance = MagicMock()
        paginator_instance.paginate.return_value = [mock_page]
        mock_paginator.return_value = paginator_instance

        with patch.object(handler, "_presign", return_value="https://example.com/dl"):
            jobs = handler.list_jobs()

        self.assertEqual(len(jobs), 1)
        j = jobs[0]
        self.assertEqual(j["id"], job_id)
        self.assertEqual(j["name"], "myvideo.mp4")
        self.assertEqual(j["backend"], "ec2")
        self.assertEqual(j["status"], "done")
        self.assertEqual(j["created_at"], "2026-09-08T11:57:00Z")
        self.assertEqual(j["estimated_duration_s"], 120)
        self.assertAlmostEqual(j["estimated_cost_usd"], 0.0016, places=4)
        self.assertEqual(j["actual_duration_s"], 180)
        self.assertAlmostEqual(j["actual_cost_usd"], (180 + 50) * (0.047 / 3600), places=4)

    @patch.object(handler.s3, "get_paginator")
    def test_list_jobs_fallback_without_metadata(self, mock_paginator):
        job_id = "20260908-111049-acda"
        mock_page = {
            "Contents": [
                {"Key": f"in/{job_id}/myvideo.mp4", "Size": 20000000, "LastModified": NOW},
            ]
        }
        paginator_instance = MagicMock()
        paginator_instance.paginate.return_value = [mock_page]
        mock_paginator.return_value = paginator_instance

        jobs = handler.list_jobs()
        self.assertEqual(len(jobs), 1)
        j = jobs[0]
        self.assertEqual(j["status"], "queued")
        self.assertEqual(j["created_at"], "2026-09-08T11:10:49Z")
        self.assertGreater(j["estimated_duration_s"], 0)
        self.assertGreater(j["estimated_cost_usd"], 0)
        self.assertIsNone(j["actual_duration_s"])
        self.assertIsNone(j["actual_cost_usd"])

    @patch.object(handler.s3, "get_paginator")
    def test_list_jobs_ignores_profiles_json_under_in(self, mock_paginator):
        job_id = "20260908-111049-acda"
        mock_page = {
            "Contents": [
                {"Key": f"in/{job_id}/myvideo.mp4", "Size": 20000000, "LastModified": NOW},
                {"Key": f"in/{job_id}/profiles.json", "Size": 500, "LastModified": NOW},
            ]
        }
        paginator_instance = MagicMock()
        paginator_instance.paginate.return_value = [mock_page]
        mock_paginator.return_value = paginator_instance

        jobs = handler.list_jobs()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["name"], "myvideo.mp4")

    def test_post_jobs_with_video_metadata(self):
        body = json.dumps({"filename": "a.mp4", "duration": 22, "width": 1080, "height": 1920})
        with patch.object(handler.s3, "put_object"):
            r = handler.handler({"rawPath": "/jobs", "requestContext": {"http": {"method": "POST"}},
                                 "headers": {"authorization": "Bearer secret"}, "body": body}, None)
        self.assertEqual(r["statusCode"], 200)
        res = json.loads(r["body"])
        self.assertIn("id", res)
        self.assertEqual(res["backend"], "ec2")


class PreviewJobTest(unittest.TestCase):
    def test_create_preview_job_includes_preview_metadata_fields(self):
        res = handler.create_job("clip.mp4", mode="preview", profiles=["handheld", "mild"])
        fields = res["fields"]
        self.assertEqual(fields.get("x-amz-meta-mode"), "preview")
        self.assertEqual(fields.get("x-amz-meta-profiles"), "handheld,mild")

    def test_create_preview_job_validates_profiles(self):
        with self.assertRaises(ValueError) as ctx:
            handler.create_job("clip.mp4", mode="preview", profiles=["invalid_preset_xyz"])
        self.assertIn("unknown profile", str(ctx.exception).lower())

    def test_create_preview_job_defaults_profiles_when_empty(self):
        res = handler.create_job("clip.mp4", mode="preview")
        fields = res["fields"]
        self.assertEqual(fields.get("x-amz-meta-mode"), "preview")
        self.assertEqual(fields.get("x-amz-meta-profiles"), "handheld,mild,action")

    def test_derive_returns_preview_ready_when_previews_done_exists(self):
        out = {"started": NOW, "previews_done": NOW}
        status, err = handler.derive(out, NOW)
        self.assertEqual(status, "preview_ready")
        self.assertIsNone(err)

    @patch.object(handler.s3, "copy_object")
    @patch.object(handler.s3, "put_object")
    @patch.object(handler.s3, "list_objects_v2")
    def test_reapply_job_copies_s3_object_with_new_metadata(self, mock_list, mock_put, mock_copy):
        mock_list.return_value = {
            "Contents": [{"Key": "in/20260920-120000-abcd/myvideo.mp4"}]
        }
        res = handler.reapply_job("20260920-120000-abcd", vidstab={"shakiness": 5})
        self.assertEqual(res["status"], "queued")
        self.assertEqual(res["name"], "myvideo.mp4")
        self.assertEqual(res["source_job_id"], "20260920-120000-abcd")
        mock_copy.assert_called_once()
        copy_args = mock_copy.call_args[1]
        self.assertEqual(copy_args["CopySource"], {"Bucket": "test-bucket", "Key": "in/20260920-120000-abcd/myvideo.mp4"})
        self.assertIn("vidstab", copy_args["Metadata"])

    def test_reapply_job_validates_source_id(self):
        with self.assertRaises(ValueError):
            handler.reapply_job("invalid-id-format")

    @patch.object(handler.s3, "get_object")
    @patch.object(handler.s3, "get_paginator")
    def test_list_jobs_includes_preview_ready_details(self, mock_paginator, mock_get):
        job_id = "20260920-120000-abcd"
        mock_page = {
            "Contents": [
                {"Key": f"in/{job_id}/myvideo.mp4", "Size": 1000, "LastModified": NOW},
                {"Key": f"out/{job_id}/started", "LastModified": ago(5)},
                {"Key": f"out/{job_id}/previews_done", "LastModified": ago(1)},
                {"Key": f"out/{job_id}/sample_orig.mp4", "LastModified": ago(1)},
                {"Key": f"out/{job_id}/sample_handheld.mp4", "LastModified": ago(1)},
                {"Key": f"out/{job_id}/preview_manifest.json", "LastModified": ago(1)},
            ]
        }
        paginator_instance = MagicMock()
        paginator_instance.paginate.return_value = [mock_page]
        mock_paginator.return_value = paginator_instance

        manifest_data = {
            "sample_start_s": 12.0,
            "sample_duration_s": 5.0,
            "profiles": [{"id": "handheld", "label": "Handheld (Balanced)", "params": {"shakiness": 8}}]
        }
        mock_body = MagicMock()
        mock_body.read.return_value = json.dumps(manifest_data).encode()
        mock_get.return_value = {"Body": mock_body}

        with patch.object(handler, "_presign", side_effect=lambda key, **p: f"https://example.com/{key}"):
            jobs = handler.list_jobs()

        self.assertEqual(len(jobs), 1)
        j = jobs[0]
        self.assertEqual(j["status"], "preview_ready")
        self.assertEqual(j["orig_url"], f"https://example.com/out/{job_id}/sample_orig.mp4")
        self.assertEqual(len(j["previews"]), 1)
        self.assertEqual(j["previews"][0]["id"], "handheld")
        self.assertEqual(j["sample_start_s"], 12.0)


class StagedVideosAndJobsApiTest(unittest.TestCase):
    @patch.object(handler.s3, "generate_presigned_post")
    def test_create_staged_video(self, mock_post):
        mock_post.return_value = {"url": "https://s3.example.com", "fields": {"key": "raw/job1/clip.mp4"}}
        res = handler.create_staged_video("clip.mp4", duration=42.0, width=1920, height=1080)
        self.assertIn("video_id", res)
        self.assertEqual(res["filename"], "clip.mp4")
        self.assertEqual(res["url"], "https://s3.example.com")
        mock_post.assert_called_once()
        args, kwargs = mock_post.call_args
        self.assertTrue(args[1].startswith("raw/"))
        self.assertEqual(kwargs["Fields"]["x-amz-meta-duration"], "42")
        self.assertEqual(kwargs["Fields"]["x-amz-meta-width"], "1920")
        self.assertEqual(kwargs["Fields"]["x-amz-meta-height"], "1080")

    @patch.object(handler.s3, "get_paginator")
    @patch.object(handler, "_presign", side_effect=lambda k: f"https://example.com/{k}")
    def test_list_staged_videos(self, mock_presign, mock_paginator):
        vid_id = "20260924-120000-abcd"
        mock_page = {
            "Contents": [
                {
                    "Key": f"raw/{vid_id}/clip.mp4",
                    "Size": 1024 * 1024,
                    "LastModified": NOW
                },
                {
                    "Key": f"raw/{vid_id}/meta_42s_1920x1080",
                    "Size": 0,
                    "LastModified": NOW
                }
            ]
        }
        paginator_instance = MagicMock()
        paginator_instance.paginate.return_value = [mock_page]
        mock_paginator.return_value = paginator_instance

        videos = handler.list_staged_videos()
        self.assertEqual(len(videos), 1)
        v = videos[0]
        self.assertEqual(v["id"], vid_id)
        self.assertEqual(v["name"], "clip.mp4")
        self.assertEqual(v["duration"], 42)
        self.assertEqual(v["width"], 1920)
        self.assertEqual(v["height"], 1080)
        self.assertEqual(v["url"], f"https://example.com/raw/{vid_id}/clip.mp4")

    @patch.object(handler.s3, "list_objects_v2")
    @patch.object(handler.s3, "copy_object")
    @patch.object(handler.s3, "put_object")
    def test_create_preview_job_from_staged_video(self, mock_put, mock_copy, mock_list):
        vid_id = "20260924-120000-abcd"
        mock_list.return_value = {"Contents": [{"Key": f"raw/{vid_id}/clip.mp4"}]}
        profiles = [
            {"id": "c1", "engine": "deshake", "label": "Custom Deshake", "params": {"rx": 32}},
            "handheld"
        ]
        res = handler.dispatch_job(source_id=vid_id, mode="preview", sample_start_s=8.5, profiles=profiles)
        self.assertEqual(res["status"], "queued")
        self.assertEqual(res["name"], "clip.mp4")
        mock_copy.assert_called_once()
        meta = mock_copy.call_args[1]["Metadata"]
        self.assertEqual(meta["mode"], "preview")
        self.assertEqual(meta["sample-start"], "8.5")
        mock_put.assert_any_call(Bucket=handler.BUCKET, Key=f"out/{res['id']}/profiles.json",
                                 Body=unittest.mock.ANY, ContentType="application/json")

    @patch.object(handler.s3, "list_objects_v2")
    @patch.object(handler.s3, "copy_object")
    @patch.object(handler.s3, "put_object")
    def test_create_full_job_with_deshake_engine(self, mock_put, mock_copy, mock_list):
        vid_id = "20260924-120000-abcd"
        mock_list.return_value = {"Contents": [{"Key": f"raw/{vid_id}/clip.mp4"}]}
        prof = {"id": "c1", "engine": "deshake", "params": {"rx": 32, "ry": 32}}
        res = handler.dispatch_job(source_id=vid_id, mode="full", profile=prof)
        self.assertEqual(res["status"], "queued")
        mock_copy.assert_called_once()
        meta = mock_copy.call_args[1]["Metadata"]
        self.assertEqual(meta["mode"], "full")
        self.assertEqual(meta["engine"], "deshake")
        parsed = json.loads(meta["params"])
        self.assertEqual(parsed["rx"], 32)

    def test_videos_routing(self):
        with patch.object(handler, "create_staged_video", return_value={"video_id": "vid1", "url": "https://s3"}):
            r = handler.handler({
                "rawPath": "/videos",
                "requestContext": {"http": {"method": "POST"}},
                "headers": {"authorization": "Bearer secret"},
                "body": json.dumps({"filename": "clip.mp4"})
            }, None)
            self.assertEqual(r["statusCode"], 200)

        with patch.object(handler, "list_staged_videos", return_value=[{"id": "vid1"}]):
            r = handler.handler({
                "rawPath": "/videos",
                "requestContext": {"http": {"method": "GET"}},
                "headers": {"authorization": "Bearer secret"}
            }, None)
            self.assertEqual(r["statusCode"], 200)


if __name__ == "__main__":
    unittest.main()


