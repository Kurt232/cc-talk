# Tool-Call & `cc-talk` Turn Efficiency Rules

Follow these four rules strictly to eliminate wasted LLM round-trips:

1. **No mid-wait `NotificationTimeoutSeconds` on `cc-talk`**: When running `cc-talk send --wait` or `cc-talk wait`, omit `NotificationTimeoutSeconds` (or set it `>= 1800` only if a hard safety cap is explicitly needed). Rely on `cc_talk`'s event-driven hooks (`PermissionRequest`, `Notification`, `Stop`) to exit immediately when Claude finishes or needs input — never wake up mid-turn every 10 minutes just to check progress.
2. **Single-call direct heredoc send (no 3-Call Send Tax & no `--pointer` file handoff)**: Send prompts to Claude directly as an inline message in a single `run_command` via stdin heredoc:
   ```bash
   cc-talk send --wait <<'EOF'
   ...message...
   EOF
   ```
   - Do **not** first call `write_file` to create a temp/scratch `.md` file and then invoke `cc-talk send --msg-file` (`cc-talk send` reads stdin natively and automatically archives a backup copy to `/tmp/cc-bridge/msgs/<tag>.md`).
   - Do **not** pass `--pointer` (or ask Claude to read an intermediate file path instead of sending the message directly). Always use the default `--direct` mode so the human observing Claude Code can read the full message inline in the conversation UI while `/tmp/cc-bridge/msgs/<tag>.md` serves as the automatic backup. Reserve `--pointer` strictly for extreme payloads (>20,000 chars) or when the user explicitly asks for it.
3. **Never spend a standalone turn on `update_steps`**: Only call `update_steps` in parallel with another substantive tool call in the same turn; if there is no other tool call to pair it with, skip `update_steps`.
4. **No routine `cc-talk status` or `tmux capture-pane` polling**: `cc_talk` hooks (`via=hook | ack=hook`) and `cc-talk send`'s built-in pre-flight checks already detect busy state, drafts, modal prompts, and completion. Do **not** run manual `cc-talk status` or `tmux capture-pane` unless recovering from an actual error, timeout, or abnormal exit.
