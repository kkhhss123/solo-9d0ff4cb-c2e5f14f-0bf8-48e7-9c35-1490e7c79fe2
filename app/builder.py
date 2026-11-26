"""增量构建核心：快照、缓存键、对象复用、GCC 调用、静态库归档与链接。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from .scanner import IncludeResolver, IncludedFile, sha256_file
from .storage import LIBDEPS_PREFIX, KeyedLocks, Store, safe_rel_path

# 记录结构版本；meta/缓存键算法变化时抬升，避免读到不兼容的旧缓存。
CACHE_FORMAT_VERSION = 1

BUILD_TYPE_PROGRAM = "program"
BUILD_TYPE_STATIC_LIBRARY = "static_library"


@dataclass
class SourceFile:
    path: str
    content: str  # 文本源码；小型 C 工程，API 以 UTF-8 字符串接收


@dataclass
class BuildRequestSpec:
    files: list[SourceFile]
    include_dirs: list[str] = field(default_factory=list)
    cflags: list[str] = field(default_factory=list)
    program_name: str = "program"
    build_type: str = BUILD_TYPE_PROGRAM
    public_include_dirs: list[str] = field(default_factory=list)
    # program 引用的静态库构建号，顺序即头目录追加顺序与链接顺序。
    libraries: list[str] = field(default_factory=list)


@dataclass
class UnitResult:
    source: str
    status: str  # "compiled" | "reused" | "failed"
    cache_key: str
    object_path: str | None = None
    included_headers: list[str] = field(default_factory=list)
    error: str | None = None


class BuildError(Exception):
    """构建失败（校验、编译、归档或链接错误）。"""


class IncrementalBuilder:
    def __init__(
        self,
        store: Store,
        keyed_locks: KeyedLocks,
        compiler: str = "gcc",
        archiver: str = "ar",
        max_workers: int = 4,
    ) -> None:
        self.store = store
        self.locks = keyed_locks
        self.compiler = compiler
        self.archiver = archiver
        self.max_workers = max_workers
        self._compiler_signature = self._probe_compiler()

    # ------------------------------------------------------------------ #
    # 编译器探测
    # ------------------------------------------------------------------ #
    def _probe_compiler(self) -> str:
        try:
            out = subprocess.run(
                [self.compiler, "--version"],
                check=True,
                capture_output=True,
                text=True,
                timeout=15,
            )
            return out.stdout.splitlines()[0].strip()
        except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
            return f"unknown-compiler ({exc})"

    # ------------------------------------------------------------------ #
    # 入口
    # ------------------------------------------------------------------ #
    def prepare_build(self, spec: BuildRequestSpec) -> str:
        """预占构建目录并写入 running 占位记录，返回 build_id。"""
        build_id = uuid.uuid4().hex
        self.store.build_src_dir(build_id).mkdir(parents=True, exist_ok=True)
        self.store.build_work_dir(build_id).mkdir(parents=True, exist_ok=True)
        record = self._placeholder(build_id, spec)
        self._persist(record)
        return build_id

    def build(self, spec: BuildRequestSpec) -> dict:
        """一次性构建（内部自行分配 build_id）。"""
        build_id = self.prepare_build(spec)
        return self.build_in(build_id, spec)

    def _placeholder(self, build_id: str, spec: BuildRequestSpec) -> dict:
        return {
            "build_id": build_id,
            "status": "running",
            "build_type": spec.build_type,
            "compiler": self._compiler_signature,
            "include_dirs": list(spec.include_dirs),
            "public_include_dirs": list(spec.public_include_dirs),
            "cflags": list(spec.cflags),
            "program_name": spec.program_name,
            "library_name": (
                spec.program_name
                if spec.build_type == BUILD_TYPE_STATIC_LIBRARY
                else None
            ),
            "libraries": [],
            "files": [],
            "units": [],
            "error": None,
            "download_path": None,
        }

    def build_in(self, build_id: str, spec: BuildRequestSpec) -> dict:
        """在指定构建目录中执行构建，全程使用该目录内的源码快照。"""
        record = self._placeholder(build_id, spec)
        self._persist(record)

        try:
            sources = self._stage_sources(build_id, spec)
            src_dir = self.store.build_src_dir(build_id)

            # 生效的 -I 顺序：应用自身 include_dirs 在前，引用库公开头目录按引用
            # 顺序追加在后（应用同名头始终抢先）。
            effective_include_dirs = list(spec.include_dirs)
            linked_libs: list[dict] = []
            archives: list[Path] = []

            if spec.build_type == BUILD_TYPE_STATIC_LIBRARY:
                self._validate_public_dirs(src_dir, spec.public_include_dirs)
            elif spec.libraries:
                linked_libs = self._resolve_and_stage_libraries(build_id, spec.libraries)
                for lib in linked_libs:
                    effective_include_dirs.extend(lib["resolved_include_dirs"])
                    archives.append(Path(lib["archive_abs"]))
                record["libraries"] = [
                    {k: v for k, v in lib.items() if k != "archive_abs"}
                    for lib in linked_libs
                ]

            resolver = IncludeResolver(src_dir, effective_include_dirs)

            # 每个编译单元独立计算缓存键并尝试复用；线程池提供构建间并发。
            with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                unit_futures = {
                    pool.submit(
                        self._process_unit,
                        build_id,
                        src_rel,
                        resolver,
                        spec,
                        effective_include_dirs,
                    ): src_rel
                    for src_rel in sources
                }
                units: list[UnitResult] = []
                for future in unit_futures:
                    units.append(future.result())

            # 稳定顺序，便于阅读与测试。
            order = {s: i for i, s in enumerate(sources)}
            units.sort(key=lambda u: order[u.source])
            record["units"] = [self._unit_to_dict(u) for u in units]
            record["files"] = self._file_statuses(src_dir, sources, units)

            failed = next((u for u in units if u.status == "failed"), None)
            if failed is not None:
                raise BuildError(
                    f"compilation failed for {failed.source}: {failed.error}"
                )

            if spec.build_type == BUILD_TYPE_STATIC_LIBRARY:
                self._archive(build_id, units, spec)
            else:
                self._link(build_id, units, spec, archives)
            record["status"] = "succeeded"
            record["download_path"] = f"/api/builds/{build_id}/download"
        except BuildError as exc:
            record["status"] = "failed"
            record["error"] = str(exc)
        except Exception as exc:  # 防御：任何意外都落盘为失败，不留 running
            record["status"] = "failed"
            record["error"] = f"internal error: {exc!r}"
        finally:
            self._persist(record)
        return record

    # ------------------------------------------------------------------ #
    # 快照
    # ------------------------------------------------------------------ #
    def _stage_sources(self, build_id: str, spec: BuildRequestSpec) -> list[str]:
        src_dir = self.store.build_src_dir(build_id)
        staged: dict[str, str] = {}
        for sf in spec.files:
            rel = safe_rel_path(sf.path)
            if rel in staged:
                raise BuildError(f"duplicate file in submission: {rel}")
            if rel == LIBDEPS_PREFIX or rel.startswith(LIBDEPS_PREFIX + "/"):
                raise BuildError(
                    f"reserved path prefix {LIBDEPS_PREFIX}/ is not allowed: {rel}"
                )
            staged[rel] = sf.content

        sources: list[str] = []
        for rel, content in staged.items():
            dst = src_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(content, encoding="utf-8")
            if self._is_compilable(rel):
                sources.append(rel)
        if not sources:
            raise BuildError("no compilable source files (.c/.cc/.cpp/.cxx) submitted")
        return sorted(sources)

    @staticmethod
    def _is_compilable(rel: str) -> bool:
        return rel.endswith((".c", ".cc", ".cpp", ".cxx"))

    @staticmethod
    def _validate_public_dirs(src_dir: Path, public_dirs: list[str]) -> None:
        for pub in public_dirs:
            if not (src_dir / pub).is_dir():
                raise BuildError(
                    f"public_include_dirs entry not found in snapshot: {pub}"
                )

    # ------------------------------------------------------------------ #
    # 库引用解析：校验构建号 -> 物化 .a 与公开头 -> 追加 -I 目录
    # ------------------------------------------------------------------ #
    def _resolve_and_stage_libraries(
        self, build_id: str, lib_build_ids: list[str]
    ) -> list[dict]:
        src_dir = self.store.build_src_dir(build_id)
        work_libs = self.store.build_libs_work_dir(build_id)
        work_libs.mkdir(parents=True, exist_ok=True)

        linked: list[dict] = []
        for index, lib_id in enumerate(lib_build_ids):
            record_path = self.store.build_record_path(lib_id)
            if not record_path.is_file():
                raise BuildError(
                    f"referenced library build {lib_id} does not exist"
                )
            lib_rec = self.store.read_json(record_path)

            if lib_rec.get("build_type") != BUILD_TYPE_STATIC_LIBRARY:
                raise BuildError(
                    f"referenced build {lib_id} is not a static_library "
                    f"(build_type={lib_rec.get('build_type')!r})"
                )
            status = lib_rec.get("status")
            if status != "succeeded":
                reason = lib_rec.get("error")
                suffix = f": {reason}" if reason else ""
                raise BuildError(
                    f"library {lib_id} has not been built successfully "
                    f"(status={status}){suffix}"
                )

            lib_name = lib_rec.get("library_name") or lib_rec["program_name"]
            src_archive = self.store.build_archive_path(lib_id, lib_name)
            if not src_archive.is_file():
                raise BuildError(
                    f"library {lib_id} archive missing on disk: {src_archive.name}"
                )

            # 私有物化 .a：各构建只链接自己 work 目录里的副本，互不写对方目录。
            archive_rel = f"work/libs/lib{index}_{lib_id[:8]}.a"
            dst_archive = work_libs / f"lib{index}_{lib_id[:8]}.a"
            self._materialize(src_archive, dst_archive)

            # 公开头物化到应用快照。目标路径只含引用序号（不含库构建号）：
            # 换库版本时若头未变，缓存键保持不变、应用对象得以复用。
            public_dirs = list(lib_rec.get("public_include_dirs", []))
            lib_src_root = self.store.build_src_dir(lib_id)
            resolved_dirs: list[str] = []
            dest_prefix = f"{LIBDEPS_PREFIX}/lib{index}"
            for pub in public_dirs:
                src_pub = lib_src_root / pub
                if not src_pub.is_dir():
                    raise BuildError(
                        f"library {lib_id} public include dir missing: {pub}"
                    )
                dest_rel = (
                    dest_prefix if pub in ("", ".") else f"{dest_prefix}/{pub}"
                )
                self._copy_tree(src_pub, src_dir / dest_rel)
                resolved_dirs.append(dest_rel)

            linked.append(
                {
                    "build_id": lib_id,
                    "library_name": lib_name,
                    "archive": archive_rel,
                    "archive_abs": str(dst_archive),
                    "public_include_dirs": public_dirs,
                    "resolved_include_dirs": resolved_dirs,
                }
            )
        return linked

    @staticmethod
    def _copy_tree(src_dir: Path, dst_dir: Path) -> None:
        """把 src_dir 下的普通文件递归复制到 dst_dir（同名同内容覆盖即可）。"""
        dst_dir.mkdir(parents=True, exist_ok=True)
        for item in src_dir.rglob("*"):
            if not item.is_file():
                continue
            rel = item.relative_to(src_dir)
            target = dst_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)

    # ------------------------------------------------------------------ #
    # 单编译单元：缓存键 + 互斥编译/复用
    # ------------------------------------------------------------------ #
    def _process_unit(
        self,
        build_id: str,
        src_rel: str,
        resolver: IncludeResolver,
        spec: BuildRequestSpec,
        effective_include_dirs: list[str],
    ) -> UnitResult:
        src_dir = self.store.build_src_dir(build_id)
        src_abs = src_dir / src_rel
        headers = resolver.closure(src_rel)
        source_hash = sha256_file(src_abs)
        cache_key = self._cache_key(
            src_rel, source_hash, headers, spec, effective_include_dirs
        )

        work_obj = self.store.build_work_dir(build_id) / (src_rel + ".o")
        work_obj.parent.mkdir(parents=True, exist_ok=True)

        # 同一缓存键全局串行：并发构建里只有第一个真正调用 GCC。
        lock = self.locks.get(cache_key)
        with lock:
            slot = self.store.object_slot(cache_key)
            cached_obj = slot / "object.o"
            if cached_obj.is_file():
                self._materialize(cached_obj, work_obj)
                return UnitResult(
                    source=src_rel,
                    status="reused",
                    cache_key=cache_key,
                    object_path=str(work_obj),
                    included_headers=[h.rel_path for h in headers],
                )

            cmd = self._compile_command(
                src_abs, work_obj, src_dir, spec, effective_include_dirs
            )
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode != 0:
                # 失败绝不写缓存槽：其他构建与后续重试仍可使用旧缓存。
                return UnitResult(
                    source=src_rel,
                    status="failed",
                    cache_key=cache_key,
                    error=(proc.stderr or proc.stdout or "gcc failed").strip(),
                    included_headers=[h.rel_path for h in headers],
                )

            meta = {
                "cache_format_version": CACHE_FORMAT_VERSION,
                "source": src_rel,
                "source_sha256": source_hash,
                "compiler": self._compiler_signature,
                "include_dirs": list(effective_include_dirs),
                "cflags": list(spec.cflags),
                "headers": [
                    {"path": h.rel_path, "sha256": h.sha256} for h in headers
                ],
                "command": cmd,
            }
            self._publish_object(slot, work_obj, meta)
            return UnitResult(
                source=src_rel,
                status="compiled",
                cache_key=cache_key,
                object_path=str(work_obj),
                included_headers=[h.rel_path for h in headers],
            )

    def _cache_key(
        self,
        src_rel: str,
        source_hash: str,
        headers: list[IncludedFile],
        spec: BuildRequestSpec,
        effective_include_dirs: list[str],
    ) -> str:
        payload = {
            "v": CACHE_FORMAT_VERSION,
            "compiler": self._compiler_signature,
            "source_path": src_rel,
            "source_sha256": source_hash,
            # 头文件按“解析后的工程路径 + 内容哈希”入键：
            # include 目录顺序变化、同名头抢先命中都会改变该列表。
            # 库头目录以 _libdeps/lib<序号> 物化（不含库构建号），因此只换库
            # 实现时该列表与目录顺序均不变，应用对象直接复用。
            "include_dirs": list(effective_include_dirs),
            "cflags": list(spec.cflags),
            "headers": [[h.rel_path, h.sha256] for h in headers],
        }
        blob = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha256(blob).hexdigest()

    def _compile_command(
        self,
        src_abs: Path,
        out_obj: Path,
        src_dir: Path,
        spec: BuildRequestSpec,
        effective_include_dirs: list[str],
    ) -> list[str]:
        cmd = [self.compiler, "-c", str(src_abs), "-o", str(out_obj)]
        for inc in effective_include_dirs:
            cmd += ["-I", str(src_dir / inc)]
        cmd += list(spec.cflags)
        return cmd

    # ------------------------------------------------------------------ #
    # 缓存发布/取用（原子替换，失败不触碰旧槽）
    # ------------------------------------------------------------------ #
    def _publish_object(
        self, slot: Path, work_obj: Path, meta: dict
    ) -> None:
        slot.mkdir(parents=True, exist_ok=True)
        tmp_obj = slot / "object.o.tmp"
        shutil.copy2(work_obj, tmp_obj)
        os.replace(tmp_obj, slot / "object.o")
        self.store.write_json_atomic(slot / "meta.json", meta)

    @staticmethod
    def _materialize(cached_obj: Path, work_obj: Path) -> None:
        work_obj.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(cached_obj, work_obj)  # 硬链接，零拷贝
        except OSError:
            shutil.copy2(cached_obj, work_obj)

    # ------------------------------------------------------------------ #
    # 静态库归档
    # ------------------------------------------------------------------ #
    def _archive(
        self, build_id: str, units: list[UnitResult], spec: BuildRequestSpec
    ) -> None:
        archive = self.store.build_archive_path(build_id, spec.program_name)
        objects = [u.object_path for u in units]
        cmd = [self.archiver, "rcs", str(archive), *objects]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise BuildError(
                f"archive failed: {(proc.stderr or proc.stdout).strip()}"
            )

    # ------------------------------------------------------------------ #
    # 链接：对象在前，引用库 .a 按引用顺序在后
    # ------------------------------------------------------------------ #
    def _link(
        self,
        build_id: str,
        units: list[UnitResult],
        spec: BuildRequestSpec,
        archives: list[Path],
    ) -> None:
        objects = [Path(u.object_path) for u in units]
        program = self.store.build_program_path(build_id)
        cmd = [
            self.compiler,
            *[str(o) for o in objects],
            *[str(a) for a in archives],
            "-o",
            str(program),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise BuildError(
                f"link failed: {(proc.stderr or proc.stdout).strip()}"
            )

    # ------------------------------------------------------------------ #
    # 记录与文件级状态
    # ------------------------------------------------------------------ #
    def _file_statuses(
        self, src_dir: Path, sources: list[str], units: list[UnitResult]
    ) -> list[dict]:
        by_source = {u.source: u for u in units}
        # 头文件 -> 引用它的编译单元状态；任一引用方重编则标记 affected。
        header_affected: dict[str, bool] = {}
        for u in units:
            for h in u.included_headers:
                header_affected[h] = header_affected.get(h, False) or (
                    u.status == "compiled"
                )

        statuses: list[dict] = []
        for path in sorted(p.relative_to(src_dir).as_posix()
                           for p in src_dir.rglob("*") if p.is_file()):
            if self._is_compilable(path):
                u = by_source.get(path)
                status = u.status if u else "unknown"
            else:
                status = "recompiled" if header_affected.get(path) else "reused"
            statuses.append(
                {
                    "path": path,
                    "kind": "source" if self._is_compilable(path) else "header",
                    "status": status,
                }
            )
        return statuses

    @staticmethod
    def _unit_to_dict(u: UnitResult) -> dict:
        return {
            "source": u.source,
            "status": u.status,
            "cache_key": u.cache_key,
            "included_headers": u.included_headers,
            "error": u.error,
        }

    def _persist(self, record: dict) -> None:
        self.store.write_json_atomic(
            self.store.build_record_path(record["build_id"]), record
        )
