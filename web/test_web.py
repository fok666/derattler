import datetime as dt, os, unittest

os.environ.update(BUCKET="test-bucket", APP_TOKEN="secret", AWS_DEFAULT_REGION="eu-west-1",
                  AWS_ACCESS_KEY_ID="AKIATEST", AWS_SECRET_ACCESS_KEY="testsecret")
import handler  # noqa: E402  (needs env above)

NOW = dt.datetime(2026, 9, 8, 12, 0, tzinfo=dt.timezone.utc)
ago = lambda minutes: NOW - dt.timedelta(minutes=minutes)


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
