# `cc-talk` Bridge & Antigravity Efficiency Plugin

一套完整的 **Antigravity (AGY) ↔ tmux 中交互式 Claude Code** 事件驱动协作桥接 + AGY 省轮次常驻规则插件。可直接复制到任意新机器复用。

## 目录结构

```text
cc-talk/
├── README.md                                  # 本使用说明
├── agy-plugin/
│   └── cc-talk-efficiency/                    # Antigravity (AGY) 插件（含常驻规则）
│       ├── plugin.json
│       └── rules/
│           └── AGENTS.md                      # 4 条防空转/省轮次规则
└── claude-hooks/                              # Claude Code 侧桥接与事件 hook
    ├── cc_talk.py                             # CLI 主程序（send / wait / status / inspect）
    ├── cc_bridge_hook.py                      # 被动生命周期 hook（写入事件日志 + Unix socket 唤醒）
    └── settings.hooks.example.json            # 需合入 ~/.claude/settings.json 的 hooks 配置片段
```

---

## 一、安装到新机器

### 1. 安装 Antigravity (AGY) 常驻规则插件

有两种放置位置，按需二选一：

- **全局生效（推荐，本机所有项目通用且不污染仓库 git 状态）**：放到 `~/.gemini/config/plugins/`
  ```bash
  mkdir -p ~/.gemini/config/plugins
  cp -r ./agy-plugin/cc-talk-efficiency ~/.gemini/config/plugins/
  ```
- **仅单仓库生效（随项目团队共享）**：放到目标仓库根目录的 `.agents/plugins/`
  ```bash
  mkdir -p <repo>/.agents/plugins
  cp -r ./agy-plugin/cc-talk-efficiency <repo>/.agents/plugins/
  ```

**验证插件已自动加载并启用**：
```bash
agy plugin list
# 期望看到：
# - cc-talk-efficiency (enabled)
#     Components: 1 rule
```

*(可选)* 在 `~/.gemini/antigravity-cli/settings.json` 的 `permissions.allow` 中加入 `"command(cc-talk)"`，即可免弹窗自动放行 `cc-talk` 命令。

---

### 2. 安装 Claude Code 桥接 CLI 与被动 Hook

1. 复制脚本到 `~/.claude/hooks/` 并挂软链到 `~/.local/bin/cc-talk`（确保 `~/.local/bin` 在 `PATH` 中）：
   ```bash
   mkdir -p ~/.claude/hooks ~/.local/bin
   cp ./claude-hooks/cc_talk.py ./claude-hooks/cc_bridge_hook.py ~/.claude/hooks/
   chmod 700 ~/.claude/hooks/cc_talk.py ~/.claude/hooks/cc_bridge_hook.py
   ln -sf ~/.claude/hooks/cc_talk.py ~/.local/bin/cc-talk
   ```

2. 将 `./claude-hooks/settings.hooks.example.json` 中的 `"hooks"` 块合入 `~/.claude/settings.json`（保留你原有的其它配置字段；若 Claude Code 版本不展开 `$HOME`，把 `$HOME` 替换为你的绝对家目录路径，如 `/home/<user>`）。

3. **重启（或新开）tmux 里的 Claude Code 会话**，使 `UserPromptSubmit` / `Stop` / `Notification` / `PermissionRequest` 四个 hook 生效。

---

## 二、常用命令与工作流

默认目标 tmux pane 为 `main:0.0`（可用 `--target <session:win.pane>` 指定）：

```bash
# 1. 单条命令直接发送并等待 Claude 完成（默认直贴 Markdown 正文、自动归档 /tmp/cc-bridge/msgs/、hook 驱动唤醒）
cc-talk send --wait <<'EOF'
请核查 xxx 并给出修改方案。
EOF

# 2. 按需查看某轮归档中指定工具步骤的完整细节（默认回复只返最终结论 + 每步 TOC，省 ~66% token）
cc-talk inspect <tag> [step_index]

# 3. 仅在异常恢复 / 超时排障时手动查状态或接续等待
cc-talk status
cc-talk wait --timeout 1800
```

### 桥接运行目录（临时态，自动创建，权限 `0700`）
- `/tmp/cc-bridge/msgs/<tag>.md`：每次发送消息的原文备份
- `/tmp/cc-bridge/events/<session_id>.jsonl`：Claude hook 写入的持久化事件流
- `/tmp/cc-bridge/notify/<session_id>.sock`：瞬时唤醒用的 Unix datagram socket
- `/tmp/cc-bridge/turns/<tag>.{md,json}`：每轮完整工具调用轨迹归档（供 `cc-talk inspect` 按需展开）

---

## 三、插件内置的 4 条省轮次规则（`rules/AGENTS.md`）

1. **禁止给 `cc-talk send --wait` / `wait` 设中途提醒（如 600s `NotificationTimeoutSeconds`）**：由 hook 在 `Stop` / `PermissionRequest` / `Notification` 时精准唤醒，消灭无意义的中途醒来轮询。
2. **单条 heredoc 发送**：用 `cc-talk send --wait <<'EOF' ... EOF` 一步发完，不再先 `write_file` 写临时文件再 `--msg-file`（每发一次指令省一整轮 LLM 往返）。
3. **禁止单独一轮只调 `update_steps`**：只与其他实质工具调用并行，否则跳过。
4. **非异常不手动跑 `cc-talk status` / `tmux capture-pane`**：`cc-talk send` 自带发前安全预检（防打断运行中任务、防覆盖草稿、防撞弹窗），hook 正常时无需手工抓屏。
