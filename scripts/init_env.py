#!/usr/bin/env python3
"""Create .env from .env.example with strong random local secrets (JWT, internal token, DB/broker/admin passwords).

    python scripts/init_env.py            # creates .env (refuses to overwrite an existing one)
    python scripts/init_env.py --force    # regenerate

Azure values are left as placeholders: fill AZURE_OPENAI_* and AZURE_STORAGE_CONNECTION_STRING yourself.
"""
import os
import secrets
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GENERATED = {"JWT_SECRET": 48, "INTERNAL_SERVICE_TOKEN": 40, "POSTGRES_PASSWORD": 24, "RABBITMQ_PASSWORD": 24, "ADMIN_PASSWORD": 16}


def main():
    target = os.path.join(ROOT, ".env")
    if os.path.exists(target) and "--force" not in sys.argv:
        sys.exit(".env already exists; use --force to regenerate it")
    lines = []
    for line in open(os.path.join(ROOT, ".env.example"), encoding="utf-8"):
        key = line.split("=", 1)[0].strip()
        if key in GENERATED and not line.lstrip().startswith("#"):
            value = secrets.token_hex(GENERATED[key] // 2)
            line = f"{key}={'Adm' + value if key == 'ADMIN_PASSWORD' else value}\n"
        lines.append(line)
    with open(target, "w", encoding="utf-8") as fh:
        fh.writelines(lines)
    admin_pw = next(l.split("=", 1)[1].strip() for l in lines if l.startswith("ADMIN_PASSWORD="))
    print(f"Created {target} with random local secrets.")
    print(f"ADMIN login: admin@kestrelbank.example / {admin_pw}")
    print("Next: put your Azure OpenAI and Blob Storage values into .env, then run: docker compose up --build -d")


if __name__ == "__main__":
    main()
