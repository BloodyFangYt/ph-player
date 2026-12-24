"""Fast, network-free tests for PH Player's parsing helpers.

Run with:  python3 -m unittest discover -s tests -v
"""

import os
import sys
import tempfile
import threading
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import server  # noqa: E402


class ViewkeyTests(unittest.TestCase):
    def test_plain_viewkey(self):
        self.assertEqual(server.viewkey_from("0123456789abc"), "0123456789abc")

    def test_viewkey_in_url(self):
        url = "https://www.pornhub.com/view_video.php?viewkey=abcdef0123456"
        self.assertEqual(server.viewkey_from(url), "abcdef0123456")

    def test_invalid(self):
        self.assertEqual(server.viewkey_from("nope"), "")


class TargetTests(unittest.TestCase):
    def test_search_term(self):
        self.assertEqual(
            server.normalize_target("pakistani"),
            "/video/search?search=pakistani",
        )

    def test_categories_target(self):
        self.assertEqual(server.normalize_target("categories"), "/categories")
        self.assertEqual(server.normalize_target("/categories"), "/categories")
        self.assertEqual(server.normalize_target("category"), "/categories")
        self.assertEqual(server.normalize_target("categories/babe"), "/categories/babe")

    def test_allowed_url(self):
        self.assertEqual(
            server.normalize_target("https://www.pornhub.com/video?o=mv"),
            "/video?o=mv",
        )

    def test_plain_viewkey_becomes_video_page(self):
        self.assertEqual(
            server.normalize_target("0123456789abc"),
            "/view_video.php?viewkey=0123456789abc",
        )

    def test_foreign_host_rejected(self):
        with self.assertRaises(server.ResolveError):
            server.normalize_target("https://example.com/video")

    def test_with_params(self):
        path = server.with_params("/video?o=mv", hd=True, order="tr", page="2")
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
        self.assertEqual(q["hd"], ["1"])
        self.assertEqual(q["o"], ["tr"])
        self.assertEqual(q["page"], ["2"])


class CardParsingTests(unittest.TestCase):
    HTML = """
    <ul>
      <li class="pcVideoListItem" data-video-vkey="0123456789abc">
        <a href="/view_video.php?viewkey=0123456789abc" title="Test &amp; Video">x</a>
        <var class="duration">12:34</var>
        <img data-image="https://ei.phncdn.com/thumb.jpg">
        <div data-mediabook="https://ei.phncdn.com/preview.webm"></div>
      </li>
    </ul>
    """

    def test_parse_cards(self):
        items = server.parse_cards(self.HTML)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["vk"], "0123456789abc")
        self.assertEqual(item["title"], "Test & Video")
        self.assertEqual(item["dur"], "12:34")
        self.assertTrue(item["image"].startswith("/img?u="))
        self.assertTrue(item["prev"].startswith("/preview?u="))

    def test_parse_cards_with_metadata(self):
        html = """
        <li class="pcVideoListItem" data-video-vkey="0123456789abc">
          <a href="/view_video.php?viewkey=0123456789abc" title="Sample 1080p Video">x</a>
          <var class="duration">05:20</var>
          <img data-image="https://ei.phncdn.com/thumb.jpg">
          <div class="usernameWrap"><a href="/model/test">SuperModel</a></div>
          <span class="views"><var>500K</var> views</span>
        </li>
        """
        items = server.parse_cards(html)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["views"], "500K")
        self.assertEqual(items[0]["uploader"], "SuperModel")
        self.assertTrue(items[0]["hd"])

    def test_parse_next(self):
        html = '<link rel="next" href="/video?page=2">'
        self.assertEqual(server.parse_next(html), "/video?page=2")

    def test_parse_next_fallback(self):
        html = '<li class="page_next"><a href="/video?page=3">Next</a></li>'
        self.assertEqual(server.parse_next(html), "/video?page=3")

    def test_parse_categories(self):
        html = """
        <li class="catPic" data-category="101">
          <a href="/video?c=101"><img src="https://ei.phncdn.com/cat101.jpg" /></a>
          <strong>Indian</strong>
          <span class="videoCount"><var>15,605</var> Videos</span>
        </li>
        """
        cats = server.parse_categories(html)
        self.assertEqual(len(cats), 1)
        self.assertEqual(cats[0]["name"], "Indian")
        self.assertEqual(cats[0]["count"], "15,605")
        self.assertTrue(cats[0]["image"].startswith("/img?u="))


class JobManagerTests(unittest.TestCase):
    def test_job_persistence_and_removal(self):
        import tempfile
        orig_file = server.JOBS_FILE
        try:
            with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
                temp_path = tf.name
            server.JOBS_FILE = temp_path
            with server._jobs_lock:
                server._jobs = [
                    {"id": 99, "vk": "0123456789abc", "q": "720", "title": "Test Vid",
                     "path": "/tmp/test.mp4", "total": 1000, "have": 500, "status": "paused",
                     "speed": 0, "error": "", "_pause": True, "_cancel": False}
                ]
            server.save_jobs()
            with server._jobs_lock:
                server._jobs = []
            server.load_jobs()
            snaps = server.jobs_snapshot()
            self.assertEqual(len(snaps), 1)
            self.assertEqual(snaps[0]["id"], 99)
            self.assertEqual(snaps[0]["status"], "paused")

            # Test remove_job
            self.assertTrue(server.remove_job(99))
            self.assertEqual(len(server.jobs_snapshot()), 0)
        finally:
            server.JOBS_FILE = orig_file
            if os.path.exists(temp_path):
                os.remove(temp_path)


class JobControlTests(unittest.TestCase):
    """Pause/cancel must not nest the jobs lock via save_jobs()."""

    def setUp(self):
        self.orig_file = server.JOBS_FILE
        self.tmp = tempfile.mktemp(suffix=".json")
        server.JOBS_FILE = self.tmp
        with server._jobs_lock:
            self.orig_jobs = server._jobs
            server._jobs = [
                {"id": 1, "vk": "0123456789abc", "q": "720", "title": "Test Vid",
                 "path": "/tmp/does-not-exist.mp4", "total": 1000, "have": 0,
                 "status": "running", "speed": 0, "error": "",
                 "_pause": False, "_cancel": False}
            ]

    def tearDown(self):
        with server._jobs_lock:
            server._jobs = self.orig_jobs
        server.JOBS_FILE = self.orig_file
        if os.path.exists(self.tmp):
            os.remove(self.tmp)

    def _call_with_timeout(self, fn, *args):
        result = []
        t = threading.Thread(target=lambda: result.append(fn(*args)), daemon=True)
        t.start()
        t.join(2)
        self.assertFalse(t.is_alive(), f"{fn.__name__} deadlocked")
        return result[0]

    def test_pause_returns(self):
        self.assertTrue(self._call_with_timeout(server.pause_job, 1))
        self.assertEqual(server.jobs_snapshot()[0]["status"], "paused")

    def test_cancel_returns(self):
        self.assertTrue(self._call_with_timeout(server.cancel_job, 1))
        self.assertEqual(server.jobs_snapshot()[0]["status"], "canceled")


class MediaTests(unittest.TestCase):
    def test_quality_label_falls_back_to_height(self):
        self.assertEqual(
            server._stream_quality({"quality": None, "height": 720}), "720"
        )

    def test_pick_media_numeric_match(self):
        info = {"_urls": {"720p": "a", "1080": "b"}}
        self.assertEqual(server.pick_media(info, "720"), ("720p", "a"))
        self.assertEqual(server.pick_media(info, "best"), ("1080", "b"))

    def test_pick_media_empty(self):
        with self.assertRaises(server.ResolveError):
            server.pick_media({"_urls": {}}, "best")

    def test_safe_name_is_bounded(self):
        name = server.safe_name("A" * 500, "1080")
        self.assertLessEqual(len(name.encode("utf-8")), 240 + len(" [1080p]"))
        self.assertTrue(name.endswith(" [1080p]"))

    def test_safe_name_strips_path_characters(self):
        self.assertNotIn("/", server.safe_name("a/b:c*?", "720"))


if __name__ == "__main__":
    unittest.main()
