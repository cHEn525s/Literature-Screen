# Literature-Screen

Literature-Screen 是 Windows 文献筛查工作台。每个批次有独立项目，从清单入库、正文与附件核查，到人工裁决和 Excel 回填，都可以沿着同一篇文献的记录完成。

[安装与初始设置](docs/user-guide.md#install) · [完整图文指南](docs/user-guide.md) · [维护者构建与发布](docs/Windows客户端发布.md)

## 从清单到交付

```mermaid
flowchart LR
    A["建项目<br/>选规则"] --> B["导清单<br/>登记正文"]
    B --> C["读正文<br/>保存人工裁决"]
    C --> D["核查补件<br/>判读附件"]
    D --> E["对账并导出<br/>核对 ZIP"]
    E --> F["发出交付包<br/>登记提交"]
```

正文 AI 初筛和附件 AI 判读均可按需启用。正文初筛给出 16 项规则结果和可定位引文，由审阅者保存纳入、排除或待核实。

![裁决台左侧是文献队列，中间是定位到引文页的 PDF，右侧是规则、引文和裁决按钮](docs/guide-images/screening.png)

## 从哪里开始

1. 在 GitHub Releases 的 **Assets** 下载已发布的 `Literature-Screen-Setup-<版本>.exe`。客户端支持配有 Microsoft Edge WebView2 Runtime 的 Windows 10/11 x64。首发安装包未签名，Windows 可能提示或按设备策略拦截。[下载入口](https://github.com/cHEn525s/Literature-Screen/releases/latest)
2. 双击安装。首次启动时选一个独立工作区保存项目、材料和交付版本。只做人工审核时可以把 API Key 留空。
3. 打开「文献库与入库」，新建项目并导入清单。按下面的入口完成该批次。

| 应用入口 | 可完成的操作 |
| --- | --- |
| [文献库与入库](docs/user-guide.md#intake) | 建项目、从交接包或清单导入、匹配正文、补件和导出缺失清单 |
| [项目规则](docs/user-guide.md#rules) | 选择模板、核对和应用 Word 或 YAML 规则、导出当前规则 |
| [筛查与裁决台](docs/user-guide.md#screening) | 阅读 PDF、定位引文、运行初筛、保存裁决、导出单篇验证包 |
| [补充材料中心](docs/user-guide.md#supplements) | 核查线索、抓取和补传附件、判读并记录缺件原因 |
| [交付与导出](docs/user-guide.md#delivery) | 核对裁决与材料、预览 Excel 回填、导出 ZIP、登记实际提交 |
| [设置与环境诊断](docs/user-guide.md#settings) | 配置模型、预算、并发、下载监听、工作区和版本更新 |

在「设置与环境诊断 → 软件版本与更新」点击「检查更新」。发现新版后，打开 GitHub 下载页，下载同版本的安装包并覆盖安装。再次启动时继续使用原工作区。[检查并安装新版](docs/user-guide.md#updates)
