from dataclasses import asdict
from hashlib import sha256
from typing import Mapping
from uuid import uuid4

from psycopg.types.json import Jsonb

from ..model_contract import EmbeddingSpace, ModelInputError, fingerprint
from ..runtime import effective_runtime, lock_gate, one, runtime
from .documents import DocumentError, MASK_VERSION, validate_document
from .search import validate_vector
from .source import DocumentSource, find_source, validate_key

INACTIVE_CANDIDATE = "RAG_CANDIDATE_CHANGED"
INGEST_FAILED = "RAG_INGEST_UNAVAILABLE"


def embedding_profile(config, system, role):
    entry = config.systems.get(system) if config else None
    profiles = entry.routes.get(role) if entry else None
    return config.profiles[profiles[0]] if profiles else None


def input_hash(text):
    return sha256(text.encode("utf-8")).hexdigest()


def _input(title, section, body):
    return f"{title} > {section}\n{body}"


async def configure_sources(db, verified: Mapping[str, tuple[DocumentSource, ...]],
                            registered: frozenset[str], labels: Mapping[str, str]):
    old = await (await db.execute("SELECT system_id, policy, registration_revision FROM broker.rag_state")).fetchall()
    current = {entry["system_id"]: entry for entry in old}
    for system_id in sorted(set(current) | set(verified)):
        if system_id in registered and system_id not in verified:
            continue
        policy = [source.stored() for source in verified.get(system_id, ())]
        previous = current.get(system_id)
        revision = labels[system_id] if system_id in labels else previous["registration_revision"]
        if previous is None:
            if policy:
                await db.execute("INSERT INTO broker.rag_state (system_id, policy, registration_revision) VALUES (%s,%s,%s)",
                                 (system_id, Jsonb(policy), revision))
            continue
        if previous["policy"] == policy:
            if previous["registration_revision"] != revision:
                await db.execute("UPDATE broker.rag_state SET registration_revision = %s WHERE system_id = %s",
                                 (revision, system_id))
            continue
        await db.execute("""
            UPDATE broker.rag_state SET policy = %s, registration_revision = %s, generation = generation + 1
              WHERE system_id = %s
            """, (Jsonb(policy), revision, system_id))
        objects = await (await db.execute(
            "SELECT bucket, object_key FROM broker.rag_object WHERE system_id = %s", (system_id,),
        )).fetchall()
        for obj in objects:
            key = obj["bucket"], obj["object_key"]
            if find_source(previous["policy"], *key) != find_source(policy, *key):
                await db.execute("""
                    UPDATE broker.rag_object SET acl_revision = acl_revision + 1
                    WHERE system_id = %s AND bucket = %s AND object_key = %s
                    """, (system_id, *key))


async def record_rejection(pool, system, bucket, key, revision, source_version, failure):
    async with pool.connection() as db, db.transaction():
        await db.execute("""
            INSERT INTO broker.rag_rejection (system_id,bucket,object_key,revision,source_version,line,reason)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            """, (system, bucket, key, revision, source_version, failure.line, failure.reason))


def inspection_record(document, source_version):
    return {"sha256": document.revision, "sourceVersion": source_version, "maskVersion": MASK_VERSION,
            "maskedContentSha256": fingerprint({"title": document.title, "parents": [
                asdict(parent) for parent in document.parents
            ]}), "sources": list(dict.fromkeys(document.sources))}


async def stage_document(pool, system, bucket, key, raw, source_version, inspection, *, runtime_revision=None):
    validate_key(key)
    signature = sha256(raw).hexdigest()
    async with pool.connection() as db:
        state = await one(db, "SELECT policy FROM broker.rag_state WHERE system_id = %s", (system,))
    source = find_source(state["policy"], bucket, key) if state else None
    try:
        if not source:
            raise DocumentError(1, "문서 원천의 등록 구획을 확인할 수 없습니다")
        document = validate_document(raw, prefix=source["prefix"])
        if (not isinstance(source_version, str) or not 0 < len(source_version) <= 256
                or inspection != inspection_record(document, source_version)):
            raise DocumentError(1, "원천 판본·절 원천·마스킹 이후의 검사 기록을 확인해 주세요")
    except DocumentError as failure:
        await record_rejection(pool, system, bucket, key, signature, source_version, failure)
        raise
    async with pool.connection() as db, db.transaction():
        active = await lock_gate(db)
        current = await _stage_state(db, system)
        if find_source(current["policy"], bucket, key) != source:
            raise DocumentError(1, "검사 중 문서 원천 구획이 변경되었습니다")
        await db.execute("""
            INSERT INTO broker.rag_object (system_id, bucket, object_key) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING
            """, (system, bucket, key))
        await db.execute("""
            INSERT INTO broker.rag_document
                (system_id,bucket,object_key,revision,source_version,mask_version,inspection,title,parents)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
            """, (system, bucket, key, document.revision, source_version, MASK_VERSION, Jsonb(inspection),
                  document.title, Jsonb([asdict(parent) for parent in document.parents])))
        existing = await one(db, """
            SELECT source_version, inspection FROM broker.rag_document WHERE
                (system_id,bucket,object_key,revision,source_version) = (%s,%s,%s,%s,%s)
            """, (system, bucket, key, document.revision, source_version))
        if existing != {"source_version": source_version, "inspection": inspection}:
            raise DocumentError(1, "원본 해시에 결속된 검사 기록이 다릅니다")
        return await _stage_index(db, current, runtime_revision or active, replacement=(bucket, key, document.revision, source_version))


async def _stage_state(db, system):
    state = await one(db, "SELECT * FROM broker.rag_state WHERE system_id = %s", (system,))
    if state is None or not state["policy"]:
        raise ValueError("문서 원천을 먼저 등록해 주세요")
    pending = await one(db, "SELECT id FROM broker.rag_index WHERE system_id = %s AND status = 'PENDING'", (system,))
    if pending:
        raise ValueError("먼저 대기 중인 색인의 게시 또는 실패를 확인해 주세요")
    return state


async def stage_reindex(pool, system, runtime_revision=None):
    async with pool.connection() as db, db.transaction():
        active = await lock_gate(db)
        return await _stage_index(db, await _stage_state(db, system), runtime_revision or active)


async def _stage_index(db, state, revision, *, replacement=None):
    system = state["system_id"]
    active = await lock_gate(db)
    if revision != active and not await one(db, """
        SELECT 1 FROM broker.rag_runtime_switch WHERE revision = %s AND prior_revision = %s AND %s = ANY(required_systems)
        """, (revision, active, system)):
        raise ValueError("활성 또는 전환 대기 중인 운영 판본만 색인할 수 있습니다")
    profile = embedding_profile(await runtime(db, revision), system, "ingest_embedding")
    if profile is None:
        raise ValueError("시스템의 적재 임베딩 프로필이 필요합니다")
    space = profile.embedding
    index = uuid4()
    docs = await (await db.execute("""
        SELECT bucket, object_key, official_revision, official_source_version, acl_revision FROM broker.rag_object
        WHERE system_id = %s AND (official_revision IS NOT NULL OR (bucket,object_key) = (%s,%s))
        ORDER BY bucket,object_key
        """, (system, *(replacement[:2] if replacement else ("", ""))))).fetchall()
    published, inputs = [], {}
    for obj in docs:
        locator = obj["bucket"], obj["object_key"]
        if find_source(state["policy"], *locator) is None:
            continue
        prior = obj["official_revision"], obj["official_source_version"]
        version, source_version = replacement[2:] if replacement and locator == replacement[:2] else prior
        generation = obj["acl_revision"] + ((version, source_version) != prior)
        published.append({"bucket": locator[0], "objectKey": locator[1], "revision": version,
                          "aclRevision": generation, "sourceVersion": source_version})
        document = await one(db, """
            SELECT title, parents FROM broker.rag_document WHERE (system_id,bucket,object_key,revision,source_version) = (%s,%s,%s,%s,%s)
            """, (system, *locator, version, source_version))
        if not document:
            raise ValueError("검사된 불변 문서 판본을 찾을 수 없습니다")
        for parent in document["parents"]:
            for child in parent["children"]:
                text = _input(document["title"], parent["section"], child["body"])
                profile.prepare({"items": [text]})
                inputs[input_hash(text)] = text
    await db.execute("""
        INSERT INTO broker.rag_index (id,system_id,base_generation,runtime_revision,space,dimension,documents,status)
        VALUES (%s,%s,%s,%s,%s,%s,%s,'PENDING')
        """, (index, system, state["generation"], revision, space.identity, space.dimensions, Jsonb(published)))
    if inputs:
        async with db.cursor() as cursor:
            await cursor.executemany("INSERT INTO broker.rag_input VALUES (%s,%s,%s)",
                                     [(index, digest, text) for digest, text in sorted(inputs.items())])
    return index


async def revoke_document(pool, system, bucket, key):
    validate_key(key)
    async with pool.connection() as db, db.transaction():
        await lock_gate(db)
        updated = await db.execute("""
            UPDATE broker.rag_object SET official_revision = NULL, official_source_version = NULL, acl_revision = acl_revision + 1
            WHERE (system_id,bucket,object_key) = (%s,%s,%s)
            """, (system, bucket, key))
        if updated.rowcount:
            await db.execute("UPDATE broker.rag_state SET generation = generation + 1 WHERE system_id = %s", (system,))
            await db.execute("""
                UPDATE broker.rag_index SET status = 'FAILED', finished_at = clock_timestamp(), failure = %s
                WHERE system_id = %s AND status = 'PENDING'
                """, (INACTIVE_CANDIDATE, system))
        return updated.rowcount == 1


async def _fail_index(db, index, reason):
    await db.execute("""
        UPDATE broker.rag_index SET status = 'FAILED', finished_at = clock_timestamp(), failure = %s
        WHERE id = %s AND status = 'PENDING'
        """, (reason, index))


async def _missing(db, candidate, limit):
    return await (await db.execute("""
        SELECT p.input_hash, p.text_masked FROM broker.rag_input p
        LEFT JOIN broker.rag_vector v ON v.system_id = %s AND v.space = %s AND v.input_hash = p.input_hash
        WHERE p.index_id = %s AND v.input_hash IS NULL ORDER BY p.input_hash LIMIT %s
        """, (candidate["system_id"], candidate["space"], candidate["id"], limit))).fetchall()


async def activate_revision(db, candidate):
    system = candidate["system_id"]
    state = await one(db, "SELECT * FROM broker.rag_state WHERE system_id = %s", (system,))
    if candidate["base_generation"] != state["generation"] or await _missing(db, candidate, 1):
        return False
    for doc in candidate["documents"]:
        await db.execute("""
            UPDATE broker.rag_object SET official_revision = %s, official_source_version = %s, acl_revision = %s
            WHERE (system_id,bucket,object_key) = (%s,%s,%s)
            """, (doc["revision"], doc["sourceVersion"], doc["aclRevision"], system, doc["bucket"], doc["objectKey"]))
    if state["active_index"] is not None:
        await db.execute("UPDATE broker.rag_index SET status = 'RETIRED' WHERE id = %s", (state["active_index"],))
    await db.execute("UPDATE broker.rag_index SET status = 'ACTIVE', finished_at = clock_timestamp() WHERE id = %s",
                     (candidate["id"],))
    await db.execute("UPDATE broker.rag_state SET active_index = %s, generation = generation + 1 WHERE system_id = %s",
                     (candidate["id"], system))
    return True


async def _publish(db, item, active):
    if item["runtime_revision"] == active:
        return await activate_revision(db, item)
    switch = await one(db, "SELECT * FROM broker.rag_runtime_switch WHERE revision = %s", (item["runtime_revision"],))
    if not switch or switch["prior_revision"] != active:
        await _fail_index(db, item["id"], INACTIVE_CANDIDATE)
        return False
    cohort = await (await db.execute("""
        SELECT i.*, s.generation FROM broker.rag_index i JOIN broker.rag_state s USING (system_id)
          WHERE i.status = 'PENDING' AND i.runtime_revision = %s AND i.system_id = ANY(%s)
        """, (item["runtime_revision"], switch["required_systems"]))).fetchall()
    if set(switch["required_systems"]) != {entry["system_id"] for entry in cohort}:
        return False
    for entry in cohort:
        if entry["generation"] != entry["base_generation"] or await _missing(db, entry, 1):
            return False
    for entry in cohort:
        if not await activate_revision(db, entry):
            raise RuntimeError("색인 전환 묶음의 현재 판본이 변경되었습니다")
    published = await one(db, "SELECT broker.publish_rag_runtime(%s) AS published", (item["runtime_revision"],))
    if not published["published"]:
        raise RuntimeError("검증된 질의 프로필과 색인을 함께 전환할 수 없습니다")
    return True


async def ingest_batch(store):
    from ..scheduler import enqueue_system_call

    async with store.pool.connection() as db, db.transaction():
        revision = await lock_gate(db)
        configuration = await effective_runtime(db, revision)
        pending = await (await db.execute("""
            SELECT i.*, s.generation FROM broker.rag_index i JOIN broker.rag_state s USING (system_id)
            WHERE i.status = 'PENDING' ORDER BY approved_at,id
            """)).fetchall()
        for candidate in pending:
            if (candidate["generation"] != candidate["base_generation"] or not configuration
                    or candidate["system_id"] not in configuration.systems):
                await _fail_index(db, candidate["id"], INACTIVE_CANDIDATE)
                continue
            inflight = await one(db, """
                SELECT c.state, c.response, c.error, b.call_id, b.inputs, c.deadline
                FROM broker.rag_ingest b JOIN broker.model_call c USING (call_id)
                WHERE b.index_id = %s AND NOT b.completed ORDER BY c.attempt DESC LIMIT 1
                """, (candidate["id"],))
            if inflight:
                if inflight["state"] in ("PENDING", "RESERVED", "CONSUMED") or (
                    inflight["state"] == "NOT_SENT" and inflight["error"] is None
                ):
                    if inflight["deadline"] <= (await one(db, "SELECT clock_timestamp() AS now"))["now"]:
                        await _fail_index(db, candidate["id"], INGEST_FAILED)
                    continue
                response = inflight["response"]
                if inflight["state"] != "COMPLETED" or inflight["error"] or not response or response["space"] != candidate["space"]:
                    await _fail_index(db, candidate["id"], INGEST_FAILED)
                    continue
                try:
                    vectors = list(zip(inflight["inputs"], response["vectors"], strict=True))
                    for _, vector in vectors:
                        validate_vector(vector, candidate["dimension"])
                except (ValueError, TypeError, KeyError):
                    await _fail_index(db, candidate["id"], INGEST_FAILED)
                    continue
                for digest, vector in vectors:
                    await db.execute("""
                        INSERT INTO broker.rag_vector VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING
                        """, (candidate["system_id"], candidate["space"], digest, vector))
                await db.execute("UPDATE broker.rag_ingest SET completed = true WHERE call_id = %s", (inflight["call_id"],))
            pinned = await runtime(db, candidate["runtime_revision"])
            profile = embedding_profile(pinned, candidate["system_id"], "ingest_embedding")
            missing = await _missing(db, candidate, profile.batch_size)
            if not missing:
                await _publish(db, candidate, revision)
                continue
            while missing:
                data = {"items": [entry["text_masked"] for entry in missing]}
                try:
                    profile.prepare(data)
                    break
                except ModelInputError:
                    if len(missing) == 1:
                        await _fail_index(db, candidate["id"], INGEST_FAILED)
                        break
                    missing.pop()
            if not missing or await one(db, "SELECT 1 FROM broker.rag_index WHERE id = %s AND status = 'FAILED'", (candidate["id"],)):
                continue
            call = await enqueue_system_call(store, candidate["system_id"], "ingest_embedding", data,
                                             db=db, revision=candidate["runtime_revision"])
            if call:
                await db.execute("INSERT INTO broker.rag_ingest (call_id,index_id,inputs) VALUES (%s,%s,%s)",
                                 (call, candidate["id"], [entry["input_hash"] for entry in missing]))


async def index_for_job(db, job):
    profile = embedding_profile(await runtime(db, job["runtime_revision"]), job["owner_system"], "query_embedding")
    if not profile:
        return None
    row = await one(db, """
        SELECT i.* FROM broker.rag_state s JOIN broker.rag_index i ON i.id =
            coalesce((SELECT index_id FROM broker.rag_job_index WHERE job_id = %s), s.active_index)
        WHERE s.system_id = %s AND jsonb_array_length(s.policy) > 0 AND i.space = %s
        """, (job["id"], job["owner_system"], profile.embedding.identity))
    if row:
        await db.execute("INSERT INTO broker.rag_job_index VALUES (%s,%s) ON CONFLICT DO NOTHING", (job["id"], row["id"]))
    return row


def reference(row):
    return {key: row[key] for key in ("bucket", "objectKey", "revision", "aclRevision")}


async def references_current(db, system, references, permissions):
    if not references:
        return True
    state = await one(db, "SELECT policy, active_index FROM broker.rag_state WHERE system_id = %s", (system,))
    if not state or not state["active_index"]:
        return False
    active = await one(db, "SELECT documents FROM broker.rag_index WHERE id = %s AND status = 'ACTIVE'", (state["active_index"],))
    if not active:
        return False
    for ref in references:
        try:
            if set(ref) != {"bucket", "objectKey", "revision", "aclRevision"} or not any(ref == reference(doc) for doc in active["documents"]):
                return False
            source = find_source(state["policy"], ref["bucket"], ref["objectKey"])
            if not source or not set(source["permissions"]) <= permissions:
                return False
            checked = await one(db, """
                SELECT 1 FROM broker.rag_object WHERE
                    (system_id,bucket,object_key,official_revision,acl_revision) = (%s,%s,%s,%s,%s)
                """, (system, ref["bucket"], ref["objectKey"], ref["revision"], ref["aclRevision"]))
            if not checked:
                return False
        except (KeyError, TypeError):
            return False
    return True


async def _active_documents(db, system):
    return await one(db, """
        SELECT s.policy, i.documents FROM broker.rag_state s JOIN broker.rag_index i ON i.id = s.active_index
        WHERE s.system_id = %s AND i.status = 'ACTIVE'
        """, (system,))


# 색인에 적힌 문서(첫 인자)를 현재 판본의 저장 문서와 잇습니다.
_STORED_DOCUMENTS = """
        FROM jsonb_to_recordset(%s) AS spec(bucket text, "objectKey" text, revision text,
                                           "aclRevision" bigint, "sourceVersion" text)
        JOIN broker.rag_object o ON o.system_id = %s AND
            (o.bucket,o.object_key,o.official_revision,o.acl_revision,o.official_source_version) =
            (spec.bucket,spec."objectKey",spec.revision,spec."aclRevision",spec."sourceVersion")
        JOIN broker.rag_document d ON
            (d.system_id,d.bucket,d.object_key,d.revision,d.source_version) =
            (o.system_id,o.bucket,o.object_key,o.official_revision,o.official_source_version)
        """


async def load_titles(db, system, permissions):
    """볼 권한이 있는 현재 문서의 {버킷: {경로: 제목}}입니다. 한 요청의 문서 도구가 읽는 구역으로 좁히지 않습니다."""
    state = await _active_documents(db, system)
    documents = []
    for ref in state["documents"] if state else ():
        area = find_source(state["policy"], ref["bucket"], ref["objectKey"])
        if area and set(area["permissions"]) <= permissions:
            documents.append(ref)
    if not documents:
        return {}
    rows = await (await db.execute(f'SELECT spec.bucket, spec."objectKey", d.title {_STORED_DOCUMENTS}',
                                   (Jsonb(documents), system))).fetchall()
    titles = {}
    for row in rows:
        titles.setdefault(row["bucket"], {})[row["objectKey"]] = row["title"]
    return titles


async def load_candidates(db, index, permissions, approved_sources):
    candidates = []
    system = index["system_id"]
    state = await _active_documents(db, system)
    if not state:
        return candidates
    approved = {(area["bucket"], area["prefix"]): area for area in approved_sources}
    current = {(doc["bucket"], doc["objectKey"]): doc for doc in state["documents"]}
    documents = []
    for ref in index["documents"]:
        key = ref["bucket"], ref["objectKey"]
        if ref != current.get(key):
            continue
        area = find_source(state["policy"], *key)
        if area and approved.get((area["bucket"], area["prefix"])) == area and set(area["permissions"]) <= permissions:
            documents.append(ref)
    if not documents:
        return candidates
    rows = await (await db.execute(
        f'SELECT spec.bucket, spec."objectKey", spec.revision, spec."aclRevision", d.title, d.parents {_STORED_DOCUMENTS}',
        (Jsonb(documents), system))).fetchall()
    for stored in rows:
        ref = reference(stored)
        for parent in stored["parents"]:
            for child in parent["children"]:
                text = _input(stored["title"], parent["section"], child["body"])
                candidates.append(ref | {
                    "title": stored["title"], "section": parent["section"], "parentBody": parent["body"],
                    "parentFrom": parent["line_from"], "parentTo": parent["line_to"], "parentChildren": parent["children"],
                    "lineFrom": child["line_from"], "lineTo": child["line_to"],
                    "input": text, "hash": input_hash(text),
                })
    if not candidates:
        return candidates
    rows = await (await db.execute("""
        SELECT input_hash,vector FROM broker.rag_vector WHERE system_id = %s AND space = %s AND input_hash = ANY(%s)
        """, (system, index["space"], list({row["hash"] for row in candidates})))).fetchall()
    vectors = {row["input_hash"]: row["vector"] for row in rows}
    return [row | {"vector": vectors[row["hash"]]} for row in candidates]
