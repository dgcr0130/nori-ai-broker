import asyncio
import logging
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing, asynccontextmanager, suppress
from contextvars import copy_context
from functools import partial
from pathlib import Path
from time import time_ns
from typing import Callable
from urllib.parse import unquote
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect

import httpx
from psycopg_pool import PoolTimeout

from .authorization import AccessDecisionClient
from .auth import AuthRejected, assertion_from, check_body_system, is_job_path, verify_actor, verify_service
from .conversations import Conversations
from .contracts import ContractRegistry, configure_contract_logging
from .db import API_DB_SECONDS, DATABASE_ERRORS, api_system, database_ready, ensure_system_revisions, open_pool, write_audit
from .events import EventNotifications, fetch_event_batch, stream_events, validate_cursor
from .evidence import export_evidence, read_audit, read_source
from .jobs import JobStore
from .json_codec import decode_base64url, read_json
from .registration import RegistrationRevision
from .review import list_reviews, problem as review_problem, resolve_review, review_detail, submit_feedback
from .wire import ApiProblem, admission_input, identifier, invalid_input

LOGGER = logging.getLogger(__name__)
AUTH_MESSAGE = "인증 또는 요청 범위를 확인할 수 없습니다."
UNAVAILABLE_MESSAGE = "요청을 처리할 수 없습니다. 잠시 후 다시 시도해 주세요."
EVENTS_PATH = re.compile(r"/v1/analyses/[^/]+/events")
INGRESS_VALIDATION_WORKERS = 4
INGRESS_SYSTEM_VALIDATIONS = 2


def _review_path(route):
    return route.startswith("/v1/answers/") or route == "/v1/reviews" or route.startswith("/v1/reviews/")


def _response(problem: ApiProblem) -> Response:
    headers = {"Retry-After": str(problem.retry_after)} if problem.retry_after else None
    if problem.body is None:
        return Response(status_code=problem.status, headers=headers)
    return JSONResponse(problem.body, problem.status, headers=headers)


def _database_unavailable(request_id) -> Response:
    return _response(ApiProblem(503, {"message": UNAVAILABLE_MESSAGE, "requestId": str(request_id)}, 1))


def _cursor_key() -> bytes:
    try:
        key = decode_base64url(Path(os.environ["NORI_BROKER_CURSOR_KEY_FILE"]).read_text("utf-8").strip())
        if len(key) < 32:
            raise ValueError
        return key
    except (KeyError, OSError, ValueError):
        raise ValueError("브로커 대화 커서 키 설정을 확인해 주세요") from None


def _system_limit_from_env(name: str) -> int:
    try:
        limit = int(os.environ[name])
        if limit < 1:
            raise ValueError
        return limit
    except (KeyError, ValueError):
        raise ValueError(f"{name} 환경 변수에 1 이상의 정수를 지정해 주세요") from None


class IngressDatabase:
    def __init__(self, receive, deadline: float | None, pending: set[asyncio.Task]):
        self.receive = receive
        self.deadline = deadline
        self.pending = pending

    async def disconnected(self):
        while (await self.receive())["type"] != "http.disconnect":
            continue

    async def run(self, operation, *args, **kwargs):
        if self.deadline is None:
            return await operation(*args, **kwargs)
        loop = asyncio.get_running_loop()
        remaining = self.deadline - loop.time()
        if remaining <= 0:
            raise PoolTimeout
        # DB 작업만 분리해 취소 후 정리를 기다리는 동안 응답 헤더가 지연되지 않게 합니다.
        task = asyncio.create_task(operation(*args, **kwargs))
        self.pending.add(task)
        task.add_done_callback(self._collect)
        disconnect = asyncio.create_task(self.disconnected()) if self.receive is not None else None
        watched = (task, disconnect) if disconnect is not None else (task,)
        try:
            done, _ = await asyncio.wait(watched, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            if disconnect in done:
                disconnect.result()
                raise ClientDisconnect
            if task in done and loop.time() < self.deadline:
                return task.result()
            raise PoolTimeout
        finally:
            if not task.done():
                task.cancel()
            if disconnect is not None:
                disconnect.cancel()
                with suppress(asyncio.CancelledError):
                    await disconnect

    def _collect(self, task):
        self.pending.discard(task)
        if not task.cancelled():
            task.exception()


class IngressValidation:
    def __init__(self, systems):
        self.executor = ThreadPoolExecutor(max_workers=INGRESS_VALIDATION_WORKERS)
        self.available = asyncio.Semaphore(INGRESS_VALIDATION_WORKERS)
        self.unverified = asyncio.Semaphore(1)
        self.systems = {system: asyncio.Semaphore(INGRESS_SYSTEM_VALIDATIONS) for system in systems}

    async def run(self, deadline, operation, *args, system=None, **kwargs):
        if deadline is None:
            return operation(*args, **kwargs)
        loop = asyncio.get_running_loop()
        timeout = asyncio.timeout_at(deadline)
        slot = self.unverified if system is None else self.systems[system]
        try:
            async with timeout:
                await slot.acquire()
                try:
                    await self.available.acquire()
                except BaseException:
                    slot.release()
                    raise
                try:
                    if loop.time() >= deadline:
                        raise PoolTimeout
                    work = partial(operation, *args, **kwargs)
                    future = loop.run_in_executor(self.executor, copy_context().run, work)
                except BaseException:
                    self._release(slot)
                    raise
                # 응답 기한이 지나도 실행 중인 검증이 끝날 때까지 자리를 보유합니다.
                future.add_done_callback(partial(self._release, slot))
                await asyncio.wait((future,))
                if loop.time() >= deadline:
                    raise PoolTimeout
                return future.result()
        except TimeoutError:
            if timeout.expired():
                raise PoolTimeout from None
            raise

    def _release(self, slot, future=None):
        self.available.release()
        slot.release()
        if future is not None and not future.cancelled():
            future.exception()


class _IngressHeaderExpired(Exception):
    pass


class IngressAuthentication:
    def __init__(self, app, clock: Callable[[], int], admission_concurrency: int, stream_limit: int):
        self.app = app
        self.clock = clock
        self.admission_concurrency = admission_concurrency
        self.stream_limit = stream_limit
        self.admissions: Counter[str] = Counter()
        self.streams: Counter[str] = Counter()
        self.unverified_audit = asyncio.Semaphore(1)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        loop = asyncio.get_running_loop()
        entered = loop.time()
        root = scope.get("root_path", "")
        path = scope["path"]
        if b";" in scope.get("raw_path", b""):
            path = "/".join(
                unquote(segment.split(b";", 1)[0]) for segment in scope["raw_path"].split(b"/")
            )
            scope = {**scope, "path": path}
        route = path[len(root):] if root and path.startswith(root + "/") else path
        if not route.startswith("/v1/") and route != "/v1":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        request_id = uuid4()
        pool = request.app.state.pool
        method = scope["method"]
        admission = is_job_path(method, route)
        events = method == "GET" and EVENTS_PATH.fullmatch(route) is not None
        limited = admission or events
        # 접수 응답이 유실되어도 기한 내 커밋된 결과는 같은 key로 재생합니다.
        database = IngressDatabase(
            receive if events else None,
            entered + API_DB_SECONDS if limited else None,
            request.app.state.ingress_tasks,
        )
        validation = request.app.state.ingress_validation
        service = None
        actor = None
        # 본문을 받는 데 사용한 시간만큼 감사와 업무 SQL의 남은 기한도 줄어듭니다.
        body_timeout = asyncio.timeout_at(database.deadline)
        try:
            service = await validation.run(
                database.deadline, verify_service,
                request.headers.getlist("authorization"), request.app.state.registration,
            )
            async with body_timeout:
                if limited:
                    # 본문의 결합과 JSON 처리는 수신 루프 밖의 같은 검증 경계에서 수행합니다.
                    chunks = [chunk async for chunk in request.stream() if chunk]
                else:
                    chunks = [await request.body()]
            actor, body, body_size, malformed, mismatch = await validation.run(
                database.deadline, self._verify_body, chunks, request.headers.getlist("x-actor-assertion"),
                service, route, admission, system=service.system_id,
            )
            if mismatch is not None:
                raise AuthRejected(mismatch)
        except ClientDisconnect:
            return
        except PoolTimeout:
            await _database_unavailable(request_id)(scope, receive, send)
            return
        except TimeoutError:
            if not body_timeout.expired():
                raise
            await _database_unavailable(request_id)(scope, receive, send)
            return
        except AuthRejected as rejected:
            token = api_system.set(service.system_id if service else None)
            try:
                await database.run(
                    write_audit if service else self._audit_unverified,
                    pool, "AUTH_REJECTED", request_id,
                    system=service.system_id if service else None,
                    subject=actor.subject if actor else None,
                    reason=rejected.reason,
                    http_status=rejected.status,
                )
            except DATABASE_ERRORS:
                await self._audit_unavailable(request_id, scope, receive, send)
                return
            except ClientDisconnect:
                return
            finally:
                api_system.reset(token)
            reply = JSONResponse({"message": AUTH_MESSAGE, "requestId": str(request_id)}, rejected.status)
            await reply(scope, receive, send)
            return

        # 동기 인증에 사용한 시간도 시스템 자리 판정과 감사 전에 반영합니다.
        if database.deadline is not None and loop.time() >= database.deadline:
            await _database_unavailable(request_id)(scope, receive, send)
            return

        system = actor.system_id
        slots, limit = (self.admissions, self.admission_concurrency) if admission else (self.streams, self.stream_limit)
        if limited and slots[system] >= limit:
            await _response(ApiProblem(503, {"error": "QUEUE_FULL"}, 1))(scope, receive, send)
            return

        if limited:
            slots[system] += 1
        token = api_system.set(system)
        header_timeout = asyncio.timeout_at(database.deadline)

        async def send_before_deadline(message):
            if message["type"] == "http.response.start":
                if loop.time() >= database.deadline:
                    raise _IngressHeaderExpired
                header_timeout.reschedule(None)
            await send(message)

        try:
            try:
                await database.run(write_audit, pool, "API_REQUEST", request_id, system=system, subject=actor.subject)
            except DATABASE_ERRORS:
                await self._audit_unavailable(request_id, scope, receive, send)
                return

            request.state.request_id = request_id
            request.state.actor = actor
            request.state.body = body
            request.state.body_size = body_size
            request.state.body_malformed = malformed
            request.state.route = route
            request.state.ingress_db = database
            async with header_timeout:
                await self.app(scope, receive, send_before_deadline if limited else send)
        except TimeoutError:
            if not header_timeout.expired():
                raise
            await _database_unavailable(request_id)(scope, receive, send)
        except _IngressHeaderExpired:
            await _database_unavailable(request_id)(scope, receive, send)
        except ClientDisconnect:
            return
        finally:
            api_system.reset(token)
            if limited:
                slots[system] -= 1

    def _verify_body(self, chunks, assertion_headers, service, route, admission):
        data = b"".join(chunks)
        malformed = False
        try:
            body = read_json(data) if data else None
        except (ValueError, RecursionError):
            if not _review_path(route):
                raise AuthRejected("ACTOR_ASSERTION_MISSING") from None
            body, malformed = None, True
        actor = verify_actor(assertion_from(assertion_headers, body), service, job=admission, clock=self.clock)
        try:
            check_body_system(body, actor.system_id)
        except AuthRejected as mismatch:
            return actor, body, len(data), malformed, mismatch.reason
        return actor, body, len(data), malformed, None

    async def _audit_unverified(self, *args, **kwargs):
        if self.unverified_audit.locked():
            raise PoolTimeout
        async with self.unverified_audit:
            await write_audit(*args, **kwargs)

    @staticmethod
    async def _audit_unavailable(request_id, scope, receive, send):
        LOGGER.warning("인입 감사 커밋에 실패했습니다", extra={"request_id": str(request_id)})
        await _database_unavailable(request_id)(scope, receive, send)


def create_app(
    *,
    admission_concurrency: int,
    stream_limit: int,
    conninfo: str | None = None,
    registration: RegistrationRevision | None = None,
    cursor_key: bytes | None = None,
    clock: Callable[[], int] = time_ns,
    heartbeat: float = 15.0,
    phase_one_admission: bool = False,
) -> FastAPI:
    if type(admission_concurrency) is not int or admission_concurrency < 1:
        raise ValueError("admission_concurrency는 1 이상의 정수여야 합니다")
    if type(stream_limit) is not int or stream_limit < 1:
        raise ValueError("stream_limit은 1 이상의 정수여야 합니다")
    pre_model = os.getenv("NORI_BROKER_PRE_MODEL", "false")
    if pre_model not in {"true", "false"}:
        raise ValueError("NORI_BROKER_PRE_MODEL은 true 또는 false여야 합니다")
    if registration is None:
        try:
            registration_file = Path(os.environ["NORI_BROKER_REGISTRATION_FILE"])
        except KeyError:
            raise ValueError("브로커 등록 파일 설정을 확인해 주세요") from None
        registration = RegistrationRevision.from_file(registration_file)
    if cursor_key is None:
        cursor_key = _cursor_key()
    if len(cursor_key) < 32 or heartbeat <= 0:
        raise ValueError("브로커 커서 키와 이벤트 설정을 확인해 주세요")

    @asynccontextmanager
    async def lifespan(app):
        pool = open_pool(conninfo)
        await pool.open()
        try:
            if not await database_ready(pool):
                raise RuntimeError("브로커 DB의 로그인과 마이그레이션 판본을 확인해 주세요")
            try:
                trusted = await ensure_system_revisions(pool, registration)
            except DATABASE_ERRORS:
                raise RuntimeError("브로커 등록 revision 저장에 실패했습니다") from None
            app.state.pool = pool
            app.state.ingress_tasks = set()
            pool.limit_api_connections(trusted)
            app.state.registration = registration.restricted(trusted)
            app.state.ingress_validation = IngressValidation(trusted)
            contracts = ContractRegistry(app.state.registration)
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as host_http:
                first_started = asyncio.get_running_loop().time()
                await contracts.refresh(host_http)
                app.state.jobs = JobStore(pool, phase_one_admission=phase_one_admission,
                                          access=AccessDecisionClient(host_http, app.state.registration, contracts, pool=pool))
                app.state.conversations = Conversations(app.state.jobs, cursor_key)
                app.state.notifications = EventNotifications()

                listener = asyncio.create_task(app.state.notifications.listen(pool.settings))
                refresh = asyncio.create_task(contracts.refresh_periodically(host_http, first_started=first_started))
                try:
                    yield
                finally:
                    listener.cancel()
                    refresh.cancel()
                    try:
                        with suppress(asyncio.CancelledError):
                            await listener
                    finally:
                        with suppress(asyncio.CancelledError):
                            await refresh
        finally:
            try:
                pending = getattr(app.state, "ingress_tasks", ())
                if pending:
                    await asyncio.gather(*tuple(pending), return_exceptions=True)
                await pool.close()
            finally:
                validation = getattr(app.state, "ingress_validation", None)
                if validation is not None:
                    await asyncio.to_thread(validation.executor.shutdown)

    app = FastAPI(
        lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False
    )
    app.add_middleware(
        IngressAuthentication, clock=clock, admission_concurrency=admission_concurrency, stream_limit=stream_limit,
    )

    @app.exception_handler(ApiProblem)
    async def api_problem(_: Request, problem: ApiProblem) -> Response:
        return _response(problem)

    @app.exception_handler(HTTPException)
    async def routing_problem(_: Request, problem: HTTPException) -> Response:
        if problem.status_code == 404:
            return Response(status_code=404)
        return JSONResponse({"message": "요청 경로를 확인해 주세요"}, problem.status_code, problem.headers)

    async def database_problem(request: Request, _: Exception) -> Response:
        request_id = request.state.request_id
        LOGGER.warning("브로커 DB 작업에 실패했습니다", extra={"request_id": str(request_id)})
        if _review_path(request.state.route):
            return _response(review_problem(request_id, 503, "REVIEW_UNAVAILABLE"))
        return _database_unavailable(request_id)

    for error in DATABASE_ERRORS:
        app.add_exception_handler(error, database_problem)

    @app.get("/health/live")
    async def live():
        return {"status": "UP"}

    @app.get("/health/ready")
    async def ready():
        if not await database_ready(app.state.pool):
            return Response(status_code=503)
        return {"status": "UP"}

    @app.post("/v1/query", status_code=202)
    @app.post("/v1/analyses", status_code=202)
    @app.post("/v1/conversations/{conversation_id}/messages", status_code=202)
    async def admit(request: Request):
        # 기존 DB에 운영 판본이 남아 있어도 모델 연결 전에는 새 작업을 받아서는 안 됩니다.
        if pre_model == "true":
            raise ApiProblem(503, {"error": "INFERENCE_UNAVAILABLE"}, 60)
        keys = request.headers.getlist("idempotency-key")
        if len(keys) > 1:
            raise invalid_input()
        actor = request.state.actor
        database = request.state.ingress_db
        data = await app.state.ingress_validation.run(
            database.deadline, admission_input, request.state.route, request.state.body, actor.system_id,
            request.path_params.get("conversation_id"), keys[0] if keys else None,
            system=actor.system_id,
        )
        return await database.run(app.state.jobs.admit_job, actor, data, app.state.registration, request.state.request_id)

    @app.get("/v1/analyses/{job_id}")
    async def read_job(request: Request, job_id: str):
        return await app.state.jobs.read_job(request.state.actor, identifier(job_id))

    @app.post("/v1/analyses/{job_id}/cancel", status_code=204)
    async def cancel_job(request: Request, job_id: str):
        await app.state.jobs.cancel_job(request.state.actor, identifier(job_id), request.state.request_id)
        return Response(status_code=204)

    class EventStreamResponse(StreamingResponse):
        def __init__(self, body):
            super().__init__(
                body, media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
            self.events = body

        async def __call__(self, scope, receive, send):
            # 전송 중 연결이 끊겨도 반복자를 닫아 이벤트 대기 등록을 해제합니다.
            async with aclosing(self.events):
                await super().__call__(scope, receive, send)

    @app.get("/v1/analyses/{job_id}/events")
    async def events(request: Request, job_id: str):
        actor = request.state.actor
        job = identifier(job_id)
        ids = request.headers.getlist("last-event-id")
        database = request.state.ingress_db
        cursor = await database.run(validate_cursor, app.state.pool, actor, job, ids)
        if await app.state.ingress_validation.run(database.deadline, clock, system=actor.system_id) >= actor.expires_ns:
            raise ApiProblem(404)

        async def poll(cursor: int) -> list[dict]:
            # 연결 종료는 StreamingResponse가 감시하고 DB 정리는 별도 태스크에서 마칩니다.
            database = IngressDatabase(
                receive=None,
                deadline=asyncio.get_running_loop().time() + API_DB_SECONDS,
                pending=app.state.ingress_tasks,
            )
            return await database.run(fetch_event_batch, app.state.pool, actor, job, cursor)

        body = stream_events(
            poll, app.state.notifications, actor, job, cursor, clock=clock, heartbeat=heartbeat
        )
        return EventStreamResponse(body)

    @app.post("/v1/conversations", status_code=201)
    async def create_conversation(request: Request):
        return await app.state.conversations.create(request.state.actor)

    @app.get("/v1/conversations")
    async def list_conversations(request: Request):
        try:
            limit = int(request.query_params.get("limit") or "20")
        except ValueError:
            raise invalid_input() from None
        return await app.state.conversations.list(
            request.state.actor, request.query_params.get("after", ""), limit
        )

    @app.get("/v1/conversations/{conversation_id}")
    async def read_conversation(request: Request, conversation_id: str):
        return await app.state.conversations.read(request.state.actor, identifier(conversation_id))

    @app.get("/v1/analyses/{job_id}/evidence/{evidence_id}/source")
    async def evidence_source(request: Request, job_id: str, evidence_id: str):
        return await read_source(app.state.jobs, request.state.actor, identifier(job_id), evidence_id)

    @app.get("/v1/analyses/{job_id}/blocks/{block_id}/export")
    async def block_export(request: Request, job_id: str, block_id: str):
        return await export_evidence(app.state.jobs, request.state.actor, identifier(job_id), block_id)

    @app.get("/v1/audit/jobs/{job_id}")
    async def audit(request: Request, job_id: str):
        return await read_audit(app.state.jobs, request.state.actor, identifier(job_id))

    def feedback_id(request, value):
        try:
            return identifier(value)
        except ApiProblem:
            raise review_problem(request.state.request_id, 404, "NOT_FOUND") from None

    def feedback_body(request):
        if request.state.body_size > 65536 or request.state.body_malformed:
            raise review_problem(request.state.request_id)
        body = request.state.body
        if isinstance(body, dict):
            body = {key: value for key, value in body.items() if key != "contextRef"}
        return body

    @app.put("/v1/answers/{answer_id}/feedback")
    async def feedback(request: Request, answer_id: str):
        return await submit_feedback(app.state.jobs, request.state.actor, feedback_id(request, answer_id),
                                     feedback_body(request), request.state.request_id)

    @app.get("/v1/reviews")
    async def reviews(request: Request):
        try:
            limit = int(request.query_params.get("limit") or "20")
        except ValueError:
            raise review_problem(request.state.request_id) from None
        return await list_reviews(app.state.jobs, request.state.actor, request.query_params.get("state", "OPEN"),
                                  request.query_params.get("after", ""), limit, cursor_key, request.state.request_id)

    @app.get("/v1/reviews/{id}")
    async def review(request: Request, id: str):
        return await review_detail(app.state.jobs, request.state.actor, feedback_id(request, id), request.state.request_id)

    @app.post("/v1/reviews/{id}/resolve")
    async def resolve(request: Request, id: str):
        return await resolve_review(app.state.jobs, request.state.actor, feedback_id(request, id),
                                    feedback_body(request), request.state.request_id)

    @app.delete("/v1/conversations/{conversation_id}", status_code=204)
    async def delete_conversation(request: Request, conversation_id: str):
        await app.state.conversations.delete(request.state.actor, identifier(conversation_id))
        return Response(status_code=204)

    return app


def main() -> None:
    configure_contract_logging()
    factory = partial(
        create_app,
        admission_concurrency=_system_limit_from_env("NORI_BROKER_SYSTEM_ADMISSION_CONCURRENCY"),
        stream_limit=_system_limit_from_env("NORI_BROKER_SYSTEM_STREAM_LIMIT"),
    )
    config = uvicorn.Config(
        factory, factory=True, host="0.0.0.0", port=8000,
        access_log=False, proxy_headers=False, timeout_graceful_shutdown=5,
    )
    asyncio.run(uvicorn.Server(config).serve(), loop_factory=asyncio.SelectorEventLoop)


if __name__ == "__main__":
    main()
