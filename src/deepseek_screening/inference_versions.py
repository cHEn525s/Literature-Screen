"""Explicit inference dependencies; presentation and prices do not invalidate judgments."""
from pathlib import Path
import importlib.metadata
from .common import digest, sha


def inference_binding(project, mode='screening', config=None):
    from .screening_runner import load_config
    config = config if config is not None else load_config(project)
    names = ['triage.py', 'triage_text_quality.py', 'pdf_extractor.py',
             'response_validation.py', 'deepseek_client.py', 'inference_versions.py']
    if mode == 'final_review':
        names += ['final_assessment.py', 'supplementary_content.py']
    elif mode == 'supplementary':
        names = ['supplementary_content.py', 'response_validation.py', 'deepseek_client.py', 'inference_versions.py']
    libraries = {}
    for name in ('pypdf', 'pypdfium2', 'openpyxl'):
        try:
            libraries[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            libraries[name] = 'unavailable'
    return digest({'contract': 'inference-binding-2', 'mode': mode,
                   'rules': sha(Path(project)/'config/screening_rules.yaml'),
                   'config': {k: config.get(k) for k in ('base_url', 'model', 'thinking', 'reasoning_effort', 'max_tokens')},
                   'code': {name: sha(Path(__file__).with_name(name)) for name in names},
                   'libraries': libraries})
