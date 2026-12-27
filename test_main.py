"""Run: python -m unittest -v   (no network: YouTube calls are replaced)"""

import base64
import os
import unittest
from unittest import mock

import main

COOKIES = (
    "# Netscape HTTP Cookie File\n"
    ".youtube.com\tTRUE\t/\tTRUE\t1900000000\tSAPISID\tabc\n"
    ".youtube.com\tTRUE\t/\tTRUE\t1900000000\tVISITOR_INFO1_LIVE\txyz\n"
)
VISITOR_ONLY = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t1900000000\tVISITOR_INFO1_LIVE\txyz\n"


class Base(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"API_KEY": "k1", "YT_COOKIES": COOKIES}, clear=False)
        self.env.start()
        main._cookie_path = None
        main._check.update(at=0.0, body=None)
        self.c = main.app.test_client()

    def tearDown(self):
        self.env.stop()


class VideoId(unittest.TestCase):
    def test_links(self):
        for url in [
            "https://www.youtube.com/watch?v=PMCu0JtizCk",
            "https://youtube.com/watch?v=PMCu0JtizCk&t=10",
            "https://youtu.be/PMCu0JtizCk?si=x",
            "https://www.youtube.com/shorts/PMCu0JtizCk",
            "https://m.youtube.com/watch?v=PMCu0JtizCk",
            "PMCu0JtizCk",
        ]:
            self.assertEqual(main.video_id(url), "PMCu0JtizCk", url)

    def test_not_youtube(self):
        for url in ["", None, "https://example.com/watch?v=PMCu0JtizCk", "https://youtube.com/watch?v=short", "x" * 30]:
            self.assertIsNone(main.video_id(url), url)


class Cookies(Base):
    def test_pasted_and_base64_both_read(self):
        self.assertIn("SAPISID", main.cookie_text(COOKIES))
        self.assertIn("SAPISID", main.cookie_text(base64.b64encode(COOKIES.encode()).decode()))
        self.assertEqual(main.cookie_text(""), "")

    def test_signed_in_detection(self):
        self.assertTrue(main.signed_in_cookies())
        with mock.patch.dict(os.environ, {"YT_COOKIES": VISITOR_ONLY}):
            self.assertFalse(main.signed_in_cookies())

    def test_cookie_file_is_private_and_used(self):
        path = main.cookie_file()
        self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
        self.assertEqual(main.ydl_options("/tmp")["cookiefile"], path)


class Download(Base):
    def test_key_required(self):
        self.assertEqual(self.c.get("/download_audio?url=PMCu0JtizCk").status_code, 401)
        self.assertEqual(self.c.get("/download_audio?url=PMCu0JtizCk&key=nope").status_code, 401)
        with mock.patch.dict(os.environ, {"API_KEY": ""}):
            self.assertEqual(self.c.get("/download_audio?url=PMCu0JtizCk&key=").status_code, 500)

    def test_header_key_works(self):
        with mock.patch.object(main, "fetch_audio", side_effect=self._fake):
            r = self.c.get("/download_audio?url=PMCu0JtizCk", headers={"X-API-Key": "k1"})
        self.assertEqual(r.status_code, 200)

    def _fake(self, vid, out_dir, *rest):
        p = os.path.join(out_dir, vid + ".m4a")
        with open(p, "wb") as f:
            f.write(b"\0" * 5000)
        return p

    def test_audio_returned_as_audio_and_temp_cleaned(self):
        seen = {}

        def fake(vid, out_dir, *rest):
            seen["dir"] = out_dir
            return self._fake(vid, out_dir)

        with mock.patch.object(main, "fetch_audio", side_effect=fake):
            r = self.c.get("/download_audio?url=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3DPMCu0JtizCk&key=k1")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.mimetype, "audio/mp4")  # ReelMatrix rejects json/html/text
            self.assertEqual(len(r.data), 5000)
            r.close()
        self.assertFalse(os.path.exists(seen["dir"]))

    def test_bad_link_400(self):
        self.assertEqual(self.c.get("/download_audio?url=https://example.com&key=k1").status_code, 400)

    def test_bot_check_is_503_and_names_the_fix(self):
        err = main.yt_dlp.utils.DownloadError("ERROR: [youtube] PMCu0JtizCk: Sign in to confirm you're not a bot.")
        with mock.patch.object(main.yt_dlp, "YoutubeDL", side_effect=err):
            r = self.c.get("/download_audio?url=PMCu0JtizCk&key=k1")
        self.assertEqual(r.status_code, 503)  # ReelMatrix retries 5xx
        self.assertIn("sign-in expired", r.get_json()["error"])
        self.assertNotIn("abc", r.get_data(as_text=True))  # cookie values never echoed

    def test_no_cookies_message(self):
        err = main.yt_dlp.utils.DownloadError("Sign in to confirm you're not a bot")
        with mock.patch.dict(os.environ, {"YT_COOKIES": ""}), mock.patch.object(main.yt_dlp, "YoutubeDL", side_effect=err):
            r = self.c.get("/download_audio?url=PMCu0JtizCk&key=k1")
        self.assertIn("no sign-in cookies", r.get_json()["error"])

    def test_server_block_shapes_are_503(self):
        for msg in ["ERROR: The downloaded file is empty", "ERROR: [youtube] x: Requested format is not available. Use --list-formats",
                    "ERROR: unable to download video data: HTTP Error 403: Forbidden", "ERROR: [youtube] x: Please sign in."]:
            self.assertIsInstance(main.classify(main.yt_dlp.utils.DownloadError(msg)), main.Blocked, msg)

    def test_gone_is_404(self):
        err = main.yt_dlp.utils.DownloadError("ERROR: [youtube] PMCu0JtizCk: Video unavailable. This video has been removed")
        with mock.patch.object(main.yt_dlp, "YoutubeDL", side_effect=err):
            self.assertEqual(self.c.get("/download_audio?url=PMCu0JtizCk&key=k1").status_code, 404)

    def test_other_error_500_json(self):
        with mock.patch.object(main, "fetch_audio", side_effect=RuntimeError("boom")):
            r = self.c.get("/download_audio?url=PMCu0JtizCk&key=k1")
        self.assertEqual(r.status_code, 500)
        self.assertIn("boom", r.get_json()["error"])


class Health(Base):
    def test_plain_health_no_youtube_call(self):
        with mock.patch.object(main, "probe", side_effect=AssertionError("called")):
            b = self.c.get("/health").get_json()
        self.assertTrue(b["ok"] and b["cookies"] and b["signed_in_cookies"] and b["key_set"])
        self.assertNotIn("k1", str(b))

    def test_check_reports_and_caches(self):
        with mock.patch.object(main, "probe", return_value=123456) as p:
            self.assertEqual(self.c.get("/health?check=1").get_json()["youtube"], "ok")
            self.assertTrue(self.c.get("/health?check=1").get_json()["cached"])
            self.assertEqual(p.call_count, 1)

    def test_clients_parsed_and_passed(self):
        self.assertEqual(main.clients_from("TV, web_safari,bad name!,"), ["tv", "web_safari"])
        self.assertEqual(main.ydl_options("/tmp", ["tv"])["extractor_args"], {"youtube": {"player_client": ["tv"]}})
        self.assertNotIn("extractor_args", main.ydl_options("/tmp"))
        with mock.patch.dict(os.environ, {"YT_CLIENTS": "web_safari"}):
            self.assertEqual(main.ydl_options("/tmp")["extractor_args"]["youtube"]["player_client"], ["web_safari"])

    def test_clients_on_check_need_the_key(self):
        with mock.patch.object(main, "probe", return_value=1) as p:
            self.c.get("/health?check=1&clients=tv")
            self.assertEqual(p.call_args.args[1], None)  # no key: default clients
            b = self.c.get("/health?check=1&clients=tv&key=k1").get_json()
            self.assertEqual(p.call_args.args[1], ["tv"])
            self.assertEqual(b["clients"], ["tv"])

    def test_check_blocked(self):
        with mock.patch.object(main, "probe", side_effect=main.Blocked("bot")):
            b = self.c.get("/health?check=1").get_json()
        self.assertEqual(b["youtube"], "blocked")


if __name__ == "__main__":
    unittest.main()
