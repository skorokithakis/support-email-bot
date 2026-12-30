# Support email bot

An automated email support system that monitors IMAP folders and uses AI to generate intelligent customer support responses.

## Features

- Monitors multiple email folders for incoming support requests
- Uses an LLM (Anthropic's API via the official `anthropic` Python SDK) to generate context-aware responses based on product documentation
- Maintains proper email threading for organized conversations
- Tracks processed emails to avoid duplicate responses
- Configurable per-folder documentation and response prompts

## Setup

1. Install dependencies:
   ```bash
   uv sync
   ```

2. Configure the bot by editing `config.json`:
   - Email server settings (IMAP/SMTP)
   - LLM API credentials (`llm_api_key`)
   - Folders to monitor with their documentation files
   - Company information

3. Add your product documentation files to the `support_documentation/` directory

## Running

Start the email monitor:
```bash
uv run python main.py
```

The bot will continuously monitor the configured folders and automatically respond to new emails using AI-generated responses based on your documentation.

## Watchdog

Network calls to IMAP and SMTP have a 60 second timeout so a dead connection raises an error instead of blocking forever. To catch anything else that hangs, a daemon watchdog thread runs unless `--confirm` is used (in that mode the bot waits on `input()` for a human).

The watchdog tracks progress after each email attempted, each folder, and each cycle. If there has been no progress for `check_interval` plus 30 minutes, it sends an ntfy notification titled `Support bot stalled` (with no customer data in the body) and exits the process with `os._exit(1)`. This relies on the container being restarted by Docker's `restart: unless-stopped` policy.

## Configuration

The `config.json` file controls:

### Email settings
- `email` / `password` / `imap_server` / `imap_port` / `smtp_server` / `smtp_port`: Connection details for your email account.
- `check_interval`: Seconds between inbox checks.
- `state_file`: JSON file used to track processed emails.

### LLM settings
- `model`: A plain Anthropic model ID (e.g. `claude-opus-4-6`). This is a breaking change: LiteLLM-style model strings are no longer accepted, so drop the `anthropic/` prefix.
- `llm_api_key`: Anthropic API key. Required, config key only, with no environment variable fallback.
- `llm_base_url` (optional): Custom base URL for an Anthropic-compatible endpoint. Useful for pointing at a self-hosted or proxy upstream. When empty, the SDK falls back to `ANTHROPIC_BASE_URL`; if that is also unset, the default Anthropic endpoint is used.
- `reasoning_effort` (optional): Accepts `"low"`, `"medium"`, `"high"`, `"xhigh"`, or `"max"`; which values a given model supports depends on the model. Defaults to `"medium"` if omitted. Setting it to `null` omits the thinking and effort parameters, so the model's own default applies. The value is not validated by the bot; an unsupported one is rejected by the API.

### Other settings
- `company_name` / `support_email`: Used in response templates.
- `send_emails` (boolean): If `true`, emails will be sent. If `false` or not present, runs in dry-run mode and only prints the replies without sending them.
- `ntfy_url` (optional): Full ntfy topic URL (for example `https://ntfy.sh/example-topic`). When set, the bot sends an ntfy push notification when it starts (so you can see that notifications work), when it gives up on an email after all retries, once when 3 cycles in a row have failed (single transient failures are not reported), and when the watchdog finds the bot stalled. Notifications never include the sender address or subject, and there is no ntfy authentication support. Leave empty or omit to disable notifications.
- `sent_folder` / `sent_folders` (optional): Folder(s) to check for already-sent replies.
- `sent_lookback_days` (optional): How many days back to look in sent folders.

### Per-folder settings
Each key under `folders` corresponds to an IMAP folder name. Each folder entry supports:
- `prompt`: A prompt template for the LLM. Can use `{company_name}` and `{support_email}` placeholders.
- `documentation_file` (optional): Path to a documentation file (relative to the config file) to include as context.
