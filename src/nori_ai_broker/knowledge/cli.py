import argparse
import asyncio
import json
from hashlib import sha256
from pathlib import Path

from ..db import open_pool
from ..json_codec import read_json
from ..runtime import one
from .documents import DocumentError, validate_document
from .index import inspection_record, record_rejection, revoke_document, stage_document, stage_reindex
from .source import BUCKET, find_source, read_file, read_object, read_unversioned_object, validate_key


def _arguments():
    parser = argparse.ArgumentParser(description="검사된 문서 판본과 RAG 색인 관리")
    operations = parser.add_subparsers(dest="action", required=True)
    for name in ("inspect", "stage", "revoke", "reindex", "status"):
        command = operations.add_parser(name)
        command.add_argument("--system", required=True)
        if name in {"inspect", "stage", "revoke"}:
            command.add_argument("--bucket", required=True)
            command.add_argument("--key", required=True)
        if name in {"inspect", "stage"}:
            command.add_argument("--source-version", required=name == "stage")
            location = command.add_mutually_exclusive_group(required=True)
            location.add_argument("--file-root", type=Path)
            location.add_argument("--s3-endpoint")
            credentials = command.add_mutually_exclusive_group()
            credentials.add_argument("--s3-credential-file", type=Path)
            credentials.add_argument("--s3-credential-directory", type=Path, help="access-key와 secret-key가 있는 경로입니다")
            command.add_argument("--s3-ca-file", type=Path)
            command.add_argument("--s3-unversioned", action="store_true", help="S3 null 판본을 SHA-256으로 고정합니다")
        if name == "stage":
            command.add_argument("--inspection", required=True, type=Path)
            command.add_argument("--retire-key", help="공식 판본 폐기 또는 구획 이동이 확인된 기존 객체 키")
        if name in {"stage", "reindex"}:
            command.add_argument("--runtime-revision")
    return parser.parse_args()


def _read(args):
    unversioned = getattr(args, "s3_unversioned", False)
    ca_file = getattr(args, "s3_ca_file", None)
    credential_directory = getattr(args, "s3_credential_directory", None)
    if args.file_root:
        if unversioned or ca_file is not None or credential_directory is not None or not args.source_version:
            raise ValueError("파일 원천에는 원본 SHA-256을 지정해 주세요")
        raw = read_file(args.file_root, args.bucket, args.key)
        if sha256(raw).hexdigest() != args.source_version:
            raise DocumentError(1, "파일 원천의 승인된 SHA-256과 바이트가 다릅니다")
        return raw, args.source_version
    if credential_directory is not None:
        credential = {"aws_access_key_id": (credential_directory / "access-key").read_text(encoding="utf-8").strip(),
                      "aws_secret_access_key": (credential_directory / "secret-key").read_text(encoding="utf-8").strip()}
    else:
        credential = read_json(args.s3_credential_file.read_bytes()) if args.s3_credential_file else None
    if (not isinstance(credential, dict) or set(credential) != {"aws_access_key_id", "aws_secret_access_key"}
            or not all(isinstance(value, str) and value for value in credential.values())):
        raise ValueError("읽기 전용 S3 자격 참조를 확인해 주세요")
    if not unversioned:
        raw = read_object(args.s3_endpoint, args.bucket, args.key, args.source_version, credential, ca_file=ca_file)
        return raw, args.source_version
    if args.action == "stage" and not args.source_version:
        raise ValueError("S3 null 판본을 적재하려면 검사 때 확인한 SHA-256이 필요합니다")
    raw = read_unversioned_object(args.s3_endpoint, args.bucket, args.key, credential, ca_file=ca_file)
    source_version = f"sha256:{sha256(raw).hexdigest()}"
    if args.source_version and args.source_version != source_version:
        raise DocumentError(1, "S3 null 판본의 승인된 SHA-256과 바이트가 다릅니다")
    return raw, source_version


async def execute(args, pool):
    if args.action in {"inspect", "stage", "revoke"}:
        validate_key(args.key)
        if not BUCKET.fullmatch(args.bucket):
            raise ValueError("등록한 문서 버킷 이름을 확인해 주세요")
    if args.action == "revoke":
        return {"revoked": await revoke_document(pool, args.system, args.bucket, args.key)}
    if args.action == "reindex":
        return {"candidate": await stage_reindex(pool, args.system, args.runtime_revision)}
    async with pool.connection() as db:
        if args.action == "status":
            state = await one(db, "SELECT active_index, generation FROM broker.rag_state WHERE system_id = %s",
                              (args.system,))
            items = await (await db.execute("""
                SELECT i.id,i.status,i.space,i.runtime_revision,i.approved_at,i.finished_at,i.failure,
                       (SELECT count(*) FROM broker.rag_input p WHERE p.index_id = i.id AND NOT EXISTS
                         (SELECT 1 FROM broker.rag_vector v WHERE
                            v.system_id=i.system_id AND v.space=i.space AND v.input_hash=p.input_hash)) AS missing_inputs
                FROM broker.rag_index i WHERE i.system_id = %s ORDER BY i.approved_at DESC LIMIT 30
                """, (args.system,))).fetchall()
            rejected = await (await db.execute("""
                SELECT bucket,object_key,revision,source_version,line,reason,observed_at
                  FROM broker.rag_rejection WHERE system_id = %s ORDER BY observed_at DESC LIMIT 30
                """, (args.system,))).fetchall()
            return {"state": state, "indexes": items, "rejected": rejected}
        state = await one(db, "SELECT policy FROM broker.rag_state WHERE system_id = %s", (args.system,))
    policy = find_source(state["policy"], args.bucket, args.key) if state else None
    if args.action == "stage" and getattr(args, "retire_key", None):
        await revoke_document(pool, args.system, args.bucket, args.retire_key)
    try:
        if policy is None:
            raise DocumentError(1, "문서 원천의 등록 구획을 확인할 수 없습니다")
        raw, source_version = await asyncio.to_thread(_read, args)
    except (OSError, DocumentError) as error:
        failure = error if isinstance(error, DocumentError) else DocumentError(1, "등록한 파일 원천을 읽을 수 없습니다")
        if args.action == "stage":
            await record_rejection(pool, args.system, args.bucket, args.key, None, args.source_version, failure)
        raise failure from None
    if args.action == "inspect":
        document = validate_document(raw, prefix=policy["prefix"])
        return inspection_record(document, source_version)
    inspection = read_json(args.inspection.read_bytes())
    return {"candidate": await stage_document(
        pool, args.system, args.bucket, args.key, raw, source_version, inspection, runtime_revision=args.runtime_revision,
    )}


def main():
    args = _arguments()

    async def run():
        async with open_pool() as pool:
            return await execute(args, pool)

    try:
        value = asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
    except DocumentError as invalid:
        raise SystemExit(f"{invalid.line}행. {invalid.reason}") from None
    except (OSError, ValueError):
        raise SystemExit("문서 원천과 관리자 설정을 확인해 주세요") from None
    print(json.dumps(value, ensure_ascii=True, default=str))


if __name__ == "__main__":
    main()
