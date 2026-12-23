# `cc-talk` Bridge & Antigravity Efficiency Plugin

一套完整的 **Antigravity (AGY) ↔ 交互式 / 后台 Claude Code** 事件驱动协作桥接 + AGY 省轮次常驻规则插件。支持两种连接模式（macOS & Linux 通用）：

- **无 `tmux` 后台模式（`--name`，推荐本机 Mac / 无需 tmux 场景）**：直接对接 Claude Code 原生后台会话（`claude --bg`），通过 `claude agents --json` 发现会话、`pty` 包装 `claude attach` 注入消息后 `Ctrl+Z` 断开，其余事件唤醒与归档链路与 `tmux` 版完全一致。
- **`tmux` 模式（`--target`）**：对接运行在 `tmux` pane 里的交互式 Claude Code 会话（保留完整兼容，已修复 macOS 无 `/proc` 兼容问题）。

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

### 模式 A：无 `tmux` 后台会话模式（`--name`）

先用 Claude Code 原生后台模式启动（或将已有会话转入后台）：

```bash
# 新开后台会话
claude --bg --name overcooked

# 或将已有会话恢复到后台
claude --bg --resume <session_id> --name overcooked

# 人类随时围观或直接打字介入（按 Ctrl+Z 退回 shell，后台会话继续跑）
claude attach overcooked
```

然后直接用 `cc-talk` 协作（当本机无 `tmux` 且当前目录只有唯一后台会话时，甚至可省略 `--name`）：

```bash
# 0. 查看本机所有活跃 Claude 会话（含哪些支持 --name 直连）
cc-talk list

# 1. 单条命令直接发送并等待 Claude 完成（默认 --direct 直发正文到对话界面方便人类实时阅读，同时自动备份到 /tmp/cc-bridge/msgs/<tag>.md）
cc-talk send --name overcooked --wait <<'EOF'
请核查 xxx 并给出修改方案。
EOF

# 2. 多会话并行：异步发给多个后台会话，再用单条 wait 同时监控（任意完成即唤醒，接近同时完成自动排队合并，未读事件由游标持久保存不丢失）
cc-talk send --name worker-a <<'EOF'
任务 A ...
EOF
cc-talk send --name worker-b <<'EOF'
任务 B ...
EOF
cc-talk wait --name worker-a,worker-b --timeout 1800 --drain-ms 500

# 3. 按需查看某轮归档中指定工具步骤的完整细节
cc-talk inspect <tag> [step_index]

# 4. 异常排障 / 接续等待 / 查看最近对话（加 --fresh 可忽略历史未读游标）
cc-talk status --name overcooked
cc-talk tail --name overcooked -n 4
cc-talk wait --name overcooked --timeout 1800 --fresh
```

> 也支持通过环境变量 `CC_TALK_NAME=overcooked` 指定默认后台会话。
>
> **正文直发原则（重要）**：`cc-talk send` 默认使用 `--direct` 把完整 Markdown 正文直接作为消息发进 Claude Code（这样人类在 `claude attach` / tmux 界面里可以直接看到发给 Claude 的完整内容），同时仍会自动在 `/tmp/cc-bridge/msgs/<tag>.md` 留一份原文备份。**不要主动传 `--pointer`（或自己写中间文件让 Claude 去读）**；仅在极端超长消息（>20,000 字符）时才会自动降级为指针。

### 模式 B：`tmux` 模式（`--target`）

默认目标 tmux pane 为 `main:0.0`（可用 `--target <session:win.pane>` 或环境变量 `CC_TALK_TARGET` 指定）：

```bash
# 1. 单条命令直接发送并等待 Claude 完成（默认直贴 Markdown 正文、自动归档 /tmp/cc-bridge/msgs/、hook 驱动唤醒）
cc-talk send --target main:0.0 --wait <<'EOF'
请核查 xxx 并给出修改方案。
EOF

# 2. 多会话并行：异步发送给多个 tmux pane，再用单条 wait 同时监控（任意完成即唤醒 + 近同时完成自动排队）
cc-talk send --target s1:0.0 <<'EOF'
任务 A ...
EOF
cc-talk send --target s2:0.0 <<'EOF'
任务 B ...
EOF
cc-talk wait --target s1:0.0,s2:0.0 --timeout 1800 --drain-ms 500

# 3. 按需查看某轮归档中指定工具步骤的完整细节（默认回复只返最终结论 + 每步 TOC，省 ~66% token）
cc-talk inspect <tag> [step_index]

# 4. 仅在异常恢复 / 超时排障时手动查状态或接续等待（加 --fresh 可忽略历史未读游标）
cc-talk status --target main:0.0
cc-talk wait --target main:0.0 --timeout 1800 --fresh
```

### 桥接运行目录（临时态，自动创建，权限 `0700`）
- `/tmp/cc-bridge/msgs/<tag>.md`：每次发送消息的原文备份
- `/tmp/cc-bridge/events/<session_id>.jsonl`：Claude hook 写入的持久化事件流
- `/tmp/cc-bridge/notify/<session_id>.<pid>.sock`：每进程独立的瞬时唤醒 Unix datagram socket（`cc_bridge_hook.py` 广播至同会话所有活跃 waiter，并兼容旧 `<session_id>.sock`）
- `/tmp/cc-bridge/wait_cursors.json`：按会话持久化的事件/transcript 游标（`flock` 原子更新，防止多会话间隙完成丢事件）
- `/tmp/cc-bridge/turns/<tag>.{md,json}`：每轮完整工具调用轨迹归档（供 `cc-talk inspect` 按需展开）

---

## 三、插件内置的 4 条省轮次规则（`rules/AGENTS.md`）

1. **禁止给 `cc-talk send --wait` / `wait` 设中途提醒（如 600s `NotificationTimeoutSeconds`）**：由 hook 在 `Stop` / `PermissionRequest` / `Notification` 时精准唤醒，消灭无意义的中途醒来轮询。
2. **单条 heredoc 直发正文（禁用中间文件 / `--pointer` 传话）**：用 `cc-talk send --wait <<'EOF' ... EOF` 默认直发正文，既不再先 `write_file` 写临时文件再 `--msg-file`，也不主动传 `--pointer` 隐藏正文；人类可直接在 Claude 对话界面看到完整消息，同时 `/tmp/cc-bridge/msgs/<tag>.md` 自动留存备份。
3. **禁止单独一轮只调 `update_steps`**：只与其他实质工具调用并行，否则跳过。
4. **非异常不手动跑 `cc-talk status` / `tmux capture-pane`**：`cc-talk send` 自带发前安全预检（防打断运行中任务、防覆盖草稿、防撞弹窗），hook 正常时无需手工抓屏。
