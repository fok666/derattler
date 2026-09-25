import json, os, subprocess, sys, tempfile, time, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import handler
from handler import FFMPEG, stabilize
handler.FF_LOG = os.path.join(tempfile.gettempdir(), f"ffmpeg_test_{os.getpid()}.log")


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


class DeshakeFilterTest(unittest.TestCase):
    def test_build_deshake_filter(self):
        from handler import build_deshake_filter, DEFAULT_DESHAKE
        f = build_deshake_filter(DEFAULT_DESHAKE, downscale=False)
        self.assertEqual(f, "deshake=rx=64:ry=64:edge=mirror:blocksize=32:contrast=125:search=0")

        f_ds = build_deshake_filter({"rx": 32, "ry": 16, "edge": "clamp", "blocksize": 16, "contrast": 50, "search": 1}, downscale=True)
        self.assertEqual(f_ds, "deshake=rx=32:ry=16:edge=clamp:blocksize=16:contrast=50:search=1,scale=-2:1080")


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
            "ffmpeg.log",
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
        mock_sqs.get_queue_attributes.return_value = {"Attributes": {"ApproximateNumberOfMessages": "1"}}
        mock_ec2.run_instances.return_value = {"Instances": [{"InstanceId": "i-test"}]}
        mock_boto3.client.side_effect = lambda svc: {"sqs": mock_sqs, "ec2": mock_ec2}[svc]

        handler.enqueue_and_ensure("mybucket", "long/job1/v.mp4", "job1")
        mock_sqs.send_message.assert_called_once()
        body = json.loads(mock_sqs.send_message.call_args[1]["MessageBody"])
        self.assertEqual(body["job_id"], "job1")
        self.assertEqual(body["bucket"], "mybucket")
        mock_sqs.get_queue_attributes.assert_called_with(QueueUrl="https://sqs/q", AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"])
        self.assertIn("B=mybucket", mock_ec2.run_instances.call_args[1]["UserData"])

    @unittest.mock.patch.dict(os.environ, {
        "QUEUE_URL": "https://sqs/q", "INSTANCE_TYPE": "r8a.large",
        "INSTANCE_PROFILE_ARN": "arn:aws:iam::123:instance-profile/derattler-instance",
        "SECURITY_GROUP_ID": "sg-abc", "CODE_KEY": "code/worker.zip",
        "AWS_REGION": "eu-west-1", "CW_CONFIG_PARAM": "/derattler/cwagent-config",
        "LOG_GROUP": "/derattler/instance", "MAX_INSTANCES": "3",
    })
    @unittest.mock.patch("handler.boto3")
    def test_ensure_workers_suppresses_launch_when_instance_pending(self, mock_boto3):
        import datetime as dt, handler
        mock_sqs = unittest.mock.MagicMock()
        mock_ec2 = unittest.mock.MagicMock()
        mock_ec2.describe_instances.return_value = {"Reservations": [{
            "Instances": [{
                "InstanceId": "i-pending",
                "State": {"Name": "pending"},
                "LaunchTime": dt.datetime.now(dt.timezone.utc),
                "CpuOptions": {"CoreCount": 1, "ThreadsPerCore": 2},
            }]
        }]}
        mock_sqs.get_queue_attributes.return_value = {"Attributes": {"ApproximateNumberOfMessages": "5"}}
        mock_boto3.client.side_effect = lambda svc: {"sqs": mock_sqs, "ec2": mock_ec2}[svc]

        handler.ensure_workers("https://sqs/q")
        mock_ec2.run_instances.assert_not_called()

    @unittest.mock.patch.dict(os.environ, {
        "QUEUE_URL": "https://sqs/q", "INSTANCE_TYPE": "r8a.large",
        "INSTANCE_PROFILE_ARN": "arn:aws:iam::123:instance-profile/derattler-instance",
        "SECURITY_GROUP_ID": "sg-abc", "CODE_KEY": "code/worker.zip",
        "AWS_REGION": "eu-west-1", "CW_CONFIG_PARAM": "/derattler/cwagent-config",
        "LOG_GROUP": "/derattler/instance", "MAX_INSTANCES": "3",
    })
    @unittest.mock.patch("handler.boto3")
    def test_ensure_workers_suppresses_launch_when_instance_recently_launched(self, mock_boto3):
        import datetime as dt, handler
        mock_sqs = unittest.mock.MagicMock()
        mock_ec2 = unittest.mock.MagicMock()
        # Instance is running but booted only 30 seconds ago (< 90s window)
        mock_ec2.describe_instances.return_value = {"Reservations": [{
            "Instances": [{
                "InstanceId": "i-recent",
                "State": {"Name": "running"},
                "LaunchTime": dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=30),
                "CpuOptions": {"CoreCount": 1, "ThreadsPerCore": 2},
            }]
        }]}
        mock_sqs.get_queue_attributes.return_value = {"Attributes": {"ApproximateNumberOfMessages": "5"}}
        mock_boto3.client.side_effect = lambda svc: {"sqs": mock_sqs, "ec2": mock_ec2}[svc]

        handler.ensure_workers("https://sqs/q")
        mock_ec2.run_instances.assert_not_called()

    @unittest.mock.patch.dict(os.environ, {
        "QUEUE_URL": "https://sqs/q", "INSTANCE_TYPE": "r8a.large",
        "INSTANCE_PROFILE_ARN": "arn:aws:iam::123:instance-profile/derattler-instance",
        "SECURITY_GROUP_ID": "sg-abc", "CODE_KEY": "code/worker.zip",
        "AWS_REGION": "eu-west-1", "CW_CONFIG_PARAM": "/derattler/cwagent-config",
        "LOG_GROUP": "/derattler/instance", "MAX_INSTANCES": "3",
    })
    @unittest.mock.patch("handler.boto3")
    def test_ensure_workers_launches_when_running_instance_is_mature_and_queue_deep(self, mock_boto3):
        import datetime as dt, handler
        mock_sqs = unittest.mock.MagicMock()
        mock_ec2 = unittest.mock.MagicMock()
        # Instance is running and was launched 120 seconds ago (> 90s window)
        mock_ec2.describe_instances.return_value = {"Reservations": [{
            "Instances": [{
                "InstanceId": "i-mature",
                "State": {"Name": "running"},
                "LaunchTime": dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=120),
                "CpuOptions": {"CoreCount": 1, "ThreadsPerCore": 2},
            }]
        }]}
        mock_sqs.get_queue_attributes.return_value = {"Attributes": {"ApproximateNumberOfMessages": "5"}}
        mock_ec2.run_instances.return_value = {"Instances": [{"InstanceId": "i-new"}]}
        mock_boto3.client.side_effect = lambda svc: {"sqs": mock_sqs, "ec2": mock_ec2}[svc]

        handler.ensure_workers("https://sqs/q")
        mock_ec2.run_instances.assert_called_once()
        mock_sqs.get_queue_attributes.assert_called_with(QueueUrl="https://sqs/q", AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"])

    @unittest.mock.patch.dict(os.environ, {
        "QUEUE_URL": "https://sqs/q", "INSTANCE_TYPE": "r8a.large",
        "INSTANCE_PROFILE_ARN": "arn:aws:iam::123:instance-profile/derattler-instance",
        "SECURITY_GROUP_ID": "sg-abc", "CODE_KEY": "code/worker.zip",
        "AWS_REGION": "eu-west-1", "CW_CONFIG_PARAM": "/derattler/cwagent-config",
        "LOG_GROUP": "/derattler/instance", "MAX_INSTANCES": "3",
    })
    @unittest.mock.patch("handler.boto3")
    def test_ensure_workers_launches_for_orphaned_in_flight_messages_when_zero_workers(self, mock_boto3):
        import handler
        mock_sqs = unittest.mock.MagicMock()
        mock_ec2 = unittest.mock.MagicMock()
        mock_ec2.describe_instances.return_value = {"Reservations": []}
        mock_sqs.get_queue_attributes.return_value = {"Attributes": {
            "ApproximateNumberOfMessages": "0",
            "ApproximateNumberOfMessagesNotVisible": "1"
        }}
        mock_ec2.run_instances.return_value = {"Instances": [{"InstanceId": "i-recovered"}]}
        mock_boto3.client.side_effect = lambda svc: {"sqs": mock_sqs, "ec2": mock_ec2}[svc]

        handler.ensure_workers("https://sqs/q")
        mock_ec2.run_instances.assert_called_once()

    @unittest.mock.patch.dict(os.environ, {
        "QUEUE_URL": "https://sqs/q", "INSTANCE_TYPE": "r8a.large",
        "INSTANCE_PROFILE_ARN": "arn:aws:iam::123:instance-profile/derattler-instance",
        "SECURITY_GROUP_ID": "sg-abc", "CODE_KEY": "code/worker.zip",
        "AWS_REGION": "eu-west-1", "CW_CONFIG_PARAM": "/derattler/cwagent-config",
        "LOG_GROUP": "/derattler/instance", "MAX_INSTANCES": "3",
    })
    @unittest.mock.patch("handler.boto3")
    def test_handler_enqueues_in_prefix_to_sqs(self, mock_boto3):
        import handler, json
        mock_s3 = unittest.mock.MagicMock()
        mock_sqs = unittest.mock.MagicMock()
        mock_ec2 = unittest.mock.MagicMock()
        mock_ec2.describe_instances.return_value = {"Reservations": []}
        mock_sqs.get_queue_attributes.return_value = {"Attributes": {"ApproximateNumberOfMessages": "1"}}
        mock_ec2.run_instances.return_value = {"Instances": [{"InstanceId": "i-test"}]}
        mock_boto3.client.side_effect = lambda svc: {"s3": mock_s3, "sqs": mock_sqs, "ec2": mock_ec2}[svc]

        event = {"Records": [{"s3": {
            "bucket": {"name": "test-b"},
            "object": {"key": "in/20260922-120000-abcd/video.mp4", "size": 1000000}
        }}]}
        handler.handler(event, None)
        mock_s3.put_object.assert_called_with(Bucket="test-b", Key="out/20260922-120000-abcd/started", Body=b"")
        mock_sqs.send_message.assert_called_once()
        body = json.loads(mock_sqs.send_message.call_args[1]["MessageBody"])
        self.assertEqual(body["job_id"], "20260922-120000-abcd")
        self.assertEqual(body["key"], "in/20260922-120000-abcd/video.mp4")
        mock_sqs.get_queue_attributes.assert_called_with(QueueUrl="https://sqs/q", AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"])
        self.assertIn("B=test-b", mock_ec2.run_instances.call_args[1]["UserData"])

    @unittest.mock.patch.dict(os.environ, {
        "QUEUE_URL": "https://sqs/q", "INSTANCE_TYPE": "r8a.large",
        "INSTANCE_PROFILE_ARN": "arn:aws:iam::123:instance-profile/derattler-instance",
        "SECURITY_GROUP_ID": "sg-abc", "CODE_KEY": "code/worker.zip",
        "AWS_REGION": "eu-west-1", "CW_CONFIG_PARAM": "/derattler/cwagent-config",
        "LOG_GROUP": "/derattler/instance", "MAX_INSTANCES": "3", "BUCKET": "test-b",
    })
    @unittest.mock.patch("handler.boto3")
    def test_handler_ignores_non_video_objects(self, mock_boto3):
        import handler
        mock_s3 = unittest.mock.MagicMock()
        mock_sqs = unittest.mock.MagicMock()
        mock_boto3.client.side_effect = lambda svc: {"s3": mock_s3, "sqs": mock_sqs}[svc]

        for key in ("in/20260922-120000-abcd/profiles.json", "in/20260922-120000-abcd/meta_10s_1920x1080"):
            event = {"Records": [{"s3": {
                "bucket": {"name": "test-b"},
                "object": {"key": key, "size": 100}
            }}]}
            handler.handler(event, None)
            mock_s3.put_object.assert_not_called()
            mock_sqs.send_message.assert_not_called()

    @unittest.mock.patch.dict(os.environ, {
        "QUEUE_URL": "https://sqs/q", "INSTANCE_TYPE": "r8a.large",
        "INSTANCE_PROFILE_ARN": "arn:aws:iam::123:instance-profile/derattler-instance",
        "SECURITY_GROUP_ID": "sg-abc", "CODE_KEY": "code/worker.zip",
        "AWS_REGION": "eu-west-1", "CW_CONFIG_PARAM": "/derattler/cwagent-config",
        "LOG_GROUP": "/derattler/instance", "MAX_INSTANCES": "3", "BUCKET": "test-b",
    })
    @unittest.mock.patch("handler.boto3")
    def test_handler_handles_system_event_and_calls_ensure_workers(self, mock_boto3):
        import handler
        mock_sqs = unittest.mock.MagicMock()
        mock_ec2 = unittest.mock.MagicMock()
        mock_ec2.describe_instances.return_value = {"Reservations": []}
        mock_sqs.get_queue_attributes.return_value = {"Attributes": {"ApproximateNumberOfMessages": "1"}}
        mock_ec2.run_instances.return_value = {"Instances": [{"InstanceId": "i-test"}]}
        mock_boto3.client.side_effect = lambda svc: {"sqs": mock_sqs, "ec2": mock_ec2}[svc]

        event = {
            "source": "aws.ec2",
            "detail-type": "EC2 Spot Instance Interruption Warning",
            "detail": {"instance-id": "i-old"}
        }
        handler.handler(event, None)
        mock_ec2.run_instances.assert_called_once()
        self.assertIn("B=test-b", mock_ec2.run_instances.call_args[1]["UserData"])


class PreviewGenerationTest(unittest.TestCase):
    def test_probe_duration_and_extract_sample(self):
        d = tempfile.mkdtemp()
        src, sample = f"{d}/shaky.mp4", f"{d}/sample.mp4"
        subprocess.run([FFMPEG, "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=7",
                        "-pix_fmt", "yuv420p", src], check=True, capture_output=True)
        dur = handler.probe_duration(src)
        self.assertAlmostEqual(dur, 7.0, delta=0.5)

        handler.extract_sample(src, sample, start_s=1.0, duration_s=5.0)
        sample_dur = handler.probe_duration(sample)
        self.assertAlmostEqual(sample_dur, 5.0, delta=0.5)

    def test_generate_previews_creates_manifest_and_profiles(self):
        d = tempfile.mkdtemp()
        src = f"{d}/shaky.mp4"
        subprocess.run([FFMPEG, "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=6",
                        "-vf", "crop=300:220:10+5*sin(n/2):10+5*cos(n/3)", "-pix_fmt", "yuv420p", src],
                       check=True, capture_output=True)
        mock_s3 = unittest.mock.MagicMock()
        handler.generate_previews(src, d, "out/job-test/", "test-bucket",
                                  profiles=["handheld", "mild"], deadline=time.monotonic() + 120, s3=mock_s3)
        self.assertTrue(os.path.exists(f"{d}/sample_orig.mp4"))
        self.assertTrue(os.path.exists(f"{d}/sample_handheld.mp4"))
        self.assertTrue(os.path.exists(f"{d}/sample_mild.mp4"))
        self.assertTrue(os.path.exists(f"{d}/preview_manifest.json"))
        with open(f"{d}/preview_manifest.json") as f:
            manifest = json.load(f)
        self.assertEqual(len(manifest["profiles"]), 2)
        self.assertAlmostEqual(manifest["sample_duration_s"], 5.0)

        uploaded_keys = [call.args[2] for call in mock_s3.upload_file.call_args_list]
        self.assertIn("out/job-test/sample_orig.mp4", uploaded_keys)
        self.assertIn("out/job-test/sample_handheld.mp4", uploaded_keys)
        self.assertIn("out/job-test/sample_mild.mp4", uploaded_keys)
        self.assertIn("out/job-test/preview_manifest.json", uploaded_keys)
        mock_s3.put_object.assert_any_call(Bucket="test-bucket", Key="out/job-test/previews_done", Body=b"")

    def test_generate_previews_explicit_start_and_deshake(self):
        d = tempfile.mkdtemp()
        src = f"{d}/shaky.mp4"
        subprocess.run([FFMPEG, "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=6",
                        "-vf", "crop=300:220:10+5*sin(n/2):10+5*cos(n/3)", "-pix_fmt", "yuv420p", src],
                       check=True, capture_output=True)
        mock_s3 = unittest.mock.MagicMock()
        custom_ds = {
            "id": "custom_fast",
            "label": "Custom Fast",
            "engine": "deshake",
            "params": {"rx": 32, "ry": 32, "edge": "mirror", "blocksize": 16, "contrast": 100, "search": 0}
        }
        handler.generate_previews(src, d, "out/job-ds/", "test-bucket",
                                  profiles=["handheld", custom_ds], start_s=0.5,
                                  deadline=time.monotonic() + 120, s3=mock_s3)
        self.assertTrue(os.path.exists(f"{d}/sample_orig.mp4"))
        self.assertTrue(os.path.exists(f"{d}/sample_handheld.mp4"))
        self.assertTrue(os.path.exists(f"{d}/sample_custom_fast.mp4"))
        self.assertTrue(os.path.exists(f"{d}/preview_manifest.json"))
        with open(f"{d}/preview_manifest.json") as f:
            manifest = json.load(f)
        self.assertEqual(manifest["sample_start_s"], 0.5)
        self.assertEqual(len(manifest["profiles"]), 2)
        ds_prof = [p for p in manifest["profiles"] if p["id"] == "custom_fast"][0]
        self.assertEqual(ds_prof["engine"], "deshake")

    def test_stabilize_deshake_produces_outputs(self):
        d = tempfile.mkdtemp()
        src, out, prev = f"{d}/shaky.mp4", f"{d}/stabilized.mp4", f"{d}/preview.mp4"
        subprocess.run([FFMPEG, "-y", "-f", "lavfi", "-i", "testsrc=size=400x300:rate=25:duration=2",
                        "-vf", "crop=320:240:40+30*sin(n/2):30+20*cos(n/3)", "-pix_fmt", "yuv420p", src],
                       check=True, capture_output=True)
        handler.stabilize_deshake(src, out, prev, deadline=time.monotonic() + 120)
        self.assertTrue(os.path.exists(out))
        self.assertTrue(os.path.exists(prev))


if __name__ == "__main__":
    unittest.main()



