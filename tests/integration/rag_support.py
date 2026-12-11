import json
import os
from types import SimpleNamespace

from nori_ai_broker.db import open_pool
from nori_ai_broker.knowledge.cli import execute
from nori_ai_broker.knowledge.documents import validate_document
from nori_ai_broker.knowledge.index import ingest_batch, inspection_record, stage_document
from nori_ai_broker.registration import RegistrationRevision

from test_model_routing import run_job, system_call
from test_workflow import hosted, runtime

BUCKET = "nori-rag-test"
KEY = "00.rag/user/operation.md"
ADMIN = "00.rag/admin/operation.md"
DOC_READ = ["AI_DOC_READ"]
ADMIN_READ = ["AI_DOC_READ", "AI_ADMIN_DOC_READ"]


def registration_for(registration_files, signer, host):
    hosted(registration_files, signer, host, "tc")
    path, raw = registration_files
    system = raw["systems"][signer.system]
    system["host"]["tools"]["document.admin"] = {
        "inputSchema": "document.admin.v1", "outputSchema": "permission.v1",
        "requiredPermissions": ADMIN_READ, "enabled": True,
    }
    system["documentSources"] = [
        {"bucket": BUCKET, "prefix": "00.rag/user/", "tool": "document.user", "resource": "user"},
        {"bucket": BUCKET, "prefix": "00.rag/admin/", "tool": "document.admin", "resource": "admin"},
    ]
    path.write_text(json.dumps(raw), encoding="utf-8")
    return RegistrationRevision.from_file(path)


def approved_runtime(receiver, registration, *, shared=False):
    data = runtime(receiver, registration)
    if shared:
        data = receiver.config(registration, n=4, q=6, shared=True, batch_turn=2)
        for profile in data["profiles"].values():
            if profile["role"] == "classification":
                profile.update(input_tokens=20_000, context_tokens=24_000)
    data["systems"]["system-a"].update({"call_budget": 12})
    return data


def markdown(body=None, *, title="설비 사용법", section="설비 작동 사용법"):
    return (f"# {title}\n"
            "~~~rag-meta\n유형: 사용 절차\n적용: 제품 판본 1\n확인일: 2026-12-01\n담당: 문서 담당\n~~~\n\n"
            f"## {section}\n~~~rag-meta\n원천: repo/settings.md @ sha256={'1' * 64} ; 설비 사용법\n~~~\n\n"
            f"{body or '설비 사용법과 작동 방법을 안내합니다.'}\n").encode()


async def stage_file(root, system, key, raw):
    path = root / BUCKET / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    from hashlib import sha256

    options = {"system": system, "bucket": BUCKET, "key": key, "file_root": root,
               "source_version": sha256(raw).hexdigest(), "s3_endpoint": None, "runtime_revision": None}
    async with open_pool(os.environ["NORI_BROKER_TEST_MIGRATOR_DSN"]) as pool:
        manifest = await execute(SimpleNamespace(action="inspect", **options), pool)
        record = root / f"{options['source_version']}.json"
        record.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        values = await execute(SimpleNamespace(action="stage", inspection=record, **options), pool)
        return values["candidate"]


async def stage_object(system, key, raw, source_version):
    prefix = key.rsplit("/", 1)[0] + "/"
    parsed = validate_document(raw, prefix=prefix)
    async with open_pool(os.environ["NORI_BROKER_TEST_MIGRATOR_DSN"]) as pool:
        return await stage_document(pool, system, BUCKET, key, raw, source_version,
                                    inspection_record(parsed, source_version))


async def process_ingest(api, egress, *, steps=8):
    store = api.app.state.jobs
    for _ in range(steps):
        await ingest_batch(store)
        if not await system_call(store, egress):
            break


async def process_job(api, egress, *, steps=8):
    for _ in range(steps):
        job = await run_job(api.app.state.jobs, egress)
        if job is None:
            return
