"""AC-02 static AST import-DAG and zero-WebView compliance gate for Wield.

Enforces the unidirectional three-package DAG and architecture boundaries across `packages/*/src`:
1. `wield-sdk`: Python standard library + `wield.sdk` only (zero third-party runtime deps).
2. `wield-gateway`: strictly zero GUI/WebView/Qt imports, strict `wield.*` whitelist
   (`wield.gateway` and `wield.sdk` only), and zero CUDA/heavy AI runtime imports in the
   control plane (outside `workers/`).
3. `wield-app`: strictly zero `wield.gateway` imports (unidirectional DAG), strictly zero
   WebView / GPL Qt imports, strictly zero direct local AI/CUDA runtime imports (Hard
   Redline #3), and zero horizontal cross-imports or wildcard `wield.tools` imports inside
   `wield.tools.<name>`.
"""

from __future__ import annotations

import ast
from collections import deque
from dataclasses import dataclass
import importlib.util
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]
STDLIB_MODULES: frozenset[str] = frozenset(sys.stdlib_module_names) | {"__future__"}

APP_FORBIDDEN_ROOTS: frozenset[str] = frozenset(
    {
        "pyqt6",
        "pyqt5",
        "pywebview",
        "webview",
        "webview2",
        "qfluentwidgets",
        "qframelesswindow",
        "pyside6_addons",
        "pyside6_webengine",
    }
)

APP_FORBIDDEN_SUBMODULE_SEGMENTS: frozenset[str] = frozenset(
    {
        "qtwebengine",
        "qtwebenginecore",
        "qtwebenginewidgets",
        "qtwebenginequick",
        "qtwebview",
        "webview2",
        "qtcharts",
        "qtgraphs",
        "qtdatavisualization",
        "qtvirtualkeyboard",
        "qtshadertools",
        "qtquicktimeline",
    }
)

GATEWAY_FORBIDDEN_GUI_ROOTS: frozenset[str] = APP_FORBIDDEN_ROOTS | frozenset(
    {
        "pyside6",
        "shiboken6",
        "shiboken2",
        "tkinter",
        "wx",
        "qtpy",
    }
)

LOCAL_AI_CUDA_ROOTS: frozenset[str] = frozenset(
    {
        "torch",
        "torchaudio",
        "torchvision",
        "onnxruntime",
        "ctranslate2",
        "rapidocr",
        "sherpa_onnx",
        "tensorflow",
        "jax",
        "llama_cpp",
    }
)

GATEWAY_CONTROL_PLANE_FORBIDDEN_AI_ROOTS: frozenset[str] = LOCAL_AI_CUDA_ROOTS | {"cv2"}

LIGHT_STARTUP_ENTRY_MODULES: tuple[str, ...] = (
    "wield.entrypoint",
    "wield.core.lifecycle",
)

LIGHT_STARTUP_FORBIDDEN_PREFIXES: tuple[str, ...] = (
    "wield.tools.subtitle_studio",
    "wield.tools",
    "wield.media.mpv_backend",
    "wield.media",
    "wield.workbench.app_shell",
    "wield.workbench",
    "PySide6",
    "shiboken6",
    "httpx",
    "fastapi",
    "uvicorn",
)


@dataclass(frozen=True, slots=True)
class ImportReference:
    """Resolved static import target extracted from Python source AST."""

    file: Path
    line: int
    target: str


@dataclass(frozen=True, slots=True)
class DagViolation:
    """Single import-DAG or forbidden-module compliance violation."""

    package: str
    file: str
    line: int
    target: str
    rule: str


def _module_name_for_file(src_root: Path, py_file: Path) -> str:
    rel = py_file.relative_to(src_root).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _resolve_relative_module(current_module: str, is_pkg_init: bool, level: int, module: str | None) -> str:
    pkg_parts = current_module.split(".") if current_module else []
    if not is_pkg_init and pkg_parts:
        pkg_parts = pkg_parts[:-1]
    ascend = level - 1
    if ascend > 0:
        pkg_parts = pkg_parts[:-ascend] if ascend <= len(pkg_parts) else []
    if module:
        pkg_parts.extend(module.split("."))
    return ".".join(part for part in pkg_parts if part)


def _extract_str_arg(call: ast.Call, position: int, kw_name: str) -> str | None:
    if len(call.args) > position:
        node = call.args[position]
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
    for kw in call.keywords:
        if kw.arg == kw_name and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
            return kw.value.value
    return None


def _resolve_dynamic_target(raw_name: str, package: str | None, current_package: str) -> str:
    if not raw_name.startswith("."):
        return raw_name
    effective_pkg = package if package is not None else current_package
    if not effective_pkg:
        return raw_name
    try:
        return importlib.util.resolve_name(raw_name, effective_pkg)
    except (ImportError, ValueError):
        return raw_name


def extract_imports(src_root: Path, py_file: Path) -> list[ImportReference]:
    """Extract all static imports (including resolved relative, star, and literal dynamic imports)."""
    source = py_file.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(py_file))
    current_module = _module_name_for_file(src_root, py_file)
    is_pkg_init = py_file.name == "__init__.py"
    current_package = current_module if is_pkg_init else current_module.rpartition(".")[0]

    # Collect aliases for `importlib`, `importlib.import_module`, and `__import__`.
    importlib_aliases: set[str] = {"importlib"}
    import_module_aliases: set[str] = set()
    builtin_import_aliases: set[str] = {"__import__"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "importlib":
                    importlib_aliases.add(alias.asname or "importlib")
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module == "importlib":
                for alias in node.names:
                    if alias.name == "import_module":
                        import_module_aliases.add(alias.asname or "import_module")
            elif node.level == 0 and node.module == "builtins":
                for alias in node.names:
                    if alias.name == "__import__":
                        builtin_import_aliases.add(alias.asname or "__import__")

    refs: list[ImportReference] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                refs.append(ImportReference(py_file, node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                base = _resolve_relative_module(current_module, is_pkg_init, node.level, node.module)
            else:
                base = node.module or ""
            if base:
                refs.append(ImportReference(py_file, node.lineno, base))
            for alias in node.names:
                if alias.name == "*":
                    if base:
                        refs.append(ImportReference(py_file, node.lineno, f"{base}.*"))
                    continue
                combined = f"{base}.{alias.name}" if base else alias.name
                refs.append(ImportReference(py_file, node.lineno, combined))
        elif isinstance(node, ast.Call):
            func = node.func
            is_import_module_call = (isinstance(func, ast.Name) and func.id in import_module_aliases) or (
                isinstance(func, ast.Attribute)
                and func.attr == "import_module"
                and (not isinstance(func.value, ast.Name) or func.value.id in importlib_aliases)
            )
            is_dunder_import = (isinstance(func, ast.Name) and func.id in builtin_import_aliases) or (
                isinstance(func, ast.Attribute) and func.attr == "__import__"
            )

            if is_import_module_call:
                raw_name = _extract_str_arg(node, 0, "name")
                if raw_name:
                    raw_pkg = _extract_str_arg(node, 1, "package")
                    resolved = _resolve_dynamic_target(raw_name, raw_pkg, current_package)
                    refs.append(ImportReference(py_file, node.lineno, resolved))
            elif is_dunder_import:
                raw_name = _extract_str_arg(node, 0, "name")
                if raw_name:
                    refs.append(ImportReference(py_file, node.lineno, raw_name))

    return refs


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def extract_top_level_imports(src_root: Path, py_file: Path) -> list[ImportReference]:
    """Extract only eager module-import-time imports (excluding function/class bodies & TYPE_CHECKING)."""
    source = py_file.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(py_file))
    current_module = _module_name_for_file(src_root, py_file)
    is_pkg_init = py_file.name == "__init__.py"
    current_package = current_module if is_pkg_init else current_module.rpartition(".")[0]

    importlib_aliases: set[str] = {"importlib"}
    import_module_aliases: set[str] = set()
    builtin_import_aliases: set[str] = {"__import__"}
    refs: list[ImportReference] = []

    def _visit_expr_calls(node: ast.AST) -> None:
        for child in ast.walk(node):
            if not isinstance(child, ast.Call):
                continue
            func = child.func
            is_import_module_call = (isinstance(func, ast.Name) and func.id in import_module_aliases) or (
                isinstance(func, ast.Attribute)
                and func.attr == "import_module"
                and (not isinstance(func.value, ast.Name) or func.value.id in importlib_aliases)
            )
            is_dunder_import = (isinstance(func, ast.Name) and func.id in builtin_import_aliases) or (
                isinstance(func, ast.Attribute) and func.attr == "__import__"
            )
            if is_import_module_call:
                raw_name = _extract_str_arg(child, 0, "name")
                if raw_name:
                    raw_pkg = _extract_str_arg(child, 1, "package")
                    resolved = _resolve_dynamic_target(raw_name, raw_pkg, current_package)
                    refs.append(ImportReference(py_file, child.lineno, resolved))
            elif is_dunder_import:
                raw_name = _extract_str_arg(child, 0, "name")
                if raw_name:
                    refs.append(ImportReference(py_file, child.lineno, raw_name))

    def _visit_stmts(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    if alias.name == "importlib":
                        importlib_aliases.add(alias.asname or "importlib")
                    refs.append(ImportReference(py_file, stmt.lineno, alias.name))
            elif isinstance(stmt, ast.ImportFrom):
                if stmt.level == 0 and stmt.module == "importlib":
                    for alias in stmt.names:
                        if alias.name == "import_module":
                            import_module_aliases.add(alias.asname or "import_module")
                elif stmt.level == 0 and stmt.module == "builtins":
                    for alias in stmt.names:
                        if alias.name == "__import__":
                            builtin_import_aliases.add(alias.asname or "__import__")
                if stmt.level > 0:
                    base = _resolve_relative_module(current_module, is_pkg_init, stmt.level, stmt.module)
                else:
                    base = stmt.module or ""
                if base:
                    refs.append(ImportReference(py_file, stmt.lineno, base))
                for alias in stmt.names:
                    if alias.name == "*":
                        if base:
                            refs.append(ImportReference(py_file, stmt.lineno, f"{base}.*"))
                        continue
                    combined = f"{base}.{alias.name}" if base else alias.name
                    refs.append(ImportReference(py_file, stmt.lineno, combined))
            elif isinstance(stmt, ast.If):
                if _is_type_checking_guard(stmt.test):
                    _visit_stmts(stmt.orelse)
                else:
                    _visit_stmts(stmt.body)
                    _visit_stmts(stmt.orelse)
            elif isinstance(stmt, ast.Try):
                _visit_stmts(stmt.body)
                for handler in stmt.handlers:
                    _visit_stmts(handler.body)
                _visit_stmts(stmt.orelse)
                _visit_stmts(stmt.finalbody)
            elif isinstance(stmt, ast.With):
                _visit_stmts(stmt.body)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                # Lazy function/method imports are intentionally excluded from eager startup closure.
                continue
            else:
                _visit_expr_calls(stmt)

    _visit_stmts(tree.body)
    return refs


def scan_light_startup_closure(
    packages_root: Path,
    *,
    entry_modules: tuple[str, ...] = LIGHT_STARTUP_ENTRY_MODULES,
    forbidden_prefixes: tuple[str, ...] = LIGHT_STARTUP_FORBIDDEN_PREFIXES,
) -> list[DagViolation]:
    """Verify eager top-level transitive imports from tray/CLI entrypoints never load heavy modules."""
    module_index: dict[str, tuple[str, Path, Path]] = {}
    for pkg_name in ("wield-app", "wield-sdk"):
        src_root = packages_root / pkg_name / "src"
        if not src_root.is_dir():
            continue
        for py_file in sorted(src_root.rglob("*.py")):
            mod_name = _module_name_for_file(src_root, py_file)
            if mod_name:
                module_index[mod_name] = (pkg_name, src_root, py_file)

    violations: list[DagViolation] = []
    visited: set[str] = set()
    queue: deque[tuple[str, tuple[str, ...]]] = deque()
    for entry in entry_modules:
        if entry in module_index:
            visited.add(entry)
            queue.append((entry, (entry,)))

    while queue:
        mod_name, chain = queue.popleft()
        pkg_name, src_root, py_file = module_index[mod_name]
        rel_file = py_file.relative_to(packages_root).as_posix()

        for ref in extract_top_level_imports(src_root, py_file):
            target = ref.target
            matched_forbidden = next(
                (pref for pref in forbidden_prefixes if _matches_prefix(target, pref)),
                None,
            )
            if matched_forbidden is not None:
                violations.append(
                    DagViolation(
                        package=pkg_name,
                        file=rel_file,
                        line=ref.line,
                        target=target,
                        rule=(
                            f"light-startup closure ({' -> '.join(chain)}) must not eagerly import "
                            f"heavy module {matched_forbidden}"
                        ),
                    )
                )
                continue

            # Walk transitive internal package modules (e.g. `from wield.core.paths import resolve_paths`)
            candidates = [target]
            if "." in target:
                candidates.append(target.rpartition(".")[0])
            for cand in candidates:
                if cand in module_index and cand not in visited:
                    visited.add(cand)
                    queue.append((cand, (*chain, cand)))
                    break

    return violations


def _matches_prefix(target: str, prefix: str) -> bool:
    return target == prefix or target.startswith(f"{prefix}.")


def _owner_tool_name(src_root: Path, py_file: Path) -> str | None:
    rel_parts = py_file.relative_to(src_root).parts
    if len(rel_parts) >= 3 and rel_parts[0] == "wield" and rel_parts[1] == "tools":
        third = rel_parts[2]
        if third == "__init__.py":
            return None
        return Path(third).stem if len(rel_parts) == 3 else third
    return None


def scan_packages_import_dag(packages_root: Path) -> list[DagViolation]:
    """Scan `packages/{wield-sdk,wield-gateway,wield-app}/src` and return all DAG violations."""
    violations: list[DagViolation] = []
    package_names = ("wield-sdk", "wield-gateway", "wield-app")

    for pkg_name in package_names:
        src_root = packages_root / pkg_name / "src"
        if not src_root.is_dir():
            continue

        for py_file in sorted(src_root.rglob("*.py")):
            rel_file = py_file.relative_to(packages_root).as_posix()
            rel_parts = py_file.relative_to(src_root).parts
            in_workers = "workers" in rel_parts[:-1]
            owner_tool = _owner_tool_name(src_root, py_file)

            for ref in extract_imports(src_root, py_file):
                target = ref.target
                segments = [seg for seg in target.split(".") if seg]
                if not segments:
                    continue
                root_mod = segments[0]
                root_lower = root_mod.lower()
                lower_segments = {seg.lower() for seg in segments}

                if pkg_name == "wield-sdk":
                    is_stdlib = root_mod in STDLIB_MODULES
                    is_own_sdk = target == "wield" or _matches_prefix(target, "wield.sdk")
                    if not (is_stdlib or is_own_sdk):
                        violations.append(
                            DagViolation(
                                package=pkg_name,
                                file=rel_file,
                                line=ref.line,
                                target=target,
                                rule="wield-sdk may import only Python stdlib and wield.sdk",
                            )
                        )

                elif pkg_name == "wield-gateway":
                    if root_lower in GATEWAY_FORBIDDEN_GUI_ROOTS or (lower_segments & APP_FORBIDDEN_SUBMODULE_SEGMENTS):
                        violations.append(
                            DagViolation(
                                package=pkg_name,
                                file=rel_file,
                                line=ref.line,
                                target=target,
                                rule="wield-gateway must never import GUI/WebView/Qt toolkits",
                            )
                        )
                    elif root_mod == "wield" and not (
                        target == "wield"
                        or _matches_prefix(target, "wield.gateway")
                        or _matches_prefix(target, "wield.sdk")
                    ):
                        violations.append(
                            DagViolation(
                                package=pkg_name,
                                file=rel_file,
                                line=ref.line,
                                target=target,
                                rule="wield-gateway may only import wield.gateway and wield.sdk within wield.*",
                            )
                        )
                    elif not in_workers and root_lower in GATEWAY_CONTROL_PLANE_FORBIDDEN_AI_ROOTS:
                        violations.append(
                            DagViolation(
                                package=pkg_name,
                                file=rel_file,
                                line=ref.line,
                                target=target,
                                rule="wield-gateway control plane must never import CUDA/heavy AI runtimes",
                            )
                        )

                elif pkg_name == "wield-app":
                    if _matches_prefix(target, "wield.gateway"):
                        violations.append(
                            DagViolation(
                                package=pkg_name,
                                file=rel_file,
                                line=ref.line,
                                target=target,
                                rule="wield-app must never import wield.gateway (strict unidirectional DAG)",
                            )
                        )
                    elif root_lower in APP_FORBIDDEN_ROOTS or (lower_segments & APP_FORBIDDEN_SUBMODULE_SEGMENTS):
                        violations.append(
                            DagViolation(
                                package=pkg_name,
                                file=rel_file,
                                line=ref.line,
                                target=target,
                                rule="wield-app forbids WebView and GPL Qt modules",
                            )
                        )
                    elif root_lower in LOCAL_AI_CUDA_ROOTS:
                        violations.append(
                            DagViolation(
                                package=pkg_name,
                                file=rel_file,
                                line=ref.line,
                                target=target,
                                rule="wield-app must never privately import local AI/CUDA runtimes (Hard Redline #3)",
                            )
                        )
                    elif owner_tool is not None and _matches_prefix(target, "wield.tools") and len(segments) >= 3:
                        imported_tool = segments[2]
                        if imported_tool == "*":
                            violations.append(
                                DagViolation(
                                    package=pkg_name,
                                    file=rel_file,
                                    line=ref.line,
                                    target=target,
                                    rule=f"wield.tools.{owner_tool} must not wildcard-import wield.tools",
                                )
                            )
                        elif imported_tool != owner_tool:
                            violations.append(
                                DagViolation(
                                    package=pkg_name,
                                    file=rel_file,
                                    line=ref.line,
                                    target=target,
                                    rule=(
                                        f"wield.tools.{owner_tool} must not directly import sibling "
                                        f"tool wield.tools.{imported_tool}"
                                    ),
                                )
                            )

    return violations


def _write(base: Path, rel: str, content: str) -> None:
    target = base / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8", newline="\n")


def test_live_repository_obeys_three_package_import_dag() -> None:
    packages_root = REPO_ROOT / "packages"
    assert (packages_root / "wield-sdk" / "src").is_dir()
    assert (packages_root / "wield-gateway" / "src").is_dir()
    assert (packages_root / "wield-app" / "src").is_dir()

    violations = scan_packages_import_dag(packages_root)
    assert violations == [], f"Import DAG violations detected: {violations}"


def test_negative_sdk_rejects_third_party_and_gateway_imports(tmp_path: Path) -> None:
    _write(tmp_path, "wield-sdk/src/wield/sdk/bad_dep.py", "import pydantic\nfrom wield.gateway import app\n")
    violations = scan_packages_import_dag(tmp_path)
    targets = {v.target for v in violations}
    assert "pydantic" in targets
    assert "wield.gateway" in targets


def test_negative_gateway_whitelist_gui_webview_and_control_plane_ai(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "wield-gateway/src/wield/gateway/bad_ctrl.py",
        (
            "import PySide6\n"
            "import webview2\n"
            "import pyside6_webengine\n"
            "import torch\n"
            "import onnxruntime\n"
            "from wield.core import paths\n"
            "import wield.future_app_mod\n"
        ),
    )
    _write(
        tmp_path,
        "wield-gateway/src/wield/gateway/workers/ocr_worker.py",
        "import onnxruntime\nimport ctranslate2\nfrom wield.sdk import manifest\n",
    )
    violations = scan_packages_import_dag(tmp_path)
    bad_files = {v.file for v in violations}
    targets = {v.target for v in violations}
    assert bad_files == {"wield-gateway/src/wield/gateway/bad_ctrl.py"}
    assert {
        "PySide6",
        "webview2",
        "pyside6_webengine",
        "torch",
        "onnxruntime",
        "wield.core",
        "wield.future_app_mod",
    }.issubset(targets)


def test_negative_app_rejects_gateway_webview_gpl_qt_local_ai_dynamic_and_cross_tool(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "wield-app/src/wield/core/bad_app.py",
        (
            "from importlib import import_module\n"
            "import importlib as il\n"
            "from wield import gateway\n"
            "from PySide6 import QtWebEngineWidgets, QtCharts\n"
            "import pywebview\n"
            "import PyQt6\n"
            "import torch\n"
            "import onnxruntime\n"
            "import rapidocr\n"
            "import_module('wield.gateway.app')\n"
            "import_module(name='wield.gateway.config')\n"
            "il.import_module('.gateway', package='wield')\n"
        ),
    )
    _write(
        tmp_path,
        "wield-app/src/wield/tools/snap_pin/panel.py",
        (
            "from wield.tools.media_forge import runner\n"
            "from ..subtitle_studio import model\n"
            "from wield.tools import *\n"
            "from importlib import import_module as im\n"
            "im('..batch_ocr', package='wield.tools.snap_pin')\n"
        ),
    )
    _write(
        tmp_path,
        "wield-app/src/wield/tools/snap_pin/helper.py",
        "from . import panel\nfrom wield.sdk import manifest\n",
    )
    violations = scan_packages_import_dag(tmp_path)
    targets = {v.target for v in violations}
    assert {
        "wield.gateway",
        "wield.gateway.app",
        "wield.gateway.config",
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtCharts",
        "pywebview",
        "PyQt6",
        "torch",
        "onnxruntime",
        "rapidocr",
        "wield.tools.media_forge",
        "wield.tools.subtitle_studio",
        "wield.tools.*",
        "wield.tools.batch_ocr",
    }.issubset(targets)
    assert all("helper.py" not in v.file for v in violations)


def test_live_light_startup_closure_never_eagerly_imports_heavy_modules() -> None:
    packages_root = REPO_ROOT / "packages"
    violations = scan_light_startup_closure(packages_root)
    assert violations == [], f"Light-startup closure violations detected: {violations}"


def test_negative_light_startup_closure_catches_direct_and_transitive_heavy_imports(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "wield-app/src/wield/entrypoint.py",
        "from wield.core.lifecycle import run_gui_app\n",
    )
    _write(
        tmp_path,
        "wield-app/src/wield/core/lifecycle.py",
        (
            "from wield.core.helper import boot\n"
            "def lazy_open_studio():\n"
            "    from wield.tools.subtitle_studio import panel\n"
            "    return panel\n"
        ),
    )
    _write(
        tmp_path,
        "wield-app/src/wield/core/helper.py",
        (
            "from wield.tools.subtitle_studio import controller\n"
            "from wield.media.mpv_backend import MpvSubprocessPlayer\n"
            "def boot():\n"
            "    return (controller, MpvSubprocessPlayer)\n"
        ),
    )
    violations = scan_light_startup_closure(tmp_path)
    targets = {v.target for v in violations}
    assert "wield.tools.subtitle_studio" in targets
    assert "wield.media.mpv_backend" in targets
    # Lazy function-scoped import in lifecycle.py must NOT trigger an eager violation
    assert all("lifecycle.py" not in v.file for v in violations)
    assert all("wield.core.lifecycle -> wield.core.helper" in v.rule for v in violations)

    # Tracing solely from wield.entrypoint reports the full transitive chain
    entry_violations = scan_light_startup_closure(tmp_path, entry_modules=("wield.entrypoint",))
    assert any("wield.entrypoint -> wield.core.lifecycle -> wield.core.helper" in v.rule for v in entry_violations)
