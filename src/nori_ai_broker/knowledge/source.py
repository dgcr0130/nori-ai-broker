from contextlib import closing
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from re import compile

from ..model_contract import https_base
from .documents import MAX_FILE_BYTES, DocumentError

BUCKET = compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
PREFIX = compile(r"(?:[A-Za-z0-9_.-]+/)+")
TC_SOURCES = {
    ("nori-tc", "00.rag/user/"): ("document.user", "user", frozenset({"AI_DOC_READ"})),
    ("nori-tc", "00.rag/admin/"): ("document.admin", "admin", frozenset({"AI_DOC_READ", "AI_ADMIN_DOC_READ"})),
}


@dataclass(frozen=True)
class DocumentSource:
    bucket: str
    prefix: str
    tool: str
    resource: str
    permissions: frozenset[str]
    contract: str

    def stored(self):
        return {"bucket": self.bucket, "prefix": self.prefix, "tool": self.tool,
                "resource": self.resource, "permissions": sorted(self.permissions), "contract": self.contract}


def _valid_parts(key):
    return not any(part in {"", ".", ".."} for part in key.split("/")) and "\\" not in key


def parse_sources(system, entries, host):
    if not isinstance(entries, list) or len(entries) > 32 or entries and host is None:
        raise ValueError("문서 원천 구획과 승인 도구를 등록해 주세요")
    sources = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"bucket", "prefix", "tool", "resource"}:
            raise ValueError("문서 원천의 버킷·경로·도구·범위를 확인해 주세요")
        bucket, prefix, tool, resource = (entry[name] for name in ("bucket", "prefix", "tool", "resource"))
        if (not all(isinstance(value, str) for value in (bucket, prefix, tool, resource))
                or not BUCKET.fullmatch(bucket) or not PREFIX.fullmatch(prefix) or not _valid_parts(prefix[:-1])
                or not 0 < len(resource) <= 256 or any(ord(char) < 32 or ord(char) == 127 for char in resource)):
            raise ValueError("문서 원천의 구획 형식이 잘못되었습니다")
        contract = host.tools.get(tool)
        if not tool.startswith("document.") or not contract or not contract.enabled or not contract.required_permissions:
            raise ValueError("문서 전용 승인 도구와 권한을 등록해 주세요")
        if system.upper() == "TC" and TC_SOURCES.get((bucket, prefix)) != (tool, resource, contract.required_permissions):
            raise ValueError("TC 문서 구획의 기존 권한 계약을 확인해 주세요")
        if any(item.bucket == bucket and (item.prefix.startswith(prefix) or prefix.startswith(item.prefix)) for item in sources):
            raise ValueError("같은 버킷 안에서 문서 경로가 겹칩니다")
        sources.append(DocumentSource(bucket, prefix, tool, resource, contract.required_permissions, contract.digest(tool)))
    return tuple(sorted(sources, key=lambda item: (item.bucket, item.prefix)))


def validate_key(key):
    if (not isinstance(key, str) or not key.endswith(".md") or len(key.encode("utf-8")) > 1024
            or not _valid_parts(key) or any(ord(char) < 32 or ord(char) == 127 for char in key)):
        raise ValueError("문서 객체 키를 확인해 주세요")


def find_source(policy, bucket, key):
    matches = [item for item in policy if item["bucket"] == bucket and key.startswith(item["prefix"])]
    return matches[0] if len(matches) == 1 else None


def read_file(root: Path, bucket: str, key: str) -> bytes:
    validate_key(key)
    base = root.resolve(strict=True)
    path = (base / bucket).joinpath(*PurePosixPath(key).parts).resolve(strict=True)
    if not path.is_relative_to(base / bucket) or not path.is_file():
        raise DocumentError(1, "등록한 원천 경로의 파일을 찾을 수 없습니다")
    with path.open("rb") as handle:
        return handle.read(MAX_FILE_BYTES + 1)


def read_object(endpoint: str, bucket: str, key: str, version: str, credential: dict,
                *, ca_file: Path | None = None) -> bytes:
    if not isinstance(version, str) or not version or version == "null":
        raise DocumentError(1, "S3 객체의 불변 VersionId가 필요합니다")
    return _read_s3(endpoint, bucket, key, version, credential, ca_file)


def read_unversioned_object(endpoint: str, bucket: str, key: str, credential: dict,
                            *, ca_file: Path | None = None) -> bytes:
    # 현재 객체를 읽으면 검사 도중 새로 등록된 판본을 가져올 수 있으므로 null 판본을 명시합니다.
    return _read_s3(endpoint, bucket, key, "null", credential, ca_file)


def _read_s3(endpoint, bucket, key, version, credential, ca_file):
    import boto3
    from botocore.config import Config
    from botocore.exceptions import BotoCoreError, ClientError

    validate_key(key)
    if ca_file is not None and not ca_file.is_file():
        raise DocumentError(1, "S3 서버를 검증할 CA 파일을 찾을 수 없습니다")
    allowed_versions = (None, "null") if version == "null" else (version,)
    config = Config(connect_timeout=2, read_timeout=5, retries={"total_max_attempts": 1},
                    s3={"addressing_style": "path"})
    try:
        with closing(boto3.client("s3", endpoint_url=https_base(endpoint), verify=str(ca_file) if ca_file else None,
                                  config=config, **credential)) as client:
            response = client.get_object(Bucket=bucket, Key=key, VersionId=version)
            with response["Body"] as stream:
                if response.get("VersionId") not in allowed_versions or response["ContentLength"] > MAX_FILE_BYTES:
                    raise DocumentError(1, "객체의 원천 판본과 크기를 확인할 수 없습니다")
                raw = stream.read(MAX_FILE_BYTES + 1)
                if len(raw) != response["ContentLength"]:
                    raise DocumentError(1, "객체의 원천 판본과 크기를 확인할 수 없습니다")
                return raw
    except (BotoCoreError, ClientError):
        raise DocumentError(1, "등록한 원천에서 문서 판본을 읽을 수 없습니다") from None
