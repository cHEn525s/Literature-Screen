# Literature-Screen Windows 客户端

Literature-Screen 用于导入文献清单、登记正文和附件、记录人工裁决以及导出交付。Windows 客户端支持带 Microsoft Edge WebView2 Runtime 的 Windows 10/11 x64。[Microsoft WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/#download)

## 安装和更新

1. 打开本仓库的 Releases，下载对应版本的 `Literature-Screen-Setup-<版本>.exe`。双击安装，首次启动选择独立的工作区目录。做人工审核时可以留空模型 API 密钥。
2. 有新版时，在「设置与环境诊断 → 软件版本与更新」点击「检查更新 → 下载并安装更新」。请先结束后台任务。安装包通过 HTTPS 下载，客户端检查 SHA-256 和 Windows 信任的发布者签名，然后退出、安装并打开新版。新版沿用原工作区。

## 构建与发布

在 Windows x64 准备 64 位 Python 3.12、Inno Setup 6、Windows SDK SignTool 和可用的代码签名证书。证书私钥留在签名环境中。应用和安装包使用 `src/literature_screen/version.py` 的版本。

```powershell
python tools/create_desktop_venv.py
.\.venv\Scripts\python.exe -m pip install -r requirements-desktop.lock.txt PyInstaller==6.16.0
.\.venv\Scripts\python.exe -m pytest tests/desktop
node --test tests/desktop/v11_ui.cjs
```

在包含运行数据的维护工作区，先使用 `.\.venv\Scripts\python.exe -X utf8 tools/stage_desktop_source.py <新源码目录> --inventory <外部清单路径>` 导出，再从该目录建 Git 仓库和构建。源码暂存依据应用代码、构建脚本、合成测试和必要文档清单。PyInstaller 包及绿色 ZIP 也会接受内容和哈希审计。

普通构建用于生成本地测试安装包。正式构建同时提供清单 URL、带版本标签的安装包基址和签名证书指纹。脚本把清单 URL 和证书完整主题写入客户端，签名和验证时间戳后才写 `latest.json`。

```powershell
$releaseRoot = 'https://github.com/<owner>/<repo>/releases'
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

将审核过的源码提交到已确认的 GitHub 仓库后，创建与应用版本一致的标签 `v<版本>` 和 Release 草稿。上传签名安装包与同一次构建的 `latest.json`，核对版本、文件名、签名和 SHA-256，再发布并设为最新 Release。[GitHub Release 管理](https://docs.github.com/repositories/releasing-projects-on-github/managing-releases-in-a-repository)

同门下载入口为 `https://github.com/<owner>/<repo>/releases/latest`，应用内更新使用 `https://github.com/<owner>/<repo>/releases/latest/download/latest.json`。客户端以匿名 HTTPS 请求获取清单和安装包。若源码仓库为私有，须为这两个文件另设同门客户端可匿名访问的 HTTPS 分发地址，并在首版构建时写入该清单 URL。[GitHub Release 链接](https://docs.github.com/repositories/releasing-projects-on-github/linking-to-releases)

发布后在未登录 GitHub 的环境打开安装入口，并由应用更新器从 HTTPS 清单下载当前签名安装包。用一个独立工作区从前一版本执行应用内升级，核对新版启动、同一项目、材料和已保存决定。
