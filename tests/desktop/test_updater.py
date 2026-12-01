"""Tests for in-app HTTPS update check, SHA-256/Authenticode verification, task guard, and workspace preservation."""
import hashlib
import json
import os
import threading
from types import SimpleNamespace

import httpx
import pytest

from literature_screen import updater
from literature_screen.desktop_server import DesktopAPI
from literature_screen.projects import ProjectRegistry
from literature_screen.version import APP_VERSION
from literature_screen.workspace import DesktopWorkspace


def make_feed_transport(manifest, installer_bytes=b"MZ-synthetic-installer", *, manifest_status=200, download_status=200):
    def handler(request):
        if request.url.path.endswith("/latest.json"):
            if manifest_status != 200:
                return httpx.Response(manifest_status, text="unavailable")
            return httpx.Response(200, json=manifest)
        if request.url.path.endswith(".exe"):
            if download_status != 200:
                return httpx.Response(download_status, text="download error")
            return httpx.Response(200, content=installer_bytes)
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def manifest_for(version, installer_bytes, *, sha_override=None, url="https://releases.example.org/Literature-Screen-Setup.exe"):
    return {
        "application": "Literature-Screen",
        "version": version,
        "published_at": "2026-12-01T12:00:00+08:00",
        "notes": "修复补充材料判断与正文体检体验",
        "installer": {
            "filename": f"Literature-Screen-Setup-{version}.exe",
            "url": url,
            "sha256": sha_override or hashlib.sha256(installer_bytes).hexdigest(),
            "size": len(installer_bytes),
        },
    }


def make_desktop(tmp_path, transport=None, *, verifier=None, launcher=None, shutdown=None):
    ws = DesktopWorkspace(tmp_path / "ptr" / "pointer.json")
    ws.onboard({"workspace_dir": str(tmp_path / "workspace")})
    api = DesktopAPI(ws, transport=transport, update_verifier=verifier, update_launcher=launcher, shutdown_callback=shutdown)
    return ws, api


def test_update_check_up_to_date_and_https_required(tmp_path):
    blob = b"MZ-current-installer"
    feed = manifest_for(APP_VERSION, blob)
    ws, api = make_desktop(tmp_path, make_feed_transport(feed, blob))
    ws.save({"update_feed_url": "https://releases.example.org/latest.json"})
    boot = api.dispatch("GET", "app/bootstrap", {})
    assert boot["app_version"] == APP_VERSION
    result = api.dispatch("POST", "app/update/check", {})
    assert result["status"] == "up_to_date" and result["latest_version"] == APP_VERSION
    assert result["install_mode"] == "signed"
    with pytest.raises(ValueError, match="已是最新"):
        api.dispatch("POST", "app/update/install", {"confirmed": True})
    with pytest.raises(ValueError, match="HTTPS"):
        ws.save({"update_feed_url": "http://releases.example.org/latest.json"})


def test_manual_update_links_to_versioned_release_without_downloading(tmp_path):
    blob = b"MZ-manual-installer"
    manifest = {**manifest_for("9.9.9", blob), "install_mode": "manual"}
    manifest["release_url"] = "https://unrelated.example.org/offer"

    def feed_only(request):
        assert request.url.path == "/latest.json"
        return httpx.Response(200, json=manifest)

    ws, api = make_desktop(tmp_path, httpx.MockTransport(feed_only))
    ws.save({"update_feed_url": "https://releases.example.org/latest.json"})
    result = api.dispatch("POST", "app/update/check", {})
    assert result["status"] == "available"
    assert result["install_mode"] == "manual"
    assert result["release_url"] == "https://github.com/cHEn525s/Literature-Screen/releases/tag/v9.9.9"
    with pytest.raises(ValueError, match="手动安装"):
        api.dispatch("POST", "app/update/install", {"confirmed": True})
    assert not (ws.root / ".updates").exists()


def test_update_download_sha_and_real_authenticode_reject_unsigned(tmp_path):
    blob = b"MZ-unsigned-installer-bytes"
    # 1. SHA mismatch rejected and .part cleaned up
    bad_sha = manifest_for("9.9.9", blob, sha_override="0" * 64)
    ws, api = make_desktop(tmp_path / "a", make_feed_transport(bad_sha, blob))
    ws.save({"update_feed_url": "https://releases.example.org/latest.json"})
    with pytest.raises(ValueError, match="SHA-256"):
        api.dispatch("POST", "app/update/install", {"confirmed": True})
    assert not list((tmp_path / "a" / "workspace" / ".updates" / "9.9.9").iterdir())

    # 2. HTTP download failure rejected cleanly
    ok_sha = manifest_for("9.9.9", blob)
    ws2, api2 = make_desktop(tmp_path / "b", make_feed_transport(ok_sha, blob, download_status=503))
    ws2.save({"update_feed_url": "https://releases.example.org/latest.json"})
    with pytest.raises(ValueError, match="下载失败"):
        api2.dispatch("POST", "app/update/install", {"confirmed": True})

    # 3. Real Windows Get-AuthenticodeSignature rejects an unsigned .exe
    ws3, api3 = make_desktop(tmp_path / "c", make_feed_transport(ok_sha, blob))
    ws3.save({"update_feed_url": "https://releases.example.org/latest.json"})
    with pytest.raises(ValueError, match="发布者签名校验未通过"):
        api3.dispatch("POST", "app/update/install", {"confirmed": True})
    assert not (tmp_path / "c" / "workspace" / ".updates" / "9.9.9" / "Literature-Screen-Setup-9.9.9.exe").exists()


def test_release_redirects_remain_https(tmp_path):
    blob = b"MZ-redirected-installer"
    base = "https://github.com/example/repo/releases"
    feed_url = base + "/latest/download/latest.json"
    setup_url = base + "/download/v9.9.9/Literature-Screen-Setup-9.9.9.exe"
    manifest = manifest_for("9.9.9", blob, url=setup_url)
    manifest_asset = "https://release-assets.githubusercontent.com/assets/manifest"
    setup_asset = "https://release-assets.githubusercontent.com/assets/installer"
    requests = []

    def route(request):
        url = str(request.url)
        requests.append(url)
        redirects = {
            feed_url: "../../download/v9.9.9/latest.json",
            base + "/download/v9.9.9/latest.json": manifest_asset,
            setup_url: setup_asset,
            base + "/insecure": "http://127.0.0.1/not-an-https-asset",
            base + "/loop": base + "/loop",
        }
        if url in redirects:
            return httpx.Response(302, headers={"Location": redirects[url]})
        if url == manifest_asset:
            return httpx.Response(200, json=manifest)
        if url == setup_asset:
            return httpx.Response(200, content=blob)
        raise AssertionError(f"Unexpected request: {url}")

    transport = httpx.MockTransport(route)
    info = updater.check_update(feed_url, transport=transport)
    result = updater.download_installer(
        info["installer"], tmp_path, transport=transport, verifier=lambda *args, **kwargs: {"valid": True},
    )
    assert result["path"].read_bytes() == blob
    assert requests[-2:] == [setup_url, setup_asset]
    with pytest.raises(ValueError, match="HTTPS"):
        updater.check_update(base + "/insecure", transport=transport)
    with pytest.raises(ValueError, match="HTTPS"):
        updater.download_installer({**info["installer"], "url": base + "/insecure"}, tmp_path, transport=transport)
    with pytest.raises(ValueError, match="重定向次数过多"):
        updater.check_update(base + "/loop", transport=transport)
    assert not any(url.startswith("http:") for url in requests)


def test_authenticode_requires_exact_configured_publisher(monkeypatch, tmp_path):
    path = tmp_path / "setup.exe"
    certificate = {"Status": "Valid", "Subject": "CN=实验室发布, O=Example Lab", "Thumbprint": "A1B2"}
    monkeypatch.setattr(updater.subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout=json.dumps(certificate, ensure_ascii=False),
    ))
    assert updater.verify_authenticode(path, expected_publisher=certificate["Subject"])["valid"]
    assert updater.verify_authenticode(path, expected_publisher="a1 b2")["valid"]
    with pytest.raises(ValueError, match="尚未配置"):
        updater.verify_authenticode(path)
    with pytest.raises(ValueError, match="发布者与配置不符"):
        updater.verify_authenticode(path, expected_publisher="实验室发布")
    monkeypatch.setattr(updater, "DEFAULT_PUBLISHER", "CN=Official Lab")
    with pytest.raises(ValueError, match="发布者与配置不符"):
        updater.verify_authenticode(path, expected_publisher=certificate["Subject"])


def test_update_blocks_while_tasks_running_then_upgrades_and_preserves_workspace(tmp_path):
    blob = b"MZ-signed-test-installer-v999"
    feed = manifest_for("9.9.9", blob)
    launched = []
    closed = threading.Event()

    def ok_verifier(path, *, expected_publisher=""):
        assert path.is_file()
        assert expected_publisher == "CN=Lab Release"
        return {"valid": True, "status": "Valid", "subject": "CN=Lab Release", "thumbprint": "ABCDEF"}

    ws, api = make_desktop(
        tmp_path, make_feed_transport(feed, blob),
        verifier=ok_verifier, launcher=launched.append, shutdown=closed.set,
    )
    ws.save({"update_feed_url": "https://releases.example.org/latest.json", "update_publisher": "CN=Lab Release", "theme": "dark"})
    # Create a real project, import a record & save a decision to prove upgrade preserves workspace
    created = api.dispatch("POST", "projects", {"name": "升级前批次", "template": "lung-rct-v1"})
    pid = created["active_project"]
    prj = api.project_api.registry().workspace(pid)
    check = api.dispatch("POST", "app/update/check", {})
    assert check["status"] == "available" and check["latest_version"] == "9.9.9" and "补充材料" in check["notes"]

    # Active background task blocks installation
    prj.ai_running = True
    try:
        with pytest.raises(ValueError, match="正在运行"):
            api.dispatch("POST", "app/update/install", {"confirmed": True, "version": "9.9.9"})
    finally:
        prj.ai_running = False

    # User-confirmed install downloads, verifies, launches silent installer, and requests graceful exit
    res = api.dispatch("POST", "app/update/install", {"confirmed": True, "version": "9.9.9"})
    assert res["launched"] and res["version"] == "9.9.9" and res["signature"]["valid"]
    assert launched and {"/SILENT", "/NORESTARTAPPLICATIONS", f"/LSUPDATEPID={os.getpid()}"} <= set(launched[0])
    assert closed.wait(timeout=3.0)

    # Relaunched app pointing to the same pointer.json reads all settings and projects intact
    reloaded = DesktopWorkspace(tmp_path / "ptr" / "pointer.json")
    snap = reloaded.snapshot()
    assert snap["initialized"] and snap["settings"]["theme"] == "dark"
    assert snap["settings"]["update_feed_url"] == "https://releases.example.org/latest.json"
    reg = ProjectRegistry(reloaded.root)
    assert any(p["project_id"] == pid and p["name"] == "升级前批次" for p in reg.list())
