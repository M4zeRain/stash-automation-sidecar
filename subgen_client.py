"""Subgen uploads, temporary audio extraction, and host admission checks."""

import json
import logging
import math
import re
import subprocess
from uuid import uuid4

import requests
from urllib3.exceptions import NewConnectionError


log = logging.getLogger(__name__)
MAX_SRT_BYTES = 4 * 1024 * 1024
DETECT_TIMEOUT = 650
EXTRACT_TIMEOUT = 900
SRT_TIME = r'(\d{2,}):([0-5]\d):([0-5]\d),(\d{3})'
SRT_RANGE = re.compile(SRT_TIME + r'\s+-->\s+' + SRT_TIME)


class SubgenError(RuntimeError):
    pass


class SubgenTimeout(SubgenError):
    """The request was interrupted, so Subgen may still be working on it."""


class SubgenUnreachable(SubgenTimeout):
    """No connection was made, so Subgen never received the request."""


class SubtitleSkipped(SubgenError):
    def __init__(self, message, *, reason='no_usable_subtitle_cues'):
        super().__init__(message)
        self.reason = reason


class Admission:
    def __init__(self, http, meminfo, pressure, llama_props, sleeping_gib, loaded_gib, full_avg60):
        self.http = http
        self.meminfo = meminfo
        self.pressure = pressure
        self.llama_props = llama_props
        self.sleeping_gib = sleeping_gib
        self.loaded_gib = loaded_gib
        self.full_avg60 = full_avg60

    def deferred(self):
        loaded = False
        if self.llama_props:
            try:
                reply = self.http.get(self.llama_props, timeout=(2, 2), allow_redirects=False)
                loaded = reply.status_code == 200 and reply.json().get('is_sleeping') is False
            except (requests.RequestException, ValueError, AttributeError):
                pass
        try:
            available = re.search(r'^MemAvailable:\s+(\d+)\s+kB\s*$', self.meminfo.read_text(), re.M)
            pressure = self.pressure and re.search(
                r'^full\s+.*\bavg60=(\d+(?:\.\d+)?)\b', self.pressure.read_text(), re.M)
        except (OSError, UnicodeError):
            return 'host memory metrics unavailable'
        if not available or (self.pressure and not pressure):
            return 'host memory metrics unavailable'
        required = self.loaded_gib if loaded else self.sleeping_gib
        if int(available[1]) < required * 1024 * 1024:
            return f'available host memory below {required:g} GiB'
        if pressure and float(pressure[1]) > self.full_avg60:
            return f'memory PSI full avg60 above {self.full_avg60:g}%'
        return None


class Upload:
    """Stream one multipart audio file with a known Content-Length."""

    def __init__(self, stream, filename, content_type, size):
        self.boundary = uuid4().hex
        self.stream = stream
        self.prefix = (f'--{self.boundary}\r\n'
                       f'Content-Disposition: form-data; name="audio_file"; filename="{filename}"\r\n'
                       f'Content-Type: {content_type}\r\n\r\n').encode('ascii')
        self.suffix = f'\r\n--{self.boundary}--\r\n'.encode('ascii')
        self.size = size

    def __len__(self):
        return len(self.prefix) + self.size + len(self.suffix)

    def __iter__(self):
        yield self.prefix
        yield from iter(lambda: self.stream.read(64 * 1024), b'')
        yield self.suffix


def never_connected(error):
    """Requests reports a refused connection or an unknown host the same way as one that broke off later."""
    reason = getattr(error.args[0], 'reason', None) if error.args else None
    return isinstance(error, requests.ConnectTimeout) or isinstance(reason, NewConnectionError)


class Subgen:
    def __init__(self, http, url, asr_timeout):
        self.http = http
        self.url = url.rstrip('/')
        self.asr_timeout = asr_timeout

    def _upload(self, endpoint, path, parameters, timeout, content_type):
        try:
            with path.open('rb') as audio:
                request = Upload(audio, path.name, content_type, path.stat().st_size)
                with self.http.post(self.url + endpoint, params=parameters, data=request,
                                    headers={'Content-Type': f'multipart/form-data; boundary={request.boundary}'},
                                    timeout=(5, timeout), allow_redirects=False, stream=True) as response:
                    if response.status_code != 200:
                        raise SubgenError(f'Subgen {endpoint} returned HTTP {response.status_code}')
                    body = bytearray()
                    for chunk in response.iter_content(chunk_size=64 * 1024):
                        body.extend(chunk)
                        if len(body) > MAX_SRT_BYTES:
                            raise SubgenError('Subgen response exceeded the size limit')
                    return response.headers.get('Content-Type', ''), bytes(body)
        except (requests.Timeout, requests.ConnectionError) as exc:
            if never_connected(exc):
                raise SubgenUnreachable('Subgen cannot be reached') from exc
            raise SubgenTimeout(f'Subgen {endpoint} connection interrupted') from exc

    def detect(self, sample):
        _, body = self._upload('/detect-language', sample, {'detect_lang_offset': 0, 'detect_lang_length': 30},
                               DETECT_TIMEOUT, 'audio/wav')
        try:
            data = json.loads(body)
            language = data.get('language_code', '')
            if not data.get('status') and language != 'und' and re.fullmatch('[a-z]{2,3}', language):
                return language
        except (ValueError, AttributeError, TypeError):
            pass
        raise SubgenError('Subgen did not identify a spoken language')

    def english(self, audio, language):
        return self._asr(audio, language, task='transcribe' if language == 'en' else 'translate')

    def transcribe(self, audio, language):
        return self._asr(audio, language, task='transcribe')

    def _asr(self, audio, language, *, task):
        parameters = {'task': task, 'language': language, 'output': 'srt'}
        content_type, body = self._upload('/asr', audio, parameters, self.asr_timeout, 'audio/flac')
        if 'json' in content_type or body.lstrip().startswith(b'{'):
            try:
                if json.loads(body).get('status') == 'timeout':
                    raise SubgenTimeout('Subgen reported a transcription timeout')
            except (ValueError, AttributeError):
                pass
            raise SubgenError('Subgen returned an error instead of SRT')
        return body


def probe_media(source):
    result = subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json',
                             '-i', f'/proc/self/fd/{source}'], pass_fds=(source,),
                            capture_output=True, check=True, timeout=30)
    return json.loads(result.stdout)


def select_audio(media, max_duration):
    streams = media.get('streams', [])
    audio = [stream for stream in streams if stream.get('codec_type') == 'audio']
    if not audio:
        raise SubtitleSkipped('video has no audio stream', reason='no_audio')
    audio.sort(key=lambda stream: (is_commentary(stream), not stream.get('disposition', {}).get('default')))
    track = audio[0]
    duration = float(media.get('format', {}).get('duration', track.get('duration', 'nan')))
    if not math.isfinite(duration) or not 0 < duration <= max_duration:
        raise SubgenError('media duration unavailable or outside configured subtitle limit')
    audio_start = float(track.get('start_time', 0))
    offset = audio_start - video_start(media)
    if not math.isfinite(offset) or abs(offset) >= duration:
        raise SubgenError('invalid audio timestamp offset')
    if not isinstance(track.get('index'), int):
        raise SubgenError('FFprobe did not identify an audio stream index')
    return track['index'], duration, offset


def video_start(media):
    for stream in media.get('streams', []):
        if stream.get('codec_type') == 'video' and not stream.get('disposition', {}).get('attached_pic'):
            start = float(stream.get('start_time', 0))
            if math.isfinite(start):
                return start
            raise SubgenError('invalid video start timestamp')
    raise SubgenError('file has no video stream')


def is_commentary(stream):
    return bool(stream.get('disposition', {}).get('comment')
                or 'commentary' in stream.get('tags', {}).get('title', '').casefold())


def extract(source, output, track, *, start=0, duration, max_bytes=None):
    command = ['ffmpeg', '-v', 'error', '-nostdin', '-n', '-threads', '1', '-ss', str(start), '-i', f'/proc/self/fd/{source}',
               '-map', f'0:{track}', '-vn', '-sn', '-dn', '-ac', '1', '-ar', '16000']
    command.extend(('-t', str(duration)))
    if max_bytes is not None:
        command.extend(('-fs', str(max_bytes)))
    command.extend(('-c:a', 'pcm_s16le' if output.suffix == '.wav' else 'flac', str(output)))
    subprocess.run(command, pass_fds=(source,), capture_output=True, check=True, timeout=EXTRACT_TIMEOUT)
    if max_bytes is not None and output.stat().st_size >= max_bytes:
        raise SubgenError('extracted audio reached its upload size limit')


def extract_subtitles(source, output, track, *, video_offset):
    if not isinstance(track, int) or track < 0:
        raise SubgenError('FFprobe did not identify a subtitle stream index')
    command = ['ffmpeg', '-v', 'error', '-nostdin', '-n', '-copyts', '-i', f'/proc/self/fd/{source}',
               '-map', f'0:{track}', '-c:s', 'srt', '-avoid_negative_ts', 'disabled',
               '-fs', str(MAX_SRT_BYTES), str(output)]
    subprocess.run(command, pass_fds=(source,), capture_output=True, check=True, timeout=EXTRACT_TIMEOUT)
    if output.stat().st_size >= MAX_SRT_BYTES:
        raise SubgenError('extracted SRT reached its size limit')
    return normalize_srt(output.read_bytes(), -video_offset, source='Embedded subtitle extraction')


def _milliseconds(parts):
    hours, minutes, seconds, millis = map(int, parts)
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis


def _timestamp(value):
    seconds, millis = divmod(value, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours:02}:{minutes:02}:{seconds:02},{millis:03}'


def normalize_srt(body, offset, *, source='Subgen'):
    text = body.decode('utf-8-sig').replace('\r\n', '\n').strip()
    if not text:
        raise SubtitleSkipped(f'{source} returned no subtitle cues')
    cues = []
    invalid_intervals = 0
    delta = round(offset * 1000)
    for block in re.split(r'\n[ \t]*\n', text):
        lines = block.splitlines()
        times = SRT_RANGE.fullmatch(lines[1]) if len(lines) >= 3 else None
        if not times or not lines[0].isdigit() or not ''.join(lines[2:]).strip():
            raise SubgenError(f'{source} returned malformed SRT')
        start = _milliseconds(times.groups()[:4]) + delta
        end = _milliseconds(times.groups()[4:]) + delta
        if end <= start:
            invalid_intervals += 1
            continue
        if end > 0:
            cues.append('\n'.join([str(len(cues) + 1), f'{_timestamp(max(0, start))} --> {_timestamp(end)}', *lines[2:]]))
    if not cues:
        if invalid_intervals:
            raise SubgenError(f'{source} returned invalid subtitle intervals and no usable cues')
        raise SubtitleSkipped(f'{source} returned no subtitle cues on the video timeline')
    result = ('\n\n'.join(cues) + '\n').encode('utf-8')
    if len(result) > MAX_SRT_BYTES:
        raise SubgenError('SRT exceeded the size limit')
    if invalid_intervals:
        log.warning('Discarded %d %s subtitle cue(s) with non-positive duration', invalid_intervals, source)
    return result
