"""Select embedded subtitle tracks and determine preferred-language coverage."""

from dataclasses import dataclass
from functools import lru_cache
import json
import os
from pathlib import Path
import re


TEXT_CODECS = {'ass', 'mov_text', 'ssa', 'subrip', 'text', 'webvtt'}
SIDECAR_EXTENSIONS = {'.srt', '.vtt'}


@lru_cache(maxsize=1)
def language_codes():
    try:
        rows = json.loads(Path('/usr/share/iso-codes/json/iso_639-2.json').read_text())['639-2']
    except (OSError, KeyError) as exc:
        raise ValueError('ISO 639 language data unavailable. Install iso-codes.') from exc
    return {entry[key]: entry['alpha_2'] for entry in rows if 'alpha_2' in entry
            for key in ('alpha_2', 'alpha_3', 'bibliographic') if key in entry}


def language_code(value):
    if not isinstance(value, str):
        return ''
    base = value.strip().casefold().replace('_', '-').split('-', 1)[0]
    return language_codes().get(base, '')


def switch(key, default='0'):
    value = os.getenv(key, default).strip().lower()
    if value not in ('0', '1', 'false', 'true'):
        raise ValueError(f'{key} must be 0, 1, false or true')
    return value in ('1', 'true')


@dataclass(frozen=True)
class CaptionPolicy:
    preferred: tuple[str, ...] = ('en',)
    match: str = 'any'
    extract_non_preferred: bool = False
    accept_non_preferred: bool = False
    english_audio_fallback: bool = True

    @classmethod
    def from_env(cls):
        codes = tuple(dict.fromkeys(language_code(code) for code in
                                    os.getenv('AUTOMATION_SUBTITLE_PREFERRED_LANGUAGES', 'en').split(',')))
        if '' in codes:
            raise ValueError('AUTOMATION_SUBTITLE_PREFERRED_LANGUAGES must list supported language codes')
        match = os.getenv('AUTOMATION_SUBTITLE_LANGUAGE_MATCH', 'any').strip().lower()
        if match not in ('any', 'all'):
            raise ValueError('AUTOMATION_SUBTITLE_LANGUAGE_MATCH must be any or all')
        return cls(codes, match, switch('AUTOMATION_SUBTITLE_EXTRACT_NON_PREFERRED'),
                   switch('AUTOMATION_SUBTITLE_ACCEPT_NON_PREFERRED'),
                   switch('AUTOMATION_SUBTITLE_ENGLISH_AUDIO_FALLBACK', '1'))

    def missing(self, present):
        if self.match == 'any' and (present.intersection(self.preferred) or (present and self.accept_non_preferred)):
            return ()
        return tuple(code for code in self.preferred if code not in present)

    def inference_targets(self, eligible, present, spoken):
        targets = tuple(code for code in eligible if code == spoken or (code == 'en' and self.english_audio_fallback))
        if (not targets and self.english_audio_fallback and spoken not in self.preferred
                and 'en' not in self.preferred and 'en' not in present):
            return ('en',)
        return targets


def sidecar_language(video, name):
    """Return a language, blank for unlabelled, or None for an unrelated sidecar."""
    path = Path(name)
    if path.suffix not in SIDECAR_EXTENSIONS:
        return None
    if path.stem == video.stem and Path(video.stem).suffix[1:].casefold() not in language_codes():
        return ''
    prefix = video.stem + '.'
    return language_codes().get(path.stem.removeprefix(prefix).casefold()) if path.stem.startswith(prefix) else None


def embedded_tracks(metadata, policy, present):
    """Select one unambiguous full text track per language."""
    groups = {}
    for stream in metadata.get('streams', []):
        if stream.get('codec_type') != 'subtitle' or stream.get('codec_name') not in TEXT_CODECS:
            continue
        tags = stream.get('tags', {})
        disposition = stream.get('disposition', {})
        if (disposition.get('forced') or disposition.get('comment')
                or re.search(r'\b(?:forced|commentary)\b', tags.get('title', ''), re.I)):
            continue
        language = language_code(tags.get('language', ''))
        if language not in present and (language in policy.preferred or policy.extract_non_preferred):
            groups.setdefault(language, []).append(stream)

    selected, ambiguous = {}, set()
    for language, streams in groups.items():
        defaults = [stream for stream in streams if stream.get('disposition', {}).get('default')]
        candidates = defaults or streams
        if len(candidates) == 1:
            selected[language] = candidates[0]
        else:
            ambiguous.add(language)
    return selected, ambiguous
