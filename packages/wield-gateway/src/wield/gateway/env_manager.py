"""Isolated component venv manager (`envs/asr-*`) with `<1ms` atomic `pyvenv.cfg` self-heal.

Architecture rules:
- Manages isolated Python 3.12 worker environments (`envs/asr-cpu`, `envs/asr-cuda`, `envs/asr-torch-cuda`) via `uv`.
- Strictly blocks forbidden GPL/contaminated packages (`av`, `faster-whisper`, `qwen-asr`, `soynlp`, mixed ORT, etc.).
- Default PyPI installs connect directly to official sources (zero preset domestic mirrors).
- PyTorch CUDA environments MUST use `uv --torch-backend` (never `--extra-index-url` for PyTorch).
- Atomically self-heals `pyvenv.cfg` `home` before launching workers so portable / moved dirs work.
- Always launches isolated workers with `python.exe -I -X utf8`, `PYTHONUTF8=1`,
  `PYTHONNOUSERSITE=1`, stripped `PYTHONPATH`/`PYTHONHOME`, and `CREATE_NO_WINDOW`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import urlparse
import uuid

from wield.gateway.config import OfflinePrivacyBlockedError

_PYVENV_KV_RE = re.compile(r"^([A-Za-z0-9_.-]+)\s*=\s*(.*)$")
_ENV_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_PKG_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")

# Hard license & conflict blacklist for isolated ASR environments.
FORBIDDEN_ASR_ENV_PACKAGES: frozenset[str] = frozenset(
    {
        "av",
        "pyav",
        "faster-whisper",
        "pymupdf",
        "fitz",
        "pymupdf4llm",
        "translators",
        "pyqt6",
        "pyqt5",
        "pyside6",
        "pyside6-essentials",
        "pyside6-addons",
        "pyside6-webengine",
        "pyside6-fluent-widgets",
        "litellm",
        "llama-cpp-python",
        "soundcard",
        "modelscope",
        "qwen-asr",
        "soynlp",
        "qwen-omni-utils",
        "librosa",
        "soundfile",
        "soxr",
    }
)

FORBIDDEN_ENV_PACKAGES: frozenset[str] = FORBIDDEN_ASR_ENV_PACKAGES


@dataclass(frozen=True, slots=True)
class ComponentEnvSpec:
    """Declarative specification for an isolated L1 compute worker virtual environment."""

    env_name: str
    packages: tuple[str, ...]
    forbidden_packages: frozenset[str] = frozenset()
    python_version: str = "3.12"
    description: str = ""
    torch_backend: str | None = None


def build_asr_torch_cuda_env_spec(*, torch_backend: str = "auto") -> ComponentEnvSpec:
    """Build the curated isolated PyTorch CUDA spec for `envs/asr-torch-cuda` (`Qwen3-ASR-1.7B-hf`)."""
    cleaned_backend = torch_backend.strip() or "auto"
    return ComponentEnvSpec(
        env_name="asr-torch-cuda",
        packages=(
            "torch>=2.6",
            "transformers>=5.13.0",
            "accelerate>=1.1.0",
            "safetensors>=0.8.0",
            "sherpa-onnx>=2.0.3",
            "numpy>=2.0",
        ),
        forbidden_packages=frozenset({"onnxruntime-gpu", "onnxruntime-directml"}),
        python_version="3.12",
        description=(
            "Isolated PyTorch CUDA ASR environment (transformers>=5.13.0 + Qwen3-ASR-1.7B-hf + "
            "optional Qwen3-ForcedAligner-0.6B-hf + CPU sherpa-onnx Silero VAD)"
        ),
        torch_backend=cleaned_backend,
    )


BUILTIN_COMPONENT_ENVS: Mapping[str, ComponentEnvSpec] = {
    "asr-cpu": ComponentEnvSpec(
        env_name="asr-cpu",
        packages=("sherpa-onnx>=2.0.3", "numpy>=2.0"),
        forbidden_packages=frozenset({"onnxruntime-gpu", "onnxruntime-directml"}),
        python_version="3.12",
        description="Isolated CPU Mandarin ASR environment (sherpa-onnx + SenseVoiceSmall / Silero VAD)",
    ),
    "asr-cuda": ComponentEnvSpec(
        env_name="asr-cuda",
        packages=("sherpa-onnx>=2.0.3", "numpy>=2.0", "ctranslate2>=4.9.0", "tokenizers>=0.23.0"),
        forbidden_packages=frozenset({"onnxruntime-gpu", "onnxruntime-directml"}),
        python_version="3.12",
        description="Isolated CUDA/hybrid ASR environment (sherpa-onnx + optional zero-av CTranslate2 Whisper)",
    ),
    "asr-torch-cuda": build_asr_torch_cuda_env_spec(),
}


@dataclass(frozen=True, slots=True)
class HealResult:
    """Result of atomic `<1ms` `pyvenv.cfg` self-healing."""

    pyvenv_cfg: str
    old_home: str | None
    new_home: str
    changed: bool
    elapsed_ms: float
    preserved_keys: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CommandOutput:
    """Subprocess execution outcome for `uv` commands."""

    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[[list[str], Path | None, dict[str, str]], CommandOutput]


def normalize_package_name(requirement: str) -> str:
    """Extract PEP-503 normalized distribution name from a requirement string."""
    match = _PKG_NAME_RE.match(requirement)
    if not match:
        raise ValueError(f"Invalid package requirement string: {requirement!r}")
    return re.sub(r"[-_.]+", "-", match.group(1)).lower()


def validate_env_packages(
    packages: Sequence[str],
    *,
    extra_forbidden: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """Validate that no forbidden or conflicting packages enter an isolated component env."""
    blocked = FORBIDDEN_ASR_ENV_PACKAGES | frozenset(normalize_package_name(pkg) for pkg in extra_forbidden)
    normalized_set: set[str] = set()
    validated: list[str] = []
    for req in packages:
        norm = normalize_package_name(req)
        if norm in blocked:
            raise ValueError(f"Forbidden package {req!r} (normalized: {norm!r}) is blocked in Wield isolated envs.")
        normalized_set.add(norm)
        validated.append(req.strip())

    # Never mix multiple onnxruntime namespace providers inside the same venv.
    ort_variants = normalized_set & {"onnxruntime", "onnxruntime-gpu", "onnxruntime-directml"}
    if len(ort_variants) > 1:
        raise ValueError(f"Conflicting onnxruntime variants cannot be mixed in one venv: {sorted(ort_variants)}")
    return tuple(validated)


def _is_pytorch_wheel_index(url: str) -> bool:
    """Return True when `url` targets a PyTorch wheel host (e.g. `download.pytorch.org`)."""
    raw = url.strip()
    if not raw:
        return False
    parsed = urlparse(raw)
    if not parsed.scheme and not parsed.netloc:
        parsed = urlparse(f"https://{raw}")
    host = (parsed.hostname or "").lower().rstrip(".")
    labels = host.split(".")
    return len(labels) >= 2 and labels[-2:] == ["pytorch", "org"]


def build_install_command(
    uv_executable: str | Path,
    python_exe: str | Path,
    spec: ComponentEnvSpec,
    *,
    extra_index_url: str | None = None,
) -> list[str]:
    """Build `uv pip install` argv for `spec`, using `--torch-backend` for PyTorch envs.

    CRITICAL: Never emits `--extra-index-url` for PyTorch specs because `uv` gives
    `--extra-index-url` higher priority than `--index-url` and would silently pull CPU torch.
    """
    packages = validate_env_packages(spec.packages, extra_forbidden=spec.forbidden_packages)
    cmd = [str(uv_executable), "pip", "install", "--python", str(python_exe)]
    torch_backend = (spec.torch_backend or "").strip()
    if torch_backend:
        cmd.extend(["--torch-backend", torch_backend])
    elif extra_index_url:
        if _is_pytorch_wheel_index(extra_index_url):
            raise ValueError(
                "Never use --extra-index-url for PyTorch wheels in uv; set ComponentEnvSpec.torch_backend instead."
            )
        cmd.extend(["--extra-index-url", extra_index_url])
    cmd.extend(packages)
    return cmd


def parse_pyvenv_cfg(text: str) -> dict[str, str]:
    """Parse key-value pairs from a `pyvenv.cfg` document preserving order."""
    parsed: dict[str, str] = {}
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _PYVENV_KV_RE.match(stripped)
        if match:
            parsed[match.group(1)] = match.group(2).strip()
    return parsed


def _paths_equivalent(left: str, right: str) -> bool:
    left_clean = left.strip().rstrip("\\/")
    right_clean = right.strip().rstrip("\\/")
    if len(left_clean) >= 2 and left_clean[1] == ":" and len(right_clean) >= 2 and right_clean[1] == ":":
        return left_clean.replace("/", "\\").lower() == right_clean.replace("/", "\\").lower()
    return left_clean == right_clean


def build_healed_pyvenv_cfg(
    original_text: str,
    runtime_python_dir: Path | str,
    *,
    executable: Path | str | None = None,
) -> tuple[str, bool, str | None]:
    """Compute healed `pyvenv.cfg` text with updated `home` while preserving all other keys."""
    target_home = str(runtime_python_dir).rstrip("\\/")
    target_exec = str(executable) if executable is not None else None
    normalized = original_text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]

    old_home: str | None = None
    found_home = False
    changed = False
    out_lines: list[str] = []

    for line in lines:
        match = _PYVENV_KV_RE.match(line.strip())
        if not match:
            out_lines.append(line)
            continue
        key, val = match.group(1), match.group(2).strip()
        key_lower = key.lower()
        if key_lower == "home":
            old_home = val
            found_home = True
            if _paths_equivalent(val, target_home):
                out_lines.append(line)
            else:
                out_lines.append(f"home = {target_home}")
                changed = True
        elif key_lower in {"base-prefix", "base-exec-prefix"}:
            if _paths_equivalent(val, target_home):
                out_lines.append(line)
            else:
                out_lines.append(f"{key} = {target_home}")
                changed = True
        elif target_exec is not None and key_lower in {"executable", "base-executable"}:
            if _paths_equivalent(val, target_exec):
                out_lines.append(line)
            else:
                out_lines.append(f"{key} = {target_exec}")
                changed = True
        else:
            out_lines.append(line)

    if not found_home:
        out_lines.insert(0, f"home = {target_home}")
        changed = True

    new_text = "\n".join(out_lines) + "\n"
    if not changed and original_text != new_text and "\r\n" in original_text:
        return original_text, False, old_home
    return new_text, changed, old_home


def heal_pyvenv_cfg(
    pyvenv_cfg_path: Path,
    runtime_python_dir: Path | str,
    *,
    executable: Path | str | None = None,
    fsync: bool = False,
) -> HealResult:
    """Atomically self-heal `pyvenv.cfg` so `home` points to `runtime_python_dir` in `<1ms`."""
    t0 = time.perf_counter_ns()
    original = pyvenv_cfg_path.read_text(encoding="utf-8")
    new_text, changed, old_home = build_healed_pyvenv_cfg(
        original,
        runtime_python_dir,
        executable=executable,
    )
    if changed:
        tmp_path = pyvenv_cfg_path.with_name(f".pyvenv.cfg.{uuid.uuid4().hex}.wield-tmp")
        try:
            with tmp_path.open("w", encoding="utf-8", newline="\n") as handle:
                handle.write(new_text)
                handle.flush()
                if fsync:
                    os.fsync(handle.fileno())
            os.replace(tmp_path, pyvenv_cfg_path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    elapsed_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 4)
    preserved = tuple(parse_pyvenv_cfg(new_text).keys())
    return HealResult(
        pyvenv_cfg=str(pyvenv_cfg_path),
        old_home=old_home,
        new_home=str(runtime_python_dir).rstrip("\\/"),
        changed=changed,
        elapsed_ms=elapsed_ms,
        preserved_keys=preserved,
    )


def _default_command_runner(cmd: list[str], cwd: Path | None, env: dict[str, str]) -> CommandOutput:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        check=False,
    )
    return CommandOutput(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)


def build_isolated_worker_env(
    *,
    base_env: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Construct a clean UTF-8 isolated environment for child worker processes.

    Always sets `PYTHONUTF8=1`, `PYTHONNOUSERSITE=1`, `PYTHONIOENCODING=utf-8`,
    `PYTHONDONTWRITEBYTECODE=1`, and strips `PYTHONPATH` / `PYTHONHOME` to prevent host pollution.
    """
    source = dict(base_env if base_env is not None else os.environ)
    for contaminated in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "VIRTUAL_ENV"):
        source.pop(contaminated, None)
    source["PYTHONUTF8"] = "1"
    source["PYTHONNOUSERSITE"] = "1"
    source["PYTHONIOENCODING"] = "utf-8"
    source["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra_env:
        for key, value in extra_env.items():
            source[str(key)] = str(value)
    return source


class ComponentEnvManager:
    """Manages isolated Python 3.12 worker venvs under `<data>/envs/<env_name>`."""

    def __init__(
        self,
        envs_dir: Path,
        *,
        runtime_python_dir: Path | None = None,
        uv_executable: str | Path | None = None,
        command_runner: CommandRunner | None = None,
        specs: Mapping[str, ComponentEnvSpec] | None = None,
    ) -> None:
        self._envs_dir = envs_dir
        self._runtime_python_dir = runtime_python_dir
        self._uv_executable = str(uv_executable) if uv_executable is not None else None
        self._runner = command_runner if command_runner is not None else _default_command_runner
        self._specs: dict[str, ComponentEnvSpec] = dict(BUILTIN_COMPONENT_ENVS)
        if specs:
            self._specs.update(specs)

    @property
    def envs_dir(self) -> Path:
        return self._envs_dir

    @property
    def runtime_python_dir(self) -> Path | None:
        return self._runtime_python_dir

    def _validate_env_name(self, env_name: str) -> str:
        cleaned = env_name.strip()
        if not _ENV_NAME_RE.match(cleaned):
            raise ValueError(f"Invalid isolated env name: {env_name!r}")
        return cleaned

    def env_dir(self, env_name: str = "asr-cpu") -> Path:
        return self._envs_dir / self._validate_env_name(env_name)

    def python_executable(self, env_name: str = "asr-cpu") -> Path:
        root = self.env_dir(env_name)
        if sys.platform == "win32":
            return root / "Scripts" / "python.exe"
        return root / "bin" / "python"

    def pyvenv_cfg_path(self, env_name: str = "asr-cpu") -> Path:
        return self.env_dir(env_name) / "pyvenv.cfg"

    def is_installed(self, env_name: str = "asr-cpu") -> bool:
        return self.pyvenv_cfg_path(env_name).is_file() and self.python_executable(env_name).is_file()

    def _resolve_uv(self) -> str:
        if self._uv_executable:
            return self._uv_executable
        found = shutil.which("uv")
        if not found:
            raise FileNotFoundError("`uv` executable not found on PATH and no bundled uv_executable was configured.")
        return found

    def _resolve_base_python(self, spec: ComponentEnvSpec) -> str:
        if self._runtime_python_dir is not None:
            candidate = (
                self._runtime_python_dir / "python.exe"
                if sys.platform == "win32"
                else self._runtime_python_dir / "bin" / "python3"
            )
            if candidate.is_file():
                return str(candidate)
            alt = self._runtime_python_dir / "python"
            if alt.is_file():
                return str(alt)
        return spec.python_version

    def heal_env(self, env_name: str = "asr-cpu") -> HealResult | None:
        """Run `<1ms` atomic `pyvenv.cfg` self-heal if the env exists and `runtime_python_dir` is set."""
        cfg_path = self.pyvenv_cfg_path(env_name)
        if not cfg_path.is_file() or self._runtime_python_dir is None:
            return None
        base_exe = (
            self._runtime_python_dir / "python.exe" if sys.platform == "win32" else self._runtime_python_dir / "python"
        )
        return heal_pyvenv_cfg(
            cfg_path,
            self._runtime_python_dir,
            executable=base_exe if base_exe.is_file() else None,
        )

    def build_install_command(
        self,
        env_name: str,
        *,
        extra_index_url: str | None = None,
    ) -> list[str]:
        """Build the validated `uv pip install` argv for a registered component env spec."""
        cleaned = self._validate_env_name(env_name)
        spec = self._specs.get(cleaned)
        if spec is None:
            raise KeyError(f"Unknown component env specification: {cleaned!r}")
        uv = self._resolve_uv()
        python_exe = self.python_executable(cleaned)
        return build_install_command(uv, python_exe, spec, extra_index_url=extra_index_url)

    def ensure_env(
        self,
        env_name: str = "asr-cpu",
        *,
        privacy_lock: bool = False,
        extra_index_url: str | None = None,
        force_reinstall: bool = False,
    ) -> Path:
        """Ensure an isolated component venv is installed, healed, and ready for worker execution."""
        cleaned = self._validate_env_name(env_name)
        if not force_reinstall and self.is_installed(cleaned):
            self.heal_env(cleaned)
            return self.python_executable(cleaned)

        if privacy_lock:
            raise OfflinePrivacyBlockedError(
                host="pypi.org",
                url=extra_index_url or "https://pypi.org/simple/",
                message=f"Cannot provision isolated env {cleaned!r} while global offline privacy lock is active.",
            )

        spec = self._specs.get(cleaned)
        if spec is None:
            raise KeyError(f"Unknown component env specification: {cleaned!r}")

        packages = validate_env_packages(spec.packages, extra_forbidden=spec.forbidden_packages)
        uv = self._resolve_uv()
        target_dir = self.env_dir(cleaned)
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        cmd_env = build_isolated_worker_env()

        venv_cmd = [uv, "venv", str(target_dir), "--python", self._resolve_base_python(spec)]
        if force_reinstall:
            venv_cmd.append("--clear")
        res_venv = self._runner(venv_cmd, target_dir.parent, cmd_env)
        if res_venv.returncode != 0:
            raise RuntimeError(f"Failed to create isolated venv {cleaned!r}: {res_venv.stderr or res_venv.stdout}")

        python_exe = self.python_executable(cleaned)
        pip_cmd = build_install_command(uv, python_exe, spec, extra_index_url=extra_index_url)
        res_pip = self._runner(pip_cmd, target_dir.parent, cmd_env)
        if res_pip.returncode != 0:
            raise RuntimeError(
                f"Failed to install packages into isolated env {cleaned!r}: {res_pip.stderr or res_pip.stdout}"
            )

        self.heal_env(cleaned)
        marker_path = target_dir / ".wield-env-ready.json"
        marker_payload: dict[str, object] = {
            "env_name": cleaned,
            "packages": list(packages),
            "python_version": spec.python_version,
        }
        if spec.torch_backend:
            marker_payload["torch_backend"] = spec.torch_backend
        marker_path.write_text(json.dumps(marker_payload, indent=2) + "\n", encoding="utf-8", newline="\n")
        return python_exe

    def build_worker_command(
        self,
        env_name: str,
        worker_script: Path,
        worker_args: Sequence[str] = (),
        *,
        python_override: Path | None = None,
        extra_env: Mapping[str, str] | None = None,
    ) -> tuple[list[str], dict[str, str]]:
        """Build `python.exe -I -X utf8 <worker_script> ...` argv and sanitized env after healing `pyvenv.cfg`."""
        if python_override is not None:
            python_exe = python_override
        else:
            self.heal_env(env_name)
            python_exe = self.python_executable(env_name)

        argv = [str(python_exe), "-I", "-X", "utf8", str(worker_script), *[str(arg) for arg in worker_args]]
        env = build_isolated_worker_env(extra_env=extra_env)
        return argv, env
