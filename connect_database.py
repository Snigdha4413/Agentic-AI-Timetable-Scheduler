"""Connects the app to a hosted Postgres database (Supabase), step by step.

  python connect_database.py

Asks for the address and the password separately, tests them, says in plain words what is
wrong, then offers to copy college.db across and to save the address in .streamlit/secrets.toml
(which git ignores). The password is never printed.
"""
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

import psycopg2

HERE = Path(__file__).resolve().parent
SECRETS = HERE / ".streamlit" / "secrets.toml"


def read_address(text):
    """-> (dict(user, host, port, name), problem). Whatever stands in for the password is ignored."""
    text = (text or "").strip().strip("'\"")
    m = re.search(r"postgres(?:ql)?://([^:/@\s]+)(?::.*)?@([^@/:\s]+)(?::(\d+))?/([\w-]+)", text)
    if not m:
        return None, "That is not a full address. It must start with postgresql:// and end with /postgres."
    user, host, port, name = m.group(1), m.group(2), int(m.group(3) or 5432), m.group(4)
    if re.match(r"db\.\w+\.supabase\.co$", host):
        return None, "That is the 'Direct connection' address. Choose 'Session pooler' instead."
    if host.endswith("pooler.supabase.com"):
        if "." not in user:
            return None, ("The user name must look like postgres.abcdefgh, but the part after the dot is missing. "
                          "Copy the address again without editing it.")
        port = 5432                                  # 6543 is the transaction pooler on the same host
    return dict(user=user, host=host, port=port, name=name), None


def explain(err):
    t = str(err).lower()
    if "password authentication failed" in t:
        return ("Supabase refused the password. It must be the DATABASE password (Database > Settings), "
                "not the one you sign in to Supabase with.")
    if "tenant" in t or "enotfound" in t:
        return "Supabase does not know this project. Copy the address again from Connect > Session pooler."
    if "translate host" in t:
        return "The server name could not be found. Check your internet, then copy the address again."
    if "timeout" in t or "timed out" in t or "refused" in t:
        return ("The server did not answer. Some college or office networks block databases: try a phone hotspot. "
                "Also check that the Supabase project is not paused.")
    return str(err).strip().splitlines()[0]


def make_url(a, pw):
    return f"postgresql://{a['user']}:{quote(pw, safe='')}@{a['host']}:{a['port']}/{a['name']}"


def save_secret(url):
    lines = SECRETS.read_text(encoding="utf-8-sig").splitlines() if SECRETS.exists() else []
    lines = [x for x in lines if not re.match(r"\s*DATABASE_URL\s*=", x)]
    SECRETS.parent.mkdir(exist_ok=True)
    SECRETS.write_text("\n".join([f'DATABASE_URL = "{url}"'] + lines) + "\n", encoding="utf-8")


def yes(question):
    return input(question + " (y/n): ").strip().lower().startswith("y")


def main():
    while True:
        a, problem = read_address(input("\n1. Paste the Session pooler address, then press Enter:\n> "))
        if a:
            break
        print("   " + problem)
    print(f"   Server {a['host']}, port {a['port']}, user {a['user']}")
    while True:
        pw = input("\n2. Paste the database password, then press Enter (or q to stop):\n> ").strip()
        if pw.lower() == "q":
            sys.exit("Stopped. Nothing was changed.")
        if not pw or "YOUR-PASSWORD" in pw.upper():
            print("   That is not a password.")
            continue
        print(f"   Trying a password of {len(pw)} characters...")
        try:
            psycopg2.connect(user=a["user"], password=pw, host=a["host"], port=a["port"], dbname=a["name"],
                             connect_timeout=20).close()
            break
        except psycopg2.OperationalError as err:
            print("   Not connected. " + explain(err))
    print("   Connected.")
    url = make_url(a, pw)
    if (HERE / "college.db").exists() and yes("\n3. Copy your local timetable (college.db) into it?"):
        env = {**os.environ, "DATABASE_URL": url}
        done = subprocess.run([sys.executable, "move_to_postgres.py", "college.db"], cwd=HERE, env=env).returncode
        if done:
            print("   It was not copied. The reason is above.")
    if yes("\n4. Save the address in .streamlit/secrets.toml, so the app uses this database from now on?"):
        save_secret(url)
        print("   Saved. Restart the app and open System check: Database should be green.")


if __name__ == "__main__":
    main()
