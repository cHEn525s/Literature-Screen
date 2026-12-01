"""Synthetic publisher, EPMC and model responses. Production parsers handle the bytes."""
import io
import json
import zipfile
from contextlib import contextmanager
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from deepseek_screening import supplementary_sources as sources

RESULT = "Synthetic outcome table reports the measured response by randomized group."
PROTOCOL = "Synthetic protocol describes planned methods without any observed participant results."
PUBLISHER = "https://fixtures.example"


def zipped(members):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, value in members:
            archive.writestr(name, value)
    return stream.getvalue()


@contextmanager
def archives_online():
    def epmc(url, limit=0):
        if "/search?" in url:
            query = parse_qs(urlsplit(url).query)["query"][0].strip('"').split('"')[-1]
            rows = [{"doi":query, "pmcid":"PMC1001", "hasSuppl":"Y"}] if query.endswith(".1") else []
            return json.dumps({"resultList":{"result":rows}}).encode()
        if url.endswith("/fullTextXML"):
            return (b'<article><article-id pub-id-type="pmcid">PMC1001</article-id>'
                    b'<supplementary-material id="T1"><media href="outcome.csv"/></supplementary-material></article>')
        assert url.endswith("/supplementaryFiles")
        return zipped([("folder/outcome.csv", RESULT), ("unrelated.png", "excluded from XML references")])

    def publisher(url, limit):
        if url.startswith("https://doi.org/"):
            if not url.endswith(".1"):
                raise OSError("fixture unavailable")
            return PUBLISHER + "/article.1", "text/html", (
                b'<html><meta name="citation_doi" content="' + url.removeprefix("https://doi.org/").encode() +
                b'"><article id="article-body"><a href="/supplement-protocol.txt">Supplementary protocol</a></article></html>')
        if url == PUBLISHER + "/article.1":
            raise OSError("fixture unavailable")
        assert url == PUBLISHER + "/supplement-protocol.txt"
        return url, "text/plain", PROTOCOL.encode()

    with patch.object(sources, "_fetch", epmc), patch.object(sources, "_fetch_public", publisher):
        yield


def model_response(request):
    f, = json.loads(request["messages"][1]["content"])["files"]
    section = f["sections"][0]
    result = {"item_id":f["item_id"], "classification":"non_result" if PROTOCOL in section["text"] else "results",
              "reason":"依据合成附件原文", "location":section["location"], "quote":section["text"][:96]}
    return {"choices":[{"finish_reason":"stop","message":{"content":json.dumps({"items":[result]})}}],
            "usage":{"prompt_tokens":200,"completion_tokens":50}}

