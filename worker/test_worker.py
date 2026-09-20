import os, subprocess, sys, tempfile, time, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from handler import FFMPEG, stabilize


class StabilizeTest(unittest.TestCase):
    def test_pipeline_produces_h264_output_and_side_by_side_preview(self):
        d = tempfile.mkdtemp()
        src, out, prev = f"{d}/shaky.mp4", f"{d}/stabilized.mp4", f"{d}/preview.mp4"
        # 3 s test pattern viewed through an oscillating crop window = synthetic camera shake
        subprocess.run([FFMPEG, "-y", "-f", "lavfi", "-i", "testsrc=size=400x300:rate=25:duration=3",
                        "-vf", "crop=320:240:40+30*sin(n/2):30+20*cos(n/3)", "-pix_fmt", "yuv420p", src],
                       check=True, capture_output=True)
        stabilize(src, out, prev, deadline=time.monotonic() + 120)
        for path, dims in ((out, "320x240"), (prev, "1280x480")):  # preview = two 640x480 panes
            info = subprocess.run([FFMPEG, "-i", path], capture_output=True, text=True).stderr
            self.assertIn("Video: h264", info, path)
            self.assertIn(dims, info, path)

    def test_failure_reports_ffmpegs_complaint_without_the_progress_lines(self):
        d = tempfile.mkdtemp()
        with self.assertRaises(RuntimeError) as e:
            stabilize(f"{d}/missing.mp4", f"{d}/o.mp4", f"{d}/p.mp4", deadline=time.monotonic() + 60)
        self.assertIn("No such file", str(e.exception))
        self.assertNotIn("frame=", str(e.exception))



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


import unittest.mock


class UserDataTest(unittest.TestCase):
    def test_user_data_renders_queue_url_and_guards(self):
        import handler
        ud = handler.USER_DATA.format(
            bucket="b", queue_url="https://sqs.eu-west-1.amazonaws.com/123/derattler-jobs",
            code_key="code/worker.zip", region="eu-west-1", cw_param="/derattler/cwagent-config"
        )
        self.assertTrue(ud.startswith("#!/bin/bash"))
        for needle in (
            "s3://$B/code/worker.zip",
            "sqs_worker.py",
            "https://sqs.eu-west-1.amazonaws.com/123/derattler-jobs",
            "shutdown -h now",
            "ssm:/derattler/cwagent-config",
        ):
            self.assertIn(needle, ud)
        for line in ud.splitlines():
            if "aws s3 cp" in line and ">/dev/null" not in line:
                self.assertIn("--no-progress", line, line)
        self.assertEqual(subprocess.run(["bash", "-n"], input=ud, text=True, capture_output=True).returncode, 0, "bash syntax")


class EnqueueTest(unittest.TestCase):
    @unittest.mock.patch.dict(os.environ, {
        "QUEUE_URL": "https://sqs/q", "INSTANCE_TYPE": "r8a.large",
        "INSTANCE_PROFILE_ARN": "arn:aws:iam::123:instance-profile/derattler-instance",
        "SECURITY_GROUP_ID": "sg-abc", "CODE_KEY": "code/worker.zip",
        "AWS_REGION": "eu-west-1", "CW_CONFIG_PARAM": "/derattler/cwagent-config",
        "LOG_GROUP": "/derattler/instance", "MAX_INSTANCES": "3",
    })
    @unittest.mock.patch("handler.boto3")
    def test_enqueue_sends_sqs_message(self, mock_boto3):
        import handler, json
        mock_sqs = unittest.mock.MagicMock()
        mock_ec2 = unittest.mock.MagicMock()
        mock_ec2.describe_instances.return_value = {"Reservations": []}
        mock_sqs.get_queue_attributes.return_value = {"Attributes": {"ApproximateNumberOfMessagesVisible": "1"}}
        mock_ec2.run_instances.return_value = {"Instances": [{"InstanceId": "i-test"}]}
        mock_boto3.client.side_effect = lambda svc: {"sqs": mock_sqs, "ec2": mock_ec2}[svc]

        handler.enqueue_and_ensure("mybucket", "long/job1/v.mp4", "job1")
        mock_sqs.send_message.assert_called_once()
        body = json.loads(mock_sqs.send_message.call_args[1]["MessageBody"])
        self.assertEqual(body["job_id"], "job1")
        self.assertEqual(body["bucket"], "mybucket")


if __name__ == "__main__":
    unittest.main()

