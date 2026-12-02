"""Offline, source-bound checks for supplement handoff evidence."""
import hashlib
import ipaddress
import json
import re
import unicodedata
import zipfile
from html.parser import HTMLParser
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

from jsonschema import Draft202012Validator, FormatChecker
from pypdf import PdfReader

from deepseek_screening import pdf_extractor
from deepseek_screening.supplementary_sources import _Anchors, _article_items, _xml_article, PUBLISHER_LINK
from .projects import RESOURCES, file_digest


RULES = json.loads((RESOURCES / "body-clue-rules.json").read_text("utf-8"))
PUBLISHERS = {
    "10.1016": ("elsevier.com", "sciencedirect.com", "thelancet.com", "cell.com"),
    "10.1200": ("ascopubs.org", "asco.org"),
    "10.1093": ("oup.com", "annalsofoncology.org", "sciencedirect.com"), "10.1001": ("jamanetwork.com",),
    "10.1634": ("oup.com",), "10.1080": ("tandfonline.com",), "10.3389": ("frontiersin.org",),
    "10.1097": ("lww.com",), "10.1056": ("nejm.org",),
    "10.1038": ("nature.com", "springer.com"), "10.1186": ("biomedcentral.com", "springer.com"),
    "10.1007": ("springer.com",), "10.1002": ("wiley.com",), "10.1111": ("wiley.com",),
    "10.1158": ("aacrjournals.org",),
}
CDN_RESPONSE = Draft202012Validator(json.loads((RESOURCES/"handoff-v1.schema.json").read_text("utf-8"))["$defs"]["cdnResponse"],
                                     format_checker=FormatChecker())
REPOSITORIES = ("figshare.com", "dryad.org", "datadryad.org", "zenodo.org", "osf.io")
EPMC = ("ebi.ac.uk", "europepmc.org")
EFETCH_HOST = "eutils.ncbi.nlm.nih.gov"


def require(test, message):
    if not test:
        raise ValueError(message)


def unique_json(content):
    def pairs(items):
        result = dict(items)
        require(len(items) == len(result), "JSON 含重复字段。")
        return result
    def invalid(_):
        raise ValueError("JSON 数值无效。")
    return json.loads(content, object_pairs_hook=pairs, parse_constant=invalid)


def public_url(url):
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    require(parsed.scheme == "https" and "." in host and not parsed.username and not parsed.password
            and parsed.port in (None, 443) and not parsed.fragment and not re.search(
                r"webvpn|ezproxy|carsi|shibboleth|(?:^|[.-])(?:vpn|proxy|localhost|local)(?:[.-]|$)", host, re.I)
            and not re.search(r"[\s\\\x00-\x1f]|;jsessionid|/cas/login", unquote(url), re.I),
            "请使用还原并脱敏的公开 HTTPS URL。")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        require(ip.is_global, "入口必须是公开地址。")
    for key, _ in parse_qsl(parsed.query, keep_blank_values=True):
        require(not re.search(r"token|session|signat|credential|auth|cookie|key|ticket|saml|x-amz|^sig$|^code$", key, re.I),
                "URL 含认证或会话参数。")
    return host


def site(url, domains):
    host = public_url(url)
    return any(host == d or host.endswith("." + d) for d in domains)


def norm(key, value):
    text = unicodedata.normalize("NFKC", str(value or "")).strip().casefold()
    if key == "doi":
        return re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", text)
    return re.sub(r"[\W_]+", "", text) if key == "title" else text


def identity(base, observation):
    shared = [key for key in ("doi", "pmid", "pmcid") if base.get(key) and observation.get(key)]
    require(all(norm(k, base[k]) == norm(k, observation[k]) for k in shared), "文章标识冲突。")
    require(shared or (base.get("title") and observation.get("title")
                       and norm("title", base["title"]) == norm("title", observation["title"])), "缺少可核对的文章身份。")


def publisher_site(base, url):
    allowed = PUBLISHERS.get(norm("doi", base.get("doi")).partition("/")[0], ())
    if not base.get("doi"):
        allowed = tuple(d for group in PUBLISHERS.values() for d in group)
    if base.get("publisher_url"):
        allowed = (*allowed, public_url(base["publisher_url"]))
    require(site(url, allowed), "出版社来源尚未与该文献核对。")


class ArticleDOM(_Anchors):
    """Read the retained supplement section, including controls and negative text."""
    def __init__(self):
        super().__init__()
        self.stack = []
        self.section_text = []
        self.section_links = []
        self.incomplete = False
        self.has_area = False
        self.reading_title = False
        self.title_text = []
        self.empty_inventory = False

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        self.reading_title |= tag == "title"
        a = dict(attrs)
        marker = " ".join(str(a.get(k) or "") for k in ("class", "id", "aria-label", "data-testid"))
        area = bool(re.search(r"supplement|supporting[-_ ]information|additional[-_ ]files", marker, re.I))
        inside = area or (self.stack and self.stack[-1][1])
        self.has_area |= area
        if inside:
            if (tag in ("iframe","button") or (tag == "details" and "open" not in a)
                    or a.get("role") == "button" or a.get("aria-expanded") == "false"
                    or any(k in a for k in ("data-src","aria-busy","data-lazy","data-endpoint"))
                    or ("hidden" in a and tag != "input")):
                self.incomplete = True
            if tag == "a" and (a.get("href") or a.get("data-href")):
                self.section_links.append(a.get("href") or a["data-href"])
        if (tag in ("iframe","button") or a.get("role") == "button") and PUBLISHER_LINK.search(marker):
            self.incomplete = True
        if tag not in ("area","base","br","col","embed","hr","img","input","link","meta","param","source","track","wbr"):
            self.stack.append((tag, bool(inside)))

    def handle_data(self, data):
        super().handle_data(data)
        if self.reading_title:
            self.title_text.append(data)
        if self.stack and self.stack[-1][1] and self.structured is None:
            self.section_text.append(data)

    def handle_endtag(self, tag):
        if tag == "title":
            self.reading_title = False
        if tag == "script" and self.structured is not None:
            try:
                payload = unique_json(self.structured)
                nodes = payload if isinstance(payload,list) else [payload]
                for node in nodes:
                    if isinstance(node,dict) and node.get("@type") in ("ScholarlyArticle","MedicalScholarlyArticle"):
                        doi = str(node.get("identifier",""))
                        if doi and norm("doi",doi) == norm("doi",self.article()["doi"]) and node.get("supplementaryMaterial") == []:
                            self.empty_inventory = True
            except ValueError:
                self.incomplete = True
        super().handle_endtag(tag)
        for i in range(len(self.stack)-1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def article(self):
        return {"doi": self.meta.get("citation_doi") or self.meta.get("dc.identifier"),
                "title": self.meta.get("citation_title") or self.meta.get("og:title") or self.meta.get("dc.title") or "".join(self.title_text)}


def dom(raw):
    result = ArticleDOM()
    result.feed(raw.decode("utf-8"))
    result.close()
    return result


def json_identity(item):
    return {key: item.get(key) for key in ("doi", "title", "pmid", "pmcid")}


def epmc_metadata(base, raw):
    payload = unique_json(raw)
    rows = payload["resultList"]["result"]
    matches = []
    for item in rows:
        observed = {**json_identity(item), "pmid": item.get("pmid") or (item.get("id") if item.get("source") == "MED" else "")}
        try:
            identity(base, observed)
        except ValueError:
            continue
        matches.append(item)
    require(len(matches) == 1 and int(payload.get("hitCount",len(rows))) <= len(rows), "EPMC 元数据未唯一匹配或未完整返回。")
    return matches[0]


def checked_body(ws, base, probe, scratch):
    f = probe["facts"]
    sha = base.get("pdf_sha256")
    require(sha and f["pdf_sha256"] == sha, "正文指纹已变化。")
    pdf = ws.reader.source(sha)
    require(file_digest(pdf) == sha, "正文对象指纹不符。")
    rules = RULES["versions"][f["clue_rules_version"]]
    if probe["outcome"] == "found" and f["locator"].startswith("pdf_uri:"):
        page = PdfReader(pdf).pages[f["page"]-1]
        annots = page.get("/Annots")
        uris = []
        for note in annots.get_object() if annots else ():
            action = note.get_object().get("/A")
            if action:
                uris.append(action.get_object().get("/URI"))
        uri = f["locator"].removeprefix("pdf_uri:")
        require(uri in uris and uri == f["quote"] and public_url(uri), "PDF 注释 URI 无法定位。")
        return
    cache = None
    for config in (pdf_extractor.recovery_config(),pdf_extractor.extractor_config()):
        cached = ws.project/"screening/cache/text"/sha/pdf_extractor.digest(config)/"pages.json"
        if cached.is_file():
            cache = pdf_extractor.validate_cache(json.loads(cached.read_text("utf-8-sig")),sha)
            break
    if cache is None:
        cache = pdf_extractor.extract(pdf, sha, scratch)
    pages = cache["pages"]
    if probe["outcome"] == "found":
        require(f["locator"] == "page_text" and f["quote"] in pages[f["page"]-1]["text"]
                and any(re.search(r, f["quote"]) for r in rules), "正文引文无法在指定页复核。")
    else:
        vector = "".join(f"{p['pdf_page']}\t{p['text_sha256']}\n" for p in pages)
        require(not cache["blocked"] and base.get("ai_eligible", base.get("body_status") == "ready")
                and len(pages) == f["scanned_pages"] == f["page_count"]
                and hashlib.sha256(vector.encode()).hexdigest() == f["text_digest"]
                and not any(re.search(r, p["text"]) for p in pages for r in rules), "正文覆盖或复扫结果不一致。")


def article_xml(raw, base, pmcid, corroborated=False):
    root = _xml_article(raw)
    items = _article_items(root,base,pmcid)
    meta = root.find("./{*}front/{*}article-meta")
    require(meta is not None, "XML 缺少文章自身元数据。")
    ids = {n.get("pub-id-type"):n.text for n in meta.findall("{*}article-id")}
    own_pmc = ids.get("pmcid") or ids.get("pmc") or ""
    require(own_pmc.removeprefix("PMC") == pmcid.removeprefix("PMC"),"XML 本篇文章的 PMCID 不符。")
    if not corroborated or any(base.get(k) and ids.get(k) for k in ("doi","pmid")):
        identity(base,{**ids,"pmcid":pmcid})
    return items


def verify(ws, base, p, evidence, files, probes, scratch):
    method, outcome, facts = p["method"], p["outcome"], p["facts"]
    route = p.get("route", {})
    for key in ("request_url", "final_url"):
        if key in route:
            public_url(route[key])
    if outcome == "unknown":
        return {}
    if method == "body_scan":
        checked_body(ws, base, p, scratch)
        return {}
    identity(base, facts["matched"])
    final = route["final_url"]
    material = [evidence[a["sha256"]] for a in p["evidence"]]
    raw = material[0].read_bytes() if method != "epmc_package" else b""
    if p["channel"] == "epmc":
        is_efetch = method == "epmc_xml" and urlsplit(final).hostname == EFETCH_HOST
        require(is_efetch or site(final, EPMC), "EPMC 来源域名不符。")
    elif p["channel"] == "repository":
        require(site(final, REPOSITORIES), "仓储来源域名尚未支持。")
    elif method != "publisher_cdn":
        publisher_site(base, final)
    if method == "epmc_metadata":
        require(urlsplit(final).path.rstrip("/").endswith("/search"),"EPMC 元数据端点不符。")
        item = epmc_metadata(base, raw)
        flag = str(item.get("hasSuppl") or "unknown")
        require(flag == facts.get("has_suppl_flag", "Y"), "EPMC 附件标志不一致。")
        return {"pmcid": item.get("pmcid", ""), "flag": flag}
    if method == "epmc_xml":
        pmcid = facts.get("pmcid") or facts["matched"].get("pmcid")
        if is_efetch:
            require(re.fullmatch(r"PMC[0-9]+", pmcid or "") and
                    facts["matched"].get("pmcid", pmcid) == pmcid, "EFetch 探针 PMCID 缺失或不一致。")
            expected = [("db", "pmc"), ("id", pmcid), ("retmode", "xml")]
            for key in ("request_url", "final_url"):
                endpoint = urlsplit(route[key])
                require(endpoint.hostname == EFETCH_HOST and endpoint.path == "/entrez/eutils/efetch.fcgi"
                        and sorted(parse_qsl(endpoint.query, keep_blank_values=True, strict_parsing=True)) == expected,
                        "EFetch 端点、查询参数或 PMCID 不符。")
        else:
            if not pmcid:
                pmcid = next(iter(re.findall(r"/(PMC\d+)/fullTextXML",final)), "")
            require(pmcid and urlsplit(final).path.endswith("/"+pmcid+"/fullTextXML"), "XML 地址与 PMCID 不符。")
        items = article_xml(raw,base,pmcid,corroborated=outcome=="miss")
        if outcome == "miss":
            meta = probes.get(facts["metadata_probe_id"], {})
            require(meta.get("method") == "epmc_metadata" and meta["outcome"] in ("matched","miss")
                    and epmc_metadata(base,evidence[meta["evidence"][0]["sha256"]].read_bytes()).get("pmcid") == pmcid
                    and meta["facts"].get("has_suppl_flag") != "Y" and not items, "XML 阴性缺少匹配元数据或存在阳性。")
        else:
            require(any(facts["locator"] in (i["name"], i["href"], i["locator"]) for i in items), "XML 无对应附件。")
        return {"pmcid": pmcid}
    if method == "epmc_package":
        pmc = re.search(r"/(PMC\d+)/supplementaryFiles/?$",urlsplit(final).path)
        require(pmc and len(material) >= 2 and outcome == "found", "EPMC ZIP 需要同篇 XML 与原始归档。")
        items = article_xml(material[1].read_bytes(),base,pmc[1])
        name = facts["locator"]
        require(name in {i["name"] for i in items}, "ZIP 文件未被同篇 XML 引用。")
        with zipfile.ZipFile(material[0]) as archive:
            names = [n for n in archive.namelist() if n.rsplit("/",1)[-1] == name]
            require(len(names) == 1 and archive.getinfo(names[0]).file_size <= 500*1024*1024, "EPMC ZIP 成员不唯一或过大。")
            with archive.open(names[0]) as handle:
                sha = hashlib.file_digest(handle,"sha256").hexdigest()
        if files:
            require(sha in files or p["evidence"][0]["sha256"] in files, "EPMC 文件与 ZIP 成员不符。")
        return {"pmcid":pmc[1],"file_sha256":p["evidence"][0]["sha256"] if p["evidence"][0]["sha256"] in files else sha}
    if method == "publisher_cdn":
        require(route["http_status"] == 200, "CDN 取得原件才可记 found。")
        meta = unique_json(raw)
        require(CDN_RESPONSE.is_valid(meta),"CDN 响应元数据不符合 cdnResponse。")
        pii = meta.get("pii")
        publisher_site(base, meta["identity_url"])
        require(meta["final_url"] == final and meta["request_url"] == route["request_url"]
                and "html" not in meta["content_type"].lower() and meta["file_sha256"] in files
                and facts["locator"] in (final,route["request_url"]) and len(material) >= 2, "CDN 来源链或文件指纹不完整。")
        mapping = material[1].read_bytes()
        if mapping.lstrip().startswith(b"{"):
            article = unique_json(mapping)
            core = article.get("full-text-retrieval-response",{}).get("coredata",article)
            identity(base, {"doi":core.get("prism:doi") or core.get("doi"),"title":core.get("dc:title") or core.get("title")})
            mapped_pii = core.get("pii") or core.get("xocs:pii")
            direct = {a.get("url") for a in core.get("attachments",[]) if isinstance(a,dict)}
        else:
            article = dom(mapping)
            identity(base, article.article())
            mapped_pii = article.meta.get("citation_pii")
            if pii and article.meta.get("og:url") == meta["identity_url"] and pii in urlsplit(meta["identity_url"]).path:
                mapped_pii = pii
            direct = {urljoin(meta["identity_url"],a["href"]) for a in article.links}
        if pii:
            require(mapped_pii == pii and site(final,("els-cdn.com","elsevier.com"))
                    and re.search(r"(?<![A-Za-z0-9])"+re.escape(pii)+r"(?![A-Za-z0-9])",unquote(urlsplit(final).path)),
                    "文章 PII 与 CDN 原件不匹配。")
        else:
            require(route["request_url"] in direct, "原文章证据未指向该公开直链。")
        return {"file_sha256":meta["file_sha256"]}
    if method.endswith("_html"):
        page = dom(raw)
        identity(base, page.article())
        if outcome == "miss":
            basis = facts["identity_basis"]
            require(norm(basis,base.get(basis)) and norm(basis,base.get(basis)) == norm(basis,page.article().get(basis)),
                    "保留的 DOM 与声明的身份核验方式不符。")
        if outcome == "miss":
            words = " ".join(" ".join(page.section_text).split())
            empty = re.fullmatch(r"(?i)(?:(?:supplement(?:ary|al)? (?:material[s]?|information|files?)|supporting information)\s*[:.]?\s*)?(?:none|not applicable|no (?:supplement(?:ary|al)?|additional|supporting) (?:material[s]?|information|files?)(?: (?:are |is )?(?:available|provided))?)[.!]?", words)
            require(page.full_text and ((page.has_area and empty) or page.empty_inventory) and not page.incomplete and not page.section_links
                    and not page.dynamic_supplement and not any(PUBLISHER_LINK.search(x["label"]+" "+x["href"]) for x in page.links)
                    and not re.search(r"/(?:abs|abstract)(?:/|$)",urlsplit(final).path), "精简 DOM 无法证实附件区完整阴性。")
        else:
            require(any(facts["locator"] in (a["href"], a["label"].strip()) for a in page.links), "未找到所引附件入口。")
        return {"links":[urljoin(final,a["href"]) for a in page.links], **({"publisher_url":final} if method == "publisher_html" else {})}
    data = unique_json(raw)
    identity(base, json_identity(data))
    if method == "publisher_api" and outcome == "miss":
        basis = facts["identity_basis"]
        require(norm(basis,base.get(basis)) and norm(basis,base.get(basis)) == norm(basis,data.get(basis)),
                "API 响应与声明的身份核验方式不符。")
        require(re.search(r"/(?:attachments|supplements|supplementary[-_]?materials?)/?$",urlsplit(final).path,re.I),
                "此 API 尚无可复核的完整附件清单剖面。")
    if outcome == "miss":
        require(isinstance(data.get("attachments"), list) and data["attachments"] == []
                and type(data.get("total")) is int and data["total"] == 0 and data.get("complete") is True and not data.get("next"),
                "API 响应未证实完整空清单。")
    else:
        entries = data.get("attachments", [])
        require(any(isinstance(e, dict) and facts["locator"] in (e.get("url"),e.get("id"),e.get("name")) for e in entries),
                "清单中找不到引用项。")
    return {"publisher_url": data["article_url"]} if method == "publisher_api" and data.get("article_url") else {}
