#!/usr/bin/env python3
"""Run on the server; print a short-lived browser link, never the connector key."""
import argparse
import os

from dotenv import load_dotenv
import httpx


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", default=".env")
    args = parser.parse_args()
    load_dotenv(args.env_file)
    key = os.environ.get("CONNECTOR_API_KEY", "")
    if not key:
        raise SystemExit("CONNECTOR_API_KEY is missing from the selected environment file")
    with httpx.Client(timeout=20, trust_env=False) as client:
        response = client.post("http://127.0.0.1:18090/api/v1/auth/start", headers={"Authorization": "Bearer " + key})
        if response.status_code != 200:
            raise SystemExit(f"Authorization could not start (HTTP {response.status_code}). Check the local service.")
        print("Open this one-time link in your browser within 60 seconds:")
        print(response.json()["connect_url"])


if __name__ == "__main__":
    main()
