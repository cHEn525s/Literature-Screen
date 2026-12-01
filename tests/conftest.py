import copy
import json
import shutil
import socket
from pathlib import Path
import pytest
from deepseek_screening.common import PROJECT,read,sha
from deepseek_screening.evidence_validator import RULE_IDS

@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*args,**kwargs): raise AssertionError('OFFLINE TEST ATTEMPTED NETWORK')
    monkeypatch.setattr(socket,'create_connection',forbidden)
    monkeypatch.setattr(socket,'getaddrinfo',forbidden)
    monkeypatch.setattr(socket.socket,'connect',forbidden)
    monkeypatch.setattr(socket.socket,'connect_ex',forbidden)
    monkeypatch.setattr(socket.socket,'sendto',forbidden)

@pytest.fixture
def project(tmp_path):
    root=tmp_path/'中文项目'; root.mkdir()
    for d in ['config','prompts']: shutil.copytree(PROJECT/d,root/d)
    # Mock execution tests must not expire with the production tariff snapshot.
    # Explicit expiry tests still set their own dates; real configuration is untouched.
    from datetime import datetime,timedelta,timezone
    price_path=root/'config/price_snapshot.json'
    price=json.loads(price_path.read_text('utf-8'))
    price.update(valid_until=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat(),
                 verified_at=datetime.now(timezone.utc).isoformat(),
                 basis='SYNTHETIC OFFLINE TEST PRICE ONLY; not a provider tariff',
                 verified_by='isolated_software_test')
    price_path.write_text(json.dumps(price,ensure_ascii=False),encoding='utf-8')
    return root

@pytest.fixture
def article(project):
    from reportlab.pdfgen import canvas
    p=project/'合成论文.pdf'
    c=canvas.Canvas(str(p)); c.drawString(40,800,'SYNTHETIC FIXTURE - NOT A REAL STUDY')
    text='Patients with lung cancer were randomized to anticancer treatment or placebo. Actual results are reported in English.'
    c.drawString(40,760,text)
    c.drawString(40,720,'This synthetic fixture is used only for software testing; it provides no medical reference judgment.')
    c.save()
    return p

@pytest.fixture
def manifest(article):
    from deepseek_screening.body_manifest import confirm
    r={'source_id':'synthetic-001','title':'SYNTHETIC FIXTURE - NOT A REAL STUDY','doi':'','pmid':'','candidates':[
        {'path':str(article),'sha256':sha(article),'kind':'fixture'}], 'candidate_attachments':[],
       'status':'needs_identity_review','selected_body':None,'confirmation':None,'blockers':['unconfirmed']}
    r=confirm(r,article,sha(article),'offline software test',
        'Synthetic fixture identity checked against the generated source; this is not a real paper.',
        'synthetic fixture v1',True,1)
    return {'records':[r],'inventory_sha256':'synthetic'}

@pytest.fixture
def payload():
    quote='Patients with lung cancer were randomized to anticancer treatment or placebo.'
    return {'schema_version':'3.0','report_context':{'current_report_type':'unclear','current_analysis_design':'unclear','parent_trial_design':'unclear','evidence_ids':[]},
        'rules':[{'rule_id':k,'status':'unclear','evidence_ids':[],'assessment_scope':'unclear','evidence_basis':[],
        'explanation':'Synthetic software case; no clinical conclusion','check_scope':'physical page 1'} for k in RULE_IDS],
        'evidence':[{'evidence_id':'e1','pdf_page':1,'segment_id':'p0001','quote':quote,'context':quote,
            'interpretation':'Synthetic evidence only','rule_ids':['I01'],
            'assessment_scope':'unclear','support_dimensions':[],
            'section_basis':{'kind':'unclear','heading_page':None,'heading_quote':''}}],
        'document_checks':{'checked_segments':['p0001'],'language_pages':[{'segment_id':'p0001','language':'unclear','evidence_ids':[]}],'unresolved':[]},
        'relationship_check':{'checked_segments':['p0001'],'not_found_or_uncertain':'Synthetic fixture; no relationship clues.'},
        'recommendation':'uncertain','attachment_clues':[],'study_links':[],'issues':[],'conflicts':[]}

@pytest.fixture
def response(payload):
    return {'content':json.dumps(payload),'finish_reason':'stop',
        'usage':{'prompt_tokens':200,'completion_tokens':100,'total_tokens':300},
        'response_id':'offline-mock','response_model':'mock-deepseek-flash','specific_model_version':'mock'}
