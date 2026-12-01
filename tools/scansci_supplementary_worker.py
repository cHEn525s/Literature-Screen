"""Persistent ScanSci SI worker. Human checks are displayed, never clicked/solved."""
import json
import re
import sys
import time
from html import unescape
from pathlib import Path
from urllib.parse import urljoin


def absolute_links(html,base):
    return re.sub(r'(href\s*=\s*["\'])([^"\']+)',lambda m:m[1]+urljoin(base,unescape(m[2])),html,flags=re.I)


def verification_kind(html,status=200):
    html=html or ''
    visible=re.sub(r'<(script|style)\b[^>]*>.*?</\1>','',html,flags=re.I|re.S)
    visible=re.sub('<[^>]+>',' ',visible).casefold()
    if any(s in visible for s in ('are you a robot','are u robot','verify you are human','verify that you are human',
        'checking your browser','checking if the site connection is secure','just a moment',
        'human verification','security verification','verifying you are human',
        'enable javascript and cookies to continue',
        'not a robot','你是机器人吗','人机验证','请完成验证')) or re.search(
        r'<iframe[^>]+(?:challenges\.cloudflare\.com|recaptcha|hcaptcha)|class=["\'][^"\']*cf-chl',html,re.I):
        return 'verification_required'
    if status in (401,403):return 'access_required'
    return ''


class SupplementaryWorker:
    def __init__(self):
        from scansci_pdf.config import load_config
        self.config=load_config()
        self.config.update(scihub_enabled=False,use_tor=False,use_vpnsci=False,
                           browser_headless=False,scihub_browser_headless=False)
        self.pages={};self.browser_used=False;self.pending_pages=set()

    def fetch(self,request,emit=lambda event:None):
        from scansci_pdf import supplementary as si
        self.request=request;self.emit=emit;self.waiting=None;self.cancelled=False
        original=si._fetch_page
        si._fetch_page=self.fetch_page
        try:
            files=si.fetch_supplementary(request['doi'],request['output_dir'],config=self.config,max_files=20,timeout=20)
            status='paused' if self.cancelled else 'waiting_user' if self.waiting else 'complete'
            return {'status':status,'files':files,'mode':'supplementary_only',
                    'verification':self.waiting,'message':('需要在ScanSci浏览器完成人工验证，页面与会话已保留'
                    if self.waiting else '已暂停，浏览器会话保留' if self.cancelled else
                    '已取得附件候选' if files else '本次未取得附件，仍需核查')}
        finally:
            si._fetch_page=original
            for url,page in list(self.pages.items()):
                if url in self.pending_pages:continue
                try:page.close()
                except Exception:pass
                self.pages.pop(url,None)

    def stopped(self):
        if Path(self.request['cancel_file']).exists():self.cancelled=True
        return self.cancelled

    def fetch_page(self,url,config,timeout):
        if not self.browser_used:
            import requests
            session=requests.Session();session.trust_env=False
            proxy=config.get('network_proxy');proxies={'http':proxy,'https':proxy} if proxy else None
            try:
                response=session.get(url,timeout=timeout,proxies=proxies)
                if response.status_code==200 and not verification_kind(response.text) and 'linkinghub.' not in response.url:
                    def fetch_bytes(target):
                        if self.stopped():return None,None
                        try:
                            r=session.get(target,timeout=timeout,proxies=proxies)
                            kind=verification_kind(r.text if 'html' in r.headers.get('content-type','') else '',r.status_code)
                            if kind:
                                self.waiting={'kind':kind,'url':target}
                                self.browser_page(target,config,timeout)
                                return None,None
                            return (r.content,r.headers.get('content-type')) if r.status_code==200 else (None,None)
                        except Exception:return None,None
                    return absolute_links(response.text,response.url),fetch_bytes
            except Exception:pass
        return self.browser_page(url,config,timeout)

    def browser_page(self,url,config,timeout):
        from scansci_pdf.browser_engine import get_browser_page
        self.browser_used=True
        page=self.pages.get(url)
        if page is None or page.is_closed():
            page=get_browser_page(config)
            if page is None:raise RuntimeError('ScanSci browser unavailable')
            self.pages[url]=page
            response=page.goto(url,wait_until='domcontentloaded',timeout=45000)
            initial_status=response.status if response else 200
            page.wait_for_timeout(2500)
        else:initial_status=200
        initial_html=page.content()
        challenged=False
        deadline=time.monotonic()+float(self.request.get('verification_wait_seconds',20))
        while True:
            if self.stopped():return '',lambda target:(None,None)
            html=page.content();kind=verification_kind(html,initial_status if html==initial_html else 200)
            if not kind:break
            self.waiting={'kind':kind,'url':page.url}
            self.pending_pages.add(url)
            challenged=True
            self.emit({'phase':'verification_wait','verification':self.waiting})
            if time.monotonic()>=deadline:return '',lambda target:(None,None)
            page.wait_for_timeout(1000)
        self.waiting=None
        self.pending_pages.discard(url)
        self.emit({'phase':'verification_passed' if challenged else 'browser_ready','url':page.url})
        def fetch_bytes(target):
            if self.stopped():return None,None
            try:
                r=page.context.request.get(target,timeout=30000)
                ctype=r.headers.get('content-type','')
                kind=verification_kind(r.text() if 'html' in ctype else '',r.status)
                if kind:
                    self.waiting={'kind':kind,'url':target}
                    self.emit({'phase':'verification_wait','verification':self.waiting})
                    if target not in self.pages:self.browser_page(target,config,timeout)
                    return None,None
                return (r.body(),ctype) if r.status==200 else (None,None)
            except Exception:return None,None
        return absolute_links(html,page.url),fetch_bytes


def main():
    worker=None
    for line in sys.stdin:
        try:
            request=json.loads(line)
            if worker is None:worker=SupplementaryWorker()
            def emit(value):print(json.dumps({'event':value}),flush=True)
            result=worker.fetch(request,emit)
        except Exception as exc:
            result={'status':'failed','files':[],'error_type':type(exc).__name__,
                    'message':'ScanSci附件通道未完成，请检查浏览器或配置后重试'}
        print(json.dumps({'result':result}),flush=True)


if __name__=='__main__':main()
