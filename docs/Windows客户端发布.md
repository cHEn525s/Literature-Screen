# Literature-Screen Windows 构建与发布

本页供维护者构建、签名及发布安装包。同门安装和日常操作见[图文使用指南](user-guide.md)。客户端支持带 Microsoft Edge WebView2 Runtime 的 Windows 10/11 x64。[Microsoft WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/#download)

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
$releaseRoot = 'https://updates.example.test/literature-screen'
$version = '1.1.0'
$release = @{
  OutputDir = '.\outputs\windows-release'
  FeedUrl = "$releaseRoot/latest.json"
  BaseDownloadUrl = "$releaseRoot/v$version"
  SignerThumbprint = '<证书指纹>'
  ReleaseNotes = '<更新说明>'
}
.\tools\build_desktop_release.ps1 @release
```

如工具在便携目录，分别使用 `-InnoCompiler <ISCC.exe 路径>` 和 `-SignTool <signtool.exe 路径>`。正式构建的发布者应与旧版内置的证书完整主题一致，换证书前先比较主题。

## 私有 GitHub 仓库

1. 将审核过的源码提交到确认过的私有仓库，创建与应用版本一致的标签 `v<版本>` 和 Release 草稿。给需要下载安装的同门授予仓库读取权限。
2. 上传签名安装包及同一次构建的 `latest.json` 到 Release 草稿。核对版本、文件名、签名和 SHA-256，再发布并设为最新 Release。安装入口可用 `https://github.com/<owner>/<repo>/releases/latest`。[GitHub Release 管理](https://docs.github.com/repositories/releasing-projects-on-github/managing-releases-in-a-repository)
3. 把签名安装包和对应的 `latest.json` 部署到组内批准的 HTTPS 更新源。清单地址和版本下载基址采用上方例子的结构，实际主机和路径由维护者配置。客户端请求这两个文件时无需 GitHub 登录，分发范围由该 HTTPS 服务的网络可达性决定。[GitHub Release 访问权限](https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases)

发布后分别用获仓库读取权限的同门账号确认 GitHub 安装入口，用应用更新器确认 HTTPS 发布源可达。用一个独立工作区从前一版本执行应用内升级，核对新版启动、同一项目、材料和已保存决定。
