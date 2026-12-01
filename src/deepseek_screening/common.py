import csv
import hashlib
import json
import os
import re
import sys
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone, timedelta
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[2]
TOOLS_DIR = Path(getattr(sys, "_MEIPASS", PROJECT)) / "tools"
VERSION = "0.7.0"
_shared_file_hashes = ContextVar('shared_file_hashes', default=None)

def now():
    return datetime.now(timezone(timedelta(hours=8))).isoformat()

# These are historical directory names in signed local receipts. Resolve them
# only at file access or presentation, keeping the fingerprinted payload intact.
_WORKSPACE = PROJECT.parent.parent
_LEGACY_CONFIG = PROJECT / 'config/legacy_workspace.json'
LEGACY_WORKSPACE = json.loads(_LEGACY_CONFIG.read_text('utf-8')) if _LEGACY_CONFIG.is_file() else {}
_RENAMED_DIRECTORIES = {
    _WORKSPACE / old: _WORKSPACE / current
    for old, current in LEGACY_WORKSPACE.get('renamed_directories', {}).items()
}


def recorded_path(value):
    path = Path(value)
    if path.is_absolute():
        for old, current in _RENAMED_DIRECTORIES.items():
            if path.is_relative_to(old):
                return current / path.relative_to(old)
    return path


def display_paths(value):
    if isinstance(value, dict):
        return {k: display_paths(v) for k, v in value.items()}
    if isinstance(value, list):
        return [display_paths(v) for v in value]
    if isinstance(value, str) and value.startswith((str(_WORKSPACE), _WORKSPACE.as_posix())):
        path = Path(value)
        current = recorded_path(path)
        if current != path:
            return str(current)
    return value


def _file_sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for b in iter(lambda: f.read(1024*1024), b''):
            h.update(b)
    return h.hexdigest()


def read_input_relocations():
    locations = PROJECT/'config/input_locations.json'
    relocations = {}
    if not locations.is_file():
        return relocations
    for item in read(locations).get('relocations', []):
        relocations.setdefault(Path(os.path.abspath(item['original_path'])), item)
    return relocations


def resolve_input_path(path, *, relocations=None):
    """Follow explicit, hash-bound relocations without rewriting historical receipts."""
    path = recorded_path(os.path.abspath(path))
    if relocations is None:
        relocations = read_input_relocations()
    entry = relocations.get(path)
    if entry is None:
        return path
    target = (PROJECT/entry['current_path']).resolve()
    workspace = PROJECT.parent.parent
    if not target.is_relative_to(workspace) or target == path:
        raise ValueError('invalid input relocation target')
    if _file_sha(target) != entry['sha256']:
        raise ValueError('relocated original input changed')
    if path.exists() and _file_sha(path) != entry['sha256']:
        raise ValueError('original and relocated input conflict')
    return target


@contextmanager
def reuse_file_hashes(fingerprints):
    """Reuse only the caller's selected paths within a validation pass."""
    token = _shared_file_hashes.set(fingerprints)
    try:
        yield
    finally:
        _shared_file_hashes.reset(token)


def sha(path, *, relocations=None):
    fingerprints = _shared_file_hashes.get()
    if fingerprints is not None:
        path = Path(path)
        if path in fingerprints:
            if fingerprints[path] is None:
                fingerprints[path] = _file_sha(resolve_input_path(path, relocations=relocations))
            return fingerprints[path]
    return _file_sha(resolve_input_path(path, relocations=relocations))

def digest(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()

def read(path):
    return json.loads(recorded_path(path).read_text('utf-8-sig'))

def write(path, obj, immutable=True):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False)
    if immutable:
        with path.open('x', encoding='utf-8') as f:
            f.write(text)
    else:
        tmp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
        tmp.write_text(text, encoding='utf-8')
        # Windows readers/antivirus can briefly hold the destination open while
        # polling a progress file. Keep atomic replacement; retry sharing errors.
        try:
            for attempt in range(7):
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError as error:
                    if getattr(error, 'winerror', None) not in (5, 32, 33) or attempt == 6:
                        raise
                    time.sleep(.02 * 2**attempt)
        finally:
            if tmp.exists():
                tmp.unlink()
    return path

def csv_read(path):
    with Path(path).open(encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))

def safe_id(value):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', value):
        raise ValueError('unsafe source_id')
    return value

def owned(project, relative):
    root = Path(project).resolve()
    p = (root / relative).resolve()
    if not p.is_relative_to(root) or p == root:
        raise ValueError('output outside project')
    return p

def normalize(s):
    # Only case folding and whitespace collapsing. Never remove punctuation/negation.
    return re.sub(r'\s+', ' ', s).strip().casefold()

def config_bundle(project):
    project = Path(project)
    names = ['config/screening_rules.yaml', 'config/report_schema.json', 'config/model_schema.json',
             'config/risk_rules.yaml', 'prompts/screening_prompt.md',
             'config/api_config.example.yaml', 'config/price_snapshot.json','config/body_matching.yaml']
    names += [str(p.relative_to(project)).replace('\\','/') for p in sorted((project/'config/schema_archive').glob('*.json'))]
    return {n: sha(project/n) for n in names} | {'software_version': VERSION,
        'source_code': {p.name: sha(p) for p in sorted((PROJECT/'src/deepseek_screening').glob('*.py'))}}
