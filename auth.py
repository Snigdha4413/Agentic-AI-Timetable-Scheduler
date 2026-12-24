"""Sign-in and roles. Passwords are stored only as salted PBKDF2 hashes."""
import hashlib
import hmac
import os
import secrets

from sqlalchemy import delete, insert
from sqlalchemy.exc import IntegrityError

import db
from constants import ROLES

ITERATIONS = 240_000
ALLOWED = {
    "viewer": {"view"},
    "coordinator": {"view", "book", "cancel_own"},
    "admin": {"view", "book", "cancel_own", "cancel_any", "import", "generate", "users"},
}


def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt}${digest.hex()}"


def verify_password(password, stored):
    try:
        _, iters, salt, digest = stored.split("$")
        got = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iters))
        return hmac.compare_digest(got.hex(), digest)
    except (ValueError, AttributeError):
        return False


PENDING = "pending"           # asked for an account; cannot sign in until an admin approves
MAX_PENDING = 200             # stops a stranger filling the list


def create_user(engine, email, password, role, department=None, temporary=False):
    """-> (ok, message). `temporary`: the person must choose their own password first."""
    email = (email or "").strip().lower()
    if "@" not in email:
        return False, "Enter a valid email address."
    if role not in ROLES:
        return False, f"Role must be one of: {', '.join(ROLES)}."
    if len(password or "") < 8:
        return False, "Password must be at least 8 characters."
    if db.q(engine, "select 1 from users where email=:e", e=email):
        return False, f"{email} already has an account."
    with engine.begin() as c:
        c.execute(insert(db.users).values(email=email, pw_hash=hash_password(password),
                                          role=role, department=department or None,
                                          must_change=bool(temporary)))
    return True, f"Created {role} account for {email}."


def sign_up_mode(engine):
    """open: sign up and in at once, as a viewer | approval: an admin approves | off."""
    mode = db.get_setting(engine, "sign_up", "open")
    return mode if mode in ("open", "approval", "off") else "open"


def request_account(engine, email, password, department=None):
    """Someone signs up. They choose their own password but have no access until approved.
    The answer is the same whether or not the email has an account, so nobody can probe for emails."""
    email = (email or "").strip().lower()
    if "@" not in email or len(email) > 120:
        return False, "Enter a valid email address."
    if len(password or "") < 8:
        return False, "Password must be at least 8 characters."
    if db.q(engine, "select count(*) as n from users where role=:r", r=PENDING)[0]["n"] >= MAX_PENDING:
        return False, "Too many requests are waiting. Ask the timetable committee to add you."
    hashed = hash_password(password)
    if not db.q(engine, "select 1 from users where email=:e", e=email):
        try:
            with engine.begin() as c:
                c.execute(insert(db.users).values(email=email, pw_hash=hashed, role=PENDING,
                                                  department=department or None, must_change=False))
        except IntegrityError:                           # pressed twice
            pass
    return True, ("Request sent. You can sign in with this email and password once the timetable "
                  "committee approves it.")


def set_role(engine, email, role, department=None):
    """Approve a request, or change what someone may do. -> (ok, message)."""
    if role not in ROLES:
        return False, f"Role must be one of: {', '.join(ROLES)}."
    admins = [a["email"] for a in db.q(engine, "select email from users where role='admin'")]
    if admins == [email] and role != "admin":
        return False, "This is the only admin account, so it must stay an admin."
    db.run(engine, "update users set role=:r, department=:d where email=:e", r=role, d=department or None, e=email)
    return True, f"{email} is now a {role}."


def set_password(engine, email, password, temporary=False):
    if len(password or "") < 8:
        return False, "Password must be at least 8 characters."
    email = email.strip().lower()
    with engine.begin() as c:
        c.execute(db.users.update().where(db.users.c.email == email).values(
            pw_hash=hash_password(password), must_change=bool(temporary)))
    if temporary:                                        # a reset also lifts the wrong-password lock
        db.set_setting(engine, f"login_fail:{email}", "0|0")
    return True, "Password changed."


def change_own_password(engine, email, current, new, again):
    """-> (ok, message). Asks for the current password, in case the screen was left open."""
    row = db.q(engine, "select pw_hash from users where email=:e", e=email)
    if not row or not verify_password(current or "", row[0]["pw_hash"]):
        return False, "The current password is not correct."
    if new != again:
        return False, "The two new passwords are not the same."
    if new == current:
        return False, "Choose a password different from the current one."
    return set_password(engine, email, new)


def remove_user(engine, email):
    admins = db.q(engine, "select email from users where role='admin'")
    if [a["email"] for a in admins] == [email]:
        return False, "This is the only admin account, so it cannot be removed."
    with engine.begin() as c:
        c.execute(delete(db.users).where(db.users.c.email == email))
    return True, f"Removed {email}."


MAX_FAILS = 5                 # wrong passwords in a row before the account is locked
LOCK_MINUTES = 15


def _fails(engine, email):
    raw = db.get_setting(engine, f"login_fail:{email}", "") or ""
    try:
        n, since = raw.split("|")
        return int(n), float(since)
    except ValueError:
        return 0, 0.0


def locked_for(engine, email):
    """Minutes left before this email may try again (0 = not locked)."""
    import time
    email = (email or "").strip().lower()
    n, since = _fails(engine, email)
    if n < MAX_FAILS:
        return 0
    left = LOCK_MINUTES * 60 - (time.time() - since)
    return max(0, int(left // 60) + 1) if left > 0 else 0


def check_login(engine, email, password):
    """-> user dict (email, role, department) or None. After MAX_FAILS wrong
    passwords the email is locked for LOCK_MINUTES (even the right password
    is refused then), which stops password guessing."""
    import time
    email = (email or "").strip().lower()
    if locked_for(engine, email):
        return None
    rows = db.q(engine, "select email, pw_hash, role, department from users where email=:e", e=email)
    if rows and verify_password(password or "", rows[0]["pw_hash"]):
        if _fails(engine, email)[0]:
            db.set_setting(engine, f"login_fail:{email}", "0|0")
        return {k: rows[0][k] for k in ("email", "role", "department")}
    n, since = _fails(engine, email)
    if n >= MAX_FAILS:                     # the lock ran out: start counting again
        n = 0
    db.set_setting(engine, f"login_fail:{email}", f"{n + 1}|{time.time()}")
    return None


def ensure_admin(engine, email=None, password=None):
    """Create the first admin from ADMIN_EMAIL / ADMIN_PASSWORD if there is none.
    -> message describing what happened (or None if an admin already exists)."""
    if db.q(engine, "select 1 from users where role='admin' limit 1"):
        return None
    email = email or os.environ.get("ADMIN_EMAIL")
    password = password or os.environ.get("ADMIN_PASSWORD")
    if not email or not password:
        return "No admin account exists. Set ADMIN_EMAIL and ADMIN_PASSWORD (see SETUP.md) and restart."
    ok, msg = create_user(engine, email, password, "admin")
    return msg


def can(role, action):
    return action in ALLOWED.get(role, set())
