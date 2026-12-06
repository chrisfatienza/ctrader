#!/usr/bin/env python3
"""Generate local service secrets without printing them or overwriting a config."""
import argparse
import os
from pathlib import Path
import secrets

from cryptography.fernet import Fernet


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path(".env"))
    args = parser.parse_args()
    template = (Path(__file__).resolve().parents[1] / ".env.example").read_text()
    template = template.replace("CONNECTOR_API_KEY=\n", "CONNECTOR_API_KEY=" + secrets.token_urlsafe(48) + "\n")
    template = template.replace("TOKEN_ENCRYPTION_KEY=\n", "TOKEN_ENCRYPTION_KEY=" + Fernet.generate_key().decode() + "\n")
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(template)
    print(f"Created {args.output}. Set the cTrader application credentials locally before starting the service.")


if __name__ == "__main__":
    main()
