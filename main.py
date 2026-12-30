#!/usr/bin/env python3
"""
IMAP Email Monitor and Auto-Reply Script with LLM Integration
Monitors multiple folders for new emails and uses an LLM to generate intelligent support responses.
"""

import argparse
import json
import os
import smtplib
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any, Optional

import anthropic
from imap_tools import AND
from imap_tools import MailBox
from imap_tools import MailMessage

UTC = timezone.utc

# A dead IMAP or SMTP connection must not block the bot forever. imap_tools
# and smtplib both default to no timeout.
NETWORK_TIMEOUT_SECONDS = 60

# A single cycle can legitimately exceed 30 minutes because every LLM call may
# take up to the SDK's 10 minute default, so the watchdog allows the full wait
# between cycles plus a 30 minute grace period before treating the bot as stuck.
WATCHDOG_GRACE_SECONDS = 30 * 60
WATCHDOG_POLL_SECONDS = 60
WATCHDOG_NOTIFY_TIMEOUT_SECONDS = 30

# The IMAP server sometimes drops a login or stalls a read, and the next cycle
# works. Those single failures need no action, so the owner only wants a
# notification when failures persist (wrong password, renamed folder, outage).
# Removing the notification entirely was rejected: the watchdog counts failed
# cycles as progress, so a persistent failure would otherwise be silent.
FAILED_CYCLES_BEFORE_NOTIFICATION = 3

# Global configuration variable
CONFIG: dict[str, Any] = {}

# Monotonic timestamp of the last observed progress, shared with the watchdog
# thread. A single float is safe to read and assign under the GIL.
_last_progress_time = time.monotonic()


# Load configuration from JSON file
def load_config(config_path: str = "config.json") -> dict[str, Any]:
    """Load configuration from specified JSON file."""
    if not os.path.exists(config_path):
        raise FileNotFoundError(f"Configuration file {config_path} not found.")

    with open(config_path, "r") as f:
        return json.load(f)


def load_documentation(file_path: str, config_path: str) -> str:
    """Load documentation content from file."""
    # Make documentation file path relative to config file directory
    config_dir = os.path.dirname(os.path.abspath(config_path))
    doc_file_path = os.path.join(config_dir, file_path)

    if os.path.exists(doc_file_path):
        with open(doc_file_path, "r") as f:
            return f.read()
    else:
        return "Documentation file not found."


def load_state(config_path: str) -> dict[str, Any]:
    """Load the state file containing processed email UIDs and reply history."""
    # Make state file path relative to config file directory
    config_dir = os.path.dirname(os.path.abspath(config_path))
    state_file_path = os.path.join(config_dir, CONFIG["state_file"])

    if os.path.exists(state_file_path):
        with open(state_file_path, "r") as f:
            state = json.load(f)
            # Ensure global replied-to tracking exists.
            if "replied_to_ids" not in state or not isinstance(
                state["replied_to_ids"], list
            ):
                state["replied_to_ids"] = []

            # Ensure each folder has an entry with all required fields
            for folder in CONFIG["folders"]:
                if folder not in state:
                    state[folder] = {
                        "processed_uids": [],
                        "failed_emails": [],
                        "retry_counts": {},
                    }
                else:
                    # Ensure existing folders have all required fields
                    if "failed_emails" not in state[folder]:
                        state[folder]["failed_emails"] = []
                    if "retry_counts" not in state[folder]:
                        state[folder]["retry_counts"] = {}
            return state
    # Initialize state for all folders with all required fields
    return {
        "replied_to_ids": [],
        **{
            folder: {"processed_uids": [], "failed_emails": [], "retry_counts": {}}
            for folder in CONFIG["folders"]
        },
    }


def save_state(state: dict[str, Any], config_path: str) -> None:
    """Save the state file with processed email UIDs and reply history."""
    # Make state file path relative to config file directory
    config_dir = os.path.dirname(os.path.abspath(config_path))
    state_file_path = os.path.join(config_dir, CONFIG["state_file"])

    with open(state_file_path, "w") as f:
        json.dump(state, f, indent=2)


def send_notification(body: str, title: str = "Support bot error") -> None:
    """Send a push notification via ntfy. Does nothing if ntfy_url is not set.

    Failures are caught and logged here so a notification problem can never
    affect monitoring or retry behavior.
    """
    ntfy_url = CONFIG.get("ntfy_url")
    if not ntfy_url:
        return

    try:
        request = urllib.request.Request(
            ntfy_url,
            data=body.encode("utf-8"),
            headers={"Title": title},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10):
            pass
    except Exception as e:
        # Print only the exception type (and HTTP status), never its text: the
        # text can contain the URL or parts of it, and the topic name is a secret.
        detail = type(e).__name__
        if isinstance(e, urllib.error.HTTPError):
            detail += f" (HTTP {e.code})"
        print(f"Warning: could not send notification: {detail}")


def record_progress() -> None:
    """Record that the main loop made progress, for the watchdog to observe."""
    global _last_progress_time
    _last_progress_time = time.monotonic()


def start_watchdog(stall_limit_seconds: float) -> None:
    """Start the daemon thread that kills the process when progress stalls."""
    record_progress()

    def watch() -> None:
        while True:
            time.sleep(WATCHDOG_POLL_SECONDS)
            stalled_for = time.monotonic() - _last_progress_time
            if stalled_for > stall_limit_seconds:
                # send_notification's socket timeout does not bound DNS
                # resolution, so run it in its own thread and cap the wait.
                notify_thread = threading.Thread(
                    target=send_notification,
                    args=(
                        "No progress for "
                        f"{int(stalled_for // 60)} minutes; exiting so Docker "
                        "restarts the bot.",
                        "Support bot stalled",
                    ),
                    daemon=True,
                )
                notify_thread.start()
                notify_thread.join(timeout=WATCHDOG_NOTIFY_TIMEOUT_SECONDS)
                # sys.exit only stops the thread. os._exit ends the process so
                # Docker's restart policy can start the bot again.
                os._exit(1)

    threading.Thread(target=watch, daemon=True).start()


def generate_reply_content(
    original_email: MailMessage, folder_name: str, config_path: str
) -> dict[str, Optional[str]]:
    """
    Use an LLM to generate an intelligent support response.

    Args:
        original_email: MailMessage object from imap_tools
        folder_name: Name of the folder being processed
        config_path: Path to the config file

    Returns:
        dict with 'subject', 'body', and optionally 'html' keys
    """
    # Get folder-specific configuration
    folder_config = CONFIG["folders"].get(folder_name, {})
    documentation_file = folder_config.get("documentation_file")
    custom_prompt = folder_config.get("prompt", "")

    # Load documentation if available
    documentation = ""
    if documentation_file:
        documentation = load_documentation(documentation_file, config_path)

    # Format the custom prompt with company info
    custom_prompt = custom_prompt.format(
        company_name=CONFIG.get("company_name", "Our Company"),
        support_email=CONFIG.get("support_email", "support@company.com"),
    )

    # Create the prompt for the LLM
    prompt = f"""
{custom_prompt}

Documentation:
{documentation}

Customer Email:
From: {original_email.from_}
Subject: {original_email.subject}
Message:
```
{original_email.text or original_email.html}
```

Please write a helpful and professional response to this customer email. Make sure to:

1. Address their specific questions or concerns.
2. Provide clear and actionable information based on the documentation.
3. Maintain a friendly and professional tone, but don't be condescending or saccharine.
4. Include any relevant links or resources.
5. Take the conversation history into account.
6. Do not use em- or en-dashes. Use normal dashes.
7. Don't sign emails.
8. DO NOT assume things, and DO NOT say you have checked things you haven't. If you don't have access to check something, just don't assume or say anything about it. You MUST NEVER make implicit assumptions that might be wrong.
"""

    # Call the Anthropic API. api_key is required and passed explicitly so the
    # SDK never falls back to ambient ANTHROPIC_API_KEY. The base URL is only
    # passed when configured; otherwise the SDK applies its own default (which
    # includes ANTHROPIC_BASE_URL).
    api_key = CONFIG.get("llm_api_key")
    if not api_key:
        raise ValueError("llm_api_key is missing or empty in the config file.")
    client_kwargs: dict[str, Any] = {
        "api_key": api_key,
        # process_new_emails already retries failed emails; SDK-level retries
        # would multiply that and hide the real attempt count.
        "max_retries": 0,
    }
    llm_base_url = CONFIG.get("llm_base_url")
    if llm_base_url:
        client_kwargs["base_url"] = llm_base_url
    client = anthropic.Anthropic(**client_kwargs)

    request: dict[str, Any] = {
        "model": CONFIG["model"],
        # Thinking tokens count toward max_tokens, and the SDK refuses to make
        # a non-streaming request whose max_tokens is large enough to risk the
        # 10 minute request limit, so 16000 is a safe ceiling for replies.
        "max_tokens": 16000,
        "system": "You are a helpful customer support agent. Always be professional, empathetic, and solution-oriented.",
        "messages": [{"role": "user", "content": prompt}],
    }

    # reasoning_effort is passed through unvalidated: an unknown value is an
    # API error, which is the correct feedback for a bad config value.
    effort = CONFIG.get("reasoning_effort", "medium")
    if effort:
        request["thinking"] = {"type": "adaptive"}
        request["output_config"] = {"effort": effort}

    response = client.messages.create(**request)

    # A truncated response is not a usable reply, and a blank one must never
    # reach the customer. Raising here makes process_new_emails count the
    # failure and retry instead.
    if response.stop_reason == "max_tokens":
        raise RuntimeError(
            f"Reply was truncated at max_tokens ({request['max_tokens']})"
        )

    # Thinking blocks carry no reply text, so only text blocks are joined.
    reply_body = "".join(
        block.text for block in response.content if block.type == "text"
    )

    if not reply_body.strip():
        raise RuntimeError("Model returned an empty reply")

    return {
        "subject": f"Re: {original_email.subject}",
        "body": reply_body,
        "html": None,  # You could convert to HTML if needed
    }


def confirm_and_send_reply(
    original_email: MailMessage,
    reply_content: dict[str, Optional[str]],
    folder_name: str,
    confirm: bool,
) -> bool:
    """Print the reply and ask for confirmation before sending if confirm flag is True."""
    # Check if send_emails is configured. If not present, default to dry-run mode.
    send_emails = CONFIG.get("send_emails", False)

    if confirm:
        # Show the email and ask for confirmation
        print("\n" + "=" * 60)
        print("PROPOSED EMAIL RESPONSE:")
        print("=" * 60)
        print(f"To: {original_email.from_}")
        print(f"From: {CONFIG['email']}")
        print(f"Subject: {reply_content['subject']}")
        print("-" * 60)
        print("Body:")
        print(reply_content["body"])
        print("=" * 60)

        # Ask for confirmation.
        while True:
            response = input("\nSend this email? (y/n): ").strip().lower()
            if response == "y":
                if send_emails:
                    print("Sending...")
                    send_reply(original_email, reply_content, folder_name)
                else:
                    print("DRY RUN: Email would be sent (send_emails is false)")
                return True
            elif response == "n":
                print("Email cancelled.")
                return False
            else:
                print("Please enter 'y' or 'n'.")
    else:
        # Without confirmation mode
        if send_emails:
            print(
                f"\nSending reply to {original_email.from_} for: {original_email.subject}"
            )
            send_reply(original_email, reply_content, folder_name)
        else:
            # Dry run mode - just print the email
            print("\n" + "=" * 60)
            print("DRY RUN MODE (send_emails is false)")
            print("=" * 60)
            print(f"To: {original_email.from_}")
            print(f"From: {CONFIG['email']}")
            print(f"Subject: {reply_content['subject']}")
            print("-" * 60)
            print("Body:")
            print(reply_content["body"])
            print("=" * 60)
            print("Email NOT sent - dry run mode\n")
        return True


def send_reply(
    original_email: MailMessage,
    reply_content: dict[str, Optional[str]],
    folder_name: str,
) -> None:
    """Send a reply to the original email with proper headers."""
    # Create message
    msg = MIMEMultipart("mixed")

    # Set headers for proper threading
    subject = reply_content["subject"]
    assert subject is not None, "Reply subject cannot be None"
    msg["Subject"] = subject
    msg["From"] = CONFIG["email"]
    msg["To"] = original_email.from_
    msg["In-Reply-To"] = original_email.headers.get("message-id", [""])[0]
    msg["References"] = original_email.headers.get("message-id", [""])[0]
    msg["Date"] = datetime.now(UTC).strftime("%a, %d %b %Y %H:%M:%S +0000")
    msg["Message-ID"] = f"<{datetime.now(UTC).timestamp()}.{CONFIG['email']}>"

    # Add body
    body = MIMEMultipart("alternative")
    body_text = reply_content["body"]
    assert body_text is not None, "Reply body cannot be None"
    body.attach(MIMEText(body_text, "plain"))

    html_content = reply_content.get("html")
    if html_content:
        body.attach(MIMEText(html_content, "html"))

    msg.attach(body)

    # Send email
    with smtplib.SMTP(
        CONFIG["smtp_server"],
        CONFIG["smtp_port"],
        timeout=NETWORK_TIMEOUT_SECONDS,
    ) as server:
        server.starttls()
        server.login(CONFIG["email"], CONFIG["password"])
        server.send_message(msg)

    print(f"Reply sent to {original_email.from_} for: {original_email.subject}")

    # Save to the same folder as the original message
    try:
        # Convert message to string for IMAP
        msg_string = msg.as_string()

        # Connect to IMAP to save the sent message
        with MailBox(CONFIG["imap_server"], timeout=NETWORK_TIMEOUT_SECONDS).login(
            CONFIG["email"], CONFIG["password"]
        ) as mailbox:
            # Set the folder to the same as the original message
            try:
                mailbox.folder.set(folder_name)
            except Exception as e:
                print(f"Warning: Could not access folder '{folder_name}': {str(e)}")
                return

            # Append the message to the same folder as the original
            # Use bytes and timezone-aware datetime to avoid compatibility issues
            mailbox.append(
                msg_string.encode(),
                folder_name,
                dt=datetime.now(UTC),
                flag_set=["\\Seen"],
            )
            print(f"Reply saved to '{folder_name}' folder")

    except Exception as e:
        print(f"Warning: Could not save to folder '{folder_name}': {str(e)}")


def process_new_emails(
    mailbox: MailBox,
    folder_name: str,
    folder_state: dict[str, Any],
    replied_to_state: list[str],
    config_path: str,
    confirm: bool,
    debug: bool,
) -> tuple[int, bool, int, int, int]:
    """Check for new emails and process them for a specific folder.

    Returns (processed_count, state_changed, message_count, attempted_count,
    failed_count).
    """
    processed_count = 0
    attempted_count = 0
    failed_count = 0
    state_changed = False
    max_retries = 3  # Total of 3 attempts (initial + 2 retries)

    # Fetch all emails once to avoid multiple IMAP fetches.
    if debug:
        print(f"[debug] Fetching all messages in '{folder_name}'...")
    all_emails: list[MailMessage] = []
    for msg in mailbox.fetch(AND(all=True)):
        all_emails.append(msg)
        record_progress()
    sent_emails: list[MailMessage] = []
    sent_folders: list[str] = []
    sent_folder_value = CONFIG.get("sent_folders", CONFIG.get("sent_folder"))
    if isinstance(sent_folder_value, str):
        sent_folders = [sent_folder_value]
    elif isinstance(sent_folder_value, list):
        sent_folders = [f for f in sent_folder_value if isinstance(f, str)]
    sent_lookback_days = CONFIG.get("sent_lookback_days", 2)
    sent_since_date = None
    try:
        sent_lookback_days_int = int(sent_lookback_days)
        if sent_lookback_days_int > 0:
            sent_since_date = (
                datetime.now(UTC) - timedelta(days=sent_lookback_days_int)
            ).date()
    except (TypeError, ValueError):
        sent_since_date = None

    if sent_folders:
        if debug and sent_since_date:
            print(
                "[debug] Sent lookback: "
                f"{sent_lookback_days} day(s) since {sent_since_date.isoformat()}"
            )
        for sent_folder in sent_folders:
            if sent_folder == folder_name:
                continue
            try:
                if debug:
                    print(
                        f"[debug] Fetching all messages in sent folder '{sent_folder}'..."
                    )
                mailbox.folder.set(sent_folder)
                fetched: list[MailMessage] = []
                if sent_since_date:
                    sent_criteria = AND(all=True, sent_date_gte=sent_since_date)
                else:
                    sent_criteria = AND(all=True)
                for msg in mailbox.fetch(sent_criteria):
                    fetched.append(msg)
                    record_progress()
                sent_emails.extend(fetched)
                if debug:
                    print(
                        "[debug] Fetched "
                        f"{len(fetched)} message(s) from sent folder '{sent_folder}'"
                    )
            except Exception as e:
                if debug:
                    print(
                        f"[debug] Could not fetch sent folder '{sent_folder}': {str(e)}"
                    )
        try:
            mailbox.folder.set(folder_name)
        except Exception:
            pass

    if debug:
        print(f"[debug] Fetched {len(all_emails)} message(s) in '{folder_name}'")

    # Build a set of message IDs that have already been replied to by the bot's
    # address. This catches both auto-replies and manual replies from the same
    # account.
    replied_to_ids = set(replied_to_state)
    new_replied_to_ids: set[str] = set()
    replied_to_map: dict[str, list[tuple[str, str]]] = {}
    for msg in all_emails + sent_emails:
        if debug:
            msg_id = msg.headers.get("message-id", [""])[0].strip()
            in_reply_to = msg.headers.get("in-reply-to", [""])[0].strip()
            print(
                "[debug] Message: "
                f"uid={msg.uid} "
                f"message-id={msg_id or '<missing>'} "
                f"in-reply-to={in_reply_to or '<none>'} "
                f"from={msg.from_ or '<missing>'} "
                f"subject={msg.subject or '<no subject>'}"
            )
        if msg.from_ == CONFIG["email"]:
            in_reply_to = msg.headers.get("in-reply-to", [""])[0]
            if in_reply_to:
                in_reply_to = in_reply_to.strip()
                if in_reply_to not in replied_to_ids:
                    new_replied_to_ids.add(in_reply_to)
                replied_to_ids.add(in_reply_to)
                reply_msg_id = msg.headers.get("message-id", [""])[0].strip()
                replied_to_map.setdefault(in_reply_to, []).append(
                    (reply_msg_id, msg.subject or "")
                )
                if debug:
                    print(
                        "[debug] Reply seen: "
                        f"message-id={reply_msg_id or '<missing>'} "
                        f"in-reply-to={in_reply_to} "
                        f"subject={msg.subject or '<no subject>'}"
                    )

    if new_replied_to_ids:
        replied_to_state.extend(sorted(new_replied_to_ids))
        state_changed = True

    for msg in all_emails:
        uid_str = str(msg.uid)  # Convert to string for JSON serialization

        # Check if we've already successfully processed this email
        if msg.uid in folder_state["processed_uids"]:
            if debug:
                msg_id = msg.headers.get("message-id", [""])[0].strip()
                print(
                    "[debug] Already processed (state): "
                    f"uid={msg.uid} message-id={msg_id or '<missing>'}"
                )
            continue

        # Skip emails sent by the bot itself
        if msg.from_ == CONFIG["email"]:
            if debug:
                msg_id = msg.headers.get("message-id", [""])[0].strip()
                print(
                    "[debug] Skipping bot-sent message: "
                    f"uid={msg.uid} message-id={msg_id or '<missing>'}"
                )
            continue

        msg_id = msg.headers.get("message-id", [""])[0]
        if debug:
            print(
                "[debug] Inspecting: "
                f"uid={msg.uid} "
                f"message-id={msg_id or '<missing>'} "
                f"subject={msg.subject or '<no subject>'}"
            )

        # Skip emails that already have a reply from the bot's address.
        if msg_id and msg_id in replied_to_ids:
            if debug:
                replies = replied_to_map.get(msg_id, [])
                reply_details = ", ".join(
                    f"{reply_id or '<missing>'} ({reply_subject or '<no subject>'})"
                    for reply_id, reply_subject in replies
                )
                print(
                    "[debug] Skipping replied-to message: "
                    f"message-id={msg_id} "
                    f"replies=[{reply_details or 'none'}]"
                )
                print(
                    "[debug] Marking processed in state: "
                    f"uid={msg.uid} message-id={msg_id or '<missing>'}"
                )
            folder_state["processed_uids"].append(msg.uid)
            processed_count += 1
            continue

        # Check retry count
        retry_count = folder_state["retry_counts"].get(uid_str, 0)

        # Skip if we've exceeded max retries
        if retry_count >= max_retries:
            continue

        if debug:
            print(
                "[debug] Processing: "
                f"uid={msg.uid} "
                f"message-id={msg_id or '<missing>'} "
                f"subject={msg.subject or '<no subject>'}"
            )

        print(f"\nEmail detected in '{folder_name}':")
        print(f"  From: {msg.from_}")
        print(f"  Subject: {msg.subject}")
        print(f"  Date: {msg.date}")
        if retry_count > 0:
            print(f"  Retry attempt: {retry_count}/{max_retries - 1}")

        attempted_count += 1
        try:
            # Generate reply content using folder-specific configuration
            reply_content = generate_reply_content(msg, folder_name, config_path)

            # Send the reply with or without confirmation based on flag
            confirm_and_send_reply(msg, reply_content, folder_name, confirm)

            # Mark as successfully processed
            folder_state["processed_uids"].append(msg.uid)
            if debug:
                print(
                    "[debug] Added to processed_uids: "
                    f"uid={msg.uid} message-id={msg_id or '<missing>'}"
                )
            # Remove from retry counts if it was there
            if uid_str in folder_state["retry_counts"]:
                del folder_state["retry_counts"][uid_str]
            processed_count += 1

        except Exception as e:
            failed_count += 1
            # Increment retry count
            folder_state["retry_counts"][uid_str] = retry_count + 1
            # retry_counts/failed_emails changed, so this cycle must save state.
            state_changed = True

            # Log detailed error information
            error_msg = (
                f"Error processing email {msg.uid} in folder '{folder_name}': {str(e)}"
            )
            print(f"\n{error_msg}")

            # If this was the last retry, mark as permanently failed
            if folder_state["retry_counts"][uid_str] >= max_retries:
                print(
                    f"  Maximum retries ({max_retries}) reached. Marking as permanently failed."
                )

                # Track failed emails in state
                if "failed_emails" not in folder_state:
                    folder_state["failed_emails"] = []

                folder_state["failed_emails"].append(
                    {
                        "uid": msg.uid,
                        "timestamp": datetime.now(UTC).isoformat(),
                        "error": str(e),
                        "subject": msg.subject,
                        "from": msg.from_,
                        "retry_count": max_retries,
                    }
                )

                # Owner requirement: no PII in notifications.
                # smtplib.SMTPRecipientsRefused includes the recipient address in
                # its text, so redact the sender before sending.
                error_text = str(e)
                if msg.from_:
                    error_text = error_text.replace(msg.from_, "<redacted>")
                send_notification(
                    f"Gave up on email UID {msg.uid} in folder '{folder_name}' "
                    f"after {max_retries} attempts: {type(e).__name__}: "
                    f"{error_text[:300]}"
                )
            else:
                remaining_retries = max_retries - folder_state["retry_counts"][uid_str]
                print(f"  Will retry {remaining_retries} more time(s) in future runs.")

        record_progress()

    if processed_count > 0:
        state_changed = True

    return (
        processed_count,
        state_changed,
        len(all_emails),
        attempted_count,
        failed_count,
    )


def main(
    config_path: str, confirm: bool, once: bool = False, debug: bool = False
) -> None:
    """Main monitoring loop."""

    print("Starting AI-powered email support monitor...")
    print(f"Server: {CONFIG['imap_server']}")
    print(f"Account: {CONFIG['email']}")
    print(f"Monitoring folders: {', '.join(CONFIG['folders'].keys())}")
    print(f"Check interval: {CONFIG['check_interval']} seconds")
    print(f"AI Model: {CONFIG['model']}")

    # Reasoning effort (defaults to "medium" if omitted; null/None disables)
    reasoning_effort = CONFIG.get("reasoning_effort", "medium")
    print(f"Reasoning effort: {reasoning_effort}")

    # LLM base URL override (config only)
    llm_base_url = CONFIG.get("llm_base_url")
    if llm_base_url:
        print(f"LLM base URL: {llm_base_url}")

    print(f"Company: {CONFIG.get('company_name', 'Not specified')}")
    print(
        f"Email mode: {'SENDING EMAILS' if CONFIG.get('send_emails', False) else 'DRY RUN (not sending emails)'}"
    )
    print(f"Notifications: {'enabled' if CONFIG.get('ntfy_url') else 'disabled'}")
    if debug:
        print("Debug logging: enabled")
    print("-" * 50)

    # Print folder prompts configuration
    print("\nFolder Prompts Configuration:")
    print("=" * 50)
    company_name = CONFIG.get("company_name", "Our Company")
    support_email = CONFIG.get("support_email", "support@company.com")

    for folder_name, folder_config in CONFIG["folders"].items():
        print(f"\nFolder: {folder_name}")
        print("-" * 30)

        # Get and format the prompt
        prompt_template = folder_config.get("prompt", "No prompt configured")
        formatted_prompt = prompt_template.format(
            company_name=company_name, support_email=support_email
        )

        print(f"Prompt: {formatted_prompt}")

        # Show documentation file if configured
        doc_file = folder_config.get("documentation_file")
        if doc_file:
            print(f"Documentation: {doc_file}")

    print("\n" + "=" * 50)

    if not confirm:
        start_watchdog(CONFIG["check_interval"] + WATCHDOG_GRACE_SECONDS)

    state = load_state(config_path)

    # Lets the owner see that the notification channel works. Sent after the
    # config and state have loaded, so a fatal startup error exits before this
    # point and a restart loop does not send one message per restart.
    send_notification("Support bot started.", "Support bot started")

    consecutive_failed_cycles = 0
    while True:
        cycle_errors: list[str] = []
        try:
            # Connect to mailbox
            with MailBox(CONFIG["imap_server"], timeout=NETWORK_TIMEOUT_SECONDS).login(
                CONFIG["email"], CONFIG["password"]
            ) as mailbox:
                total_processed = 0
                any_state_changed = False

                # Process each configured folder
                for folder_name in CONFIG["folders"]:
                    message_count: Optional[int] = None
                    attempted_count = 0
                    failed_count = 0
                    try:
                        # Select folder
                        mailbox.folder.set(folder_name)

                        # Process new emails for this folder
                        (
                            processed,
                            state_changed,
                            message_count,
                            attempted_count,
                            failed_count,
                        ) = process_new_emails(
                            mailbox,
                            folder_name,
                            state[folder_name],
                            state["replied_to_ids"],
                            config_path,
                            confirm,
                            debug,
                        )
                        total_processed += processed
                        any_state_changed = any_state_changed or state_changed

                        if processed > 0:
                            print(
                                f"  Processed {processed} email(s) in '{folder_name}'"
                            )

                    except Exception as e:
                        print(f"\nError processing folder '{folder_name}': {str(e)}")
                        cycle_errors.append(
                            f"folder '{folder_name}': {type(e).__name__}: "
                            f"{str(e)[:300]}"
                        )
                        continue
                    finally:
                        message_count_text = (
                            "?" if message_count is None else str(message_count)
                        )
                        print(
                            f"{datetime.now(UTC).isoformat()} folder='{folder_name}' "
                            f"messages={message_count_text} new={attempted_count} "
                            f"failed={failed_count}"
                        )
                        record_progress()

                if any_state_changed:
                    save_state(state, config_path)
                if total_processed > 0:
                    print(
                        f"\nTotal: Processed {total_processed} new email(s) across all folders"
                    )

        except Exception as e:
            print(f"\nError: {str(e)}")
            print("Will retry in next interval...")
            cycle_errors.append(f"connection: {type(e).__name__}: {str(e)[:300]}")

        # Notify once per run of failing cycles, when it reaches the threshold.
        consecutive_failed_cycles = consecutive_failed_cycles + 1 if cycle_errors else 0
        if consecutive_failed_cycles == FAILED_CYCLES_BEFORE_NOTIFICATION:
            send_notification("Cycle failed:\n" + "\n".join(cycle_errors))
        record_progress()

        # If running once, break after first iteration
        if once:
            break

        # Wait before next check
        time.sleep(CONFIG["check_interval"])


if __name__ == "__main__":
    # Parse command-line arguments
    parser = argparse.ArgumentParser(
        description="IMAP Email Monitor and Auto-Reply Script with LLM Integration"
    )
    parser.add_argument(
        "-c",
        "--config",
        default="config.json",
        help="Path to configuration file (default: config.json)",
    )
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Ask for confirmation before sending each email (default: send without confirmation)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run one cycle of the monitoring loop and then exit (default: run continuously)",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging of message IDs and reply relationships",
    )
    args = parser.parse_args()

    # Load configuration with specified path
    CONFIG = load_config(args.config)

    try:
        main(args.config, args.confirm, args.once, args.debug)
    except KeyboardInterrupt:
        print("\n\nMonitoring stopped by user.")
    except Exception as e:
        print(f"\n\nFatal error: {str(e)}")
