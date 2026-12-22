import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from .json_codec import read_json
from .model_contract import canonical

SCHEMA = """
CREATE TABLE receiver_identity (fingerprint TEXT NOT NULL);
CREATE TABLE receiver_credential (
    digest TEXT PRIMARY KEY,
    principal TEXT NOT NULL
);
CREATE TABLE receiver_group (
    group_id TEXT PRIMARY KEY,
    generation INTEGER NOT NULL,
    clock_at TEXT NOT NULL,
    last_accept_at TEXT
);
CREATE TABLE receiver_fence (
    group_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    proof BLOB NOT NULL,
    PRIMARY KEY (group_id, generation)
);
CREATE TABLE receiver_call (
    group_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    endpoint_id TEXT NOT NULL,
    binding BLOB NOT NULL,
    received_at TEXT NOT NULL,
    terminal BLOB,
    PRIMARY KEY (call_id, attempt)
);
CREATE INDEX receiver_pending ON receiver_call (group_id, generation) WHERE terminal IS NULL;
"""


class DrainEpoch(NamedTuple):
    generation: int
    last_accept_at: str | None
    last_call_rowid: int | None


class ReceiverLedger:
    def __init__(self, path: Path, identity: str):
        self.path = path.absolute()
        self.identity = identity

    def initialize(self, groups):
        # 새 물리 경계의 일회성 초기화입니다. 누락된 운영 원장을 재생성하지 않습니다.
        descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        with closing(self._open()) as db:
            db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
            db.execute("INSERT INTO receiver_identity (fingerprint) VALUES (?)", (self.identity,))
            now = datetime.now(UTC).isoformat()
            db.executemany(
                "INSERT INTO receiver_group (group_id, generation, clock_at) VALUES (?, 1, ?)",
                [(group, now) for group in groups],
            )
            db.commit()

    def _open(self):
        db = sqlite3.connect(f"{self.path.as_uri()}?mode=rw", uri=True, timeout=1, isolation_level=None)
        try:
            db.execute("PRAGMA synchronous=EXTRA")
            db.row_factory = sqlite3.Row
        except sqlite3.Error:
            db.close()
            raise
        return db

    def ready(self):
        with closing(self._open()) as db:
            identities = db.execute("SELECT fingerprint FROM receiver_identity").fetchall()
            return len(identities) == 1 and identities[0]["fingerprint"] == self.identity

    def bind_credentials(self, credentials):
        with self._transaction() as db:
            for digest, principal in credentials.items():
                db.execute("INSERT OR IGNORE INTO receiver_credential VALUES (?, ?)", (digest, principal))
                saved = db.execute("SELECT principal FROM receiver_credential WHERE digest = ?", (digest,)).fetchone()
                if saved["principal"] != principal:
                    raise sqlite3.DatabaseError("이전 송신 세대 또는 다른 권한의 자격을 재사용할 수 없습니다")

    def replace_identity(self, identity):
        # 진행 중인 호출의 종료 증거를 잃지 않도록 미종결 호출이 없을 때만 바꿉니다.
        with self._transaction() as db:
            if db.execute("SELECT count(*) FROM receiver_call WHERE terminal IS NULL").fetchone()[0]:
                raise sqlite3.DatabaseError("종료하지 않은 모델 호출이 있어 수신 원장을 바꿀 수 없습니다")
            db.execute("UPDATE receiver_identity SET fingerprint = ?", (identity,))

    @contextmanager
    def _transaction(self):
        # 프로세스와 연결을 넘는 송신·차단 순서입니다. 원격 I/O 전에 커밋합니다.
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT fingerprint FROM receiver_identity").fetchone()[0] != self.identity:
                raise sqlite3.DatabaseError("수신 원장의 물리 경계가 다릅니다")
            yield db

    @staticmethod
    def _group(db, group_id):
        group = db.execute("SELECT * FROM receiver_group WHERE group_id = ?", (group_id,)).fetchone()
        now = datetime.now(UTC).isoformat()
        if now < group["clock_at"]:
            raise sqlite3.DatabaseError("수신 원장의 시계가 이전 기록보다 느립니다")
        return group, now

    @staticmethod
    def _call(db, binding):
        return db.execute(
            "SELECT * FROM receiver_call WHERE call_id = ? AND attempt = ?",
            (binding.call_id, binding.attempt),
        ).fetchone()

    @staticmethod
    def _fence(db, group, generation):
        return db.execute(
            "SELECT proof FROM receiver_fence WHERE group_id = ? AND generation = ?",
            (group, generation),
        ).fetchone()

    @staticmethod
    def _pending(db, group):
        return db.execute(
            "SELECT count(*) FROM receiver_call WHERE group_id = ? AND terminal IS NULL", (group,),
        ).fetchone()[0]

    def accept(self, binding, deadline, limit, endpoint_id, observes):
        with self._transaction() as db:
            group, now = self._group(db, binding.group)
            current = group["generation"]
            if now >= deadline or self._call(db, binding) is not None:
                return False
            pending = {
                (row["call_id"], row["attempt"]) for row in db.execute(
                    "SELECT call_id, attempt FROM receiver_call WHERE group_id = ? AND terminal IS NULL",
                    (binding.group,),
                )
            }
            fenced = self._fence(db, binding.group, current) is not None
            valid_generation = binding.generation == current + 1 if fenced and not pending else (
                binding.generation == current and not fenced
            )
            # 재기동 또는 관측 상실로 분리된 호출이 하나라도 있으면 그룹 전체를 격리합니다.
            # 수락 트랜잭션에서 미종결 집합을 읽은 시점의 실제 관측 상태로 판단합니다.
            if not valid_generation or len(pending) >= limit or not observes(pending):
                return False
            db.execute(
                """INSERT INTO receiver_call (group_id, call_id, attempt, generation, endpoint_id, binding, received_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (binding.group, binding.call_id, binding.attempt, binding.generation, endpoint_id,
                 canonical(binding.wire()), now),
            )
            db.execute(
                "UPDATE receiver_group SET generation = ?, clock_at = ?, last_accept_at = ? WHERE group_id = ?",
                (binding.generation, now, now, binding.group),
            )
            return True

    def complete(self, binding, observed_at, sign, *, outcome, upstream_status, response_digest):
        with self._transaction() as db:
            _, now = self._group(db, binding.group)
            call = self._call(db, binding)
            if call is None or call["binding"] != canonical(binding.wire()) or call["terminal"] is not None:
                raise sqlite3.DatabaseError("수신한 모델 호출의 원장 결속을 확인할 수 없습니다")
            if not call["received_at"] <= observed_at <= now:
                raise sqlite3.DatabaseError("모델 수신과 종료의 시각 순서가 잘못되었습니다")
            proof = sign(_ended(binding.wire(), call["received_at"], observed_at, outcome, upstream_status, response_digest))
            db.execute(
                "UPDATE receiver_call SET terminal = ? WHERE group_id = ? AND call_id = ? AND attempt = ?",
                (canonical(proof), binding.group, binding.call_id, binding.attempt),
            )
            db.execute("UPDATE receiver_group SET clock_at = ? WHERE group_id = ?", (now, binding.group))
            return proof

    def unterminated(self):
        with self._transaction() as db:
            rows = db.execute("SELECT call_id, attempt, endpoint_id FROM receiver_call WHERE terminal IS NULL")
            return {(row["call_id"], row["attempt"]): row["endpoint_id"] for row in rows}

    @staticmethod
    def _drain_epoch(db, group_id, group):
        # 종료된 호출도 원장에 보존하므로 같은 시각에 수락·종결된 호출까지 구별합니다.
        last_rowid = db.execute(
            "SELECT max(rowid) FROM receiver_call WHERE group_id = ?", (group_id,),
        ).fetchone()[0]
        return DrainEpoch(group["generation"], group["last_accept_at"], last_rowid)

    def drain_snapshot(self, group_id):
        with self._transaction() as db:
            group, _ = self._group(db, group_id)
            epoch = self._drain_epoch(db, group_id, group)
            rows = db.execute(
                "SELECT call_id, attempt, endpoint_id FROM receiver_call WHERE group_id = ? AND terminal IS NULL",
                (group_id,),
            )
            return epoch, {(row["call_id"], row["attempt"]): row["endpoint_id"] for row in rows}

    def settle_drained(self, group_id, calls, epoch, observed_at, sign):
        # 그룹 격리와 엔진 배출을 확인한 분리 호출만 저장된 결속으로 종결합니다.
        settled = 0
        with self._transaction() as db:
            group, now = self._group(db, group_id)
            if self._drain_epoch(db, group_id, group) != epoch:
                return 0
            for call_id, attempt in calls:
                call = db.execute(
                    """SELECT * FROM receiver_call WHERE call_id = ? AND attempt = ? AND group_id = ?
                       AND generation = ? AND terminal IS NULL""",
                    (call_id, attempt, group_id, epoch.generation),
                ).fetchone()
                if call is None:
                    continue
                if not call["received_at"] <= observed_at <= now:
                    raise sqlite3.DatabaseError("모델 수신과 배출 확인의 시각 순서가 잘못되었습니다")
                proof = sign(_ended(read_json(call["binding"]), call["received_at"], observed_at, "pool_drained", None, None))
                db.execute(
                    "UPDATE receiver_call SET terminal = ? WHERE call_id = ? AND attempt = ?",
                    (canonical(proof), call_id, attempt),
                )
                settled += 1
            db.execute("UPDATE receiver_group SET clock_at = ? WHERE group_id = ?", (now, group_id))
        return settled

    def fence(self, group_id, generation, sign):
        with self._transaction() as db:
            group, now = self._group(db, group_id)
            saved = self._fence(db, group_id, generation)
            if saved is not None:
                return read_json(saved["proof"])
            last = group["last_accept_at"]
            current = group["generation"]
            if generation != current:
                if (
                    generation != current + 1 or self._fence(db, group_id, current) is None
                    or self._pending(db, group_id)
                ):
                    return None
                # 브로커가 새 세대 첫 호출을 실제 송신하기 전에 소유권을 잃을 수도 있습니다.
                last = None
            proof = sign({
                "kind": "fence", "group": group_id, "generation": generation, "sender": f"{group_id}:{generation}",
                "effective_at": now, "last_accept_at": last or now,
                "new_connections_blocked": True, "existing_connections_blocked": True, "queued_sends_blocked": True,
            })
            db.execute(
                "INSERT INTO receiver_fence (group_id, generation, proof) VALUES (?, ?, ?)",
                (group_id, generation, canonical(proof)),
            )
            db.execute(
                "UPDATE receiver_group SET generation = ?, clock_at = ?, last_accept_at = ? WHERE group_id = ?",
                (generation, now, last, group_id),
            )
            return proof

    def terminal(self, binding, sign):
        """증거가 있으면 ("proof", 증거), 수신했지만 미종결이면 ("pending", None), 그 밖에는 ("unknown", None)입니다."""
        with self._transaction() as db:
            _, now = self._group(db, binding.group)
            call = self._call(db, binding)
            if call is not None:
                if call["binding"] != canonical(binding.wire()):
                    return "unknown", None
                if call["terminal"] is None:
                    return "pending", None
                return "proof", read_json(call["terminal"])
            if self._fence(db, binding.group, binding.generation) is None:
                return "unknown", None
            return "proof", sign({
                **binding.wire(), "kind": "terminal", "sealed": True, "state": "not_started", "observed_at": now,
            })


def _ended(wire, received_at, observed_at, outcome, upstream_status, response_digest):
    return {
        **wire, "kind": "terminal", "sealed": True, "state": "ended", "received_at": received_at,
        "ended_at": observed_at, "observed_at": observed_at, "response_sha256": response_digest,
        "outcome": outcome, "upstream_status": upstream_status,
    }
