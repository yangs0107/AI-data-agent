# AI data agent · 隐墨

**一句话处理一批文件，逐份核对哪些内容被遮挡、哪些被保留、哪些还不能交付。**

隐墨是一款在 Windows 本机运行的数据脱敏工作台。你可以让 Agent 按自然语言要求检查文档、图片和视频，也可以打开离线文件工具，自己选择规则与遮挡范围。

[下载 Windows x64 便携版](https://github.com/yangs0107/AI-data-agent/releases/download/v2.3.0/AI-data-agent-2.3.0-windows-x64.zip) · [版本与校验文件](https://github.com/yangs0107/AI-data-agent/releases/tag/v2.3.0) · [完整使用指南](使用指南.md) · [验收记录](验收记录.md)

> **第一次使用**　下载 Release 中的 `AI-data-agent-2.3.0-windows-x64.zip`。便携版包含 Python、离线依赖和六个视觉模型。GitHub 自动生成的 `Source code` 压缩包只包含源码和开发资料。

![合成演示中，Agent 分别检查回访记录和处理联系清单，第二份等待人工放行](docs/task-plan.png)

*一次双附件任务。回访记录仅检查，联系清单生成副本并进入复核。截图使用合成数据。*

## 快速开始

1. 将 Windows x64 便携版完整解压到可写目录。保留 `backend`、`frontend` 和 `offline` 的相对位置。
2. 双击 [start-portable.cmd](start-portable.cmd)。首次运行从随包的 wheel 安装依赖，启动时会校验模型。运行期间请保留服务窗口。
3. 浏览器会打开 [本机工作台](http://127.0.0.1:8765/#new)。未配置模型时，直接进入 [离线文件工具](http://127.0.0.1:8765/workbench)，选择 [示例清单](fixtures/contacts.csv) 并按默认规则处理。
4. 如需聊天，在启动服务前为所选提供方配置 `OPENAI_API_KEY` 或 `DEEPSEEK_API_KEY` 环境变量。配置后重启服务，在输入框旁选择模型。也可接入兼容服务，详见[模型接入](使用指南.md#模型接入)。

**验证第一个结果**　打开处理后的 CSV，检查首行。工单号与手机号同为 11 位数字，默认规则根据字段含义区别处理。

| 字段 | 原始合成值 | 默认外发结果 |
| --- | --- | --- |
| 手机号 | `13800000001` | `138****0001` |
| 邮箱 | `lin@example.test` | `***@example.test` |
| 工单号 | `13900001111` | `13900001111` |

若启用了人工复核，需在「Agent 工作后台 → 交付复核」批准版本后再下载。结束使用时在服务窗口按 `Ctrl+C`。

## 可以这样交给 Agent

| 任务 | 直接发送的指令 | 如何验收 |
| --- | --- | --- |
| 多附件分工 | 第一份只检查手机号，第二份手机号全部遮挡，保留工单号。 | 第一份只有检查记录，第二份生成副本 |
| 条件交付 | 检查这两张图，只有包含车标的才生成外发版。 | 有车标的图片才生成副本，未命中项只报告 |
| 局部视频处理 | 只遮挡第 1 到第 2 秒右半部分的车标，保留车牌。 | 检查时间轴、检测区域和导出后复扫记录 |
| 必要目标 | 车牌和车标都必须遮挡才能交付。 | 缺少指定目标时提示补充，不用其他类别的命中替代 |
| 追问与续做 | 刚才 F1 的报告里有几个手机号？ | 沿用实测报告，避免重复生成 |

每轮最多 6 份资料。视频最多 120 秒、7200 帧，导出为静音 MP4。通用车标检测适用于图片和视频，暂不区分品牌。

| 输入 | 主要能力 |
| --- | --- |
| TXT、CSV、TSV、JSON、JSONL、NDJSON | 识别联系方式、证件、地址、业务编码和本机指定词，按字段遮挡或使用一致代号 |
| XLSX、DOCX、PPTX、PDF | 处理表格、正文、扫描页和支持的内嵌图片。PDF 输出为图像型文件，复杂排版可能变化 |
| PNG、JPEG、WebP | 本地 OCR、二维码定位、人脸、实体车牌、车标、局部检测及手动画框 |
| MP4、MOV、WebM、MKV | 按时间段和区域逐帧检测，衔接短暂漏检，重新解码输出并复扫 |

## 工作原理

项目使用 **OpenAI Agents SDK**，借鉴 Codex 的工具循环和上下文管理。调度 Agent 负责拆分任务，文件 Agent 依据工具结果调整处理方式。本机程序独立核对文件身份、允许范围、输出内容和放行状态。聊天模型没有通用终端或修改项目源码的工具。

```mermaid
flowchart LR
    A[用户指令与附件] --> B[调度 Agent]
    B --> C[逐份读取规则与检测结果]
    C --> D{本轮目标}
    D -->|只检查| E[返回实测报告]
    D -->|生成副本| F[文件 Agent 选择工具]
    F --> G[本地处理并独立核验]
    G -->|可纠正| F
    G -->|目标缺失| H[停止交付并说明缺口]
    G -->|通过| I{需要复核}
    I -->|是| J[人工放行]
    I -->|否| K[允许下载]
    J -->|批准| K
```

| 想了解什么 | 从哪里开始 |
| --- | --- |
| 消息怎样进入工具循环 | [聊天入口](backend/gateway/chat_routes.py) → [会话编排](backend/agent/orchestrator.py) → [调度器](backend/agent/task_router.py) |
| 怎样避免选错工具 | [授权判断](backend/agent/authorization.py) · [文件 Agent](backend/agent/file_agent.py) · [画面规划](backend/agent/visual_plan.py) |
| 车标怎样与车牌分开处理 | [YOLO11l 车标](backend/media/car_logos.py) · [实体车牌](backend/media/license_plates.py) · [视频追踪](backend/media/video_tracks.py) |
| 怎样判断可以下载 | [生成和核验](backend/delivery/masking_service.py) · [复核与撤回](backend/delivery/release_review.py) |
| 怎样管理会话和自动化 | [归档与删除](backend/workspace/chat_lifecycle.py) · [自动化](backend/workspace/automation.py) · [Skill 与 MCP](backend/extensions/) |

## 数据与使用边界

- 原件、输出、聊天记录及复核状态默认保存在本机 `.local/data`。可用 `MASKING_DATA_DIR` 指定其他目录。请勿将工作区数据库、真实样本或密钥提交到 Git。
- 离线工具按本地规则运行。使用聊天时，指令、必要的上下文和工具摘要会提供给所选模型，可能产生 API 费用。提交前可查看隐私预览。启用外部 MCP 时还需核对所选服务和传入参数。
- 归档可恢复。删除对话会清除聊天上下文，原件、交付副本和复核记录仍会保留。处理文件有独立的生命周期。
- 面向单机单用户使用。低清、反光、遮挡和复杂版式可能导致漏检或误遮。对外交付前请按业务要求复核。

## 从源码运行

源码仓库省略大型二进制资源。先从同一版本的 Release 下载便携 ZIP，再将下列 PowerShell 命令用于已安装 Git 和 Conda 的 Windows x64 开发机。恢复脚本只写入清单中的依赖和模型，不替换源码或已有的不同版本文件。

```powershell
git clone https://github.com/yangs0107/AI-data-agent.git
Set-Location AI-data-agent
conda env create -f environment.yml
conda activate codex_demo1

python scripts/restore_runtime.py "$HOME\Downloads\AI-data-agent-2.3.0-windows-x64.zip"
python scripts/restore_runtime.py --check
python -m pip install --no-index --find-links offline/wheels -r requirements.txt
python start.py --open-browser
```

环境已就绪时可双击 [start.cmd](start.cmd)。若默认端口被占用，可执行 `python start.py --port 8877 --open-browser`。同一数据目录只允许一个服务进程使用。

### 运行测试与打包

```powershell
# 开发依赖包含浏览器测试工具，安装时需要网络
python -m pip install -r requirements-dev.txt

# 在临时工作区完成本地回归，不请求付费模型
python scripts/run_checks.py --quick
python scripts/evaluate_platform.py
python scripts/check_browser.py --archive

# 生成便携包和配套 SHA-256 文件，再从全新目录离线验收
python scripts/package_release.py
python scripts/check_offline_release.py
```

浏览器测试优先使用本机 Edge。`--live` 会调用已配置的模型。车标专项开发脚本另需上游训练预览或说明图，详见[验收记录](验收记录.md)。

<details>
<summary>查看 2.3 版质量自检与验收范围</summary>

![隐墨 2.3 合成资料自检中 268 项通过，包含 13 项 Agent 行为检查](docs/quality-release.png)

2.3 版记录了 382 项单元与集成测试、23 组离线浏览器场景，以及 268 项完整自检。各组覆盖范围存在重叠。固定样例结果不能用于推算真实道路场景的准确率。

[自检数据](fixtures/quality-release.json) · [验收方法与限制](验收记录.md)

</details>

## 模型和依赖

[模型来源与 SHA-256](backend/assets/manifest.json) · [运行资源清单](offline/runtime-files.json) · [第三方说明](THIRD_PARTY_NOTICES.md)
