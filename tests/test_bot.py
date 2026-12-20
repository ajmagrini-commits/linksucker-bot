import base64
import json
import logging
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bot  # noqa: E402

logging.disable(logging.CRITICAL)

NETSCAPE = (
    "# Netscape HTTP Cookie File\n"
    ".instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\tvalor-de-prueba\n"
)


def touch(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class PlanDownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_instagram_gallery_401_falls_back_to_ytdlp(self):
        reel = "https://www.instagram.com/reel/ABC123xyz_/"
        video = touch(self.tmp / "v" / "reel.mp4")
        err = RuntimeError(
            "[instagram][error] HttpError: '401 Unauthorized' for 'https://www.instagram.com/api/v1/media/1/info/'"
        )
        with mock.patch.object(bot, "download_with_gallery_dl", side_effect=err), \
             mock.patch.object(bot, "download_video", return_value=(video, "t")) as dv, \
             mock.patch.object(bot, "download_instagram_public") as ig:
            items, title = bot.plan_download(reel, self.tmp)
        dv.assert_called_once()
        ig.assert_not_called()
        self.assertEqual(items, [(video, "video")])
        self.assertEqual(title, "t")

    def test_instagram_photo_uses_public_fallback(self):
        post = "https://www.instagram.com/p/BsOGulcndj-/"
        photo = touch(self.tmp / "ig" / "001.jpg")
        gerr = RuntimeError("'401 Unauthorized'")
        yerr = RuntimeError("ERROR: [Instagram] BsOGulcndj-: There is no video in this post")
        with mock.patch.object(bot, "download_with_gallery_dl", side_effect=gerr), \
             mock.patch.object(bot, "download_video", side_effect=yerr), \
             mock.patch.object(bot, "download_instagram_public", return_value=([(photo, "photo")], "")) as ig:
            items, _ = bot.plan_download(post, self.tmp)
        ig.assert_called_once()
        self.assertEqual(items, [(photo, "photo")])

    def test_private_error_only_after_all_extractors_fail(self):
        post = "https://www.instagram.com/p/BsOGulcndj-/"
        with mock.patch.object(bot, "download_with_gallery_dl", side_effect=RuntimeError("401 Unauthorized")), \
             mock.patch.object(bot, "download_video", side_effect=RuntimeError("There is no video in this post")), \
             mock.patch.object(bot, "download_instagram_public", side_effect=RuntimeError("login required")):
            with self.assertRaises(RuntimeError) as ctx:
                bot.plan_download(post, self.tmp)
        self.assertIn("privado", bot.human_error(ctx.exception))

    def test_non_instagram_does_not_use_public_fallback(self):
        with mock.patch.object(bot, "download_with_gallery_dl", side_effect=RuntimeError("x")), \
             mock.patch.object(bot, "download_video", side_effect=RuntimeError("y")), \
             mock.patch.object(bot, "download_instagram_public") as ig:
            with self.assertRaises(RuntimeError):
                bot.plan_download("https://www.tiktok.com/@a/video/1", self.tmp)
        ig.assert_not_called()


def ig_page(media: dict) -> str:
    blob = json.dumps({"require": [["x", {"media": media}]]})
    return f'<html><script type="application/json" data-x="1">{blob}</script></html>'


def cdn(name: str, stp: str) -> str:
    return f"https://scontent-iad3-1.cdninstagram.com/v/t51/{name}.jpg?stp={stp}&oh=abc"


JPEG = b"\xff\xd8\xff\xe0" + b"0" * 50
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"0" * 50


class InstagramPublicTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_shortcode_parsing(self):
        cases = {
            "https://www.instagram.com/p/BsOGulcndj-/": "BsOGulcndj-",
            "https://instagram.com/natgeo/p/DhG3c_rDEuu/?img_index=1": "DhG3c_rDEuu",
            "https://www.instagram.com/reel/DhGk5h5NZun/": "DhGk5h5NZun",
            "https://www.instagram.com/natgeo/": None,
            "https://evil.com/p/BsOGulcndj-/": None,
            "https://instagram.com.evil.com/p/BsOGulcndj-/": None,
        }
        for url, expected in cases.items():
            self.assertEqual(bot.instagram_shortcode(url), expected, url)

    def test_single_photo_picks_full_resolution(self):
        media = {
            "code": "BsOGulcndj-",
            "media_type": 1,
            "image_versions2": {"candidates": [
                {"url": cdn("a", "dst-jpg_e35_s480x480_tt6")},
                {"url": cdn("a", "dst-jpg_e35_tt6")},
                {"url": cdn("a", "c1.0.3.3a_dst-jpg_e35_s640x640_tt6")},
            ]},
        }
        fetched = []

        def fake(url, suffixes, limit):
            fetched.append(url)
            if "instagram.com/p/" in url:
                return ig_page(media).encode()
            return JPEG

        with mock.patch.object(bot, "_safe_fetch", side_effect=fake):
            items, _ = bot.download_instagram_public("https://www.instagram.com/p/BsOGulcndj-/", self.tmp)
        self.assertEqual([k for _, k in items], ["photo"])
        self.assertIn("stp=dst-jpg_e35_tt6", fetched[1])
        self.assertEqual(items[0][0].read_bytes(), JPEG)

    def test_carousel_photos_and_videos(self):
        media = {
            "code": "DhEHLtHEnhf",
            "media_type": 8,
            "carousel_media": [
                {"media_type": 1, "image_versions2": {"candidates": [{"url": cdn("p1", "dst-jpg_e35_tt6")}]}},
                {"media_type": 2, "video_versions": [{"type": 101, "url": "https://scontent.cdninstagram.com/v/v1.mp4"}],
                 "image_versions2": {"candidates": [{"url": cdn("thumb", "dst-jpg_e35_tt6")}]}},
            ],
        }

        def fake(url, suffixes, limit):
            if "/p/" in url and "www.instagram.com" in url:
                return ig_page(media).encode()
            return MP4 if url.endswith(".mp4") else JPEG

        with mock.patch.object(bot, "_safe_fetch", side_effect=fake):
            items, _ = bot.download_instagram_public("https://www.instagram.com/p/DhEHLtHEnhf/", self.tmp)
        self.assertEqual([k for _, k in items], ["photo", "video"])

    def test_safe_fetch_rejects_foreign_hosts(self):
        for url in (
            "http://www.instagram.com/p/x/",
            "https://evil.com/p/x/",
            "https://instagram.com.evil.com/",
            "https://127.0.0.1/",
        ):
            with self.assertRaises(RuntimeError):
                bot._safe_fetch(url, ("instagram.com",), 1000)
        with self.assertRaises(RuntimeError):
            bot._safe_fetch("https://example.com/a.jpg", ("cdninstagram.com", "fbcdn.net"), 1000)

    def test_redirect_to_foreign_host_blocked(self):
        h = bot._SafeRedirect(("cdninstagram.com", "fbcdn.net"))
        with self.assertRaises(Exception):
            h.redirect_request(None, None, 302, "", {}, "https://169.254.169.254/latest")


class YouTubeTests(unittest.TestCase):
    def test_youtube_urls_supported(self):
        for url in (
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://youtu.be/jNQXAC9IVRw",
            "https://www.youtube.com/shorts/dQw4w9WgXcQ",
            "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
            "mira https://youtube.com/watch?v=dQw4w9WgXcQ",
        ):
            self.assertIsNotNone(bot.extract_url(url), url)
            self.assertTrue(bot.is_youtube(bot.extract_url(url)))
        self.assertIsNone(bot.extract_url("https://notyoutube.com.example.org/x"))
        self.assertFalse(bot.is_youtube("https://www.instagram.com/p/x/"))
        self.assertIn("YouTube", bot.START_TEXT)

    def test_youtube_format_selection_and_clients(self):
        first = bot.YOUTUBE_FORMAT_TRIES[0]
        self.assertIn("vcodec^=avc1", first)
        self.assertIn("filesize<48M", first)
        self.assertIn("acodec^=mp4a", first)
        opts = bot.ytdlp_opts("/tmp/x.%(ext)s", "https://youtu.be/jNQXAC9IVRw")
        self.assertEqual(
            opts["extractor_args"]["youtube"]["player_client"],
            ["default", "web_embedded", "mweb"],
        )
        self.assertNotIn("extractor_args", bot.ytdlp_opts("/tmp/x.%(ext)s", "https://www.tiktok.com/@a/video/1"))

    def test_youtube_skips_gallery_dl(self):
        tmp = Path(tempfile.mkdtemp())
        video = touch(tmp / "v" / "y.mp4")
        with mock.patch.object(bot, "download_with_gallery_dl") as gdl, \
             mock.patch.object(bot, "download_video", return_value=(video, "t")):
            items, _ = bot.plan_download("https://youtu.be/jNQXAC9IVRw", tmp)
        gdl.assert_not_called()
        self.assertEqual(items, [(video, "video")])


class CookieTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        for k in ("COOKIES_B64", "INSTAGRAM_COOKIES_B64", "YOUTUBE_COOKIES_B64"):
            os.environ.pop(k, None)
        self.path_patch = mock.patch.object(bot, "COOKIES_PATH", self.dir / "cookies.txt")
        self.path_patch.start()
        bot._COOKIE_ENV_FILES.clear()
        bot._COOKIES_PREPARED = False

    def tearDown(self):
        for p in bot._COOKIE_ENV_FILES.values():
            p.unlink(missing_ok=True)
        bot._COOKIE_ENV_FILES.clear()
        bot._COOKIES_PREPARED = False
        self.path_patch.stop()
        self.env.stop()

    def test_b64_decoded_to_0600_file(self):
        os.environ["COOKIES_B64"] = base64.b64encode(NETSCAPE.encode()).decode()
        bot.prepare_cookie_env()
        p = bot._COOKIE_ENV_FILES["COOKIES_B64"]
        self.assertEqual(p.read_text(), NETSCAPE)
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        self.assertEqual(bot.cookies_for("https://www.tiktok.com/@a/video/1"), p)

    def test_site_specific_overrides_generic(self):
        os.environ["COOKIES_B64"] = base64.b64encode(NETSCAPE.encode()).decode()
        os.environ["YOUTUBE_COOKIES_B64"] = base64.b64encode((NETSCAPE + "# yt\n").encode()).decode()
        bot.prepare_cookie_env()
        self.assertEqual(bot.cookies_for("https://youtu.be/x"), bot._COOKIE_ENV_FILES["YOUTUBE_COOKIES_B64"])
        self.assertEqual(bot.cookies_for("https://www.instagram.com/p/x/"), bot._COOKIE_ENV_FILES["COOKIES_B64"])

    def test_falls_back_to_cookies_path(self):
        self.assertIsNone(bot.cookies_for(None))
        legacy = touch(self.dir / "cookies.txt", NETSCAPE.encode())
        self.assertEqual(bot.cookies_for("https://www.instagram.com/p/x/"), legacy)
        os.environ["COOKIES_B64"] = "esto no es base64 válido!!"
        bot.prepare_cookie_env()
        self.assertEqual(bot.cookies_for(None), legacy)

    def test_cookie_file_passed_to_ytdlp(self):
        legacy = touch(self.dir / "cookies.txt", NETSCAPE.encode())
        self.assertEqual(bot.ytdlp_opts("/tmp/x", "https://youtu.be/x")["cookiefile"], str(legacy))


class LoggingTests(unittest.TestCase):
    def test_sanitize_strips_urls_and_secrets(self):
        err = RuntimeError(
            "ERROR: [Instagram] x: '401 Unauthorized' for 'https://www.instagram.com/api/v1/media/1/info/?token=abc' "
            "Cookie: sessionid=SECRETVALUE; csrftoken=XYZ " + "A" * 60
        )
        out = bot.describe_error(err)
        self.assertTrue(out.startswith("RuntimeError: "))
        self.assertNotIn("https://", out)
        self.assertNotIn("SECRETVALUE", out)
        self.assertNotIn("XYZ", out)
        self.assertNotIn("A" * 60, out)
        self.assertIn("401 Unauthorized", out)

    def test_sanitize_truncates(self):
        self.assertLessEqual(len(bot.sanitize_error("palabra " * 200)), 301)

    def test_bot_check_message(self):
        msg = bot.human_error("Sign in to confirm you’re not a bot.")
        self.assertIn("YouTube", msg)


if __name__ == "__main__":
    unittest.main()


def test_send_for_url_offers_audio_on_mixed_media_with_video(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    replies = []

    class FakeStatus:
        async def delete(self):
            pass

    class FakeMessage:
        async def reply_text(self, text, reply_markup=None):
            replies.append((text, reply_markup))
            return FakeStatus()

    async def fake_send_media_items(message, chat, context, items, title):
        pass

    async def fake_chat_action(*args, **kwargs):
        pass

    vid = tmp_path / "clip.mp4"
    img = tmp_path / "cover.jpg"
    vid.write_bytes(b"mp4")
    img.write_bytes(b"jpg")

    monkeypatch.setattr(bot, "TMP_DIR", tmp_path)
    monkeypatch.setattr(bot, "plan_download", lambda url, work: ([(img, "photo"), (vid, "video")], "Demo"))
    monkeypatch.setattr(bot, "_send_media_items", fake_send_media_items)

    update = SimpleNamespace(message=FakeMessage(), effective_chat=SimpleNamespace(id=12345))
    context = SimpleNamespace(bot=SimpleNamespace(send_chat_action=fake_chat_action))

    asyncio.run(bot.send_for_url(update, context, "https://www.instagram.com/p/ABC123/"))
    assert any(text == "¿También quiere el audio?" and markup is not None for text, markup in replies)


def test_send_for_url_skips_audio_on_photos_only(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    replies = []

    class FakeStatus:
        async def delete(self):
            pass

    class FakeMessage:
        async def reply_text(self, text, reply_markup=None):
            replies.append((text, reply_markup))
            return FakeStatus()

    async def fake_send_media_items(message, chat, context, items, title):
        pass

    async def fake_chat_action(*args, **kwargs):
        pass

    img = tmp_path / "only.jpg"
    img.write_bytes(b"jpg")

    monkeypatch.setattr(bot, "TMP_DIR", tmp_path)
    monkeypatch.setattr(bot, "plan_download", lambda url, work: ([(img, "photo")], "Foto"))
    monkeypatch.setattr(bot, "_send_media_items", fake_send_media_items)

    update = SimpleNamespace(message=FakeMessage(), effective_chat=SimpleNamespace(id=12345))
    context = SimpleNamespace(bot=SimpleNamespace(send_chat_action=fake_chat_action))

    asyncio.run(bot.send_for_url(update, context, "https://www.instagram.com/p/PHOTO1/"))
    assert not any(text == "¿También quiere el audio?" for text, _ in replies)
