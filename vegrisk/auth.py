"""Users, password hashing and session tokens (role-based access, spec 7.4)."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets

from .db import now_iso, one

ROLES = ("viewer", "supervisor", "planner", "admin")
RANK = {r: i for i, r in enumerate(ROLES)}


def hash_password(pw: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 200_000)
    return salt.hex() + "$" + dk.hex()


def check_password(pw: str, stored: str) -> bool:
    salt_hex, dk_hex = stored.split("$", 1)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt_hex), 200_000)
    return hmac.compare_digest(dk.hex(), dk_hex)


def create_user(con, email: str, password: str, role: str, region_ids: list[str], name: str | None = None) -> int:
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    existing = one(con, "SELECT id FROM users WHERE email=?", (email.lower(),))
    if existing:
        con.execute("UPDATE users SET role=?, region_ids=?, name=?, password_hash=? WHERE id=?",
                    (role, json.dumps(region_ids), name, hash_password(password), existing["id"]))
        con.commit()
        return existing["id"]
    cur = con.execute("INSERT INTO users(email, name, role, region_ids, password_hash) VALUES (?,?,?,?,?)",
                      (email.lower(), name, role, json.dumps(region_ids), hash_password(password)))
    con.commit()
    return cur.lastrowid


def login(con, email: str, password: str) -> str | None:
    u = one(con, "SELECT * FROM users WHERE email=?", (email.lower(),))
    if not u or not check_password(password, u["password_hash"]):
        return None
    token = secrets.token_urlsafe(32)
    con.execute("INSERT INTO sessions(token, user_id, created_at) VALUES (?,?,?)", (token, u["id"], now_iso()))
    con.commit()
    return token


def user_for_token(con, token: str) -> dict | None:
    u = one(con, """SELECT u.id, u.email, u.name, u.role, u.region_ids FROM sessions s JOIN users u ON u.id=s.user_id
                    WHERE s.token=?""", (token,))
    if u:
        u["region_ids"] = json.loads(u["region_ids"])
    return u


def logout(con, token: str) -> None:
    con.execute("DELETE FROM sessions WHERE token=?", (token,))
    con.commit()


def can(user: dict, min_role: str) -> bool:
    return RANK[user["role"]] >= RANK[min_role]


def can_see_region(user: dict, region_id: str) -> bool:
    return user["role"] == "admin" or "*" in user["region_ids"] or region_id in user["region_ids"]
