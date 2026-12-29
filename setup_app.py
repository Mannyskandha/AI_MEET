"""One-time setup. Safe to run again: it keeps existing settings and prints the access codes."""
import json
import secrets
from pathlib import Path

ROOT = Path(__file__).parent
CONFIG = ROOT / "config.json"


def ask(question, default=""):
    while True:
        answer = input(f"{question}{f' [{default}]' if default else ''}: ").strip() or default
        if answer:
            return answer


def save(config):
    CONFIG.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")


def create_config():
    config = {
        "team_name": ask("Team name, used in the subject and signature", "AI Engineering Team"),
        "manager_name": ask("How to address the manager, for example 'Manager' or their name", "Manager"),
        "manager_email": ask("Manager's email address"),
        "members": [],
        "secret_key": secrets.token_urlsafe(32),
        "host": "127.0.0.1",
        "port": 8000,
    }
    print("\nUse real names so the app can identify and preserve named participants in the manager's email.")
    while len(config["members"]) < 4:
        name = ask(f"Name of team member {len(config['members']) + 1} of 4")
        if name in [m["name"] for m in config["members"]]:
            print("That name is already used.")
        else:
            config["members"].append({"name": name, "code": secrets.token_urlsafe(9)})
    save(config)
    return config


def main():
    config = json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else create_config()
    print("\nAccess codes (also stored in config.json):")
    for m in config["members"]:
        print(f"  {m['name']}: {m['code']}")

    print("\nSetup complete. Start the app with: .venv\\Scripts\\python app.py")


if __name__ == "__main__":
    main()
