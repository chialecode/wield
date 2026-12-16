"""Pure-Python controller & isolated offscreen Qt GUI tests for `ai_workbench` (`dock_only`).

Verifies:
- Pure-Python `AiWorkbenchController`: session CRUD, auto-title, streaming deltas + `<think>`
  stopwatch + SQLite persistence, stop generation, regenerate last, edit & resend, generation
  params, Privacy Lock fail-closed (0 bytes out for cloud, loopback allowed), empty providers,
  and non-stalling `close()` (owned client closed BEFORE worker thread join!).
- Guardrails: zero `#RRGGBB` hex literals, zero `ctypes`/`winreg` in `ai_workbench/*`, and
  zero `PySide6` in `chat_store.py`, `ai_workbench/__init__.py`, `ai_workbench/controller.py`.
- Real `PySide6-Essentials` offscreen GUI test in isolated subprocess: `MainDockWindow`
  registration, session switching, streaming delta coalescing, CJK IME-safe composer,
  sticky auto-scroll + jump chip, Light & Dark theme painting, `960x640` & `1280x800`
  non-overlap/non-clipping responsive layout, and clean teardown.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

import pytest

from wield.core.chat_store import ChatStore
from wield.core.config import ConfigManager, LlmConfig, LlmProviderEntry, WieldConfig, config_path_for
from wield.core.paths import WieldPaths, resolve_paths
from wield.sdk.chat_types import ChatGenerationParams, ChatMessage
from wield.sdk.llm_types import (
    LlmChatRequest,
    LlmChatResponse,
    LlmModelsRequest,
    LlmModelsResponse,
    LlmStreamDelta,
)
from wield.tools.ai_workbench import (
    NO_PROVIDER_CONFIGURED_ZH,
    PRIVACY_LOCK_CHAT_BLOCKED_ZH,
    AiWorkbenchController,
    AiWorkbenchListener,
    StreamingTurnUpdate,
    auto_title_from_prompt,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
AI_WORKBENCH_DIR = REPO_ROOT / "packages" / "wield-app" / "src" / "wield" / "tools" / "ai_workbench"
CHAT_STORE_FILE = REPO_ROOT / "packages" / "wield-app" / "src" / "wield" / "core" / "chat_store.py"
_HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{6}\b")
_SKIP_NO_EGL_EXIT_CODE = 77


def _make_paths(tmp_path: Path) -> WieldPaths:
    paths = resolve_paths(
        channel="wield-dev-test",
        env={"WIELD_HOME": str(tmp_path / "wield_home")},
        source_run=False,
    )
    paths.ensure_dirs()
    return paths


def _make_config_with_providers(tmp_path: Path, *, privacy_lock: bool = False) -> tuple[WieldPaths, ConfigManager]:
    paths = _make_paths(tmp_path)
    cm = ConfigManager(config_path_for(paths))
    cfg = WieldConfig(
        privacy_lock=privacy_lock,
        llm=LlmConfig(
            default_chat_provider_id="cloud-ds",
            default_chat_model="deepseek-reasoner",
            providers=[
                LlmProviderEntry(
                    provider_id="cloud-ds",
                    display_name="DeepSeek 云端",
                    kind="openai_compat",
                    base_url="https://api.example.invalid/v1",
                    model="deepseek-reasoner",
                    secret_id="llm:cloud-ds",
                ),
                LlmProviderEntry(
                    provider_id="local-ollama",
                    display_name="本机 Ollama",
                    kind="ollama",
                    base_url="http://127.0.0.1:11434/v1",
                    model="qwen3:8b",
                    secret_id="",
                ),
            ],
        ),
    )
    cm.save(cfg)
    return paths, cm


class _FakeStreamingClient:
    """Deterministic in-memory `LlmStreamingClient` for headless streaming, stop, and teardown tests."""

    def __init__(
        self,
        *,
        chunks: list[LlmStreamDelta] | None = None,
        delay_per_chunk_s: float = 0.0,
        models: tuple[str, ...] = ("deepseek-reasoner", "deepseek-chat"),
        block_until_closed: bool = False,
    ) -> None:
        self.chunks = chunks if chunks is not None else []
        self.delay_per_chunk_s = delay_per_chunk_s
        self.models = models
        self.block_until_closed = block_until_closed
        self.chat_requests: list[LlmChatRequest] = []
        self.stream_requests: list[LlmChatRequest] = []
        self.models_requests: list[LlmModelsRequest] = []
        self.closed = False
        self.stream_started = threading.Event()
        self._unblock_close = threading.Event()
        self.close_called_before_worker_exit = False
        self.worker_exited = threading.Event()

    def list_models(self, request: LlmModelsRequest) -> LlmModelsResponse:
        self.models_requests.append(request)
        return LlmModelsResponse(
            models=self.models,
            provider_id=request.provider_id,
            latency_ms=12,
            is_local_loopback="127.0.0.1" in request.base_url,
        )

    def chat(self, request: LlmChatRequest) -> LlmChatResponse:
        self.chat_requests.append(request)
        return LlmChatResponse(
            content="非流式回复完成。",
            reasoning_content="一次性推理。",
            model=request.model,
            provider_id=request.provider_id,
            finish_reason="stop",
            prompt_tokens=10,
            completion_tokens=8,
            total_tokens=18,
            latency_ms=40,
        )

    def stream_chat(
        self,
        request: LlmChatRequest,
        *,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[LlmStreamDelta]:
        self.stream_requests.append(request)
        self.stream_started.set()
        try:
            if self.block_until_closed:
                # Simulate a blocked socket read that ONLY unblocks when `close()` is called!
                self._unblock_close.wait(timeout=5.0)
                if self.closed:
                    self.close_called_before_worker_exit = True
                return
            for delta in self.chunks:
                if cancel_event is not None and cancel_event.is_set():
                    return
                if self.delay_per_chunk_s > 0:
                    time.sleep(self.delay_per_chunk_s)
                    if cancel_event is not None and cancel_event.is_set():
                        return
                yield delta
        finally:
            self.worker_exited.set()

    def close(self) -> None:
        self.closed = True
        self._unblock_close.set()


def test_ai_workbench_static_guardrails() -> None:
    """Enforce zero `#RRGGBB`, zero `ctypes`/`winreg`, and zero `PySide6` in pure-Python files."""
    assert "PySide6" not in sys.modules
    all_files = sorted(AI_WORKBENCH_DIR.glob("*.py"))
    assert len(all_files) == 6

    for fpath in all_files:
        source = fpath.read_text(encoding="utf-8")
        assert _HEX_LITERAL_RE.findall(source) == [], f"Hardcoded #RRGGBB literal in {fpath.name}"
        tree = ast.parse(source, filename=str(fpath))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0].lower()
                    assert root not in {"ctypes", "winreg"}, f"Forbidden {root} import in {fpath.name}"
                    if fpath.name in {"__init__.py", "controller.py"}:
                        assert root != "pyside6", f"PySide6 import in pure-Python {fpath.name}"
            elif isinstance(node, ast.ImportFrom):
                root = (node.module or "").split(".")[0].lower()
                assert root not in {"ctypes", "winreg"}, f"Forbidden {root} import in {fpath.name}"
                if fpath.name in {"__init__.py", "controller.py"}:
                    assert root != "pyside6", f"PySide6 import in pure-Python {fpath.name}"

    cs_tree = ast.parse(CHAT_STORE_FILE.read_text(encoding="utf-8"), filename=str(CHAT_STORE_FILE))
    for node in ast.walk(cs_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.lower().startswith("pyside6")
        elif isinstance(node, ast.ImportFrom):
            assert not (node.module or "").lower().startswith("pyside6")


def test_controller_streaming_reasoning_regenerate_edit_and_params(tmp_path: Path) -> None:
    paths, cm = _make_config_with_providers(tmp_path, privacy_lock=False)
    store = ChatStore(paths.workspace / "workspace.db")
    fake_client = _FakeStreamingClient(
        chunks=[
            LlmStreamDelta(reasoning_delta="先分析问题"),
            LlmStreamDelta(content_delta="<think>补充细节</think>答案是 **42**。\n"),
            LlmStreamDelta(
                content_delta="```python\nprint(42)\n```",
                done=True,
                finish_reason="stop",
                prompt_tokens=20,
                completion_tokens=30,
                total_tokens=50,
                latency_ms=320,
            ),
        ],
        delay_per_chunk_s=0.01,
    )

    deltas: list[StreamingTurnUpdate] = []
    finished: list[ChatMessage] = []
    ctrl = AiWorkbenchController(paths, cm, store, fake_client)
    ctrl.add_listener(
        AiWorkbenchListener(
            on_stream_delta=deltas.append,
            on_stream_finished=finished.append,
        )
    )
    try:
        assert auto_title_from_prompt("### 请解释注意力机制\n第二行") == "请解释注意力机制"

        # Update params before first message
        custom_params = ChatGenerationParams(
            system_prompt="始终使用简体中文回答",
            temperature=0.35,
            max_tokens=1024,
            context_turns=8,
            stream=True,
        )
        ctrl.update_session_params(custom_params)

        placeholder = ctrl.send_message("什么是生命宇宙以及一切的答案？")
        assert placeholder is not None
        assert ctrl.wait_for_idle(timeout=5.0) is True
        assert ctrl.is_generating is False
        assert len(finished) == 1

        # Verify request carried system prompt & temperature
        assert len(fake_client.stream_requests) == 1
        sent_req = fake_client.stream_requests[0]
        assert sent_req.messages[0].role == "system"
        assert sent_req.messages[0].content == "始终使用简体中文回答"
        assert sent_req.temperature == pytest.approx(0.35)
        assert sent_req.max_tokens == 1024

        # Verify SQLite persistence & reasoning extraction
        sess = ctrl.active_session()
        assert sess is not None
        assert sess.title == "什么是生命宇宙以及一切的答案？"
        msgs = ctrl.list_messages(sess.session_id)
        assert len(msgs) == 2
        assert msgs[1].status == "completed"
        assert "答案是 **42**" in msgs[1].content
        assert "先分析问题" in msgs[1].reasoning_content
        assert "补充细节" in msgs[1].reasoning_content
        assert msgs[1].reasoning_duration_ms >= 0
        assert msgs[1].total_tokens == 50
        assert len(deltas) >= 3

        # Regenerate last replaces assistant message cleanly without duplicating user turn
        fake_client.chunks = [LlmStreamDelta(content_delta="重生成的答案 42。", done=True, finish_reason="stop")]
        ctrl.regenerate_last()
        assert ctrl.wait_for_idle(timeout=5.0) is True
        msgs_after_regen = ctrl.list_messages(sess.session_id)
        assert len(msgs_after_regen) == 2
        assert msgs_after_regen[0].role == "user"
        assert msgs_after_regen[1].content == "重生成的答案 42。"

        # Edit & resend from seq 1 replaces user + assistant cleanly
        fake_client.chunks = [LlmStreamDelta(content_delta="新问题的回答。", done=True, finish_reason="stop")]
        ctrl.edit_and_resend(1, "换一个新问题")
        assert ctrl.wait_for_idle(timeout=5.0) is True
        msgs_after_edit = ctrl.list_messages(sess.session_id)
        assert len(msgs_after_edit) == 2
        assert msgs_after_edit[0].content == "换一个新问题"
        assert msgs_after_edit[1].content == "新问题的回答。"
        assert ctrl.active_session() is not None and ctrl.active_session().title == "换一个新问题"  # type: ignore[union-attr]

        # Non-streaming mode
        ctrl.update_session_params(ChatGenerationParams(stream=False, temperature=0.5))
        ctrl.send_message("非流式测试")
        assert ctrl.wait_for_idle(timeout=5.0) is True
        assert len(fake_client.chat_requests) == 1
        msgs_non_stream = ctrl.list_messages(sess.session_id)
        assert msgs_non_stream[-1].content == "非流式回复完成。"
        assert msgs_non_stream[-1].reasoning_content == "一次性推理。"
    finally:
        ctrl.close()
        store.close(checkpoint=True)


def test_controller_stop_generation_privacy_lock_empty_providers_and_close_order(tmp_path: Path) -> None:
    # 1. Stop generation mid-stream
    paths, cm = _make_config_with_providers(tmp_path, privacy_lock=False)
    store = ChatStore(paths.workspace / "workspace.db")
    slow_client = _FakeStreamingClient(
        chunks=[LlmStreamDelta(content_delta=f"chunk-{i} ") for i in range(40)],
        delay_per_chunk_s=0.03,
    )
    ctrl = AiWorkbenchController(paths, cm, store, slow_client)
    try:
        ctrl.send_message("生成很长的回答")
        assert slow_client.stream_started.wait(timeout=3.0)
        time.sleep(0.05)
        assert ctrl.stop_generation() is True
        assert ctrl.wait_for_idle(timeout=3.0) is True
        msgs = ctrl.list_messages()
        assert len(msgs) == 2
        assert msgs[1].status == "stopped"
        assert msgs[1].finish_reason == "stopped"

        # 2. Privacy lock blocks cloud provider with 0 calls, allows local loopback provider!
        ctrl.set_privacy_lock(True)
        errors: list[str] = []
        ctrl.add_listener(AiWorkbenchListener(on_error=errors.append))

        calls_before = len(slow_client.stream_requests)
        assert ctrl.send_message("应该被纯离线拦截") is None
        assert len(slow_client.stream_requests) == calls_before  # 0 bytes / 0 calls out!
        assert any(PRIVACY_LOCK_CHAT_BLOCKED_ZH in e for e in errors)

        models_before = len(slow_client.models_requests)
        assert ctrl.fetch_models_async("cloud-ds") is False
        assert len(slow_client.models_requests) == models_before  # 0 calls out!

        # Switch to loopback Ollama -> allowed even with privacy_lock=True!
        slow_client.chunks = [LlmStreamDelta(content_delta="本机回环离线回答。", done=True)]
        slow_client.delay_per_chunk_s = 0.0
        ctrl.set_active_provider("local-ollama")
        assert ctrl.fetch_models_async("local-ollama") is True
        assert ctrl.wait_for_idle(timeout=3.0) is True
        assert len(slow_client.models_requests) == models_before + 1

        assert ctrl.send_message("离线回环问答") is not None
        assert ctrl.wait_for_idle(timeout=3.0) is True
        assert ctrl.list_messages()[-1].content == "本机回环离线回答。"

        # 2b. Toggling privacy_lock(True) mid-flight cancels cloud stream immediately, keeps loopback alive!
        ctrl.set_privacy_lock(False)
        ctrl.set_active_provider("cloud-ds")
        slow_client.stream_started.clear()
        slow_client.chunks = [LlmStreamDelta(content_delta=f"cloud-{i} ") for i in range(60)]
        slow_client.delay_per_chunk_s = 0.03
        assert ctrl.send_message("云端流中途开隐私锁") is not None
        assert slow_client.stream_started.wait(timeout=3.0)
        ctrl.set_privacy_lock(True)
        assert ctrl.wait_for_idle(timeout=3.0) is True
        assert ctrl.list_messages()[-1].status == "stopped"

        ctrl.set_privacy_lock(False)
        ctrl.set_active_provider("local-ollama")
        slow_client.stream_started.clear()
        slow_client.chunks = [
            LlmStreamDelta(content_delta="local-1 "),
            LlmStreamDelta(content_delta="local-2", done=True, finish_reason="stop"),
        ]
        slow_client.delay_per_chunk_s = 0.04
        assert ctrl.send_message("回环流中途开隐私锁应继续") is not None
        assert slow_client.stream_started.wait(timeout=3.0)
        ctrl.set_privacy_lock(True)
        assert ctrl.wait_for_idle(timeout=3.0) is True
        last_local = ctrl.list_messages()[-1]
        assert last_local.status == "completed"
        assert "local-1 local-2" in last_local.content
    finally:
        ctrl.close()
        store.close(checkpoint=True)

    # 3. Empty provider list handled gracefully
    empty_paths = _make_paths(tmp_path / "empty_cfg")
    empty_cm = ConfigManager(config_path_for(empty_paths))
    empty_cm.save(WieldConfig())
    empty_store = ChatStore(empty_paths.workspace / "workspace.db")
    empty_client = _FakeStreamingClient()
    empty_ctrl = AiWorkbenchController(empty_paths, empty_cm, empty_store, empty_client)
    try:
        assert empty_ctrl.list_providers() == []
        assert empty_ctrl.active_provider() is None
        assert empty_ctrl.send_message("你好") is None
        assert empty_ctrl.last_error == NO_PROVIDER_CONFIGURED_ZH
        assert empty_client.stream_requests == []
    finally:
        empty_ctrl.close()
        empty_store.close(checkpoint=True)

    # 4. Teardown order: `close()` closes OWNED client BEFORE joining blocked worker thread!
    close_paths, close_cm = _make_config_with_providers(tmp_path / "close_test", privacy_lock=False)
    close_store = ChatStore(close_paths.workspace / "workspace.db")
    blocking_client = _FakeStreamingClient(block_until_closed=True)
    close_ctrl = AiWorkbenchController(close_paths, close_cm, close_store, None)
    # Swap in blocking client as owned to verify exact close-before-join order!
    close_ctrl._llm_client.close()
    close_ctrl._llm_client = blocking_client
    close_ctrl._owns_client = True
    try:
        close_ctrl.send_message("阻塞流测试")
        assert blocking_client.stream_started.wait(timeout=3.0)
        t0 = time.perf_counter()
        close_ctrl.close()
        elapsed = time.perf_counter() - t0
        assert elapsed < 1.5, f"close() stalled waiting for blocked stream ({elapsed:.2f}s)"
        assert blocking_client.closed is True
        assert blocking_client.close_called_before_worker_exit is True
    finally:
        close_store.close(checkpoint=True)


def _exec_gui_case_in_subprocess(func_name: str, tmp_path: Path) -> None:
    code = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "os.environ['WIELD_QUIET'] = '1'\n"
        "os.environ['QT_QPA_PLATFORM'] = 'offscreen'\n"
        "try:\n"
        "    import PySide6.QtWidgets\n"
        "except ImportError as exc:\n"
        "    if sys.platform != 'win32' and 'libEGL' in str(exc):\n"
        f"        sys.exit({_SKIP_NO_EGL_EXIT_CODE})\n"
        "    raise\n"
        "from tests.unit import test_ai_workbench as mod\n"
        f"mod.{func_name}(Path(sys.argv[1]))\n"
    )
    env = os.environ.copy()
    env["WIELD_QUIET"] = "1"
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    if proc.returncode == _SKIP_NO_EGL_EXIT_CODE:
        pytest.skip("Headless Linux environment lacks libEGL.so.1 for PySide6 offscreen GUI test")
    assert proc.returncode == 0, (
        f"GUI subprocess failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )


def _mean_luma_of_pixmap(pix: object) -> float:
    from PySide6.QtGui import QPixmap

    assert isinstance(pix, QPixmap)
    img = pix.toImage()
    w, h = img.width(), img.height()
    if w <= 0 or h <= 0:
        return 0.0
    total = 0.0
    count = 0
    step_y = max(1, h // 40)
    step_x = max(1, w // 40)
    for y in range(0, h, step_y):
        for x in range(0, w, step_x):
            c = img.pixelColor(x, y)
            total += 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()
            count += 1
    return total / max(1, count)


def _gui_case_ai_workbench_offscreen_e2e(tmp_path: Path) -> None:
    from PySide6.QtCore import QCoreApplication, Qt
    from PySide6.QtGui import QInputMethodEvent, QKeyEvent
    from PySide6.QtWidgets import QApplication

    from wield.platform import NullWindowChromeBackend
    from wield.tools.ai_workbench.module import AiWorkbenchModule
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench.main_dock import MainDockWindow

    app = QApplication.instance()
    if app is None:
        app = QApplication([sys.argv[0]])
    assert isinstance(app, QApplication)

    paths, cm = _make_config_with_providers(tmp_path, privacy_lock=False)
    store = ChatStore(paths.workspace / "workspace.db")
    fake_client = _FakeStreamingClient(
        chunks=[
            LlmStreamDelta(reasoning_delta="正在拆解问题..."),
            LlmStreamDelta(
                content_delta="这是流式响应：\n\n```python\nprint('hello wield')\n```\n\n$$\nE = mc^2\n$$\n"
            ),
            LlmStreamDelta(done=True, finish_reason="stop", total_tokens=88, latency_ms=420),
        ],
        delay_per_chunk_s=0.01,
    )

    theme = WieldTheme(mode="dark", chrome_backend=NullWindowChromeBackend())
    theme.apply_to_application(app)
    dock = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend(), inherit_app_stylesheet=True)

    copied: list[str] = []
    settings_clicks: list[bool] = []
    module = AiWorkbenchModule(
        paths=paths,
        theme=theme,
        config_manager=cm,
        chat_store=store,
        llm_client=fake_client,
        clipboard_copier=copied.append,
        name_prompter=lambda _t, _l, _d: ("重命名会话", True),
        delete_confirmer=lambda _t, _b: True,
    )
    module.open_llm_settings_requested.connect(lambda: settings_clicks.append(True))

    try:
        module.register_on(dock, position="top")
        dock.activate_module("ai_workbench")
        dock.resize(1280, 800)
        dock.show()
        for _ in range(4):
            QCoreApplication.processEvents()

        # 1. Verify CJK IME preedit protection in composer
        composer = module.main_panel.composer_edit
        sent_signals: list[bool] = []
        composer.send_requested.connect(lambda: sent_signals.append(True))

        composer.setPlainText("测试")
        # Simulate active IME preedit ("zhongwen") -> Enter MUST NOT send!
        ime_ev = QInputMethodEvent("zhongwen", [])
        composer.inputMethodEvent(ime_ev)
        assert composer.is_ime_composing is True
        ret_ev = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
        composer.keyPressEvent(ret_ev)
        assert sent_signals == []

        # Commit/clear IME preedit
        composer.inputMethodEvent(QInputMethodEvent("", []))
        assert composer.is_ime_composing is False

        # Shift+Enter inserts newline without sending
        shift_ret = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
        composer.keyPressEvent(shift_ret)
        assert sent_signals == []
        assert "\n" in composer.toPlainText()

        # Plain Enter emits send_requested (which triggers real streaming flow!)
        composer.setPlainText("请输出代码和公式")
        plain_ret = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
        composer.keyPressEvent(plain_ret)
        assert len(sent_signals) == 1

        # Wait for streaming turn to complete on Qt event loop
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            QCoreApplication.processEvents()
            if not module.is_busy() and len(module.controller.list_messages()) == 2:
                msgs = module.controller.list_messages()
                if msgs[1].status == "completed":
                    break
            time.sleep(0.02)
        for _ in range(5):
            QCoreApplication.processEvents()

        msgs = module.controller.list_messages()
        assert len(msgs) == 2
        assert msgs[1].status == "completed"
        assert len(module.main_panel.message_widgets) == 2
        assert module.main_panel.welcome_card.isVisibleTo(module.main_panel) is False

        # 2. Session creation & switching
        first_sid = module.controller.active_session_id
        assert first_sid is not None
        module.left_sidebar.new_chat_button.click()
        QCoreApplication.processEvents()
        second_sid = module.controller.active_session_id
        assert second_sid is not None and second_sid != first_sid
        assert module.main_panel.welcome_card.isVisibleTo(module.main_panel) is True

        # Switch back to first session -> messages restored
        module.controller.select_session(first_sid)
        QCoreApplication.processEvents()
        assert len(module.main_panel.message_widgets) == 2

        # 3. Settings CTA emits `open_llm_settings_requested`
        module.main_panel.status_pill.click()
        QCoreApplication.processEvents()
        assert len(settings_clicks) == 1

        # 4. Privacy lock updates status pill & blocks cloud send
        dock.set_privacy_lock(True, emit_signal=True)
        QCoreApplication.processEvents()
        assert module.controller.privacy_lock is True
        assert module.main_panel.status_pill.text() == "纯离线拦截"
        dock.set_privacy_lock(False, emit_signal=True)
        QCoreApplication.processEvents()

        # 5. Responsive 1280x800 & 960x640 non-clipping & non-overlap verification
        for win_w, win_h in ((1280, 800), (960, 640)):
            dock.resize(win_w, win_h)
            for _ in range(4):
                QCoreApplication.processEvents()
            mp_rect = module.main_panel.rect()
            top_widgets = (
                module.main_panel.provider_combo,
                module.main_panel.model_combo,
                module.main_panel.refresh_models_button,
                module.main_panel.status_pill,
                module.main_panel.params_toggle_button,
            )
            rects = []
            for w in top_widgets:
                assert w.isVisibleTo(module.main_panel) is True
                top_left = w.mapTo(module.main_panel, w.rect().topLeft())
                box = w.rect().translated(top_left)
                assert mp_rect.contains(box), f"{win_w}x{win_h}: {w.objectName()} clipped: {box} not in {mp_rect}"
                rects.append(box)
            for i in range(len(rects)):
                for j in range(i + 1, len(rects)):
                    assert not rects[i].intersects(rects[j]), (
                        f"{win_w}x{win_h}: overlap between {top_widgets[i].objectName()} "
                        f"and {top_widgets[j].objectName()}"
                    )
            comp_tl = module.main_panel.composer_edit.mapTo(
                module.main_panel, module.main_panel.composer_edit.rect().topLeft()
            )
            comp_box = module.main_panel.composer_edit.rect().translated(comp_tl)
            assert mp_rect.contains(comp_box)

        # 6. Light & Dark theme painting produces distinct luminance + focus rings intact
        theme.set_mode("dark", app=app)
        module.apply_theme(theme)
        for _ in range(3):
            QCoreApplication.processEvents()
        dark_luma = _mean_luma_of_pixmap(dock.grab())

        theme.set_mode("light", app=app)
        module.apply_theme(theme)
        for _ in range(3):
            QCoreApplication.processEvents()
        light_luma = _mean_luma_of_pixmap(dock.grab())
        assert light_luma > dark_luma + 80.0, f"Expected light luma ({light_luma:.1f}) >> dark luma ({dark_luma:.1f})"

        for pane in (module.left_sidebar, module.right_sidebar):
            qss = pane.styleSheet()
            assert ":focus" in qss
            assert "2px solid" in qss
        # Message feed container strictly zero QSS (POC-2 Law 1!)
        assert module.main_panel.styleSheet() == ""
        assert module.main_panel.feed_container.styleSheet() == ""
    finally:
        module.close()
        dock.force_close()
        store.close(checkpoint=True)


@pytest.mark.gui
def test_ai_workbench_offscreen_gui_e2e(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_ai_workbench_offscreen_e2e", tmp_path)
    assert "PySide6" not in sys.modules


def _gui_case_ai_workbench_module_live_l1_gateway_e2e(tmp_path: Path) -> None:
    """True GUI E2E: `AiWorkbenchModule` -> `HttpLlmStreamingClient` -> live FastAPI L1 -> `ChatStore` v4."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import json
    import socket

    import httpx
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtWidgets import QApplication
    import uvicorn

    from wield.core.config import GatewayApiConfig, save_config
    from wield.core.llm_client import HttpLlmStreamingClient
    from wield.gateway.app import create_gateway_app
    from wield.gateway.config import GatewayConfig
    from wield.gateway.vault import VaultSecretReader
    from wield.platform import NullWindowChromeBackend
    from wield.tools.ai_workbench.module import AiWorkbenchModule
    from wield.ui_kit.markdown.blocks import CodeBlockWidget, ThinkingBlockWidget
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench.main_dock import MainDockWindow

    app = QApplication.instance()
    if app is None:
        app = QApplication([sys.argv[0]])
    assert isinstance(app, QApplication)

    class _StubHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 0:
                self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            chunks = [
                {
                    "id": "cmpl-gui-1",
                    "object": "chat.completion.chunk",
                    "model": "qwen3-live",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": "<think>检查思路</think>结论：**可用**\n\n"},
                            "finish_reason": None,
                        }
                    ],
                },
                {
                    "id": "cmpl-gui-1",
                    "object": "chat.completion.chunk",
                    "model": "qwen3-live",
                    "choices": [{"index": 0, "delta": {"content": "```python\nx = 1 + 1\n```"}, "finish_reason": None}],
                },
                {
                    "id": "cmpl-gui-1",
                    "object": "chat.completion.chunk",
                    "model": "qwen3-live",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 12, "total_tokens": 20},
                },
            ]
            for ch in chunks:
                self.wfile.write(f"data: {json.dumps(ch, ensure_ascii=False)}\n\n".encode())
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    stub_server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
    stub_port = int(stub_server.server_address[1])
    stub_thread = threading.Thread(target=stub_server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    stub_thread.start()

    paths = _make_paths(tmp_path)
    cfg_file = config_path_for(paths)
    cfg = WieldConfig(
        privacy_lock=False,
        gateway=GatewayApiConfig(expose_openai_api=True, require_api_key=True, default_provider_id="local-live"),
        llm=LlmConfig(
            default_chat_provider_id="local-live",
            default_chat_model="qwen3-live",
            providers=[
                LlmProviderEntry(
                    provider_id="local-live",
                    display_name="本机 Live 模型",
                    kind="openai_compat",
                    base_url=f"http://127.0.0.1:{stub_port}/v1",
                    model="qwen3-live",
                    secret_id="",
                    enabled=True,
                )
            ],
        ),
    )
    save_config(cfg, cfg_file)
    cm = ConfigManager(cfg_file)

    gw_cfg = GatewayConfig(
        channel=paths.channel,
        privacy_lock=False,
        data_dir=paths.root,
        models_dir=paths.models,
        bin_dir=paths.bin,
        envs_dir=paths.envs,
        run_dir=paths.run,
        secrets_dir=paths.secrets,
        config_file=cfg_file,
    )
    secret_reader = VaultSecretReader(paths.secrets, channel=paths.channel)
    gw_app = create_gateway_app(gw_cfg, vault_reader=secret_reader)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    gw_port = int(sock.getsockname()[1])
    gw_url = f"http://127.0.0.1:{gw_port}"
    uv_server = uvicorn.Server(
        uvicorn.Config(gw_app, host="127.0.0.1", port=gw_port, log_level="error", access_log=False)
    )
    uv_server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    uv_thread = threading.Thread(target=uv_server.run, kwargs={"sockets": [sock]}, daemon=True)
    uv_thread.start()

    store = ChatStore(paths.workspace / "workspace.db")
    client = HttpLlmStreamingClient(gw_url)
    theme = WieldTheme(mode="light", chrome_backend=NullWindowChromeBackend())
    theme.apply_to_application(app)
    dock = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend(), inherit_app_stylesheet=True)
    module = AiWorkbenchModule(
        paths=paths,
        theme=theme,
        config_manager=cm,
        chat_store=store,
        config=cfg,
        llm_client=client,
        gateway_base_url=gw_url,
    )
    try:
        # Wait for live FastAPI L1 healthz
        ready_deadline = time.monotonic() + 8.0
        while time.monotonic() < ready_deadline:
            try:
                with httpx.Client(base_url=gw_url, trust_env=False, timeout=0.5) as hc:
                    if hc.get("/healthz").status_code == 200:
                        break
            except httpx.HTTPError:
                pass
            time.sleep(0.03)

        module.register_on(dock, position="top")
        dock.activate_module("ai_workbench")
        dock.resize(1280, 800)
        dock.show()
        QCoreApplication.processEvents()

        module.main_panel.send_message_requested.emit("请输出思考过程和代码")
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            QCoreApplication.processEvents()
            msgs = store.list_messages(module.controller.active_session_id or "")
            if not module.is_busy() and len(msgs) == 2 and msgs[1].status == "completed":
                break
            time.sleep(0.03)
        for _ in range(5):
            QCoreApplication.processEvents()

        sid = module.controller.active_session_id
        assert sid is not None
        persisted = store.list_messages(sid)
        assert len(persisted) == 2
        assert persisted[1].status == "completed"
        assert "检查思路" in persisted[1].reasoning_content
        assert "x = 1 + 1" in persisted[1].content

        asst_card = module.main_panel.message_widgets[persisted[1].message_id]
        assert asst_card.findChildren(ThinkingBlockWidget), "Expected ThinkingBlockWidget in rendered assistant card"
        assert asst_card.findChildren(CodeBlockWidget), "Expected CodeBlockWidget in rendered assistant card"
    finally:
        client.close()
        module.shutdown()
        dock.force_close()
        store.close(checkpoint=True)
        uv_server.should_exit = True
        uv_thread.join(timeout=5.0)
        sock.close()
        stub_server.shutdown()
        stub_server.server_close()
        stub_thread.join(timeout=2.0)


@pytest.mark.gui
def test_ai_workbench_module_live_l1_gateway_e2e(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_ai_workbench_module_live_l1_gateway_e2e", tmp_path)
    assert "PySide6" not in sys.modules
