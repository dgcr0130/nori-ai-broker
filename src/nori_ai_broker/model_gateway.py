from collections import Counter
from dataclasses import asdict, dataclass
from datetime import timedelta
from fractions import Fraction
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from psycopg.types.json import Jsonb

from .model_contract import ModelInputError, USER_ROLES, fingerprint
from .runtime import one, runtime

FENCE_RECONCILE_INTERVAL = timedelta(seconds=60)


@dataclass(frozen=True)
class Approval:
    call_id: UUID
    attempt: int
    ownership: int
    generation: int
    digest: str

    def wire(self) -> dict:
        return {**asdict(self), "call_id": str(self.call_id)}

    @classmethod
    def from_row(cls, row):
        return cls(*(row[key] for key in ("call_id", "attempt", "ownership", "generation", "digest")))


def http_client(verify=True) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(verify=verify, retries=0, trust_env=False),
        follow_redirects=False, trust_env=False,
    )


class EgressClient:
    def __init__(self, url: str, credential: str, client: httpx.AsyncClient):
        target = urlsplit(url)
        if (
            target.scheme not in {"http", "https"} or not target.hostname
            or target.username or target.password or target.path or target.query or target.fragment
            or not credential
        ):
            raise ValueError("전용 모델 송신 서비스 주소 및 자격을 확인해 주세요")
        self.url, self.credential, self.client = url, credential, client

    async def dispatch(self, approval: Approval, timeout: float) -> None:
        # 집행기 응답은 알림일 뿐이며 실제 결과와 반환은 DB 원장을 읽습니다.
        try:
            await self.client.post(
                f"{self.url}/internal/model/v1/dispatch",
                json=approval.wire(), headers={"Authorization": f"Bearer {self.credential}"},
                timeout=httpx.Timeout(timeout, connect=min(timeout, 2.0)),
            )
        except httpx.HTTPError:
            return


async def dispatch(client: EgressClient, approval: Approval, timeout: float) -> None:
    await client.dispatch(approval, timeout)


async def enqueue_call(db, *, call_id, job_id, stage, system, subject, revision, role, data, deadline, attempt=1):
    return await one(
        db, """
        INSERT INTO broker.model_call
            (call_id, attempt, job_id, stage, owner_system, owner_subject, revision, role, input, deadline)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING *
        """, (call_id, attempt, job_id, stage, system, subject, revision, role, Jsonb(data), deadline),
    )


async def retire_call(db, row, now) -> None:
    if row["state"] in {"PENDING", "RESERVED"}:
        await db.execute(
            """
            UPDATE broker.model_call SET state = 'NOT_SENT', released_at = %s
            WHERE call_id = %s AND attempt = %s AND state IN ('PENDING', 'RESERVED')
            """, (now, row["call_id"], row["attempt"]),
        )
    elif row["state"] == "CONSUMED":
        # DB에서 송신권을 소비한 뒤에는 Job 종료와 모델 정원 반환을 분리합니다.
        await db.execute(
            """UPDATE broker.model_call SET state = 'UNCERTAIN'
               WHERE call_id = %s AND attempt = %s AND state = 'CONSUMED'""",
            (row["call_id"], row["attempt"]),
        )


async def requeue_call(db, row, now):
    await retire_call(db, row, now)
    return await enqueue_call(
        db, call_id=row["call_id"], job_id=row["job_id"], stage=row["stage"], system=row["owner_system"],
        subject=row["owner_subject"], revision=row["revision"], role=row["role"],
        data=row["input"], deadline=row["deadline"], attempt=row["attempt"] + 1,
    )


async def reconcile_call(db, call_id: UUID, attempt: int) -> dict | None:
    return await one(
        db, "SELECT * FROM broker.model_call WHERE call_id = %s AND attempt = %s", (call_id, attempt),
    )


def _candidates(call, pinned, current):
    system = pinned.systems.get(call["owner_system"])
    if system is None or call["owner_system"] not in current.systems:
        return []
    candidates, valid_input = [], False
    for name in system.routes.get(call["role"], []):
        profile = pinned.profiles[name]
        endpoint = current.endpoints.get(profile.endpoint)
        if endpoint is None or endpoint.pool not in current.pools:
            continue
        pool = current.pools[endpoint.pool]
        if pool.group not in current.groups:
            continue
        try:
            path, body, tokens = profile.prepare(call["input"])
        except ModelInputError:
            valid_input = True
            continue
        candidates.append((name, profile.endpoint, endpoint.pool, pool.group, path, body, tokens, profile))
    if not candidates and valid_input:
        raise ModelInputError("프로필 입력 토큰 한도를 넘었습니다")
    return candidates


def _capacity(candidate, current, usage):
    _, endpoint, pool, group, *_ = candidate
    endpoints, pools, groups = usage
    return (
        (endpoints[endpoint], pools[pool], groups[group]),
        (current.endpoints[endpoint].limit, current.pools[pool].limit, current.groups[group].limit),
    )


def _has_capacity(used, limits):
    return all(load < limit for load, limit in zip(used, limits))


async def _competitors(db, call, group, roles, current, now, *, usage=None, questions=False):
    """같은 물리 그룹에서 차례를 기다리는 호출의 시스템입니다. `questions`이면 시스템과 상관없이 코드 검토가 아닌 다른 질문의 호출만 봅니다."""
    from .scheduler import REVIEW_STAGES, has_slot, job_counts

    rows = await (await db.execute(
        """
        SELECT c.*, r.slot
        FROM broker.model_call c
        LEFT JOIN broker.job j ON j.id = c.job_id
        LEFT JOIN broker.reservation r ON r.job_id = c.job_id AND r.released_at IS NULL
        WHERE c.state = 'PENDING' AND c.role = ANY(%s) AND c.deadline > %s AND c.call_id <> %s
          AND (c.job_id IS NULL OR (
            j.status IN ('QUEUED','RUNNING') AND r.job_id IS NOT NULL
            AND (j.started_at IS NOT NULL OR j.starts_by > %s)
            AND NOT EXISTS (
                SELECT 1 FROM broker.job earlier
                WHERE earlier.conversation_id = j.conversation_id AND earlier.status IN ('QUEUED','RUNNING')
                  AND earlier.admission_order < j.admission_order
            )
          ))
        ORDER BY c.ordinal
        """, (list(roles), now, call["call_id"], now),
    )).fetchall()
    cached = {}
    counts = None
    for row in rows:
        system = row["owner_system"]
        if questions and (row["job_id"] == call["job_id"] or row["stage"] in REVIEW_STAGES):
            continue
        if usage is not None and not questions and system == call["owner_system"]:
            continue
        if row["slot"] == "WAITING":
            if counts is None:
                counts = await job_counts(db)
            if not has_slot(counts, current, system, "RUNNING"):
                continue
        revision = row["revision"]
        if revision not in cached:
            cached[revision] = current if revision == current.revision else await runtime(db, revision)
        try:
            candidates = _candidates(row, cached[revision], current)
        except ModelInputError:
            continue
        if any(
            candidate[3] == group and (usage is None or _has_capacity(*_capacity(candidate, current, usage)))
            for candidate in candidates
        ):
            yield system


async def _other_system_has_turn(db, call, group, current, now, usage):
    rivals = {
        system async for system in _competitors(db, call, group, USER_ROLES, current, now, usage=usage)
    }
    if not rivals:
        return False
    own = call["owner_system"]
    rows = await (await db.execute(
        "SELECT actor, last_turn FROM broker.scheduler_turn WHERE scope = %s AND actor = ANY(%s)",
        (f"model/{group}", list(rivals | {own})),
    )).fetchall()
    turns = {row["actor"]: row["last_turn"] for row in rows}
    return any((turns.get(system, 0), system) < (turns.get(own, 0), own) for system in rivals)


async def _route_score(db, candidate, call, policy, now):
    name, endpoint, pool, group, _, _, tokens, profile = candidate
    rows = await (await db.execute(
        """
        SELECT consumed_at, released_at, route_reason
        FROM broker.model_call
        WHERE revision = %s AND profile = %s AND endpoint = %s AND role = %s
          AND state = 'COMPLETED' AND error IS NULL AND released_at >= %s
        ORDER BY released_at DESC LIMIT 500
        """, (call["revision"], name, endpoint, call["role"], now - timedelta(seconds=policy.window_seconds)),
    )).fetchall()
    if len(rows) < policy.minimum_samples or rows[0]["released_at"] < now - timedelta(
        seconds=policy.freshness_seconds
    ):
        return None
    elapsed = [(row["released_at"] - row["consumed_at"]).total_seconds() for row in rows]
    units = [row["route_reason"]["input_bound"] + profile.output_tokens for row in rows]
    work = await one(db, """
        SELECT coalesce(sum((route_reason ->> 'input_bound')::bigint
                          + (route_reason ->> 'expected_output')::bigint), 0) AS tokens
        FROM broker.model_call
        WHERE reserved_at IS NOT NULL AND released_at IS NULL
          AND (endpoint = %s OR pool_id = %s OR group_id = %s)
        """, (endpoint, pool, group),
    )
    rate = max(sum(elapsed), 0.000001) / sum(units)
    ahead = int(work["tokens"])
    return {
        "estimated_seconds": (ahead + tokens + profile.output_tokens) * rate,
        "queued_token_bound": ahead,
        "samples": len(rows), "observed_at": rows[0]["released_at"].isoformat(),
    }


async def _question_waits(db, call, group, current, now, usage):
    """코드 검토의 다음 호출보다 먼저 보낼 다른 질문의 호출이 있는지입니다. 검토는 한 작업이 열 번 넘게 부르므로 그 사이에 온 질문을 먼저 보냅니다."""
    from .scheduler import REVIEW_STAGES

    return call["stage"] in REVIEW_STAGES and await anext(
        _competitors(db, call, group, USER_ROLES, current, now, usage=usage, questions=True), None) is not None


async def reserve_call(db, call, current, now) -> str:
    if current is None or call["deadline"] <= now:
        return "LLM_UNAVAILABLE"
    pinned = current if call["revision"] == current.revision else await runtime(db, call["revision"])
    try:
        candidates = _candidates(call, pinned, current)
    except ModelInputError:
        return "INPUT_BUDGET_EXCEEDED"
    if not candidates:
        return "LLM_UNAVAILABLE"

    usages = await (await db.execute(
        """
        SELECT endpoint, pool_id, group_id, count(*) AS held FROM broker.model_call
        WHERE reserved_at IS NOT NULL AND released_at IS NULL GROUP BY endpoint, pool_id, group_id
        """
    )).fetchall()
    endpoints, pools, groups = Counter(), Counter(), Counter()
    for row in usages:
        for counts, column in ((endpoints, "endpoint"), (pools, "pool_id"), (groups, "group_id")):
            counts[row[column]] += row["held"]
    group_refs = {candidate[3] for candidate in candidates}
    state = {
        row["id"]: row for row in await (await db.execute(
            "SELECT * FROM broker.model_group WHERE id = ANY(%s)", (list(group_refs),),
        )).fetchall()
    }
    user_call = call["role"] in USER_ROLES
    if user_call and all(state[group]["fencing"] for group in group_refs):
        fenced = await one(db, """
            SELECT count(*) AS held FROM broker.model_group g
            JOIN broker.model_fence f ON f.group_id = g.id AND f.generation = g.generation
            WHERE g.id = ANY(%s) AND f.effective_at <= %s
            """, (list(group_refs), now - FENCE_RECONCILE_INTERVAL))
        return "LLM_UNAVAILABLE" if fenced["held"] == len(group_refs) else "WAITING"

    usage = (endpoints, pools, groups)
    fairness = {}
    eligible = []
    for candidate in candidates:
        name, endpoint, pool, group, *_ = candidate
        config = current.groups[group]
        used, limits = _capacity(candidate, current, usage)
        if state[group]["fencing"] or not _has_capacity(used, limits):
            continue
        if group not in fairness:
            ingest = await anext(_competitors(db, call, group, ("ingest_embedding",), current, now), None) is not None
            if user_call:
                defer = (ingest and state[group]["user_streak"] >= config.batch_turn) or (
                    await _other_system_has_turn(db, call, group, current, now, usage)
                ) or await _question_waits(db, call, group, current, now, usage)
            else:
                user = await anext(_competitors(db, call, group, USER_ROLES, current, now), None) is not None
                defer = (
                    call["role"] == "ingest_embedding" and user and (
                        state[group]["embedding_turn"] or state[group]["user_streak"] < config.batch_turn
                    )
                    or call["role"] == "preparation" and (ingest or user)
                )
            fairness[group] = ingest, defer
        if fairness[group][1]:
            continue
        load = max(Fraction(count, limit) for count, limit in zip(used, limits))
        scope = f"route/{call['owner_system']}/{call['role']}"
        turn = await one(db, "SELECT last_turn FROM broker.scheduler_turn WHERE scope = %s AND actor = %s",
                         (scope, endpoint))
        eligible.append((candidate, load, turn["last_turn"] if turn else 0, used, limits, scope))
    if not eligible:
        return "WAITING"

    observations = {}
    if current.routing.method == "estimated_completion":
        for candidate, _, _, _, _, _ in eligible:
            observations[candidate[0]] = await _route_score(db, candidate, call, current.routing, now)
    observed = bool(observations) and all(observations.values())
    candidate, load, _, used, limits, scope = min(
        eligible, key=lambda item: (
            observations[item[0][0]]["estimated_seconds"] if observed else item[1], item[2], item[0][0],
        ),
    )
    name, endpoint, pool, group, path, body, tokens, profile = candidate
    payload = {"path": path, "body": body}
    decision = {
        "policy": "estimated_completion" if observed else "utilization", "selected_at": now.isoformat(),
        "input_bound": tokens, "expected_output": profile.output_tokens,
        "used": used, "limits": limits, "max_utilization": float(load),
        "observations": observations,
    }
    reserved = await db.execute(
        """
        UPDATE broker.model_call SET state = 'RESERVED', profile = %s, endpoint = %s, pool_id = %s,
            group_id = %s, generation = %s, payload = %s, digest = %s, reserved_at = %s, route_reason = %s
        WHERE call_id = %s AND attempt = %s AND state = 'PENDING'
        """, (name, endpoint, pool, group, state[group]["generation"], Jsonb(payload), fingerprint(payload),
              now, Jsonb(decision), call["call_id"], call["attempt"]),
    )
    if reserved.rowcount != 1:
        return "WAITING"
    await mark_turn(db, scope, endpoint)
    ingest, _ = fairness[group]
    if user_call:
        await mark_turn(db, f"model/{group}", call["owner_system"])
        await db.execute(
            """UPDATE broker.model_group SET user_streak = CASE WHEN %s THEN LEAST(user_streak + 1, 100000)
               ELSE 0 END, embedding_turn = false WHERE id = %s""", (ingest, group),
        )
    elif call["role"] == "ingest_embedding":
        await db.execute(
            "UPDATE broker.model_group SET user_streak = 0, embedding_turn = true WHERE id = %s", (group,),
        )
    return "RESERVED"


async def mark_turn(db, scope, actor):
    await db.execute(
        """
        INSERT INTO broker.scheduler_turn (scope, actor, last_turn)
        VALUES (%s, %s, nextval('broker.scheduler_order'))
        ON CONFLICT (scope, actor) DO UPDATE SET last_turn = EXCLUDED.last_turn
        """, (scope, actor),
    )
