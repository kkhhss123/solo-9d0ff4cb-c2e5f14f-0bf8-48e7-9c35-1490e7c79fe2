# CI 增量编译 API（支持公共 C 组件静态库）

接收小型 C 工程的整份源码，由 GCC 按样例的目录顺序解析 `#include`，
以**编译单元 + 内容哈希**做对象级增量编译的 FastAPI 服务。公共 C 组件可单独
构建为静态库 `lib<name>.a` 并声明公开头目录，应用团队按**构建号**选定库版本
出包；换库版本时按“头是否真的变化”决定应用对象复用还是重编。

## 能力一览

- 整份源码经 HTTP 提交，每次构建在独立目录中落一份**不可变快照**；
- 按 GCC 语义解析头文件：`"x.h"` 先查当前文件目录，再按 `include_dirs`
  （即 `-I`）顺序查；`<x.h>` 只走 `-I`，工程内未命中视为系统头；
- 源文件或其**直接/间接**引用的任一工程内头文件内容变化 → 该单元重编，
  其他单元的对象文件照常复用；
- **同名头抢先**：新增更靠前目录中的同名头，即使旧头与源码都没改，解析到的
  头路径变化也会改变缓存键并触发重编；撤掉抢先头后重新命中原缓存；
- **公共组件单独出包**：`build_type=static_library` 把组件编译并 `ar rcs`
  归档为 `lib<name>.a`，`public_include_dirs` 声明对应用公开的头目录，库内
  其他头目录不对外暴露；库构建本身同样走对象级增量；
- **应用按构建号选版本**：`libraries: [{build_id}]` 引用指定版本的库。库不
  存在、不是静态库、或尚未构建成功时，本次应用构建 **failed 并在 `error`
  中返回原因**（含库构建自身的失败信息）；
- 编译应用时，所选库的公开头目录**追加在应用自身 `include_dirs` 之后**
  （应用同名头始终抢先），链接命令使用该构建号版本的 `.a`，多库按引用顺序；
- **换库版本的增量语义**：
  - 只改库实现（公开头未变）→ 应用引用到的头路径与哈希均不变，**应用对象
    全部复用，程序重新链接**新 `.a`；
  - 实际引用到的库头有变化（含**间接引用**的头）→ 受影响单元重编，缓存键
    随头哈希变化；未引用该头的单元不受影响；
- 并发构建各用各提交时的快照；同一缓存键全局互斥，N 个相同并发构建只有一个
  真正调用 GCC，其余复用；
- 编译/链接/归档失败**不写缓存槽**，原有缓存继续可用，重试好源码仍全部复用；
- 成功后可从同一个下载接口取产物：程序返回可执行文件，静态库返回 `lib<name>.a`。

## 目录结构

```
app/
  main.py       FastAPI 路由（提交/查询/下载/缓存/样例，含库引用校验）
  models.py     Pydantic 模型（/docs 示例与请求校验）
  builder.py    增量构建核心：快照、缓存键、键级互斥、GCC、ar 归档、库物化、链接
  scanner.py    #include 扫描与 GCC 目录顺序解析（含注释/字符串剥离）
  storage.py    磁盘布局、路径安全校验、原子写、键级锁、_libdeps 保留前缀
  sample.py     内置样例：程序、静态库组件、引用库的应用模板
tests/
  selftest.py   14 个场景、83 项断言的端到端自测
Dockerfile      gcc:14（含 ar/binutils）+ python3 + uvicorn
docker-compose.yml
```

数据布局（`DATA_DIR`，容器内为命名卷 `/data`）：

```
data/
  builds/<build_id>/
    src/<工程路径>                 # 本次提交的不可变源码快照
    src/_libdeps/lib<序号>/<公开头目录>  # 引用库公开头的物化副本（仅 program）
    work/<source>.o                # 链接/归档所用对象（缓存对象的硬链接/拷贝）
    work/libs/lib<序号>_<库号前8位>.a    # 引用库 .a 的私有物化副本
    program | lib<name>.a          # 可执行文件 / 静态库归档
    record.json                    # 构建记录（原子写）
  objects/<cache_key>/{object.o,meta.json}
```

## 库引用与增量语义的实现要点

1. **物化而非共享路径**。应用构建开始时，先按 `libraries` 顺序把每个库快照中
   `public_include_dirs` 指向的目录递归复制到本应用快照的
   `src/_libdeps/lib<序号>/...`，并把库的 `.a` 硬链接（失败则拷贝）到本构建
   私有的 `work/libs/`。各构建只读写自己的目录，互不串。
2. **物化路径不含库构建号**。目录只按引用序号命名（`_libdeps/lib0`），因此
   换用另一构建号的同版本头时路径稳定；缓存键由“解析后的头路径 + 内容哈希”
   决定——头内容没变，键就不变，应用对象自然复用。
3. **`-I` 顺序**。生效的头搜索目录为
   `应用 include_dirs + 库1公开目录 + 库2公开目录 + ...`，
   即应用同名头抢先、库之间按引用顺序抢先，完全沿用 GCC 的 `-I` 目录语义与
   现有扫描器，无需为库单独写解析逻辑。
4. **链接顺序**。`gcc 应用对象... work/libs/lib0_*.a work/libs/lib1_*.a -o 程序`，
   对象在前、归档在后并保持引用顺序。
5. **重链接判定天然成立**。每次 program 构建都会重新执行链接（对象可复用，
   链接步骤不复用），因此只换库实现时对象复用、新 `.a` 必然进入新程序。
6. **失败原因透传**。库构建号不存在、类型不是 `static_library`、状态为
   `running/failed`（附带库记录里的 `error`）、归档文件缺失，都会在编译开始
   前让本次构建 failed，`record.error` 给出具体原因。

## 缓存键设计

每个编译单元的缓存键是对以下内容的 SHA-256：

| 组成 | 作用 |
| --- | --- |
| 编译器签名（`gcc --version`） | 编译器变化全部失效 |
| 源文件工程路径与内容哈希 | 源文件改动重编 |
| 解析后的头文件闭包 `[(工程路径, 内容哈希)]` | 直接/间接头改动重编；同名头抢先改路径也重编；库头经 `_libdeps` 物化后同样适用 |
| 生效的 `include_dirs` 顺序（含库公开目录）、`cflags` | 搜索顺序与编译参数变化重编 |
| 缓存格式版本号 | 算法升级隔离旧缓存 |

命中时把缓存对象硬链接（失败则拷贝）到构建私有 `work/` 目录再链接/归档，
构建之间互不写对方目录。缓存发布用临时文件 + `os.replace` 原子替换，
失败路径完全不触碰缓存槽。

## API

| 方法/路径 | 说明 |
| --- | --- |
| `POST /api/builds` | 提交构建（程序或静态库），202 返回带 `build_id` 的 running 记录 |
| `GET /api/builds/{id}` | 查询状态、逐文件 `compiled`/`reused` 明细与库引用明细 |
| `GET /api/builds/{id}/download` | 下载成功构建的产物：程序返回可执行文件，静态库返回 `lib<name>.a`（失败 409） |
| `GET /api/builds` | 构建列表（含 `build_type`、`library_name`、`libraries`） |
| `GET /api/cache` | 当前对象缓存条目 |
| `GET /api/sample` | 可直接 POST 的程序样例工程 |
| `GET /api/samples/library` | 可直接 POST 的静态库样例（组件 mathkit） |
| `GET /api/samples/app` | 引用静态库的应用模板（需把占位 build_id 换成真实库构建号） |
| `GET /docs` | Swagger UI，可直接试编、建库并引用 |
| `GET /health` | 健康检查（含编译器签名） |

### 构建静态库（公共组件单独出包）

```json
{
  "build_type": "static_library",
  "files": [
    {"path": "include/mathkit/mathkit.h", "content": "..."},
    {"path": "src/internal.h", "content": "..."},
    {"path": "src/mathkit.c", "content": "..."}
  ],
  "include_dirs": ["include", "src"],
  "public_include_dirs": ["include"],
  "cflags": ["-Wall", "-Wextra", "-O2", "-fPIC"],
  "program_name": "mathkit"
}
```

成功后产物为 `libmathkit.a`，记录中 `library_name="mathkit"`、
`public_include_dirs=["include"]`；从下载接口取得该 `.a`。

### 应用按构建号引用库

```json
{
  "build_type": "program",
  "files": [
    {"path": "src/main.c", "content": "#include \"mathkit/mathkit.h\"\n ..."}
  ],
  "include_dirs": [],
  "libraries": [{"build_id": "<静态库构建成功后返回的 build_id>"}],
  "cflags": ["-Wall", "-O2"],
  "program_name": "mathapp"
}
```

构建记录的 `libraries` 数组给出每个引用库的构建号、库名、物化后的公开头目录
（`resolved_include_dirs`）与本构建私有 `.a` 路径。引用多个库时按数组顺序
追加 `-I`、按同一顺序链接。

路径必须是工程内相对路径；绝对路径、`..` 越界、重复文件、占用保留前缀
`_libdeps/`、非法 `program_name`、静态库再引用库、程序声明公开头目录、
重复库引用等均在提交时直接 422。

## 用 Docker Compose 启动并从 /docs 构建、引用库

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
# 1) GET /api/samples/library → “Try it out” 复制响应，POST /api/builds 建库，
#    从响应记录取 build_id（库构建很快，可再 GET /api/builds/{id} 确认 succeeded）；
# 2) GET /api/builds/{库build_id}/download 下载 libmathkit.a；
# 3) GET /api/samples/app → 把 libraries[0].build_id 替换为上一步的库构建号，
#    POST /api/builds 构建引用该库的应用；
# 4) GET /api/builds/{应用id}/download 下载可执行程序。
```

缓存持久化在 compose 命名卷 `ci-cache` 中，`docker compose down` 后仍保留；
`docker compose down -v` 清空。镜像基于 `gcc:14-bookworm`，`gcc` 与 `ar`
均在镜像内，归档器可用 `AR` 环境变量覆盖。

## 本地（无 Docker）运行与自测

```bash
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
python3 tests/selftest.py --spawn          # 自起临时服务跑全部场景
# 或对已运行的服务：
python3 tests/selftest.py --base-url http://127.0.0.1:8000
```

## 实测结果

环境：Debian 12 / GCC 12.2.0 / GNU ar 2.40 / Python 3.11 / FastAPI 0.165 /
uvicorn 0.54 / httpx 0.28。`python3 tests/selftest.py --spawn` 全量结果
**83 passed, 0 failed**，覆盖原 7 个场景与新增 7 个场景：

原有场景（37 项断言，保持通过）：

1. **样例首编/下载/复用**：首编两个单元均 `compiled`，产物输出 `result=42`；
   原样重提全部 `reused` 且缓存键不变；
2. **部分重编**：只改 `main.c`，`main.c` 重编、`util.c` 复用，输出 `v2=2`；
3. **间接头变更**：`app.c → a.h → b.h`，只改 `b.h` 即触发重编，输出 `2 → 41`；
4. **同名头抢先**：新增更靠前目录的同名头触发重编，输出 `A → FIRST`，撤销后
   重新命中最初缓存键；
5. **失败缓存存活**：语法错误构建 failed 且带 GCC stderr，缓存槽零变化，回退
   好源码后全部 `reused`；
6. **并发去重**：8 个相同并发构建仅 2 个对象真正编译、其余 14 个复用；
7. **快照隔离**：5 份不同源码并发构建，产物与提交一一对应。

新增静态库场景（46 项断言）：

8. **组件单独建库**：mathkit 归档为 `libmathkit.a`，记录含库名与公开头目录；
   下载接口返回 `filename="libmathkit.a"`，`ar t` 验证归档真实有效；
9. **应用按构建号引用**：应用闭包只含库公开头（内部头不暴露），头目录物化到
   `_libdeps/lib0/include` 且排在应用 `include_dirs` 之后，链接 `.a` 后输出
   `d=42 a=42`，原样重提对象复用；
10. **只换库实现（重点自测项）**：库 v2 只改内部实现（`MK_BASE 0→100`），
    公开头原样；应用单元 **`reused` 且缓存键与 v1 完全相同**，程序重新链接后
    输出 `d=142 a=142`；切回 v1 构建号仍复用同一对象、重链接回 `d=42`；
11. **换间接头（重点自测项）**：应用 `main.c → mathkit.h → detail.h`，只改
    间接头 `detail.h`，应用单元 `compiled`、缓存键变化，输出 `v=2 → v=41`；
12. **同名头（重点自测项）**：应用与库都有 `greet.h` 时应用头抢先（解析到
    `appinc/greet.h`，宏为 application）；库换版本改库同名头，应用对象复用、
    但函数随重链接切到库 v2 实现（`macro=application fn=library-v2`）；撤掉
    应用同名头后解析切到 `_libdeps/lib0/include/greet.h` 并重编；
13. **库引用失败原因**：不存在的构建号 → `does not exist`；引用 failed 库 →
    `not been built successfully (status=failed)` 并带库的原始错误；引用
    program 构建号 → `not a static_library`；失败库下载返回 409；
14. **请求校验 422**：静态库带 libraries、程序带 public_include_dirs、重复库
    引用、占用 `_libdeps/` 前缀、非法 `program_name` 均在提交期拒绝。

另做了脚本外的补充核查（14 项，全部通过）：`/docs` 与 OpenAPI Schema 含全部
新字段；两个含同名头的库按引用顺序物化（`lib0/lib1`）并共同链接，程序输出
`name=A sum=3`；公开目录在快照中缺失时构建 failed 且原因明确；多源文件静态库
的归档包含全部对象；`GET /api/builds` 列表含新字段。

> 注：本开发环境未安装 Docker 守护进程，`Dockerfile` 与
> `docker-compose.yml` 已通过 YAML/指令核对（gcc:14-bookworm 自带 binutils，
> `ar` 可用），未在本机实际构建镜像；应用本身以本地 uvicorn + 系统 GCC/ar
> 完成了上述全部实测。

## 余项与已知限制

- 扫描器不做宏展开，`#include` 由宏拼接产生的情况不支持（条件分支保守全扫）；
- 源码以 UTF-8 文本接收，未支持二进制文件/预编译头；
- 对象缓存无 TTL 与容量淘汰，长期运行需外部清理任务（`data/objects` 可安全
  整目录删除，下次构建自动重建）；
- 单元内并发受 `BUILD_WORKERS` 限制；构建记录为 JSON 文件，未做数据库化与
  分页；库引用关系不做反向索引，删除/清理旧库构建后引用它的新应用构建会在
  提交构建时得到 `does not exist` 失败（原因明确、不产生脏产物）；
- 未做鉴权与配额，定位为受信网络内的内部 CI 组件；
- 应用链接固定为 `gcc 对象... 库.a... -o 程序`，暂不支持自定义链接参数；
  静态库归档固定 `ar rcs`，未做 LTO/Thin Archive 等选项；
- 公开头目录按目录整体物化，不做文件级最小复制；库之间若存在同名头，按
  `libraries` 引用顺序决定抢先关系。
