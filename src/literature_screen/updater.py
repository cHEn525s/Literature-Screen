"""Check for HTTPS updates and hand off signed installers to Windows."""
import hashlib
import json
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from deepseek_screening.common import now
from .version import APP_VERSION, DEFAULT_FEED_URL, DEFAULT_PUBLISHER, GITHUB_RELEASES_URL

MAX_MANIFEST_BYTES = 256 * 1024
MAX_INSTALLER_BYTES = 512 * 1024 * 1024
MAX_REDIRECTS = 5
SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
SAFE_EXE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.exe$")


def parse_version(raw):
    text = str(raw or "").strip().lstrip("vV")
    match = SEMVER_RE.fullmatch(text)
    if not match:
        raise ValueError(f"版本号格式无效：{raw}")
    return tuple(int(part) for part in match.groups())


def validate_url(url):
    text = str(url or "").strip()
    if not text:
        raise ValueError("尚未配置更新发布地址（HTTPS）。请在设置中填写发布清单地址。")
    parts = urlsplit(text)
    if parts.username is not None or parts.password is not None or not parts.hostname:
        raise ValueError("更新地址格式无效。")
    if parts.scheme == "https":
        return text
    raise ValueError("更新地址必须使用 HTTPS。")


@contextmanager
def release_response(url, *, timeout, transport, headers=None):
    with httpx.Client(timeout=timeout, follow_redirects=False, transport=transport) as client:
        for _ in range(MAX_REDIRECTS + 1):
            with client.stream("GET", validate_url(url), headers=headers) as response:
                if response.next_request is None:
                    yield response
                    return
                url = str(response.next_request.url)
        raise ValueError("更新发布地址重定向次数过多。")


def check_update(feed_url="", *, current_version=APP_VERSION, transport=None):
    url = feed_url or DEFAULT_FEED_URL
    headers = {"Accept": "application/json", "User-Agent": f"Literature-Screen/{current_version}"}
    try:
        with release_response(url, timeout=15.0, transport=transport, headers=headers) as response:
            if response.status_code != 200:
                raise ValueError(f"无法获取更新清单（HTTP {response.status_code}）。")
            content = bytearray()
            for chunk in response.iter_bytes(64 * 1024):
                content.extend(chunk)
                if len(content) > MAX_MANIFEST_BYTES:
                    raise ValueError("更新清单体积超过限制。")
            manifest = json.loads(content)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ValueError("更新清单不是有效的 JSON。") from None
    except (httpx.HTTPError, OSError) as exc:
        raise ValueError(f"检查更新失败（{type(exc).__name__}），请检查网络或发布地址。") from None

    if not isinstance(manifest, dict) or manifest.get("application") != "Literature-Screen":
        raise ValueError("更新清单内容无效或不属于 Literature-Screen。")
    remote_version = str(manifest.get("version") or "").strip()
    remote_tuple = parse_version(remote_version)
    current_tuple = parse_version(current_version)
    install_mode = manifest.get("install_mode", "signed")
    if install_mode not in ("signed", "manual"):
        raise ValueError("更新清单的安装方式无效。")
    installer = manifest.get("installer")
    if not isinstance(installer, dict):
        raise ValueError("更新清单缺少安装包信息。")
    filename = str(installer.get("filename") or "").strip()
    if not SAFE_EXE_RE.fullmatch(filename) or Path(filename).is_reserved():
        raise ValueError("更新清单中的安装包文件名无效。")
    download_url = validate_url(installer.get("url"))
    sha256 = str(installer.get("sha256") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise ValueError("更新清单缺少有效的 SHA-256 校验值。")
    size = installer.get("size")
    if size is not None and (type(size) is not int or not 0 < size <= MAX_INSTALLER_BYTES):
        raise ValueError("更新清单中的安装包大小无效。")

    available = remote_tuple > current_tuple
    result = {
        "status": "available" if available else "up_to_date",
        "current_version": current_version,
        "latest_version": remote_version,
        "install_mode": install_mode,
        "published_at": str(manifest.get("published_at") or "").strip(),
        "notes": str(manifest.get("notes") or "").strip(),
        "checked_at": now(),
        "installer": {"filename": filename, "url": download_url, "sha256": sha256, "size": size},
    }
    if install_mode == "manual":
        result["release_url"] = f"{GITHUB_RELEASES_URL}/tag/v{remote_version.lstrip('vV')}"
    return result


def verify_authenticode(path, *, expected_publisher=""):
    """Require a Windows-trusted signature and an exact publisher subject or thumbprint."""
    script = (
        "$ErrorActionPreference = 'Stop'; "
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        "$sig = Get-AuthenticodeSignature -LiteralPath $env:LS_VERIFY_TARGET; "
        "$cert = $sig.SignerCertificate; "
        "[pscustomobject]@{"
        "Status=[string]$sig.Status;"
        "StatusMessage=[string]$sig.StatusMessage;"
        "Subject=if($cert){[string]$cert.Subject}else{''};"
        "Thumbprint=if($cert){[string]$cert.Thumbprint}else{''}"
        "} | ConvertTo-Json -Compress"
    )
    # Windows PowerShell must load its own Security module when launched from PowerShell 7.
    env = {key: value for key, value in os.environ.items() if key.casefold() != "psmodulepath"}
    env["LS_VERIFY_TARGET"] = str(path)
    system_root = env.get("SystemRoot")
    powershell = str(Path(system_root) / "System32/WindowsPowerShell/v1.0/powershell.exe") if system_root else "powershell.exe"
    try:
        proc = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, encoding="utf-8", timeout=30, check=False, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"无法调用系统签名校验工具（{type(exc).__name__}）。") from None
    if proc.returncode != 0 or not proc.stdout.strip():
        raise ValueError("安装包数字签名校验未能执行。")
    try:
        info = json.loads(proc.stdout.strip())
    except json.JSONDecodeError:
        raise ValueError("安装包数字签名校验返回格式异常。") from None
    status = str(info.get("Status") or "")
    if status != "Valid":
        raise ValueError(f"安装包发布者签名校验未通过（{status or 'Unknown'}），已中止安装。")
    publisher = (DEFAULT_PUBLISHER or expected_publisher).strip().casefold()
    if not publisher:
        raise ValueError("尚未配置更新发布者的证书主题或指纹，已中止安装。")
    subject = str(info.get("Subject") or "").strip().casefold()
    thumb = str(info.get("Thumbprint") or "").replace(" ", "").casefold()
    if publisher != subject and publisher.replace(" ", "") != thumb:
        raise ValueError("安装包签名发布者与配置不符，已中止安装。")
    return {"valid": True, "status": status, "subject": info.get("Subject", ""), "thumbprint": info.get("Thumbprint", "")}


def download_installer(installer_info, dest_dir, *, expected_publisher="", transport=None, verifier=None):
    url = validate_url(installer_info.get("url"))
    filename = str(installer_info.get("filename") or "").strip()
    if not SAFE_EXE_RE.fullmatch(filename) or Path(filename).is_reserved():
        raise ValueError("安装包文件名无效。")
    expected_sha = str(installer_info.get("sha256") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
        raise ValueError("缺少有效的安装包 SHA-256 校验值。")

    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    final_path = dest_dir / filename
    with tempfile.TemporaryDirectory(prefix=".update-", dir=dest_dir) as temp:
        temp_path = Path(temp) / filename
        hasher = hashlib.sha256()
        total = 0
        try:
            with release_response(url, timeout=60.0, transport=transport) as response:
                if response.status_code != 200:
                    raise ValueError(f"安装包下载失败（HTTP {response.status_code}）。")
                with temp_path.open("wb") as out:
                    for chunk in response.iter_bytes(262144):
                        total += len(chunk)
                        if total > MAX_INSTALLER_BYTES:
                            raise ValueError("安装包大小超过上限，已取消。")
                        hasher.update(chunk)
                        out.write(chunk)
        except (httpx.HTTPError, OSError) as exc:
            raise ValueError(f"安装包下载中断（{type(exc).__name__}）。") from None
        actual_sha = hasher.hexdigest()
        if actual_sha != expected_sha:
            raise ValueError("安装包 SHA-256 校验不符，文件可能损坏或被篡改，已中止安装。")
        if installer_info.get("size") not in (None, total):
            raise ValueError("安装包大小与发布清单不符，已中止安装。")
        check_sig = verifier or verify_authenticode
        signature = check_sig(temp_path, expected_publisher=expected_publisher)
        os.replace(temp_path, final_path)
        return {"path": final_path, "sha256": actual_sha, "size": total, "signature": signature}


def launch_installer(installer_path, *, runner=None):
    path = Path(installer_path)
    if not path.is_file():
        raise ValueError("已校验的安装包不存在。")
    cmd = [str(path), "/SILENT", "/SP-", "/CLOSEAPPLICATIONS", "/NORESTARTAPPLICATIONS",
           "/NORESTART", f"/LSUPDATEPID={os.getpid()}"]
    if runner is not None:
        runner(cmd)
        return cmd
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        subprocess.Popen(cmd, creationflags=flags, close_fds=True)
    except OSError:
        raise ValueError("无法启动已校验的安装包，请检查 Windows 安装权限后重试。") from None
    return cmd
