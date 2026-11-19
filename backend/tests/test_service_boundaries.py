"""服务边界自检：目录、依赖表、运行时 import 链三处必须同时成立。

三镜像拆分的收益全部押在一句话上——chunk 不装 pymilvus、vector 不装解析族、api 两样都不装。
这句话以前只写在注释里，而注释挡不住顺手加的一行顶层 import：它只会让某个镜像凭空变大，
崩之前不发任何信号。本文件把它升级成断言，四组各查一层：

1. 静态：三个服务目录互不 import（跨服务只走 HTTP），common 不 import 任何服务包；
2. 归属：三份 requirements.txt 的在/不在与部署手册那张归属表一致；
3. 运行时：子进程只加载一个入口，sys.modules 里不得出现对端的重依赖；
4. 一致：三份 Dockerfile 的 SERVICE_ROLE、compose 的 dockerfile 路径、入口脚本的 case 分支
   与端口一一对应（只改其中一份是最典型的漂移）。

约定同既有测试：不用 pytest-asyncio；不依赖被测服务真的连库。
运行（在 backend 目录）：
    python -m pytest tests/test_service_boundaries.py -v
"""
from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]

# 角色 → (服务包目录, 端口, compose 服务名)
SERVICES: dict[str, tuple[str, int, str]] = {
    "api": ("api_service", 8000, "backend"),
    "chunk": ("chunk_service", 8001, "chunk-svc"),
    "vector": ("vector_service", 8002, "vector-svc"),
}
PKGS = tuple(pkg for pkg, _, _ in SERVICES.values())

# 解析族：只随 chunk 镜像。左边是 pip 包名，右边是它落到 sys.modules 的顶层名（两者不同名）
PARSER_DISTS = {
    "python-docx": ("docx",),
    "python-pptx": ("pptx",),
    "openpyxl": ("openpyxl",),
    "pymupdf4llm": ("pymupdf4llm", "pymupdf", "fitz"),
    "rapidocr": ("rapidocr", "cv2"),
}
PARSER_MODULES = tuple(sorted({m for names in PARSER_DISTS.values() for m in names}))


# ==================== 1. 静态：目录之间不得 import ====================
def _local_imports(pkg: str) -> dict[str, set[str]]:
    """收集某服务包（含其全部子模块）import 到的本地包名 → 出现该 import 的文件。

    相对 import（level > 0）天然落在包内，不看；标准库与第三方也不看。
    """
    hits: dict[str, set[str]] = {name: set() for name in (*PKGS, "common")}
    for path in sorted((BACKEND / pkg).rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            root = None
            if isinstance(node, ast.Import):
                roots = {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                if node.level:  # 包内相对 import
                    continue
                roots = {node.module.split(".")[0]} if node.module else set()
            else:
                continue
            for root in roots & set(hits):
                hits[root].add(str(path.relative_to(BACKEND)))
    return hits


@pytest.mark.parametrize("pkg", PKGS)
def test_service_packages_do_not_import_each_other(pkg: str):
    """跨服务只准走 HTTP：任何一个服务包 import 另两个服务包都是把边界拆了。

    真 import 了会怎样：那个包的顶层依赖顺着 import 链爬进本进程，镜像归属立刻作废
    （chunk 拖进 pymilvus 等于拆分收益归零），而单镜像时代这甚至不会报错。
    """
    offenders = {
        other: files
        for other, files in _local_imports(pkg).items()
        if other in PKGS and other != pkg and files
    }
    assert not offenders, f"{pkg} 跨服务 import：{offenders}"


def test_common_does_not_import_any_service_package():
    """共享层反向依赖服务包 = 契约层失效：三个镜像都会被迫背上那一半实现。"""
    offenders = {
        pkg: files for pkg, files in _local_imports("common").items() if pkg in PKGS and files
    }
    assert not offenders, f"common 反向 import 服务包：{offenders}"


def test_ingest_contract_top_level_imports_stay_light():
    """契约是三方共用的词汇表：顶层只准 stdlib + sqlalchemy + common，不碰解析库与 pymilvus。

    实现侧的 import 一律留在函数内（委托的延迟 import 同时也是测试的 monkeypatch 缝）。
    """
    src = (BACKEND / "common/core/ingest_contract.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    roots: set[str] = set()
    for node in tree.body:  # 只看顶层：函数体内的延迟 import 不在此列
        if isinstance(node, ast.Import):
            roots |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            roots.add(node.module.split(".")[0])
    allowed = {
        "__future__", "sqlalchemy", "common", "typing", "dataclasses", "enum",
        "hashlib", "abc", "logging",
    }
    assert roots <= allowed, f"契约顶层出现计划外依赖：{roots - allowed}"
    assert not roots & set(PARSER_MODULES) and "pymilvus" not in roots


@pytest.mark.parametrize("rel", [
    "common/services/__init__.py",
    "common/schemas/__init__.py",
    "common/repositories/__init__.py",
])
def test_shared_packages_have_no_aggregate_imports(rel: str):
    """共享子包的 __init__ 只留 docstring：里面每一条顶层 import 都被三个镜像同时背上。

    曾经的 services/__init__ 拉 auth_service、schemas/__init__ 拉 EmailStr 就是两条现成的
    泄漏边。唯一例外是 common/models/__init__.py——alembic 的 env.py 靠它注册 metadata。
    """
    tree = ast.parse((BACKEND / rel).read_text(encoding="utf-8"), filename=rel)
    imports = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
    assert not imports, f"{rel} 又长回聚合 import 了： {len(imports)} 条"


# ==================== 2. 依赖归属：三份 requirements ====================
def _requirement_names(pkg: str) -> dict[str, str]:
    """解析 <pkg>/requirements.txt → {基础包名: 原样条目}（去掉 extras 与环境标记注释）。"""
    out: dict[str, str] = {}
    for raw in (BACKEND / pkg / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-r"):
            continue
        name = re.split(r"[\[<>=!~; ]", line, maxsplit=1)[0].strip().lower().replace("_", "-")
        out[name] = line
    return out


@pytest.fixture(scope="module")
def reqs() -> dict[str, dict[str, str]]:
    return {pkg: _requirement_names(pkg) for pkg in PKGS}


COMMON_BASE = {
    "fastapi", "uvicorn", "sqlalchemy", "aiomysql", "pydantic-settings", "httpx",
}


def test_every_image_has_the_asgi_and_db_baseline(reqs):
    """三份都要跑 ASGI、读写 MySQL、发服务间 HTTP——少一份就是构建出来起不来。"""
    for pkg, table in reqs.items():
        missing = COMMON_BASE - set(table)
        assert not missing, f"{pkg}/requirements.txt 缺基线依赖：{missing}"


def test_parser_family_only_in_chunk(reqs):
    """解析族只随 chunk：vector 只读库里已落库的切片行，api 连一个字节原文件都不碰。"""
    for dist in PARSER_DISTS:
        assert dist in reqs["chunk_service"], f"chunk 缺解析依赖 {dist}"
        for pkg in ("api_service", "vector_service"):
            assert dist not in reqs[pkg], f"{pkg} 装了 {dist}（解析族泄漏）"


def test_pymilvus_only_in_vector(reqs):
    """Milvus 出口只在 vector：api 的删向量动作转调 HTTP，chunk 根本不碰向量层。"""
    assert "pymilvus" in reqs["vector_service"]
    assert "pymilvus" not in reqs["api_service"]
    assert "pymilvus" not in reqs["chunk_service"]


def test_credentials_only_where_they_are_used(reqs):
    """凭据依赖按用途分流：令牌与密码哈希只属 api；Fernet 解密密钥 api 与 vector 都要。"""
    for dist in ("pyjwt", "argon2-cffi", "email-validator", "alembic"):
        assert dist in reqs["api_service"], f"api 缺 {dist}"
        for pkg in ("chunk_service", "vector_service"):
            assert dist not in reqs[pkg], f"{pkg} 装了 {dist}"
    assert "cryptography" in reqs["api_service"]
    assert "cryptography" in reqs["vector_service"], "vector 解不开嵌入端点的 api_key 密文"
    assert "cryptography" not in reqs["chunk_service"], "chunk 不读任何密文"


def test_internal_images_use_plain_fastapi(reqs):
    """chunk / vector 用不带 extras 的 fastapi：fastapi[standard] 会把 python-multipart 与
    email-validator（连同表单/邮箱校验那套）拖进两个只需要 JSON 的内部服务。"""
    assert reqs["api_service"]["fastapi"].startswith("fastapi[")
    for pkg in ("chunk_service", "vector_service"):
        assert reqs[pkg]["fastapi"].startswith("fastapi>=") or "[" not in reqs[pkg]["fastapi"], (
            f"{pkg} 的 fastapi 带了 extras：{reqs[pkg]['fastapi']}"
        )


def test_dev_requirements_aggregate_the_three(reqs):
    """requirements-dev.txt 一把装全三份 + pytest：本机与 CI 共用同一套依赖事实。"""
    text = (BACKEND / "requirements-dev.txt").read_text(encoding="utf-8")
    for pkg in PKGS:
        assert f"-r {pkg}/requirements.txt" in text, f"dev 表没有 -r {pkg}"
    assert re.search(r"^pytest", text, re.MULTILINE)
    # 单一事实来源：合并后的运行时表已退役，留着它就会有人继续往错的地方加依赖
    assert not (BACKEND / "requirements.txt").exists()


# ==================== 3. 运行时：三个入口各自独立可加载 ====================
_PROBE = """
import importlib, json, os, sys
sys.path.insert(0, os.getcwd())
entry, extra = sys.argv[1], sys.argv[2:]
importlib.import_module(entry)
for name in extra:
    importlib.import_module(name)
tops = set()
for name in list(sys.modules):
    root = name.split(".")[0]
    if root in sys.stdlib_module_names or root.startswith("_"):
        continue
    tops.add(root)
print(json.dumps(sorted(tops)))
"""


def _loaded_tops(entry: str, *extra: str) -> set[str]:
    """干净子进程里只加载一个服务的入口（+ 它的装配模块），回它的第三方顶层模块名。

    必须换进程：同进程里前一个用例已经把对端依赖装进 sys.modules，断言就恒假了。
    """
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE, entry, *extra],
        cwd=BACKEND,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"加载 {entry} 失败：{proc.stderr[-800:]}"
    return set(json.loads(proc.stdout.strip().splitlines()[-1]))


# 加载入口后再把装配模块拽进来：延迟 import 的那半（解析器注册表 / Milvus 索引器）
# 才是真正的重依赖所在，只 import ASGI 入口测不到它。
ASSEMBLY = {
    "api_service": ("api_service.routes", "api_service.services.kb_service", "api_service.tasks"),
    "chunk_service": ("chunk_service.parsers", "chunk_service.splitters", "chunk_service.processor"),
    "vector_service": ("vector_service.embedding", "vector_service.indexer", "vector_service.processor"),
}


def test_api_entry_loads_without_ingest_heavy_deps():
    tops = _loaded_tops("api_service.main", *ASSEMBLY["api_service"])
    foreign = (tops & set(PARSER_MODULES)) | (tops & {"pymilvus"})
    assert not foreign, f"api 进程把摄取重依赖拖进了 import 链：{sorted(foreign)}"


def test_chunk_entry_loads_without_vector_and_credentials():
    tops = _loaded_tops("chunk_service.main", *ASSEMBLY["chunk_service"])
    foreign = tops & {"pymilvus", "jwt", "argon2", "cryptography", "alembic"}
    assert not foreign, f"chunk 进程拖进了向量/凭据依赖：{sorted(foreign)}"


def test_vector_entry_loads_without_parsers_and_credentials():
    tops = _loaded_tops("vector_service.main", *ASSEMBLY["vector_service"])
    foreign = (tops & set(PARSER_MODULES)) | (tops & {"jwt", "argon2"})
    assert not foreign, f"vector 进程拖进了解析/凭据依赖：{sorted(foreign)}"


# ==================== 4. 部署面一致性 ====================
COMPOSE = BACKEND.parent / "docker-compose.yml"
ENTRYPOINT = BACKEND / "docker-entrypoint.sh"


@pytest.mark.parametrize("role,pkg", [(r, p) for r, (p, _, _) in SERVICES.items()])
def test_dockerfile_builds_exactly_one_service(role: str, pkg: str):
    """每份 Dockerfile 只装本服务依赖、只 COPY 本服务 + common；角色与端口固化在镜像里。"""
    text = (BACKEND / pkg / "Dockerfile").read_text(encoding="utf-8")
    assert f"ENV SERVICE_ROLE={role}" in text, f"{pkg}/Dockerfile 没固化 SERVICE_ROLE"
    assert f"EXPOSE {SERVICES[role][1]}" in text
    assert f"COPY {pkg}/requirements.txt" in text
    assert f"RUN pip install -r {pkg}/requirements.txt" in text
    assert "COPY common/ ./common/" in text
    for other, _, _ in SERVICES.values():
        if other != pkg:
            assert f"COPY {other}/" not in text, f"{pkg} 镜像拷了 {other}/"
    # alembic 只随 api：三进程同时 upgrade head 会互踩 alembic_version（无跨进程锁）
    assert ("COPY alembic" in text) == (role == "api"), f"{pkg} 的 alembic 归属不对"
    # COPY 白名单里的路径必须真实存在：写错了要到构建阶段才报，而那时已经浪费一次完整构建
    for src in re.findall(r"^COPY (?:--\S+ )?(\S+)\s", text, re.MULTILINE):
        if src.endswith("/"):
            assert (BACKEND / src.rstrip("/")).is_dir(), f"{pkg}/Dockerfile COPY 了不存在的目录 {src}"
        else:
            assert (BACKEND / src).is_file(), f"{pkg}/Dockerfile COPY 了不存在的文件 {src}"


def test_compose_points_each_service_at_its_own_dockerfile():
    """compose 三个服务 ↔ 三份 Dockerfile 一一对应；SERVICE_ROLE 不再由 compose 注入。"""
    text = COMPOSE.read_text(encoding="utf-8")
    assert not re.search(r"^\s+SERVICE_ROLE:", text, re.MULTILINE), (
        "compose 仍在注入 SERVICE_ROLE（已固化进镜像，两处会漂移）"
    )
    for role, (pkg, _, compose_name) in SERVICES.items():
        block = re.search(
            rf"^  {re.escape(compose_name)}:\n(.*?)(?=^  \S|^networks:)", text, re.MULTILINE | re.DOTALL
        )
        assert block, f"compose 里找不到服务 {compose_name}"
        body = block.group(1)
        assert f"dockerfile: ./{pkg}/Dockerfile" in body, f"{compose_name} 指错 Dockerfile"
        assert f"image: asr/{role}:local" in body, f"{compose_name} 缺 image: asr/{role}:local"


def test_entrypoint_covers_exactly_the_three_roles():
    """入口的 case 分支必须与三个包、三个端口、三份 Dockerfile 同时对齐。"""
    text = ENTRYPOINT.read_text(encoding="utf-8")
    for role, (pkg, port, _) in SERVICES.items():
        assert re.search(rf'\b{role}\)\n\s+APP_MODULE="{re.escape(pkg)}\.main:app"', text), (
            f"入口里 {role} 角色没指向 {pkg}.main:app"
        )
        assert re.search(rf'{re.escape(pkg)}\.main:app"\n\s+DEFAULT_PORT={port}', text), (
            f"入口里 {role} 的默认端口不是 {port}"
        )
    # 迁移只归 api，且以文件存在为准：错配的角色也只会跳过而不是崩在 alembic: not found
    assert '[[ "$ROLE" == "api" && -f "alembic.ini" ]]' in text


def test_repo_root_no_longer_has_app_package():
    """重排的验收线：旧的 backend/app 单包必须彻底消失，不留半迁移状态。"""
    assert not (BACKEND / "app").exists(), "backend/app 还在，目录重排没做完"
