param(
    [string]$OutputDir,
    [string]$InnoCompiler = '',
    [switch]$PortableOnly,
    [string]$FeedUrl = '',
    [string]$BaseDownloadUrl = '',
    [string]$SignerThumbprint = '',
    [string]$SignTool = '',
    [string]$TimestampUrl = 'http://timestamp.digicert.com',
    [string]$ReleaseNotes = '',
    [switch]$ManualUpdate
)
$ErrorActionPreference = 'Stop'
$program = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
if (-not $OutputDir) {
    $OutputDir = Join-Path $program ('outputs\desktop-release-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
}
$release = [IO.Path]::GetFullPath($OutputDir)
$name = 'Literature-Screen'
$zipName = 'Literature-Screen-Windows-x64.zip'
$python = Join-Path $program '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw '请先使用项目锁定依赖创建桌面 .venv。' }
$appVersion = & $python -c "import runpy,sys; print(runpy.run_path(sys.argv[1])['APP_VERSION'])" (Join-Path $program 'src\literature_screen\version.py')
if ($LASTEXITCODE -or $appVersion -notmatch '^\d+\.\d+\.\d+$') { throw '无法读取 Literature-Screen 版本号。' }
$setupName = "Literature-Screen-Setup-$appVersion.exe"
$channelName = 'release-channel.json'
if (Test-Path -LiteralPath (Join-Path $program "src\literature_screen\resources\$channelName")) {
    throw 'release-channel.json 由发布脚本生成，应用源码目录内有同名文件。'
}
foreach ($item in @($name, $zipName, $setupName, 'Literature-Screen-Setup.exe', 'latest.json', '分发审计.json')) {
    if (Test-Path -LiteralPath (Join-Path $release $item)) {
        throw '此目录已有发布产物。请另选发布目录。'
    }
}
& $python -c "import PyInstaller,struct; assert PyInstaller.__version__=='6.16.0' and struct.calcsize('P')==8"
if ($LASTEXITCODE) { throw '构建需要项目 .venv 中的 64 位 Python 与 PyInstaller 6.16.0。' }
$tlsPolicy = & $python -X utf8 -c "from pathlib import Path; import ssl; p=Path(ssl.__file__).with_name('codex-rejected-cas.pem'); print(p if p.is_file() else '')"
if ($LASTEXITCODE) { throw '无法检查构建解释器的 TLS 资源。' }

$iscc = $null
if (-not $PortableOnly) {
    $iscc = $InnoCompiler
    if (-not $iscc) { $iscc = (Get-Command ISCC.exe -ErrorAction SilentlyContinue | Select-Object -First 1).Source }
    if (-not $iscc) {
        foreach ($base in @([Environment]::GetFolderPath('ProgramFilesX86'), [Environment]::GetFolderPath('ProgramFiles'), (Join-Path $env:LOCALAPPDATA 'Programs'))) {
            $candidate = Join-Path $base 'Inno Setup 6\ISCC.exe'
            if (Test-Path -LiteralPath $candidate -PathType Leaf) { $iscc = $candidate; break }
        }
    }
    if (-not $iscc -or -not (Test-Path -LiteralPath $iscc -PathType Leaf)) {
        throw '安装包构建需要 Inno Setup 6。请使用 -InnoCompiler 指定 ISCC.exe。'
    }
    $iscc = (Resolve-Path -LiteralPath $iscc).Path
}

$publish = [bool]($ManualUpdate -or $FeedUrl -or $BaseDownloadUrl -or $SignerThumbprint)
$signInstaller = $publish -and -not $ManualUpdate
$publisher = ''
if ($ManualUpdate) {
    if ($FeedUrl -or $BaseDownloadUrl -or $SignerThumbprint) {
        throw '手动更新由项目 GitHub Releases 分发。请只指定 -ManualUpdate。'
    }
    $releasesUrl = & $python -c "import runpy,sys; print(runpy.run_path(sys.argv[1])['GITHUB_RELEASES_URL'])" (Join-Path $program 'src\literature_screen\version.py')
    if ($LASTEXITCODE -or -not $releasesUrl) { throw '无法读取项目 GitHub Releases 地址。' }
    $FeedUrl = "$releasesUrl/latest/download/latest.json"
    $BaseDownloadUrl = "$releasesUrl/download/v$appVersion"
}
if ($publish) {
    if ($PortableOnly -or -not ($FeedUrl -and $BaseDownloadUrl) -or ($signInstaller -and -not $SignerThumbprint)) {
        throw '发布需要构建安装包。请指定 -ManualUpdate，或同时指定 -FeedUrl、-BaseDownloadUrl 和 -SignerThumbprint。'
    }
    foreach ($url in @($FeedUrl, $BaseDownloadUrl)) {
        $parsedUrl = $null
        if (-not [Uri]::TryCreate($url, [UriKind]::Absolute, [ref]$parsedUrl) -or
            $parsedUrl.Scheme -ne 'https' -or -not $parsedUrl.Host -or $parsedUrl.UserInfo -or $parsedUrl.Fragment) {
            throw '发布清单及下载地址必须是无需凭据的 HTTPS URL。'
        }
    }
    if ([uri]::new($BaseDownloadUrl).Query) { throw '安装包下载基址不能包含查询字符串。' }
}
if ($signInstaller) {
    $thumbprint = ($SignerThumbprint -replace '\s', '').ToUpperInvariant()
    if ($thumbprint -notmatch '^[0-9A-F]{40}$') { throw '代码签名证书指纹格式无效。' }
    $certificate = Get-Item -LiteralPath "Cert:\CurrentUser\My\$thumbprint" -ErrorAction SilentlyContinue
    $machineStore = @()
    if (-not $certificate -or -not $certificate.HasPrivateKey) {
        $certificate = Get-Item -LiteralPath "Cert:\LocalMachine\My\$thumbprint" -ErrorAction SilentlyContinue
        $machineStore = @('/sm')
    }
    if (-not $certificate -or -not $certificate.HasPrivateKey -or -not $certificate.Subject) {
        throw '找不到指定代码签名证书或无法访问其私钥。'
    }
    $publisher = $certificate.Subject
    if (-not $SignTool) { $SignTool = (Get-Command signtool.exe -ErrorAction SilentlyContinue | Select-Object -First 1).Source }
    if (-not $SignTool) {
        $sdkRoot = Join-Path ([Environment]::GetFolderPath('ProgramFilesX86')) 'Windows Kits\10\bin'
        if (Test-Path -LiteralPath $sdkRoot) {
            $SignTool = Get-ChildItem -LiteralPath $sdkRoot -Directory | Sort-Object Name -Descending |
                ForEach-Object { Join-Path $_.FullName 'x64\signtool.exe' } |
                Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
        }
    }
    if (-not $SignTool -or -not (Test-Path -LiteralPath $SignTool -PathType Leaf)) {
        throw '正式签名需要 Windows SDK 的 SignTool。请使用 -SignTool 指定 signtool.exe。'
    }
    $SignTool = (Resolve-Path -LiteralPath $SignTool).Path
}

[IO.Directory]::CreateDirectory($release) | Out-Null
$cache = Join-Path ([IO.Path]::GetTempPath()) ('LS-build-' + [guid]::NewGuid().ToString('N'))
# Inno Setup reads dependency files through paths subject to Windows MAX_PATH.
$stage = Join-Path $cache 'stage'
[IO.Directory]::CreateDirectory($stage) | Out-Null
$bundle = Join-Path $stage $name
$archive = Join-Path $stage $zipName
$utf8 = [Text.UTF8Encoding]::new($false)
Push-Location -LiteralPath $program
try {
    $arguments = @(
        '-m','PyInstaller','--onedir','--noconsole','--name',$name,
        '--icon',(Join-Path $program 'src\literature_screen\resources\app-icon.ico'),
        '--distpath',$stage,'--specpath',$cache,'--workpath',$cache,
        '--paths',(Join-Path $program 'src'),
        '--collect-all','webview','--collect-all','pythonnet','--collect-all','clr_loader',
        '--collect-all','pypdfium2_raw','--copy-metadata','pypdfium2','--copy-metadata','pypdf',
        '--add-data',((Join-Path $program 'src\literature_screen\ui')+';literature_screen/ui'),
        '--add-data',((Join-Path $program 'src\literature_screen\resources')+';literature_screen/resources'),
        '--add-data',((Join-Path $program 'src\literature_screen\providers.json')+';literature_screen'),
        '--add-data',((Join-Path $program 'tools\local_attachment_ocr.ps1')+';tools'),
        '--add-data',((Join-Path $program 'tools\scansci_supplementary_worker.py')+';tools'),
        '--exclude-module','pytest','--exclude-module','tkinter'
    )
    if ($publish) {
        $channel = Join-Path $stage $channelName
        [IO.File]::WriteAllText($channel, (@{feed_url=$FeedUrl; publisher=$publisher} | ConvertTo-Json), $utf8)
        $arguments += @('--add-data', ($channel + ';literature_screen/resources'))
    }
    if ($tlsPolicy) {
        $arguments += @('--add-data', ($tlsPolicy + ';.'))
    }
    $arguments += (Join-Path $program 'src\literature_screen\__main__.py')
    & $python @arguments
    if ($LASTEXITCODE) { throw 'PyInstaller 构建失败。' }
    if ($tlsPolicy -and (Get-FileHash -LiteralPath $tlsPolicy).Hash -ne (Get-FileHash -LiteralPath (Join-Path $bundle '_internal\codex-rejected-cas.pem')).Hash) {
        throw '冻结包未保留构建解释器的 TLS 拒绝证书。'
    }
    $tlsCheck = Start-Process -FilePath (Join-Path $bundle 'Literature-Screen.exe') -ArgumentList '--check-tls' -WindowStyle Hidden -PassThru
    if (-not $tlsCheck.WaitForExit(30000)) {
        Stop-Process -Id $tlsCheck.Id -Force
        throw '冻结程序的 TLS 自检超时。'
    }
    if ($tlsCheck.ExitCode -ne 0) { throw '冻结程序无法初始化 HTTPS 客户端，已停止发布构建。' }

    Copy-Item -LiteralPath (Join-Path $program 'docs\Windows绿色版使用说明.txt') -Destination (Join-Path $bundle '使用说明.txt')
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::CreateFromDirectory($bundle,$archive,[IO.Compression.CompressionLevel]::Optimal,$true)
    $report = & $python -X utf8 (Join-Path $program 'tools\audit_desktop_release.py') $bundle --zip $archive --build-root $cache --build-root $release
    if ($LASTEXITCODE) { throw '分发内容审计失败。' }
    if ($publish -and (Get-FileHash -LiteralPath $channel).Hash -ne (Get-FileHash -LiteralPath (Join-Path $bundle "_internal\literature_screen\resources\$channelName")).Hash) {
        throw '包内的更新地址与发布者配置校验失败。'
    }
    $audit = $report | ConvertFrom-Json
    $digest = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant()
    $audit | Add-Member -NotePropertyName zip_sha256 -NotePropertyValue $digest
    $audit | Add-Member -NotePropertyName app_version -NotePropertyValue $appVersion
    $audit | Add-Member -NotePropertyName inno_setup -NotePropertyValue ([bool]$iscc)
    $audit | Add-Member -NotePropertyName tls_context -NotePropertyValue $true
    if ($iscc) {
        & $iscc "/DBundleDir=$bundle" "/DAppVersion=$appVersion" "/O$stage" (Join-Path $PSScriptRoot 'installer.iss')
        if ($LASTEXITCODE) { throw 'Inno Setup 构建失败。' }
        $setupFile = Join-Path $stage $setupName
        if ($signInstaller) {
            & $SignTool sign @machineStore /sha1 $thumbprint /fd SHA256 /tr $TimestampUrl /td SHA256 $setupFile
            if ($LASTEXITCODE) { throw '安装包签名或时间戳失败。' }
            & $SignTool verify /pa /v $setupFile
            if ($LASTEXITCODE) { throw '安装包 Authenticode 验证失败。' }
            $signature = Get-AuthenticodeSignature -LiteralPath $setupFile
            if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Thumbprint -ne $thumbprint -or -not $signature.TimeStamperCertificate) {
                throw '安装包签名证书或时间戳未通过检查。'
            }
            $audit | Add-Member -NotePropertyName publisher -NotePropertyValue $publisher
        }
        $setupSha = (Get-FileHash -LiteralPath $setupFile -Algorithm SHA256).Hash.ToLowerInvariant()
        $setupSize = (Get-Item -LiteralPath $setupFile).Length
        $audit | Add-Member -NotePropertyName installer -NotePropertyValue @{
            filename=$setupName; sha256=$setupSha; size=$setupSize; signed=$signInstaller
        }
    }
    [IO.File]::WriteAllText((Join-Path $stage '分发审计.json'), ($audit | ConvertTo-Json -Depth 4), $utf8)
    if ($publish) {
        $manifest = [ordered]@{
            application = 'Literature-Screen'
            version = $appVersion
            published_at = [DateTimeOffset]::UtcNow.ToString('o')
            notes = if ($ReleaseNotes) { $ReleaseNotes } else { "Literature-Screen v$appVersion 发布更新" }
            installer = [ordered]@{
                filename = $setupName
                url = $BaseDownloadUrl.TrimEnd('/') + '/' + $setupName
                sha256 = $setupSha
                size = [int64]$setupSize
            }
        }
        if ($ManualUpdate) { $manifest['install_mode'] = 'manual' }
        [IO.File]::WriteAllText((Join-Path $stage 'latest.json'), ($manifest | ConvertTo-Json -Depth 4), $utf8)
    }
    Copy-Item -LiteralPath $bundle -Destination $release -Recurse
    Move-Item -LiteralPath $archive -Destination $release
    Move-Item -LiteralPath (Join-Path $stage '分发审计.json') -Destination $release
    if ($iscc) { Move-Item -LiteralPath $setupFile -Destination $release }
    if ($publish) { Move-Item -LiteralPath (Join-Path $stage 'latest.json') -Destination $release }
    Write-Output "绿色压缩包 SHA-256 $digest"
} finally {
    Pop-Location
    if (Test-Path -LiteralPath $cache) {
        $resolved = (Resolve-Path -LiteralPath $cache).Path
        $parent = [IO.Path]::GetDirectoryName($resolved)
        $leaf = [IO.Path]::GetFileName($resolved)
        if ($parent -eq [IO.Path]::GetTempPath().TrimEnd('\') -and $leaf -match '^LS-build-[a-f0-9]{32}$') {
            Remove-Item -LiteralPath $resolved -Recurse -Force
        }
    }
}
