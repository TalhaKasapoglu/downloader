import os
import re
import uuid
import glob
import subprocess
import yt_dlp
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from yt_dlp.postprocessor import get_postprocessor
from yt_dlp.postprocessor.common import PostProcessor
from yt_dlp.utils import PostProcessingError
from .base import BaseDownloader
from .utils import find_cookies_file


def _clean_tag_value(value):
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        value = ', '.join(str(v).strip() for v in value if v is not None and str(v).strip())
    else:
        value = str(value).strip()
    value = value.replace('\0', '')
    return value or None


def _first_tag(info, *keys):
    for key in keys:
        value = _clean_tag_value(info.get(key))
        if value:
            return value
    return None


def _composer_tag(info):
    """Prefer yt-dlp's composer fields; fall back to YouTube music credits in description."""
    composer = _first_tag(info, 'composer', 'composers')
    if composer:
        return composer

    description = info.get('description')
    if not description:
        return None
    names = []
    for line in description.splitlines():
        match = re.match(
            r'^\s*(?:composer(?:\s+lyricist|/lyricist)?|songwriter)\s*:\s*(.+?)\s*$',
            line,
            re.IGNORECASE,
        )
        if match:
            name = match.group(1).strip()
            if name and name not in names:
                names.append(name)
    return ', '.join(names) if names else None


def _vorbis_date(info):
    """Return an ISO-8601 date (YYYY-MM-DD or YYYY) for the Vorbis DATE tag."""
    raw = info.get('release_date') or info.get('upload_date')
    if raw is not None:
        text = str(raw).strip()
        digits = re.sub(r'\D', '', text)
        if len(digits) == 8:
            return f'{digits[:4]}-{digits[4:6]}-{digits[6:]}'
        if re.fullmatch(r'\d{4}(-\d{2}-\d{2})?', text):
            return text

    year = re.sub(r'\D', '', _clean_tag_value(info.get('release_year')) or '')[:4]
    if len(year) == 4:
        return year
    return None


class VorbisMetadataPP(PostProcessor):
    """Write clean Vorbis comments directly via mutagen for .opus/.ogg.

    ffmpeg's Ogg muxer stores Vorbis comments on the audio stream and lets
    pre-existing stream tags override format-level `-metadata` values, while also
    merging `comment`/`purl`/`description` into duplicate `description` values.
    mutagen rewrites only the Vorbis comment header without touching audio packets.
    """

    def run(self, info):
        path = info['filepath']
        ext = info.get('ext') or os.path.splitext(path)[1].lstrip('.').lower()
        if ext not in ('opus', 'ogg'):
            return [], info

        artist = _first_tag(info, 'artist', 'artists', 'creator', 'creators', 'uploader')
        album = _first_tag(info, 'album')
        # Use canonical uppercase Vorbis keys on disk (mutagen preserves the key
        # case given to it). Strict tag scanners such as Musicolet expect uppercase
        # field names like ARTIST=..., even though Vorbis keys are case-insensitive.
        tags = {
            'TITLE': _first_tag(info, 'track', 'title'),
            'ARTIST': artist,
            'ALBUM': album,
            'ALBUMARTIST': _first_tag(info, 'album_artist', 'album_artists') or (artist if album else None),
            'TRACKNUMBER': _first_tag(info, 'track_number'),
            'DISCNUMBER': _first_tag(info, 'disc_number'),
            'COMPOSER': _composer_tag(info),
            'GENRE': _first_tag(info, 'genre', 'genres'),
            'DATE': _vorbis_date(info),
            'COMMENT': _first_tag(info, 'webpage_url'),
            'LANGUAGE': _first_tag(info, 'language'),
        }

        self.to_screen(f'Writing metadata to "{os.path.basename(path)}"')
        try:
            tags_file = OggOpus(path) if ext == 'opus' else OggVorbis(path)
            tags_file.clear()
            for key, value in tags.items():
                if value:
                    tags_file[key] = [value]
            tags_file.save()
        except Exception as err:
            raise PostProcessingError(f'Unable to write Vorbis metadata: {err}') from err

        return [], info


class AudioDownloader(BaseDownloader):
    # Supported codecs with their file extensions and yt-dlp audio format names.
    # 'format' is passed to yt-dlp's FFmpegExtractAudio as preferredcodec.
    # yt-dlp expects a format name (e.g. 'opus'), not the raw FFmpeg encoder
    # name (e.g. 'libopus') — using the latter raises KeyError: 'libopus'.
    CODECS = {
        'aac':    {'ext': 'm4a',  'format': 'aac'},
        'mp3':    {'ext': 'mp3',  'format': 'mp3'},
        'opus':   {'ext': 'opus', 'format': 'opus'},
        'flac':   {'ext': 'flac', 'format': 'flac'},
        'vorbis': {'ext': 'ogg',  'format': 'vorbis'},
        'wav':    {'ext': 'wav',  'format': 'wav'},
    }

    # Quality presets: maps quality label to bitrate (kbps)
    QUALITY_BITRATES = {
        'best': '320',
        '320':  '320',
        '256':  '256',
        '192':  '192',
        '128':  '128',
        '96':   '96',
        '64':   '64',
    }

    def __init__(self, output_path: str):
        super().__init__(output_path)
        self._codec = 'aac'
        self._ext = 'm4a'

    def download(self, url: str, quality: str = 'best', codec: str = 'aac', progress_hook=None):

        file_uuid = str(uuid.uuid4())[:8]
        codec_info = self.CODECS.get(codec, self.CODECS['aac'])
        self._codec = codec
        self._ext = codec_info['ext']
        ext = self._ext
        ydl_format = codec_info['format']
        bitrate = self.QUALITY_BITRATES.get(quality, self.QUALITY_BITRATES['best'])
        print(f"Downloading Audio ({codec.upper()}, {bitrate}kbps) from: {url} (ID: {file_uuid})")

        # Opus and Ogg Vorbis use Vorbis comments; handle their tags and cover
        # with mutagen-based post-processors after FFmpegExtractAudio.
        is_vorbis = ext in ('opus', 'ogg')
        postprocessors = [
            {
                'key': 'FFmpegExtractAudio',
                'preferredcodec': ydl_format,
                'preferredquality': bitrate,
            },
        ]
        if not is_vorbis:
            postprocessors.append({'key': 'FFmpegMetadata', 'add_metadata': True, 'add_chapters': True})

        # FLAC and WAV are lossless, ignore bitrate
        if codec in ('flac', 'wav'):
            postprocessors[0]['preferredquality'] = '0'

        ydl_opts = {
            'format': 'bestaudio/best',
            'outtmpl': os.path.join(self.output_path, f'%(title)s-[{file_uuid}].%(ext)s'),
            'writethumbnail': True,
            'sleep_interval': 2,
            'max_sleep_interval': 5,
            'sleep_interval_requests': 1,
            'extractor_retries': 5,
            'retry_sleep': 5,
            'postprocessors': postprocessors,
        }

        cookies_path = find_cookies_file()
        if cookies_path:
            ydl_opts['cookiefile'] = cookies_path

        if progress_hook:
            ydl_opts['progress_hooks'] = [progress_hook]
        
        # No try/finally here, cleanup is manual
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            if is_vorbis:
                # Order matters: extract audio -> clean Vorbis tags -> cover art.
                # yt-dlp's EmbedThumbnail uses mutagen for .opus/.ogg, so it writes
                # METADATA_BLOCK_PICTURE directly to disk (no ffmpeg remux and no
                # command-line ARG_MAX limit for large covers).
                ydl.add_post_processor(VorbisMetadataPP(ydl))
                ydl.add_post_processor(get_postprocessor('EmbedThumbnail')(ydl, already_have_thumbnail=False))
            ydl.download([url])

        if not is_vorbis:
            self._embed_thumbnail_ffmpeg(file_uuid, ext=self._ext)

        return file_uuid
    
    def _embed_thumbnail_ffmpeg(self, file_uuid: str, ext: str = None):
        ext = ext or self._ext
        # Find audio file
        audio_files = glob.glob(os.path.join(self.output_path, f"*{file_uuid}*.{ext}"))
        if not audio_files:
            print(f"Audio file not found for embedding (*.{ext}).")
            return
        audio_path = audio_files[0]

        # Find thumbnail file
        thumb_files = glob.glob(os.path.join(self.output_path, f"*{file_uuid}*"))
        thumb_path = None
        for f in thumb_files:
            if f.endswith(('.jpg', '.jpeg', '.png', '.webp')) and f != audio_path:
                thumb_path = f
                break

        if not thumb_path:
            print("Thumbnail file not found for embedding.")
            return

        print(f"Embedding thumbnail using FFmpeg: {thumb_path} -> {audio_path}")

        temp_output = audio_path + f".temp.{ext}"

        # FLAC/WAV have limited/unsupported thumbnail embedding
        if ext in ('flac', 'wav'):
            print(f"Thumbnail embedding skipped for {ext.upper()} format.")
            return

        # ffmpeg -i audio -i thumb -map 0 -map 1 -c copy -c:v:1 mjpeg -disposition:v:1 attached_pic out
        cmd = [
            'ffmpeg', '-y', '-loglevel', 'error',
            '-i', audio_path,
            '-i', thumb_path,
            '-map', '0', '-map', '1',
            '-c:a', 'copy',
            '-c:v', 'mjpeg',
            '-disposition:v:0', 'attached_pic',
            temp_output
        ]

        try:
            subprocess.run(cmd, check=True)
            os.replace(temp_output, audio_path)
            print("Thumbnail embedded successfully.")
        except subprocess.CalledProcessError as e:
            print(f"Failed to embed thumbnail: {e}")
            if os.path.exists(temp_output):
                os.remove(temp_output)

    def cleanup_thumbnails(self, file_uuid: str):
        """Remove every temporary file for this download except the audio."""
        for file_path in glob.glob(os.path.join(self.output_path, f"*{file_uuid}*")):
            # Keep only the final audio file (title-[uuid].ext); remove
            # .webp/.jpg/.mp4/.part/.temp.* files and any other leftovers.
            if file_path.endswith(f"-[{file_uuid}].{self._ext}"):
                continue
            try:
                os.remove(file_path)
                print(f"Cleaned up temporary file: {file_path}")
            except OSError as e:
                print(f"Failed to remove {file_path}: {e}")

    def finalize_filename(self, file_uuid: str):
        # Find audio file (try known extensions)
        extensions = [self._ext, 'm4a', 'mp3', 'opus', 'flac', 'ogg', 'wav']
        original_path = None
        for ext in extensions:
            files = glob.glob(os.path.join(self.output_path, f"*{file_uuid}*.{ext}"))
            if files:
                original_path = files[0]
                break
        if not original_path:
            return
        directory = os.path.dirname(original_path)
        filename = os.path.basename(original_path)
        
        # Remove the -[{file_uuid}] suffix
        # The pattern in outtmpl is: %(title)s-[{file_uuid}].%(ext)s
        uuid_tag = f"-[{file_uuid}]"
        new_filename = filename.replace(uuid_tag, "")
        
        new_path = os.path.join(directory, new_filename)
        
        if original_path == new_path:
            return

        try:
            if os.path.exists(new_path):
                print(f"File '{new_filename}' already exists. Overwriting...")
                os.remove(new_path)
            
            os.rename(original_path, new_path)
            print(f"Renamed: {filename} -> {new_filename}")
        except OSError as e:
            print(f"Error renaming final file: {e}")
