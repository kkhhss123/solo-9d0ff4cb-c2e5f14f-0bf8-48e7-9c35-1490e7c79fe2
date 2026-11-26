"""FastAPI 入口：提交构建、查询状态、下载产物、观察缓存。"""

from __future__ import annotations

import os
import re

from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse

from .builder import (
    BUILD_TYPE_STATIC_LIBRARY,
    BuildRequestSpec,
    IncrementalBuilder,
    SourceFile,
)
from .models import BuildRecord, BuildRequest, CacheEntry
from .sample import app_sample_request, library_sample_request, sample_request
from .storage import LIBDEPS_PREFIX, KeyedLocks, Store, safe_rel_path

DATA_DIR = os.environ.get("DATA_DIR", "./data")
MAX_WORKERS = int(os.environ.get("BUILD_WORKERS", "4"))
CC = os.environ.get("CC", "gcc")
AR = os.environ.get("AR", "ar")

# 库/程序名用于拼出 lib<name>.a，仅允许文件系统安全的字符。
_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

store = Store(DATA_DIR)
keyed_locks = KeyedLocks()
builder = IncrementalBuilder(
    store,
    keyed_locks,
    compiler=CC,
    archiver=AR,
    max_workers=MAX_WORKERS,
)

app = FastAPI(
    title="CI 增量编译 API",
    description=(
        "接收小型 C 工程的整份源码，按 GCC -I 目录顺序解析 include，"
        "以内容哈希做对象级增量编译。支持把公共组件单独构建为静态库 "
        "lib<name>.a（可声明公开头目录），应用构建按构建号引用指定版本的库；"
        "并发构建各自使用提交时的源码快照，构建失败不会破坏已有缓存。"
    ),
    version="2.0.0",
)


def _to_spec(req: BuildRequest) -> BuildRequestSpec:
    # 在请求阶段就拒绝非法路径/参数，以 422 返回而不是留下一条 failed 构建。
    seen: set[str] = set()
    for f in req.files:
        rel = safe_rel_path(f.path)
        if rel in seen:
            raise HTTPException(status_code=422, detail=f"duplicate file: {rel}")
        if rel == LIBDEPS_PREFIX or rel.startswith(LIBDEPS_PREFIX + "/"):
            raise HTTPException(
                status_code=422,
                detail=f"reserved path prefix {LIBDEPS_PREFIX}/ is not allowed: {rel}",
            )
        seen.add(rel)
    for inc in req.include_dirs:
        safe_rel_path(inc)
    for inc in req.public_include_dirs:
        safe_rel_path(inc)

    if not _NAME_RE.match(req.program_name):
        raise HTTPException(
            status_code=422,
            detail=(
                "program_name may only contain letters, digits, '.', '_' and '-': "
                f"{req.program_name!r}"
            ),
        )

    if req.build_type == BUILD_TYPE_STATIC_LIBRARY:
        if req.libraries:
            raise HTTPException(
                status_code=422,
                detail="static_library builds cannot reference other libraries",
            )
        lib_build_ids: list[str] = []
        public_dirs = list(req.public_include_dirs)
    else:
        if req.public_include_dirs:
            raise HTTPException(
                status_code=422,
                detail="public_include_dirs is only valid for static_library builds",
            )
        public_dirs = []
        lib_build_ids = []
        seen_libs: set[str] = set()
        for ref in req.libraries:
            lib_id = ref.build_id.strip()
            if not lib_id:
                raise HTTPException(
                    status_code=422, detail="library build_id must not be empty"
                )
            if lib_id in seen_libs:
                raise HTTPException(
                    status_code=422, detail=f"duplicate library reference: {lib_id}"
                )
            seen_libs.add(lib_id)
            lib_build_ids.append(lib_id)

    return BuildRequestSpec(
        files=[SourceFile(path=f.path, content=f.content) for f in req.files],
        include_dirs=list(req.include_dirs),
        cflags=list(req.cflags),
        program_name=req.program_name,
        build_type=req.build_type,
        public_include_dirs=public_dirs,
        libraries=lib_build_ids,
    )


def _load_record(build_id: str) -> dict:
    record_path = store.build_record_path(build_id)
    if not record_path.is_file():
        raise HTTPException(status_code=404, detail=f"unknown build: {build_id}")
    return store.read_json(record_path)


@app.get("/", tags=["meta"])
def root() -> dict:
    return {
        "service": "ci-incremental-build-api",
        "docs": "/docs",
        "samples": [
            "GET /api/sample",
            "GET /api/samples/library",
            "GET /api/samples/app",
        ],
        "endpoints": [
            "POST /api/builds",
            "GET  /api/builds/{build_id}",
            "GET  /api/builds/{build_id}/download",
            "GET  /api/builds",
            "GET  /api/cache",
        ],
    }


@app.get("/health", tags=["meta"])
def health() -> dict:
    return {"status": "ok", "compiler": builder._compiler_signature}


@app.get("/api/sample", tags=["sample"], response_model=BuildRequest)
def get_sample() -> BuildRequest:
    """返回可直接 POST 到 /api/builds 的样例工程（不依赖外部库的可执行程序）。"""
    return sample_request()


@app.get("/api/samples/library", tags=["sample"], response_model=BuildRequest)
def get_library_sample() -> BuildRequest:
    """返回可直接 POST 的静态库样例（公共 C 组件 mathkit，build_type=static_library）。"""
    return library_sample_request()


@app.get("/api/samples/app", tags=["sample"])
def get_app_sample() -> dict:
    """返回引用静态库的应用样例模板；libraries[].build_id 需替换为实际库构建号。"""
    return app_sample_request()


@app.post("/api/builds", response_model=BuildRecord, status_code=202, tags=["builds"])
async def submit_build(req: BuildRequest, background: BackgroundTasks) -> dict:
    """提交一次构建：立即返回 build_id，编译在线程池中异步进行。

    - build_type=static_library：把组件归档为 lib<program_name>.a，并按
      public_include_dirs 暴露公开头目录；
    - build_type=program（默认）：可通过 libraries 按构建号引用静态库，
      库公开头目录追加在应用 include_dirs 之后，链接使用对应版本的 .a。
    """
    spec = _to_spec(req)
    build_id = builder.prepare_build(spec)
    record = store.read_json(store.build_record_path(build_id))
    background.add_task(run_in_threadpool, _run_build, build_id, spec)
    return record


def _run_build(build_id: str, spec: BuildRequestSpec) -> None:
    """在线程池中执行构建，并把结果写回预先创建的构建目录。"""
    builder.build_in(build_id, spec)


@app.get("/api/builds", response_model=list[BuildRecord], tags=["builds"])
def list_builds() -> list[dict]:
    records = []
    for child in sorted(store.builds_dir.iterdir(), reverse=True):
        record_path = child / "record.json"
        if record_path.is_file():
            records.append(store.read_json(record_path))
    return records


@app.get("/api/builds/{build_id}", response_model=BuildRecord, tags=["builds"])
def get_build(build_id: str) -> dict:
    return _load_record(build_id)


@app.get("/api/builds/{build_id}/download", tags=["builds"])
def download_build(build_id: str) -> FileResponse:
    record = _load_record(build_id)
    if record["status"] != "succeeded":
        raise HTTPException(
            status_code=409,
            detail=f"build {build_id} is {record['status']}, no artifact available",
        )
    if record.get("build_type") == BUILD_TYPE_STATIC_LIBRARY:
        artifact = store.build_archive_path(
            build_id, record.get("library_name") or record["program_name"]
        )
        filename = f"lib{record.get('library_name') or record['program_name']}.a"
    else:
        artifact = store.build_program_path(build_id)
        filename = record.get("program_name") or "program"
    if not artifact.is_file():
        raise HTTPException(status_code=410, detail="artifact missing on disk")
    return FileResponse(
        artifact,
        filename=filename,
        media_type="application/octet-stream",
    )


@app.get("/api/cache", response_model=list[CacheEntry], tags=["cache"])
def list_cache() -> list[dict]:
    entries = []
    for slot in sorted(store.objects_dir.iterdir()):
        meta_path = slot / "meta.json"
        if not meta_path.is_file():
            continue
        meta = store.read_json(meta_path)
        entries.append(
            {
                "cache_key": slot.name,
                "source": meta.get("source"),
                "source_sha256": meta.get("source_sha256"),
                "headers": meta.get("headers", []),
                "compiler": meta.get("compiler"),
                "cflags": meta.get("cflags", []),
            }
        )
    return entries
