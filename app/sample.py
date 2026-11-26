"""内置样例工程，供 /docs 一键试编。

包含三个样例：

* :func:`app_sample_request` —— 不依赖外部库的可执行程序（``GET /api/sample``）；
* :func:`library_sample_request` —— 公共 C 组件 mathkit，构建为静态库
  ``libmathkit.a`` 并公开 ``include/`` 头目录（``GET /api/samples/library``）；
* :func:`app_sample_request` 的库引用模板 —— 应用按构建号引用 mathkit
  （``GET /api/samples/app``，需把占位 build_id 换成真实库构建号）。
"""

from __future__ import annotations

from .models import BuildRequest, FilePayload

# 应用样例模板里的占位构建号；提交前需替换为真实 static_library 构建号。
LIBRARY_BUILD_ID_PLACEHOLDER = "REPLACE_WITH_LIBRARY_BUILD_ID"


SAMPLE_FILES = [
    FilePayload(
        path="include/util.h",
        content=(
            "#ifndef UTIL_H\n"
            "#define UTIL_H\n"
            "int add(int a, int b);\n"
            "#endif /* UTIL_H */\n"
        ),
    ),
    FilePayload(
        path="src/util.c",
        content=(
            '#include "util.h"\n'
            "\n"
            "int add(int a, int b) {\n"
            "    return a + b;\n"
            "}\n"
        ),
    ),
    FilePayload(
        path="src/main.c",
        content=(
            "#include <stdio.h>\n"
            '#include "util.h"\n'
            "\n"
            "int main(void) {\n"
            '    printf("result=%d\\n", add(2, 40));\n'
            "    return 0;\n"
            "}\n"
        ),
    ),
]


def sample_request() -> BuildRequest:
    return BuildRequest(
        files=SAMPLE_FILES,
        include_dirs=["include"],
        cflags=["-Wall", "-Wextra", "-O2"],
        program_name="demo",
    )


# --------------------------------------------------------------------- #
# 公共 C 组件 mathkit：单独构建为静态库 libmathkit.a
# --------------------------------------------------------------------- #
LIBRARY_SAMPLE_FILES = [
    # 公开头（位于 public_include_dirs 声明的 include/ 内）
    FilePayload(
        path="include/mathkit/mathkit.h",
        content=(
            "#ifndef MATHKIT_H\n"
            "#define MATHKIT_H\n"
            "\n"
            "/* 公共 C 组件 mathkit 的公开接口 */\n"
            "int mk_double(int x);\n"
            "int mk_add(int a, int b);\n"
            "#endif /* MATHKIT_H */\n"
        ),
    ),
    # 库内部头：不在 public_include_dirs 内，不会暴露给引用方
    FilePayload(
        path="src/internal.h",
        content=(
            "#ifndef MATHKIT_INTERNAL_H\n"
            "#define MATHKIT_INTERNAL_H\n"
            "#define MK_BASE 0\n"
            "#endif\n"
        ),
    ),
    FilePayload(
        path="src/mathkit.c",
        content=(
            '#include "mathkit/mathkit.h"\n'
            '#include "internal.h"\n'
            "\n"
            "int mk_double(int x) {\n"
            "    return MK_BASE + x * 2;\n"
            "}\n"
            "\n"
            "int mk_add(int a, int b) {\n"
            "    return MK_BASE + a + b;\n"
            "}\n"
        ),
    ),
]


def library_sample_request() -> BuildRequest:
    """公共组件静态库构建请求：产物 libmathkit.a，公开头目录 include/。"""
    return BuildRequest(
        files=LIBRARY_SAMPLE_FILES,
        build_type="static_library",
        include_dirs=["include", "src"],
        public_include_dirs=["include"],
        cflags=["-Wall", "-Wextra", "-O2", "-fPIC"],
        program_name="mathkit",
    )


def app_sample_request() -> dict:
    """引用 mathkit 的应用模板；build_id 需替换为真实库构建号后再 POST。"""
    return {
        "note": (
            "把 libraries[0].build_id 替换为 static_library 构建成功后返回的 "
            "build_id，再 POST 到 /api/builds。应用自身没有 include 目录，"
            "库的公开头目录会自动追加在 include_dirs 之后。"
        ),
        "files": [
            {
                "path": "src/main.c",
                "content": (
                    "#include <stdio.h>\n"
                    '#include "mathkit/mathkit.h"\n'
                    "\n"
                    "int main(void) {\n"
                    '    printf("mk_double(21)=%d\\n", mk_double(21));\n'
                    '    printf("mk_add(2,40)=%d\\n", mk_add(2, 40));\n'
                    "    return 0;\n"
                "}\n"
                ),
            }
        ],
        "build_type": "program",
        "include_dirs": [],
        "cflags": ["-Wall", "-Wextra", "-O2"],
        "program_name": "mathapp",
        "libraries": [{"build_id": LIBRARY_BUILD_ID_PLACEHOLDER}],
    }
