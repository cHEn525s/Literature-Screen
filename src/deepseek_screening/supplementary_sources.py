"""Network retrieval and response parsing for supplementary material sources."""
import io
import ipaddress
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from time import monotonic
from xml.etree import ElementTree as ET

from . import download_adapters
from .common import now
from .intake_manifest import doi_key

MAX_PACKAGE = 100 * 1024 * 1024
PUBLISHER_LINK = re.compile(r'(?i)(?:supplement(?:ary|al)?|supporting\s+(?:information|file|data)|'
                            r'additional\s+file|appendix|(?:^|[/_-])(?:esm|mmc|supinfo)\d*)')


def article_links(record, pmcid=''):
    doi = doi_key(record.get('doi'))
    pmid = str(record.get('pmid') or '').strip()
    return {
        'publisher': 'https://doi.org/' + urllib.parse.quote(doi, safe='/') if doi else '',
        'pubmed': 'https://pubmed.ncbi.nlm.nih.gov/' + pmid + '/' if pmid.isdigit() else '',
        'pmc': 'https://pmc.ncbi.nlm.nih.gov/articles/' + pmcid + '/' if re.fullmatch(r'PMC\d+', pmcid) else '',
        'title_search': ('https://pubmed.ncbi.nlm.nih.gov/?term=' +
                         urllib.parse.quote(str(record.get('title') or ''))) if not doi and not pmid.isdigit() and record.get('title') else '',
    }


def _fetch(url, limit=5 * 1024 * 1024):
    host = urllib.parse.urlsplit(url).hostname
    if host != 'www.ebi.ac.uk' or not url.startswith('https://'):
        raise ValueError('附件接口地址无效')
    req = urllib.request.Request(url, headers={'User-Agent': 'LiteratureScreening/0.7 (supplementary inventory)'})
    with urllib.request.urlopen(req, timeout=22) as response:
        if urllib.parse.urlsplit(response.url).hostname != 'www.ebi.ac.uk':
            raise ValueError('附件接口重定向到非预期地址')
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise ValueError('附件响应超过大小限制')
        return raw


def _public_https(url):
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ''
    if parts.scheme != 'https' or not host or parts.username or parts.password or parts.port not in (None, 443):
        return False
    if host in ('localhost', 'pmc.ncbi.nlm.nih.gov') or host.endswith('.local'):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return True


class _PublicRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        newurl = _publisher_https(newurl)
        if not _public_https(newurl):
            raise ValueError('网页重定向到不允许的地址')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _publisher_https(url):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == 'http' and not parts.username and not parts.password and parts.port in (None, 80):
        return parts._replace(scheme='https', netloc=parts.netloc.removesuffix(':80')).geturl()
    return url


def _fetch_public(url, limit):
    if not _public_https(url):
        raise ValueError('网页地址无效')
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (compatible; LiteratureScreening/0.7)'})
    opener = urllib.request.build_opener(_PublicRedirect())
    with opener.open(req, timeout=12) as response:
        if not _public_https(response.url):
            raise ValueError('网页返回地址无效')
        data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError('网页或附件超过大小限制')
        return response.url, response.headers.get('Content-Type', ''), data


class _Anchors(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.current = None
        self.meta = {}
        self.full_text = False
        self.dynamic_supplement = False
        self.structured = None

    def add_supplement_data(self, data):
        if isinstance(data, list):
            for item in data:
                self.add_supplement_data(item)
        if isinstance(data, dict):
            for item in (data.get('@graph'), data.get('mainEntity')):
                if item:
                    self.add_supplement_data(item)
            entries = data.get('supplementaryMaterial', [])
            for entry in entries if isinstance(entries, list) else [entries]:
                url = entry
                if isinstance(entry, dict):
                    url = entry.get('contentUrl') or entry.get('url')
                if isinstance(url, str) and url:
                    self.links.append({'href': url, 'label': 'Supplementary material'})

    def handle_starttag(self, tag, attrs):
        values = {key: value or '' for key, value in attrs}
        if tag == 'meta':
            key = (values.get('name') or values.get('property') or '').casefold()
            self.meta.setdefault(key, values.get('content', ''))
        if tag == 'script' and values.get('type') == 'application/ld+json':
            self.structured = ''
        markers = ' '.join(values.get(key, '') for key in ('id', 'class', 'itemprop'))
        if re.search(r'\b(?:article[-_]body|articleBody|artText|article-section__full|full[-_]text[-_]body)\b', markers, re.I):
            self.full_text = True
        if tag in ('a', 'button'):
            self.current = {'href': values.get('data-download-url') or values.get('data-href') or values.get('href', ''),
                            'label': values.get('aria-label', '')}

    def handle_data(self, data):
        if self.current:
            self.current['label'] += data
        if self.structured is not None:
            self.structured += data

    def handle_endtag(self, tag):
        if tag == 'script' and self.structured is not None:
            try:
                self.add_supplement_data(json.loads(self.structured))
            except (ValueError, RecursionError):
                pass
            self.structured = None
        if tag in ('a', 'button') and self.current:
            if self.current['href'] and not self.current['href'].startswith('#'):
                self.links.append(self.current)
            elif PUBLISHER_LINK.search(self.current['label']):
                self.dynamic_supplement = True
            self.current = None


def _xml_article(raw):
    if b'<!ENTITY' in raw.upper():
        raise ValueError('XML包含不支持的实体')
    root = ET.fromstring(raw)
    if root.tag.rsplit('}', 1)[-1] == 'pmc-articleset':
        articles = root.findall('./{*}article')
        if len(articles) != 1:
            raise ValueError('PMC articleset 须含唯一的文章直接子节点')
        return articles[0]
    if root.tag.rsplit('}', 1)[-1] != 'article':
        raise ValueError('返回内容不是文章XML')
    return root


def _xml_items(raw, record, pmcid):
    return _article_items(_xml_article(raw), record, pmcid)


def _article_items(root, record, pmcid):
    local = lambda tag: tag.rsplit('}', 1)[-1]
    ids = {}
    for node in root.iter():
        if local(node.tag) == 'article-id':
            ids[node.get('pub-id-type')] = ''.join(node.itertext()).strip()
    xml_pmc = ids.get('pmcid') or ids.get('pmc') or ''
    if xml_pmc.removeprefix('PMC') != pmcid.removeprefix('PMC'):
        raise ValueError('文章XML的PMCID不匹配')
    if record.get('pmid') and ids.get('pmid') and str(record['pmid']) != ids['pmid']:
        raise ValueError('文章XML的PMID不匹配')
    if doi_key(record.get('doi')) and ids.get('doi') and doi_key(record['doi']) != doi_key(ids['doi']):
        raise ValueError('文章XML的DOI不匹配')
    found = []
    for node in root.iter():
        if local(node.tag) not in ('supplementary-material', 'inline-supplementary-material'):
            continue
        label = ' '.join(''.join(node.itertext()).split())[:240]
        hrefs = list(dict.fromkeys(value for sub in node.iter() for key, value in sub.attrib.items()
                                   if local(key) == 'href' and value))
        for href in hrefs:
            name = Path(urllib.parse.unquote(urllib.parse.urlsplit(href).path).replace('\\', '/')).name
            if not name:
                continue
            found.append({'name': name, 'label': label or name, 'href': href,
                          'locator': node.get('id', ''), 'source': 'Europe PMC文章XML'})
        if not hrefs:
            found.append({'name': 'inline-' + (node.get('id') or str(len(found)+1)),
                          'label': label or '文章内嵌补充材料', 'href': '',
                          'locator': node.get('id', ''), 'source': 'Europe PMC文章XML内嵌附件'})
    return found


def epmc_failure(stage, error, started, url=""):
    """Keep timing and exception types without exposing remote response or exception text."""
    cause = error.reason if isinstance(error, urllib.error.URLError) else error
    kind = type(cause).__name__ if isinstance(cause, BaseException) else type(error).__name__
    status = error.code if isinstance(error, urllib.error.HTTPError) else None
    return {'name': 'Europe PMC元数据' if stage == 'metadata' else 'Europe PMC全文XML',
            'status': 'no_full_text_xml' if stage == 'xml' and status in (404, 410) else 'unavailable',
            'stage': stage, 'checked_at': now(), 'url': url, 'exception_type': kind,
            'http_status': status, 'elapsed_ms': round((monotonic() - started) * 1000)}


def europe_pmc_references(record, sources):
    """Return the matched PMCID (None on no match), references, and package URL."""
    doi = doi_key(record.get('doi'))
    pmid = str(record.get('pmid') or '').strip()
    if not doi and not pmid.isdigit():
        sources.append({'name': 'Europe PMC元数据', 'stage': 'metadata', 'status': 'identifier_missing', 'checked_at': now()})
        return None, [], ''
    query = 'DOI:"' + doi + '"' if doi else 'EXT_ID:' + pmid + ' AND SRC:MED'
    base = 'https://www.ebi.ac.uk/europepmc/webservices/rest/'
    url = base + 'search?' + urllib.parse.urlencode(
        {'query': query, 'format': 'json', 'resultType': 'core', 'pageSize': 5})
    started = monotonic()
    try:
        result = json.loads(_fetch(url, 2 * 1024 * 1024))
        rows = result.get('resultList', {}).get('result', [])
        matches = [r for r in rows if (not doi or doi_key(r.get('doi')) == doi)
                   and (not pmid.isdigit() or not r.get('id') or str(r.get('id')) == pmid)]
    except Exception as error:
        sources.append(epmc_failure('metadata', error, started, url))
        raise
    elapsed = round((monotonic() - started) * 1000)
    if len(matches) != 1:
        sources.append({'name': 'Europe PMC元数据', 'stage': 'metadata', 'status': 'no_unique_match',
                        'url': url, 'checked_at': now(), 'elapsed_ms': elapsed})
        return None, [], ''
    row = matches[0]
    pmcid = str(row.get('pmcid') or '')
    publisher_urls = [item['url'] for item in ((row.get('fullTextUrlList') or {}).get('fullTextUrl') or [])
                      if isinstance(item, dict) and isinstance(item.get('url'), str)
                      and str(item.get('site', '')).casefold() in ('publisher', 'doi')
                      and str(item.get('documentStyle', '')).casefold() == 'html']
    sources.append({'name': 'Europe PMC元数据', 'stage': 'metadata', 'status': 'matched', 'url': url,
                    'checked_at': now(), 'elapsed_ms': elapsed, 'has_suppl_flag': str(row.get('hasSuppl') or ''),
                    'publisher_urls': publisher_urls})
    if not re.fullmatch(r'PMC\d+', pmcid):
        sources.append({'name': 'Europe PMC全文XML', 'stage': 'xml', 'status': 'no_full_text_xml', 'checked_at': now()})
        return '', [], ''
    xml_url = base + pmcid + '/fullTextXML'
    started = monotonic()
    try:
        refs = _xml_items(_fetch(xml_url), record, pmcid)
    except Exception as error:
        sources.append(epmc_failure('xml', error, started, xml_url))
        return pmcid, [], ''
    sources.append({'name': 'Europe PMC全文XML', 'stage': 'xml', 'status': 'checked', 'url': xml_url,
                    'checked_at': now(), 'elapsed_ms': round((monotonic() - started) * 1000), 'reference_count': len(refs)})
    page = article_links(record, pmcid)['pmc']
    for ref in refs:
        ref['page'] = page
        ref['file_url'] = page + 'bin/' + urllib.parse.quote(ref['name']) if ref['href'] else ''
    return pmcid, refs, base + pmcid + '/supplementaryFiles' if refs else ''


def europe_pmc_package(url, names, max_file):
    """Yield (name, bytes, error) for each requested member, one file at a time."""
    raw = _fetch(url, MAX_PACKAGE)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        members = [member for member in archive.infolist() if not member.is_dir()]
        if len(members) > 200:
            raise ValueError('附件包文件数超过限制')
        by_name = {Path(member.filename.replace('\\', '/')).name.casefold(): member for member in members}
        for name in names:
            member = by_name.get(name.casefold())
            if not member:
                yield name, None, '开放附件包未返回此文件，请使用附件网页核查'
            elif member.file_size > max_file:
                yield name, None, '附件超过500MB'
            else:
                with archive.open(member) as handle:
                    content = handle.read(max_file + 1)
                yield name, content, ''


def publisher_failure(error, url, name='出版社页面'):
    status = getattr(error, 'code', None)
    reason = getattr(error, 'reason', error)
    if status in (401, 403, 429):
        detail = f'自动读取受限（HTTP {status}）'
    elif status:
        detail = f'网页请求失败（HTTP {status}）'
    elif isinstance(reason, TimeoutError):
        detail = '网页请求超时'
    elif isinstance(error, ValueError):
        detail = str(error)
    else:
        detail = '网络请求失败'
    return {'name': name, 'stage': 'publisher', 'status': 'unavailable',
            'url': getattr(error, 'url', None) or url, 'checked_at': now(),
            'exception_type': type(reason).__name__, 'http_status': status, 'detail': detail}


def publisher_landing(record, sources, previous_url=None):
    verify_article = previous_url is not None
    metadata = next((p for p in sources if p.get('stage') == 'metadata' and p.get('status') == 'matched'), {})
    doi_url = article_links(record)['publisher']
    candidates = [previous_url, record.get('publisher_url'), *metadata.get('publisher_urls', [])] if verify_article else []
    # Reserve a place for the DOI even when metadata lists several alternative URLs.
    urls = []
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate:
            continue
        try:
            url = _publisher_https(candidate)
            if url != doi_url and url not in urls and _public_https(url):
                urls.append(url)
        except ValueError:
            continue
        if len(urls) == 2:
            break
    candidates = urls
    candidates.extend([doi_url] if doi_url and doi_url not in candidates else [])
    if not candidates:
        sources.append({'name': '出版社页面', 'stage': 'publisher', 'status': 'identifier_missing',
                        'checked_at': now(), 'detail': '缺少 DOI 或可用出版社链接'})
    for landing in candidates:
        page_url = landing
        try:
            page_url, kind, raw = _fetch_public(landing, 3 * 1024 * 1024)
            if 'html' not in kind.casefold() and b'<html' not in raw[:1000].lower():
                raise ValueError('出版社入口未返回 HTML 页面')
            if verify_article:
                parser = _Anchors()
                parser.feed(raw.decode('utf-8', errors='replace'))
                base_title = re.sub(r'\W+', '', str(record.get('title') or '').casefold())
                page_title = re.sub(r'\W+', '', (parser.meta.get('citation_title') or parser.meta.get('og:title') or '').casefold())
                page_doi = doi_key(parser.meta.get('citation_doi') or parser.meta.get('dc.identifier'))
                doi = doi_key(record.get('doi'))
                path = urllib.parse.unquote(urllib.parse.urlsplit(page_url).path).casefold().rstrip('/')
                match = (bool(doi) and (page_doi == doi or (not page_doi and path.endswith('/' + doi)))) or (
                    not (doi and page_doi) and bool(base_title) and base_title == page_title)
                if not match:
                    raise ValueError('已打开网页，但未能核对文章 DOI 或题名，可能是登录、验证或其他页面')
            return page_url, raw
        except (OSError, ValueError) as error:
            sources.append(publisher_failure(error, page_url))
    return None


def publisher_links(page_url, raw, sources, receive_dynamic, *, formats, max_file, verify_negative=False):
    """Find direct links and hand off any dynamic files already downloaded."""
    visited = {page_url}
    pages = [(page_url, raw)]
    direct_links = []
    full_article = False
    incomplete = False
    for page_index in range(3):
        if page_index >= len(pages):
            break
        current_url, html = pages[page_index]
        parser = _Anchors()
        parser.feed(html.decode('utf-8', errors='replace'))
        if page_index == 0:
            path = urllib.parse.urlsplit(page_url).path.casefold()
            full_article = parser.full_text and not re.search(r'/(?:abs|abstract)(?:/|$)', path)
        incomplete |= parser.dynamic_supplement
        for anchor in parser.links:
            href = _publisher_https(urllib.parse.urljoin(current_url, anchor['href']))
            if not _public_https(href):
                incomplete |= bool(PUBLISHER_LINK.search(anchor['label']))
                continue
            label = ' '.join(anchor['label'].split())[:240]
            if not PUBLISHER_LINK.search(label + ' ' + href):
                continue
            name = Path(urllib.parse.unquote(urllib.parse.urlsplit(href).path)).name
            if Path(name).suffix.lower() in formats:
                direct_links.append((name, label, current_url, href))
            elif href not in visited:
                if verify_negative and len(visited) >= 3:
                    incomplete = True
                    continue
                visited.add(href)
                try:
                    next_url, next_kind, next_raw = _fetch_public(href, min(max_file, 3 * 1024 * 1024) if verify_negative else max_file)
                    if (page_index == 0 and len(pages) < 3 and
                            ('html' in next_kind.casefold() or b'<html' in next_raw[:1000].lower())):
                        pages.append((next_url, next_raw))
                    else:
                        extension = ('.pdf' if next_raw.startswith(b'%PDF-') else
                                     '.zip' if next_raw.startswith(b'PK') else
                                     '.csv' if 'csv' in next_kind.casefold() else
                                     '.txt' if 'text/plain' in next_kind.casefold() else '')
                        if extension:
                            basename = re.sub(r'[^A-Za-z0-9._-]+', '_', label or name).strip('_')[:90]
                            filename = (basename or 'supplement') + extension
                            receive_dynamic(filename, label, current_url, href, next_url, next_raw)
                            direct_links.append((filename, label, current_url, href))
                        else:
                            incomplete = True
                except Exception as error:
                    incomplete = True
                    if verify_negative:
                        sources.append(publisher_failure(error, href, '出版社补充材料页'))
                    else:
                        sources.append({'name': '出版社补充材料页', 'status': 'manual_open',
                                        'url': href, 'checked_at': now(), 'error': str(error)[:2000]})
        if page_index == 0 and len(pages) > 1:
            sources.append({'name': '出版社补充材料页', 'status': 'checked',
                            'url': pages[1][0], 'checked_at': now()})
    status = 'links_found' if direct_links else 'no_file_links_seen'
    probe = {'name': '出版社页面', 'status': status, 'url': page_url,
             'checked_at': now(), 'reference_count': len(direct_links)}
    if verify_negative:
        probe['stage'] = 'publisher'
        if not direct_links and (not full_article or incomplete):
            probe.update(status='attachment_area_unverified', detail=(
                '已打开文章页，但附件入口需要动态加载或无法读取' if incomplete
                else '已打开文章页，但未能确认全文附件区（可能仅提供摘要）'))
    sources.append(probe)
    return direct_links


def fetch_publisher_attachment(url, max_file):
    final_url, kind, blob = _fetch_public(url, max_file)
    if 'html' in kind.casefold():
        raise ValueError('下载返回网页而非附件')
    return final_url, blob


def fetch_scansci_attachments(record, output, pause, session, progress):
    try:
        return download_adapters.scansci_supplementary(
            {**record, '_si_session': session, '_si_progress': progress}, output, pause)
    except (OSError, ValueError, RuntimeError) as error:
        return {'status': 'failed', 'files': [], 'message': str(error)[:2000]}
