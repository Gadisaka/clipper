import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import clip  # noqa: E402


class YouTubeUrl(unittest.TestCase):
    def test_accepts_youtube_links(self):
        cases = {
            "https://www.youtube.com/watch?v=jfKfPfyJRdk": "https://www.youtube.com/watch?v=jfKfPfyJRdk",
            "youtu.be/jfKfPfyJRdk": "https://youtu.be/jfKfPfyJRdk",
            " https://youtube.com/live/jfKfPfyJRdk?si=x ": "https://youtube.com/live/jfKfPfyJRdk?si=x",
            "http://m.youtube.com/watch?v=abc#t=1": "https://m.youtube.com/watch?v=abc",
        }
        for given, expected in cases.items():
            self.assertEqual(clip.youtube_url(given), expected)

    def test_rejects_everything_else(self):
        for bad in [
            "--exec=touch /tmp/x youtube.com/",  # would reach yt-dlp as an option
            "-a youtube.com/",
            "http://169.254.169.254/?youtube.com/",  # another host, with youtube.com in the query
            "https://evil.com/youtube.com/watch?v=x",
            "https://youtube.com.evil.com/watch?v=x",
            "https://youtube.com@evil.com/watch?v=x",
            "https://www.youtube.com:8080/watch?v=x",
            "ftp://youtube.com/watch?v=x",
            "file:///etc/passwd",
            "https://www.youtube.com/watch?v=a b",
            "",
        ]:
            with self.assertRaises(clip.ClipError, msg=bad):
                clip.youtube_url(bad)


if __name__ == "__main__":
    unittest.main()
