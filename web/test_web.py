import datetime as dt, json, os, unittest

os.environ.update(BUCKET="test-bucket", APP_TOKEN="secret", AWS_DEFAULT_REGION="eu-west-1",
                  AWS_ACCESS_KEY_ID="AKIATEST", AWS_SECRET_ACCESS_KEY="testsecret")
import handler  # noqa: E402  (needs env above)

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
        status, err = handler.derive({"started": ago(20)}, NOW)
        self.assertEqual(status, "failed")
        self.assertIn("stopped reporting", err)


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


class CreateJobTest(unittest.TestCase):
    def test_backend_picks_prefix(self):
        self.assertTrue(handler.create_job("a b.mp4", "ec2")["fields"]["key"].startswith("long/"))
        self.assertTrue(handler.create_job("a b.mp4", "lambda")["fields"]["key"].startswith("in/"))
        self.assertTrue(handler.create_job("a b.mp4", None)["fields"]["key"].endswith("/a_b.mp4"))


if __name__ == "__main__":
    unittest.main()
