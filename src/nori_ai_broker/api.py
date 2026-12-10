import asyncio
import logging
import os
from collections import Counter, defaultdict
from contextlib import aclosing, asynccontextmanager, suppress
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

from .authorization import AccessDecisionClient
from .auth import AuthRejected, assertion_from, check_body_system, is_job_path, verify_actor, verify_service
from .conversations import Conversations
from .contracts import CONTRACT_REFRESH_SECONDS, ContractRegistry, configure_contract_logging
from .db import DATABASE_ERRORS, database_ready, ensure_system_revisions, open_pool, write_audit
from .events import EventNotifications, stream_events, validate_cursor
from .evidence import export_evidence, read_audit, read_source
from .jobs import JobStore
from .json_codec import decode_base64url, read_json
from .registration import RegistrationRevision
from .review import list_reviews, problem as review_problem, resolve_review, review_detail, submit_feedback
from .wire import ApiProblem, admission_input, identifier, invalid_input

LOGGER = logging.getLogger(__name__)
AUTH_MESSAGE = "인증 또는 요청 범위를 확인할 수 없습니다."
UNAVAILABLE_MESSAGE = "요청을 처리할 수 없습니다. 잠시 후 다시 시도해 주세요."


def _review_path(route):
    return route.startswith("/v1/answers/") or route == "/v1/reviews" or route.startswith("/v1/reviews/")


def _response(problem: ApiProblem) -> Response:
    headers = {"Retry-After": str(problem.retry_after)} if problem.retry_after else None
    if problem.body is None:
        return Response(status_code=problem.status, headers=headers)
    return JSONResponse(problem.body, problem.status, headers=headers)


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


class IngressAuthentication:
    def __init__(self, app, clock: Callable[[], int]):
        self.app = app
        self.clock = clock

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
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
        service = None
        actor = None
        try:
            service = verify_service(request.headers.getlist("authorization"), request.app.state.registration)
            data = await request.body()
            malformed = False
            try:
                body = read_json(data) if data else None
            except (ValueError, RecursionError):
                if not _review_path(route):
                    raise AuthRejected("ACTOR_ASSERTION_MISSING") from None
                body, malformed = None, True
            actor = verify_actor(
                assertion_from(request.headers.getlist("x-actor-assertion"), body),
                service,
                job=is_job_path(scope["method"], route),
                clock=self.clock,
            )
            check_body_system(body, actor.system_id)
        except ClientDisconnect:
            return
        except AuthRejected as rejected:
            try:
                await write_audit(
                    pool, "AUTH_REJECTED", request_id,
                    system=service.system_id if service else None,
                    subject=actor.subject if actor else None,
                    reason=rejected.reason,
                    http_status=rejected.status,
                )
            except DATABASE_ERRORS:
                await self._audit_unavailable(request_id, scope, receive, send)
                return
            reply = JSONResponse({"message": AUTH_MESSAGE, "requestId": str(request_id)}, rejected.status)
            await reply(scope, receive, send)
            return

        try:
            await write_audit(
                pool, "API_REQUEST", request_id, system=actor.system_id, subject=actor.subject
            )
        except DATABASE_ERRORS:
            await self._audit_unavailable(request_id, scope, receive, send)
            return

        request.state.request_id = request_id
        request.state.actor = actor
        request.state.body = body
        request.state.body_size = len(data)
        request.state.body_malformed = malformed
        request.state.route = route
        await self.app(scope, receive, send)

    @staticmethod
    async def _audit_unavailable(request_id, scope, receive, send):
        LOGGER.warning("인입 감사 커밋에 실패했습니다", extra={"request_id": str(request_id)})
        reply = JSONResponse(
            {"message": UNAVAILABLE_MESSAGE, "requestId": str(request_id)}, 503, {"Retry-After": "1"}
        )
        await reply(scope, receive, send)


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

    admission_slots = defaultdict(lambda: asyncio.Semaphore(admission_concurrency))
    open_streams: Counter[str] = Counter()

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
            app.state.registration = registration.restricted(trusted)
            contracts = ContractRegistry(app.state.registration)
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as host_http:
                await contracts.refresh(host_http)
                app.state.jobs = JobStore(pool, phase_one_admission=phase_one_admission,
                                          access=AccessDecisionClient(host_http, app.state.registration, contracts, pool=pool))
                app.state.conversations = Conversations(app.state.jobs, cursor_key)
                app.state.notifications = EventNotifications()

                async def refresh_closed():
                    while True:
                        await asyncio.sleep(CONTRACT_REFRESH_SECONDS)
                        await contracts.refresh(host_http)

                listener = asyncio.create_task(app.state.notifications.listen(pool.settings))
                refresh = asyncio.create_task(refresh_closed())
                try:
                    yield
                finally:
                    listener.cancel()
                    refresh.cancel()
                    with suppress(asyncio.CancelledError):
                        await listener
                    with suppress(asyncio.CancelledError):
                        await refresh
        finally:
            await pool.close()

    app = FastAPI(
        lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False
    )
    app.add_middleware(IngressAuthentication, clock=clock)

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
        return _response(ApiProblem(
            503, {"message": UNAVAILABLE_MESSAGE, "requestId": str(request_id)}, 1
        ))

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
        data = admission_input(
            request.state.route, request.state.body, actor.system_id,
            request.path_params.get("conversation_id"), keys[0] if keys else None,
        )
        slots = admission_slots[actor.system_id]
        if slots.locked():
            raise ApiProblem(503, {"error": "QUEUE_FULL"}, 1)
        async with slots:
            return await app.state.jobs.admit_job(actor, data, app.state.registration, request.state.request_id)

    @app.get("/v1/analyses/{job_id}")
    async def read_job(request: Request, job_id: str):
        return await app.state.jobs.read_job(request.state.actor, identifier(job_id))

    @app.post("/v1/analyses/{job_id}/cancel", status_code=204)
    async def cancel_job(request: Request, job_id: str):
        await app.state.jobs.cancel_job(request.state.actor, identifier(job_id), request.state.request_id)
        return Response(status_code=204)

    class EventStreamResponse(StreamingResponse):
        def __init__(self, body, system_id: str):
            super().__init__(
                body, media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
            self.events = body
            self.system_id = system_id

        async def __call__(self, scope, receive, send):
            try:
                # 전송 중 연결이 끊겨도 반복자를 닫아 이벤트 대기 등록을 해제합니다.
                async with aclosing(self.events):
                    await super().__call__(scope, receive, send)
            finally:
                open_streams[self.system_id] -= 1

    @app.get("/v1/analyses/{job_id}/events")
    async def events(request: Request, job_id: str):
        actor = request.state.actor
        job = identifier(job_id)
        ids = request.headers.getlist("last-event-id")
        cursor = await validate_cursor(app.state.pool, actor, job, ids)
        if clock() >= actor.expires_ns:
            raise ApiProblem(404)
        system_id = actor.system_id
        if open_streams[system_id] >= stream_limit:
            raise ApiProblem(503, {"error": "QUEUE_FULL"}, 1)
        body = stream_events(
            app.state.pool, app.state.notifications, actor, job, cursor, clock=clock, heartbeat=heartbeat
        )
        response = EventStreamResponse(body, system_id)
        open_streams[system_id] += 1
        return response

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
