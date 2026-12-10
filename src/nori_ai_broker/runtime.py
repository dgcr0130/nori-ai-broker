import argparse
import asyncio
from copy import deepcopy
from pathlib import Path

import httpx
from psycopg.types.json import Jsonb

from .contracts import ContractRegistry, configure_contract_logging
from .db import DATABASE_ERRORS, MIGRATOR_ROLE, connection_ready, ensure_system_revisions, open_pool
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
        if not await connection_ready(db, pool.settings, MIGRATOR_ROLE):
            raise PermissionError("운영 항목을 철회할 DB 로그인과 마이그레이션 판본을 확인해 주세요")
        await lock_gate(db)
        await db.execute(
            "INSERT INTO broker.runtime_revocation (kind, value) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (kind, value),
        )


async def activate_runtime(pool, http: httpx.AsyncClient, raw: dict, evidence: dict,
                           registration: RegistrationRevision) -> bool:
    from .knowledge.index import configure_sources, embedding_profile

    name = raw.get("revision") if isinstance(raw, dict) else None
    name = name if isinstance(name, str) and len(name) <= 128 else None
    try:
        config = RuntimeConfig.model_validate(raw)
        digest = fingerprint(raw)
        _check_activation_systems(config, registration)
        if not isinstance(evidence, dict) or set(config.groups) != set(evidence):
            raise ValueError
        evidence = deepcopy(evidence)
        for group_id, group in config.groups.items():
            verify_proof(group.controller_key, evidence[group_id], {
                "kind": "registration", "group": group_id, "fingerprint": digest,
                "one_shot": True, "generation_fence": True, "per_call_termination": True,
                "input_token_bound": "utf8_bytes_plus_registered_overhead",
            })

        for system_id in config.systems:
            if registration.systems[system_id].document_entries and not all(
                embedding_profile(config, system_id, role) for role in ("query_embedding", "ingest_embedding")
            ):
                raise ValueError("문서 원천을 등록한 시스템에 질의와 적재 프로필이 필요합니다")
    except (ValueError, TypeError, RecursionError, OverflowError):
        config = None
    else:
        contracts = ContractRegistry(registration)
        # 접수 잠금 아래에서는 최신 신뢰 상태와 원천 정책만 대조합니다.
        await contracts.refresh(http)
        candidates = {
            (system_id, system.revision, system.fingerprint): opened.sources
            for system_id, system in registration.systems.items()
            if (opened := contracts.get(system_id)) is not None
        }
    async with pool.connection() as db, db.transaction():
        if not await connection_ready(db, pool.settings, MIGRATOR_ROLE):
            raise PermissionError("운영 설정을 등록할 DB 로그인과 마이그레이션 판본을 확인해 주세요")
        prior = await lock_gate(db)
        try:
            # 검증 실패의 기록을 남기면서 후보의 모든 쓰기는 함께 롤백합니다.
            async with db.transaction():
                if config is None:
                    raise ValueError
                _check_activation_systems(config, registration)
                for group_id, group in config.groups.items():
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
                trusted = await ensure_system_revisions(db, registration)
                await db.execute(
                    """INSERT INTO broker.runtime_revision (revision, config, fingerprint, evidence)
                       VALUES (%s, %s, %s, %s) ON CONFLICT (revision) DO NOTHING""",
                    (config.revision, Jsonb(config.model_dump()), digest, Jsonb(evidence)),
                )
                row = await one(db, "SELECT fingerprint FROM broker.runtime_revision WHERE revision = %s", (name,))
                if row["fingerprint"] != digest:
                    raise ValueError
                verified = {}
                for system_id in trusted:
                    system = registration.systems[system_id]
                    sources = candidates.get((system_id, system.revision, system.fingerprint))
                    if sources is not None:
                        verified[system_id] = sources
                await configure_sources(
                    db, verified, frozenset(registration.systems) | registration.invalid,
                    {system_id: item.revision for system_id, item in registration.systems.items()},
                )
                activated = await (await db.execute("""
                    SELECT s.system_id, i.space FROM broker.rag_state s JOIN broker.rag_index i ON i.id = s.active_index
                      WHERE jsonb_array_length(s.policy) > 0
                    """)).fetchall()
                changes = []
                for item in activated:
                    target = embedding_profile(config, item["system_id"], "query_embedding")
                    if item["system_id"] in verified and target and item["space"] != target.embedding.identity:
                        changes.append(item["system_id"])
                if changes:
                    await db.execute("""
                        INSERT INTO broker.rag_runtime_switch VALUES (%s,%s,%s) ON CONFLICT DO NOTHING
                        """, (name, prior, sorted(changes)))
                else:
                    await db.execute("UPDATE broker.admission_gate SET runtime_revision = %s WHERE id", (name,))
        except (ValueError, TypeError, RecursionError, OverflowError):
            accepted, reason = False, "INVALID_RUNTIME_OR_EVIDENCE"
        else:
            accepted, reason = True, "RAG_PREPARING" if changes else "ACTIVATED"
        await db.execute(
            "INSERT INTO broker.runtime_change (revision, accepted, reason) VALUES (%s, %s, %s)",
            (name, accepted, reason),
        )
        return accepted


def _check_activation_systems(config: RuntimeConfig, registration: RegistrationRevision) -> None:
    if any(system_id not in registration.systems or not registration.systems[system_id].admission_enabled
           for system_id in config.systems):
        raise ValueError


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
    configure_contract_logging()

    async def run():
        async with open_pool() as db:
            if args.command == "revoke":
                await revoke_runtime(db, args.kind, args.value)
                return True
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as http:
                return await activate_runtime(
                    db, http, read_json(args.configuration.read_bytes()), read_json(args.evidence.read_bytes()),
                    RegistrationRevision.from_file(args.registration),
                )

    try:
        accepted = asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
    except (OSError, ValueError, PermissionError, *DATABASE_ERRORS):
        raise SystemExit("브로커 운영 설정 입력과 권한을 확인해 주세요") from None
    if not accepted:
        raise SystemExit("운영 revision 또는 수신 등록 증거가 유효하지 않습니다")


if __name__ == "__main__":
    main()
