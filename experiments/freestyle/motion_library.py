"""Editable local training examples and direct-motion library.

SQLite is the working dataset. Training exports are snapshots; importing a newer
batch adds examples without overwriting human edits or restoring discarded targets.
No model or robot is called.
"""
import argparse
import copy
from datetime import datetime, timezone
from contextlib import closing
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import time
import zipfile

from jsonschema import Draft202012Validator

from .compact_wire import FORMAT, SUPPORTED_FORMATS, ProgramEncoding
from .runtime import compact

PAGE_SIZE = 25
SORTS = {
    'name_asc': 'title COLLATE NOCASE ASC,id',
    'name_desc': 'title COLLATE NOCASE DESC,id',
    'added_asc': 'created_ns IS NULL,created_ns ASC,id',
    'added_desc': 'created_ns IS NULL,created_ns DESC,id',
    'edited_asc': 'revision=1,updated_ns ASC,id',
    'edited_desc': 'revision=1,updated_ns DESC,id',
}
CATEGORIES = {
    'all': '',
    'ordinary': " AND family NOT LIKE '%recovery%'",
    'recovery': " AND family LIKE '%recovery%'",
}

# Canonical single-posture names & direct phrasings that resolve immediately to
# verified, owner-editable NeuralPose programs in MotionLibrary instead of
# paying multi-second CPU LLM latency. Novel/compound requests always go to the
# Freestyle generator.
NAMED_POSTURE_ALIASES = {
    'bow': ('bow', 'take a bow', 'please bow', 'polite bow', 'give a polite bow', 'give me a polite bow'),
    'stretch': ('stretch', 'do a stretch', 'perform a whole-body stretch', 'whole-body stretch', 'whole body stretch', 'big stretch'),
    'sit': ('sit', 'sit down', 'please sit'),
    'stand': ('stand', 'stand up', 'stand normally', 'please stand'),
    'crouch': ('crouch', 'crouch down'),
    'rest': ('rest', 'take a rest'),
    'lay_down': ('lay down', 'lie down', 'lay_down'),
    'wave': ('wave', 'wave hello', 'please wave'),
    'nod': ('nod', 'nod yes', 'nod your head'),
    'celebrate': ('celebrate', 'do a celebration'),
    'shrug': ('shrug', 'give a shrug', 'do a shrug'),
    'shake': ('shake', 'shake hand', 'shake hands', 'shake my hand', 'please shake'),
    'dance': ('dance', 'do a dance'),
    'pushup': ('pushup', 'push up', 'push-up', 'do a pushup', 'do a push-up'),
    'dead': ('dead', 'play dead'),
    'cute': ('cute', 'act cute', 'do something cute'),
    'point': ('point', 'point right', 'point off to the right'),
    'upright': ('upright', 'rise upright', 'rise onto your hind legs', 'show me your upright pose'),
}

# Stance-adaptive `freestyle-dsl-v1` programs for all 18 canonical postures.
# Compiled live against the robot's current observation in < 2 ms so every posture
# executes smooth C1 4-bar splines adapted to `stand`, `sit`, `crouch`, or `prone`.
CANONICAL_POSTURE_DSL: dict[str, dict[str, str]] = {
    'stand': {
        'default': 'face stand\nstance stand spd=72',
    },
    'sit': {
        'default': 'face sit\nstance sit spd=70',
    },
    'crouch': {
        'default': 'face crouch\nstance crouch spd=68',
    },
    'rest': {
        'default': 'face rest\nstance rest spd=62',
    },
    'lay_down': {
        'default': 'face lay_down\nstance lay_down spd=62',
    },
    'dead': {
        'default': 'face dead\nlean roll=10 pitch=-6 dz=-10 spd=65 via\nstance lay_down spd=58\nhold 0.6',
        'prone': 'face dead\nlean roll=8 pitch=-4 spd=52\nhold 0.6',
    },
    'bow': {
        'default': 'face bow\nbow amp=20 spd=72',
        'sit': 'face bow\nbow amp=18 spd=70',
    },
    'stretch': {
        'default': 'face stretch\nstretch amp=20 spd=64\narch amp=16 spd=62\nlean pitch=0 dz=0 spd=66',
        'sit': 'face stretch\nstretch amp=18 spd=64\nlean pitch=0 dz=0 spd=65',
    },
    'wave': {
        'default': 'face wave\nwave fr amp=20 n=3 hz=1.8 spd=76\nface happy\nlean yaw=0 pitch=0 spd=68',
        'sit': 'face wave\nwave fr amp=20 n=3 hz=1.8 spd=76\nface sit\nlean yaw=0 pitch=0 spd=68',
    },
    'nod': {
        'default': 'face nod\ngroove nod amp=9 n=2 hz=1.7 spd=74\nlean pitch=0 dz=0 spd=66',
        'prone': 'face nod\ngroove nod amp=7 n=2 hz=1.4 spd=62',
    },
    'shrug': {
        'default': 'face shrug\nshrug front amp=14 n=1 spd=74',
    },
    'celebrate': {
        'default': 'face celebrate\ngroove bounce amp=12 n=2 hz=2.0 spd=84\ngroove wag amp=14 n=3 hz=2.3 spd=84\nface happy\nlean dz=0 pitch=0 yaw=0 spd=70',
        'sit': 'face celebrate\nwave front amp=18 n=2 hz=2.0 spd=82\ngroove sway amp=10 n=2 hz=1.6 spd=78\nface happy\nlean yaw=0 pitch=0 spd=70',
        'crouch': 'face celebrate\nlean dz=10 pitch=8 spd=80 via\nlean dz=-3 pitch=0 spd=74\ngroove wiggle amp=9 n=3 hz=2.0 spd=80\nface happy\nlean dz=-2 yaw=0 roll=0 spd=68',
        'prone': 'stance stand spd=74\nface celebrate\ngroove bounce amp=12 n=2 hz=2.0 spd=84\ngroove wag amp=14 n=3 hz=2.3 spd=84\nface happy\nlean dz=0 pitch=0 yaw=0 spd=70',
    },
    'shake': {
        'default': 'face shake\npaw fr x=36 y=-4 z=38 ox=0 oy=0 oz=8 n=3 hz=1.8 phase=sync spd=74\nface happy\nlean pitch=0 yaw=0 spd=68',
        'sit': 'face shake\npaw fr x=34 y=-4 z=42 ox=0 oy=0 oz=8 n=3 hz=1.8 phase=sync spd=74\nface happy\nlean pitch=0 yaw=0 spd=66',
        'crouch': 'face shake\npaw fr x=34 y=-4 z=28 ox=0 oy=0 oz=6 n=3 hz=1.8 phase=sync spd=72\nface happy\nlean dz=-2 pitch=0 spd=66',
        'prone': 'stance stand spd=74\nface shake\npaw fr x=36 y=-4 z=38 ox=0 oy=0 oz=8 n=3 hz=1.8 phase=sync spd=74\nface happy\nlean pitch=0 yaw=0 spd=68',
    },
    'dance': {
        'default': 'face dance\ntap front x=22 z=18 n=2 hz=2.3 spd=84\ngroove wiggle amp=11 n=3 hz=2.1 spd=82\nface happy\nlean dz=0 yaw=0 spd=70',
        'sit': 'face dance\ngroove sway amp=10 n=2 hz=1.4 spd=76\ntap front z=18 n=2 hz=2.2 spd=80\nface happy\nlean yaw=0 pitch=0 spd=68',
        'crouch': 'face dance\ngroove wiggle amp=9 n=3 hz=1.9 spd=78\ngroove sway amp=9 n=2 hz=1.4 spd=74\nface happy\nlean dz=-2 yaw=0 roll=0 spd=68',
        'prone': 'stance stand spd=74\nface dance\ntap front x=22 z=18 n=2 hz=2.3 spd=84\ngroove wiggle amp=11 n=3 hz=2.1 spd=82\nface happy\nlean dz=0 yaw=0 spd=70',
    },
    'pushup': {
        'default': 'face pushup\nlean dz=-26 pitch=-8 wid=8 spd=76 via\nlean dz=10 pitch=6 wid=8 spd=80 via\nlean dz=-26 pitch=-8 wid=8 spd=76 via\nlean dz=10 pitch=6 wid=8 spd=80 via\nlean dz=0 pitch=0 wid=0 spd=72',
        'sit': 'face pushup\nlean dz=-12 pitch=-14 spd=74 via\nlean dz=10 pitch=8 spd=78 via\nlean dz=-12 pitch=-14 spd=74 via\nlean dz=10 pitch=8 spd=78 via\nlean dz=0 pitch=0 spd=70',
        'crouch': 'face pushup\nlean dz=-6 pitch=-8 wid=8 spd=74 via\nlean dz=12 pitch=8 wid=8 spd=78 via\nlean dz=-6 pitch=-8 wid=8 spd=74 via\nlean dz=12 pitch=8 wid=8 spd=78 via\nlean dz=-2 pitch=0 wid=6 spd=70',
        'prone': 'stance stand spd=74\nface pushup\nlean dz=-26 pitch=-8 wid=8 spd=76 via\nlean dz=10 pitch=6 wid=8 spd=80 via\nlean dz=-26 pitch=-8 wid=8 spd=76 via\nlean dz=10 pitch=6 wid=8 spd=80 via\nlean dz=0 pitch=0 wid=0 spd=72',
    },
    'cute': {
        'default': 'face cute\nlean roll=-9 pitch=6 yaw=10 dz=4 spd=66 via\nlean roll=9 pitch=6 yaw=-10 dz=4 spd=66\ngroove wag amp=11 n=3 hz=2.2 spd=76\nface love\nlean roll=0 pitch=0 yaw=0 dz=0 spd=66',
        'sit': 'face cute\nlean roll=-8 pitch=6 yaw=8 dz=3 spd=66 via\nlean roll=8 pitch=6 yaw=-8 dz=3 spd=66\nknead amp=14 n=2 hz=1.5 spd=68\nface love\nlean roll=0 pitch=0 yaw=0 dz=0 spd=65',
        'crouch': 'face cute\nlean roll=-8 pitch=5 yaw=8 dz=-2 spd=64 via\nlean roll=8 pitch=5 yaw=-8 dz=-2 spd=64\ngroove wiggle amp=7 n=2 hz=1.9 spd=70\nface love\nlean roll=0 pitch=0 yaw=0 dz=-2 spd=64',
        'prone': 'stance sit spd=70\nface cute\nlean roll=-8 pitch=6 yaw=8 dz=3 spd=66 via\nlean roll=8 pitch=6 yaw=-8 dz=3 spd=66\nknead amp=14 n=2 hz=1.5 spd=68\nface love\nlean roll=0 pitch=0 yaw=0 dz=0 spd=65',
    },
    'point': {
        'default': 'face point\npaw fr x=66 y=-8 z=54 pitch=6 yaw=-10 spd=72\nhold 0.55\nlean pitch=0 yaw=0 spd=68',
        'sit': 'face point\npaw fr x=58 y=-8 z=56 pitch=6 yaw=-8 spd=72\nhold 0.55\nlean pitch=0 yaw=0 spd=66',
        'crouch': 'face point\npaw fr x=42 y=-8 z=26 pitch=4 yaw=-8 dz=-3 spd=70\nhold 0.5\nlean pitch=0 yaw=0 dz=-2 spd=66',
        'prone': 'stance stand spd=72\nface point\npaw fr x=66 y=-8 z=54 pitch=6 yaw=-10 spd=72\nhold 0.55\nlean pitch=0 yaw=0 spd=68',
    },
    'upright': {
        'default': 'face upright\nlean dx=-16 dz=13 pitch=16 wid=6 spd=72\nhold 0.65\nlean dx=0 dz=0 pitch=0 wid=0 spd=68',
        'sit': 'face upright\nlean dx=-14 dz=10 pitch=12 wid=6 spd=70\nhold 0.65\nlean dx=0 dz=0 pitch=0 wid=0 spd=66',
        'crouch': 'stance stand spd=74\nface upright\nlean dx=-16 dz=13 pitch=16 wid=6 spd=72\nhold 0.65\nlean dx=0 dz=0 pitch=0 wid=0 spd=68',
        'prone': 'stance stand spd=74\nface upright\nlean dx=-16 dz=13 pitch=16 wid=6 spd=72\nhold 0.65\nlean dx=0 dz=0 pitch=0 wid=0 spd=68',
    },
}


def canonical_posture_dsl(canonical: str, stance: str = 'stand') -> str | None:
    table = CANONICAL_POSTURE_DSL.get(canonical)
    if table is None:
        return None
    return table.get(stance) or table['default']


_CANONICAL_SEARCH_TITLES = {
    'bow': ('bow', 'take a bow.', 'please bow.'),
    'stretch': ('stretch', 'perform a whole-body stretch.'),
    'sit': ('sit', 'sit down.'),
    'stand': ('stand', 'stand up.'),
    'crouch': ('crouch',),
    'rest': ('rest',),
    'lay_down': ('lie down', 'lay down'),
    'wave': ('wave hello!', 'please wave'),
    'nod': ('nod',),
    'celebrate': ('celebrate!', 'do a celebration.'),
    'shrug': ('shrug.', 'shrug'),
    'shake': ('shake hands', 'shake my hand.', 'shake my hand', 'please shake.'),
    'dance': ('dance',),
    'pushup': ('pushup',),
    'dead': ('play dead',),
    'cute': ('act cute.', 'do something cute.'),
    'point': ('point off to the right.',),
    'upright': ('rise onto your hind legs.', 'show me your upright pose.'),
}


_POLITE_PREFIXES = ('please ', 'can you ', 'could you ', 'would you ', 'go ahead and ')
_POLITE_SUFFIXES = (' please', ' for me', ' right now', ' now')


def _normalize_posture_key(text: str) -> str:
    cleaned = text.strip().lower().replace('_', ' ').replace('-', ' ')
    while cleaned and cleaned[-1] in '.!?,;:':
        cleaned = cleaned[:-1].strip()
    return ' '.join(cleaned.split())


_POSTURE_LOOKUP = {
    _normalize_posture_key(alias): canonical
    for canonical, aliases in NAMED_POSTURE_ALIASES.items()
    for alias in aliases
}


def _canonical_posture_from_text(text: str) -> str | None:
    key = _normalize_posture_key(text)
    if key in _POSTURE_LOOKUP:
        return _POSTURE_LOOKUP[key]
    trimmed = key
    for prefix in _POLITE_PREFIXES:
        if trimmed.startswith(prefix):
            trimmed = trimmed[len(prefix):].strip()
            break
    for suffix in _POLITE_SUFFIXES:
        if trimmed.endswith(suffix):
            trimmed = trimmed[:-len(suffix)].strip()
            break
    return _POSTURE_LOOKUP.get(trimmed)


def dates(row):
    def iso(value):
        return datetime.fromtimestamp(value/1e9, timezone.utc).isoformat() if value is not None else None
    return {'added_at': iso(row['created_ns']),
            'edited_at': iso(row['updated_ns']) if row['revision'] > 1 else None}


def current_target(row):
    row = copy.deepcopy(row)
    for key in ('original_program', 'previous_kinematic_evidence', 'superseded_kinematic_evidence'):
        row.pop(key, None)
    return row


def request_text(query):
    try:
        value = json.loads(query)
    except (ValueError, TypeError):
        return query
    return value.get('request', query) if isinstance(value, dict) else value


class MotionLibrary:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS examples (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, request TEXT NOT NULL,
                    family TEXT NOT NULL, revision INTEGER NOT NULL, updated_ns INTEGER NOT NULL,
                    payload TEXT NOT NULL, created_ns INTEGER);
                CREATE INDEX IF NOT EXISTS examples_title ON examples(title COLLATE NOCASE, id);
                CREATE TABLE IF NOT EXISTS discarded_examples (
                    id TEXT PRIMARY KEY, replacement_id TEXT, reason TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS revisions (
                    id TEXT NOT NULL, revision INTEGER NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY(id, revision));
            ''')
            db.execute('BEGIN IMMEDIATE')
            if 'created_ns' not in {row['name'] for row in db.execute('PRAGMA table_info(examples)')}:
                db.execute('ALTER TABLE examples ADD COLUMN created_ns INTEGER')
                # Before the first edit, the existing timestamp is exactly the
                # import time. Otherwise the old version did not retain it.
                db.execute('UPDATE examples SET created_ns=updated_ns WHERE revision=1')
            db.execute('CREATE INDEX IF NOT EXISTS examples_created ON examples(created_ns,id)')
            db.execute('CREATE INDEX IF NOT EXISTS examples_updated ON examples(updated_ns,id)')
        self.path.chmod(0o600)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def tools(self, db):
        row = db.execute("SELECT value FROM metadata WHERE key='tools'").fetchone()
        if row is None:
            raise ValueError('Import the training dataset before using the motion library')
        return json.loads(row[0])

    def validate(self, answers):
        # Same operation/argument vocabulary as training; no motion limits or IK
        # execution here. Invalid command syntax is reported without rewriting it.
        with closing(self.connect()) as db:
            tools = self.tools(db)
        compact(answers)  # Reject non-finite JSON numbers.
        schema = ProgramEncoding(tools).schema(lambda tool: tool['parameters'])
        error = next(Draft202012Validator(schema).iter_errors(answers), None)
        if error:
            location = '.'.join(str(part) for part in error.absolute_path) or 'program'
            raise ValueError(f'Invalid command at {location}: {error.message}')
        return answers

    def execution_program(self, answers):
        """Decode only at the existing robot executor boundary."""
        self.validate(answers)
        with closing(self.connect()) as db:
            return ProgramEncoding(self.tools(db)).decode(answers)

    def encode_program(self, program):
        with closing(self.connect()) as db:
            encoding = ProgramEncoding(self.tools(db))
        schema = {'type':'array','items':{'oneOf':[
            {'type':'object','required':['name','arguments'],'additionalProperties':False,
             'properties':{'name':{'const':name},'arguments':tool['parameters']}}
            for name,tool in encoding.tools.items()]}}
        error = next(Draft202012Validator(schema).iter_errors(program),None)
        if error:raise ValueError('Invalid named motion program: '+error.message)
        return self.validate(encoding.encode(program))

    def _db_stat_stamp(self) -> tuple[int, int, int, int]:
        try:
            st = self.path.stat()
            m_ns, m_sz = st.st_mtime_ns, st.st_size
        except OSError:
            m_ns, m_sz = 0, 0
        wal = Path(f'{self.path}-wal')
        try:
            wst = wal.stat()
            w_ns, w_sz = wst.st_mtime_ns, wst.st_size
        except OSError:
            w_ns, w_sz = 0, 0
        return (m_ns, m_sz, w_ns, w_sz)

    def _invalidate_posture_cache(self) -> None:
        self._posture_db_cache = None

    def _lookup_canonical_db_row(self, canonical: str) -> tuple[list | None, dict | None]:
        stamp = self._db_stat_stamp()
        cache = getattr(self, '_posture_db_cache', None)
        if cache is None or cache[0] != stamp:
            rows_by_canon: dict[str, dict | None] = {}
            tools = None
            with closing(self.connect()) as db:
                tools_row = db.execute("SELECT value FROM metadata WHERE key='tools'").fetchone()
                if tools_row is not None:
                    tools = json.loads(tools_row[0])
                    for can_key in NAMED_POSTURE_ALIASES:
                        candidates = _CANONICAL_SEARCH_TITLES.get(can_key, (can_key,))
                        placeholders = ','.join('?' for _ in candidates)
                        r = db.execute(
                            f"SELECT id, title, family, revision, payload FROM examples "
                            f"WHERE family NOT LIKE '%recovery%' "
                            f"AND (lower(title) IN ({placeholders}) OR lower(request) IN ({placeholders})) "
                            f"ORDER BY CASE WHEN family = 'custom_motion' OR (revision > 1 AND family NOT LIKE 'natural_legacy_%') THEN 0 ELSE 1 END, "
                            f"CASE WHEN revision > 1 THEN 0 ELSE 1 END, "
                            f"CASE WHEN family LIKE 'freestyle_%' THEN 0 ELSE 1 END, "
                            f"length(payload) ASC LIMIT 1",
                            (*candidates, *candidates),
                        ).fetchone()
                        rows_by_canon[can_key] = dict(r) if r is not None else None
            cache = (stamp, tools, rows_by_canon)
            self._posture_db_cache = cache
        return cache[1], cache[2].get(canonical)

    def resolve_named_posture(self, request: str, observation: dict | None = None, *, manifold=None, live_body=None):
        """Resolve an exact canonical named posture to its verified NeuralPose program.

        When `observation` is supplied (or no custom user-authored override exists in SQLite),
        compiles the stance-adaptive `freestyle-dsl-v1` definition in < 2 ms against `observation`
        so postures execute smooth C1 splines adapted to `stand`, `sit`, `crouch`, or `prone`.
        Returns None for any compound, free-form, or non-canonical description so
        novel choreography always goes to the Freestyle generator.
        """
        if not isinstance(request, str):
            return None
        canonical = _canonical_posture_from_text(request)
        if canonical is None:
            return None
        dsl_table = CANONICAL_POSTURE_DSL.get(canonical)
        tools, row = self._lookup_canonical_db_row(canonical)

        is_custom_override = row is not None and (
            row['family'] == 'custom_motion'
            or (int(row['revision']) > 1 and not str(row['family']).startswith('natural_legacy_'))
        )

        if (observation is not None or row is None) and dsl_table is not None and not is_custom_override:
            from .neural_pose.goals import (
                PoseManifold,
                classify_posture_stance,
                compile_freestyle_dsl,
                usable_joint_angles_deg,
            )
            obs_use = observation if isinstance(observation, dict) else {'joints': {}}
            cur_stance = classify_posture_stance(usable_joint_angles_deg(obs_use))
            dsl_text = canonical_posture_dsl(canonical, cur_stance) or dsl_table['default']
            m_use = manifold if manifold is not None else getattr(self, '_dsl_manifold', None)
            if m_use is None:
                m_use = PoseManifold()
                self._dsl_manifold = m_use
            compiled = compile_freestyle_dsl(dsl_text, obs_use, m_use, live_body=live_body)
            return {
                'program': compiled['program'],
                'dsl': compiled['dsl'],
                'dsl_by_stance': dict(dsl_table),
                'source': {
                    'kind': 'named_posture_library',
                    'canonical': canonical,
                    'stance': compiled['stance'],
                    'target_stance': compiled['target_stance'],
                    'dsl': compiled['dsl'],
                    **({'example_id': row['id'], 'revision': row['revision'], 'title': row['title'], 'family': row['family']}
                       if row is not None else {'example_id': f'dsl:{canonical}', 'revision': 1, 'title': canonical, 'family': 'freestyle_dsl_v1'}),
                },
            }

        if row is None or tools is None:
            return None
        stored = json.loads(row['payload'])
        answers = stored.get('answers')
        if not isinstance(answers, list) or not answers:
            return None
        program = ProgramEncoding(tools).decode(answers)
        out = {
            'program': program,
            'source': {
                'kind': 'named_posture_library',
                'canonical': canonical,
                'example_id': row['id'],
                'revision': row['revision'],
                'title': row['title'],
                'family': row['family'],
            },
        }
        if dsl_table is not None and not is_custom_override:
            out['dsl_by_stance'] = dict(dsl_table)
        return out

    def import_dataset(self, dataset, *, extend_contract=False, expected_revisions=None, retired_references=()):
        dataset = Path(dataset)
        tools = json.loads((dataset/'tools.json').read_text())
        encoding = ProgramEncoding(tools)
        wire = dataset/'wire.json'
        if not wire.exists() or json.loads(wire.read_text())['format'] not in SUPPORTED_FORMATS:
            raise ValueError('Import the actual compact training dataset with its wire.json contract')
        source = dataset/'train.jsonl'
        inserted = 0
        with closing(self.connect()) as db, db:
            for identifier,revision in (expected_revisions or {}).items():
                actual=db.execute('SELECT revision FROM examples WHERE id=?',(identifier,)).fetchone()
                if actual is None or actual[0]!=revision:
                    raise ValueError('Training example changed after comparison: '+identifier)
            current = db.execute("SELECT value FROM metadata WHERE key='tools'").fetchone()
            if current and json.loads(current[0]) != tools:
                previous={t['name']:t for t in json.loads(current[0])}
                extended={t['name']:t for t in tools}
                if len(extended)==len(tools) and all(previous.get(name)==tool for name,tool in extended.items()):
                    pass  # An older additive contract cannot remove current operations.
                elif (extend_contract and len(extended)==len(tools)
                        and all(extended.get(name)==tool for name,tool in previous.items())):
                    db.execute("UPDATE metadata SET value=? WHERE key='tools'",(compact(tools),))
                else:
                    raise ValueError('The imported dataset uses a different command contract')
            db.execute('INSERT OR IGNORE INTO metadata VALUES (?,?)', ('tools', compact(tools)))
            # Preserve held-out rows as frozen references, never as editable training examples.
            for name in ('system.txt', 'wire.json', 'evaluation.jsonl', 'test.jsonl',
                         'regression-evaluation.jsonl'):
                if (dataset/name).exists():
                    db.execute('INSERT OR IGNORE INTO metadata VALUES (?,?)',
                               ('file:'+name, (dataset/name).read_text()))
            manifest_path = dataset/'manifest.json'
            manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
            for retired in manifest.get('discarded_examples', []):
                db.execute('INSERT OR IGNORE INTO discarded_examples VALUES (?,?,?)',
                           (retired['id'], retired.get('replacement_id'), retired['reason']))
            discarded = {r[0] for r in db.execute('SELECT id FROM discarded_examples')}
            for stored in db.execute('SELECT id,payload FROM examples').fetchall():
                old = json.loads(stored['payload'])
                if old['id'] in discarded or old.get('parent_example_id') in discarded:
                    db.execute('DELETE FROM examples WHERE id=?', (stored['id'],))
                    db.execute('DELETE FROM revisions WHERE id=?', (stored['id'],))
            existing_aliases = set()
            for stored in db.execute('SELECT payload FROM examples'):
                current = json.loads(stored[0])
                existing_aliases.update(alias for alias in (current['id'], current.get('parent_example_id')) if alias)
            for line in source.read_text().splitlines():
                if not line.strip():
                    continue
                row = current_target(json.loads(line))
                if row['id'] in discarded or row.get('parent_example_id') in discarded:
                    continue
                if row['id'] in existing_aliases or row.get('parent_example_id') in existing_aliases:
                    continue
                Draft202012Validator(encoding.schema(lambda tool: tool['parameters'])).validate(row['answers'])
                request = request_text(row['query'])
                title = row.get('title') or request
                row['title'] = title
                now = time.time_ns()
                cursor = db.execute('INSERT OR IGNORE INTO examples '
                    '(id,title,request,family,revision,updated_ns,payload,created_ns) VALUES (?,?,?,?,?,?,?,?)',
                    (row['id'], title, request, row['family'], 1, now, compact(row), now))
                if cursor.rowcount:
                    db.execute('INSERT INTO revisions VALUES (?,?,?)', (row['id'], 1, compact(row)))
                    existing_aliases.update(alias for alias in (row['id'], row.get('parent_example_id')) if alias)
                    inserted += 1
            # Retire invalid references in the same transaction, preserving
            # every other frozen line and the historical backup. This is an
            # explicit dataset revision, not a fitting-time filter.
            if retired_references:
                for stored in db.execute("SELECT key,value FROM metadata WHERE key LIKE 'file:%.jsonl'").fetchall():
                    retained=[line for line in stored['value'].splitlines(keepends=True)
                              if not line.strip() or json.loads(line)['id'] not in retired_references]
                    db.execute('UPDATE metadata SET value=? WHERE key=?',(''.join(retained),stored['key']))
        self._invalidate_posture_cache()
        return {'imported': inserted, 'total': self.list()['total']}

    def list(self, page=1, search='', sort='name_asc', category='all'):
        if type(page) is not int or page < 1 or not isinstance(search, str):
            raise ValueError('Choose a positive page number and text search')
        if sort not in SORTS:
            raise ValueError('Choose name, date added or last edited sorting')
        if category not in CATEGORIES:
            raise ValueError('Choose all, ordinary or recovery category')
        pattern = '%' + search.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        where = (" WHERE (title LIKE ? ESCAPE '\\' OR request LIKE ? ESCAPE '\\' OR family LIKE ? ESCAPE '\\')"
                 + CATEGORIES[category])
        args = (pattern, pattern, pattern)
        with closing(self.connect()) as db:
            count = db.execute('SELECT count(*) FROM examples'+where, args).fetchone()[0]
            pages = max(1, (count+PAGE_SIZE-1)//PAGE_SIZE)
            page = min(page, pages)
            rows = db.execute('SELECT id,title,family,revision,created_ns,updated_ns FROM examples'+where+
                ' ORDER BY '+SORTS[sort]+' LIMIT ? OFFSET ?', (*args, PAGE_SIZE, (page-1)*PAGE_SIZE))
            return {'items': [{**{key: row[key] for key in ('id', 'title', 'family', 'revision')},
                               **dates(row)} for row in rows], 'page': page, 'pages': pages,
                    'page_size': PAGE_SIZE, 'total': count, 'sort': sort, 'category': category}

    def create(self, title, query, answers, *, family='custom_motion'):
        if not isinstance(title, str) or not title.strip() or not isinstance(query, str) or not query.strip():
            raise ValueError('Title and training input are required')
        if not isinstance(family, str) or not family.strip():
            raise ValueError('Motion family is required')
        try:
            decoded_query = json.loads(query)
        except (ValueError, TypeError):
            stored_query = compact({'request': query.strip()})
        else:
            stored_query = query if isinstance(decoded_query, dict) else compact({'request': str(decoded_query).strip()})
        request = request_text(stored_query)
        if not isinstance(request, str) or not request.strip():
            raise ValueError('Training input must contain a text request')
        self.validate(answers)
        clean_title = title.strip()
        clean_family = family.strip()
        source_hash = hashlib.sha256(compact([stored_query, answers]).encode()).hexdigest()
        identifier = source_hash[:16]
        row = {
            'id': identifier,
            'title': clean_title,
            'family': clean_family,
            'query': stored_query,
            'answers': answers,
            'source_id': f'motion-library:{identifier}:1',
            'source_hash': source_hash,
            'synthetic': True,
            'physical_qualification': False,
            'qualification_basis': 'user_authored_not_physically_reviewed',
            'teacher': 'Body Control motion library editor',
            'library_revision': 1,
        }
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM discarded_examples WHERE id=?', (identifier,)).fetchone():
                raise ValueError('This training target was previously withdrawn')
            if db.execute('SELECT 1 FROM examples WHERE id=?', (identifier,)).fetchone():
                raise ValueError('An identical training example already exists')
            now = time.time_ns()
            db.execute('INSERT INTO examples '
                '(id,title,request,family,revision,updated_ns,payload,created_ns) VALUES (?,?,?,?,?,?,?,?)',
                (identifier, clean_title, request, clean_family, 1, now, compact(row), now))
            db.execute('INSERT INTO revisions VALUES (?,?,?)', (identifier, 1, compact(row)))
        self._invalidate_posture_cache()
        return self.get(identifier)

    def get(self, identifier):
        with closing(self.connect()) as db:
            stored = db.execute('SELECT * FROM examples WHERE id=?', (identifier,)).fetchone()
        if stored is None:
            raise ValueError('Training example not found')
        row = json.loads(stored['payload'])
        return {'id': identifier, 'title': stored['title'], 'request': stored['request'],
                'family': stored['family'], 'revision': stored['revision'],
                'query': row['query'], 'answers': row['answers'],
                'physical_qualification': row.get('physical_qualification', False),
                'qualification_basis': row.get('qualification_basis'), **dates(stored), 'example': row}

    def save(self, identifier, revision, title, query, answers):
        if not isinstance(title, str) or not title.strip() or not isinstance(query, str) or not query.strip():
            raise ValueError('Title and training input are required')
        request = request_text(query)
        if not isinstance(request, str) or not request.strip():
            raise ValueError('Training input must contain a text request')
        self.validate(answers)
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            stored = db.execute('SELECT * FROM examples WHERE id=?', (identifier,)).fetchone()
            if stored is None:
                raise ValueError('Training example not found')
            if type(revision) is not int or stored['revision'] != revision:
                raise ValueError('This example was edited elsewhere. Reopen it before saving your changes.')
            row = current_target(json.loads(stored['payload']))
            changed = answers != row['answers'] or query != row['query']
            row.setdefault('library_origin', {key: row[key] for key in ('id', 'source_id', 'source_hash')})
            row['query'] = query
            row['answers'], row['title'] = answers, title.strip()
            row['library_revision'] = revision+1
            row['source_id'] = f'motion-library:{identifier}:{revision+1}'
            row['source_hash'] = hashlib.sha256(compact([row['query'], answers]).encode()).hexdigest()
            if changed:
                # Edited targets must not inherit a physical-success claim
                # from a different motion.
                for key in ('review', 'job_id', 'review_evidence_id', 'request_evidence_id',
                            'expected_final_angles_deg', 'kinematic_evidence', 'live_trial_wall_seconds',
                            'face_annotation', 'initial_face_annotation_added', 'execution_source',
                            'review_evidence_ids', 'expected_final_model_deg', 'previous_kinematic_evidence',
                            'superseded_kinematic_evidence', 'motion_structure_sha256', 'canonical_source_motion_sha256',
                            'reviewed_request_specification', 'operator_assessment', 'semantic_assessment',
                            'goals', 'spatial_goals', 'returns_to_start', 'ending_policy', 'repair_review',
                            'face_cues', 'rehearsal', 'legacy_motion', 'source_alignment',
                            'reference_source_sha256', 'reference_entry_model_deg',
                            'reference_final_model_deg', 'reference_phases',
                            'native_operation', 'reference_implementation'):
                    row.pop(key, None)
                row.update(physical_qualification=False, synthetic=True,
                           qualification_basis='user_edited_not_physically_reviewed',
                           teacher='Body Control motion library editor')
            db.execute('UPDATE examples SET title=?,request=?,revision=?,updated_ns=?,payload=? WHERE id=?',
                       (row['title'], request, revision+1, time.time_ns(), compact(row), identifier))
            db.execute('DELETE FROM revisions WHERE id=?', (identifier,))
            db.execute('INSERT INTO revisions VALUES (?,?,?)', (identifier, revision+1, compact(row)))
        self._invalidate_posture_cache()
        return self.get(identifier)

    def discard(self, replacements):
        """Remove superseded targets, retaining IDs only to prevent re-import.

        The owner supplies explicit example IDs and reasons; there is no keyword
        filter or automatic physical-success inference.
        """
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            for identifier, details in replacements.items():
                stored = db.execute('SELECT payload FROM examples WHERE id=?', (identifier,)).fetchone()
                if stored is None:
                    raise ValueError('Training example not found: '+identifier)
                row = json.loads(stored[0])
                aliases = {identifier, row.get('parent_example_id')}
                for alias in aliases - {None}:
                    db.execute('INSERT OR REPLACE INTO discarded_examples VALUES (?,?,?)',
                               (alias, details.get('replacement_id'), details['reason']))
                db.execute('DELETE FROM examples WHERE id=?', (identifier,))
                db.execute('DELETE FROM revisions WHERE id=?', (identifier,))
            # Only the current target is training data. Failed programs attached
            # to old teacher metadata and superseded edit revisions are discarded.
            for stored in db.execute('SELECT id,revision,payload FROM examples').fetchall():
                row = current_target(json.loads(stored['payload']))
                db.execute('UPDATE examples SET payload=? WHERE id=?', (compact(row), stored['id']))
                db.execute('DELETE FROM revisions WHERE id=?', (stored['id'],))
                db.execute('INSERT INTO revisions VALUES (?,?,?)', (stored['id'], stored['revision'], compact(row)))
        self._invalidate_posture_cache()
        return {'discarded': len(replacements), 'total': self.list()['total']}

    def export(self, *, recordings=None):
        """Export the exact input and target stored in the editor, without rewriting either."""
        with closing(self.connect()) as db, db:
            db.execute('BEGIN')
            tools = self.tools(db)
            rows = [current_target(json.loads(row[0])) for row in db.execute('SELECT payload FROM examples ORDER BY id')]
            discarded = [dict(row) for row in db.execute('SELECT * FROM discarded_examples ORDER BY id')]
            files = {row['key'][5:]: row['value'] for row in db.execute("SELECT * FROM metadata WHERE key LIKE 'file:%'")}
        wire_format = json.loads(files['wire.json'])['format']
        review_count=0
        if recordings is not None:
            from .recordings import reviewed_training
            from .compact_wire import model_query
            from .observations import enrich
            snapshot=reviewed_training(recordings)
            encoding=ProgramEncoding(tools)
            def origin_review(row):
                source=row.get('library_origin',{}).get('source_id',row.get('source_id',''))
                return source[len('robot-review:'):] if source.startswith('robot-review:') else row.get('review_evidence_id')
            protected=set()
            retained=[]
            for row in rows:
                review_id=origin_review(row)
                key=snapshot['review_lineage'].get(review_id)
                edited=(row.get('library_origin') or row.get('source_id','').startswith('motion-library:'))
                if key is not None and ((edited and not row.get('physical_qualification'))
                        or snapshot['latest_reviews'].get(key)==review_id):
                    protected.add(key)
                elif key in snapshot['latest_reviews']:
                    continue
                retained.append(row)
            rows=retained
            discarded_ids={row['id'] for row in discarded}
            for original in snapshot['rows']:
                if original['id'] in discarded_ids:continue
                key=(original['job_id'],original['generation_index'])
                if key in protected:continue
                row=copy.deepcopy(original)
                row['answers']=encoding.encode(row['answers'])
                row['query']=compact(model_query(enrich(json.loads(row['query'])),encoding,wire_format=wire_format))
                row['parent_example_id']=original['id']
                row['source_hash']=hashlib.sha256(compact([row['query'],row['answers'],row['source_id']]).encode()).hexdigest()
                row['id']=row['source_hash'][:16]
                if discarded_ids.intersection((row['id'],row['parent_example_id'])):continue
                rows.append(row)
                review_count+=1
        files['train.jsonl'] = ''.join(compact(row)+'\n' for row in rows)
        files['tools.json'] = compact(tools)+'\n'
        files['system.txt'] = ''
        manifest = {'version': wire_format, 'source': ('Body Control editable motion library and latest reviewed trials'
                    if recordings is not None else 'Body Control editable motion library'),
                    'training_rows': len(rows), 'training_launched': False, 'discarded_examples': discarded,
                    'reviewed_trial_rows':review_count,
                    'encoding_sha256': hashlib.sha256(Path(__file__).with_name('compact_wire.py').read_bytes()).hexdigest(),
                    'files': {name: hashlib.sha256(text.encode()).hexdigest() for name, text in files.items()}}
        files['manifest.json'] = json.dumps(manifest, indent=2)+'\n'
        output = io.BytesIO()
        with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
            for name, text in files.items():
                archive.writestr('dataset/'+name, text)
        return output.getvalue()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('import', 'export'))
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--dataset', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--recordings',type=Path,help='Include eligible reviewed trials in the training snapshot')
    args = parser.parse_args()
    library = MotionLibrary(args.database)
    if args.operation == 'import':
        if args.dataset is None:
            parser.error('--dataset is required')
        print(compact(library.import_dataset(args.dataset)))
    else:
        if args.output is None:
            parser.error('--output is required')
        with args.output.open('xb') as stream:
            stream.write(library.export(recordings=args.recordings))
        print(compact({'output': str(args.output), 'training_launched': False}))
