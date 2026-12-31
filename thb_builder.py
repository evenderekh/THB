#!/usr/bin/env python3
"""
THB Site Builder - Complete Fixed Version
Generates static HTML pages from THB JSON data with all bug fixes applied.
"""

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import unicodedata
from pathlib import Path
from typing import Dict, Any, List, Optional, Set, Tuple
from urllib.parse import quote as urlquote

try:
    import rjsmin as _rjsmin
    def _minify_scripts(html: str) -> str:
        """Minify inline <script> blocks; skip ld+json and external src= scripts."""
        def _repl(m: re.Match) -> str:
            tag, body = m.group(1), m.group(2)
            if 'src=' in tag or 'ld+json' in tag:
                return m.group(0)
            return f'<script>{_rjsmin.jsmin(body)}</script>'
        return re.sub(r'(<script[^>]*>)([\s\S]*?)</script>', _repl, html)
except ImportError:
    def _minify_scripts(html: str) -> str:  # type: ignore[misc]
        return html

try:
    import rcssmin as _rcssmin
    def _minify_styles(html: str) -> str:
        """Minify inline <style> blocks."""
        def _repl(m: re.Match) -> str:
            return f'<style>{_rcssmin.cssmin(m.group(1))}</style>'
        return re.sub(r'<style>([\s\S]*?)</style>', _repl, html)
except ImportError:
    def _minify_styles(html: str) -> str:  # type: ignore[misc]
        return html

def normalize_for_search(text: str, tradition: str) -> str:
    """Strip all diacritics and noise — makes search effectively consonantal.

    NFD decomposition + combining-mark removal handles Hebrew nikud,
    Greek breathing/accent, and Latin accent in one pass.
    DSS/SP/KJV bracket noise is stripped separately.
    """
    if not text:
        return ''
    text = unicodedata.normalize('NFD', text)
    text = ''.join(c for c in text if not unicodedata.combining(c))
    if tradition in ('dss', 'sp', 'kjv'):
        text = re.sub(r'[\[\]{}#?·×%]', '', text)
    return text.strip()


_FINAL_TO_MEDIAL = str.maketrans('םןךףץ', 'מנכפצ')

def _strip_nikkud(text: str) -> str:
    """Reduce Hebrew text to bare consonants for SP lemma matching.

    Steps:
    1. NFD-decompose so precomposed forms (e.g. U+FB2A shin-with-dot) separate.
    2. Drop all combining characters (Hebrew points, cantillation, shin/sin dots,
       general diacritics).
    3. Map final letters (ם ן ך ף ץ) → medial equivalents (מ נ כ פ צ), because
       the Samaritan script has no final letter forms — SP lemmas always use medial.
    """
    nfd = unicodedata.normalize('NFD', text)
    stripped = ''.join(
        c for c in nfd
        if not (0x0591 <= ord(c) <= 0x05C7   # Hebrew accents, points, shin/sin dots
                or 0x0300 <= ord(c) <= 0x036F)  # general combining (diacritics)
    )
    return stripped.translate(_FINAL_TO_MEDIAL)


def _normalize_latin(text: str) -> str:
    """Match normalize_key() in build_latin_lexicon.py exactly."""
    text = re.sub(r'[\x80-\x9f]', '', text)
    text = text.lower()
    text = text.replace('æ', 'ae').replace('œ', 'oe')
    nfd = unicodedata.normalize('NFD', text)
    return ''.join(c for c in nfd if not unicodedata.combining(c))


_WIN_INVALID = re.compile(r'[\\/:*?"<>|]')

def _safe_dirname(key: str) -> str:
    """Filesystem-safe directory name for a lemma key.

    Keeps Unicode characters (Hebrew, Greek, Latin) intact so that
    Python's http.server and Cloudflare Pages can resolve URLs by
    URL-decoding the request path and matching the directory name.
    Only the characters that Windows NTFS disallows are percent-encoded.
    """
    safe = _WIN_INVALID.sub(lambda m: f'%{ord(m.group()):02X}', key)
    return safe or '_'


def split_oshb_language(code: str, language: str = 'H') -> Tuple[str, str]:
    """Separate an explicit language prefix from a morpheme's POS code.

    Bare adjective codes start with A followed by a lowercase subtype.
    An Aramaic language prefix is followed by an uppercase POS letter.
    """
    if code.startswith('H') or (code.startswith('A') and code[1:2].isupper()):
        return code[0], code[1:]
    return language, code


def parse_oshb_morph(code: str, language: str = 'H') -> dict:
    """Parse an OpenScriptures Hebrew/Aramaic morph code to UD-style morph_thb fields.

    Format: [H|A] + pos-letter + positional fields
      The leading H (Hebrew) or A (Aramaic) language prefix is optional —
      about 35% of tokens in the data omit it (e.g. standalone nouns after
      a split article). Strip it when present, proceed either way.
      N/A: type(skip) gender number state
      V:   stem aspect [person] gender number [state]
      P/S: type(skip) person gender number
      T:   subtype  (d=article, j=interjection, else particle)
      R/C/D: no extra fields
    """
    if not code:
        return {}
    # Strip optional language prefix
    language, code = split_oshb_language(code, language)
    if not code:
        return {}
    pos_code = code[0]

    GENDER = {'m': 'masculine', 'f': 'feminine', 'b': 'common', 'c': 'common'}
    NUMBER = {'s': 'singular',  'p': 'plural',   'd': 'dual'}
    STATE  = {'a': 'absolute',  'c': 'construct', 'd': 'determined'}

    if pos_code == 'T':
        sub = code[1] if len(code) > 1 else ''
        return {'pos': {'d': 'article', 'j': 'interjection'}.get(sub, 'particle')}

    POS = {'N': 'noun', 'V': 'verb', 'A': 'adjective', 'D': 'adverb',
           'R': 'preposition', 'C': 'conjunction', 'P': 'pronoun', 'S': 'pronoun'}
    result: dict = {'pos': POS.get(pos_code, '')}

    if pos_code in ('N', 'A'):
        # [1]=type (skip), [2]=gender, [3]=number, [4]=state
        g, n, s = code[2:3], code[3:4], code[4:5]
        if g: result['gender'] = GENDER.get(g, '')
        if n: result['number'] = NUMBER.get(n, '')
        if s: result['state']  = STATE.get(s, '')

    elif pos_code == 'V':
        HEBREW_STEMS = {
            'q': 'Qal',        'N': 'Niphal',       'p': 'Piel',      'P': 'Pual',
            'h': 'Hiphil',     'H': 'Hophal',        't': 'Hithpael',  'o': 'Polel',
            'O': 'Polal',      'r': 'Hithpolel',     'm': 'Poel',      'M': 'Poal',
            'k': 'Palel',      'K': 'Pulal',        'Q': 'Qal passive',
            'l': 'Pilpel',     'L': 'Polpal',       'f': 'Hithpalpel',
            'D': 'Nithpael',   'j': 'Pealal',       'i': 'Pilel',
            'u': 'Hothpaal',   'c': 'Tiphil',       'v': 'Hishtaphel',
            'w': 'Nithpalel',  'y': 'Nithpoel',     'z': 'Hithpoel',
        }
        ARAMAIC_STEMS = {
            'q': 'Peal', 'Q': 'Peil', 'u': 'Hithpeel', 'p': 'Pael',
            'P': 'Ithpaal', 'M': 'Hithpaal', 'a': 'Aphel', 'h': 'Haphel',
            's': 'Saphel', 'e': 'Shaphel', 'H': 'Hophal', 'i': 'Ithpeel',
            't': 'Hishtaphel', 'v': 'Ishtaphel', 'w': 'Hithaphel',
            'o': 'Polel', 'z': 'Ithpoel', 'r': 'Hithpolel', 'f': 'Hithpalpel',
            'b': 'Hephal', 'c': 'Tiphel', 'm': 'Poel', 'l': 'Palpel',
            'L': 'Ithpalpel', 'O': 'Ithpolel', 'G': 'Ittaphal',
        }
        CONJUGATIONS = {
            'p': 'qatal (perfect)', 'q': 'weqatal (sequential perfect)',
            'i': 'yiqtol (imperfect)', 'w': 'wayyiqtol (sequential imperfect)',
            'h': 'cohortative', 'j': 'jussive', 'v': 'imperative',
            'r': 'active participle', 's': 'passive participle',
            'a': 'infinitive absolute', 'c': 'infinitive construct',
        }
        stem   = code[1] if len(code) > 1 else ''
        aspect = code[2] if len(code) > 2 else ''
        rest   = code[3:]

        stems = ARAMAIC_STEMS if language == 'A' else HEBREW_STEMS
        if stem not in stems or aspect not in CONJUGATIONS:
            raise ValueError(f'Unsupported OSHB verb code: {language}{code}')
        result['stem'] = stems[stem]
        result['conjugation'] = CONJUGATIONS[aspect]
        result['verbcode'] = aspect
        result['verbform'] = {'r': 'participle', 's': 'participle',
                              'a': 'infinitive', 'c': 'infinitive'}.get(aspect, 'finite')
        # UD hbo distinguishes aspect from tense. OSHB's w form corresponds
        # to the treebank's past tense; qatal/weqatal and yiqtol mark aspect.
        if aspect in ('p', 'q'):
            result['aspect'] = 'perfective'
        if aspect in ('i', 'h', 'j'):
            result['aspect'] = 'imperfective'
        if aspect == 'w':
            result['tense'] = 'past'
        if aspect in ('p', 'q', 'i', 'w'):
            result['mood'] = 'indicative'
        if aspect == 'v':
            result['mood'] = 'imperative'
        # OSHB explicitly marks participial voice. Niphal and reflexive
        # stem names alone do not establish a token's contextual voice.
        if aspect in ('r', 's'):
            result['voice'] = 'passive' if aspect == 's' else 'active'
        elif stem in (('Q', 'H') if language == 'A' else ('P', 'H', 'Q', 'O', 'M', 'K')):
            result['voice'] = 'passive'

        # Consume remaining: [person] gender number [state]
        i = 0
        if i < len(rest) and rest[i] in ('1', '2', '3'):
            result['person'] = rest[i]; i += 1
        if i < len(rest) and rest[i] in GENDER:
            result['gender'] = GENDER[rest[i]]; i += 1
        if i < len(rest) and rest[i] in NUMBER:
            result['number'] = NUMBER[rest[i]]; i += 1
        if i < len(rest) and rest[i] in STATE:
            result['state']  = STATE[rest[i]]; i += 1

    elif pos_code in ('P', 'S'):
        # [1]=type (skip), [2]=person, [3]=gender, [4]=number
        p, g, n = code[2:3], code[3:4], code[4:5]
        if p in ('1', '2', '3'): result['person'] = p
        if g: result['gender'] = GENDER.get(g, '')
        if n: result['number'] = NUMBER.get(n, '')

    return {k: v for k, v in result.items() if v}


def parse_lxx_morph(code: str) -> dict:
    """Parse a CATSS-style LXX morph code to UD-style morph_thb fields.

    Format: {POS}{subclass?}-{inflection}
      Nouns/adj/pronouns: case+number+gender  e.g. N2-NSM  RD-DSM
      Verbs: tense+voice+mood+person?+number? e.g. V9-IAI3S  V-AAN
      Particles: no inflection field          e.g. P  C  D
    """
    if not code:
        return {}

    parts = code.split('-', 1)
    pos_raw  = parts[0]
    form     = parts[1] if len(parts) > 1 else ''

    # Part of speech
    POS = {
        'N': 'noun',        'A': 'adjective',   'D': 'adverb',
        'P': 'preposition', 'C': 'conjunction',  'I': 'interjection',
        'V': 'verb',
        'RA': 'article',    'RD': 'pronoun',     'RI': 'pronoun',
        'RR': 'pronoun',    'RP': 'pronoun',     'RX': 'pronoun',
        'T': 'article',
    }
    # Match longest prefix first for two-letter codes
    pos = ''
    if pos_raw[:2] in POS:
        pos = POS[pos_raw[:2]]
    elif pos_raw[:1] in POS:
        pos = POS[pos_raw[:1]]
    if not pos:
        return {}

    result: dict = {'pos': pos}

    CASE   = {'N': 'nominative', 'G': 'genitive', 'D': 'dative',
               'A': 'accusative', 'V': 'vocative'}
    NUMBER = {'S': 'singular', 'P': 'plural', 'D': 'dual'}
    GENDER = {'M': 'masculine', 'F': 'feminine', 'N': 'neuter'}

    if pos in ('noun', 'adjective', 'pronoun', 'article'):
        # form = case + number + gender (gender optional for indeclinables)
        if len(form) >= 1: result['case']   = CASE.get(form[0], '')
        if len(form) >= 2: result['number'] = NUMBER.get(form[1], '')
        if len(form) >= 3: result['gender'] = GENDER.get(form[2], '')

    elif pos == 'verb':
        TENSE = {'P': 'present',   'I': 'imperfect', 'F': 'future',
                 'A': 'aorist',    'X': 'perfect',   'Y': 'pluperfect',
                 'R': 'perfect',   'L': 'pluperfect'}
        VOICE = {'A': 'active',    'M': 'middle',    'P': 'passive',
                 'E': 'middle or passive', 'D': 'middle'}
        MOOD  = {'I': 'indicative','S': 'subjunctive','O': 'optative',
                 'M': 'imperative','N': 'infinitive', 'P': 'participle'}
        if len(form) >= 1: result['tense'] = TENSE.get(form[0], '')
        if len(form) >= 2: result['voice'] = VOICE.get(form[1], '')
        if len(form) >= 3: result['mood']  = MOOD.get(form[2], '')
        if len(form) >= 4 and form[3] in ('1', '2', '3'):
            result['person'] = form[3]
            if len(form) >= 5: result['number'] = NUMBER.get(form[4], '')
        elif len(form) >= 4:  # participle inflection: case+number+gender
            result['case']   = CASE.get(form[3], '')
            if len(form) >= 5: result['number'] = NUMBER.get(form[4], '')
            if len(form) >= 6: result['gender'] = GENDER.get(form[5], '')

    return {k: v for k, v in result.items() if v}


def parse_sp_morph(code: str) -> dict:
    """Parse a Samaritan Pentateuch (ETCBC-encoded) morph code to UD-style fields.

    Format: POS|[VERBFORM|][field=value|...]
    Examples:
      subs|gn=m|nu=sg           → noun, masculine singular
      verb|impf|ps=p3|gn=m|nu=sg|stem=]]   → 3ms imperfect Qal verb
      art                       → article
      prep                      → preposition

    Stem codes use ETCBC bracket-notation where ]X] encodes the stem's
    characteristic consonants:
      ]]  = Qal          ]H]   = Hiphil       ]N]   = Niphal
      ]T] = Hithpael     ]HT]  = Hithpael     ]W]   = Hophal (impf forms)
      ]HW]= Hophal       ]CT]  = Hishtaphel   ]HCT] = Hishtaphel
      ]F] = Hithpolel    ]HF]  = Hithpolel    ]S]   = Hithpolel
      ]Y] = Hithpael     ]>]   = Qal (hollow root variant)
    """
    if not code:
        return {}
    parts = code.split('|')
    pos_raw = parts[0]

    POS_MAP = {
        'subs': 'noun',         'nmpr': 'proper noun',
        'adjv': 'adjective',    'advb': 'adverb',
        'verb': 'verb',
        'art':  'article',      'prep': 'preposition',
        'conj': 'conjunction',  'intj': 'interjection',
        'prps': 'pronoun',      'prde': 'pronoun',
        'prre': 'pronoun',      'prin': 'pronoun',
        'inrg': 'particle',     'nega': 'particle',
    }
    pos = POS_MAP.get(pos_raw)
    if not pos:
        return {}
    result: dict = {'pos': pos}

    # Verb aspect/tense codes (second pipe segment when POS is verb)
    ASPECT_MAP = {
        'perf': ('perfect',               'indicative'),
        'impf': ('imperfect',             'indicative'),
        'wayq': ('imperfect (sequential)', 'indicative'),
        'impv': (None,                    'imperative'),
        'infa': (None,                    'infinitive (absolute)'),
        'infc': (None,                    'infinitive (construct)'),
        'ptca': (None,                    'participle (active)'),
        'ptcp': (None,                    'participle (passive)'),
    }
    STEM_MAP = {
        ']]':    'Qal',          ']H]':   'Hiphil',
        ']N]':   'Niphal',       ']T]':   'Hithpael',
        ']HT]':  'Hithpael',     ']W]':   'Hophal',
        ']HW]':  'Hophal',       ']CT]':  'Hishtaphel',
        ']HCT]': 'Hishtaphel',   ']>]':   'Qal',
        ']F]':   'Hithpolel',    ']HF]':  'Hithpolel',
        ']S]':   'Hithpolel',    ']Y]':   'Hithpael',
    }
    STEM_VOICE = {
        'Qal': 'active',        'Hiphil': 'active',
        'Niphal': 'passive',    'Hithpael': 'reflexive',
        'Hophal': 'passive',    'Hishtaphel': 'reflexive',
        'Hithpolel': 'reflexive',
    }
    PERSON_MAP = {'p1': '1', 'p2': '2', 'p3': '3'}
    GENDER_MAP = {'m': 'masculine', 'f': 'feminine', 'c': 'common', 'b': 'common'}
    NUMBER_MAP = {'sg': 'singular', 'pl': 'plural',  'du': 'dual'}
    STATE_MAP  = {'a': 'absolute',  'c': 'construct', 'd': 'determined'}

    field_idx = 1
    if pos_raw == 'verb' and len(parts) > 1 and parts[1] in ASPECT_MAP:
        tense, mood = ASPECT_MAP[parts[1]]
        if tense: result['tense'] = tense
        if mood:  result['mood']  = mood
        field_idx = 2

    for part in parts[field_idx:]:
        if '=' not in part:
            continue
        key, val = part.split('=', 1)
        if key == 'ps':
            p = PERSON_MAP.get(val)
            if p: result['person'] = p
        elif key == 'gn':
            g = GENDER_MAP.get(val)
            if g: result['gender'] = g
        elif key == 'nu':
            n = NUMBER_MAP.get(val)
            if n: result['number'] = n
        elif key == 'st':
            s = STATE_MAP.get(val)
            if s: result['state'] = s
        elif key == 'stem':
            stem = STEM_MAP.get(val)
            if stem:
                result['stem']  = stem
                voice = STEM_VOICE.get(stem)
                if voice: result['voice'] = voice

    return {k: v for k, v in result.items() if v}


class VersificationMapper:
    """Maps MT (org) verse references to their equivalents in LXX and VUL.

    Copenhagen Alliance mappedVerses keys are tradition-space; values are org/MT-space.
    We invert the map so we can go org → tradition at build time.
    """

    CANON_TO_CODE: Dict[str, str] = {
        'Genesis': 'GEN', 'Exodus': 'EXO', 'Leviticus': 'LEV',
        'Numbers': 'NUM', 'Deuteronomy': 'DEU', 'Joshua': 'JOS',
        'Judges': 'JDG', 'Ruth': 'RUT', '1Samuel': '1SA', '2Samuel': '2SA',
        '1Kings': '1KI', '2Kings': '2KI', '1Chronicles': '1CH', '2Chronicles': '2CH',
        'Ezra': 'EZR', 'Nehemiah': 'NEH', 'Esther': 'EST', 'Job': 'JOB',
        'Psalms': 'PSA', 'Proverbs': 'PRO', 'Ecclesiastes': 'ECC', 'Song': 'SNG',
        'Isaiah': 'ISA', 'Jeremiah': 'JER', 'Lamentations': 'LAM',
        'Ezekiel': 'EZK', 'Daniel': 'DAN', 'Hosea': 'HOS', 'Joel': 'JOL',
        'Amos': 'AMO', 'Obadiah': 'OBA', 'Jonah': 'JON', 'Micah': 'MIC',
        'Nahum': 'NAM', 'Habakkuk': 'HAB', 'Zephaniah': 'ZEP', 'Haggai': 'HAG',
        'Zechariah': 'ZEC', 'Malachi': 'MAL',
    }
    CODE_TO_CANON: Dict[str, str] = {v: k for k, v in CANON_TO_CODE.items()}

    # Tradition-specific display names for book codes where the LXX uses a different title
    LXX_DISPLAY: Dict[str, str] = {
        '1SA': 'I Kingdoms', '2SA': 'II Kingdoms',
        '1KI': 'III Kingdoms', '2KI': 'IV Kingdoms',
    }
    VUL_DISPLAY: Dict[str, str] = {}
    KJV_DISPLAY: Dict[str, str] = {}

    TRADITION_FILES = (
        ('lxx', 'lxx.json'),
        ('vul', 'vul.json'),
        ('kjv', 'eng.json'),
    )

    def __init__(self, mapping_source: Path):
        self._maps: Dict[str, Dict] = {}
        self._display: Dict[str, Dict[str, str]] = {
            'lxx': self.LXX_DISPLAY,
            'vul': self.VUL_DISPLAY,
            'kjv': self.KJV_DISPLAY,
        }
        # Unified file (thb.versification.json) or legacy directory
        if mapping_source.is_file():
            self._load_unified(mapping_source)
        else:
            self._load_directory(mapping_source)

    def _load_unified(self, path: Path):
        """Load versification from unified thb.versification.json."""
        with open(path, encoding='utf-8') as f:
            unified = json.load(f)
        sources = unified.get('sources', {})

        lxx_combined = dict(sources.get('lxx', {}).get('data', {}).get('mappedVerses', {}))
        sup_data = sources.get('supplement', {}).get('data', {})
        sup_entries = sup_data.get('mappedVerses', sup_data)
        lxx_combined.update(sup_entries)
        print(f"  lxx supplement: {len(sup_entries)} additional entries merged")
        self._maps['lxx'] = self._build_inverted(lxx_combined)
        print(f"  lxx: {len(self._maps['lxx'])} org->tradition verse mappings loaded")

        for tradition, key in [('vul', 'vul'), ('kjv', 'kjv')]:
            combined = dict(sources.get(key, {}).get('data', {}).get('mappedVerses', {}))
            self._maps[tradition] = self._build_inverted(combined)
            print(f"  {tradition}: {len(self._maps[tradition])} org->tradition verse mappings loaded")

    def _load_directory(self, mapping_dir: Path):
        """Legacy: load versification from directory of individual JSON files."""
        for tradition, filename in self.TRADITION_FILES:
            p = mapping_dir / filename
            if not p.exists():
                print(f"Warning: {p} not found — versification mapping for {tradition} disabled")
                self._maps[tradition] = {}
                continue
            with open(p, encoding='utf-8') as f:
                data = json.load(f)
            combined = dict(data.get('mappedVerses', {}))

            if tradition == 'lxx':
                sup_path = mapping_dir / 'lxx_supplement.json'
                if sup_path.exists():
                    with open(sup_path, encoding='utf-8') as f:
                        sup = json.load(f)
                    sup_entries = sup.get('mappedVerses', {})
                    combined.update(sup_entries)
                    print(f"  lxx supplement: {len(sup_entries)} additional entries merged")

            self._maps[tradition] = self._build_inverted(combined)
            print(f"  {tradition}: {len(self._maps[tradition])} org->tradition verse mappings loaded")

    @staticmethod
    def _expand(ref: str) -> List[Tuple[str, int, int]]:
        """Parse 'BOOK CH:V' or 'BOOK CH:V-V2' → list of (book_code, ch, v) tuples."""
        m = re.match(r'^(\S+)\s+(\d+):(\d+)(?:-(\d+))?$', ref.strip())
        if not m:
            return []
        book, ch = m.group(1), int(m.group(2))
        v1 = int(m.group(3))
        v2 = int(m.group(4)) if m.group(4) else v1
        return [(book, ch, v) for v in range(v1, v2 + 1)]

    def _build_inverted(self, mapped_verses: dict) -> dict:
        """Invert mappedVerses: (trad→org) becomes (org→[trad])."""
        inverted: Dict[tuple, List[tuple]] = {}
        for trad_ref, org_ref in mapped_verses.items():
            trad = self._expand(trad_ref)
            org  = self._expand(org_ref)
            if not trad or not org or len(trad) != len(org):
                continue
            for org_entry, trad_entry in zip(org, trad):
                if org_entry == trad_entry:
                    continue  # skip identity mappings
                inverted.setdefault(org_entry, []).append(trad_entry)
        return inverted

    def resolve(self, tradition: str, canonical_book: str, chapter: int, verse: int
                ) -> Optional[Tuple[List[Tuple[int, int]], str]]:
        """Resolve an MT verse to its equivalent in the given tradition.

        Returns None when the mapping is 1:1 (same book/chapter/verse — no label needed).
        Otherwise returns ([(trad_ch, trad_v), ...], display_label).
        The caller fetches the content for each (trad_ch, trad_v) and concatenates words.
        """
        org_code = self.CANON_TO_CODE.get(canonical_book)
        if not org_code:
            return None
        entries = self._maps.get(tradition, {}).get((org_code, chapter, verse))
        if not entries:
            return None

        trad_refs = [(e[1], e[2]) for e in entries]
        trad_book_code = entries[0][0]

        display_map = self._display.get(tradition, {})
        book_display = display_map.get(trad_book_code) or self.CODE_TO_CANON.get(trad_book_code, trad_book_code)

        if len(trad_refs) == 1:
            trad_ch, trad_v = trad_refs[0]
            verse_part = f"{trad_ch}:{trad_v}"
        else:
            first_ch, first_v = trad_refs[0]
            last_ch,  last_v  = trad_refs[-1]
            verse_part = (f"{first_ch}:{first_v}–{last_v}"
                          if first_ch == last_ch
                          else f"{first_ch}:{first_v}–{last_ch}:{last_v}")

        label = (f"{book_display} {verse_part}"
                 if trad_book_code != org_code
                 else verse_part)

        return trad_refs, label


def parse_dss_morph(code: str) -> dict:
    """Parse a Text-Fabric DSS morphology code → UD-style dict."""
    if not code or code in ('unknown', 'verb:unknown', 'verb'):
        return {}
    TENSE_MAP = {
        'perf': 'perfect', 'impf': 'imperfect', 'wayy': 'wayyiqtol',
        'impv': 'imperative', 'infc': 'infinitive construct',
        'infa': 'infinitive absolute', 'ptca': 'active participle',
        'ptcp': 'passive participle',
    }
    base, _, vf = code.partition(':')
    if base == 'verb':
        result: dict = {'pos': 'verb'}
        if vf in ('perf', 'impf', 'wayy'):
            result['tense'] = TENSE_MAP[vf]
        elif vf == 'impv':
            result['mood'] = TENSE_MAP[vf]
        elif vf in ('infc', 'infa'):
            result['mood'] = TENSE_MAP[vf]
        elif vf in ('ptca', 'ptcp'):
            result['aspect'] = TENSE_MAP[vf]
        return result
    POS_MAP = {
        'subs': 'noun', 'ptcl': 'particle', 'adjv': 'adjective',
        'pron': 'pronoun', 'numr': 'numeral', 'suff': 'suffix',
    }
    pos = POS_MAP.get(base, '')
    return {'pos': pos} if pos else {}


def mark_dss_lacunae(dss_data: dict) -> None:
    """Record which DSS verses begin inside a lacuna, and tag words to match.

    A lacuna bracket can open in one verse and close in a later one, so a verse
    cannot be read on its own. Sets ``lacuna_open`` on each scroll entry and
    recomputes each word's ``reconstructed`` value from the true state.

    The first bracket in a verse settles its opening state: "]" means the verse
    starts inside a lacuna, "[" means it does not. A verse with no brackets
    lies inside a lacuna only if the previous verse on the same fragment left
    one open, the next bracket on that fragment does not open a new one, and
    none of its letters carry damage signs (which only surviving ink can have).
    """
    for chapters in dss_data.values():
        by_scroll: Dict[str, list] = {}
        for chapter in chapters:
            for verse in chapter['verses']:
                for entry in verse.get('scrolls', []):
                    if entry.get('words'):
                        by_scroll.setdefault(entry.get('scroll', ''), []).append(entry)

        for entries in by_scroll.values():
            texts = [''.join(w.get('surface_full', '') for w in e['words'])
                     for e in entries]
            is_open = False
            last_fragment = None
            for i, entry in enumerate(entries):
                words = entry['words']
                first = re.search(r'[\[\]]', texts[i])
                if first:
                    is_open = first.group() == ']'
                elif is_open:
                    is_open = (words[0].get('fragment') == last_fragment
                               and not re.search(r'[#?]', texts[i]))
                    for j in range(i + 1, len(entries)):
                        if not is_open or entries[j]['words'][0].get('fragment') != last_fragment:
                            break
                        following = re.search(r'[\[\]]', texts[j])
                        if following:
                            is_open = following.group() == ']'
                            break
                entry['lacuna_open'] = is_open

                for word in words:
                    surface = word.get('surface_full', '')
                    brackets = re.findall(r'[\[\]]', surface)
                    if brackets:
                        word['reconstructed'] = 'partial'
                        is_open = brackets[-1] == '['
                    elif is_open:
                        word['reconstructed'] = 'full'
                    else:
                        word.pop('reconstructed', None)
                last_fragment = words[-1].get('fragment')


class THBSiteBuilder:
    def __init__(self, backend_dir: str, template_path: str,
                 concordance_template_path: str, output_dir: str):
        """Initialize the site builder with required file paths."""
        self.backend_dir = backend_dir
        self.template_path = template_path
        self.concordance_template_path = concordance_template_path
        self.output_dir = output_dir
        
        # Chapter counts for navigation - Fixed Malachi to 3 chapters
        self.chapter_counts = {
            'Genesis': 50, 'Exodus': 40, 'Leviticus': 27, 'Numbers': 36, 'Deuteronomy': 34,
            'Joshua': 24, 'Judges': 21, 'Ruth': 4, '1Samuel': 31, '2Samuel': 24,
            '1Kings': 22, '2Kings': 25, '1Chronicles': 29, '2Chronicles': 36,
            'Ezra': 10, 'Nehemiah': 13, 'Esther': 10, 'Job': 42, 'Psalms': 150,
            'Proverbs': 31, 'Ecclesiastes': 12, 'Song': 8, 'Isaiah': 66, 'Jeremiah': 52,
            'Lamentations': 5, 'Ezekiel': 48, 'Daniel': 12, 'Hosea': 14, 'Joel': 4,
            'Amos': 9, 'Obadiah': 1, 'Jonah': 4, 'Micah': 7, 'Nahum': 3, 'Habakkuk': 3,
            'Zephaniah': 3, 'Haggai': 2, 'Zechariah': 14, 'Malachi': 3
        }
        
        self.tradition_mapping = {
            'mt': 'hebrew',
            'lxx': 'greek', 
            'vul': 'latin',
            'sp': 'samaritan',
            'kjv': 'english',
            'dss': 'qumran'
        }
        
        # Load data
        self.thb_data = None
        self.template = None
        self.concordance_template = None
        self.concordance_data: Dict[str, Any] = {}   # book → ch → verse → {H…: {Book: count}}
        self.mt_lexicon: Dict[str, Any] = {}
        self.lxx_lexicon: Dict[str, Any] = {}
        self.vul_lexicon: Dict[str, Any] = {}
        self.mapper: Optional[VersificationMapper] = None
        # Reverse index: consonantal Hebrew → MT Strong's code, built from mt_lexicon
        self._sp_consonant_index: Dict[str, str] = {}
        # Occurrence index: tradition → lemma_key → [(book, ch, verse), ...]
        self.occurrence_index: Dict[str, Dict[str, List[Tuple[str, int, int]]]] = {}
        # Hapax legomena: tradition → set of lemma_keys with exactly 1 verse occurrence
        self.hapax: Dict[str, Set[str]] = {}
        # Per-page conc-key tracking: tradition → set of keys seen this chapter
        self._page_conc_keys: Dict[str, Set[str]] = {}
        # Alignment data: (book, chapter, verse, tradition) →
        #   {surface: [(tid, wid_str), ...]}  — ordered list; consumed in sequence
        #   during rendering so repeated surfaces (e.g. את) get the right thought.
        self.alignment: Dict[Tuple[str,int,int,str], Dict[str,List[Tuple[int,str]]]] = {}

    def get_tradition_book_name(self, canonical_book: str, tradition: str) -> str:
        """Get the correct book name for a specific tradition."""
        
        # Book name variations by tradition
        book_name_map = {
            # Books with potential numbering issues - JSON uses spaces
            '1Samuel': {
                'mt': '1 Samuel',
                'lxx': '1 Samuel', 
                'vul': '1 Samuel',
                'sp': 'NOT_AVAILABLE',
                'kjv': '1 Samuel',
                'dss': '1 Samuel'
            },
            '2Samuel': {
                'mt': '2 Samuel',
                'lxx': '2 Samuel',
                'vul': '2 Samuel', 
                'sp': 'NOT_AVAILABLE',
                'kjv': '2 Samuel',
                'dss': '2 Samuel'
            },
            '1Kings': {
                'mt': '1 Kings',
                'lxx': '1 Kings',
                'vul': '1 Kings',
                'sp': 'NOT_AVAILABLE', 
                'kjv': '1 Kings',
                'dss': '1 Kings'
            },
            '2Kings': {
                'mt': '2 Kings',
                'lxx': '2 Kings',
                'vul': '2 Kings',
                'sp': 'NOT_AVAILABLE',
                'kjv': '2 Kings', 
                'dss': '2 Kings'
            },
            '1Chronicles': {
                'mt': '1 Chronicles',
                'lxx': '1 Chronicles',
                'vul': '1 Chronicles',
                'sp': 'NOT_AVAILABLE',
                'kjv': '1 Chronicles',
                'dss': '1 Chronicles'
            },
            '2Chronicles': {
                'mt': '2 Chronicles', 
                'lxx': '2 Chronicles',
                'vul': '2 Chronicles',
                'sp': 'NOT_AVAILABLE',
                'kjv': '2 Chronicles',
                'dss': '2 Chronicles'
            },
            'Song': {
                'mt': 'Song of Songs',
                'lxx': 'Song of Songs',
                'vul': 'Song of Songs',
                'sp': 'NOT_AVAILABLE',
                'kjv': 'Song of Songs',
                'dss': 'Song of Songs'
            }
        }
        
        # Add non-Torah books (no SP)
        non_torah_books = ['Joshua', 'Judges', 'Ruth', 'Esther', 'Job', 'Psalms', 
                          'Proverbs', 'Ecclesiastes', 'Isaiah', 'Jeremiah', 
                          'Lamentations', 'Ezekiel', 'Daniel', 'Hosea', 'Joel',
                          'Amos', 'Obadiah', 'Jonah', 'Micah', 'Nahum', 'Habakkuk',
                          'Zephaniah', 'Haggai', 'Zechariah', 'Malachi']
        
        for book in non_torah_books:
            # Special cases for LXX book names
            if book == 'Joshua':
                book_name_map[book] = {
                    'mt': book, 'lxx': book, 'vul': book,
                    'sp': 'NOT_AVAILABLE', 'kjv': book, 'dss': book
                }
            elif book == 'Judges':
                book_name_map[book] = {
                    'mt': book, 'lxx': book, 'vul': book,
                    'sp': 'NOT_AVAILABLE', 'kjv': book, 'dss': book
                }
            else:
                book_name_map[book] = {
                    'mt': book, 'lxx': book, 'vul': book, 
                    'sp': 'NOT_AVAILABLE', 'kjv': book, 'dss': book
                }
        
        # Add Torah books (have all traditions)
        torah_books = ['Genesis', 'Exodus', 'Leviticus', 'Numbers', 'Deuteronomy']
        for book in torah_books:
            book_name_map[book] = {
                'mt': book, 'lxx': book, 'vul': book, 
                'sp': book, 'kjv': book, 'dss': book
            }
        
        if canonical_book in book_name_map:
            return book_name_map[canonical_book].get(tradition, canonical_book)
        
        # Default fallback
        if tradition == 'sp' and canonical_book not in torah_books:
            return 'NOT_AVAILABLE'
        
        return canonical_book
        
    def load_data(self):
        """Load all required data files."""
        backend = Path(self.backend_dir)

        print("Loading THB tradition data...")
        self.thb_data = {}
        for trad in ('mt', 'lxx', 'vul', 'sp', 'kjv', 'dss'):
            path = backend / f'thb.{trad}.json'
            if path.exists():
                print(f"  Loading thb.{trad}.json ({path.stat().st_size // 1024 // 1024} MB)...")
                with open(path, 'r', encoding='utf-8') as f:
                    self.thb_data[trad] = json.load(f)

        mark_dss_lacunae(self.thb_data.get('dss', {}))

        # Language applies to the original word, including split morphemes.
        # Preserve it in memory for segments whose own code omits H/A.
        for chapters in self.thb_data.get('mt', {}).values():
            for chapter in chapters:
                for verse in chapter['verses']:
                    language = 'H'
                    for word in verse['words']:
                        morph = word.get('morph', '')
                        language, _ = split_oshb_language(morph, language)
                        word['_morph_language'] = language

        print("Loading template...")
        with open(self.template_path, 'r', encoding='utf-8') as f:
            self.template = f.read()
        with open(self.concordance_template_path, 'r', encoding='utf-8') as f:
            self.concordance_template = f.read()

        print("Loading lexicon files...")
        for _trad, _attr in [('mt', 'mt_lexicon'), ('lxx', 'lxx_lexicon'), ('vul', 'vul_lexicon')]:
            _path = backend / f'thb.lexicon.{_trad}.json'
            with open(_path, encoding='utf-8') as f:
                _data = json.load(f)
            setattr(self, _attr, _data.get('entries', {}))
            print(f"  {_trad}: {len(getattr(self, _attr)):,} entries")

        print("Loading concordance (per-book)...")
        concordance_dir = backend / 'concordance'
        self.concordance_data = {}
        total = 0
        for filepath in sorted(concordance_dir.glob('*.json')):
            with open(filepath, encoding='utf-8') as f:
                book_con = json.load(f)
            book_name = book_con['book']
            self.concordance_data[book_name] = book_con['entries']
            total += sum(len(vv) for vv in book_con['entries'].values())
        print(f"  {total:,} verses loaded")

        # Build SP consonantal reverse-index
        for _code, _entry in self.mt_lexicon.items():
            if not re.fullmatch(r'\d+', _code):
                continue
            _heb = _entry.get('hebrew', '')
            if not (_heb and re.search(r'[֐-׿]', _heb)):
                continue
            for _token in _heb.split():
                _token = _token.strip('.,;:')
                if not re.search(r'[֐-׿]', _token):
                    continue
                _cons = _strip_nikkud(_token)
                if _cons and _cons not in self._sp_consonant_index:
                    self._sp_consonant_index[_cons] = _code
        print(f"  SP consonantal index: {len(self._sp_consonant_index)} entries")

        print("Loading versification mappings...")
        self.mapper = VersificationMapper(backend / 'thb.versification.json')

        print("Loading Aleppo Codex page index...")
        aleppo_path = backend / 'thb.aleppo.json'
        if aleppo_path.exists():
            with open(aleppo_path, encoding='utf-8') as f:
                self.aleppo_pages = json.load(f)
            print(f"  {len(self.aleppo_pages)} facsimile pages loaded")
        else:
            self.aleppo_pages = []
            print("  thb.aleppo.json not found — Aleppo links disabled")

        self.build_concordance_data()
        self._load_alignment_data()

    def _aleppo_url(self, book: str, chapter: int, verse: int) -> Optional[str]:
        """Return the archive.org facsimile URL for the Aleppo page containing
        (book, chapter, verse), or None if the verse is not attested."""
        for entry in self.aleppo_pages:
            same_book = entry['book'] == entry['closing_book']
            if same_book:
                if (book == entry['book']
                        and (chapter, verse) >= (entry['ch_from'], entry['v_from'])
                        and (chapter, verse) <= (entry['ch_to'], entry['v_to'])):
                    return self._aleppo_archive_url(entry['file'])
            else:
                if (book == entry['book']
                        and (chapter, verse) >= (entry['ch_from'], entry['v_from'])):
                    return self._aleppo_archive_url(entry['file'])
                if (book == entry['closing_book']
                        and (chapter, verse) <= (entry['ch_to'], entry['v_to'])):
                    return self._aleppo_archive_url(entry['file'])
        return None

    @staticmethod
    def _aleppo_archive_url(file_num: int) -> str:
        n = file_num if file_num % 2 == 1 else file_num - 1
        return f'https://archive.org/details/Aleppo_Codex_fascimile_edition/page/n{n}/mode/2up'

    def _lemma_key(self, word: Dict[str, Any], tradition: str) -> str:
        """Canonical lookup key for a word token in a given tradition."""
        if tradition == 'mt':
            parts = word.get('lemma', '').strip().split()
            raw = parts[0] if parts else ''
            return f'H{raw}' if raw and re.fullmatch(r'\d+', raw) else ''
        if tradition == 'lxx':
            return word.get('lemma', '').strip() or ''
        if tradition == 'vul':
            return _normalize_latin(word.get('lemma', '')) or ''
        if tradition == 'kjv':
            return word.get('strongs', '') or ''
        if tradition == 'sp':
            raw = word.get('lemma', '')
            clean = re.sub(r'[=\[/]+$', '', raw).strip()
            return _strip_nikkud(clean) or ''
        if tradition == 'dss':
            raw = word.get('lemma', '')
            clean = re.sub(r'_\d+$', '', raw).strip()
            return _strip_nikkud(clean) or ''
        return ''

    def build_concordance_data(self):
        """Build per-tradition occurrence lists from loaded text data.

        Populates self.occurrence_index and self.hapax.
        Deduplicates by (book, chapter, verse) — a lemma appearing twice in
        the same verse is counted once for concordance purposes.
        """
        print("Building concordance occurrence index...")
        for tradition in ('mt', 'lxx', 'vul', 'sp', 'kjv', 'dss'):
            index: Dict[str, List[Tuple[str, int, int]]] = {}
            seen: Dict[str, Set[Tuple[str, int, int]]] = {}
            trad_data = self.thb_data.get(tradition, {})
            for canon_book in self.chapter_counts:
                trad_book_name = self.get_tradition_book_name(canon_book, tradition)
                if trad_book_name == 'NOT_AVAILABLE':
                    continue
                for chap in trad_data.get(trad_book_name, []):
                    ch = chap.get('chapter')
                    for verse in chap.get('verses', []):
                        vn = verse.get('verse')
                        ref = (canon_book, ch, vn)
                        if tradition == 'dss':
                            words = [w for s in verse.get('scrolls', [])
                                     for w in s.get('words', [])]
                        else:
                            words = verse.get('words', [])
                        for word in words:
                            if word.get('is_sof_pasuq'):
                                continue
                            key = self._lemma_key(word, tradition)
                            if not key:
                                continue
                            if ref not in seen.setdefault(key, set()):
                                index.setdefault(key, []).append(ref)
                                seen[key].add(ref)
            self.occurrence_index[tradition] = index
            hapax = {k for k, v in index.items() if len(v) == 1}
            self.hapax[tradition] = hapax
            total_occ = sum(len(v) for v in index.values())
            print(f"  {tradition}: {len(index):,} lemmas, "
                  f"{len(hapax):,} hapax, {total_occ:,} total occurrences")

    # Maps word-level JSON tradition keys → internal tradition keys
    _ALIGN_TRAD_MAP: Dict[str, str] = {
        'WLC': 'mt', 'LXX': 'lxx', 'VUL': 'vul',
        'SP': 'sp', 'KJV': 'kjv', 'DSS': 'dss',
    }

    def _load_alignment_data(self):
        """Load thought-unit and word-level alignment from backend/alignment/.

        Populates self.alignment:
            (book, chapter, verse, tradition) → {surface: [(tid, wid_str), ...]}

        Values are ORDERED LISTS so repeated surfaces (e.g. את in multiple thoughts)
        are consumed in sequence during rendering — each encounter pops the next entry.

        MT is built from the word-level token sequence (canonical order).
        Other traditions are built from the thought-level tradition text (in thought order).
        wid comes from the word-level JSON and may be '' when no mapping exists.
        """
        backend = Path(self.backend_dir)
        thought_dir = backend / 'alignment' / 'thought' / 'wlc'
        word_dir    = backend / 'alignment' / 'word'    / 'wlc'

        if not thought_dir.exists() or not word_dir.exists():
            return

        _PUNCT = frozenset({'׃', '·', ',', '.', ';', ':', '!', '?'})

        _BOOK_ALIASES = {"Song of Solomon": "Song of Songs"}
        files_loaded = 0
        for thought_file in sorted(thought_dir.glob('*.json')):
            word_file = word_dir / thought_file.name
            # word file is optional — MT alignment will be absent for missing verses

            stem = thought_file.stem
            dot  = stem.rfind('.')
            if dot == -1:
                continue
            book = stem[:dot].replace('_', ' ')
            book = _BOOK_ALIASES.get(book, book)
            book = book.replace(' ', '')  # match chapter_counts keys e.g. "1Samuel"
            try:
                chapter = int(stem[dot + 1:])
            except ValueError:
                continue

            try:
                thought_data = json.loads(thought_file.read_text(encoding='utf-8'))
            except Exception:
                continue
            try:
                word_data = json.loads(word_file.read_text(encoding='utf-8')) if word_file.exists() else {}
            except Exception:
                word_data = {}

            all_verse_strs = set(word_data) | set(thought_data)
            for verse_str in all_verse_strs:
                try:
                    verse = int(verse_str)
                except ValueError:
                    continue

                w_thoughts = word_data.get(verse_str, [])
                t_thoughts = thought_data.get(verse_str, [])
                if not isinstance(w_thoughts, list) or not isinstance(t_thoughts, list):
                    continue

                # ── wid lookup: {int_trad: {surface: [wid_key, ...]}} ORDERED list
                # Multiple occurrences of the same surface get distinct wid_keys in
                # appearance order so "τῶν" at position 3 and "τῶν" at position 7
                # don't collapse to the same wid.
                wid_lookup: Dict[str, Dict[str, List[str]]] = {}
                for w_obj in w_thoughts:
                    tid = w_obj.get('thought_id')
                    tokens = w_obj.get('tokens', [])
                    if not isinstance(tokens, list):
                        continue
                    for wid, token in enumerate(tokens):
                        wid_key = f'{tid}:{wid}'
                        mt_surf = (token.get('token') or '').strip()
                        if mt_surf:
                            wid_lookup.setdefault('mt', {}).setdefault(mt_surf, []).append(wid_key)
                        for json_trad, int_trad in self._ALIGN_TRAD_MAP.items():
                            if int_trad == 'mt':
                                continue
                            val = token.get(json_trad)
                            if not val:
                                continue
                            for p in (s.strip() for s in val.split() if s.strip()):
                                wid_lookup.setdefault(int_trad, {}).setdefault(p, []).append(wid_key)

                # ── MT: ordered list from word-level token sequence (every token in order)
                mt_map: Dict[str, List[Tuple[int, str]]] = {}
                for w_obj in w_thoughts:
                    tid = w_obj.get('thought_id')
                    tokens = w_obj.get('tokens', [])
                    if not isinstance(tokens, list):
                        continue
                    for wid, token in enumerate(tokens):
                        surface = (token.get('token') or '').strip()
                        if surface:
                            mt_map.setdefault(surface, []).append((tid, f'{tid}:{wid}'))
                if mt_map:
                    self.alignment[(book, chapter, verse, 'mt')] = mt_map

                # ── Non-MT: ordered list from thought-level tradition text
                # Consume wid_lookup entries in sequence so repeated surfaces
                # (e.g. "τῶν" twice) get distinct wid keys.
                for json_trad, int_trad in self._ALIGN_TRAD_MAP.items():
                    if int_trad == 'mt':
                        continue
                    trad_map: Dict[str, List[Tuple[int, str]]] = {}
                    wid_counters: Dict[str, int] = {}  # surface → next index to consume
                    for t_obj in t_thoughts:
                        tid = t_obj.get('thought_id')
                        if tid is None:
                            continue
                        text = t_obj.get('traditions', {}).get(json_trad) or ''
                        if int_trad == 'dss' and text.startswith('['):
                            text = re.sub(r'^\[[^\]]+\]\s*', '', text)
                        for surface in text.split():
                            surface = surface.strip()
                            if not surface or surface in _PUNCT:
                                continue
                            wid_list = wid_lookup.get(int_trad, {}).get(surface, [])
                            idx = wid_counters.get(surface, 0)
                            wid_key = wid_list[idx] if idx < len(wid_list) else (wid_list[-1] if wid_list else '')
                            wid_counters[surface] = idx + 1
                            trad_map.setdefault(surface, []).append((tid, wid_key))
                    if trad_map:
                        self.alignment[(book, chapter, verse, int_trad)] = trad_map

            files_loaded += 1

        if files_loaded:
            print(f"  Alignment: {files_loaded} chapter(s) loaded "
                  f"({len(self.alignment)} verse-tradition keys)")

    _TRADITION_LABELS: Dict[str, str] = {
        'mt':  'Hebrew — Masoretic Text',
        'lxx': 'Greek — Septuagint',
        'vul': 'Latin — Vulgate',
        'kjv': 'English — KJV',
        'dss': 'Hebrew — Dead Sea Scrolls',
        'sp':  'Hebrew — Samaritan Pentateuch',
    }
    _TRADITION_LANG: Dict[str, str] = {
        'mt': 'he', 'lxx': 'el', 'vul': 'la',
        'kjv': 'en', 'dss': 'he', 'sp': 'he',
    }

    def _concordance_definition(self, tradition: str, key: str) -> str:
        """Definition HTML for a concordance stub page."""
        if tradition in ('mt', 'kjv', 'sp', 'dss'):
            code = key[1:] if key.startswith('H') else key
            entry = self.mt_lexicon.get(code, {})
            parts = []
            if entry.get('thb_def'):
                parts.append(f'<p class="def-thb">{html.escape(entry["thb_def"])}</p>')
            if entry.get('strongs_def'):
                parts.append(f'<p class="def-strongs"><em>Strong\'s:</em> '
                              f'{html.escape(entry["strongs_def"])}</p>')
            if entry.get('bdb_def'):
                bdb = entry['bdb_def'].replace('\n\n', '<hr>').replace('\n', '<br>')
                parts.append(f'<div class="def-bdb"><em>BDB:</em> {bdb}</div>')
            return ''.join(parts)
        if tradition == 'lxx':
            entry = self.lxx_lexicon.get(key, {})
            parts = []
            if entry.get('thb_def'):
                parts.append(f'<p class="def-thb">{html.escape(entry["thb_def"])}</p>')
            if entry.get('lsj_def'):
                parts.append(f'<p class="def-lsj"><em>LSJ:</em> '
                              f'{html.escape(entry["lsj_def"])}</p>')
            return ''.join(parts)
        if tradition == 'vul':
            entry = self.vul_lexicon.get(key, {})
            parts = []
            if entry.get('thb_def'):
                parts.append(f'<p class="def-thb">{html.escape(entry["thb_def"])}</p>')
            if entry.get('ls_def'):
                parts.append(f'<p class="def-ls"><em>L&amp;S:</em> '
                              f'{html.escape(entry["ls_def"])}</p>')
            return ''.join(parts)
        return ''

    _RTL_TRADITIONS = frozenset({'mt', 'sp', 'dss'})

    def _build_verse_lookup(self, tradition: str,
                            canon_book: str) -> Dict[Tuple[int, int], str]:
        """Return a (chapter, verse) → surface_text map for one book/tradition."""
        lookup: Dict[Tuple[int, int], str] = {}
        trad_book = self.get_tradition_book_name(canon_book, tradition)
        if trad_book == 'NOT_AVAILABLE':
            return lookup
        surf_key = 'surface_full' if tradition == 'dss' else 'surface'
        for chap in self.thb_data.get(tradition, {}).get(trad_book, []):
            ch = chap.get('chapter')
            for verse in chap.get('verses', []):
                v = verse.get('verse')
                if tradition == 'dss':
                    words = [w for s in verse.get('scrolls', [])
                             for w in s.get('words', [])]
                else:
                    words = verse.get('words', [])
                surfaces = [
                    w.get(surf_key) or w.get('surface', '')
                    for w in words
                    if not w.get('is_sof_pasuq')
                    and (w.get(surf_key) or w.get('surface'))
                ]
                lookup[(ch, v)] = ' '.join(s for s in surfaces if s)
        return lookup

    def build_concordance_stub_page(self, tradition: str, key: str,
                                    occurrences: List[Tuple[str, int, int]]) -> str:
        """Generate the HTML for a single concordance stub page."""
        trad_label = self._TRADITION_LABELS.get(tradition, tradition.upper())
        trad_lang  = self._TRADITION_LANG.get(tradition, 'und')
        trad_short = trad_label.split('—')[0].strip()
        is_rtl     = tradition in self._RTL_TRADITIONS
        text_dir   = 'rtl' if is_rtl else 'ltr'
        n = len(occurrences)
        disp_key  = html.escape(key)
        canon_url = (f'https://thb-concordance-{tradition}.pages.dev/'
                     f'{urlquote(key, safe="")}/')

        # Group by book (already in Bible order from build_concordance_data)
        book_groups: Dict[str, List[Tuple[int, int]]] = {}
        for book, ch, v in occurrences:
            book_groups.setdefault(book, []).append((ch, v))

        n_books = len(book_groups)
        books_word = 'book' if n_books == 1 else 'books'

        occ_parts = []
        for book, refs in book_groups.items():
            book_disp = html.escape(self.get_book_display_name(book))
            book_slug = book.lower()
            count     = len(refs)
            verse_word = 'verse' if count == 1 else 'verses'
            verse_lookup = self._build_verse_lookup(tradition, book)
            rows = []
            for ch, v in refs:
                verse_text = html.escape(verse_lookup.get((ch, v), ''))
                rows.append(
                    f'<div class="vrow">'
                    f'<a class="vref" href="https://hebrewbible.dev/{book_slug}/{ch}/#v{v}">{ch}:{v}</a>'
                    f'<span class="vtext" dir="{text_dir}">{verse_text}</span>'
                    f'</div>'
                )
            occ_parts.append(
                f'<details class="book-group">'
                f'<summary class="book-summary">'
                f'<span class="book-name">{book_disp}</span>'
                f'<span class="book-count">{count} {verse_word}</span>'
                f'<span class="book-toggle">&#9654;</span>'
                f'</summary>'
                f'<div class="verse-list">{"".join(rows)}</div>'
                f'</details>'
            )
        occ_html = '\n'.join(occ_parts)
        def_html = self._concordance_definition(tradition, key) or '<em>No definition available.</em>'

        occ_count = f'{n} {"verse" if n == 1 else "verses"} &middot; {n_books} {books_word}'

        replacements = {
            '{{{LEMMA}}}':      disp_key,
            '{{{TRAD_LABEL}}}': html.escape(trad_label),
            '{{{TRAD_SHORT}}}': html.escape(trad_short),
            '{{{TRAD_LANG}}}':  trad_lang,
            '{{{TEXT_DIR}}}':   text_dir,
            '{{{CANON_URL}}}':  html.escape(canon_url),
            '{{{DEFINITION}}}': def_html,
            '{{{OCC_COUNT}}}':  occ_count,
            '{{{OCC_LIST}}}':   occ_html,
        }
        page = self.concordance_template
        for tag, value in replacements.items():
            page = page.replace(tag, value)
        return page

    def build_concordance_stubs(self):
        """Write one static concordance page per non-hapax lemma per tradition."""
        print("\nBuilding concordance stub pages...")
        out_base = Path(self.output_dir) / 'concordance'
        total = 0
        hapax_skipped = 0
        for tradition, index in self.occurrence_index.items():
            hapax = self.hapax.get(tradition, set())
            stub_count = len(index) - len(hapax)
            print(f"  {tradition}: writing {stub_count:,} stubs "
                  f"(skipping {len(hapax):,} hapax)...")
            trad_dir = out_base / tradition
            for key, occurrences in index.items():
                if key in hapax:
                    hapax_skipped += 1
                    continue
                stub_dir = trad_dir / _safe_dirname(key)
                stub_dir.mkdir(parents=True, exist_ok=True)
                page = self.build_concordance_stub_page(tradition, key, occurrences)
                (stub_dir / 'index.html').write_text(page, encoding='utf-8')
                total += 1
        print(f"  Concordance: {total:,} stubs written, {hapax_skipped:,} hapax skipped.")

    def get_book_display_name(self, book: str) -> str:
        """Get the display name for a book."""
        display_names = {
            '1Samuel': '1 Samuel', '2Samuel': '2 Samuel', '1Kings': '1 Kings', '2Kings': '2 Kings',
            '1Chronicles': '1 Chronicles', '2Chronicles': '2 Chronicles', 'Song': 'Song of Songs'
        }
        return display_names.get(book, book)
    
    # Punctuation characters that appear as standalone tokens in non-MT traditions.
    # These are baked into the preceding word span by build_word_sequence.
    INLINE_PUNCT_CHARS = frozenset([
        '.', ',', ';', ':', '!', '?', '—', '–',
        '·',  # · middle dot (LXX sentence divider)
        ';',  # ; Greek question mark
        '⸃',  # ⸃ right half bracket (LXX editorial)
        '⸆',  # ⸆ raised interpolation marker (LXX editorial)
    ])

    def build_word_span(self, word: Dict[str, Any], tradition: str,
                        align_tid: Optional[int] = None,
                        align_wid: str = '') -> str:
        """Build a clickable word span with data attributes."""
        if word.get('is_sof_pasuq', False):
            # MT sof pasuq: render as punctuation span (non-interactive)
            if tradition == 'mt':
                return '<span class="punct sof-pasuq">׃</span>'
            return ''

        # Get surface text
        if tradition == 'dss':
            surface = word.get('surface_full', word.get('surface', ''))
            # Strip spaces that are adjacent to lacuna brackets in the raw data.
            # Source encodes e.g. '[ ו' (open-bracket space word) and 'ו ]'
            # (word space close-bracket); those spaces must not appear in output.
            surface = re.sub(r'\[ ', '[', surface)
            surface = re.sub(r' \]', ']', surface)
            surface = surface.strip()
        else:
            surface = word.get('surface', '')

        if not surface:
            return ''

        # Standalone punctuation tokens (LXX/VUL/KJV): render as non-interactive
        # punct span so they display inline, and can be stripped by the toggle.
        if surface in self.INLINE_PUNCT_CHARS:
            return f'<span class="punct">{html.escape(surface)}</span>'

        # Get word class — augment with scribal-mark classes for MT
        word_class = f"{self.tradition_mapping.get(tradition, tradition)}-word"
        if word.get('has_large_letter'):
            word_class += ' large-letter'
        if word.get('has_small_letter'):
            word_class += ' small-letter'
        if word.get('has_suspended_letter'):
            word_class += ' suspended-letter'

        morph = word.get('morph', '').replace('|', '\n')
        morph_thb = word.get('morph_thb', {})

        # Concordance / hapax attributes — baked in once occurrence index is ready
        # Skip entirely for KJV italicized words (no MT equivalent)
        _conc_key = '' if (tradition == 'kjv' and word.get('italicized')) else (
            self._lemma_key(word, tradition) if self.occurrence_index else '')
        if _conc_key:
            self._page_conc_keys.setdefault(tradition, set()).add(_conc_key)
            _conc_attrs = f' data-conc-key="{html.escape(_conc_key)}"'
        else:
            _conc_attrs = ''

        # Alignment attributes — data-tid and data-wid (resolved by caller)
        # KJV italicized words are editorial insertions with no MT equivalent —
        # they get thought-level tid for context but no word-level wid.
        _is_kjv_italic = tradition == 'kjv' and word.get('italicized')
        _align_attrs = ''
        if align_tid is not None:
            _align_attrs = f' data-tid="{align_tid}"'
            if align_wid and not _is_kjv_italic:
                _align_attrs += f' data-wid="{html.escape(align_wid)}"'

        def resolve_hebrew_lemma(entry: dict, code: str) -> str:
            """Return the best available Hebrew lemma string for a Strong's entry.

            Many lexicon entries have the numeric code stored in the 'hebrew' field
            instead of real Unicode text (a pipeline gap affecting ~half the lexicon).
            When that happens, fall back to the transliteration in 'strongs_id'
            (e.g. 'H3513 — kabad' → 'kabad') rather than showing a bare number.
            """
            heb = entry.get('hebrew', '')
            if heb and re.search(r'[֐-׿]', heb):
                return heb  # real Hebrew/Aramaic script — use it
            sid = entry.get('strongs_id', '')
            m = re.search(r'—\s*(.+)', sid)
            if m:
                return m.group(1).strip()   # e.g. 'kabad'
            return f'H{code}'              # last resort: at least show 'H3513'

        def morph_thb_attrs(mai: dict) -> str:
            """Emit one data attribute per morph_thb field (omit absent ones)."""
            parts = []
            for field in ('pos', 'stem', 'tense', 'mood', 'voice', 'aspect', 'verbform', 'conjugation', 'verbcode',
                          'person', 'gender', 'number', 'state', 'case', 'degree'):
                v = mai.get(field)
                if v:
                    parts.append(f' data-{field}="{html.escape(str(v))}"')
            return ''.join(parts)

        if tradition == 'mt':
            raw_lemma = word.get('lemma', '')
            code = raw_lemma.strip().split()[0] if raw_lemma.strip() else raw_lemma
            entry = self.mt_lexicon.get(code, {})
            translit = entry.get('strongs_id', f'H{code}')
            lex_key = f'H{code}'
            if lex_key not in self._page_lex:
                self._page_lex[lex_key] = {
                    'bdb':     entry.get('bdb_def',     ''),
                    'thb':     entry.get('thb_def',     ''),
                    'strongs': entry.get('strongs_def', ''),
                }
            primary_morph = morph.split('\n')[0] if morph else ''
            mai = parse_oshb_morph(primary_morph, word.get('_morph_language', 'H'))
            mt_language = 'Aramaic' if word.get('_morph_language') == 'A' else 'Hebrew'
            return (
                f'<span class="{word_class}"'
                f' data-lemma="{html.escape(resolve_hebrew_lemma(entry, code))}"'
                f' data-strongs="{html.escape(translit)}"'
                f' data-scode="{html.escape(lex_key)}"'
                f' data-morph="{html.escape(morph)}"'
                f' data-language="{mt_language}"'
                f'{morph_thb_attrs(mai)}'
                f'{_conc_attrs}'
                f'{_align_attrs}'
                f'>{surface}</span>'
            )

        if tradition == 'lxx':
            lemma = word.get('lemma', '')
            entry = self.lxx_lexicon.get(lemma, {})
            if lemma and lemma not in self._page_lex:
                self._page_lex[lemma] = {
                    'bdb': entry.get('lsj_def', ''),
                    'thb':  entry.get('thb_def',  ''),
                }
            mai = morph_thb if morph_thb else {}
            return (
                f'<span class="{word_class}"'
                f' data-lemma="{html.escape(lemma)}"'
                f' data-lexkey="{html.escape(lemma)}"'
                f'{morph_thb_attrs(mai)}'
                f'{_conc_attrs}'
                f'{_align_attrs}'
                f'>{surface}</span>'
            )

        if tradition == 'vul':
            lemma = word.get('lemma', '')
            norm = _normalize_latin(lemma)
            entry = self.vul_lexicon.get(norm, {})
            if norm and norm not in self._page_lex:
                self._page_lex[norm] = {
                    'bdb': entry.get('ls_def', ''),
                    'thb':  entry.get('thb_def', ''),
                }
            return (
                f'<span class="{word_class}"'
                f' data-lemma="{html.escape(lemma)}"'
                f' data-lexkey="{html.escape(norm)}"'
                f'{morph_thb_attrs(morph_thb)}'
                f'{_conc_attrs}'
                f'{_align_attrs}'
                f'>{surface}</span>'
            )

        if tradition == 'kjv':
            if word.get('italicized'):
                # Editorial insertion — no MT equivalent, no lexicon/Strong's lookup
                return (
                    f'<span class="{word_class}"'
                    f' data-italicized="1"'
                    f'{_align_attrs}'
                    f'>{surface}</span>'
                )
            sid = word.get('strongs')
            if sid:
                code = sid[1:]  # strip 'H' -> e.g. '7225'
                entry = self.mt_lexicon.get(code, {})
                translit = entry.get('strongs_id', sid)
                lex_key = sid  # e.g. 'H7225'
                if lex_key not in self._page_lex:
                    self._page_lex[lex_key] = {
                        'bdb':     entry.get('bdb_def',     ''),
                        'thb':     entry.get('thb_def',     ''),
                        'strongs': entry.get('strongs_def', ''),
                    }
                heb_lemma = resolve_hebrew_lemma(entry, code)
                return (
                    f'<span class="{word_class}"'
                    f' data-lemma="{html.escape(heb_lemma)}"'
                    f' data-strongs="{html.escape(translit)}"'
                    f' data-scode="{html.escape(lex_key)}"'
                    f'{_conc_attrs}'
                    f'{_align_attrs}'
                    f'>{surface}</span>'
                )
            # Article/conjunction/preposition — no Strong's mapping
            return f'<span class="{word_class}" data-lemma="{html.escape(surface)}"{_conc_attrs}{_align_attrs}>{surface}</span>'

        if tradition == 'sp':
            lemma_raw = word.get('lemma', '')
            # Strip ETCBC lemma markers: trailing [, =[, =, / characters
            lemma_clean = re.sub(r'[=\[/]+$', '', lemma_raw).strip()
            # Parse using raw morph (pipes intact) — `morph` already has | → \n substitution
            raw_morph = word.get('morph', '')
            mai = parse_sp_morph(raw_morph) if raw_morph else {}

            # Look up lemma in MT lexicon via consonantal reverse index.
            # Strip any residual shin/sin dots from the SP lemma so it matches
            # the fully-stripped MT consonantal form in the index.
            sp_code = self._sp_consonant_index.get(_strip_nikkud(lemma_clean), '')
            if sp_code:
                sp_entry   = self.mt_lexicon.get(sp_code, {})
                lex_key    = f'H{sp_code}'
                translit   = sp_entry.get('strongs_id', lex_key)
                disp_lemma = resolve_hebrew_lemma(sp_entry, sp_code)
                if lex_key not in self._page_lex:
                    self._page_lex[lex_key] = {
                        'bdb':     sp_entry.get('bdb_def',     ''),
                        'thb':     sp_entry.get('thb_def',     ''),
                        'strongs': sp_entry.get('strongs_def', ''),
                    }
                return (
                    f'<span class="{word_class}"'
                    f' data-lemma="{html.escape(disp_lemma)}"'
                    f' data-strongs="{html.escape(translit)}"'
                    f' data-scode="{html.escape(lex_key)}"'
                    f'{morph_thb_attrs(mai)}'
                    f' data-morph="{html.escape(morph)}"'
                    f'{_conc_attrs}'
                    f'{_align_attrs}'
                    f'>{surface}</span>'
                )
            # No MT match — render with consonantal lemma and morphology only
            return (
                f'<span class="{word_class}"'
                f' data-lemma="{html.escape(lemma_clean)}"'
                f'{morph_thb_attrs(mai)}'
                f' data-morph="{html.escape(morph)}"'
                f'{_conc_attrs}'
                f'{_align_attrs}'
                f'>{surface}</span>'
            )

        # DSS — look up via MT consonantal index (mirrors SP path)
        if tradition == 'dss':
            lemma_raw   = word.get('lemma', '')
            lemma_clean = re.sub(r'_\d+$', '', lemma_raw).strip()
            raw_morph   = word.get('morph', '')
            mai         = parse_dss_morph(raw_morph) if raw_morph else {}
            _recon = word.get('reconstructed', '')
            _recon_attr = f' data-reconstructed="{_recon}"' if _recon else ''
            dss_code    = self._sp_consonant_index.get(_strip_nikkud(lemma_clean), '')
            if dss_code:
                dss_entry  = self.mt_lexicon.get(dss_code, {})
                lex_key    = f'H{dss_code}'
                translit   = dss_entry.get('strongs_id', lex_key)
                disp_lemma = resolve_hebrew_lemma(dss_entry, dss_code)
                if lex_key not in self._page_lex:
                    self._page_lex[lex_key] = {
                        'bdb':     dss_entry.get('bdb_def',     ''),
                        'thb':     dss_entry.get('thb_def',     ''),
                        'strongs': dss_entry.get('strongs_def', ''),
                    }
                return (
                    f'<span class="{word_class}"'
                    f' data-lemma="{html.escape(disp_lemma)}"'
                    f' data-strongs="{html.escape(translit)}"'
                    f' data-scode="{html.escape(lex_key)}"'
                    f'{morph_thb_attrs(mai)}'
                    f' data-morph="{html.escape(morph)}"'
                    f' data-sf="{html.escape(surface)}"'
                    f'{_recon_attr}'
                    f'{_conc_attrs}'
                    f'{_align_attrs}'
                    f'>{surface}</span>'
                )
            return (
                f'<span class="{word_class}"'
                f' data-lemma="{html.escape(lemma_clean)}"'
                f'{morph_thb_attrs(mai)}'
                f' data-morph="{html.escape(morph)}"'
                f' data-sf="{html.escape(surface)}"'
                f'{_recon_attr}'
                f'{_conc_attrs}'
                f'{_align_attrs}'
                f'>{surface}</span>'
            )

    MAQQEF = '&#x05BE;'   # Hebrew maqqef as HTML entity — survives encoding/minification

    # Single-letter inseparable prefixes in biblical Hebrew (and Aramaic):
    # ב (in/at/with)  ה (the / interrogative)  ו (and)
    # כ (like/as)     ל (to/for)               מ (from, short form)
    # ש (that/which, mostly late BH)
    HEBREW_PREFIX_CONSONANTS = frozenset('בהוכלמש')

    def is_leading_prefix(self, word: Dict[str, Any]) -> bool:
        """
        True if this word is a single-letter Hebrew inseparable prefix that
        should attach directly to the following word (no space after it).

        Used for DSS and SP, which store prefix particles as standalone tokens
        without explicit 'attach' flags.  We detect by consonantal content.
        """
        # Prefer consonantal field; fall back to surface
        text = (word.get('consonantal') or word.get('surface') or '').strip()
        return len(text) == 1 and text in self.HEBREW_PREFIX_CONSONANTS

    def word_consonants(self, word: Dict[str, Any]) -> str:
        """
        Return the bare consonantal form of a word dict — no nikkud,
        no cantillation, no combining characters.
        """
        raw = (word.get('consonantal') or word.get('surface') or '').strip()
        nfd = unicodedata.normalize('NFD', raw)
        return ''.join(c for c in nfd if not unicodedata.combining(c))

    def extract_mt_maqqef_pairs(self, mt_words: List[Dict[str, Any]]) -> Set[Tuple[str, str]]:
        """
        Scan an MT word list and return the set of (a_consonants, b_consonants)
        pairs where MT uses a maqqef join at a *word boundary* (not a
        morphological prefix split that shares the same thb_id base).

        This set is used when rendering DSS/SP verses: wherever the same
        consonant pair appears we insert maqqef to match MT cantillation.
        """
        pairs: Set[Tuple[str, str]] = set()
        prev_w: Optional[Dict[str, Any]] = None
        prev_base: str = ''

        for w in mt_words:
            cons = self.word_consonants(w)
            if not cons or w.get('is_sof_pasuq'):
                continue

            if w.get('attach_with_maqqef') and prev_w is not None:
                curr_base = w.get('thb_id', '').rsplit('-', 1)[0]
                # Skip morphological splits (same thb_id root → prefix+stem)
                if not (prev_base and curr_base and prev_base == curr_base):
                    a = self.word_consonants(prev_w)
                    if a:
                        pairs.add((a, cons))

            prev_w = w
            prev_base = w.get('thb_id', '').rsplit('-', 1)[0] if w.get('thb_id') else ''

        return pairs

    # Punctuation injected between words (baked inside or after spans)
    PASEQ         = '<span class="punct paseq"> ׀</span>'
    REVERSED_NUN  = '<span class="punct reversed-nun">׆</span>'
    SOF_PASUQ_SP  = '<span class="punct sof-pasuq"> ׃</span>'  # for non-MT punct token

    def build_word_sequence(self, words: List[Dict[str, Any]], tradition: str,
                            mt_maqqef_pairs: Optional[Set[Tuple[str, str]]] = None,
                            parashah: Optional[str] = None,
                            align_map: Optional[Dict[str, List[Tuple[int, str]]]] = None) -> str:
        """
        Render a list of word dicts as a string of HTML spans, joining
        prefix particles and maqqef-linked words without intervening spaces.

        MT / DSS-with-flags path — flag is on the word that attaches to its predecessor:
          attach=True, attach_with_maqqef=False → direct join (no separator)
          attach=True, attach_with_maqqef=True  → insert maqqef ־ (no space)

        DSS / SP inference path — no flags in source data:
          1. If the current word is a single-letter inseparable prefix
             (ב ה ו כ ל מ ש), suppress the space *before the next* word.
          2. If mt_maqqef_pairs is supplied and the current (prev, curr)
             consonant pair appears in it, insert a maqqef instead of a space.

        Each word remains its own independent <span> so lemma data is intact.

        If parashah is 'pe' or 'samekh', prepend the corresponding marker span.
        """
        parts: List[str] = []
        attach_next = False
        prev_cons: str = ''
        prev_surface: str = ''
        align_counters: Dict[str, int] = {}

        # Two levels of wrapper spans:
        #   thought-group — covers all words in one thought (light highlight)
        #   wid-group     — covers words sharing the same wid (word highlight)
        # Nesting: thought-group > wid-group > word-span
        current_tid: Optional[int] = None
        thought_open: bool = False
        current_wid_key: Optional[str] = None   # _align_wid string, unique per thought+pos
        wid_open: bool = False
        last_span_idx: int = -1

        def _emit_sep(sep: str) -> None:
            if sep == 'space':
                parts.append(' ')
            elif sep == 'maqqef' and last_span_idx >= 0:
                parts[last_span_idx] = parts[last_span_idx].replace(
                    '</span>', self.MAQQEF + '</span>', 1)

        for word in words:
            attach = word.get('attach', False)
            maqqef = word.get('attach_with_maqqef', False)

            # Resolve alignment
            _align_tid: Optional[int] = None
            _align_wid: str = ''
            if align_map and not word.get('is_sof_pasuq'):
                _surf_key = (word.get('surface_full') if tradition == 'dss'
                             else word.get('surface', '')).strip()
                if _surf_key:
                    _lst = align_map.get(_surf_key)
                    if _lst:
                        _idx = align_counters.get(_surf_key, 0)
                        if _idx < len(_lst):
                            _align_tid, _align_wid = _lst[_idx]
                        else:
                            _align_tid, _align_wid = _lst[-1]
                        align_counters[_surf_key] = _idx + 1

            span = self.build_word_span(word, tradition,
                                        align_tid=_align_tid, align_wid=_align_wid)
            if not span:
                continue

            curr_cons    = self.word_consonants(word)
            curr_surface = (word.get('surface') or '').strip()
            is_sof       = word.get('is_sof_pasuq', False)
            is_punct_tok = curr_surface in self.INLINE_PUNCT_CHARS

            sep = 'hug'
            if parts:
                if is_sof or is_punct_tok:
                    sep = 'hug'
                elif attach:
                    sep = 'maqqef' if maqqef else 'join'
                elif attach_next:
                    sep = 'join'
                elif (mt_maqqef_pairs is not None
                      and tradition in ('dss', 'sp')
                      and (prev_cons, curr_cons) in mt_maqqef_pairs):
                    sep = 'maqqef'
                elif curr_surface == ']' or prev_surface == '[':
                    sep = 'join'
                else:
                    sep = 'space'

            # The wid key uniquely identifies a word group within a verse;
            # _align_wid already encodes tid ("1:3"), so it's inherently scoped.
            this_wid_key = _align_wid if _align_wid else None

            # Punctuation with no alignment inherits the current thought so it
            # doesn't visually break the highlight between the words around it.
            if is_punct_tok and _align_tid is None and current_tid is not None:
                _align_tid = current_tid

            tid_changed = (_align_tid != current_tid)
            wid_changed = (this_wid_key != current_wid_key)

            if tid_changed or wid_changed:
                # Close inner (wid) wrapper first
                if wid_open:
                    parts.append('</span>')
                    wid_open = False

                if tid_changed:
                    # Close outer (thought) wrapper
                    if thought_open:
                        parts.append('</span>')
                        thought_open = False
                    # Separator between thought groups (outside both wrappers)
                    _emit_sep(sep)
                    # Open thought wrapper
                    if _align_tid is not None:
                        parts.append(f'<span class="thought-group" data-tid="{_align_tid}">')
                        thought_open = True
                    current_tid = _align_tid
                else:
                    # Same thought, different wid — separator inside thought wrapper
                    _emit_sep(sep)

                # Open wid wrapper (inside thought wrapper)
                if this_wid_key is not None:
                    parts.append(
                        f'<span class="wid-group"'
                        f' data-tid="{_align_tid}"'
                        f' data-wid="{html.escape(_align_wid)}">'
                    )
                    wid_open = True
                current_wid_key = this_wid_key
            else:
                # Same thought and wid — separator inside wid wrapper (or no wrapper)
                _emit_sep(sep)

            parts.append(span)
            last_span_idx = len(parts) - 1

            if word.get('has_paseq'):
                parts.append(self.PASEQ)
            if word.get('has_reversed_nun'):
                parts.append(self.REVERSED_NUN)

            prev_cons    = curr_cons if not is_sof else prev_cons
            prev_surface = curr_surface if not is_sof else prev_surface

            if tradition in ('dss', 'sp'):
                attach_next = self.is_leading_prefix(word)
            else:
                attach_next = False

        if wid_open:
            parts.append('</span>')
        if thought_open:
            parts.append('</span>')

        if parashah == 'pe':
            parts.append(' <span class="parashah pe">פ</span>')
        elif parashah == 'samekh':
            parts.append(' <span class="parashah samekh">ס</span>')

        return ''.join(parts)

    def build_combined_verse_row(self, verse_num: int, verse_data_by_tradition: Dict[str, Any],
                                 vers_labels: Optional[Dict[str, str]] = None,
                                 aleppo_url: Optional[str] = None,
                                 book: str = '', chapter: int = 0) -> str:
        """Build a verse row combining data from all available traditions."""
        traditions = ['mt', 'lxx', 'vul', 'sp', 'kjv', 'dss']
        if vers_labels is None:
            vers_labels = {}

        mt_verse = verse_data_by_tradition.get('mt')
        mt_maqqef_pairs: Set[Tuple[str, str]] = set()
        if mt_verse:
            mt_maqqef_pairs = self.extract_mt_maqqef_pairs(mt_verse.get('words', []))

        verse_html = f'<div class="verse-row" id="v{verse_num}" data-verse="{verse_num}">\n'

        for tradition in traditions:
            tradition_class = self.tradition_mapping[tradition]
            verse_html += f'    <div class="verse-cell {tradition_class}">\n'
            if tradition == 'mt' and aleppo_url:
                verse_html += f'        <div class="verse-number">{verse_num}<a class="ms-link" href="{aleppo_url}" target="_blank" rel="noopener">📜</a></div>\n'
            else:
                verse_html += f'        <div class="verse-number">{verse_num}</div>\n'
            if tradition in vers_labels:
                label = html.escape(vers_labels[tradition])
                verse_html += f'        <div class="vers-label">{label}</div>\n'

            verse_data = verse_data_by_tradition.get(tradition)

            if verse_data:
                if tradition == 'dss':
                    # Handle DSS scrolls — render all as switchable panes
                    scrolls = verse_data.get('scrolls', [])
                    if scrolls:
                        # Build tab labels for every scroll
                        tab_labels = []
                        for sd in scrolls:
                            sname = sd.get('scroll', 'DSS')
                            seen_frags: set = set()
                            frags = []
                            for w in sd.get('words', []):
                                f = w.get('fragment', '')
                                if f and f not in seen_frags:
                                    seen_frags.add(f)
                                    frags.append(f)
                            frag_label = ' · ' + ', '.join(frags) if frags else ''
                            tab_labels.append(f'{sname}{frag_label}')

                        # Tab bar (single scroll = no tabs, just the label)
                        if len(scrolls) == 1:
                            verse_html += f'        <div class="qumran-source">{tab_labels[0]}</div>\n'
                        else:
                            tabs_html = ''.join(
                                f'<button class="dss-tab{" active" if i == 0 else ""}" data-scroll-idx="{i}"'
                                f' data-scroll-name="{html.escape(scrolls[i].get("scroll", ""))}">'
                                f'{html.escape(tab_labels[i])}</button>'
                                for i in range(len(scrolls))
                            )
                            verse_html += f'        <div class="dss-scroll-tabs">{tabs_html}</div>\n'

                        # One pane per scroll
                        _amap = self.alignment.get((book, chapter, verse_num, tradition))
                        for i, scroll_data in enumerate(scrolls):
                            words = scroll_data.get('words', [])
                            active_cls = ' active' if i == 0 else ''
                            lacuna_attr = ' data-lacuna-open="1"' if scroll_data.get('lacuna_open') else ''
                            verse_html += f'        <div class="dss-scroll-pane{active_cls}" data-scroll-idx="{i}"{lacuna_attr}>\n'
                            if words:
                                verse_html += '        <div class="verse-text">\n'
                                verse_html += '            ' + self.build_word_sequence(
                                    words, tradition, mt_maqqef_pairs,
                                    align_map=_amap) + '\n'
                                verse_html += '        </div>\n'
                            else:
                                verse_html += '        <div class="verse-text gap">[lacuna]</div>\n'
                            verse_html += '        </div>\n'
                    else:
                        verse_html += '        <div class="verse-text gap">[lacuna]</div>\n'
                elif tradition == 'sp':
                    words = verse_data.get('words', [])
                    if words:
                        verse_html += '        <div class="verse-text">\n'
                        _amap = self.alignment.get((book, chapter, verse_num, tradition))
                        verse_html += '            ' + self.build_word_sequence(
                            words, tradition, mt_maqqef_pairs,
                            align_map=_amap) + '\n'
                        verse_html += '        </div>\n'
                    else:
                        verse_html += '        <div class="verse-text gap">[no text]</div>\n'
                else:
                    # Other traditions (MT, LXX, VUL, KJV)
                    words = verse_data.get('words', [])
                    if words:
                        verse_html += '        <div class="verse-text">\n'
                        parashah = verse_data.get('parashah') if tradition == 'mt' else None
                        _amap = self.alignment.get((book, chapter, verse_num, tradition))
                        verse_html += '            ' + self.build_word_sequence(
                            words, tradition, parashah=parashah,
                            align_map=_amap) + '\n'
                        verse_html += '        </div>\n'
                    else:
                        verse_html += '        <div class="verse-text gap">[no text]</div>\n'
            else:
                verse_html += '        <div class="verse-text gap">[not available]</div>\n'

            verse_html += '    </div>\n'

        verse_html += '</div>\n'
        return verse_html
    
    def build_words_section(self, book: str, chapter: int) -> str:
        """Build the complete WORDS section for a chapter."""
        words_html = ""

        mt_book_name = self.get_tradition_book_name(book, 'mt')
        if 'mt' not in self.thb_data or mt_book_name not in self.thb_data['mt']:
            return '<div class="verse-row"><div class="verse-cell"><div class="verse-text">Chapter not available</div></div></div>'

        book_data = self.thb_data['mt'][mt_book_name]
        chapter_data = None
        for chap in book_data:
            if chap.get('chapter') == chapter:
                chapter_data = chap
                break

        if not chapter_data:
            return '<div class="verse-row"><div class="verse-cell"><div class="verse-text">Chapter not found</div></div></div>'

        # Pre-index each tradition's entire book by (ch, v) so the versification mapper
        # can resolve cross-chapter references (e.g. VUL Exo 8:1 appearing on MT Exo 7 page).
        trad_book_idx: Dict[str, Dict[Tuple[int, int], Any]] = {}
        for tradition in ('lxx', 'vul', 'sp', 'kjv', 'dss'):
            trad_book_name = self.get_tradition_book_name(book, tradition)
            if trad_book_name == 'NOT_AVAILABLE' or tradition not in self.thb_data:
                continue
            trad_book = self.thb_data[tradition].get(trad_book_name, [])
            idx: Dict[Tuple[int, int], Any] = {}
            for chap in trad_book:
                ch = chap.get('chapter')
                for v in chap.get('verses', []):
                    idx[(ch, v['verse'])] = v
            trad_book_idx[tradition] = idx

        for verse_data in chapter_data.get('verses', []):
            verse_num = verse_data.get('verse')
            combined_verse_data: Dict[str, Any] = {'mt': verse_data}
            vers_labels: Dict[str, str] = {}

            for tradition in ('lxx', 'vul', 'sp', 'kjv', 'dss'):
                idx = trad_book_idx.get(tradition)
                if idx is None:
                    continue

                if tradition in ('lxx', 'vul', 'kjv') and self.mapper:
                    result = self.mapper.resolve(tradition, book, chapter, verse_num)
                    if result is not None:
                        trad_refs, label = result
                        all_words: List[Any] = []
                        for (trad_ch, trad_v) in trad_refs:
                            v = idx.get((trad_ch, trad_v))
                            if v:
                                all_words.extend(v.get('words', []))
                        if all_words:
                            combined_verse_data[tradition] = {'verse': verse_num, 'words': all_words}
                            vers_labels[tradition] = label
                        continue  # skip default lookup below

                # Default: same chapter and verse as MT
                v = idx.get((chapter, verse_num))
                if v:
                    combined_verse_data[tradition] = v

            aleppo_url = self._aleppo_url(book, chapter, verse_num)
            words_html += self.build_combined_verse_row(
                verse_num, combined_verse_data, vers_labels, aleppo_url,
                book=book, chapter=chapter)

        return words_html
    
    # Canonical book name → word_frequency directory name.
    # The frequency files use Roman numerals with spaces; the builder
    # uses Arabic numerals without spaces internally.
    FREQ_DIR_NAME: Dict[str, str] = {
        '1Samuel':     'I Samuel',
        '2Samuel':     'II Samuel',
        '1Kings':      'I Kings',
        '2Kings':      'II Kings',
        '1Chronicles': 'I Chronicles',
        '2Chronicles': 'II Chronicles',
        'Song':        'Song of Songs',
    }

    def build_chapter_frequency(self, book: str, chapter: int) -> Dict[str, Any]:
        """
        Merge verse-level word-frequency data for a chapter.
        Each verse maps Strong's code ("H1254") → { book: count, ... } for the
        entire Hebrew Bible.  All verse entries carry the same bible-wide totals
        for a given code, so first-occurrence wins.
        """
        freq: Dict[str, Any] = {}
        freq_book = self.FREQ_DIR_NAME.get(book, book)
        ch_data = self.concordance_data.get(freq_book, {}).get(str(chapter), {})
        for verse_data in ch_data.values():
            for key, val in verse_data.items():
                if key not in freq:
                    freq[key] = val
        return freq

    def build_word_database(self, book: str, chapter: int) -> str:
        """
        Bake per-chapter word-frequency data into the page as a JS object.
        Keys are Strong's codes ("H1254"); values are {Book: count} dicts.
        Zero network requests at runtime — pure static.
        """
        freq = self.build_chapter_frequency(book, chapter)
        return json.dumps(freq, ensure_ascii=False, separators=(',', ':'))

    def build_page_lexicon(self) -> str:
        """
        Serialize the per-page lexicon collected during build_words_section().
        Keys: 'H{code}' for MT, raw lemma for LXX, normalized lemma for VUL.
        Values: {bdb, ai} dicts.  Empty strings are omitted to save bytes.
        """
        compact = {
            k: {ik: iv for ik, iv in v.items() if iv}
            for k, v in self._page_lex.items()
        }
        return json.dumps(compact, ensure_ascii=False, separators=(',', ':'))

    def build_page_freq(self, book: str) -> str:
        """Serialize per-page lemma frequency data as a compact JS object.

        Keys match data-conc-key values on word spans.
        Values: {h: HB-total, b: book-total} — one entry per unique lemma.
        On key collision across traditions (e.g. H430 in both MT and KJV),
        first-seen wins; counts are close enough that tier assignment is unaffected.
        Hapax is inferred at runtime from h === 1; data-hapax attr is not emitted.
        """
        result: dict = {}
        for tradition in ('mt', 'lxx', 'vul', 'sp', 'kjv', 'dss'):
            index = self.occurrence_index.get(tradition, {})
            for key in self._page_conc_keys.get(tradition, set()):
                if key in result:
                    continue
                occurrences = index.get(key, [])
                hb = len(occurrences)
                b  = sum(1 for (bk, _, _) in occurrences if bk == book)
                result[key] = {'h': hb, 'b': b}
        return json.dumps(result, ensure_ascii=False, separators=(',', ':'))

    # enrich_mt_word and enrich_lxx_word removed — definitions now read
    # directly from self.mt_lexicon / self.lxx_lexicon in build_word_span.

    def _prev_next_urls(self, book: str, chapter: int) -> tuple:
        """Return (prev_url, next_url) for a chapter page, wrapping at Bible boundaries."""
        book_list = list(self.chapter_counts.keys())
        book_idx = book_list.index(book)
        b_lower = book.lower()

        # Prev
        if chapter > 1:
            prev_url = f'/{b_lower}/{chapter - 1}/'
        elif book_idx > 0:
            prev_book = book_list[book_idx - 1]
            prev_ch = self.chapter_counts[prev_book]
            prev_url = f'/{prev_book.lower()}/{prev_ch}/'
        else:
            prev_url = f'/malachi/3/'  # wrap: before Genesis → end of Malachi

        # Next
        max_ch = self.chapter_counts[book]
        if chapter < max_ch:
            next_url = f'/{b_lower}/{chapter + 1}/'
        elif book_idx < len(book_list) - 1:
            next_book = book_list[book_idx + 1]
            next_url = f'/{next_book.lower()}/1/'
        else:
            next_url = '/genesis/1/'  # wrap: after Malachi 3 → Genesis 1

        return prev_url, next_url

    def generate_sitemap(self):
        """Write sitemap.xml listing all chapter pages and static pages."""
        domain = 'https://hebrewbible.dev'
        static_pages = ['about', 'license', 'privacy', 'terms']
        lines = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
            # Site root (Genesis 1 copy) — highest priority
            f'  <url><loc>{domain}/</loc><priority>1.0</priority><changefreq>monthly</changefreq></url>',
        ]
        for slug in static_pages:
            lines.append(
                f'  <url><loc>{domain}/{slug}/</loc>'
                f'<priority>0.5</priority><changefreq>monthly</changefreq></url>'
            )
        for book, ch_count in self.chapter_counts.items():
            b_lower = book.lower()
            for ch in range(1, ch_count + 1):
                lines.append(
                    f'  <url><loc>{domain}/{b_lower}/{ch}/</loc>'
                    f'<priority>0.8</priority><changefreq>monthly</changefreq></url>'
                )
        lines.append('</urlset>')
        sitemap_path = Path(self.output_dir) / 'sitemap.xml'
        with open(sitemap_path, 'w', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')
        chapter_count = len(lines) - 3 - len(static_pages)
        print(f'  Sitemap: {sitemap_path} ({chapter_count} chapters + {len(static_pages)} static pages)')

    def build_chapter_page(self, book: str, chapter: int) -> str:
        """Build a complete chapter page."""
        # Reset per-page caches so each chapter starts fresh
        self._page_lex: dict = {}
        self._page_conc_keys = {}

        # Replace all template tags
        html = self.template
        
        # Basic info
        book_display = self.get_book_display_name(book)
        passage = f"{book_display} {chapter}"
        book_lowercase = book.lower()
        
        # Determine which columns to show
        torah_books = ['Genesis', 'Exodus', 'Leviticus', 'Numbers', 'Deuteronomy']
        sp_available = book in torah_books
        
        # DSS availability - add more books that lack DSS coverage as discovered
        dss_missing_books = ['Esther', '1Chronicles', '2Chronicles']
        dss_available = book not in dss_missing_books
        
        # Build CSS classes for hiding columns
        body_classes = []
        if not sp_available:
            body_classes.append('hide-sp')
        if not dss_available:
            body_classes.append('hide-dss')

        body_classes_str = ' '.join(body_classes)

        # Layout context for JS preference isolation
        if sp_available:
            layout_ctx = 'torah'
        elif not dss_available:
            layout_ctx = 'nodss'
        else:
            layout_ctx = 'standard'

        # Prev / next chapter URLs (baked as real hrefs for Google link-following)
        prev_url, next_url = self._prev_next_urls(book, chapter)

        # All replacements
        replacements = {
            '{{{PASSAGE}}}': passage,
            '{{{BOOK}}}': book_display,
            '{{{BOOK_LOWERCASE}}}': book_lowercase,
            '{{{CHAPTER_NUMBER}}}': str(chapter),
            '{{{DOMAIN}}}': 'hebrewbible.dev',
            '{{{BODY_CLASSES}}}': body_classes_str,
            '{{{LAYOUT_CTX}}}': layout_ctx,
            '{{{PREV_URL}}}': prev_url,
            '{{{NEXT_URL}}}': next_url,
            '{{{WORDS}}}': self.build_words_section(book, chapter),  # must be first — populates _page_lex and _page_conc_keys
            '{{{WORD_DATABASE}}}': self.build_word_database(book, chapter),
            '{{{LEX_DATA}}}': self.build_page_lexicon(),
            '{{{FREQ_DATA}}}': self.build_page_freq(book),
        }
        
        for tag, replacement in replacements.items():
            html = html.replace(tag, replacement)

        html = _minify_styles(html)
        return _minify_scripts(html)
    
    def create_directory_structure(self, book: str, chapter: int):
        """Create the output directory structure."""
        book_dir = Path(self.output_dir) / book.lower() / str(chapter)
        book_dir.mkdir(parents=True, exist_ok=True)
        return book_dir
    
    def build_site(self, concordance: bool = True):
        """Build the complete site for all books."""
        print("Starting full Bible build...")

        self.load_data()

        total_chapters = 0
        books_built = 0

        # Process each book
        for book, chapter_count in self.chapter_counts.items():
            print(f"\nBuilding {book} ({chapter_count} chapters)...")

            # Check if book exists in MT data (our reference)
            mt_book_name = self.get_tradition_book_name(book, 'mt')

            if 'mt' not in self.thb_data or mt_book_name not in self.thb_data['mt']:
                print(f"  Warning: {mt_book_name} not found in MT data, trying alternative names...")

                # Try alternative book names
                alternatives = [book, book.replace(' ', ''), book.replace(' ', '_')]
                if book == 'Song of Songs':
                    alternatives.extend(['Song', 'SongOfSongs'])
                elif book.startswith('1') or book.startswith('2'):
                    alternatives.append(book.replace(' ', ''))
                    alternatives.append(book.replace('Samuel', ' Samuel').replace('Kings', ' Kings').replace('Chronicles', ' Chronicles'))

                found = False
                for alt_name in alternatives:
                    if alt_name in self.thb_data['mt']:
                        print(f"  Found {book} as '{alt_name}' in data")
                        mt_book_name = alt_name
                        found = True
                        break

                if not found:
                    print(f"  Skipping {book} - not found in any format")
                    continue

            # Build each chapter
            for chapter in range(1, chapter_count + 1):
                print(f"  Building {book} {chapter}...")

                output_dir = self.create_directory_structure(book, chapter)
                html = self.build_chapter_page(book, chapter)

                output_file = output_dir / 'index.html'
                with open(output_file, 'w', encoding='utf-8') as f:
                    f.write(html)

                total_chapters += 1

            books_built += 1
            print(f"  Completed {book}")

        print(f"\nFull Bible build complete!")
        print(f"Generated {books_built} books, {total_chapters} total chapters.")
        self.generate_sitemap()
        if concordance:
            self.build_concordance_stubs()

    def build_mini(self, book: str = 'Genesis', chapters: int = 3,
                   concordance: bool = False):
        """Build a small slice for fast preview (default: Genesis 1-3)."""
        # Normalize book name to match chapter_counts keys (no spaces)
        book_key = book.replace(' ', '')
        # Find the canonical key case-insensitively if needed
        if book_key not in self.chapter_counts:
            match = next((k for k in self.chapter_counts if k.lower() == book_key.lower()), None)
            if match:
                book_key = match
            else:
                print(f"Error: '{book}' not found. Valid books: {', '.join(self.chapter_counts)}")
                return
        book = book_key
        print(f"Mini build: {book} chapters 1-{chapters}...")
        self.load_data()
        for chapter in range(1, chapters + 1):
            print(f"  Building {book} {chapter}...")
            output_dir = self.create_directory_structure(book, chapter)
            html_out = self.build_chapter_page(book, chapter)
            with open(output_dir / 'index.html', 'w', encoding='utf-8') as f:
                f.write(html_out)
        print(f"Mini build complete. Preview at thb/public_html/{book.lower()}/1/")

        if concordance:
            # Build concordance stubs only for lemmas that appear in the
            # chapters we just built — a small, testable subset.
            mini_keys: Dict[str, Set[str]] = {}
            for tradition, index in self.occurrence_index.items():
                for key, occurrences in index.items():
                    for occ_book, ch, _ in occurrences:
                        if occ_book == book and ch <= chapters:
                            mini_keys.setdefault(tradition, set()).add(key)
                            break
            total = sum(len(v) for v in mini_keys.values())
            print(f"\nBuilding mini concordance ({total} lemmas from {book} 1-{chapters})...")
            out_base = Path(self.output_dir) / 'concordance'
            written = 0
            hapax_skipped = 0
            for tradition, keys in mini_keys.items():
                hapax = self.hapax.get(tradition, set())
                for key in keys:
                    if key in hapax:
                        hapax_skipped += 1
                        continue
                    occurrences = self.occurrence_index[tradition][key]
                    stub_dir = out_base / tradition / _safe_dirname(key)
                    stub_dir.mkdir(parents=True, exist_ok=True)
                    page = self.build_concordance_stub_page(tradition, key, occurrences)
                    (stub_dir / 'index.html').write_text(page, encoding='utf-8')
                    written += 1
            print(f"  {written} stubs written, {hapax_skipped} hapax skipped.")

    def build_search_pages(self, temp_dir: str):
        """Build one stripped HTML page per chapter for Pagefind indexing.

        Each verse is a heading+paragraph pair. Pagefind auto-detects h3
        elements as anchors and returns sub_results with #v{n} URLs.
        Pages are never served — they exist only for the index.
        """
        temp_path = Path(temp_dir)
        if temp_path.exists():
            shutil.rmtree(temp_path)

        print("Building Pagefind index pages (stripped)...")
        count = 0

        for book, chapter_count in self.chapter_counts.items():
            mt_book_name = self.get_tradition_book_name(book, 'mt')
            if 'mt' not in self.thb_data or mt_book_name not in self.thb_data['mt']:
                continue
            mt_book_data = self.thb_data['mt'][mt_book_name]

            for chapter in range(1, chapter_count + 1):
                chapter_data = next(
                    (c for c in mt_book_data if c.get('chapter') == chapter), None
                )
                if not chapter_data:
                    continue

                book_display = self.get_book_display_name(book)
                passage      = f"{book_display} {chapter}"
                sections     = []

                for verse_data in chapter_data.get('verses', []):
                    verse_num = verse_data.get('verse')
                    parts     = []

                    for tradition in ('mt', 'lxx', 'vul', 'kjv', 'dss'):
                        trad_book_name = self.get_tradition_book_name(book, tradition)
                        if trad_book_name == 'NOT_AVAILABLE':
                            continue
                        trad_data = self.thb_data.get(tradition, {})
                        trad_book = trad_data.get(trad_book_name)
                        if not trad_book:
                            continue
                        refs = [(chapter, verse_num)]
                        if tradition in ('lxx', 'vul', 'kjv') and self.mapper:
                            resolved = self.mapper.resolve(tradition, book, chapter, verse_num)
                            if resolved is not None:
                                refs = resolved[0]
                        verse_words = []
                        for trad_chapter_num, trad_verse_num in refs:
                            trad_chapter = next(
                                (c for c in trad_book if c.get('chapter') == trad_chapter_num), None
                            )
                            verse = next(
                                (v for v in (trad_chapter or {}).get('verses', [])
                                 if v.get('verse') == trad_verse_num), None
                            )
                            if verse:
                                verse_words.extend(verse.get('words', []))
                        if not verse_words:
                            continue
                        verse = {'words': verse_words}

                        if tradition == 'mt':
                            # Output joined orthographic words (e.g. השמים) so
                            # prefixed forms are searchable, plus each attach
                            # token separately (e.g. שמים) so bare roots also
                            # match. Both forms end up in the same paragraph.
                            joined = []
                            roots  = []
                            buf = ''
                            for w in verse.get('words', []):
                                if w.get('is_sof_pasuq'):
                                    continue
                                cons = (w.get('consonantal') or '').strip()
                                if not cons:
                                    continue
                                if w.get('attach'):
                                    buf += cons
                                    roots.append(cons)
                                else:
                                    if buf:
                                        joined.append(buf)
                                    buf = cons
                            if buf:
                                joined.append(buf)
                            text = ' '.join(joined)
                            if roots:
                                text += ' ' + ' '.join(roots)
                        else:
                            words = [
                                normalize_for_search(w.get('surface', ''), tradition)
                                for w in verse.get('words', [])
                                if w.get('surface') and not w.get('is_sof_pasuq')
                            ]
                            text = ' '.join(w for w in words if w)
                        if text:
                            parts.append(text)

                    if parts:
                        # h3 with id="v{n}" — Pagefind auto-detects headings as
                        # anchors and returns sub_results with URL /chapter/#v{n}
                        sections.append(
                            f'<h3 id="v{verse_num}">{verse_num}</h3>'
                            f'<p>{" ".join(parts)}</p>'
                        )

                if not sections:
                    continue

                page = (
                    f'<!DOCTYPE html><html lang="en"><head>'
                    f'<meta charset="UTF-8"><title>{passage} — THB</title></head>'
                    f'<body>'
                    f'<span data-pagefind-meta="passage:{passage}" hidden></span>'
                    + '\n'.join(sections) +
                    f'</body></html>'
                )

                out_dir = temp_path / book.lower() / str(chapter)
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / 'index.html').write_text(page, encoding='utf-8')
                count += 1

        print(f"  {count} chapter pages written.")

def main():
    parser = argparse.ArgumentParser(description='THB Site Builder')
    parser.add_argument('--mini', action='store_true',
                        help='Fast preview build: Genesis 1-3 only, skips Pagefind')
    parser.add_argument('--book', default='Genesis',
                        help='Book to use for --mini (default: Genesis)')
    parser.add_argument('--chapters', type=int, default=3,
                        help='Number of chapters for --mini (default: 3)')
    parser.add_argument('--concordance', action='store_true',
                        help='With --mini: also build concordance stubs for lemmas in those chapters')
    parser.add_argument('--stubs-only', action='store_true',
                        help='Load data and rebuild concordance stub pages only — skip full site build')
    parser.add_argument('--skip-concordance', action='store_true',
                        help='Build the main site and search index without rebuilding the separate concordance sites')
    args = parser.parse_args()

    _here = Path(__file__).parent
    backend_dir                = str(_here / 'backend')
    output_dir                 = str(_here / 'public_html')
    template_path              = str(_here / 'thb_template.html')
    concordance_template_path  = str(_here / 'thb_concordance_template.html')

    for file_path in [backend_dir, template_path, concordance_template_path]:
        if not os.path.exists(file_path):
            print(f"Error: Required path not found: {file_path}")
            return

    builder = THBSiteBuilder(backend_dir, template_path, concordance_template_path, output_dir)

    if args.mini:
        builder.build_mini(book=args.book, chapters=args.chapters,
                           concordance=args.concordance)
    elif args.stubs_only:
        builder.load_data()
        builder.build_concordance_stubs()
    else:
        builder.build_site(concordance=not args.skip_concordance)

        # Copy Genesis 1 as the site root index, fixing canonical to point to /
        gen1 = Path(output_dir) / 'genesis' / '1' / 'index.html'
        root_index = Path(output_dir) / 'index.html'
        if gen1.exists():
            content = gen1.read_text(encoding='utf-8')
            content = content.replace(
                '<link rel="canonical" href="https://hebrewbible.dev/genesis/1/">',
                '<link rel="canonical" href="https://hebrewbible.dev/">'
            )
            root_index.write_text(content, encoding='utf-8')
            print("Copied genesis/1/index.html -> index.html (canonical patched to /)")

        temp_dir = str(_here / '.search_build')
        builder.build_search_pages(temp_dir)

        print("\nRunning Pagefind on stripped index pages...")
        pagefind = shutil.which('pagefind') or shutil.which('pagefind_extended')
        if pagefind:
            result = subprocess.run([pagefind, '--site', temp_dir], check=False)
        else:
            result = subprocess.run(
                f'npx --yes pagefind --site "{temp_dir}"',
                capture_output=False, shell=True
            )
        if result.returncode != 0:
            raise SystemExit(f"Pagefind exited with code {result.returncode}; the build is incomplete.")
        else:
            pagefind_src = Path(temp_dir) / 'pagefind'
            pagefind_dst = Path(output_dir) / 'pagefind'
            if pagefind_dst.exists():
                shutil.rmtree(str(pagefind_dst))
            shutil.copytree(str(pagefind_src), str(pagefind_dst))
            shutil.rmtree(temp_dir)
            print("Pagefind index built and installed.")

if __name__ == '__main__':
    main()
