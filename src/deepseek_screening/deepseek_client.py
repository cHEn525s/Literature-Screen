"""SDK instantiated only after explicit transmission approval; never log exceptions or headers."""
import os
from pathlib import Path

class CallError(Exception):
    def __init__(self,code,retryable=False,unknown=False,retry_after=0):
        super().__init__(code)
        self.code=code; self.retryable=retryable; self.unknown=unknown; self.retry_after=retry_after

def load_key(project):
    key=os.environ.get('DEEPSEEK_API_KEY')
    if not key:
        from dotenv import dotenv_values
        local=Path(project)/'.env'
        if local.is_file(): key=dotenv_values(local).get('DEEPSEEK_API_KEY')
    return key

def key_status(project):
    return 'configured' if load_key(project) else 'not_configured'

class DeepSeekClient:
    def __init__(self,project,config):
        from openai import OpenAI
        key=load_key(project)
        if not key: raise ValueError('DEEPSEEK_API_KEY not_configured')
        self.client=OpenAI(api_key=key,base_url='https://api.deepseek.com',max_retries=0,
                           timeout=config['timeout_seconds'])
        self.config=config

    def complete(self,messages):
        from openai import APIStatusError, APIConnectionError, APITimeoutError
        try:
            r=self.client.chat.completions.create(model='deepseek-flash',messages=messages,
                response_format={'type':'json_object'},max_tokens=self.config['max_tokens'],
                reasoning_effort=self.config['reasoning_effort'],
                extra_body={'thinking':{'type':self.config['thinking']}})
        except APIStatusError as e:
            code=e.status_code
            try: wait=float(e.response.headers.get('retry-after','0'))
            except (ValueError,TypeError): wait=0
            raise CallError(f'http_{code}',code==429 or 500<=code<600,retry_after=max(0,min(wait,60))) from None
        except APITimeoutError:
            raise CallError('transport_timeout_usage_unknown',unknown=True) from None
        except APIConnectionError:
            raise CallError('transport_connection_usage_unknown',unknown=True) from None
        except Exception:
            raise CallError('client_failure_usage_unknown',unknown=True) from None
        # Explicit allowlist; never persist reasoning_content or arbitrary SDK body/headers.
        choice=r.choices[0] if r.choices else None
        usage=r.usage.model_dump() if r.usage else None
        safe_usage={k:usage.get(k) for k in ['prompt_tokens','completion_tokens','total_tokens']} if usage else None
        details=(usage.get('completion_tokens_details') or {}) if usage else {}
        rt=details.get('reasoning_tokens')
        if safe_usage is not None and type(rt) is int and rt>=0:
            safe_usage['completion_tokens_details']={'reasoning_tokens':rt}
        if safe_usage is not None:
            for k in ('prompt_cache_hit_tokens','prompt_cache_miss_tokens'):
                if type(usage.get(k)) is int and usage[k]>=0:
                    safe_usage[k]=usage[k]
        reasoning=getattr(choice.message,'reasoning_content',None) if choice else None
        return {'content':choice.message.content if choice else None,'finish_reason':choice.finish_reason if choice else None,
                'usage':safe_usage,'reasoning_content_chars':len(reasoning) if isinstance(reasoning,str) else None,
                'response_id':r.id,'response_model':r.model,'server_created':r.created,
                'specific_model_version':'not_independently_known'}

    def models(self):
        try:
            names=[x.id for x in self.client.models.list().data]
            return {'key':'configured','requested_model_present':'deepseek-flash' in names}
        except Exception:
            raise CallError('model_list_failed_no_secret_details') from None

    def close(self): self.client.close()

class MockTransport:
    def __init__(self,items): self.items=iter(items); self.calls=[]
    def complete(self,messages):
        self.calls.append(messages)
        value=next(self.items)
        if isinstance(value,BaseException): raise value
        return value
