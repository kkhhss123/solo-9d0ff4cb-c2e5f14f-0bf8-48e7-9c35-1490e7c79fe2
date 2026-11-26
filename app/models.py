"""Pydantic 请求/响应模型（同时为 /docs 提供示例）。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

BuildType = Literal["program", "static_library"]


class FilePayload(BaseModel):
    path: str = Field(
        ...,
        description="工程内相对路径，使用 / 分隔；禁止绝对路径与 .. 越界",
        examples=["src/main.c"],
    )
    content: str = Field(..., description="文件文本内容（UTF-8）")


class LibraryRef(BaseModel):
    build_id: str = Field(
        ...,
        description=(
            "应用要引用的静态库构建号（static_library 构建成功后返回的 build_id）。"
            "多个库按数组顺序参与链接，同名头按该顺序排在应用 include_dirs 之后。"
        ),
        examples=["1a2b3c4d5e6f..."],
    )


class BuildRequest(BaseModel):
    files: list[FilePayload] = Field(
        ..., min_length=1, description="整份小型 C 工程源码（含头文件）"
    )
    build_type: BuildType = Field(
        default="program",
        description=(
            "构建类型：program 编译链接为可执行程序；static_library 归档为静态库 "
            "lib<program_name>.a，可被其他 program 构建按 build_id 引用。"
        ),
    )
    include_dirs: list[str] = Field(
        default_factory=list,
        description="GCC 头文件搜索目录（工程内相对路径），顺序即 -I 顺序；"
        "引号 include 始终先查当前文件目录",
        examples=[["include"]],
    )
    public_include_dirs: list[str] = Field(
        default_factory=list,
        description=(
            "仅 static_library 使用：对外公开的头文件目录（工程内相对路径）。"
            "引用该库的应用编译时，这些目录会按库引用顺序追加在应用自身 "
            "include_dirs 之后；库内其他目录不对外暴露。"
        ),
        examples=[["include"]],
    )
    libraries: list[LibraryRef] = Field(
        default_factory=list,
        description=(
            "仅 program 使用：引用的静态库构建号列表，按顺序链接对应版本的 .a。"
            "库不存在或尚未构建成功时，本次构建失败并在 error 中给出原因。"
        ),
    )
    cflags: list[str] = Field(
        default_factory=list,
        description="透传给 gcc 的额外编译参数，例如 -Wall、-O2",
        examples=[["-Wall", "-O2"]],
    )
    program_name: str = Field(
        default="program",
        description="产物名称：程序下载文件名；静态库归档为 lib<program_name>.a",
    )


class FileStatus(BaseModel):
    path: str
    kind: Literal["source", "header"]
    status: Literal["compiled", "reused", "failed", "recompiled", "unknown"]


class UnitStatus(BaseModel):
    source: str
    status: Literal["compiled", "reused", "failed"]
    cache_key: str
    included_headers: list[str]
    error: str | None = None


class LinkedLibrary(BaseModel):
    build_id: str = Field(..., description="被引用库的构建号")
    library_name: str = Field(..., description="库名（归档文件名为 lib<library_name>.a）")
    archive: str = Field(..., description="本次构建 work 目录内实际链接的 .a 路径")
    public_include_dirs: list[str] = Field(
        ..., description="库声明的公开头目录（库快照内的原始路径）"
    )
    resolved_include_dirs: list[str] = Field(
        ...,
        description=(
            "应用快照内实际生效的头目录（_libdeps 下按引用顺序物化），"
            "排在应用 include_dirs 之后"
        ),
    )


class BuildRecord(BaseModel):
    build_id: str
    status: Literal["running", "succeeded", "failed"]
    build_type: BuildType
    compiler: str
    include_dirs: list[str]
    public_include_dirs: list[str] = Field(default_factory=list)
    cflags: list[str]
    program_name: str
    library_name: str | None = Field(
        default=None, description="static_library 的库名；program 为 None"
    )
    libraries: list[LinkedLibrary] = Field(
        default_factory=list, description="program 实际引用的库及物化路径"
    )
    files: list[FileStatus]
    units: list[UnitStatus]
    error: str | None = None
    download_path: str | None = None


class CacheEntry(BaseModel):
    cache_key: str
    source: str
    source_sha256: str
    headers: list[dict]
    compiler: str
    cflags: list[str]
