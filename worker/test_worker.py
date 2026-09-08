import subprocess, tempfile, time, unittest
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



class UserDataTest(unittest.TestCase):
    def test_user_data_renders_job_and_guards(self):
        import handler
        ud = handler.USER_DATA.format(bucket="b", key="long/20260908-000000-abcd/x.mp4", job="20260908-000000-abcd",
                                      code_key="code/worker.zip", region="eu-west-1", cw_param="/derattler/cwagent-config")
        self.assertTrue(ud.startswith("#!/bin/bash"))
        for needle in ("s3://$B/code/worker.zip", 'K="long/20260908-000000-abcd/x.mp4"', "O=out/20260908-000000-abcd",
                       "timeout 6h", "shutdown -h now", "$O/started", "AWS_DEFAULT_REGION=eu-west-1",
                       "python3 handler.py ", "ssm:/derattler/cwagent-config", "tr '\\r' '\\n'"):
            self.assertIn(needle, ud)
        for line in ud.splitlines():  # progress bars flooded the console log; only the silenced heartbeat may skip the flag
            if "aws s3 cp" in line and ">/dev/null" not in line:
                self.assertIn("--no-progress", line, line)
        self.assertEqual(subprocess.run(["bash", "-n"], input=ud, text=True, capture_output=True).returncode, 0, "bash syntax")

if __name__ == "__main__":
    unittest.main()
