import argparse
import asyncio
from pathlib import Path

from psycopg.types.json import Jsonb

from .db import database_url, open_pool
from .json_codec import read_json
from .model_contract import RuntimeConfig, fingerprint, verify_proof
from .registration import RegistrationRevision


async def one(db, statement: str, args=()) -> dict | None:
    return await (await db.execute(statement, args)).fetchone()


async def lock_gate(db) -> str | None:
    row = await one(db, "SELECT runtime_revision FROM broker.admission_gate WHERE id FOR UPDATE")
    if row is None:
        raise RuntimeError("브로커 정원 제어 행이 없습니다")
    return row["runtime_revision"]


async def runtime(db, revision: str | None) -> RuntimeConfig | None:
    if revision is None:
        return None
    row = await one(db, "SELECT config FROM broker.runtime_revision WHERE revision = %s", (revision,))
    if row is None:
        raise RuntimeError("브로커 운영 revision을 찾을 수 없습니다")
    return RuntimeConfig.model_validate(row["config"])


async def effective_runtime(db, revision: str | None) -> RuntimeConfig | None:
    config = await runtime(db, revision)
    if config is None:
        return None
    rows = await (await db.execute("SELECT kind, value FROM broker.runtime_revocation")).fetchall()
    disabled = {"system": set(), "credential": set()}
    for row in rows:
        disabled[row["kind"]].add(row["value"])
    return config.model_copy(update={
        "systems": {name: item for name, item in config.systems.items() if name not in disabled["system"]},
        "endpoints": {
            name: item for name, item in config.endpoints.items() if item.credential not in disabled["credential"]
        },
    })


async def call_allowed(db, current: RuntimeConfig | None, call: dict) -> bool:
    if current is None or call["owner_system"] not in current.systems or call["endpoint"] not in current.endpoints:
        return False
    revoked = await one(db, "SELECT 1 FROM broker.runtime_revocation WHERE kind = 'credential' AND value = %s",
                        (call["dispatch_credential"],))
    return revoked is None


async def revoke_runtime(pool, kind: str, value: str) -> None:
    if kind not in {"system", "credential"} or not value or len(value) > 128:
        raise ValueError("철회할 운영 항목을 확인해 주세요")
    async with pool.connection() as db, db.transaction():
        await lock_gate(db)
        identity = await one(db, "SELECT current_user AS role")
        if identity["role"] != "nori_broker_migrator":
            raise PermissionError("운영 항목을 철회할 권한이 없습니다")
        await db.execute(
            "INSERT INTO broker.runtime_revocation (kind, value) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (kind, value),
        )


async def activate_runtime(pool, raw: dict, evidence: dict, registration: RegistrationRevision) -> bool:
    name = raw.get("revision") if isinstance(raw, dict) else None
    name = name if isinstance(name, str) and len(name) <= 128 else None
    async with pool.connection() as db, db.transaction():
        await lock_gate(db)
        identity = await one(db, "SELECT current_user AS role")
        if identity["role"] != "nori_broker_migrator":
            raise PermissionError("브로커 운영 설정을 등록할 권한이 없습니다")
        try:
            # 검증 실패의 기록을 남기면서 후보의 모든 쓰기는 함께 롤백합니다.
            async with db.transaction():
                config = RuntimeConfig.model_validate(raw)
                digest = fingerprint(raw)
                if (
                    config.registration_revision != registration.revision
                    or any(
                        system not in registration.systems or not registration.systems[system].admission_enabled
                        for system in config.systems
                    )
                    or set(config.groups) != set(evidence)
                ):
                    raise ValueError
                for group_id, group in config.groups.items():
                    verify_proof(group.controller_key, evidence[group_id], {
                        "kind": "registration", "group": group_id, "fingerprint": digest,
                        "one_shot": True, "generation_fence": True, "per_call_termination": True,
                        "input_token_bound": "utf8_bytes_plus_registered_overhead",
                    })
                    await _bind(db, "physical", group_id, {"device": group.physical_identity})
                    await db.execute(
                        """INSERT INTO broker.model_group (id, authority) VALUES (%s, %s)
                           ON CONFLICT (id) DO NOTHING""",
                        (group_id, Jsonb(group.authority())),
                    )
                    row = await one(db, "SELECT authority FROM broker.model_group WHERE id = %s", (group_id,))
                    if row["authority"] != group.authority():
                        raise ValueError

                for pool_id, entry in config.pools.items():
                    await _bind(db, "pool", pool_id, {"server": entry.server_identity, "group": entry.group})
                for endpoint_id, entry in config.endpoints.items():
                    await _bind(db, "endpoint", endpoint_id, {"url": entry.url, "pool": entry.pool})
                await db.execute(
                    """INSERT INTO broker.registration_revision (revision, fingerprint)
                       VALUES (%s, %s) ON CONFLICT (revision) DO NOTHING""",
                    (registration.revision, registration.fingerprint),
                )
                registration_row = await one(
                    db, "SELECT fingerprint FROM broker.registration_revision WHERE revision = %s",
                    (registration.revision,),
                )
                if registration_row["fingerprint"] != registration.fingerprint:
                    raise ValueError
                await db.execute(
                    """INSERT INTO broker.runtime_revision (revision, config, fingerprint, evidence)
                       VALUES (%s, %s, %s, %s) ON CONFLICT (revision) DO NOTHING""",
                    (config.revision, Jsonb(config.model_dump()), digest, Jsonb(evidence)),
                )
                row = await one(db, "SELECT fingerprint FROM broker.runtime_revision WHERE revision = %s", (name,))
                if row["fingerprint"] != digest:
                    raise ValueError
                await db.execute("UPDATE broker.admission_gate SET runtime_revision = %s WHERE id", (name,))
        except (ValueError, TypeError, RecursionError, OverflowError):
            accepted, reason = False, "INVALID_RUNTIME_OR_EVIDENCE"
        else:
            accepted, reason = True, "ACTIVATED"
        await db.execute(
            "INSERT INTO broker.runtime_change (revision, accepted, reason) VALUES (%s, %s, %s)",
            (name, accepted, reason),
        )
        return accepted


async def _bind(db, kind: str, identity: str, binding: dict) -> None:
    field = {"pool": "server", "endpoint": "url", "physical": "device"}[kind]
    row = await one(
        db, """SELECT id, binding FROM broker.model_identity
               WHERE kind = %s AND (id = %s OR binding ->> %s = %s)""",
        (kind, identity, field, binding[field]),
    )
    if row is None:
        await db.execute(
            "INSERT INTO broker.model_identity (kind, id, binding) VALUES (%s, %s, %s)",
            (kind, identity, Jsonb(binding)),
        )
    elif row != {"id": identity, "binding": binding}:
        raise ValueError("기존 송신 자원과 다른 정원 매핑을 사용합니다")


def main():
    parser = argparse.ArgumentParser(description="서명된 브로커 운영 revision 등록")
    commands = parser.add_subparsers(dest="command", required=True)
    activate = commands.add_parser("activate", help="서명 증거로 새 운영 revision 활성화")
    activate.add_argument("configuration", type=Path)
    activate.add_argument("evidence", type=Path)
    activate.add_argument("registration", type=Path)
    revoke = commands.add_parser("revoke", help="현재 운영 시스템 또는 모델 자격 철회")
    revoke.add_argument("kind", choices=("system", "credential"))
    revoke.add_argument("value")
    args = parser.parse_args()

    async def run():
        async with open_pool(database_url()) as db:
            if args.command == "revoke":
                await revoke_runtime(db, args.kind, args.value)
                return True
            return await activate_runtime(
                db, read_json(args.configuration.read_bytes()), read_json(args.evidence.read_bytes()),
                RegistrationRevision.from_file(args.registration),
            )

    try:
        accepted = asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
    except (OSError, ValueError, PermissionError):
        raise SystemExit("브로커 운영 설정 입력과 권한을 확인해 주세요") from None
    if not accepted:
        raise SystemExit("운영 revision 또는 수신 등록 증거가 유효하지 않습니다")


if __name__ == "__main__":
    main()
