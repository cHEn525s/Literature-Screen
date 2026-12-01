# Literature-Screen Windows 构建与发布

本页介绍如何构建及发布 Windows 安装包。客户端会提示新版，用户可从 GitHub Releases 下载并覆盖安装。客户端支持安装了 Microsoft Edge WebView2 Runtime 的 Windows 10/11 x64。安装和日常操作见图文使用手册。[图文使用手册](user-guide.md) · [Microsoft WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/#download)

## 构建与发布

在 Windows x64 准备 64 位 Python 3.12 和 Inno Setup 6。应用和安装包使用 `src/literature_screen/version.py` 的版本。

```powershell
python tools/create_desktop_venv.py
.\.venv\Scripts\python.exe -m pip install -r requirements-desktop.lock.txt PyInstaller==6.16.0
.\.venv\Scripts\python.exe -m pytest tests/desktop
node --test tests/desktop/v11_ui.cjs
```

在包含运行数据的维护工作区，先使用 `.\.venv\Scripts\python.exe -X utf8 tools/stage_desktop_source.py <新源码目录> --inventory <外部清单路径>` 导出，再从该目录建 Git 仓库和构建。源码暂存依据应用代码、构建脚本、合成测试和必要文档清单。PyInstaller 包及绿色 ZIP 也会接受内容和哈希审计。

## 当前发布方式

使用 `-ManualUpdate` 构建安装包。脚本把 GitHub 清单 URL 写入客户端，完成安装包内容审计后生成带版本、下载地址、体积和 SHA-256 的 `latest.json`。未指定发布方式的普通构建仅生成本地测试包。

```powershell
.\tools\build_desktop_release.ps1 -ManualUpdate -OutputDir .\outputs\windows-release -ReleaseNotes '<更新说明>'
```

便携版 Inno Setup 可用 `-InnoCompiler <ISCC.exe 路径>` 指定。

## 签名发布

有公开信任的代码签名证书时，可准备 Windows SDK SignTool，证书私钥由签名环境保管。签名构建同时提供清单 URL、带版本标签的安装包基址和签名证书指纹。脚本把清单 URL 和证书完整主题写入客户端，签名和验证时间戳后才写 `latest.json`。

```powershell
$releaseRoot = 'https://github.com/cHEn525s/Literature-Screen/releases'
$version = '1.1.0'
$release = @{
  OutputDir = '.\outputs\windows-release'
  FeedUrl = "$releaseRoot/latest/download/latest.json"
  BaseDownloadUrl = "$releaseRoot/download/v$version"
  SignerThumbprint = '<证书指纹>'
  ReleaseNotes = '<更新说明>'
}
.\tools\build_desktop_release.ps1 @release
```

如工具在便携目录，分别使用 `-InnoCompiler <ISCC.exe 路径>` 和 `-SignTool <signtool.exe 路径>`。正式构建的发布者应与旧版内置的证书完整主题一致，换证书前先比较主题。

## 发布到 GitHub Releases

1. 将审核过的源码提交到仓库，创建与应用版本一致的标签 `v<版本>` 和 Release 草稿。
2. 上传安装包及同一次构建的 `latest.json`。核对版本、文件名、SHA-256 和签名状态，在发布说明中注明签名状态并附 SHA-256。核对草稿资产后发布并设为最新 Release。安装包在发布页的 **Assets** 中提供。[安装入口](https://github.com/cHEn525s/Literature-Screen/releases/latest) · [GitHub Release 管理](https://docs.github.com/repositories/releasing-projects-on-github/managing-releases-in-a-repository)
3. 维护固定的清单链接。应用检查更新时读取最新 Release 的 `latest.json`，安装包 URL 指向具体版本标签的资产。两项均可匿名通过 HTTPS 获取。[GitHub Release 下载链接](https://docs.github.com/en/repositories/releasing-projects-on-github/linking-to-releases)

发布后通过未登录的网络会话下载清单和安装包，重新核对 SHA-256。用一个独立 Windows 工作区从旧版点击「检查更新」，核对打开的 GitHub 页面。覆盖安装后启动新版，复查版本、原项目、材料和已保存决定。
