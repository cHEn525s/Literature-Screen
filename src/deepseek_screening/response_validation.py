"""Safe per-response diagnostics: no raw reply, reasoning text, or exception messages."""
import json
from .evidence_validator import validate_model

def strict_json(text):
    def pairs(items):
        obj={}
        for k,v in items:
            if k in obj: raise ValueError('duplicate JSON key')
            obj[k]=v
        return obj
    return json.loads(text,object_pairs_hook=pairs,parse_constant=lambda _:(_ for _ in ()).throw(ValueError('nonfinite JSON')))

def inspect_response(response,schema,cache,allowed_segments=None,max_tokens=None):
    import jsonschema
    content=response.get('content');usage=response.get('usage') or {}
    output=usage.get('completion_tokens')
    details=usage.get('completion_tokens_details') or {}
    d={'diagnostic_version':'1.0','category':None,'finish_reason':response.get('finish_reason')
       if response.get('finish_reason') in ('stop','length','content_filter',None) else 'other',
       'max_tokens':max_tokens,'completion_tokens':output,'reasoning_tokens':details.get('reasoning_tokens'),
       'reasoning_content_chars':response.get('reasoning_content_chars'),
       'content_chars':len(content) if isinstance(content,str) else None,
       'near_output_limit':isinstance(output,int) and isinstance(max_tokens,int) and output>=max_tokens*.95,
       'json_valid':False,'schema_valid':None,'evidence_valid':None,'errors':[]}
    def fail(code):
        d['category']=code
        return None,{'valid':False,'errors':[code]},d
    if response.get('finish_reason')=='length':return fail('output_token_limit')
    if response.get('finish_reason')!='stop':return fail('unexpected_finish_reason')
    if not isinstance(content,str):return fail('content_type_invalid')
    if not content.strip():return fail('empty_content')
    try:obj=strict_json(content)
    except json.JSONDecodeError as e:
        d['errors']=[{'code':'json_decode_error','line':e.lineno,'column':e.colno,'offset':e.pos}]
        return fail('json_syntax_invalid')
    except ValueError:return fail('json_strictness_invalid')
    d['json_valid']=True
    # Only schema-defined field names and numeric indices may appear in a logged path.
    allowed={'rules','evidence','recommendation','attachment_clues','study_links','issues','conflicts',
        'rule_id','status','evidence_ids','explanation','check_scope','evidence_id','pdf_page','segment_id',
        'quote','context','interpretation','rule_ids','description','schema_version','report_context',
        'current_report_type','parent_trial_design','assessment_scope','evidence_basis'}
    try:
        errors=list(jsonschema.Draft202012Validator(schema).iter_errors(obj))
        if errors:
            d['schema_valid']=False
            d['errors']=[{'code':'schema_constraint','path':[v if isinstance(v,int) or v in allowed else '[redacted]'
                for v in e.absolute_path],'keyword':e.validator} for e in errors[:50]]
            return fail('schema_invalid')
        d['schema_valid']=True
        val=validate_model(obj,schema,cache,allowed_segments)
    except Exception:
        return fail('validator_internal_error')
    d['evidence_valid']=val['valid']
    d['errors']=[{'code':error} for error in val['errors']]
    d['category']='validated' if val['valid'] else 'evidence_invalid'
    return obj,val,d

def repair_hint(diagnostic):
    # Controlled vocabulary and bounded IDs only; never echo invalid content or exception messages.
    category=diagnostic['category']
    hints={'output_token_limit':'输出达到上限。简明解释，避免冗长重复上下文；不要省略16规则。',
        'schema_invalid':'严格遵守所供Schema字段、类型、数组及必填项。',
        'evidence_invalid':'逐字复制quote；context可与quote完全相同，不能增删单词。核对页、segment和证据规则链接。',
        'json_syntax_invalid':'输出完整单个JSON对象，不使用Markdown代码围栏。',
        'json_strictness_invalid':'禁止重复JSON键和非有限数值。','empty_content':'输出非空完整JSON对象。'}
    return '上次本地检查失败，类型：'+category+'。'+hints.get(category,'重新检查JSON和逐字证据。')
