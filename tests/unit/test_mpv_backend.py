"""Quiet offline unit tests for `MediaPlayerBackend`, `MpvSubprocessPlayer`, IPC, and `ffprobe`/`ffmpeg` helpers.

Runs 100% offline with zero `mpv.exe`, zero GPU, zero popups (`WIELD_QUIET=1`, `QT_QPA_PLATFORM=offscreen`),
and full Windows + Linux CI compatibility.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

import psutil
import pytest

from wield.media.mpv_backend import (
    HR_SEEK_DEMUXER_OFFSET_SECONDS,
    OBSERVED_PROPERTIES,
    SEEK_GUARD_WINDOW_SEC,
    InMemoryIpcTransport,
    ManagedProcess,
    MpvIpcFramer,
    MpvStateMachine,
    MpvSubprocessPlayer,
    PosixSubprocessLauncher,
    build_mpv_command,
    build_mpv_ipc_address,
    encode_ipc_command,
    is_valid_native_window,
    parse_osd_dimensions,
)
from wield.media.player_protocol import (
    MediaPlayerBackend,
    MediaPlayerError,
    MediaProbeError,
    MockMediaPlayerBackend,
    VideoFrameGeometry,
    build_ffmpeg_pcm_command,
    build_ffprobe_command,
    iter_pcm_f32le_chunks,
    parse_ffprobe_json,
    probe_media,
)
from wield.sdk.media_types import MediaProbeInfo, PlaybackSnapshot, PlaybackState


class _StubManagedProcess:
    def __init__(self, argv: list[str], pid: int = 54321) -> None:
        self.argv = list(argv)
        self._pid = pid
        self._running = True
        self.terminated = False
        self.closed = False

    @property
    def pid(self) -> int:
        return self._pid

    @property
    def is_running(self) -> bool:
        return self._running

    def terminate(self, timeout_sec: float = 2.0) -> None:
        del timeout_sec
        self.terminated = True
        self._running = False

    def close(self) -> None:
        self.closed = True
        self._running = False


class _StubProcessLauncher:
    def __init__(self) -> None:
        self.spawned: list[_StubManagedProcess] = []

    def spawn(self, argv: list[str]) -> ManagedProcess:
        proc = _StubManagedProcess(argv, pid=50000 + len(self.spawned))
        self.spawned.append(proc)
        return proc


# =============================================================================
# 1. Command-Line Builder & Offscreen `--wid` Guard
# =============================================================================


def test_build_mpv_command_includes_golden_flags_and_ts_seek_offset() -> None:
    pipe = build_mpv_ipc_address("test-slot-1", platform="win32")
    assert pipe == r"\\.\pipe\wield-mpv-test-slot-1"

    argv = build_mpv_command(
        "mpv.exe",
        pipe,
        wid=0x0012ABCD,
        window_validator=lambda w: w == 0x0012ABCD,
    )
    assert argv[0] == "mpv.exe"
    for required in (
        "--idle=yes",
        "--no-osd-bar",
        "--keep-open=yes",
        "--hwdec=auto",
        "--hr-seek=yes",
        f"--hr-seek-demuxer-offset={HR_SEEK_DEMUXER_OFFSET_SECONDS}",
        "--input-default-bindings=no",
        "--input-vo-keyboard=no",
        f"--input-ipc-server={pipe}",
        f"--wid={0x0012ABCD}",
    ):
        assert required in argv
    assert "--vo=null" not in argv
    assert "--ao=null" not in argv


def test_build_mpv_command_offscreen_guard_omits_wid_and_forces_null_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipe = build_mpv_ipc_address("offscreen-guard", platform="win32")

    # 1. wid=None -> --vo=null --ao=null, never --wid
    argv_none = build_mpv_command("mpv.exe", pipe, wid=None)
    assert not any(arg.startswith("--wid=") for arg in argv_none)
    assert "--vo=null" in argv_none
    assert "--ao=null" in argv_none

    # 2. Fake offscreen QWidget.winId()==1 under QT_QPA_PLATFORM=offscreen -> guarded!
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    assert is_valid_native_window(1) is False
    argv_fake = build_mpv_command("mpv.exe", pipe, wid=1)
    assert not any(arg.startswith("--wid=") for arg in argv_fake)
    assert "--vo=null" in argv_fake
    assert "--ao=null" in argv_fake

    # 3. Invalid handle rejected by validator -> guarded!
    argv_invalid = build_mpv_command("mpv.exe", pipe, wid=999, window_validator=lambda _: False)
    assert not any(arg.startswith("--wid=") for arg in argv_invalid)
    assert "--vo=null" in argv_invalid
    assert "--ao=null" in argv_invalid

    # 4. Explicit null_output=True overrides even valid HWND.
    argv_null = build_mpv_command("mpv.exe", pipe, wid=12345, null_output=True, window_validator=lambda _: True)
    assert not any(arg.startswith("--wid=") for arg in argv_null)
    assert "--vo=null" in argv_null
    assert "--ao=null" in argv_null


def test_build_mpv_ipc_address_platforms_and_validation() -> None:
    win_addr = build_mpv_ipc_address("abc123", platform="win32")
    assert win_addr == r"\\.\pipe\wield-mpv-abc123"

    posix_addr = build_mpv_ipc_address("abc123", platform="linux")
    assert posix_addr.endswith("wield-mpv-abc123.sock")

    with pytest.raises(ValueError, match="Invalid mpv IPC token"):
        build_mpv_ipc_address("bad/token")


# =============================================================================
# 2. JSON IPC Framing & State Machine
# =============================================================================


def test_mpv_ipc_framer_handles_split_chunks_crlf_and_malformed_lines() -> None:
    encoded = encode_ipc_command(["seek", 5.5, "absolute+exact"], request_id=7)
    assert encoded == b'{"command":["seek",5.5,"absolute+exact"],"request_id":7}\n'

    framer = MpvIpcFramer()
    part1 = b'{"event":"property-change","name":"time-pos",'
    part2 = b'"data":5.523}\r\n\nnot-json\n{"event":"file-loaded"}\n{"partial":'
    assert framer.feed(part1) == []
    msgs = framer.feed(part2)
    assert len(msgs) == 2
    assert msgs[0] == {"event": "property-change", "name": "time-pos", "data": 5.523}
    assert msgs[1] == {"event": "file-loaded"}

    tail = framer.feed(b"true}\n")
    assert tail == [{"partial": True}]


def test_mpv_state_machine_property_and_lifecycle_transitions() -> None:
    sm = MpvStateMachine()
    assert sm.snapshot.state == PlaybackState.IDLE

    snap = sm.on_load_requested("clip.ts", autoplay=True)
    assert snap.state == PlaybackState.LOADING
    assert snap.media_path == "clip.ts"

    assert sm.apply_message({"event": "start-file"}) is None
    loaded = sm.apply_message({"event": "file-loaded"})
    assert loaded is not None and loaded.state == PlaybackState.PLAYING

    dur = sm.apply_message({"event": "property-change", "name": "duration", "data": 120.5})
    assert dur is not None and dur.duration_ms == 120_500

    pos = sm.apply_message({"event": "property-change", "name": "time-pos", "data": 5.5232})
    assert pos is not None and pos.position_ms == 5523

    paused = sm.apply_message({"event": "property-change", "name": "pause", "data": True})
    assert paused is not None and paused.state == PlaybackState.PAUSED

    spd = sm.apply_message({"event": "property-change", "name": "speed", "data": 2.0})
    assert spd is not None and spd.speed == 2.0

    vol = sm.apply_message({"event": "property-change", "name": "volume", "data": 55.0})
    assert vol is not None and vol.volume == 55.0

    muted = sm.apply_message({"event": "property-change", "name": "mute", "data": True})
    assert muted is not None and muted.muted is True

    eof = sm.apply_message({"event": "property-change", "name": "eof-reached", "data": True})
    assert eof is not None and eof.state == PlaybackState.ENDED

    err = sm.apply_message({"event": "end-file", "reason": "error", "file_error": "unrecognized file format"})
    assert err is not None and err.state == PlaybackState.ERROR
    assert "unrecognized file format" in err.error_message


# =============================================================================
# 3. `MpvSubprocessPlayer` Protocol, Commands, IPC Events & Teardown
# =============================================================================


def test_mpv_subprocess_player_lifecycle_commands_and_snapshot_events(tmp_path: Path) -> None:
    launcher = _StubProcessLauncher()
    transport = InMemoryIpcTransport()
    player = MpvSubprocessPlayer(
        mpv_path=tmp_path / "mpv.exe",
        ipc_address=r"\\.\pipe\wield-mpv-unit",
        process_launcher=launcher,
        ipc_transport=transport,
        window_validator=lambda wid: wid == 4242,
    )
    assert isinstance(player, MediaPlayerBackend)

    snapshots: list[PlaybackSnapshot] = []
    unsub = player.add_listener(snapshots.append)

    player.start(wid=4242)
    assert player.is_running is True
    assert len(launcher.spawned) == 1
    assert "--wid=4242" in launcher.spawned[0].argv
    assert f"--hr-seek-demuxer-offset={HR_SEEK_DEMUXER_OFFSET_SECONDS}" in launcher.spawned[0].argv

    # Verify all required observe_property subscriptions were issued on startup.
    observed_sent: list[tuple[object, ...]] = []
    for cmd in transport.sent_commands:
        raw_cmd = cmd.get("command")
        if isinstance(raw_cmd, list) and raw_cmd and raw_cmd[0] == "observe_property":
            observed_sent.append(tuple(raw_cmd))
    assert observed_sent == [("observe_property", prop_id, name) for prop_id, name in OBSERVED_PROPERTIES]

    # Load file, receive duration/time-pos from mpv, and execute exact seek + step.
    media_file = tmp_path / "stream.ts"
    player.load_file(media_file, autoplay=True)
    assert transport.sent_commands[-2]["command"] == ["set_property", "pause", False]
    assert transport.sent_commands[-1]["command"] == ["loadfile", str(media_file), "replace"]

    transport.feed_message({"event": "file-loaded"})
    transport.feed_message({"event": "property-change", "name": "duration", "data": 60.0})
    transport.feed_message({"event": "property-change", "name": "time-pos", "data": 10.0})
    assert player.snapshot.state == PlaybackState.PLAYING
    assert player.snapshot.duration_ms == 60_000
    assert player.snapshot.position_ms == 10_000

    player.seek_ms(5500, exact=True)
    assert transport.sent_commands[-1]["command"] == ["seek", 5.5, "absolute+exact"]
    assert player.snapshot.position_ms == 5500

    player.seek_ms(12000, exact=False)
    assert transport.sent_commands[-1]["command"] == ["seek", 12.0, "absolute+keyframes"]

    player.step_ms(-20_000)
    assert transport.sent_commands[-1]["command"] == ["seek", 0.0, "absolute+exact"]
    assert player.snapshot.position_ms == 0

    player.step_ms(5000)
    assert transport.sent_commands[-1]["command"] == ["seek", 5.0, "absolute+exact"]

    # Playback controls: pause / toggle_pause / speed / volume / mute / subtitle / stop.
    player.pause()
    assert transport.sent_commands[-1]["command"] == ["set_property", "pause", True]
    assert player.snapshot.state == PlaybackState.PAUSED

    player.toggle_pause()
    assert transport.sent_commands[-1]["command"] == ["set_property", "pause", False]
    assert player.snapshot.state == PlaybackState.PLAYING

    player.set_speed(2.0)
    assert transport.sent_commands[-1]["command"] == ["set_property", "speed", 2.0]
    assert player.snapshot.speed == 2.0
    with pytest.raises(ValueError, match="out of valid range"):
        player.set_speed(0.0)

    player.set_volume(200)
    assert transport.sent_commands[-1]["command"] == ["set_property", "volume", 150]
    assert player.snapshot.volume == 150.0

    player.set_muted(True)
    assert transport.sent_commands[-1]["command"] == ["set_property", "mute", True]
    assert player.snapshot.muted is True

    sub_file = tmp_path / "sub.srt"
    player.load_subtitle(sub_file)
    assert transport.sent_commands[-1]["command"] == ["sub-add", str(sub_file), "select"]

    # Resume from EOF should seek back to 0.0 exact + unpause.
    transport.feed_message({"event": "property-change", "name": "eof-reached", "data": True})
    assert player.snapshot.state == PlaybackState.ENDED
    player.toggle_pause()
    assert transport.sent_commands[-2]["command"] == ["seek", 0.0, "absolute+exact"]
    assert transport.sent_commands[-1]["command"] == ["set_property", "pause", False]

    player.stop()
    assert transport.sent_commands[-1]["command"] == ["stop"]
    assert player.snapshot.state == PlaybackState.IDLE

    unsub()
    before_close_count = len(snapshots)
    player.close()
    assert len(snapshots) == before_close_count  # unsubscribed
    assert transport.closed is True
    assert launcher.spawned[0].terminated is True
    assert launcher.spawned[0].closed is True
    assert player.is_running is False


def test_mpv_subprocess_player_defers_seek_during_loading_until_file_loaded(tmp_path: Path) -> None:
    launcher = _StubProcessLauncher()
    transport = InMemoryIpcTransport()
    player = MpvSubprocessPlayer(
        mpv_path=tmp_path / "mpv.exe",
        process_launcher=launcher,
        ipc_transport=transport,
    )
    player.start(wid=None)

    # Load file A and establish duration.
    player.load_file(tmp_path / "a.mp4", autoplay=True)
    transport.feed_message({"event": "file-loaded"})
    transport.feed_message({"event": "property-change", "name": "duration", "data": 90.0})
    assert player.snapshot.duration_ms == 90_000

    # Switch to file B -> duration resets to 0 immediately, stale startup idle-active=True
    # must NOT clobber LOADING, and immediate seek queues until file-loaded.
    player.load_file(tmp_path / "b.ts", autoplay=False)
    transport.feed_message({"event": "property-change", "name": "idle-active", "data": True})
    assert player.snapshot.state == PlaybackState.LOADING
    assert player.snapshot.duration_ms == 0

    sent_before_seek = len(transport.sent_commands)
    player.seek_ms(3500, exact=True)
    assert len(transport.sent_commands) == sent_before_seek  # deferred while LOADING
    assert player.snapshot.position_ms == 3500

    transport.feed_message({"event": "file-loaded"})
    assert transport.sent_commands[-1]["command"] == ["seek", 3.5, "absolute+exact"]
    assert player.snapshot.state == PlaybackState.PAUSED
    player.close()


def test_mpv_subprocess_player_seek_guard_blocks_stale_time_pos_and_deferred_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #50: MpvStateMachine guards stale pre-seek & post-file-loaded time-pos across non-position IPC events."""
    fake_now = [2_000.0]
    monkeypatch.setattr(time, "monotonic", lambda: fake_now[0])

    launcher = _StubProcessLauncher()
    transport = InMemoryIpcTransport()
    player = MpvSubprocessPlayer(
        mpv_path=tmp_path / "mpv.exe",
        process_launcher=launcher,
        ipc_transport=transport,
    )
    player.start(wid=None)

    try:
        # 1. Load file while deferred seek is queued -> time-pos=0.0 before/after file-loaded must NOT clobber target
        player.load_file(tmp_path / "long_stream.ts", autoplay=True)
        player.seek_ms(1_560_000, exact=True)
        assert player.snapshot.position_ms == 1_560_000
        assert player.has_active_seek_guard is True

        # Even if opening a large .ts takes >1s, deferred seek guard suppresses pre-file-loaded time-pos: 0.0
        fake_now[0] += 1.2
        transport.feed_message({"event": "property-change", "name": "duration", "data": 3600.0})
        transport.feed_message({"event": "property-change", "name": "time-pos", "data": 0.0})
        assert player.snapshot.duration_ms == 3_600_000
        assert player.snapshot.position_ms == 1_560_000

        # file-loaded dispatches deferred seek and arms a fresh timed seek guard window
        transport.feed_message({"event": "file-loaded"})
        assert transport.sent_commands[-1]["command"] == ["seek", 1560.0, "absolute+exact"]
        assert player.snapshot.state == PlaybackState.PLAYING
        assert player.snapshot.position_ms == 1_560_000
        assert player.has_active_seek_guard is True

        fake_now[0] += 0.1
        transport.feed_message({"event": "property-change", "name": "time-pos", "data": 0.0})
        assert player.snapshot.position_ms == 1_560_000

        # Landed time-pos clears guard cleanly (even exact match 1560.0)
        fake_now[0] += 0.1
        transport.feed_message({"event": "property-change", "name": "time-pos", "data": 1560.0})
        assert player.has_active_seek_guard is False
        assert player.snapshot.position_ms == 1_560_000

        # 2. PAUSED -> seek + play + interleaved pause/speed/volume must keep guard armed against stale time-pos
        player.pause()
        transport.feed_message({"event": "property-change", "name": "time-pos", "data": 1500.0})
        assert player.snapshot.position_ms == 1_500_000

        player.seek_ms(2_100_000, exact=True)
        player.play()
        assert player.has_active_seek_guard is True
        assert player.snapshot.position_ms == 2_100_000

        fake_now[0] += 0.1
        transport.feed_message({"event": "property-change", "name": "pause", "data": False})
        transport.feed_message({"event": "property-change", "name": "speed", "data": 1.5})
        transport.feed_message({"event": "property-change", "name": "volume", "data": 80.0})
        assert player.has_active_seek_guard is True
        assert player.snapshot.speed == pytest.approx(1.5)
        assert player.snapshot.volume == pytest.approx(80.0)
        assert player.snapshot.position_ms == 2_100_000

        # Stale pre-seek time-pos from minute 25 is dropped
        fake_now[0] += 0.1
        transport.feed_message({"event": "property-change", "name": "time-pos", "data": 1500.3})
        assert player.snapshot.position_ms == 2_100_000
        assert player.has_active_seek_guard is True

        # Deadline expiry auto-clears guard and accepts actual mpv time-pos
        fake_now[0] += SEEK_GUARD_WINDOW_SEC + 0.05
        transport.feed_message({"event": "property-change", "name": "time-pos", "data": 1800.0})
        assert player.has_active_seek_guard is False
        assert player.snapshot.position_ms == 1_800_000
    finally:
        player.close()


def test_mpv_subprocess_player_terminates_process_if_ipc_connect_fails(tmp_path: Path) -> None:
    launcher = _StubProcessLauncher()
    bad_transport = InMemoryIpcTransport(fail_connect=True)
    player = MpvSubprocessPlayer(
        mpv_path=tmp_path / "mpv.exe",
        process_launcher=launcher,
        ipc_transport=bad_transport,
    )
    with pytest.raises(MediaPlayerError, match="Simulated IPC connection failure"):
        player.start()
    assert len(launcher.spawned) == 1
    assert launcher.spawned[0].terminated is True
    assert launcher.spawned[0].closed is True
    assert player.is_running is False


def test_mpv_subprocess_player_osd_subtitle_overlay_dedup_and_mouse_pos_listener(tmp_path: Path) -> None:
    launcher = _StubProcessLauncher()
    transport = InMemoryIpcTransport()
    player = MpvSubprocessPlayer(
        mpv_path=tmp_path / "mpv.exe",
        process_launcher=launcher,
        ipc_transport=transport,
    )
    pointer_events: list[bool] = []
    snapshots: list[object] = []
    unsub_ptr = player.add_pointer_listener(pointer_events.append)
    unsub_snap = player.add_listener(snapshots.append)
    try:
        # Calling set_subtitle_overlay before start() is a safe no-op (never eagerly spawns mpv).
        player.set_subtitle_overlay(r"{\an2}未启动前忽略")
        assert player.is_running is False

        player.start()
        transport.sent_commands.clear()
        snapshots.clear()

        # 1. Native ASS osd-overlay sends named dict command and deduplicates identical repeats.
        ass = r"{\an2\pos(960,994)\b1}国标规范测试字幕"
        player.set_subtitle_overlay(ass, res_x=1920, res_y=1080)
        player.set_subtitle_overlay(ass, res_x=1920, res_y=1080)
        assert len(transport.sent_commands) == 1
        assert transport.sent_commands[0]["command"] == {
            "name": "osd-overlay",
            "id": 1,
            "format": "ass-events",
            "data": ass,
            "res_x": 1920,
            "res_y": 1080,
        }

        # 2. Clearing overlay sends format="none".
        player.set_subtitle_overlay("")
        assert len(transport.sent_commands) == 2
        assert transport.sent_commands[1]["command"] == {
            "name": "osd-overlay",
            "id": 1,
            "format": "none",
            "data": "",
        }

        # 2b. Switching files via load_file() clears any active on-screen OSD overlay before loadfile.
        player.set_subtitle_overlay(ass, res_x=1920, res_y=1080)
        transport.sent_commands.clear()
        player.load_file(tmp_path / "next_clip.mp4", autoplay=False)
        osd_cmds = [
            cmd
            for c in transport.sent_commands
            if isinstance((cmd := c.get("command")), dict) and cmd.get("name") == "osd-overlay"
        ]
        assert osd_cmds == [{"name": "osd-overlay", "id": 1, "format": "none", "data": ""}]

        # 2c. A transient MediaPlayerError on send does NOT poison the dedup cache; next call succeeds!
        orig_send = transport.send_line
        fail_once = [True]

        def _flaky_send(data: bytes) -> None:
            if fail_once[0]:
                fail_once[0] = False
                raise MediaPlayerError("transient pipe hiccup")
            orig_send(data)

        transport.send_line = _flaky_send
        transport.sent_commands.clear()
        player.set_subtitle_overlay(ass, res_x=1920, res_y=1080)
        assert transport.sent_commands == []
        player.set_subtitle_overlay(ass, res_x=1920, res_y=1080)
        assert len(transport.sent_commands) == 1
        retry_cmd = transport.sent_commands[0]["command"]
        assert isinstance(retry_cmd, dict) and retry_cmd["format"] == "ass-events"
        transport.send_line = orig_send

        # 3. `mouse-pos` property-change notifies pointer listeners without emitting spurious PlaybackSnapshot!
        snapshots.clear()
        transport.feed_message(
            {"event": "property-change", "name": "mouse-pos", "data": {"x": 120, "y": 400, "hover": True}}
        )
        transport.feed_message(
            {"event": "property-change", "name": "mouse-pos", "data": {"x": 120, "y": 400, "hover": True}}
        )
        transport.feed_message(
            {"event": "property-change", "name": "mouse-pos", "data": {"x": 120, "y": 400, "hover": False}}
        )
        assert pointer_events == [True, False]
        assert snapshots == []

        # 4. `osd-dimensions` notifies frame geometry listeners without emitting spurious PlaybackSnapshot,
        #    deduplicates identical tuples, and resets cleanly on load_file() / stop().
        frame_events: list[VideoFrameGeometry | None] = []
        unsub_geom = player.add_frame_geometry_listener(frame_events.append)
        try:
            snapshots.clear()
            transport.feed_message(
                {
                    "event": "property-change",
                    "name": "osd-dimensions",
                    "data": {"w": 1920, "h": 1320, "ml": 0, "mr": 0, "mt": 120, "mb": 120},
                }
            )
            # Duplicate identical tuple is suppressed.
            transport.feed_message(
                {
                    "event": "property-change",
                    "name": "osd-dimensions",
                    "data": {"w": 1920, "h": 1320, "ml": 0, "mr": 0, "mt": 120, "mb": 120},
                }
            )
            expected_letterbox = VideoFrameGeometry(
                osd_width=1920,
                osd_height=1320,
                margin_left=0,
                margin_right=0,
                margin_top=120,
                margin_bottom=120,
            )
            assert expected_letterbox.is_valid is True
            assert expected_letterbox.as_frame_box() == (0, 120, 1920, 1080)
            assert frame_events == [expected_letterbox]
            assert player.frame_geometry == expected_letterbox
            assert snapshots == []

            # Switching to another same-aspect file via load_file() clears cached geometry, and `file-loaded`
            # explicitly queries `get_property osd-dimensions` so `--keep-open=yes` recovers active framing!
            transport.sent_commands.clear()
            player.load_file(tmp_path / "another_clip.mp4", autoplay=False)
            assert player.frame_geometry is None
            assert frame_events[-1] is None
            transport.sent_commands.clear()
            transport.feed_message({"event": "file-loaded"})
            osd_queries = [c for c in transport.sent_commands if c.get("command") == ["get_property", "osd-dimensions"]]
            assert len(osd_queries) == 1
            query_req_id = osd_queries[0]["request_id"]
            assert isinstance(query_req_id, int)
            snapshots.clear()
            transport.feed_message(
                {
                    "request_id": query_req_id,
                    "error": "success",
                    "data": {"w": 1920, "h": 1320, "ml": 0, "mr": 0, "mt": 120, "mb": 120},
                }
            )
            assert player.frame_geometry == expected_letterbox
            assert frame_events[-1] == expected_letterbox
            assert snapshots == []

            # Audio-only / `--vo=null` returning "property unavailable" for a tracked osd-dimensions query
            # MUST stay silent (no error_message pollution, no spurious PlaybackSnapshot).
            player.load_file(tmp_path / "audio_only.m4a", autoplay=False)
            transport.sent_commands.clear()
            transport.feed_message({"event": "video-reconfig"})
            reconfig_queries = [
                c for c in transport.sent_commands if c.get("command") == ["get_property", "osd-dimensions"]
            ]
            assert len(reconfig_queries) == 1
            unavail_req_id = reconfig_queries[0]["request_id"]
            assert isinstance(unavail_req_id, int)
            snapshots.clear()
            transport.feed_message({"request_id": unavail_req_id, "error": "property unavailable"})
            assert player.snapshot.error_message == ""
            assert player.frame_geometry is None
            assert snapshots == []

            # Pillarboxed 4:3 frame geometry update.
            transport.feed_message(
                {
                    "event": "property-change",
                    "name": "osd-dimensions",
                    "data": {"w": 1920, "h": 1080, "ml": 240, "mr": 240, "mt": 0, "mb": 0},
                }
            )
            expected_pillar = VideoFrameGeometry(1920, 1080, 240, 240, 0, 0)
            assert expected_pillar.as_frame_box() == (240, 0, 1440, 1080)
            assert frame_events[-1] == expected_pillar

            # stop() resets cached frame geometry and emits None.
            player.stop()
            assert player.frame_geometry is None
            assert frame_events[-1] is None

            # close() also notifies None when frame geometry was active.
            transport.feed_message(
                {
                    "event": "property-change",
                    "name": "osd-dimensions",
                    "data": {"w": 1920, "h": 1080, "ml": 240, "mr": 240, "mt": 0, "mb": 0},
                }
            )
            assert player.frame_geometry == expected_pillar
            player.close()
            assert player.frame_geometry is None
            assert frame_events[-1] is None

            # Parser rejects zero, invalid, or overflowing margins cleanly.
            assert parse_osd_dimensions(None) is None
            assert parse_osd_dimensions({"w": 0, "h": 0, "ml": 0, "mr": 0, "mt": 0, "mb": 0}) is None
            assert parse_osd_dimensions({"w": 1920, "h": 1080, "ml": 1000, "mr": 1000}) is None
            assert parse_osd_dimensions({"w": True, "h": 1080}) is None
            clamped_pan = parse_osd_dimensions({"w": 1920, "h": 1080, "ml": -40, "mr": -40, "mt": 0, "mb": 0})
            assert clamped_pan == VideoFrameGeometry(1920, 1080, 0, 0, 0, 0)
        finally:
            unsub_geom()
    finally:
        unsub_ptr()
        unsub_snap()
        player.close()


# =============================================================================
# 4. `ffprobe` JSON Parsing & `ffmpeg` PCM Command Helpers
# =============================================================================


def test_parse_ffprobe_json_mp4_ts_and_audio_with_cover_art() -> None:
    mp4_json = json.dumps(
        {
            "format": {"duration": "123.456"},
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 1920,
                    "height": 1080,
                    "avg_frame_rate": "30000/1001",
                    "disposition": {"attached_pic": 0},
                },
                {
                    "codec_type": "audio",
                    "codec_name": "aac",
                    "sample_rate": "48000",
                    "channels": 2,
                },
            ],
        }
    )
    info = parse_ffprobe_json(mp4_json)
    assert info == MediaProbeInfo(
        duration_ms=123_456,
        width=1920,
        height=1080,
        fps=29.97,
        video_codec="h264",
        audio_codec="aac",
        sample_rate=48000,
        channels=2,
    )

    # Unindexed .ts stream where format.duration is N/A -> falls back to stream duration.
    ts_payload = {
        "format": {"duration": "N/A"},
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "hevc",
                "width": 1280,
                "height": 720,
                "avg_frame_rate": "0/0",
                "r_frame_rate": "60/1",
                "duration": "10.25",
            }
        ],
    }
    ts_info = parse_ffprobe_json(ts_payload)
    assert ts_info.duration_ms == 10_250
    assert ts_info.fps == 60.0
    assert ts_info.video_codec == "hevc"

    with pytest.raises(MediaProbeError, match="Invalid ffprobe JSON"):
        parse_ffprobe_json("{broken")


def test_probe_media_and_ffmpeg_pcm_command_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sample = tmp_path / "rec.flv"
    cmd = build_ffprobe_command("ffprobe.exe", sample)
    assert cmd == [
        "ffprobe.exe",
        "-hide_banner",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-i",
        str(sample),
    ]

    pcm_cmd = build_ffmpeg_pcm_command("ffmpeg.exe", sample)
    assert pcm_cmd == [
        "ffmpeg.exe",
        "-hide_banner",
        "-nostdin",
        "-v",
        "error",
        "-i",
        str(sample),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-f",
        "f32le",
        "pipe:1",
    ]

    captured: dict[str, object] = {}

    def _fake_run(run_cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = run_cmd
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(
            run_cmd,
            0,
            stdout=json.dumps({"format": {"duration": "8.5"}, "streams": []}),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", _fake_run)
    info = probe_media(sample, ffprobe_path=tmp_path / "ffprobe.exe")
    assert info.duration_ms == 8500
    kwargs = captured["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs["encoding"] == "utf-8"
    assert kwargs["errors"] == "replace"
    assert kwargs["stdin"] == subprocess.DEVNULL
    if sys.platform == "win32":
        assert kwargs["creationflags"] == subprocess.CREATE_NO_WINDOW


def test_iter_pcm_f32le_chunks_drains_large_stderr_without_deadlock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Synthetic noisy `ffmpeg` writing >72 KiB to stderr alongside f32le PCM must never deadlock."""
    noisy_script = tmp_path / "noisy_ffmpeg.py"
    noisy_script.write_text(
        "\n".join(
            [
                "import sys",
                "exit_code = int(sys.argv[1])",
                "pcm_block = b'\\x00\\x00\\x80\\x3f' * 256  # 1024 bytes of float32 1.0",
                "err_line = b'WARNING: corrupt mpegts packet timestamp discontinuity\\n' * 16",
                "for idx in range(96):",
                "    sys.stderr.buffer.write(err_line)",
                "    sys.stderr.buffer.flush()",
                "    if idx % 4 == 0:",
                "        sys.stdout.buffer.write(pcm_block)",
                "        sys.stdout.buffer.flush()",
                "sys.stderr.buffer.write(b'TAIL_ERROR_MARKER_END\\n')",
                "sys.stderr.buffer.flush()",
                "raise SystemExit(exit_code)",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    sample = tmp_path / "noisy.ts"

    # Case 1: noisy stderr (>72 KiB) + exit 0 -> all 24 * 1024 PCM bytes streamed with zero deadlock.
    monkeypatch.setattr(
        "wield.media.player_protocol.build_ffmpeg_pcm_command",
        lambda *_a, **_kw: [sys.executable, "-X", "utf8", str(noisy_script), "0"],
    )
    chunks = list(iter_pcm_f32le_chunks(sample, ffmpeg_path="synthetic-ffmpeg", chunk_bytes=2048))
    assert sum(len(c) for c in chunks) == 24 * 1024

    # Case 2: noisy stderr (>72 KiB) + exit 1 -> raises MediaProbeError preserving bounded 64 KiB tail.
    monkeypatch.setattr(
        "wield.media.player_protocol.build_ffmpeg_pcm_command",
        lambda *_a, **_kw: [sys.executable, "-X", "utf8", str(noisy_script), "1"],
    )
    with pytest.raises(MediaProbeError, match="TAIL_ERROR_MARKER_END"):
        list(iter_pcm_f32le_chunks(sample, ffmpeg_path="synthetic-ffmpeg", chunk_bytes=2048))


# =============================================================================
# 5. `MockMediaPlayerBackend` Deterministic Contract
# =============================================================================


def test_mock_media_player_backend_deterministic_state_and_listeners(tmp_path: Path) -> None:
    mock = MockMediaPlayerBackend(default_duration_ms=30_000)
    assert isinstance(mock, MediaPlayerBackend)

    seen: list[PlaybackState] = []
    mock.add_listener(lambda snap: seen.append(snap.state))

    mock.start(wid=1)
    mock.load_file(tmp_path / "demo.mp4", autoplay=True)
    assert mock.snapshot.state == PlaybackState.PLAYING
    assert mock.snapshot.duration_ms == 30_000

    mock.seek_ms(12_345, exact=True)
    assert mock.snapshot.position_ms == 12_345
    mock.step_ms(1000)
    assert mock.snapshot.position_ms == 13_345

    mock.toggle_pause()
    assert mock.snapshot.state == PlaybackState.PAUSED
    mock.set_speed(1.5)
    mock.set_volume(80)
    mock.set_muted(True)
    mock.load_subtitle(tmp_path / "demo.srt")
    assert mock.loaded_subtitles == [tmp_path / "demo.srt"]

    geom_seen: list[VideoFrameGeometry | None] = []
    unsub_geom = mock.add_frame_geometry_listener(geom_seen.append)
    box_geom = VideoFrameGeometry(1920, 1320, 0, 0, 120, 120)
    mock.simulate_frame_geometry(box_geom)
    mock.simulate_frame_geometry(box_geom)  # deduped
    assert geom_seen == [box_geom]
    assert mock.frame_geometry == box_geom
    mock.stop()
    assert mock.frame_geometry is None
    assert geom_seen == [box_geom, None]
    unsub_geom()

    mock.load_file(tmp_path / "demo.mp4", autoplay=True)
    mock.simulate_eof()
    assert mock.snapshot.state == PlaybackState.ENDED
    mock.simulate_error("decode error")
    assert mock.snapshot.state == PlaybackState.ERROR
    assert mock.snapshot.error_message == "decode error"

    probe = mock.probe_media(tmp_path / "demo.mp4")
    assert probe.duration_ms == 30_000

    mock.close()
    assert mock.is_running is False
    assert PlaybackState.PLAYING in seen
    assert PlaybackState.ENDED in seen


# =============================================================================
# 6. Qt `MpvQtIpcBridge` Real Local Socket / Named Pipe Round-Trip (Offscreen)
# =============================================================================


@pytest.mark.gui
def test_mpv_qt_ipc_bridge_roundtrip_over_local_server(tmp_path: Path) -> None:
    """Verify `MpvQtIpcBridge` against a real `QLocalServer` in an isolated offscreen subprocess.

    Running in a clean child interpreter avoids polluting the shared pytest session `sys.modules`
    with `PySide6` (which pure-Python POC import-isolation tests assert is absent).
    """
    server_name = f"wield-mpv-qt-test-{uuid.uuid4().hex[:12]}"
    script = """
import json, sys, time
from pathlib import Path
from PySide6.QtCore import QCoreApplication
from PySide6.QtNetwork import QLocalServer
from wield.media.mpv_backend import MpvIpcFramer, MpvQtIpcBridge, MpvSubprocessPlayer

class _Proc:
    pid = 99999
    is_running = True
    def terminate(self, timeout_sec=2.0): self.is_running = False
    def close(self): self.is_running = False

class _Launcher:
    def spawn(self, argv): return _Proc()

app = QCoreApplication([])
server_name = sys.argv[1]
fake_mpv = Path(sys.argv[2])
server = QLocalServer()
server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
QLocalServer.removeServer(server_name)
assert server.listen(server_name)

received = []
sockets = []

def _on_conn():
    sock = server.nextPendingConnection()
    if sock is None:
        return
    sockets.append(sock)
    framer = MpvIpcFramer()
    def _on_read():
        for msg in framer.feed(bytes(sock.readAll().data())):
            received.append(msg)
            cmd = msg.get("command")
            if isinstance(cmd, list) and cmd and cmd[0] == "seek":
                evt = {"event": "property-change", "name": "time-pos", "data": cmd[1]}
                sock.write((json.dumps(evt) + "\\n").encode("utf-8"))
                sock.flush()
    sock.readyRead.connect(_on_read)

server.newConnection.connect(_on_conn)
player = MpvSubprocessPlayer(
    mpv_path=fake_mpv,
    ipc_address=server.fullServerName(),
    process_launcher=_Launcher(),
    ipc_transport=MpvQtIpcBridge(retry_interval_ms=10),
)
try:
    player.start(wid=None)
    player.seek_ms(5500, exact=True)
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        app.processEvents()
        if (
            any(
                isinstance(frame.get("command"), list) and frame["command"] == ["seek", 5.5, "absolute+exact"]
                for frame in received
            )
            and player.snapshot.position_ms == 5500
        ):
            break
        time.sleep(0.01)
    assert any(
        isinstance(frame.get("command"), list) and frame["command"] == ["seek", 5.5, "absolute+exact"]
        for frame in received
    ), f"seek command not received: {received}"
    assert player.snapshot.position_ms == 5500, f"unexpected position: {player.snapshot}"
finally:
    player.close()
    server.close()
    app.processEvents()
"""
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["WIELD_QUIET"] = "1"
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script, server_name, str(tmp_path / "mpv.exe")],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=15.0,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        check=False,
    )
    assert proc.returncode == 0, f"Qt IPC bridge subprocess failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"


# =============================================================================
# 7. Real OS Lifetime Isolation (Windows Job Object / POSIX Process Group)
# =============================================================================


def test_real_os_process_launcher_terminates_cleanly_with_zero_orphans() -> None:
    if sys.platform == "win32":
        from wield.media.mpv_backend import WindowsJobObjectLauncher

        launcher = WindowsJobObjectLauncher()
        argv = [sys.executable, "-I", "-X", "utf8", "-c", "import time; time.sleep(30)"]
    else:
        launcher = PosixSubprocessLauncher()
        argv = [sys.executable, "-c", "import time; time.sleep(30)"]

    proc = launcher.spawn(argv)
    pid = proc.pid
    try:
        assert pid > 0
        assert proc.is_running is True
        assert psutil.pid_exists(pid) is True
        proc.terminate(timeout_sec=2.0)
        assert proc.is_running is False
    finally:
        proc.close()

    deadline = time.monotonic() + 2.0
    while psutil.pid_exists(pid) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not psutil.pid_exists(pid), f"Child process PID {pid} survived Job Object / group termination"
