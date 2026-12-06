# Tool-Call & `cc-talk` Turn Efficiency Rules

Follow these four rules strictly to eliminate wasted LLM round-trips:

1. **No mid-wait `NotificationTimeoutSeconds` on `cc-talk`**: When running `cc-talk send --wait` or `cc-talk wait`, omit `NotificationTimeoutSeconds` (or set it `>= 1800` only if a hard safety cap is explicitly needed). Rely on `cc_talk`'s event-driven hooks (`PermissionRequest`, `Notification`, `Stop`) to exit immediately when Claude finishes or needs input — never wake up mid-turn every 10 minutes just to check progress.
2. **Single-call heredoc send (no 3-Call Send Tax)**: Send prompts to Claude in a single `run_command` via stdin heredoc:
   ```bash
   cc-talk send --wait <<'EOF'
   ...message...
   EOF
   ```
   Do **not** first call `write_file` to create a temp/scratch `.md` file and then invoke `cc-talk send --msg-file` (`cc-talk send` reads stdin natively and archives `/tmp/cc-bridge/msgs/<tag>.md` itself).
3. **Never spend a standalone turn on `update_steps`**: Only call `update_steps` in parallel with another substantive tool call in the same turn; if there is no other tool call to pair it with, skip `update_steps`.
4. **No routine `cc-talk status` or `tmux capture-pane` polling**: `cc_talk` hooks (`via=hook | ack=hook`) and `cc-talk send`'s built-in pre-flight checks already detect busy state, drafts, modal prompts, and completion. Do **not** run manual `cc-talk status` or `tmux capture-pane` unless recovering from an actual error, timeout, or abnormal exit.
