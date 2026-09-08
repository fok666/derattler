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


if __name__ == "__main__":
    unittest.main()
