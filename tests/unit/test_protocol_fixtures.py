from hashlib import sha256
from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "protocol-v2"
DIGESTS = {
    "contract-s1.json": "d2f2edf9af0d55750785782bc42064a06b902c6dbf02ac8d3233064c06d076b0",
    "contract-header.json": "c4b1f501f57f5ffc9cec9be14a7996e5e369645fccdae32d69e8834046563a8e",
    "contract-tc.json": "f74e4968207a57dcbce0b1f2f8ae54e68bfa372c20e19e5b1833e808ae6341ea",
    "decision-request.json": "de37706bf401a22c8e7287dd73ad7728b6c533d2af21ce1ffdc30973eefde0cb",
    "decision-response-allow.json": "2b741a7490ca62d5b93a6da0965134e18858c64cc4162de86382281226044618",
    "decision-response-mixed.json": "f81ba3ef6f69d7d5fec4cbbca821b711d1afa362c546ff5401a68a8d6caa8938",
    "decision-response-unavailable.json": "3d7470af2613a15adfb2e1478f15ca91a40721f1307e2d1b765ec9eb877ef634",
}


def test_fixture_digests():
    assert sorted(path.name for path in FIXTURES.iterdir()) == sorted(DIGESTS)
    assert {name: sha256((FIXTURES / name).read_bytes()).hexdigest() for name in DIGESTS} == DIGESTS
