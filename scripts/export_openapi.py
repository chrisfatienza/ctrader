#!/usr/bin/env python3
"""Export the public schema without loading real application credentials."""
import json
from pathlib import Path
import sys

from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import Settings
from app.main import create_app


def main():
    cfg = Settings(client_id="schema-placeholder", client_secret="schema-placeholder",
                   api_key="schema-placeholder-" + "x" * 32, encryption_key=Fernet.generate_key().decode())
    schema = create_app(cfg).openapi()
    schema["servers"] = [{"url": "http://127.0.0.1:18090", "description": "Private backend, accessed from the web server"}]
    destination = Path(__file__).resolve().parents[1] / "openapi.json"
    destination.write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n")
    print(f"Exported {len(schema['paths'])} API paths to {destination.name}")


if __name__ == "__main__":
    main()
