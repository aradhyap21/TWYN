"""Command line for operators: ``python -m app.cli <command>``.

Production starts with no users. Create the first admin with:

    TWYN_DATABASE_URL=postgresql://... python -m app.cli create-user \\
        --username alice --role admin --clusters '*' --generate-password
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

from app.db.store import database_url, init_store, run_migrations, store
from app.models.auth import UserRole
from app.models.policy import Policy, PolicyVersion
from app.services import users as user_service
from app.services.audit import now_iso


def _password(args: argparse.Namespace) -> str | None:
    if args.generate_password:
        return user_service.generate_password()
    if args.password_stdin:
        return sys.stdin.readline().rstrip("\n")
    if args.sso_only:
        return None
    first = getpass.getpass("Password: ")
    if first != getpass.getpass("Again: "):
        raise SystemExit("Passwords don't match")
    return first


def new_signing_key(folder: str) -> None:
    from cryptography.hazmat.primitives import serialization as ser
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    out = Path(folder)
    out.mkdir(parents=True, exist_ok=True)
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(
        ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()
    )
    public = key.public_key().public_bytes(
        ser.Encoding.PEM, ser.PublicFormat.SubjectPublicKeyInfo
    )
    path = out / "attestation.key"
    try:  # never replace a key: records signed with it could no longer be checked
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise SystemExit(f"{path} already exists")
    with os.fdopen(fd, "wb") as f:
        f.write(private)
    (out / "attestation.pub").write_bytes(public)
    print(f"TWYN_ATTESTATION_KEY_FILE={path}\nTWYN_ANCHOR_FILE={out / 'anchor.jsonl'}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m app.cli")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("create-user", help="Create a user")
    c.add_argument("--username", required=True)
    c.add_argument("--display-name", default="")
    c.add_argument("--role", choices=[r.value for r in UserRole], default="viewer")
    c.add_argument("--clusters", default="", help="Comma-separated, or '*' for every cluster")
    g = c.add_mutually_exclusive_group()
    g.add_argument("--generate-password", action="store_true", help="Print a random password once")
    g.add_argument("--password-stdin", action="store_true", help="Read the password from stdin")
    g.add_argument("--sso-only", action="store_true", help="No password; single sign-on only")

    r = sub.add_parser("set-password", help="Set a user's password and end their sessions")
    r.add_argument("--username", required=True)
    g2 = r.add_mutually_exclusive_group()
    g2.add_argument("--generate-password", action="store_true")
    g2.add_argument("--password-stdin", action="store_true")
    r.set_defaults(sso_only=False)

    sub.add_parser("list-users", help="List users")
    sub.add_parser("migrate", help="Run the database migrations in a deployment step")
    policy = sub.add_parser("initialize-policy", help="Load the reviewed initial policy once")
    policy.add_argument("file", type=argparse.FileType("r"))

    k = sub.add_parser("new-signing-key", help="Make the key pair that signs Agent-BOMs")
    k.add_argument("--out", required=True, help="Folder to write attestation.key and .pub to")

    args = p.parse_args(argv)
    if args.cmd == "new-signing-key":
        new_signing_key(args.out)
        return 0
    if args.cmd in ("migrate", "initialize-policy") and not database_url():
        p.error("Set TWYN_DATABASE_URL to a durable database")
    if args.cmd == "migrate":
        run_migrations(database_url())
        return 0
    init_store()
    if args.cmd == "initialize-policy":
        with args.file:
            policy = Policy.model_validate_json(args.file.read())
        if store.get_policy() is not None:
            if store.get_policy() != policy:
                p.error("Policy exists. Apply changes through the policy API.")
            return 0
        if not abs(sum(policy.weights.model_dump().values()) - 1) < 1e-9:
            p.error("Policy weights must sum to 1")
        store.set_policy(
            policy,
            PolicyVersion(
                version=1,
                policy=policy,
                changedAt=now_iso(),
                changedBy="cli",
                changeDescription="Reviewed initial policy",
            ),
        )
        print("Initialized policy version 1")
        return 0
    try:
        if args.cmd == "create-user":
            pw = _password(args)
            clusters = [x.strip() for x in args.clusters.split(",") if x.strip()]
            u = user_service.create_user(
                args.username, args.display_name, UserRole(args.role), clusters, pw
            )
            print(f"Created {u.username} ({u.role.value}) id={u.id}")
            if args.generate_password:
                print(f"Password (shown once): {pw}")
        elif args.cmd == "set-password":
            u = store.get_user_by_username(args.username.lower())
            if not u:
                raise SystemExit(f"No user {args.username}")
            pw = _password(args)
            user_service.set_password(u, pw, None)
            print(f"Password set for {u.username}; their sessions have ended")
            if args.generate_password:
                print(f"Password (shown once): {pw}")
        elif args.cmd == "list-users":
            for u in store.list_users():
                state = "active" if store.is_user_active(u.id) else "deactivated"
                print(f"{u.username:24} {u.role.value:9} {state:12} {','.join(u.clusters)}")
    except user_service.UserError as e:
        raise SystemExit(e.detail)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
