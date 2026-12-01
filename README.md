# Literature-Screen

Literature-Screen 是面向个人和团队的 Windows 文献筛查工作台。导入文献清单后，可以逐篇核对正文和补充材料、保存筛查决定，并导出回填后的 Excel 和配套文件。各项目独立保存资料和裁决历史，复核时可从同一条记录找回判断依据。

**[下载 Windows 安装包](https://github.com/cHEn525s/Literature-Screen/releases/latest)** · **[图文使用手册](docs/user-guide.md)** · **[常见问题](docs/faq.md)**

## 第一次使用

1. **安装客户端。** 在下载页展开 **Assets**，选择 `Literature-Screen-Setup-<版本>.exe`。适用于 Windows 10/11 x64，需要 Microsoft Edge WebView2 Runtime。发布页列有安装包的签名状态和 SHA-256 校验值。[Windows 发布说明](https://github.com/cHEn525s/Literature-Screen/releases/latest)
2. **选择工作区。** 首次启动时选一个空文件夹，或选回已有的 Literature-Screen 工作区。只做人工审核可以把 API Key 留空。每轮在「管理项目 → 新建项目」里建一个项目。[首次设置与建项目图解](docs/user-guide.md#install)
3. **打开第一篇。** 在「文献库与入库」导入 Excel 文献清单，核对预览中的工作表后确认。添加 PDF，再进「筛查与裁决台」选中该篇。中间看正文，右侧查规则，底部写备注并保存决定。[从导入清单到第一次裁决](docs/user-guide.md#first-record)

![筛查与裁决台。左侧所选文献对应中间的 PDF，右侧引文卡标有规则编号与页码，底部可保存三种裁决](docs/guide-images/screening.png)

## 一轮筛查怎么走

```mermaid
flowchart TD
    A["建项目 · 确认规则"] --> B["导入清单 · 匹配正文"]
    B --> C["阅读正文"]
    B --> D["按需运行 AI 初筛"]
    D --> C
    C --> E["保存人工裁决"]
    E -->|纳入| F["核查、补齐和判读附件"]
    E -->|排除或待核实，写明理由| G["对账 · 预览 Excel 回填"]
    F --> G
    G --> H["导出 ZIP · 发出后登记"]
```

| 手头的任务 | 应用入口 | 按图操作 |
| --- | --- | --- |
| 新开一轮，接收 Excel、DOI 清单、交接包或 PDF | 文献库与入库 | [建项目、核对导入、补正文](docs/user-guide.md#intake) |
| 应用项目筛查标准，核对 16 条规则和附件保留条件 | 项目规则 | [选模板、导入 Word 或 YAML、确认差异](docs/user-guide.md#rules) |
| 逐篇看原文，保存纳入、排除理由和待核实疑点 | 筛查与裁决台 | [定位引文、保存与撤销裁决](docs/user-guide.md#screening) |
| 查看各阶段还剩多少篇，优先核对 AI 的排除建议 | 筛查与裁决台 → 待人工裁决 | [队列分组、计数和搜索](docs/user-guide.md#review-queues) |
| 集中处理无法可靠提取文字的 PDF，再把逐页证据导回系统 | 筛查与裁决台 → 外部 AI 判读 | [导出判读包、导入答复和核对引文](docs/user-guide.md#external-review) |
| 用 AI 辅助筛查一篇或一批，管理范围与费用 | 筛查与裁决台 | [批量设置、暂停和重试](docs/user-guide.md#batch-ai) |
| 查一篇的补充材料，区分结果、混合文件和纯方案 | 补充材料中心 | [查线索、补件、判断哪些文件交付](docs/user-guide.md#supplements) |
| 把结论写回 Excel，发给接收方 | 交付与导出 | [查看未通过项、选回填列、打包和登记](docs/user-guide.md#delivery) |
| 换工作区、设置模型或检查客户端更新 | 设置与环境诊断 | [模型与工作区](docs/user-guide.md#settings) · [检查更新与覆盖安装](docs/user-guide.md#updates) |

## 以后怎样更新

在「设置与环境诊断 → 软件版本与更新」点「检查更新」。有新版时，从提示中点「打开 GitHub 下载页」，下载对应的安装包。等任务结束，关闭客户端并覆盖安装，重新打开后选用原工作区即可继续。[更新发布源的填写示例](docs/user-guide.md#update-source)

## 仓库目录

| 入口 | 内容 |
| --- | --- |
| [图文使用手册](docs/user-guide.md) · [常见问题](docs/faq.md) | 查看安装步骤、日常操作和常见问题的处理方法 |
| [Windows 构建与发布](docs/Windows客户端发布.md) | 给维护者，说明构建环境、分发审计和发布流程 |
| [桌面客户端源码](src/literature_screen/) · [业务模块](src/deepseek_screening/) | 界面、项目、人工裁决、附件和交付逻辑 |
| [桌面回归用例](tests/desktop/) · [构建工具](tools/) | 用合成数据验证流程，构建和检查分发文件 |
