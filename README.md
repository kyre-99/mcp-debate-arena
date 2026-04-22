# mcp-cli-debate

`mcp-cli-debate` 是一个独立的 MCP server，用本机上的 `claude`、`codex`、`gemini` 这类 CLI 围绕同一个议题进行正反辩论，并在最多 5 轮后给出裁判结果。

项目定位是一个轻量、可扩展的本地多模型辩论编排器，适合：

- 比较不同 CLI agent 的论证风格
- 用第三个模型做裁判评估
- 导出完整辩论 transcript 为 Markdown
- 复用 MCP 协议接入 Codex、Claude 等客户端

## 功能

- 指定辩题
- 指定谁是正方、谁是反方
- 指定每个参赛方使用哪个 CLI
- 最多 5 轮辩论
- 额外指定一个 judge CLI 做裁决
- 返回完整 transcript、每轮发言、以及 winner

## 结构

- `server.py`: MCP server 主程序
- `pyproject.toml`: Python 项目元数据
- `example_debate.json`: 示例输入
- `output/china-birth-debate-5rounds-real.md`: 保留的真实 5 轮辩论样例

## 安装与启动

克隆仓库后直接运行：

```bash
git clone https://github.com/<your-username>/mcp-cli-debate.git
cd mcp-cli-debate
python3 server.py
```

## 注册到 MCP

例如注册到 Codex：

```bash
codex mcp add cli-debate -- python3 /absolute/path/to/mcp-cli-debate/server.py
```

例如注册到 Claude：

```bash
claude mcp add cli-debate -s user -- python3 /absolute/path/to/mcp-cli-debate/server.py
```

## MCP Tools

### `list_clis`

查看本机上 `claude`、`codex`、`gemini` 是否在 PATH 中。

### `debate`

### `debate_markdown`

这两个工具都会返回完整结果；如果传入 `export_markdown_path`，还会把 Markdown 报告写到指定文件。

输入参数示例：

```json
{
  "topic": "AI should replace most human software engineers within 10 years.",
  "max_rounds": 3,
  "judge_cli": "claude",
  "export_markdown_path": "./output/sample-report.md",
  "participants": [
    {
      "name": "Gemini-Pro",
      "cli": "gemini",
      "side": "affirmative",
      "persona": "Aggressive techno-optimist"
    },
    {
      "name": "Codex-Defense",
      "cli": "codex",
      "side": "negative",
      "persona": "Pragmatic engineering realist"
    }
  ]
}
```

返回结果里会包含：

- `rounds`: 每一轮的每个参与者发言
- `transcript`: 拼好的完整辩论文本
- `markdown`: Markdown 版本报告
- `markdown_path`: 如果指定了导出路径，会返回落盘文件路径
- `judge.parsed.winner_name`
- `judge.parsed.winner_side`
- `judge.parsed.summary`

## 约束和说明

- `max_rounds` 范围是 `1-5`
- 默认 judge 是 `claude`
- 这个项目走的是本地 CLI，不直接接 API
- 如果某个 CLI 未登录、未授权、或当前环境不允许启动，会在 tool 结果里返回错误
- 额外支持 `mock` CLI，仅用于离线演示整条辩论链路，不代表真实模型能力
- `codex` 调用时使用 `exec --ephemeral --sandbox read-only`
- `claude` 调用时使用 `--permission-mode plan --tools ""`
- `gemini` 调用时使用 `--approval-mode plan`

## 开源说明

建议将本项目以 MIT License 方式开源发布。

如果你公开仓库，推荐在 README 中明确说明：

- 该项目依赖本地 CLI 登录态
- 不内置任何 API key
- 结果质量受模型版本、提示词和本地环境影响

## 示例结果

仓库保留了一个真实运行结果：

- `output/china-birth-debate-5rounds-real.md`

## 建议

如果你想让结果更稳，最好：

- 让裁判使用不参赛的第三个 CLI
- 给每个参赛方单独设置 `persona`
- 把 `judging_rule` 写得更明确，比如更重视逻辑还是更重视证据
