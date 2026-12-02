"""FastAPI 入口：ZIP 浏览与解压工作台。

全栈应用（React 前端 + 本 API），接口前缀 /api；生产模式托管前端构建产物。
"""
from __future__ import annotations

import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .manager import JobManager, ManagerError
from .samples import build_bad_zip, build_sample_zip, build_target_sample
from .shell_manager import ShellManager
from .volumes import ManifestError, ShellError
from .zipreader import ZipRejectedError

WORKSPACE = Path(os.environ.get("APP_WORKSPACE", "/data/workspace"))
STATIC_DIR = Path(os.environ.get("APP_STATIC_DIR", "/app/frontend_dist"))

# 演示账号（README 中给出）；可由环境变量覆盖
DEMO_USER = os.environ.get("APP_DEMO_USER", "demo")
DEMO_PASSWORD = os.environ.get("APP_DEMO_PASSWORD", "demo1234")
# 进程内会话令牌；进程重开后需要重新登录，作业持久状态不受影响
_TOKENS: dict[str, str] = {}

DEFAULT_LIMITS = {
    "max_entries": 1000,
    "max_bytes_per_item": 16 * 1024 * 1024,
    "max_total_bytes": 64 * 1024 * 1024,
}

manager: JobManager | None = None
shell_manager: ShellManager | None = None


class LoginIn(BaseModel):
    username: str
    password: str


def require_auth(authorization: str | None = Header(default=None)) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "缺少登录令牌")
    token = authorization.removeprefix("Bearer ").strip()
    username = _TOKENS.get(token)
    if username is None:
        raise HTTPException(401, "登录已失效，请重新登录")
    return username


@asynccontextmanager
async def lifespan(app: FastAPI):
    global manager, shell_manager
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    manager = JobManager(WORKSPACE)
    shell_manager = ShellManager(WORKSPACE, manager.db)
    summaries = manager.recover_on_startup()
    if summaries:
        print(f"[startup] 恢复处理: {summaries}")
    shell_summaries = shell_manager.recover_on_startup()
    if shell_summaries:
        print(f"[startup] 分卷外壳恢复处理: {shell_summaries}")
    yield
    manager.db.close()


app = FastAPI(title="ZIP 浏览与解压工作台", version="1.0.0", lifespan=lifespan)

PUBLIC_API_PATHS = {"/api/health", "/api/auth/login", "/docs", "/openapi.json",
                    "/redoc"}


@app.middleware("http")
async def auth_middleware(request, call_next):
    path = request.url.path
    if path.startswith("/api/") and path not in PUBLIC_API_PATHS:
        try:
            require_auth(request.headers.get("authorization"))
        except HTTPException as exc:
            return JSONResponse(status_code=exc.status_code,
                                content={"error": "unauthorized", "detail": exc.detail})
    return await call_next(request)


@app.post("/api/auth/login")
def login(body: LoginIn):
    if body.username != DEMO_USER or body.password != DEMO_PASSWORD:
        raise HTTPException(401, "用户名或密码错误")
    token = secrets.token_urlsafe(32)
    _TOKENS[token] = body.username
    return {"token": token, "username": body.username}


@app.post("/api/auth/logout")
def logout(authorization: str | None = Header(default=None)):
    if authorization and authorization.startswith("Bearer "):
        _TOKENS.pop(authorization.removeprefix("Bearer ").strip(), None)
    return {"ok": True}


# ---------------- 模型 ----------------
class TargetIn(BaseModel):
    target_id: str = Field(min_length=1, max_length=64)


class JobIn(BaseModel):
    archive_id: str
    target_id: str


class PlanIn(BaseModel):
    selected_seqs: list[int]
    decisions: dict[str, dict] = Field(default_factory=dict)
    limits: dict | None = None


class FailInjectIn(BaseModel):
    after: int | None = None
    fail_recovery: bool = False


# ---------------- 错误处理 ----------------
@app.exception_handler(ZipRejectedError)
async def reject_handler(_request, exc: ZipRejectedError):
    return JSONResponse(status_code=422,
                        content={"error": "unsupported_zip", "detail": str(exc)})


@app.exception_handler(ManagerError)
async def manager_handler(_request, exc: ManagerError):
    return JSONResponse(status_code=409,
                        content={"error": "job_conflict", "detail": str(exc)})


@app.exception_handler(ManifestError)
async def manifest_handler(_request, exc: ManifestError):
    return JSONResponse(status_code=422,
                        content={"error": "bad_manifest", "detail": str(exc)})


@app.exception_handler(ShellError)
async def shell_handler(_request, exc: ShellError):
    return JSONResponse(status_code=400,
                        content={"error": "shell_error", "detail": str(exc)})


@app.exception_handler(ValueError)
async def value_handler(_request, exc: ValueError):
    return JSONResponse(status_code=400,
                        content={"error": "bad_request", "detail": str(exc)})


# ---------------- 健康检查 ----------------
@app.get("/api/health")
def health():
    return {"status": "ok", "workspace": str(WORKSPACE)}


# ---------------- 样本 ----------------
@app.post("/api/samples/archive")
def sample_archive(kind: str = "standard"):
    if kind not in ("standard", "collision", "unsafe"):
        raise HTTPException(400, "kind 必须是 standard/collision/unsafe")
    path = WORKSPACE / "samples" / f"sample-{kind}.zip"
    meta = build_sample_zip(path, kind)
    # 直接登记为可用归档（unsafe 会在浏览时被逐条/整体拒绝，按接口实际行为返回）
    return {"path": str(path), "meta": meta}


@app.post("/api/samples/bad-archive")
def sample_bad(kind: str):
    allowed = ("encrypted", "zip64", "bzip2", "multivolume", "crc-tampered")
    if kind not in allowed:
        raise HTTPException(400, f"kind 必须是 {allowed}")
    path = WORKSPACE / "samples" / f"bad-{kind}.zip"
    build_bad_zip(path, kind)
    return {"path": str(path), "kind": kind}


@app.post("/api/samples/target")
def sample_target(body: TargetIn):
    root = WORKSPACE / "targets" / body.target_id
    if root.exists():
        raise HTTPException(409, f"目标 {body.target_id} 已存在")
    info = build_target_sample(root)
    return {"target_id": body.target_id,
            "tree": manager.target_tree(body.target_id), **info}


# ---------------- 归档 ----------------
@app.post("/api/archives/upload")
async def upload_archive(file: UploadFile):
    content = await file.read()
    if not content:
        raise HTTPException(400, "上传文件为空")
    view = manager.save_archive(file.filename or "uploaded.zip", content)
    return view


@app.post("/api/archives/register-sample")
def register_sample(kind: str = "standard"):
    """把样本 ZIP 登记进归档库，触发严格解析（unsafe/bad 会在这里被拒绝）。"""
    path = WORKSPACE / "samples" / f"sample-{kind}.zip"
    if not path.exists():
        build_sample_zip(path, kind)
    return manager.save_archive(path.name, path.read_bytes())


@app.post("/api/archives/register-bad")
def register_bad(kind: str):
    path = WORKSPACE / "samples" / f"bad-{kind}.zip"
    if not path.exists():
        build_bad_zip(path, kind)
    try:
        return manager.save_archive(path.name, path.read_bytes())
    except ZipRejectedError as exc:
        return JSONResponse(status_code=422,
                            content={"error": "unsupported_zip", "detail": str(exc),
                                     "rejected": True})


@app.get("/api/archives")
def list_archives():
    return manager.list_archives()


@app.get("/api/archives/{archive_id}")
def get_archive(archive_id: str):
    try:
        arc = manager.get_archive_model(archive_id)
    except ZipRejectedError:
        raise
    return manager._archive_view(  # noqa: SLF001
        archive_id, f"{archive_id}.zip", arc
    )


# ---------------- 目标 ----------------
@app.get("/api/targets")
def list_targets():
    return manager.list_targets()


@app.post("/api/targets")
def create_target(body: TargetIn):
    try:
        return manager.create_target(body.target_id)
    except FileExistsError:
        raise HTTPException(409, f"目标 {body.target_id} 已存在")


@app.get("/api/targets/{target_id}/tree")
def target_tree(target_id: str):
    return {"target_id": target_id, "tree": manager.target_tree(target_id)}


# ---------------- 作业 ----------------
@app.post("/api/jobs")
def create_job(body: JobIn):
    return manager.create_job(body.archive_id, body.target_id)


@app.get("/api/jobs")
def list_jobs():
    return manager.list_jobs()


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    return manager.get_job(job_id)


@app.post("/api/jobs/{job_id}/plan")
def plan_job(job_id: str, body: PlanIn):
    limits = body.limits or DEFAULT_LIMITS
    for key in ("max_entries", "max_bytes_per_item", "max_total_bytes"):
        if key not in limits or int(limits[key]) <= 0:
            raise HTTPException(400, f"限额 {key} 缺失或非正数")
    return manager.plan_job(job_id, body.selected_seqs, body.decisions, limits)


@app.post("/api/jobs/{job_id}/stage")
def stage_job(job_id: str):
    return manager.start_staging(job_id)


@app.post("/api/jobs/{job_id}/commit")
def commit_job(job_id: str):
    return manager.commit(job_id)


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str):
    return manager.request_cancel(job_id)


@app.post("/api/jobs/{job_id}/fail-inject")
def fail_inject(job_id: str, body: FailInjectIn):
    return manager.arm_failure(job_id, body.after, body.fail_recovery)


@app.post("/api/jobs/{job_id}/recover")
def recover_job(job_id: str):
    return manager.retry_recovery(job_id)


@app.get("/api/jobs/{job_id}/verify")
def verify_job(job_id: str):
    return manager.verify_job(job_id)


# ---------------- 分卷外壳（应用级，非标准多卷 ZIP） ----------------
class ShellGroupIn(BaseModel):
    archive_id: str
    block_size: int = 65536


class ShellRecoveryIn(BaseModel):
    strategy: str = "whole"          # whole=整卷载入 / stripe=逐条带
    source: str = "original"         # original=原始卷 / drill=演练接收区
    masks: list[dict] = Field(default_factory=list)
    step_delay_ms: int = 0           # 演练用：放慢每条带，便于观察取消/重启


class ShellCompareIn(BaseModel):
    source: str = "original"
    rounds: int = 10


class ShellAnomalyIn(BaseModel):
    spec: dict


@app.post("/api/shells")
def shell_create(body: ShellGroupIn):
    archive_path = manager._archive_path(body.archive_id)  # noqa: SLF001
    names = {a["archive_id"]: a["filename"] for a in manager.list_archives()}
    return shell_manager.create_group(
        archive_path, names.get(body.archive_id, f"{body.archive_id}.zip"),
        body.block_size)


@app.get("/api/shells")
def shell_list():
    return shell_manager.list_groups()


@app.get("/api/shells/{group_id}")
def shell_detail(group_id: str):
    return shell_manager.get_group(group_id)


@app.post("/api/shells/{group_id}/recoveries")
def shell_start_recovery(group_id: str, body: ShellRecoveryIn):
    return shell_manager.start_recovery(
        group_id, body.strategy, body.source, body.masks, body.step_delay_ms)


@app.get("/api/shells/{group_id}/recoveries")
def shell_list_recoveries(group_id: str):
    return shell_manager.list_recoveries(group_id)


@app.get("/api/shells/{group_id}/recoveries/{recovery_id}")
def shell_get_recovery(group_id: str, recovery_id: str):
    rec = shell_manager.get_recovery(recovery_id)
    if rec["group_id"] != group_id:
        raise HTTPException(404, "恢复作业不属于该组")
    return rec


@app.post("/api/shells/{group_id}/recoveries/{recovery_id}/cancel")
def shell_cancel_recovery(group_id: str, recovery_id: str):
    rec = shell_manager.get_recovery(recovery_id)
    if rec["group_id"] != group_id:
        raise HTTPException(404, "恢复作业不属于该组")
    return shell_manager.cancel_recovery(recovery_id)


@app.post("/api/shells/{group_id}/recoveries/{recovery_id}/register")
def shell_register_candidate(group_id: str, recovery_id: str):
    rec = shell_manager.get_recovery(recovery_id)
    if rec["group_id"] != group_id:
        raise HTTPException(404, "恢复作业不属于该组")
    return shell_manager.register_candidate(recovery_id, manager.save_archive)


@app.post("/api/shells/{group_id}/compare")
def shell_compare(group_id: str, body: ShellCompareIn):
    return shell_manager.compare(group_id, body.source, body.rounds)


@app.post("/api/shells/{group_id}/drill/reset")
def shell_drill_reset(group_id: str):
    return shell_manager.drill_reset(group_id)


@app.get("/api/shells/{group_id}/drill")
def shell_drill_status(group_id: str):
    return shell_manager.drill_status(group_id)


@app.post("/api/shells/{group_id}/drill/anomaly")
def shell_drill_anomaly(group_id: str, body: ShellAnomalyIn):
    return shell_manager.drill_anomaly(group_id, body.spec)


# ---------------- 前端静态资源（生产模式） ----------------
if STATIC_DIR.exists():
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="frontend")
