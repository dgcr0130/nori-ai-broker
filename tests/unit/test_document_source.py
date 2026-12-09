import json
from argparse import Namespace
from hashlib import sha256
from io import BytesIO
from unittest.mock import Mock

import boto3
import pytest

from nori_ai_broker.knowledge.cli import _read
from nori_ai_broker.knowledge.documents import DocumentError
from nori_ai_broker.knowledge.source import read_object, read_unversioned_object


BUCKET = "nori-tc"
KEY = "00.rag/user/example.md"
ENDPOINT = "https://s3.example.test:8333"
CREDENTIAL = {"aws_access_key_id": "test-id", "aws_secret_access_key": "test-key"}


@pytest.fixture
def source(monkeypatch, tmp_path):
    factory = Mock()
    monkeypatch.setattr(boto3, "client", factory)
    credential_file = tmp_path / "s3.json"
    credential_file.write_text(json.dumps(CREDENTIAL), encoding="utf-8")
    ca_file = tmp_path / "ca.crt"
    ca_file.touch()
    args = Namespace(action="inspect", bucket=BUCKET, key=KEY, file_root=None,
                     s3_endpoint=ENDPOINT, s3_unversioned=True, s3_ca_file=ca_file,
                     s3_credential_file=credential_file, source_version=None)
    return factory, args


def object_response(raw, **fields):
    return {"Body": BytesIO(raw), "ContentLength": len(raw), **fields}


def test_unversioned_document_stays_bound_to_inspected_bytes(source):
    factory, args = source
    client = factory.return_value
    raw = b"inspected"
    client.get_object.side_effect = [object_response(raw), object_response(raw, VersionId="null"),
                                     object_response(b"changed", VersionId="null")]

    expected = f"sha256:{sha256(raw).hexdigest()}"
    assert _read(args) == (raw, expected)
    factory.assert_called_once()
    assert factory.call_args.kwargs["endpoint_url"] == ENDPOINT
    assert factory.call_args.kwargs["verify"] == str(args.s3_ca_file)
    client.get_object.assert_called_once_with(Bucket=BUCKET, Key=KEY, VersionId="null")

    args.action, args.source_version = "stage", expected
    assert _read(args) == (raw, expected)
    with pytest.raises(DocumentError, match="승인된 SHA-256"):
        _read(args)
    assert client.close.call_count == 3


def test_versioned_document_requires_the_requested_s3_version(source):
    factory, _ = source
    client = factory.return_value
    client.get_object.side_effect = [object_response(b"versioned", VersionId="v1"),
                                     object_response(b"different", VersionId="v2"),
                                     object_response(b"versioned", VersionId="v1")]
    assert read_object(ENDPOINT, BUCKET, KEY, "v1", CREDENTIAL) == b"versioned"
    client.get_object.assert_called_once_with(Bucket=BUCKET, Key=KEY, VersionId="v1")
    with pytest.raises(DocumentError, match="원천 판본"):
        read_object(ENDPOINT, BUCKET, KEY, "v1", CREDENTIAL)
    with pytest.raises(DocumentError, match="원천 판본"):
        read_unversioned_object(ENDPOINT, BUCKET, KEY, CREDENTIAL)


def test_s3_refuses_insecure_transport_and_requires_opt_in_for_null_version(source):
    factory, _ = source
    with pytest.raises(DocumentError, match="불변 VersionId"):
        read_object(ENDPOINT, BUCKET, KEY, "null", CREDENTIAL)
    with pytest.raises(ValueError, match="HTTPS"):
        read_unversioned_object("http://s3.example.test:8333", BUCKET, KEY, CREDENTIAL)
    factory.assert_not_called()


def test_s3_credential_directory_reads_only_the_projected_keys(source, tmp_path):
    factory, args = source
    args.s3_credential_directory = tmp_path
    (tmp_path / "access-key").write_text("test-id\n", encoding="utf-8")
    (tmp_path / "secret-key").write_text("test-key\n", encoding="utf-8")
    (tmp_path / "unused-key").touch()
    args.s3_credential_file.unlink()
    factory.return_value.get_object.return_value = object_response(b"source")

    assert _read(args)[0] == b"source"
    assert factory.call_args.kwargs["aws_access_key_id"] == "test-id"
    assert factory.call_args.kwargs["aws_secret_access_key"] == "test-key"
