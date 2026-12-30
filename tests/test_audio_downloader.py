import base64
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(PROJECT_ROOT, 'src'))

import yt_dlp
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis

from downloader.audio_downloader import AudioDownloader, VorbisMetadataPP, _composer_tag, _vorbis_date
from yt_dlp.postprocessor import get_postprocessor


def _raw_vorbis_comments(ogg_path):
    """Extract raw 'KEY=value' byte strings from an Ogg OpusTags/Vorbis comment packet."""
    with open(ogg_path, 'rb') as fh:
        data = fh.read()
    pos = 0
    packets = []
    cur = b''
    while pos < len(data):
        assert data[pos:pos + 4] == b'OggS'
        nseg = data[pos + 26]
        segs = data[pos + 27:pos + 27 + nseg]
        bpos = pos + 27 + nseg
        for s in segs:
            cur += data[bpos:bpos + s]
            bpos += s
            if s < 255:
                packets.append(cur)
                cur = b''
        pos = bpos

    tags_pkt = packets[1]
    is_opus = tags_pkt.startswith(b'OpusTags')
    assert is_opus or tags_pkt.startswith(b'\x03vorbis')
    offset = 8 if is_opus else 7
    vendor_len = int.from_bytes(tags_pkt[offset:offset + 4], 'little')
    offset += 4 + vendor_len
    count = int.from_bytes(tags_pkt[offset:offset + 4], 'little')
    offset += 4
    comments = []
    for _ in range(count):
        clen = int.from_bytes(tags_pkt[offset:offset + 4], 'little')
        offset += 4
        comments.append(tags_pkt[offset:offset + clen])
        offset += clen
    return comments


def _decode_picture_block(b64_value):
    raw = base64.b64decode(b64_value)
    be32 = lambda data: struct.unpack('>I', data)[0]
    pic_type = be32(raw[0:4])
    mime_len = be32(raw[4:8])
    mime = raw[8:8 + mime_len].decode('ascii')
    pos = 8 + mime_len
    desc_len = be32(raw[pos:pos + 4])
    pos += 4 + desc_len
    width, height, _bpp, _colors, data_len = struct.unpack('>IIIII', raw[pos:pos + 20])
    pos += 20
    data = raw[pos:pos + data_len]
    assert len(data) == data_len
    return {
        'type': pic_type,
        'mime': mime,
        'width': width,
        'height': height,
        'data': data,
    }


class VorbisMetadataTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def _make_audio(self, ext):
        codec = 'libopus' if ext == 'opus' else 'libvorbis'
        path = os.path.join(self.tmpdir.name, f'sample.{ext}')
        subprocess.run([
            'ffmpeg', '-y', '-v', 'error',
            '-f', 'lavfi', '-i', 'sine=f=440:d=1',
            '-c:a', codec, path,
        ], check=True)
        return path

    def _make_large_thumb(self, name='thumb.webp'):
        # Detailed 1280x720 image: PNG conversion produces a payload whose base64
        # exceeds Linux's 128 KiB single-argument limit (the old ffmpeg failure).
        path = os.path.join(self.tmpdir.name, name)
        subprocess.run([
            'ffmpeg', '-y', '-v', 'error',
            '-f', 'lavfi', '-i', 'testsrc2=s=1280x720',
            '-frames:v', '1', path,
        ], check=True)
        return path

    def test_vorbis_date_prefers_release_date_and_formats_iso(self):
        self.assertEqual(_vorbis_date({'release_date': '20240426', 'upload_date': '20250625'}), '2024-04-26')
        self.assertEqual(_vorbis_date({'upload_date': '20250625'}), '2025-06-25')
        self.assertEqual(_vorbis_date({'release_year': 2023}), '2023')
        self.assertIsNone(_vorbis_date({}))

    def test_composer_prefers_explicit_fields_then_description_credits(self):
        self.assertEqual(_composer_tag({'composer': 'Jane Doe', 'description': 'Composer: Someone Else'}), 'Jane Doe')
        self.assertEqual(_composer_tag({'composers': ['A', 'B']}), 'A, B')
        self.assertEqual(
            _composer_tag({'description': 'Released on: 2024-04-26\nComposer: John Smith\nComposer: John Smith'}),
            'John Smith',
        )
        self.assertEqual(
            _composer_tag({'description': 'Composer/Lyricist: Ayşe Yılmaz'}),
            'Ayşe Yılmaz',
        )
        self.assertIsNone(_composer_tag({'description': 'Just a regular video description.'}))
        self.assertIsNone(_composer_tag({}))

    def test_opus_pipeline_embeds_large_cover_and_clean_metadata(self):
        path = self._make_audio('opus')
        thumb = self._make_large_thumb('cover.webp')

        # Simulate stale source stream tags that would shadow ffmpeg's -metadata.
        stale = OggOpus(path)
        stale['title'] = ['OLD VIDEO TITLE']
        stale['artist'] = ['OLD UPLOADER']
        stale.save()

        with yt_dlp.YoutubeDL({'quiet': True, 'no_warnings': True}) as ydl:
            ydl.add_post_processor(VorbisMetadataPP(ydl))
            ydl.add_post_processor(get_postprocessor('EmbedThumbnail')(ydl, already_have_thumbnail=False))
            info = {
                'filepath': path,
                'ext': 'opus',
                'vcodec': 'none',
                'acodec': 'opus',
                'title': 'Video Title (Official Video)',
                'track': 'Clean Track',
                'artist': 'Artist A',
                'artists': ['Artist A', 'Artist B'],
                'album': 'Test Album',
                'track_number': 3,
                'disc_number': 1,
                'genre': 'Electronic',
                'upload_date': '20250625',
                'release_date': '20240426',
                'webpage_url': 'https://www.youtube.com/watch?v=test123',
                'composer': None,
                'composers': None,
                'description': (
                    'Provided to YouTube by ONErpm\n\nTest Album\n\n'
                    'Composer Lyricist: Deniz Halit Gören\n'
                    'Composer Lyricist: Tolga Serbes\n\nAuto-generated by YouTube.'
                ),
                'thumbnails': [{'id': '44', 'url': 'https://example.com/thumb.webp', 'filepath': thumb, 'width': 1280, 'height': 720}],
            }
            ydl.post_process(path, info)

        tags = OggOpus(path)
        self.assertEqual(tags['title'], ['Clean Track'])
        self.assertEqual(tags['artist'], ['Artist A'])
        self.assertEqual(tags['album'], ['Test Album'])
        self.assertEqual(tags['tracknumber'], ['3'])
        self.assertEqual(tags['date'], ['2024-04-26'])
        self.assertEqual(tags['comment'], ['https://www.youtube.com/watch?v=test123'])
        self.assertEqual(tags['composer'], ['Deniz Halit Gören, Tolga Serbes'])
        for junk in ('purl', 'synopsis', 'description'):
            self.assertNotIn(junk, tags)

        pictures = tags.get('metadata_block_picture')
        self.assertTrue(pictures, 'METADATA_BLOCK_PICTURE missing')
        # Prove this cover would have failed via a CLI argument (128 KiB limit).
        self.assertGreater(len(pictures[0].encode('ascii')), 131072)
        pic = _decode_picture_block(pictures[0])
        self.assertEqual(pic['type'], 3)
        self.assertIn(pic['mime'], ('image/png', 'image/jpeg'))
        self.assertEqual((pic['width'], pic['height']), (1280, 720))
        if pic['mime'] == 'image/png':
            self.assertTrue(pic['data'].startswith(b'\x89PNG\r\n\x1a\n'))
        else:
            self.assertTrue(pic['data'].startswith(b'\xff\xd8'))

        probe = json.loads(subprocess.check_output([
            'ffprobe', '-v', 'error', '-show_entries', 'stream=codec_name,codec_type',
            '-of', 'json', path,
        ], text=True))
        audio_streams = [s for s in probe['streams'] if s['codec_type'] == 'audio']
        self.assertEqual(len(audio_streams), 1)
        self.assertEqual(audio_streams[0]['codec_name'], 'opus')

        # EmbedThumbnail deletes temporary cover files when already_have_thumbnail=False.
        self.assertFalse(os.path.exists(thumb))

        # Every field written on disk must use canonical UPPERCASE keys so strict
        # readers like Musicolet recognize ARTIST, TITLE, COMPOSER, etc.
        raw_comments = _raw_vorbis_comments(path)
        raw_keys = [c.split(b'=', 1)[0] for c in raw_comments]
        for expected in (b'TITLE', b'ARTIST', b'COMPOSER', b'ALBUM', b'DATE', b'COMMENT', b'METADATA_BLOCK_PICTURE'):
            self.assertIn(expected, raw_keys)
        for key in raw_keys:
            self.assertEqual(key, key.upper(), f'Non-uppercase Vorbis key written: {key!r}')

    def test_ogg_pipeline_embeds_cover_and_metadata(self):
        path = self._make_audio('ogg')
        thumb = self._make_large_thumb('cover.jpg')

        with yt_dlp.YoutubeDL({'quiet': True, 'no_warnings': True}) as ydl:
            ydl.add_post_processor(VorbisMetadataPP(ydl))
            ydl.add_post_processor(get_postprocessor('EmbedThumbnail')(ydl, already_have_thumbnail=False))
            ydl.post_process(path, {
                'filepath': path,
                'ext': 'ogg',
                'vcodec': 'none',
                'acodec': 'vorbis',
                'title': 'Ogg Song',
                'artist': 'Ogg Artist',
                'upload_date': '20240102',
                'thumbnails': [{'id': '1', 'url': 'https://example.com/thumb.jpg', 'filepath': thumb}],
            })

        tags = OggVorbis(path)
        self.assertEqual(tags['title'], ['Ogg Song'])
        self.assertEqual(tags['artist'], ['Ogg Artist'])
        self.assertEqual(tags['date'], ['2024-01-02'])
        self.assertTrue(tags.get('metadata_block_picture'))
        raw_keys = [c.split(b'=', 1)[0] for c in _raw_vorbis_comments(path)]
        self.assertIn(b'ARTIST', raw_keys)
        self.assertIn(b'METADATA_BLOCK_PICTURE', raw_keys)
        for key in raw_keys:
            self.assertEqual(key, key.upper())

    def test_download_registers_vorbis_pps_only_for_opus_and_ogg(self):
        cases = [
            ('opus', True, False),
            ('vorbis', True, False),
            ('aac', False, True),
            ('mp3', False, True),
        ]
        for codec, expect_vorbis, expect_manual in cases:
            with self.subTest(codec=codec):
                dl = AudioDownloader(self.tmpdir.name)
                fake_ydl = mock.MagicMock()
                fake_cm = mock.MagicMock()
                fake_cm.__enter__.return_value = fake_ydl
                fake_cm.__exit__.return_value = False

                with mock.patch('downloader.audio_downloader.yt_dlp.YoutubeDL', return_value=fake_cm) as ydl_cls, \
                        mock.patch.object(dl, '_embed_thumbnail_ffmpeg') as manual_embed:
                    dl.download('https://example.com/video', codec=codec)

                opts = ydl_cls.call_args[0][0]
                keys = [pp['key'] for pp in opts['postprocessors']]
                self.assertNotIn('add_metadata', opts)
                self.assertEqual(keys[0], 'FFmpegExtractAudio')
                self.assertEqual('FFmpegMetadata' in keys, not expect_vorbis)
                self.assertEqual(manual_embed.called, expect_manual)
                if expect_vorbis:
                    self.assertEqual(fake_ydl.add_post_processor.call_count, 2)
                    self.assertIsInstance(fake_ydl.add_post_processor.call_args_list[0][0][0], VorbisMetadataPP)
                else:
                    fake_ydl.add_post_processor.assert_not_called()


if __name__ == '__main__':
    unittest.main()
