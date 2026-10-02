"""Operator CLI.

    python -m app.cli tenant create <slug> --name <name>
    python -m app.cli tenant list
    python -m app.cli apikey create --tenant <slug> --role ingest|portal [--name <name>]
    python -m app.cli apikey list --tenant <slug>
    python -m app.cli apikey revoke <id> [--tenant <slug>]
    python -m app.cli feed enqueue --tenant <slug> --feed <id>
    python -m app.cli dlq list --tenant <slug> [--limit N]

Connects as the owner role (FEEDFORGE_OWNER_DSN, the same env var Settings
reads). The owner is NOT exempt from FORCE RLS, so every tenant-scoped command
runs in a TenantSession for that tenant, exactly like the admin API.

An API key's plaintext is printed once, by `apikey create`. Every other
command prints only the key's prefix.

Exit codes: 0 ok, 1 operation refused (not found, conflict), 2 usage error.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Sequence
from typing import TextIO

from sqlalchemy import Engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app import audit
from app.config import Settings
from app.db import TenantSession, make_engine, tenant_session, tenant_sessionmaker
from app.models import ApiKey, FeedSource
from app.repo import api_keys, deadletter, jobs
from app.tenancy import RESERVED_SLUGS, SLUG_RE

CLI_ACTOR = audit.Actor("system", "cli")


class CliError(Exception):
    """Refused operation: printed to stderr, exit code 1."""


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m app.cli", description="feedforge operator CLI")
    groups = p.add_subparsers(dest="group", required=True)

    tenant = groups.add_parser("tenant").add_subparsers(dest="command", required=True)
    create = tenant.add_parser("create")
    create.add_argument("slug")
    create.add_argument("--name", required=True)
    tenant.add_parser("list")

    apikey = groups.add_parser("apikey").add_subparsers(dest="command", required=True)
    key_create = apikey.add_parser("create")
    key_create.add_argument("--tenant", required=True, metavar="SLUG")
    key_create.add_argument("--role", required=True, choices=("ingest", "portal"))
    key_create.add_argument("--name", default="cli")
    key_list = apikey.add_parser("list")
    key_list.add_argument("--tenant", required=True, metavar="SLUG")
    revoke = apikey.add_parser("revoke")
    revoke.add_argument("key_id", type=uuid.UUID)
    revoke.add_argument(
        "--tenant", metavar="SLUG", help="optional; without it every tenant is searched"
    )

    feed = groups.add_parser("feed").add_subparsers(dest="command", required=True)
    enqueue = feed.add_parser("enqueue")
    enqueue.add_argument("--tenant", required=True, metavar="SLUG")
    enqueue.add_argument("--feed", required=True, type=uuid.UUID)

    dlq = groups.add_parser("dlq").add_subparsers(dest="command", required=True)
    dlq_list = dlq.add_parser("list")
    dlq_list.add_argument("--tenant", required=True, metavar="SLUG")
    dlq_list.add_argument("--limit", type=int, default=50)
    return p


class Cli:
    def __init__(self, engine: Engine, out: TextIO) -> None:
        self.engine = engine
        self.factory: sessionmaker[TenantSession] = tenant_sessionmaker(engine)
        self.out = out

    def say(self, line: str) -> None:
        self.out.write(line + "\n")

    def tenant_id(self, slug: str) -> uuid.UUID:
        with self.engine.connect() as conn:
            value = conn.execute(
                text("SELECT id FROM tenant WHERE slug = :slug"), {"slug": slug.lower()}
            ).scalar()
        if not isinstance(value, uuid.UUID):
            raise CliError(f"no tenant with slug {slug!r}")
        return value

    # --- tenant -----------------------------------------------------------

    def tenant_create(self, slug: str, name: str) -> None:
        slug = slug.strip().lower()
        if not SLUG_RE.fullmatch(slug) or slug in RESERVED_SLUGS:
            raise CliError("invalid or reserved slug")
        try:
            with self.engine.begin() as conn:
                tenant_id = conn.execute(
                    text("INSERT INTO tenant (slug, name) VALUES (:slug, :name) RETURNING id"),
                    {"slug": slug, "name": name},
                ).scalar_one()
        except IntegrityError as exc:
            raise CliError(f"slug {slug!r} already taken") from exc
        self.say(f"created tenant {slug} {tenant_id}")

    def tenant_list(self) -> None:
        with self.engine.connect() as conn:
            rows = conn.execute(text("SELECT id, slug, name FROM tenant ORDER BY slug")).all()
        for row in rows:
            self.say(f"{row.id}  {row.slug}  {row.name}")

    # --- apikey -----------------------------------------------------------

    def apikey_create(self, slug: str, role: str, name: str) -> None:
        tenant_id = self.tenant_id(slug)
        with tenant_session(self.factory, tenant_id) as session:
            created = api_keys.create_api_key(session, name=name, role=role, actor=CLI_ACTOR)
            session.commit()
        self.say(f"created api key {created.id} prefix={created.prefix} tenant={slug}")
        self.say(created.plaintext)
        self.say("Store this key now. It is shown once and cannot be recovered.")

    def apikey_list(self, slug: str) -> None:
        tenant_id = self.tenant_id(slug)
        with tenant_session(self.factory, tenant_id) as session:
            keys = session.scalars(select(ApiKey).order_by(ApiKey.created_at)).all()
            for key in keys:
                state = f"revoked {key.revoked_at.isoformat()}" if key.revoked_at else "active"
                self.say(f"{key.id}  prefix={key.prefix}  role={key.role}  {state}")

    def apikey_revoke(self, key_id: uuid.UUID, slug: str | None) -> None:
        if slug is not None:
            candidates = [(slug, self.tenant_id(slug))]
        else:
            with self.engine.connect() as conn:
                rows = conn.execute(text("SELECT slug, id FROM tenant ORDER BY slug")).all()
            candidates = [(row.slug, row.id) for row in rows]
        for tenant_slug, tenant_id in candidates:
            with tenant_session(self.factory, tenant_id) as session:
                result = api_keys.revoke_api_key(session, key_id, actor=CLI_ACTOR)
                session.commit()
            if result.status == "revoked":
                self.say(f"revoked api key {key_id} prefix={result.prefix} tenant={tenant_slug}")
                return
            if result.status == "already_revoked":
                raise CliError(f"api key {key_id} prefix={result.prefix} is already revoked")
        raise CliError(f"api key {key_id} not found")

    # --- feed / dlq -------------------------------------------------------

    def feed_enqueue(self, slug: str, feed_id: uuid.UUID) -> None:
        tenant_id = self.tenant_id(slug)
        with tenant_session(self.factory, tenant_id) as session:
            feed = session.get(FeedSource, feed_id)
            if feed is None or feed.tenant_id != tenant_id:
                raise CliError(f"feed {feed_id} not found in tenant {slug}")
            queued, job_id = jobs.enqueue(session, feed.id)
            audit.record(
                session,
                CLI_ACTOR,
                "feed.run_requested",
                resource_type="feed",
                resource_id=feed.id,
                detail={"queued": queued, "job_id": job_id},
            )
            session.commit()
        if queued:
            self.say(f"queued job {job_id} for feed {feed_id}")
        else:
            self.say(f"feed {feed_id} already has an active job {job_id}; nothing queued")

    def dlq_list(self, slug: str, limit: int) -> None:
        tenant_id = self.tenant_id(slug)
        with tenant_session(self.factory, tenant_id) as session:
            letters = deadletter.list_open(session, limit=limit)
        for dl in letters:
            error = dl.error.replace("\n", " ")[:120]
            when = dl.created_at.isoformat()
            self.say(f"{dl.id}  {dl.kind}  {when}  attempts={dl.attempts}  {error}")
        self.say(f"{len(letters)} open dead letter(s)")


def main(
    argv: Sequence[str] | None = None,
    *,
    engine: Engine | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    args = _parser().parse_args(argv)
    out = out or sys.stdout
    err = err or sys.stderr
    owns_engine = engine is None
    if engine is None:
        engine = make_engine(Settings().owner_dsn, pool_size=1, max_overflow=0)
    cli = Cli(engine, out)
    try:
        match (args.group, args.command):
            case ("tenant", "create"):
                cli.tenant_create(args.slug, args.name)
            case ("tenant", "list"):
                cli.tenant_list()
            case ("apikey", "create"):
                cli.apikey_create(args.tenant, args.role, args.name)
            case ("apikey", "list"):
                cli.apikey_list(args.tenant)
            case ("apikey", "revoke"):
                cli.apikey_revoke(args.key_id, args.tenant)
            case ("feed", "enqueue"):
                cli.feed_enqueue(args.tenant, args.feed)
            case ("dlq", "list"):
                cli.dlq_list(args.tenant, args.limit)
            case _:  # pragma: no cover - argparse rejects unknown commands
                err.write("unknown command\n")
                return 2
    except CliError as exc:
        err.write(f"error: {exc}\n")
        return 1
    finally:
        if owns_engine:
            engine.dispose()
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
