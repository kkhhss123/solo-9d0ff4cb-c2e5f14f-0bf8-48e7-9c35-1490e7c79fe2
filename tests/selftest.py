#!/usr/bin/env python3
"""端到端自测：增量编译、换头抢先、失败缓存存活、并发与快照隔离。

用法：
  python3 tests/selftest.py --spawn                 # 临时 DATA_DIR 自起 uvicorn
  python3 tests/selftest.py --base-url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name} {detail}")


def wait_health(base: str, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            r = httpx.get(f"{base}/health", timeout=2)
            if r.status_code == 200:
                print(f"server healthy: {r.json()}")
                return
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(0.3)
    raise RuntimeError(f"server did not become healthy: {last}")


def spawn_server() -> tuple[str, tempfile.TemporaryDirectory, subprocess.Popen]:
    data_dir = tempfile.mkdtemp(prefix="cibuild-data-")
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["DATA_DIR"] = data_dir
    env["BUILD_WORKERS"] = "4"
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=REPO_ROOT, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        wait_health(base)
    except Exception:
        proc.terminate()
        print(proc.stdout.read() if proc.stdout else "")
        raise
    return base, tempfile.TemporaryDirectory(dir=data_dir), proc


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def submit(base: str, payload: dict) -> dict:
    r = httpx.post(f"{base}/api/builds", json=payload, timeout=30)
    r.raise_for_status()
    return r.json()


def wait_build(base: str, build_id: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        rec = httpx.get(f"{base}/api/builds/{build_id}", timeout=10).json()
        if rec["status"] != "running":
            return rec
        time.sleep(0.2)
    raise TimeoutError(build_id)


def unit(rec: dict, source: str) -> dict:
    return next(u for u in rec["units"] if u["source"] == source)


def file_status(rec: dict, path: str) -> str:
    return next(f["status"] for f in rec["files"] if f["path"] == path)


def download(base: str, rec: dict, dest: Path) -> Path:
    r = httpx.get(f"{base}/api/builds/{rec['build_id']}/download", timeout=30)
    r.raise_for_status()
    dest.write_bytes(r.content)
    dest.chmod(0o755)
    return dest


def run_prog(path: Path) -> str:
    return subprocess.run([str(path)], capture_output=True, text=True, timeout=10).stdout


# --------------------------------------------------------------------- #
# 样例工程
# --------------------------------------------------------------------- #
def sample_project() -> dict:
    return {
        "files": [
            {"path": "include/util.h",
             "content": "#ifndef UTIL_H\n#define UTIL_H\nint add(int a, int b);\n#endif\n"},
            {"path": "src/util.c",
             "content": '#include "util.h"\nint add(int a, int b) { return a + b; }\n'},
            {"path": "src/main.c",
             "content": '#include <stdio.h>\n#include "util.h"\n'
                        "int main(void){printf(\"result=%d\\n\", add(2, 40));return 0;}\n"},
        ],
        "include_dirs": ["include"],
        "cflags": ["-Wall", "-Wextra", "-O2"],
        "program_name": "demo",
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url")
    ap.add_argument("--spawn", action="store_true")
    args = ap.parse_args()

    proc = None
    tmp = None
    if args.spawn:
        base, tmp, proc = spawn_server()
    else:
        if not args.base_url:
            print("give --spawn or --base-url", file=sys.stderr)
            return 2
        base = args.base_url.rstrip("/")
        wait_health(base)

    work = Path(tempfile.mkdtemp(prefix="cibuild-test-"))
    try:
        scenario_sample_build(base, work)
        scenario_partial_rebuild(base, work)
        scenario_indirect_header(base, work)
        scenario_header_shadow(base, work)
        scenario_failure_keeps_cache(base, work)
        scenario_concurrency_dedup(base, work)
        scenario_snapshot_isolation(base, work)
        scenario_static_library_build(base, work)
        scenario_app_links_library(base, work)
        scenario_library_impl_only_change(base, work)
        scenario_library_indirect_header_change(base, work)
        scenario_library_same_name_header(base, work)
        scenario_bad_library_references(base, work)
        scenario_request_validation_422(base)
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        shutil.rmtree(work, ignore_errors=True)

    print(f"\n==== {PASS} passed, {FAIL} failed ====")
    return 1 if FAIL else 0


# --------------------------------------------------------------------- #
# 场景 1：样例首编 + 下载运行 + 全量复用
# --------------------------------------------------------------------- #
def scenario_sample_build(base: str, work: Path) -> None:
    print("\n[1] 样例首编 / 下载 / 全量复用")
    proj = sample_project()
    rec1 = wait_build(base, submit(base, proj)["build_id"])
    check("首编成功", rec1["status"] == "succeeded", rec1.get("error"))
    check("两个源文件均 compiled",
          all(u["status"] == "compiled" for u in rec1["units"]))
    check("文件级状态可见",
          file_status(rec1, "src/main.c") == "compiled"
          and file_status(rec1, "include/util.h") == "recompiled")

    prog = download(base, rec1, work / "demo1")
    check("下载产物可执行且输出 result=42", run_prog(prog).strip() == "result=42",
          run_prog(prog))

    rec2 = wait_build(base, submit(base, proj)["build_id"])
    check("原样重提全部 reused",
          all(u["status"] == "reused" for u in rec2["units"]))
    check("缓存键稳定",
          unit(rec1, "src/main.c")["cache_key"]
          == unit(rec2, "src/main.c")["cache_key"])
    check("复用构建同样可下载",
          run_prog(download(base, rec2, work / "demo2")).strip() == "result=42")


# --------------------------------------------------------------------- #
# 场景 2：只改一个源文件，未受影响对象复用
# --------------------------------------------------------------------- #
def scenario_partial_rebuild(base: str, work: Path) -> None:
    print("\n[2] 单源变更的部分重编")
    proj = sample_project()
    proj["files"][2]["content"] = (
        '#include <stdio.h>\n#include "util.h"\n'
        "int main(void){printf(\"v2=%d\\n\", add(1, 1));return 0;}\n"
    )
    rec = wait_build(base, submit(base, proj)["build_id"])
    check("构建成功", rec["status"] == "succeeded", rec.get("error"))
    check("main.c 重编", unit(rec, "src/main.c")["status"] == "compiled")
    check("util.c 复用", unit(rec, "src/util.c")["status"] == "reused")
    check("产物反映新源码",
          run_prog(download(base, rec, work / "demo3")).strip() == "v2=2")


# --------------------------------------------------------------------- #
# 场景 3：间接头文件变更也要重编
# --------------------------------------------------------------------- #
def scenario_indirect_header(base: str, work: Path) -> None:
    print("\n[3] 间接引用头文件变更触发重编")
    payload = {
        "files": [
            {"path": "inc/a.h",
             "content": '#include "b.h"\n#define AVAL (BVAL + 1)\n'},
            {"path": "inc/b.h",
             "content": "#define BVAL 1\n"},
            {"path": "src/app.c",
             "content": '#include <stdio.h>\n#include "a.h"\n'
                        "int main(void){printf(\"%d\\n\", AVAL);return 0;}\n"},
        ],
        "include_dirs": ["inc"],
        "program_name": "indirect",
    }
    rec1 = wait_build(base, submit(base, payload)["build_id"])
    check("首编成功", rec1["status"] == "succeeded", rec1.get("error"))
    check("闭包同时包含 a.h 与 b.h",
          set(unit(rec1, "src/app.c")["included_headers"]) == {"inc/a.h", "inc/b.h"})
    check("输出 2", run_prog(download(base, rec1, work / "ind1")).strip() == "2")

    payload["files"][1]["content"] = "#define BVAL 40\n"  # 只改 b.h
    rec2 = wait_build(base, submit(base, payload)["build_id"])
    check("b.h 变更后 app.c 重编",
          unit(rec2, "src/app.c")["status"] == "compiled")
    check("缓存键随间接头变化",
          unit(rec1, "src/app.c")["cache_key"]
          != unit(rec2, "src/app.c")["cache_key"])
    check("输出 41", run_prog(download(base, rec2, work / "ind2")).strip() == "41")


# --------------------------------------------------------------------- #
# 场景 4：新增同名头抢先被选中，旧头未改也要重编
# --------------------------------------------------------------------- #
def scenario_header_shadow(base: str, work: Path) -> None:
    print("\n[4] 同名头抢先（include 目录顺序）")
    base_payload = {
        "files": [
            {"path": "inc_a/greet.h", 'content': '#define GREETING "A"\n'},
            {"path": "inc_b/greet.h", 'content': '#define GREETING "B"\n'},
            {"path": "src/main.c",
             "content": '#include <stdio.h>\n#include "greet.h"\n'
                        "int main(void){printf(\"%s\\n\", GREETING);return 0;}\n"},
        ],
        "include_dirs": ["inc_a", "inc_b"],
        "program_name": "shadow",
    }
    rec1 = wait_build(base, submit(base, base_payload)["build_id"])
    check("按目录顺序选中 inc_a/greet.h",
          unit(rec1, "src/main.c")["included_headers"] == ["inc_a/greet.h"])
    check("输出 A", run_prog(download(base, rec1, work / "sh1")).strip() == "A")
    old_key = unit(rec1, "src/main.c")["cache_key"]

    # 新增一个更靠前目录里的同名头；旧头与源码均不动。
    shadowed = json_clone(base_payload)
    shadowed["include_dirs"] = ["inc_first", "inc_a", "inc_b"]
    shadowed["files"].insert(
        0, {"path": "inc_first/greet.h", 'content': '#define GREETING "FIRST"\n'}
    )
    rec2 = wait_build(base, submit(base, shadowed)["build_id"])
    check("新头抢先被选中",
          unit(rec2, "src/main.c")["included_headers"] == ["inc_first/greet.h"])
    check("旧头未改但触发重编",
          unit(rec2, "src/main.c")["status"] == "compiled")
    check("缓存键改变", unit(rec2, "src/main.c")["cache_key"] != old_key)
    check("输出 FIRST", run_prog(download(base, rec2, work / "sh2")).strip() == "FIRST")

    # 撤掉抢先头、恢复目录顺序：应重新命中最初的缓存对象。
    rec3 = wait_build(base, submit(base, base_payload)["build_id"])
    check("恢复后复用最初缓存",
          unit(rec3, "src/main.c")["status"] == "reused"
          and unit(rec3, "src/main.c")["cache_key"] == old_key)
    check("输出仍为 A", run_prog(download(base, rec3, work / "sh3")).strip() == "A")


def json_clone(obj):
    import json
    return json.loads(json.dumps(obj))


# --------------------------------------------------------------------- #
# 场景 5：编译失败不破坏旧缓存，原缓存仍可复用
# --------------------------------------------------------------------- #
def scenario_failure_keeps_cache(base: str, work: Path) -> None:
    print("\n[5] 失败构建后原有缓存仍可用")
    proj = sample_project()
    good = wait_build(base, submit(base, proj)["build_id"])
    good_keys = {u["source"]: u["cache_key"] for u in good["units"]}

    cache_before = {e["cache_key"] for e in httpx.get(f"{base}/api/cache").json()}

    broken = json_clone(proj)
    broken["files"][2]["content"] = "int main(void){ this is not c }\n"
    bad = wait_build(base, submit(base, broken)["build_id"])
    check("失败状态返回", bad["status"] == "failed")
    check("失败单元带 gcc 错误信息",
          unit(bad, "src/main.c")["status"] == "failed"
          and bool(unit(bad, "src/main.c")["error"]))
    check("失败构建无下载链接", bad["download_path"] is None)

    cache_after = {e["cache_key"] for e in httpx.get(f"{base}/api/cache").json()}
    check("缓存槽未被失败写入", cache_after == cache_before)

    again = wait_build(base, submit(base, proj)["build_id"])
    check("回退好源码后全部复用旧缓存",
          all(u["status"] == "reused" for u in again["units"])
          and {u["source"]: u["cache_key"] for u in again["units"]} == good_keys)


# --------------------------------------------------------------------- #
# 场景 6：并发相同构建只编译一次，且全部成功
# --------------------------------------------------------------------- #
def scenario_concurrency_dedup(base: str, work: Path) -> None:
    print("\n[6] 并发构建去重（同一缓存键全局只编译一次）")
    # 用独有路径保证冷缓存，不被前序场景预热的缓存干扰。
    proj = {
        "files": [
            {"path": "cc_dedup/util.h",
             "content": "#ifndef CCU_H\n#define CCU_H\nint dbl(int x);\n#endif\n"},
            {"path": "cc_dedup/util.c",
             "content": '#include "util.h"\nint dbl(int x){return x * 2;}\n'},
            {"path": "cc_dedup/main.c",
             "content": '#include <stdio.h>\n#include "util.h"\n'
                        "int main(void){printf(\"d=%d\\n\", dbl(21));return 0;}\n"},
        ],
        "include_dirs": ["cc_dedup"],
        "program_name": "cc",
    }
    n = 8
    ids = [submit(base, proj)["build_id"] for _ in range(n)]
    recs = [wait_build(base, bid) for bid in ids]
    check("8 个并发构建全部成功", all(r["status"] == "succeeded" for r in recs))

    compiled = sum(1 for r in recs for u in r["units"] if u["status"] == "compiled")
    reused = sum(1 for r in recs for u in r["units"] if u["status"] == "reused")
    check("仅 2 个对象真正编译，其余 14 个复用", compiled == 2 and reused == 2 * (n - 1),
          f"compiled={compiled} reused={reused}")

    keys = {(u["source"], u["cache_key"]) for r in recs for u in r["units"]}
    check("同源缓存键全局一致", len(keys) == 2)

    cache = httpx.get(f"{base}/api/cache").json()
    check("缓存中每个编译单元仅一份",
          len([e for e in cache if e["source"].startswith("cc_dedup/")]) == 2)

    for i, r in enumerate(recs):
        out = run_prog(download(base, r, work / f"cc{i}"))
        if out.strip() != "d=42":
            check(f"并发产物 {i} 可运行", False, out)
            break
    else:
        check("8 个并发产物均可运行且输出正确", True)


# --------------------------------------------------------------------- #
# 场景 7：并发不同提交各用各的快照，产物互不串
# --------------------------------------------------------------------- #
def scenario_snapshot_isolation(base: str, work: Path) -> None:
    print("\n[7] 并发不同提交的快照隔离")
    def proj(value: int) -> dict:
        return {
            "files": [
                {"path": "src/iso.c",
                 "content": '#include <stdio.h>\n'
                            f"int main(void){{printf(\"iso={value}\\n\");return 0;}}\n"},
            ],
            "program_name": f"iso{value}",
        }

    values = [11, 22, 33, 44, 55]
    ids = [submit(base, proj(v))["build_id"] for v in values]
    recs = [wait_build(base, bid) for bid in ids]
    check("5 个差异化并发构建全部成功",
          all(r["status"] == "succeeded" for r in recs))
    ok = True
    for v, r in zip(values, recs):
        out = run_prog(download(base, r, work / f"iso{v}")).strip()
        if out != f"iso={v}":
            ok = False
            print(f"    期望 iso={v}，实际 {out}")
    check("各产物与提交源码一一对应", ok)


# --------------------------------------------------------------------- #
# 场景 8：公共组件单独构建为静态库 .a，可从下载接口取库
# --------------------------------------------------------------------- #
def mathkit_library(mk_base: int | None = None, greeting: str | None = None) -> dict:
    """mathkit 组件源码；mk_base/greeting 用于制造“只改实现/头内容”的版本。"""
    header = (
        "#ifndef MATHKIT_H\n#define MATHKIT_H\n"
        "int mk_double(int x);\n"
        "int mk_add(int a, int b);\n"
        "#define MK_GREETING \"greet\"\n"
        "#endif\n"
    )
    if greeting is not None:
        header = (
            "#ifndef MATHKIT_H\n#define MATHKIT_H\n"
            "int mk_double(int x);\n"
            "int mk_add(int a, int b);\n"
            f'#define MK_GREETING "{greeting}"\n'
            "#endif\n"
        )
    base = 0 if mk_base is None else mk_base
    return {
        "files": [
            {"path": "include/mathkit/mathkit.h", "content": header},
            {"path": "src/internal.h",
             "content": "#ifndef MATHKIT_INTERNAL_H\n#define MATHKIT_INTERNAL_H\n"
                        f"#define MK_BASE {base}\n#endif\n"},
            {"path": "src/mathkit.c",
             "content": '#include "mathkit/mathkit.h"\n#include "internal.h"\n'
                        "int mk_double(int x){return MK_BASE + x * 2;}\n"
                        "int mk_add(int a,int b){return MK_BASE + a + b;}\n"},
        ],
        "build_type": "static_library",
        "include_dirs": ["include", "src"],
        "public_include_dirs": ["include"],
        "cflags": ["-Wall", "-Wextra", "-O2", "-fPIC"],
        "program_name": "mathkit",
    }


def math_app() -> dict:
    return {
        "files": [
            {"path": "src/main.c",
             "content": '#include <stdio.h>\n#include "mathkit/mathkit.h"\n'
                        "int main(void){"
                        'printf("d=%d a=%d\\n", mk_double(21), mk_add(2,40));'
                        "return 0;}\n"},
        ],
        "build_type": "program",
        "include_dirs": [],
        "cflags": ["-Wall", "-Wextra", "-O2"],
        "program_name": "mathapp",
        "libraries": [],  # 每个场景按构建号填入
    }


def scenario_static_library_build(base: str, work: Path) -> None:
    print("\n[8] 公共组件单独构建静态库并下载 .a")
    rec = wait_build(base, submit(base, mathkit_library())["build_id"])
    check("静态库构建成功", rec["status"] == "succeeded", rec.get("error"))
    check("记录标注 static_library 与库名",
          rec["build_type"] == "static_library" and rec["library_name"] == "mathkit")
    check("单元按对象级增量编译",
          all(u["status"] == "compiled" for u in rec["units"])
          and {u["source"] for u in rec["units"]} == {"src/mathkit.c"})
    check("公开头目录已记录", rec["public_include_dirs"] == ["include"])

    r = httpx.get(f"{base}/api/builds/{rec['build_id']}/download", timeout=30)
    check("下载接口返回 .a",
          r.status_code == 200
          and 'filename="libmathkit.a"' in r.headers["content-disposition"])
    archive = work / "libmathkit.a"
    archive.write_bytes(r.content)
    # ar t 验证归档真实有效且包含 mathkit 编译单元的对象（工作对象名为 mathkit.c.o）。
    ar = subprocess.run(["ar", "t", str(archive)], capture_output=True, text=True)
    check("归档内含 mathkit 对象",
          ar.returncode == 0
          and any("mathkit" in line and line.endswith(".o")
                  for line in ar.stdout.split()))


# --------------------------------------------------------------------- #
# 场景 9：应用按构建号引用库，头目录追加在应用 include_dirs 之后，链接 .a
# --------------------------------------------------------------------- #
def scenario_app_links_library(base: str, work: Path) -> None:
    print("\n[9] 应用按构建号引用静态库并链接运行")
    lib = wait_build(base, submit(base, mathkit_library())["build_id"])

    app_req = math_app()
    app_req["libraries"] = [{"build_id": lib["build_id"]}]
    rec = wait_build(base, submit(base, app_req)["build_id"])
    check("引用库的应用构建成功", rec["status"] == "succeeded", rec.get("error"))
    check("应用单元编译",
          unit(rec, "src/main.c")["status"] == "compiled")
    check("应用闭包只含库公开头，不含内部头",
          unit(rec, "src/main.c")["included_headers"]
          == ["_libdeps/lib0/include/mathkit/mathkit.h"])
    check("库引用明细物化到应用快照与 work 目录",
          len(rec["libraries"]) == 1
          and rec["libraries"][0]["build_id"] == lib["build_id"]
          and rec["libraries"][0]["resolved_include_dirs"]
          == ["_libdeps/lib0/include"]
          and rec["libraries"][0]["archive"].startswith("work/libs/"))
    out = run_prog(download(base, rec, work / "app9"))
    check("链接的 .a 生效，输出 d=42 a=42", out.strip() == "d=42 a=42", out)

    # 原样重提：应用对象复用，仍重新链接出新程序。
    rec2 = wait_build(base, submit(base, app_req)["build_id"])
    check("重提应用对象复用",
          unit(rec2, "src/main.c")["status"] == "reused")
    check("复用后程序仍可运行",
          run_prog(download(base, rec2, work / "app9b")).strip() == "d=42 a=42")


# --------------------------------------------------------------------- #
# 场景 10：只换库实现 —— 应用对象复用，程序重新链接并体现新 .a
# --------------------------------------------------------------------- #
def scenario_library_impl_only_change(base: str, work: Path) -> None:
    print("\n[10] 换库版本只改实现：应用对象复用、程序重链接")
    lib_v1 = wait_build(base, submit(base, mathkit_library(mk_base=0))["build_id"])

    app_req = math_app()
    app_req["libraries"] = [{"build_id": lib_v1["build_id"]}]
    app_v1 = wait_build(base, submit(base, app_req)["build_id"])
    check("v1 应用构建成功", app_v1["status"] == "succeeded", app_v1.get("error"))
    key_v1 = unit(app_v1, "src/main.c")["cache_key"]
    out_v1 = run_prog(download(base, app_v1, work / "impl1"))
    check("v1 输出 d=42", out_v1.strip() == "d=42 a=42", out_v1)

    # 只改库实现（内部头 internal.h 的 MK_BASE），公开头 mathkit.h 原样不动。
    lib_v2 = wait_build(base, submit(base, mathkit_library(mk_base=100))["build_id"])
    check("库 v2 构建成功且库自身单元重编",
          lib_v2["status"] == "succeeded"
          and unit(lib_v2, "src/mathkit.c")["status"] == "compiled")

    app_req_v2 = math_app()
    app_req_v2["libraries"] = [{"build_id": lib_v2["build_id"]}]
    app_v2 = wait_build(base, submit(base, app_req_v2)["build_id"])
    check("v2 应用构建成功", app_v2["status"] == "succeeded", app_v2.get("error"))
    check("应用对象继续复用（缓存键不变）",
          unit(app_v2, "src/main.c")["status"] == "reused"
          and unit(app_v2, "src/main.c")["cache_key"] == key_v1)
    check("物化的公开头路径不含库构建号（换版本路径稳定）",
          unit(app_v2, "src/main.c")["included_headers"]
          == ["_libdeps/lib0/include/mathkit/mathkit.h"])
    check("链接使用 v2 的 .a（重新链接，结果体现新实现）",
          run_prog(download(base, app_v2, work / "impl2")).strip()
          == "d=142 a=142")
    check("v2 记录链接了新构建号的库",
          app_v2["libraries"][0]["build_id"] == lib_v2["build_id"])

    # 切回 v1 构建号：仍复用同一对象，程序再次重链接回旧实现。
    app_back = wait_build(base, submit(base, app_req)["build_id"])
    check("切回 v1 后对象仍复用",
          unit(app_back, "src/main.c")["status"] == "reused"
          and unit(app_back, "src/main.c")["cache_key"] == key_v1)
    check("重链接回 v1 实现",
          run_prog(download(base, app_back, work / "impl3")).strip()
          == "d=42 a=42")


# --------------------------------------------------------------------- #
# 场景 11：库公开头间接变化 —— 受影响应用单元重编（间接引用也算）
# --------------------------------------------------------------------- #
def scenario_library_indirect_header_change(base: str, work: Path) -> None:
    print("\n[11] 换库版本改了实际引用的头（含间接）：受影响单元重编")

    def comp_lib(bval: int) -> dict:
        return {
            "files": [
                # 公开头 mathkit.h 间接引用同目录的 detail.h
                {"path": "include/mathkit/mathkit.h",
                 "content": '#ifndef MK_H\n#define MK_H\n#include "detail.h"\n'
                            "int mk_value(void);\n#endif\n"},
                {"path": "include/mathkit/detail.h",
                 "content": f"#ifndef MK_DETAIL_H\n#define MK_DETAIL_H\n"
                            f"#define MK_DETAIL {bval}\n#endif\n"},
                {"path": "src/mathkit.c",
                 "content": '#include "mathkit/mathkit.h"\n'
                            "int mk_value(void){return MK_DETAIL + 1;}\n"},
            ],
            "build_type": "static_library",
            "include_dirs": ["include"],
            "public_include_dirs": ["include"],
            "cflags": ["-Wall", "-Wextra", "-O2", "-fPIC"],
            "program_name": "mkind",
        }

    def comp_app(lib_id: str) -> dict:
        return {
            "files": [
                {"path": "src/main.c",
                 "content": '#include <stdio.h>\n#include "mathkit/mathkit.h"\n'
                            "int main(void){printf(\"v=%d\\n\", mk_value());"
                            "return 0;}\n"},
            ],
            "build_type": "program",
            "include_dirs": [],
            "cflags": ["-Wall", "-O2"],
            "program_name": "indapp",
            "libraries": [{"build_id": lib_id}],
        }

    lib_v1 = wait_build(base, submit(base, comp_lib(1))["build_id"])
    app_v1 = wait_build(base, submit(base, comp_app(lib_v1["build_id"]))["build_id"])
    check("v1 成功且应用闭包含间接头 detail.h",
          app_v1["status"] == "succeeded"
          and set(unit(app_v1, "src/main.c")["included_headers"])
          == {"_libdeps/lib0/include/mathkit/mathkit.h",
              "_libdeps/lib0/include/mathkit/detail.h"},
          app_v1.get("error"))
    key_v1 = unit(app_v1, "src/main.c")["cache_key"]
    check("v1 输出 v=2",
          run_prog(download(base, app_v1, work / "indapp1")).strip() == "v=2")

    # 只改间接头 detail.h（mathkit.h 与应用源码均不动）。
    lib_v2 = wait_build(base, submit(base, comp_lib(40))["build_id"])
    app_v2 = wait_build(base, submit(base, comp_app(lib_v2["build_id"]))["build_id"])
    check("间接头变化后应用单元重编",
          unit(app_v2, "src/main.c")["status"] == "compiled")
    check("缓存键随间接头内容变化",
          unit(app_v2, "src/main.c")["cache_key"] != key_v1)
    check("新程序输出 v=41",
          run_prog(download(base, app_v2, work / "indapp2")).strip() == "v=41")


# --------------------------------------------------------------------- #
# 场景 12：同名头 —— 应用 include_dirs 优先于库公开头目录
# --------------------------------------------------------------------- #
def scenario_library_same_name_header(base: str, work: Path) -> None:
    print("\n[12] 同名头：应用头抢先于库头；库换同名头内容触发应用重编")
    lib_payload = {
        "files": [
            {"path": "include/greet.h",
             "content": '#ifndef GREET_H\n#define GREET_H\n'
                        '#define WHO "library"\n#endif\n'},
            {"path": "src/greet.c",
             "content": '#include "greet.h"\n'
                        "const char *who(void){return WHO;}\n"},
        ],
        "build_type": "static_library",
        "include_dirs": ["include"],
        "public_include_dirs": ["include"],
        "cflags": ["-Wall", "-O2", "-fPIC"],
        "program_name": "greetlib",
    }
    lib_v1 = wait_build(base, submit(base, lib_payload)["build_id"])

    def app_payload(lib_id: str) -> dict:
        return {
            "files": [
                # 应用自带同名 greet.h，位于应用自己的 include_dirs（更靠前）。
                {"path": "appinc/greet.h",
                 "content": '#ifndef APP_GREET_H\n#define APP_GREET_H\n'
                            '#define WHO "application"\n#endif\n'},
                {"path": "src/main.c",
                 "content": '#include <stdio.h>\n#include "greet.h"\n'
                            "const char *who(void);\n"
                            "int main(void){"
                            # WHO 宏由应用实际解析到的头决定（应用头 -> application）；
                            # who() 函数体在库 .a 内、链接哪版库就输出哪版字符串。
                            'printf("macro=%s fn=%s\\n", WHO, who());'
                            "return 0;}\n"},
            ],
            "build_type": "program",
            "include_dirs": ["appinc"],
            "cflags": ["-Wall", "-O2"],
            "program_name": "greeter",
            "libraries": [{"build_id": lib_id}],
        }

    rec_v1 = wait_build(
        base, submit(base, app_payload(lib_v1["build_id"]))["build_id"]
    )
    check("应用构建成功", rec_v1["status"] == "succeeded", rec_v1.get("error"))
    check("应用同名头抢先（解析到 appinc 而非 _libdeps）",
          unit(rec_v1, "src/main.c")["included_headers"] == ["appinc/greet.h"])
    check("宏取自应用头、函数链接库 v1 实现",
          run_prog(download(base, rec_v1, work / "greet1")).strip()
          == "macro=application fn=library")

    # 库换版本、修改库的同名 greet.h：应用解析到的仍是自己的头，对象复用；
    # 但 .a 换了版本，重新链接后 who() 体现新实现。
    lib_v2_payload = json_clone(lib_payload)
    lib_v2_payload["files"][0]["content"] = (
        '#ifndef GREET_H\n#define GREET_H\n#define WHO "library-v2"\n#endif\n'
    )
    lib_v2 = wait_build(base, submit(base, lib_v2_payload)["build_id"])
    rec_v2 = wait_build(
        base, submit(base, app_payload(lib_v2["build_id"]))["build_id"]
    )
    check("库同名头变化不影响应用（应用头抢先，对象复用）",
          unit(rec_v2, "src/main.c")["status"] == "reused")
    check("宏仍由应用头决定，函数随重链接切到库 v2",
          run_prog(download(base, rec_v2, work / "greet2")).strip()
          == "macro=application fn=library-v2")

    # 去掉应用自带同名头后，应用应解析到库头并因此重编（同名头切换路径）。
    no_shadow = app_payload(lib_v2["build_id"])
    no_shadow["files"] = [f for f in no_shadow["files"]
                          if f["path"] != "appinc/greet.h"]
    no_shadow["include_dirs"] = []
    rec_v3 = wait_build(base, submit(base, no_shadow)["build_id"])
    check("撤掉应用同名头后解析到库头并重编",
          unit(rec_v3, "src/main.c")["status"] == "compiled"
          and unit(rec_v3, "src/main.c")["included_headers"]
          == ["_libdeps/lib0/include/greet.h"])
    check("应用改用库头宏，函数仍是库 v2 实现",
          run_prog(download(base, rec_v3, work / "greet3")).strip()
          == "macro=library-v2 fn=library-v2")


# --------------------------------------------------------------------- #
# 场景 13：库不存在 / 未构建成功 / 类型错误 —— 返回明确原因
# --------------------------------------------------------------------- #
def scenario_bad_library_references(base: str, work: Path) -> None:
    print("\n[13] 库引用失败时返回原因")
    app_req = math_app()

    # (a) 不存在的构建号
    app_req["libraries"] = [{"build_id": "deadbeef000000000000000000000000"}]
    rec = wait_build(base, submit(base, app_req)["build_id"])
    check("不存在的库构建号 -> failed 且原因明确",
          rec["status"] == "failed"
          and "does not exist" in (rec["error"] or ""),
          rec.get("error"))
    check("失败构建无下载链接", rec["download_path"] is None)

    # (b) 引用一个还在 running / 已 failed 的库（用坏源码造一个 failed 库）
    bad_lib_payload = mathkit_library()
    bad_lib_payload["files"][2]["content"] = "int broken(void){ oops }\n"
    bad_lib = wait_build(base, submit(base, bad_lib_payload)["build_id"])
    check("坏库构建 failed", bad_lib["status"] == "failed")
    app_req["libraries"] = [{"build_id": bad_lib["build_id"]}]
    rec = wait_build(base, submit(base, app_req)["build_id"])
    check("引用未成功的库 -> failed 并带状态与原因",
          rec["status"] == "failed"
          and "not been built successfully" in (rec["error"] or "")
          and "status=failed" in (rec["error"] or ""),
          rec.get("error"))

    # (c) 引用一个 program 类型的构建号
    prog = wait_build(base, submit(base, sample_project())["build_id"])
    app_req["libraries"] = [{"build_id": prog["build_id"]}]
    rec = wait_build(base, submit(base, app_req)["build_id"])
    check("引用非静态库构建 -> failed 并说明类型不符",
          rec["status"] == "failed"
          and "not a static_library" in (rec["error"] or ""),
          rec.get("error"))

    # 失败库的下载接口返回 409
    r = httpx.get(f"{base}/api/builds/{bad_lib['build_id']}/download", timeout=15)
    check("失败库下载返回 409", r.status_code == 409)


# --------------------------------------------------------------------- #
# 场景 14：请求期校验（422）
# --------------------------------------------------------------------- #
def scenario_request_validation_422(base: str) -> None:
    print("\n[14] 静态库/引用相关请求校验 422")

    def post_code(payload: dict) -> int:
        return httpx.post(f"{base}/api/builds", json=payload, timeout=30).status_code

    lib = mathkit_library()
    # 静态库不能再引用别的库
    bad1 = json_clone(lib)
    bad1["libraries"] = [{"build_id": "x"}]
    check("static_library 带 libraries -> 422", post_code(bad1) == 422)

    # program 不能声明 public_include_dirs
    bad2 = sample_project()
    bad2["public_include_dirs"] = ["include"]
    check("program 带 public_include_dirs -> 422", post_code(bad2) == 422)

    # 重复库引用
    ok_lib = wait_build(base, submit(base, mathkit_library())["build_id"])
    bad3 = math_app()
    bad3["libraries"] = [{"build_id": ok_lib["build_id"]},
                         {"build_id": ok_lib["build_id"]}]
    check("重复库引用 -> 422", post_code(bad3) == 422)

    # 占用保留前缀 _libdeps
    bad4 = sample_project()
    bad4["files"].append({"path": "_libdeps/x.h", "content": "#define X 1\n"})
    check("保留前缀路径 -> 422", post_code(bad4) == 422)

    # 非法 program_name（会被用于 lib<name>.a 文件名）
    bad5 = json_clone(lib)
    bad5["program_name"] = "../evil"
    check("非法 program_name -> 422", post_code(bad5) == 422)


if __name__ == "__main__":
    sys.exit(main())
