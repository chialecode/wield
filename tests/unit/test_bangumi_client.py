"""Pure-Python offline loopback & privacy-lock tests for `wield.media.bangumi_client`."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sys
import threading
import time
from urllib.parse import urlsplit

import httpx
import pytest

from wield.core.config import NetworkConfig
from wield.media.bangumi_client import (
    BANGUMI_USER_AGENT,
    OFFICIAL_BANGUMI_API_BASE,
    BangumiApiClient,
    BangumiCancelledError,
    BangumiExtractProgress,
    extract_infobox_fields,
    parse_bangumi_subject_input,
)
from wield.media.network import OfflinePrivacyBlockedError
from wield.sdk.glossary_types import BangumiExtractOptions, GlossaryCategory


def test_bangumi_client_imports_without_pyside6() -> None:
    assert "PySide6" not in sys.modules
    assert OFFICIAL_BANGUMI_API_BASE == "https://api.bgm.tv"
    assert BANGUMI_USER_AGENT == "WIELD/wield (https://api.github.com/repositories/1516792026)"


@pytest.mark.parametrize(
    ("raw", "expected_id", "expected_kw"),
    [
        ("https://bgm.tv/subject/428735", 428735, ""),
        ("http://bangumi.tv/subject/428735/characters?tab=all#top", 428735, ""),
        ("https://chii.in/subject/428735/ep", 428735, ""),
        ("https://www.bgm.tv/subject/12345", 12345, ""),
        ("bgm.tv/subject/428735", 428735, ""),
        ("428735", 428735, ""),
        ("#428735", 428735, ""),
        ("subject/428735", 428735, ""),
        ("bgm:subject:428735", 428735, ""),
        ("BanG Dream It's MyGO", None, "BanG Dream It's MyGO"),
        ("https://example.invalid/subject/428735", None, "https://example.invalid/subject/428735"),
        ("   ", None, ""),
    ],
)
def test_parse_bangumi_subject_input_variants(raw: str, expected_id: int | None, expected_kw: str) -> None:
    assert parse_bangumi_subject_input(raw) == (expected_id, expected_kw)


def test_extract_infobox_fields_parses_cn_kana_romaji_and_split_nicknames() -> None:
    infobox = [
        {"key": "简体中文名", "value": "羊宫妃那"},
        {
            "key": "别名",
            "value": [
                {"k": "纯假名", "v": "ようみや ひな"},
                {"k": "罗马字", "v": "Youmiya Hina"},
                {"k": "昵称", "v": "羊ちゃん、ひなちゃん / 小羊"},
            ],
        },
    ]
    fields = extract_infobox_fields(infobox, primary_name="羊宮妃那", split_generic_aliases=True)
    assert fields.cn_name == "羊宫妃那"
    assert fields.reading == "ようみや ひな"
    assert fields.aliases == ("Youmiya Hina", "羊ちゃん", "ひなちゃん", "小羊")

    # Top-level mixed-case "Romaji" and list-valued cn/kana/romaji fallback
    list_infobox = [
        {"key": "简体中文名", "value": [{"v": "高松灯"}]},
        {"key": "纯假名", "value": [{"v": "たかまつ ともり"}]},
        {"key": "Romaji", "value": [{"v": "Takamatsu Tomori"}]},
    ]
    fields2 = extract_infobox_fields(list_infobox, primary_name="高松燈")
    assert fields2.cn_name == "高松灯"
    assert fields2.reading == "たかまつ ともり"
    romaji_only = extract_infobox_fields([{"key": "Romaji", "value": "Takamatsu Tomori"}], primary_name="高松燈")
    assert romaji_only.reading == "Takamatsu Tomori"


def test_bangumi_client_privacy_lock_blocks_non_loopback_with_zero_bytes() -> None:
    transport_calls: list[str] = []

    def _fail_if_called(request: httpx.Request) -> httpx.Response:
        transport_calls.append(str(request.url))
        return httpx.Response(200, json={})

    client = BangumiApiClient(
        privacy_lock_getter=lambda: True,
        network_config_getter=lambda: NetworkConfig(proxy_mode="custom", proxy_url="http://127.0.0.1:7890"),
        inner_transport=httpx.MockTransport(_fail_if_called),
    )
    assert client.base_url == OFFICIAL_BANGUMI_API_BASE

    with pytest.raises(OfflinePrivacyBlockedError):
        client.search_subjects("MyGO")
    with pytest.raises(OfflinePrivacyBlockedError):
        client.extract_subject_glossary(428735)
    assert transport_calls == [], "Privacy lock must block with 0 bytes before transport is ever touched"


@contextmanager
def _bangumi_loopback_server(*, detail_delay_sec: float = 0.0) -> Iterator[tuple[str, dict[str, object]]]:
    """Start a real loopback Bangumi API v0 stub server bound strictly to `127.0.0.1:0`."""
    state_lock = threading.Lock()
    stats: dict[str, object] = {
        "user_agents": [],
        "paths": [],
        "in_flight": 0,
        "peak_in_flight": 0,
    }

    fixtures_get: dict[str, tuple[int, object]] = {
        "/v0/subjects/428735": (
            200,
            {
                "id": 428735,
                "type": 2,
                "name": "BanG Dream! It's MyGO!!!!!",
                "name_cn": "BanG Dream! It's MyGO!!!!!",
                "date": "2023-06-29",
                "summary": "合成测试作品简介",
                "infobox": [
                    {"key": "中文名", "value": "迷途之子"},
                    {
                        "key": "别名",
                        "value": [
                            {"v": "マイゴ"},
                            {"v": "MyGO!!!!!"},
                        ],
                    },
                ],
            },
        ),
        "/v0/subjects/428735/characters": (
            200,
            [
                # Deliberately put 客串 first to verify 主角/配角 prioritization!
                {
                    "id": 9003,
                    "name": "客串路人",
                    "relation": "客串",
                    "actors": [{"id": 5003, "name": "客串声优"}],
                },
                {
                    "id": 9001,
                    "name": "高松燈",
                    "relation": "主角",
                    "actors": [{"id": 5001, "name": "羊宮妃那"}],
                },
                {
                    "id": 9002,
                    "name": "千早愛音",
                    "relation": "主角",
                    "actors": [{"id": 5002, "name": "立石凛"}],
                },
                {
                    "id": 9004,
                    "name": "長崎そよ",
                    "relation": "配角",
                    "actors": [{"id": 5001, "name": "羊宮妃那"}],  # shared actor to test dedup & multi-role notes
                },
            ],
        ),
        "/v0/characters/9001": (
            200,
            {
                "id": 9001,
                "name": "高松燈",
                "infobox": [
                    {"key": "简体中文名", "value": "高松灯"},
                    {
                        "key": "别名",
                        "value": [
                            {"k": "纯假名", "v": "たかまつ ともり"},
                            {"k": "罗马字", "v": "Takamatsu Tomori"},
                            {"k": "昵称", "v": "ともりん、灯宝"},
                        ],
                    },
                ],
            },
        ),
        # Deliberate HTTP 404 on character 9002 to verify resilient fallback!
        "/v0/characters/9002": (404, {"title": "Not Found"}),
        "/v0/characters/9004": (
            200,
            {
                "id": 9004,
                "name": "長崎そよ",
                "infobox": [
                    {"key": "简体中文名", "value": "长崎爽世"},
                    {"key": "别名", "value": [{"k": "纯假名", "v": "ながさき そよ"}]},
                ],
            },
        ),
        "/v0/persons/5001": (
            200,
            {
                "id": 5001,
                "name": "羊宮妃那",
                "infobox": [
                    {"key": "简体中文名", "value": "羊宫妃那"},
                    {
                        "key": "别名",
                        "value": [
                            {"k": "纯假名", "v": "ようみや ひな"},
                            {"k": "罗马字", "v": "Youmiya Hina"},
                            {"k": "昵称", "v": "羊ちゃん、ひなちゃん"},
                        ],
                    },
                ],
            },
        ),
        "/v0/persons/5002": (
            200,
            {
                "id": 5002,
                "name": "立石凛",
                "infobox": [
                    {"key": "简体中文名", "value": "立石凛"},
                    {"key": "别名", "value": [{"k": "纯假名", "v": "たていし りん"}, {"k": "昵称", "v": "りんちゃん"}]},
                ],
            },
        ),
        "/v0/subjects/428735/persons": (
            200,
            [
                {"id": 7001, "name": "柿本広大", "relation": "导演", "career": ["director"]},
                {"id": 7001, "name": "柿本広大", "relation": "音响监督", "career": ["director"]},
                {"id": 7002, "name": "綾奈ゆにこ", "relation": "系列构成", "career": ["writer"]},
                {"id": 7003, "name": "SANZIGEN", "relation": "动画制作", "career": ["studio"]},
            ],
        ),
    }

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def _record_enter(self, path: str) -> None:
            ua = self.headers.get("User-Agent", "")
            with state_lock:
                uas = stats["user_agents"]
                assert isinstance(uas, list)
                uas.append(ua)
                paths = stats["paths"]
                assert isinstance(paths, list)
                paths.append(path)
                cur = int(stats["in_flight"]) + 1  # type: ignore[arg-type]
                stats["in_flight"] = cur
                if cur > int(stats["peak_in_flight"]):  # type: ignore[arg-type]
                    stats["peak_in_flight"] = cur

        def _record_exit(self) -> None:
            with state_lock:
                stats["in_flight"] = max(0, int(stats["in_flight"]) - 1)  # type: ignore[arg-type]

        def _send_json(self, code: int, payload: object) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            self._record_enter(path)
            try:
                if detail_delay_sec > 0 and (path.startswith("/v0/characters/") or path.startswith("/v0/persons/")):
                    time.sleep(detail_delay_sec)
                code, payload = fixtures_get.get(path, (404, {"title": "Not Found"}))
                self._send_json(code, payload)
            finally:
                self._record_exit()

        def do_POST(self) -> None:
            path = urlsplit(self.path).path
            self._record_enter(path)
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                req_json = json.loads(raw.decode("utf-8"))
                if path == "/v0/search/subjects":
                    kw = str(req_json.get("keyword", "")).lower()
                    data = (
                        [
                            {
                                "id": 428735,
                                "type": 2,
                                "name": "BanG Dream! It's MyGO!!!!!",
                                "name_cn": "迷途之子",
                                "date": "2023-06-29",
                            }
                        ]
                        if "mygo" in kw
                        else []
                    )
                    self._send_json(200, {"data": data, "total": len(data), "limit": 10, "offset": 0})
                else:
                    self._send_json(404, {"title": "Not Found"})
            finally:
                self._record_exit()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, name="test-bangumi-stub", daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", stats
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_bangumi_loopback_search_four_layer_extraction_resilience_and_concurrency() -> None:
    with _bangumi_loopback_server(detail_delay_sec=0.02) as (base_url, stats):
        client = BangumiApiClient(
            base_url=base_url,
            privacy_lock_getter=lambda: False,
            network_config_getter=lambda: NetworkConfig(proxy_mode="direct"),
        )

        # 1. Keyword search
        found = client.search_subjects("MyGO", limit=5)
        assert len(found) == 1
        assert found[0].subject_id == 428735
        assert found[0].name_cn == "迷途之子"

        # 2. Full 4-layer extraction with max_characters=3 (keeps 主角+配角, drops 客串!),
        # include_staff=True, and max_staff=2.
        progress_events: list[BangumiExtractProgress] = []
        opts = BangumiExtractOptions(
            include_work=True,
            include_characters=True,
            include_seiyuu=True,
            include_staff=True,
            prioritize_main_roles=True,
            max_characters=3,
            max_staff=2,
            max_workers=2,
            request_delay_ms=0,
        )
        result = client.extract_subject_glossary(428735, options=opts, on_progress=progress_events.append)

        # Polite headers & bounded concurrency verified
        user_agents = stats["user_agents"]
        assert isinstance(user_agents, list) and len(user_agents) > 0
        assert all(ua == BANGUMI_USER_AGENT for ua in user_agents)
        assert int(stats["peak_in_flight"]) <= 2  # type: ignore[arg-type]
        assert len(progress_events) >= 4

        by_cat: dict[GlossaryCategory, list] = {}
        for entry in result.entries:
            by_cat.setdefault(entry.category, []).append(entry)

        # Layer (a) Work
        assert len(by_cat[GlossaryCategory.WORK]) == 1
        work = by_cat[GlossaryCategory.WORK][0]
        assert work.source_term == "BanG Dream! It's MyGO!!!!!"
        assert "マイゴ" in work.aliases

        # Layer (b) Characters: 主角/配角 prioritized over 客串, 404 character gracefully fell back with warning
        chars = by_cat[GlossaryCategory.CHARACTER]
        assert [c.source_term for c in chars] == ["高松燈", "千早愛音", "長崎そよ"]
        assert chars[0].target_term == "高松灯"
        assert chars[0].reading == "たかまつ ともり"
        assert "ともりん" in chars[0].aliases
        assert "CV: 羊宮妃那" in chars[0].notes
        assert chars[1].target_term == ""  # HTTP 404 fallback preserved base name
        assert any("9002" in w for w in result.warnings)

        # Layer (c) Seiyuu: deduplicated actors with multi-role notes & cleanly split nicknames
        seiyuu = by_cat[GlossaryCategory.SEIYUU]
        assert [s.source_term for s in seiyuu] == ["羊宮妃那", "立石凛"]
        assert seiyuu[0].target_term == "羊宫妃那"
        assert seiyuu[0].reading == "ようみや ひな"
        assert "羊ちゃん" in seiyuu[0].aliases and "ひなちゃん" in seiyuu[0].aliases
        assert "配音角色：高松燈、長崎そよ" == seiyuu[0].notes

        # Layer (d) Staff: grouped relations & capped at max_staff=2
        staff = by_cat[GlossaryCategory.STAFF]
        assert len(staff) == 2
        assert staff[0].source_term == "柿本広大"
        assert staff[0].notes == "导演、音响监督"
        assert staff[1].source_term == "綾奈ゆにこ"


def test_bangumi_extraction_cancellation_stops_cleanly() -> None:
    with _bangumi_loopback_server(detail_delay_sec=0.05) as (base_url, _stats):
        client = BangumiApiClient(base_url=base_url)
        cancel_ev = threading.Event()

        def _cancel_midway(prog: BangumiExtractProgress) -> None:
            if prog.stage == "work" and prog.completed == 1:
                cancel_ev.set()

        with pytest.raises(BangumiCancelledError):
            client.extract_subject_glossary(
                428735,
                options=BangumiExtractOptions(request_delay_ms=0),
                on_progress=_cancel_midway,
                cancel_event=cancel_ev,
            )
