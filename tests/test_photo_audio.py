import asyncio
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import urlparse, unquote
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bot  # noqa: E402

IG = "https://www.instagram.com/p/ABC123xyz/"
TT = "https://www.tiktok.com/@demo/photo/1234567890"
IG_AUDIO = "https://scontent.cdninstagram.com/audio/song.m4a?token=demo"
TT_AUDIO = "https://v19.tiktokcdn-us.com/audio/song.mp3"
IMAGE = "https://scontent.cdninstagram.com/image/photo.jpg"


def page(media):
    return '<script type="application/json">' + json.dumps({"media": media}) + "</script>"


def photo():
    return {"media_type": 1, "image_versions2": {"candidates": [{"url": IMAGE}]}}


def music(url=IG_AUDIO):
    return {
        "music_info": {
            "music_asset_info": {
                "title": "Canción de prueba",
                "progressive_download_url": url,
            }
        }
    }


class PhotoAudioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture_dir = tempfile.TemporaryDirectory()
        root = Path(cls.fixture_dir.name)
        cls.audio_path = root / "tone.m4a"
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-y", "-v", "error",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=0.4",
                "-c:a", "aac", str(cls.audio_path),
            ],
            check=True, capture_output=True,
        )
        cls.audio = cls.audio_path.read_bytes()
        image = root / "image.jpg"
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-y", "-v", "error",
                "-f", "lavfi", "-i", "color=c=blue:s=16x16",
                "-frames:v", "1", str(image),
            ],
            check=True, capture_output=True,
        )
        cls.image = image.read_bytes()

    @classmethod
    def tearDownClass(cls):
        cls.fixture_dir.cleanup()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.replies = []
        self.sent_photos = []
        self.sent_audio = []
        self.fetched = []
        self.media = {"code": "ABC123xyz", **photo()}
        self.expire_once = False

        async def reply_text(text, reply_markup=None):
            self.replies.append((text, reply_markup))
            return SimpleNamespace(delete=mock.AsyncMock())

        async def reply_photo(**kwargs):
            self.sent_photos.append(Path(kwargs["photo"]).read_bytes())

        async def send_media_group(**kwargs):
            for item in kwargs["media"]:
                self.sent_photos.append(Path(unquote(urlparse(item.media).path)).read_bytes())

        async def send_audio(**kwargs):
            path = Path(kwargs["audio"])
            self.sent_audio.append({
                "suffix": path.suffix,
                "data": path.read_bytes(),
                "title": kwargs["title"],
                "chat_id": kwargs["chat_id"],
            })

        self.message = SimpleNamespace(
            reply_text=reply_text,
            reply_photo=reply_photo,
            reply_video=mock.AsyncMock(),
            reply_document=mock.AsyncMock(),
        )
        self.chat = SimpleNamespace(id=12345)
        self.update = SimpleNamespace(message=self.message, effective_chat=self.chat)
        self.context = SimpleNamespace(bot=SimpleNamespace(
            send_chat_action=mock.AsyncMock(),
            send_media_group=send_media_group,
            send_audio=send_audio,
            send_message=mock.AsyncMock(),
        ))

        bot.PENDING.clear()
        patches = [
            mock.patch.object(bot, "TMP_DIR", self.root),
            mock.patch.object(bot, "cookies_for", return_value=None),
            mock.patch.object(bot, "is_owner", return_value=True),
            mock.patch.object(bot, "_safe_fetch", side_effect=self.fetch),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.clear_pending)

    def clear_pending(self):
        for key in list(bot.PENDING):
            bot._drop_pending(key)

    def fetch(self, url, suffixes, limit):
        self.fetched.append(url)
        if url == IG:
            return page(self.media).encode()
        if url == IMAGE:
            return self.image
        if url in (IG_AUDIO, TT_AUDIO, IG_AUDIO + "&fresh=1"):
            if self.expire_once and url == IG_AUDIO:
                self.expire_once = False
                self.media["music_metadata"] = music(IG_AUDIO + "&fresh=1")
                raise OSError("expired")
            return self.audio
        raise AssertionError("unexpected fetch")

    def send_public(self):
        with mock.patch.object(bot, "download_with_gallery_dl", side_effect=RuntimeError("401")),              mock.patch.object(bot, "download_video", side_effect=RuntimeError("no video")):
            asyncio.run(bot.send_for_url(self.update, self.context, IG))

    def offers(self):
        return [(text, markup) for text, markup in self.replies if text == "¿También quiere el audio?"]

    def callback(self, chat_id=12345):
        offers = self.offers()
        self.assertEqual(len(offers), 1, self.replies)
        button = offers[0][1].inline_keyboard[0][0]
        self.assertEqual(button.text, "Audio MP3")
        query = SimpleNamespace(
            data=button.callback_data,
            answer=mock.AsyncMock(),
            edit_message_text=mock.AsyncMock(),
        )
        update = SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=chat_id))
        asyncio.run(bot.on_audio_button(update, self.context))
        return query

    def assert_mp3(self):
        self.assertEqual(len(self.sent_audio), 1)
        sent = self.sent_audio[0]
        self.assertEqual(sent["suffix"], ".mp3")
        self.assertEqual(sent["chat_id"], 12345)
        path = self.root / "verify.mp3"
        path.write_bytes(sent["data"])
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name",
             "-of", "csv=p=0", str(path)],
            check=True, capture_output=True, text=True,
        )
        self.assertEqual(proc.stdout.strip(), "mp3")
        path.unlink()
        self.assertEqual(bot.PENDING, {})
        self.assertEqual(list(self.root.iterdir()), [])

    def test_instagram_photo_with_audio_offers_and_sends_mp3(self):
        self.media["music_metadata"] = music()
        self.send_public()
        self.assertEqual(len(self.sent_photos), 1)
        self.assertNotIn(IG_AUDIO, self.fetched)  # descarga diferida hasta pulsar
        with mock.patch.object(bot, "download_audio") as video_audio:
            query = self.callback()
        video_audio.assert_not_called()
        query.edit_message_text.assert_awaited_with("Listo, aquí está el audio.")
        self.assertEqual(self.sent_audio[0]["title"], "Canción de prueba")
        self.assert_mp3()

    def test_instagram_carousel_with_audio_offers_and_sends_mp3(self):
        self.media = {
            "code": "ABC123xyz",
            "media_type": 8,
            "carousel_media": [photo(), photo(), photo()],
            "music_metadata": music(),
        }
        self.send_public()
        self.assertEqual(len(self.sent_photos), 3)
        self.callback()
        self.assert_mp3()

    def test_plain_photo_and_carousel_do_not_offer_audio(self):
        for carousel in (False, True):
            with self.subTest(carousel=carousel):
                self.replies.clear()
                self.media = {"code": "ABC123xyz", **photo()}
                if carousel:
                    self.media = {
                        "code": "ABC123xyz", "media_type": 8,
                        "carousel_media": [photo(), photo()],
                    }
                self.send_public()
                self.assertEqual(self.offers(), [])
                self.assertEqual(bot.PENDING, {})

    def test_music_attribution_without_downloadable_audio_does_not_offer(self):
        self.media["clips_music_attribution_info"] = {
            "song_name": "Canción con licencia", "artist_name": "Artista",
        }
        self.media["music_metadata"] = music(None)
        self.send_public()
        self.assertEqual(len(self.sent_photos), 1)
        self.assertEqual(self.offers(), [])

    def test_original_sound_and_dash_audio(self):
        original = {
            "clips_metadata": {
                "original_sound_info": {
                    "original_audio_title": "Audio original",
                    "progressive_download_url": IG_AUDIO,
                }
            }
        }
        self.assertEqual(bot._ig_audio(original)["urls"], [IG_AUDIO])
        manifest = (
            '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period>'
            '<AdaptationSet contentType="video"><Representation bandwidth="9000">'
            '<BaseURL>https://scontent.cdninstagram.com/video.mp4</BaseURL>'
            '</Representation></AdaptationSet>'
            '<AdaptationSet contentType="audio"><Representation bandwidth="128000">'
            '<BaseURL>https://scontent.cdninstagram.com/audio/song.m4a?token=demo</BaseURL>'
            '</Representation></AdaptationSet></Period></MPD>'
        )
        self.media["music_metadata"] = {
            "music_info": {"music_asset_info": {"dash_manifest": manifest}}
        }
        self.send_public()
        self.callback()
        self.assert_mp3()

    def test_unrelated_or_unsafe_audio_is_ignored(self):
        unrelated = page({
            "code": "ABC123xyz", **photo(),
        }) + page({"code": "OTHER12345", "music_metadata": music()})
        self.assertIsNone(bot._ig_page_audio(unrelated, "ABC123xyz"))
        for url in (
            "http://scontent.cdninstagram.com/a.mp3",
            "https://127.0.0.1/a.mp3",
            "https://cdninstagram.com.evil.example/a.mp3",
        ):
            self.assertIsNone(bot._ig_audio({"music_metadata": music(url)}))
        self.assertIsNone(bot._ig_audio({
            "video_dash_manifest": "<MPD/>",
            "user": {"audio_url": IG_AUDIO},
        }))

    def test_expired_audio_url_is_refreshed(self):
        self.media["music_metadata"] = music()
        self.send_public()
        self.expire_once = True
        self.callback()
        self.assertIn(IG_AUDIO + "&fresh=1", self.fetched)
        self.assert_mp3()

    def gallery_sender(self, url, audio=None, audio_name="000_audio.mp3", count=2):
        def gallery(link, folder):
            folder.mkdir(parents=True, exist_ok=True)
            for i in range(count):
                (folder / f"{i + 1:03d}_photo.jpg").write_bytes(self.image)
            if audio is not None:
                (folder / audio_name).write_bytes(audio)
                bot._write_photo_audio(folder, {
                    "file": audio_name,
                    "urls": [TT_AUDIO] if bot.is_tiktok(link) else [],
                    "title": "Música",
                }, checked=True)
            return bot._collect_media_files(folder)

        with mock.patch.object(bot, "download_with_gallery_dl", side_effect=gallery),              mock.patch.object(bot, "download_video") as video:
            asyncio.run(bot.send_for_url(self.update, self.context, url))
        video.assert_not_called()

    def test_tiktok_slideshow_caches_audio_and_sends_mp3(self):
        self.gallery_sender(TT, self.audio, audio_name="000_audio.mp4")
        self.assertEqual(len(self.sent_photos), 2)
        self.message.reply_video.assert_not_awaited()
        self.assertEqual(len(list(self.root.glob("pending-audio-*"))), 1)
        self.callback()
        self.assertEqual(self.fetched, [])
        self.assert_mp3()

    def test_tiktok_plain_photos_do_not_offer_audio(self):
        self.gallery_sender(TT)
        self.assertEqual(len(self.sent_photos), 2)
        self.assertEqual(self.offers(), [])

    def test_invalid_downloaded_audio_does_not_offer_audio(self):
        self.gallery_sender("https://www.pinterest.com/pin/123/", self.image)
        self.assertEqual(self.offers(), [])

    def test_gallery_instagram_metadata_offers_audio(self):
        def gallery(link, folder):
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / "001_photo.jpg"
            path.write_bytes(self.image)
            bot._write_photo_audio(folder, bot._ig_audio({"music_metadata": music()}), checked=True)
            return [path]

        with mock.patch.object(bot, "download_with_gallery_dl", side_effect=gallery):
            asyncio.run(bot.send_for_url(self.update, self.context, IG))
        self.callback()
        self.assert_mp3()

    def test_authenticated_fallback_for_instagram(self):
        with mock.patch.object(bot, "cookies_for", return_value=self.root / "cookies"),              mock.patch.object(bot, "_instagram_audio_ytdlp",
                               return_value={"urls": [IG_AUDIO], "title": "Con sesión"}) as lookup:
            self.send_public()
        lookup.assert_called_once_with(IG)
        self.callback()
        self.assert_mp3()

    def test_callback_rejects_other_chat_and_non_owner(self):
        self.media["music_metadata"] = music()
        self.send_public()
        self.callback(chat_id=999)
        with mock.patch.object(bot, "is_owner", return_value=False):
            self.callback()
        self.assertEqual(self.sent_audio, [])
        self.assertEqual(len(bot.PENDING), 1)

    def test_failed_conversion_keeps_pending_for_retry(self):
        self.media["music_metadata"] = music()
        self.send_public()
        with mock.patch.object(bot, "_safe_fetch", return_value=self.image):
            self.callback()
        self.assertEqual(self.sent_audio, [])
        self.assertEqual(len(bot.PENDING), 1)
        self.callback()
        self.assert_mp3()

    def test_expired_pending_removes_cached_audio(self):
        self.gallery_sender(TT, self.audio)
        job = next(iter(bot.PENDING.values()))
        cached = Path(job["photo_audio"]["cached"])
        self.assertTrue(cached.exists())
        job["ts"] = time.time() - bot.PENDING_TTL - 1
        bot.cleanup_pending()
        self.assertFalse(cached.exists())
        self.assertEqual(bot.PENDING, {})

    def test_existing_video_callback_still_uses_video_audio(self):
        async def offer():
            await bot._offer_audio_button(self.message, self.chat, IG, "Video")
        asyncio.run(offer())

        def fake_download(url, folder):
            out = folder / "video.mp3"
            return bot._convert_photo_audio(self.audio_path, folder), "Video"

        with mock.patch.object(bot, "download_audio", side_effect=fake_download) as download:
            self.callback()
        download.assert_called_once()
        self.assert_mp3()


class GalleryAudioCaptureTests(unittest.TestCase):
    def test_wrapper_captures_instagram_and_tiktok_metadata(self):
        from gallery_dl import job
        from gallery_dl.extractor.instagram import InstagramExtractor
        import gallery_dl

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def run_ig():
                InstagramExtractor._parse_post(SimpleNamespace(), {
                    "code": "ABC123xyz", "music_metadata": music(),
                })
                return 0

            with mock.patch.object(InstagramExtractor, "_parse_post", return_value={}),                  mock.patch.object(gallery_dl, "main", side_effect=run_ig),                  mock.patch("atexit.register"),                  mock.patch.object(job.DownloadJob, "handle_url"),                  mock.patch.object(sys, "argv", list(sys.argv)):
                bot._run_gallery_with_audio(str(root), [])
            self.assertEqual(bot._read_photo_audio(root)["urls"], [IG_AUDIO])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "000_audio.mp4"

            def handle(self, url, kwdict):
                if kwdict.get("type") == "audio":
                    audio.write_bytes(b"audio")
                    self.pathfmt = SimpleNamespace(realpath=str(audio))

            def run_tt():
                fake = SimpleNamespace(extractor=SimpleNamespace(category="tiktok"), pathfmt=None)
                job.DownloadJob.handle_url(fake, TT_AUDIO, {
                    "type": "audio", "post_type": "image",
                    "music": {"title": "TikTok music"},
                })
                return 0

            with mock.patch.object(InstagramExtractor, "_parse_post", return_value={}),                  mock.patch.object(gallery_dl, "main", side_effect=run_tt),                  mock.patch("atexit.register"),                  mock.patch.object(job.DownloadJob, "handle_url", handle),                  mock.patch.object(sys, "argv", list(sys.argv)):
                bot._run_gallery_with_audio(str(root), [])
            data = bot._read_photo_audio(root)
            self.assertEqual(data["file"], "000_audio.mp4")
            self.assertEqual(data["urls"], [TT_AUDIO])
            self.assertEqual(bot._collect_media_files(root), [])

    def test_gallery_command_uses_capture_wrapper(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "001.jpg").write_bytes(b"image")
            with mock.patch.object(bot, "cookies_for", return_value=None),                  mock.patch.object(bot.subprocess, "run",
                                   return_value=SimpleNamespace(stderr="", stdout="")) as run:
                bot.download_with_gallery_dl(TT, root)
                cmd = run.call_args.args[0]
                self.assertEqual(cmd[1:4], [str(bot.BASE / "bot.py"), "--gallery-audio", str(root)])
                self.assertEqual(cmd[-1], TT)
                bot.download_with_gallery_dl("https://x.com/user/status/123", root)
                self.assertEqual(run.call_args.args[0][1:3], ["-m", "gallery_dl"])


class YtdlpAudioCaptureTests(unittest.TestCase):
    def test_captures_raw_instagram_metadata_even_without_video(self):
        from yt_dlp.extractor.instagram import InstagramIE

        def extract(self, url):
            self._extract_product({
                "code": "ABC123xyz",
                **photo(),
                "music_metadata": music(),
            }, get_comments=False)
            raise RuntimeError("There is no video in this post")

        with mock.patch.object(bot, "cookies_for", return_value=None),              mock.patch.object(InstagramIE, "initialize"),              mock.patch.object(InstagramIE, "_real_extract", extract):
            audio = bot._instagram_audio_ytdlp(IG)
        self.assertEqual(audio["urls"], [IG_AUDIO])


if __name__ == "__main__":
    unittest.main()
