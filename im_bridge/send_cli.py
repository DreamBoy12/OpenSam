"""CLI tool for sending files/messages to IM contacts.

Usage:
    # Send a file to a person on Feishu
    python -m im_bridge.send_cli --platform feishu --to leader --file ./report.pdf

    # Send text to a DingTalk group
    python -m im_bridge.send_cli --platform dingtalk --to team-group --group --text "周报已更新"

    # Send both text and file
    python -m im_bridge.send_cli --platform feishu --to leader --text "这是周报" --file ./report.pdf

    # List contacts
    python -m im_bridge.send_cli --list-contacts
"""

import argparse
import json
import logging
import sys

from .config_loader import load_config
from .sender import IMSender


def main():
    parser = argparse.ArgumentParser(
        description="Send files/messages to DingTalk/Feishu contacts",
    )
    parser.add_argument("--config", default=None, help="Path to config.yaml")
    parser.add_argument("--platform", choices=["dingtalk", "feishu"], help="IM platform")
    parser.add_argument("--to", help="Contact alias, name, or ID")
    parser.add_argument("--group", action="store_true", help="Send to a group chat")
    parser.add_argument("--text", default="", help="Text message to send")
    parser.add_argument("--file", default="", help="File path to send")
    parser.add_argument("--list-contacts", action="store_true", help="List all contacts and exit")
    args = parser.parse_args()

    config = load_config(args.config)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    sender = IMSender(config)

    if args.list_contacts:
        contacts = sender.list_contacts()
        print(json.dumps(contacts, indent=2, ensure_ascii=False))
        return

    if not args.platform:
        parser.error("--platform is required (dingtalk or feishu)")
    if not args.to:
        parser.error("--to is required (contact alias, name, or ID)")
    if not args.text and not args.file:
        parser.error("Must provide --text or --file (or both)")

    result = sender.send(
        platform=args.platform,
        target=args.to,
        text=args.text,
        file_path=args.file,
        is_group=args.group,
    )

    if result.success:
        print(f"[OK] {result.message}")
    else:
        print(f"[FAIL] {result.message}", file=sys.stderr)
        if result.detail:
            print(f"  Detail: {result.detail}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
