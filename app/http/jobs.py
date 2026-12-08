"""Asynchronous jobs and authenticated HTTP worker coordination."""

import json
import math
import time
from importlib.metadata import version
from typing import Annotated, Literal

from fastapi import APIRouter, Header, HTTPException, Path, Query, Request
from mineru.filetypes import mime_type_for_extension
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

from app.models import STAGES, WORKER_PROTOCOL_VERSION, LeaseLost, ParseOptions
from app.queue.metrics import read_observability, render_metrics

router = APIRouter()
JobID = Annotated[str, Path(pattern=r"^[a-f0-9]{32}$")]
Lease = Annotated[str, Header(alias="X-Task-Lease", pattern=r"^[a-f0-9]{32}$")]


def coordinator(request):
    return request.app.state.service


def public_job(job):
    return (
        {
            key: job[key]
            for key in (
                "id",
                "state",
                "tier",
                "priority",
                "encode_img",
                "pages",
                "extension",
                "attempts",
                "created",
                "finished",
                "error",
            )
        }
        | {"parse_options": ParseOptions.from_json(job["parse_options"]).to_dict()}
        | {"status_url": f"/jobs/{job['id']}", "result_url": f"/jobs/{job['id']}/result"}
    )


@router.get("/jobs/{job_id}")
async def job_status(job_id: JobID, request: Request):
    service = coordinator(request)
    job = await run_in_threadpool(service.store.get, job_id)
    if not job:
        raise HTTPException(404, "Task not found")
    return public_job(job)


@router.get("/jobs/{job_id}/result")
async def job_result(job_id: JobID, request: Request):
    service = coordinator(request)
    job = await run_in_threadpool(service.store.get, job_id)
    if not job:
        raise HTTPException(404, "Task not found")
    if job["state"] == "failed":
        raise HTTPException(409, "Task failed")
    if job["state"] != "succeeded":
        return JSONResponse(public_job(job), 202, headers={"Retry-After": "1"})
    result = await service.result(job)
    return {
        "success": True,
        "message": "",
        "markdown": result.markdown,
        "pages": result.pages,
        "duration": job["finished"] - job["created"],
    }


@router.get("/metrics")
async def metrics(request: Request):
    service = coordinator(request)
    content = await run_in_threadpool(render_metrics, service.store)
    return Response(content, media_type="text/plain; version=0.0.4")


class Claim(BaseModel):
    worker_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    pool_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    model_revision: str = Field(max_length=200)
    mineru_version: str = Field(max_length=30)
    protocol_version: int = 1
    min_priority: Literal[0, 1] = 0


@router.post("/internal/worker/claim")
async def claim(body: Claim, request: Request):
    service = coordinator(request)
    if body.model_revision != service.config.model_revision or body.mineru_version != version(
        "mineru"
    ):
        raise HTTPException(409, "Worker model or parser version does not match coordinator")
    if body.protocol_version != WORKER_PROTOCOL_VERSION:
        raise HTTPException(409, "Worker protocol does not match; upgrade API and worker together")
    job = await run_in_threadpool(
        service.store.claim, body.worker_id, body.min_priority, pool_id=body.pool_id
    )
    if job is None:
        return Response(status_code=204)
    return {
        key: job[key]
        for key in ("id", "lease_token", "tier", "encode_img", "pages", "attempts", "extension")
    } | {
        "encode_img": bool(job["encode_img"]),
        "parse_options": ParseOptions.from_json(job["parse_options"]).to_dict(),
        "protocol_version": WORKER_PROTOCOL_VERSION,
        "lease_seconds": service.config.lease_seconds,
        "max_result_bytes": service.config.max_result_bytes,
    }


async def leased_job(request, job_id, token):
    service = coordinator(request)
    try:
        job = await run_in_threadpool(service.store.check_lease, job_id, token)
    except LeaseLost as exc:
        raise HTTPException(409, "Task lease is no longer valid") from exc
    return service, job


@router.post("/internal/jobs/{job_id}/heartbeat")
async def heartbeat(job_id: JobID, request: Request, token: Lease):
    service = coordinator(request)
    try:
        await run_in_threadpool(service.store.heartbeat, job_id, token)
    except LeaseLost as exc:
        raise HTTPException(409, "Task lease is no longer valid") from exc
    return {"lease_seconds": service.config.lease_seconds}


@router.get("/internal/jobs/{job_id}/input")
async def job_input(job_id: JobID, request: Request, token: Lease):
    service, job = await leased_job(request, job_id, token)
    if job["state"] != "running":
        raise HTTPException(409, "Task is already complete")
    content = await run_in_threadpool(service.storage.get, job["input_key"])
    return Response(content, media_type=mime_type_for_extension(job["extension"]))


@router.post("/internal/jobs/{job_id}/complete")
async def complete(
    job_id: JobID, request: Request, token: Lease, pages: Annotated[int, Query(ge=0)]
):
    service, job = await leased_job(request, job_id, token)
    if job["state"] == "succeeded":
        return {"accepted": True}
    try:
        header = request.headers.get("X-Parse-Timings", "{}")
        if len(header) > 8192:
            raise ValueError
        timings = json.loads(header)
        if not isinstance(timings, dict) or len(timings) > len(STAGES):
            raise ValueError
        if any(
            stage not in STAGES
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
            for stage, value in timings.items()
        ):
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, "Invalid stage measurements") from exc
    content = bytearray()
    async for chunk in request.stream():
        content.extend(chunk)
        if len(content) > service.config.max_result_bytes:
            raise HTTPException(413, "Result exceeds size limit")
    try:
        # A valid document may have no visible text after explicitly requested
        # filtering (for example, an appendix-only PDF with keep_appendix=false).
        content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(400, "Result must contain UTF-8 Markdown") from exc
    key = f"results/{token}.md"
    stored_at = time.perf_counter()
    await run_in_threadpool(service.storage.put, key, bytes(content))
    timings["storage.result"] = time.perf_counter() - stored_at
    accepted = await run_in_threadpool(service.store.complete, job_id, token, pages, timings)
    if not accepted:
        raise HTTPException(409, "Task lease or page count is no longer valid")
    return {"accepted": True}


@router.post("/internal/jobs/{job_id}/fail")
async def fail(job_id: JobID, request: Request, token: Lease):
    service = coordinator(request)
    try:
        await run_in_threadpool(service.store.fail, job_id, token)
    except LeaseLost as exc:
        raise HTTPException(409, "Task lease is no longer valid") from exc
    return {"accepted": True}


@router.get("/stats")
async def stats(request: Request):
    return await run_in_threadpool(read_observability, coordinator(request).store)


@router.get("/health")
async def health(request: Request):
    service = coordinator(request)
    snapshot = await run_in_threadpool(service.store.stats)
    return {
        "status": "ok",
        "mode": "queue",
        "service_version": version("mineru-pdf-service"),
        "mineru_version": version("mineru"),
        "tier": service.settings.tier,
        "model_ready": snapshot["workers"] > 0,
        "last_error": service.last_error,
        "pending": snapshot["queued"] + snapshot["running"],
        "completed": snapshot["succeeded"],
        **snapshot,
    }
