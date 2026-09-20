import json, os, subprocess, sys, unittest
from unittest.mock import MagicMock, patch

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

try:
    import boto3
except ImportError:
    mock_boto = MagicMock()
    sys.modules["boto3"] = mock_boto
    sys.modules["botocore"] = mock_boto
    sys.modules["botocore.config"] = mock_boto.config
    import boto3


class BenchmarkLambdaTest(unittest.TestCase):
    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("benchmark_handler", os.path.join(ROOT_DIR, "benchmark", "handler.py"))
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)

    def test_render_user_data_contains_guards_and_commands(self):
        ud = self.mod.render_user_data(
            bucket="test-bucket",
            run_id="benchmark-20260920-120000-abcd",
            duration=10.0,
            workers=4,
            presets=["handheld", "mild"],
            segments=["VID_20260906_164424_000.mp4"],
            cw_param="/derattler/cwagent-config",
            log_group="/derattler/benchmark",
            cf_dist_id="EDISTRIBUTION123"
        )
        self.assertTrue(ud.startswith("#!/bin/bash"))
        self.assertIn("trap 'log \"shutting down instance\"; sleep 10; shutdown -h now' EXIT", ud)
        self.assertIn("B=test-bucket", ud)
        self.assertIn("s3://$B/code/worker.zip", ud)
        self.assertIn("s3://$B/test-videos/", ud)
        self.assertIn("benchmark_presets.py", ud)
        self.assertIn("--workers 4", ud)
        self.assertIn("--duration 10.0", ud)
        self.assertIn("--presets handheld mild", ud)
        self.assertIn("s3://$B/site/benchmarks/", ud)
        self.assertIn("aws cloudfront create-invalidation", ud)
        self.assertIn("EDISTRIBUTION123", ud)
        self.assertEqual(subprocess.run(["bash", "-n"], input=ud, text=True, capture_output=True).returncode, 0)

    @patch("boto3.client")
    def test_handler_launches_spot_instance(self, mock_boto):
        s3_mock = MagicMock()
        ec2_mock = MagicMock()
        def client_factory(service, **kwargs):
            return s3_mock if service == "s3" else ec2_mock
        mock_boto.side_effect = client_factory

        ec2_mock.run_instances.return_value = {"Instances": [{"InstanceId": "i-0987654321"}]}

        os.environ.update({
            "BUCKET": "test-bucket",
            "CW_CONFIG_PARAM": "/derattler/cwagent",
            "LOG_GROUP": "/derattler/benchmark",
            "INSTANCE_PROFILE_ARN": "arn:aws:iam::123:instance-profile/test",
            "SECURITY_GROUP_ID": "sg-12345",
            "CLOUDFRONT_DISTRIBUTION_ID": "EDIST123",
            "CLOUDFRONT_DOMAIN": "d123.cloudfront.net",
            "AWS_REGION": "eu-west-1"
        })

        event = {
            "duration": 15.0,
            "workers": 4,
            "instance_type": "c7a.large",
            "presets": "handheld mild",
            "segments": "VID_20260906_164424_000.mp4"
        }
        res = self.mod.handler(event, None)
        self.assertEqual(res["status"], "launched")
        self.assertEqual(res["instance_id"], "i-0987654321")
        self.assertIn("d123.cloudfront.net/benchmarks/comparison_viewer.html", res["cloudfront_url"])
        self.assertTrue(ec2_mock.run_instances.called)
        self.assertTrue(s3_mock.put_object.called)


if __name__ == "__main__":
    unittest.main()
