import argparse
import json
import os
from pathlib import Path
from uuid import uuid4

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description="Клиент Bank Statement Agent")
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--client", default="alice")
    parser.add_argument("--session")
    parser.add_argument("--message")
    parser.add_argument("--prepare-flag", action="store_true")
    parser.add_argument("--confirm")
    parser.add_argument("--reject", action="store_true")
    parser.add_argument("--state", action="store_true")
    parser.add_argument("--key", default=None)
    args = parser.parse_args()
    load_dotenv(ROOT / ".env")
    tokens = json.loads(os.getenv("AUTH_TOKENS", "{}"))
    token = next((token for token, value in tokens.items() if value["client_id"] == args.client), None)
    if not token:
        parser.error("Клиент отсутствует в AUTH_TOKENS")
    if (args.confirm or args.state) and not args.session:
        parser.error("Для confirm/state нужен --session")
    with httpx.Client(
        base_url=args.url, headers={"Authorization": "Bearer " + token}, timeout=70, trust_env=False
    ) as client:
        sid = args.session
        if sid is None:
            response = client.post("/sessions")
            response.raise_for_status()
            sid = response.json()["session_id"]
            print("session_id:", sid)
        if args.message:
            body = {"text": args.message}
            if args.prepare_flag:
                body["action_intent"] = "flag_subscription"
            response = client.post(
                f"/sessions/{sid}/messages", json=body, headers={"Idempotency-Key": args.key or uuid4().hex}
            )
        elif args.confirm:
            response = client.post(
                f"/sessions/{sid}/confirm",
                json={"action_id": args.confirm, "decision": "reject" if args.reject else "approve"},
                headers={"Idempotency-Key": args.key or uuid4().hex},
            )
        else:
            response = client.get(f"/sessions/{sid}")
        print(json.dumps(response.json(), ensure_ascii=False, indent=2))
        return 0 if response.is_success else 1


if __name__ == "__main__":
    raise SystemExit(main())
