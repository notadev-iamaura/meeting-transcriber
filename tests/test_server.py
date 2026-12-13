"""
FastAPI 백엔드 서버 테스트 모듈 (FastAPI Backend Server Test Module)

목적: api/server.py의 FastAPI 서버 기능을 검증한다.
주요 테스트:
    - 앱 생성 및 설정 확인
    - lifespan 이벤트 (startup/shutdown)
    - 헬스체크 엔드포인트 (/api/health)
    - CORS 미들웨어 설정
    - 정적 파일 서빙
    - 글로벌 예외 핸들러
의존성: pytest, httpx, fastapi (TestClient)
"""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from config import AppConfig, ServerConfig

# === 헬퍼 함수 ===


def _make_test_config(tmp_path: Path) -> AppConfig:
    """테스트용 AppConfig를 생성한다.

    Args:
        tmp_path: pytest 임시 디렉토리

    Returns:
        테스트용 AppConfig 인스턴스
    """
    from config import PathsConfig

    return AppConfig(
        paths=PathsConfig(base_dir=str(tmp_path)),
        server=ServerConfig(host="127.0.0.1", port=8765, log_level="warning"),
    )


# === TestAppCreation ===


class TestAppCreation:
    """앱 팩토리 및 기본 설정 테스트."""

    def test_create_app_기본_설정(self, tmp_path: Path) -> None:
        """create_app이 FastAPI 인스턴스를 올바르게 생성하는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config)

        assert app.title == "Recap API"
        assert app.version == "0.1.0"

    def test_create_app_config_state에_저장(self, tmp_path: Path) -> None:
        """create_app 후 app.state.config에 설정이 저장되는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config)

        assert app.state.config is config
        assert app.state.config.server.port == 8765

    def test_create_app_docs_url_설정(self, tmp_path: Path) -> None:
        """API 문서 URL이 /api/ 하위에 설정되는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config)

        assert app.docs_url == "/api/docs"
        assert app.redoc_url == "/api/redoc"
        assert app.openapi_url == "/api/openapi.json"


# === TestRuntimeProfile ===


class TestRuntimeProfile:
    """create_app 런타임 프로필 테스트."""

    def _get_runtime_patches(self) -> dict[str, MagicMock]:
        """런타임 컴포넌트 mock 딕셔너리를 생성한다.

        Returns:
            patch에 사용할 mock 딕셔너리.
        """
        mock_search_cls = MagicMock()
        mock_search = MagicMock()
        mock_search_cls.return_value = mock_search

        mock_chat_cls = MagicMock()
        mock_chat = MagicMock()
        mock_chat_cls.return_value = mock_chat

        mock_recorder_cls = MagicMock()
        mock_recorder = MagicMock()
        mock_recorder.cleanup = AsyncMock()
        mock_recorder_cls.return_value = mock_recorder

        mock_zoom_cls = MagicMock()
        mock_zoom = MagicMock()
        mock_zoom.start = AsyncMock()
        mock_zoom.stop = AsyncMock()
        mock_zoom.on_meeting_change = MagicMock()
        mock_zoom_cls.return_value = mock_zoom

        mock_thermal_cls = MagicMock()
        mock_thermal = MagicMock()
        mock_thermal_cls.return_value = mock_thermal

        mock_pipeline_cls = MagicMock()
        mock_pipeline = MagicMock()
        mock_pipeline_cls.return_value = mock_pipeline

        mock_watcher_cls = MagicMock()
        mock_watcher = MagicMock()
        mock_watcher.start = AsyncMock()
        mock_watcher.stop = AsyncMock()
        mock_watcher.scan_existing = AsyncMock(return_value=[])
        mock_watcher_cls.return_value = mock_watcher

        mock_processor_cls = MagicMock()
        mock_processor = MagicMock()
        mock_processor.start = AsyncMock()
        mock_processor.stop = AsyncMock()
        mock_processor_cls.return_value = mock_processor

        mock_stt_downloader_cls = MagicMock()
        mock_stt_downloader = MagicMock()
        mock_stt_downloader_cls.return_value = mock_stt_downloader

        return {
            "search_cls": mock_search_cls,
            "search": mock_search,
            "chat_cls": mock_chat_cls,
            "chat": mock_chat,
            "recorder_cls": mock_recorder_cls,
            "recorder": mock_recorder,
            "zoom_cls": mock_zoom_cls,
            "zoom": mock_zoom,
            "thermal_cls": mock_thermal_cls,
            "thermal": mock_thermal,
            "pipeline_cls": mock_pipeline_cls,
            "pipeline": mock_pipeline,
            "watcher_cls": mock_watcher_cls,
            "watcher": mock_watcher,
            "processor_cls": mock_processor_cls,
            "processor": mock_processor,
            "stt_downloader_cls": mock_stt_downloader_cls,
            "stt_downloader": mock_stt_downloader,
        }

    def test_create_app_runtime_profile_기본값_desktop(self, tmp_path: Path) -> None:
        """runtime_profile 기본값이 desktop이고 기존 호출 방식이 유지되는지 확인한다."""
        from inspect import signature

        from api.server import create_app

        param = signature(create_app).parameters["runtime_profile"]
        assert param.default == "desktop"

        config = _make_test_config(tmp_path)
        app = create_app(config)

        assert app.state.runtime_profile == "desktop"

    def test_desktop_기본값은_런타임_컴포넌트를_시작(self, tmp_path: Path) -> None:
        """기본 desktop 프로필이 기존 런타임 시작 동작을 유지하는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config)
        mocks = self._get_runtime_patches()

        with (
            patch("search.hybrid_search.HybridSearchEngine", mocks["search_cls"]),
            patch("search.chat.ChatEngine", mocks["chat_cls"]),
            patch("steps.recorder.AudioRecorder", mocks["recorder_cls"]),
            patch("ui.recording_notification.notify_recording_failure") as notify,
            patch("steps.zoom_detector.ZoomDetector", mocks["zoom_cls"]),
            patch("core.thermal_manager.ThermalManager", mocks["thermal_cls"]),
            patch("core.pipeline.PipelineManager", mocks["pipeline_cls"]),
            patch("core.watcher.FolderWatcher", mocks["watcher_cls"]),
            patch("core.orchestrator.JobProcessor", mocks["processor_cls"]),
            patch("core.stt_model_downloader.STTModelDownloader", mocks["stt_downloader_cls"]),
            TestClient(app),
        ):
            assert app.state.runtime_profile == "desktop"
            assert app.state.recorder is mocks["recorder"]
            mocks["recorder"].on_capture_failure.assert_called_once()
            mocks["recorder"].get_status.return_value = {"last_error": {"phase": "startup"}}
            mocks["recorder"].on_capture_failure.call_args.args[0]()
            notify.assert_called_once_with("startup")
            assert app.state.zoom_detector is mocks["zoom"]
            mocks["zoom"].bind_recorder.assert_called_once_with(mocks["recorder"])
            assert app.state.folder_watcher is mocks["watcher"]
            assert app.state.job_processor is mocks["processor"]
            assert (
                mocks["pipeline_cls"].call_args.kwargs["model_manager"] is app.state.model_manager
            )

        mocks["recorder_cls"].assert_called_once()
        mocks["zoom_cls"].assert_called_once()
        mocks["watcher"].start.assert_awaited_once()
        mocks["processor"].start.assert_awaited_once()

    def test_api_test_프로필은_무거운_런타임을_시작하지_않음(self, tmp_path: Path) -> None:
        """api-test 프로필이 API 공유 리소스만 유지하고 런타임 워커를 건너뛰는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")
        mocks = self._get_runtime_patches()

        with (
            patch("search.hybrid_search.HybridSearchEngine", mocks["search_cls"]),
            patch("search.chat.ChatEngine", mocks["chat_cls"]),
            patch("steps.recorder.AudioRecorder", mocks["recorder_cls"]),
            patch("steps.zoom_detector.ZoomDetector", mocks["zoom_cls"]),
            patch("core.thermal_manager.ThermalManager", mocks["thermal_cls"]),
            patch("core.pipeline.PipelineManager", mocks["pipeline_cls"]),
            patch("core.watcher.FolderWatcher", mocks["watcher_cls"]),
            patch("core.orchestrator.JobProcessor", mocks["processor_cls"]),
            patch("core.stt_model_downloader.STTModelDownloader", mocks["stt_downloader_cls"]),
            TestClient(app) as client,
        ):
            response = client.get("/api/health")

            assert response.status_code == 200
            assert hasattr(app.state, "job_queue")
            assert app.state.job_queue is not None
            assert hasattr(app.state, "ws_manager")
            assert app.state.ws_manager is not None
            assert app.state.recorder is None
            assert app.state.zoom_detector is None
            assert app.state.thermal_manager is None
            assert app.state.pipeline_manager is None
            assert app.state.folder_watcher is None
            assert app.state.job_processor is None

        mocks["recorder_cls"].assert_not_called()
        mocks["zoom_cls"].assert_not_called()
        mocks["thermal_cls"].assert_not_called()
        mocks["pipeline_cls"].assert_not_called()
        mocks["watcher_cls"].assert_not_called()
        mocks["processor_cls"].assert_not_called()

    def test_unit_test_프로필은_api_test와_동일하게_경량화(self, tmp_path: Path) -> None:
        """unit-test 프로필도 테스트용 경량 런타임으로 동작하는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="unit-test")
        mocks = self._get_runtime_patches()

        with (
            patch("search.hybrid_search.HybridSearchEngine", mocks["search_cls"]),
            patch("search.chat.ChatEngine", mocks["chat_cls"]),
            patch("core.thermal_manager.ThermalManager", mocks["thermal_cls"]),
            patch("core.pipeline.PipelineManager", mocks["pipeline_cls"]),
            patch("core.watcher.FolderWatcher", mocks["watcher_cls"]),
            patch("core.orchestrator.JobProcessor", mocks["processor_cls"]),
            patch("core.stt_model_downloader.STTModelDownloader", mocks["stt_downloader_cls"]),
            TestClient(app),
        ):
            assert app.state.runtime_profile == "unit-test"
            assert app.state.folder_watcher is None
            assert app.state.job_processor is None

        mocks["thermal_cls"].assert_not_called()
        mocks["pipeline_cls"].assert_not_called()
        mocks["watcher_cls"].assert_not_called()
        mocks["processor_cls"].assert_not_called()


# === TestHealthEndpoint ===


class TestHealthEndpoint:
    """헬스체크 엔드포인트 테스트."""

    def test_health_check_정상_응답(self, tmp_path: Path) -> None:
        """GET /api/health가 200 OK와 상태 정보를 반환하는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")

        with (
            patch("search.hybrid_search.HybridSearchEngine", return_value=MagicMock()),
            patch("search.chat.ChatEngine", return_value=MagicMock()),
            TestClient(app) as client,
        ):
            response = client.get("/api/health")

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "ok"
        assert data["version"] == "0.1.0"
        assert "uptime_seconds" in data

    def test_health_check_uptime_양수(self, tmp_path: Path) -> None:
        """서버 시작 후 uptime이 0 이상인지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")

        with (
            patch("search.hybrid_search.HybridSearchEngine", return_value=MagicMock()),
            patch("search.chat.ChatEngine", return_value=MagicMock()),
            TestClient(app) as client,
        ):
            response = client.get("/api/health")

        data = response.json()
        assert data["uptime_seconds"] >= 0.0

    def test_health_check_json_content_type(self, tmp_path: Path) -> None:
        """헬스체크 응답의 Content-Type이 JSON인지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")

        with (
            patch("search.hybrid_search.HybridSearchEngine", return_value=MagicMock()),
            patch("search.chat.ChatEngine", return_value=MagicMock()),
            TestClient(app) as client,
        ):
            response = client.get("/api/health")

        assert "application/json" in response.headers["content-type"]


# === TestCORS ===


class TestCORS:
    """CORS 미들웨어 설정 테스트."""

    def test_cors_localhost_허용(self, tmp_path: Path) -> None:
        """localhost 오리진에서의 요청이 허용되는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")

        with TestClient(app) as client:
            response = client.options(
                "/api/health",
                headers={
                    "Origin": "http://localhost:8765",
                    "Access-Control-Request-Method": "GET",
                },
            )

        # CORS preflight 응답에 허용 오리진이 포함되어야 함
        assert response.status_code == 200
        assert response.headers.get("access-control-allow-origin") == "http://localhost:8765"

    def test_cors_127_0_0_1_허용(self, tmp_path: Path) -> None:
        """127.0.0.1 오리진에서의 요청이 허용되는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")

        with TestClient(app) as client:
            response = client.options(
                "/api/health",
                headers={
                    "Origin": "http://127.0.0.1:8765",
                    "Access-Control-Request-Method": "GET",
                },
            )

        assert response.status_code == 200
        assert response.headers.get("access-control-allow-origin") == "http://127.0.0.1:8765"

    def test_cors_외부_오리진_차단(self, tmp_path: Path) -> None:
        """외부 오리진에서의 요청이 차단되는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")

        with TestClient(app) as client:
            response = client.options(
                "/api/health",
                headers={
                    "Origin": "http://evil.example.com",
                    "Access-Control-Request-Method": "GET",
                },
            )

        # 외부 오리진은 access-control-allow-origin 헤더가 없어야 함
        assert response.headers.get("access-control-allow-origin") is None

    def test_cors_허용_메서드_제한(self, tmp_path: Path) -> None:
        """GET, POST, DELETE만 허용되는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")

        with TestClient(app) as client:
            response = client.options(
                "/api/health",
                headers={
                    "Origin": "http://localhost:8765",
                    "Access-Control-Request-Method": "GET",
                },
            )

        allow_methods = response.headers.get("access-control-allow-methods", "")
        assert "GET" in allow_methods
        assert "POST" in allow_methods
        assert "DELETE" in allow_methods


# === TestStaticFiles ===


class TestStaticFiles:
    """정적 파일 서빙 테스트."""

    def test_정적_파일_디렉토리_존재시_마운트(
        self,
        tmp_path: Path,
    ) -> None:
        """ui/web/ 디렉토리가 존재하면 /static에 마운트되는지 확인한다."""
        from api.server import _STATIC_DIR, create_app

        config = _make_test_config(tmp_path)

        # 정적 파일 디렉토리와 테스트 파일 생성
        static_dir = _STATIC_DIR
        if not static_dir.is_dir():
            # 테스트용 임시 정적 디렉토리를 패치
            test_static = tmp_path / "static"
            test_static.mkdir()
            (test_static / "test.txt").write_text("hello", encoding="utf-8")

            with patch("api.server._STATIC_DIR", test_static):
                app = create_app(config, runtime_profile="api-test")

            with TestClient(app) as client:
                response = client.get("/static/test.txt")

            assert response.status_code == 200
            assert response.text == "hello"
        else:
            # 실제 ui/web/ 존재 시 마운트 확인
            app = create_app(config, runtime_profile="api-test")
            # 마운트 확인 (라우트 목록에 /static 존재)
            route_paths = [route.path for route in app.routes if hasattr(route, "path")]
            assert any("/static" in p for p in route_paths)

    def test_정적_파일_디렉토리_미존재시_경고(
        self,
        tmp_path: Path,
    ) -> None:
        """ui/web/ 디렉토리가 없으면 경고 로그만 출력하는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)

        # 존재하지 않는 경로로 패치
        nonexistent = tmp_path / "nonexistent_static"

        with patch("api.server._STATIC_DIR", nonexistent):
            app = create_app(config, runtime_profile="api-test")

        # /static 라우트가 마운트되지 않아야 함
        route_paths = [getattr(route, "path", "") for route in app.routes]
        assert not any(p.startswith("/static") for p in route_paths)

    def test_정적_html_파일_서빙(self, tmp_path: Path) -> None:
        """HTML 정적 파일이 올바르게 서빙되는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)

        # 테스트용 HTML 파일 생성
        test_static = tmp_path / "web"
        test_static.mkdir()
        html_content = "<html><body>테스트</body></html>"
        (test_static / "index.html").write_text(
            html_content,
            encoding="utf-8",
        )

        with patch("api.server._STATIC_DIR", test_static):
            app = create_app(config, runtime_profile="api-test")

        with TestClient(app) as client:
            response = client.get("/static/index.html")

        assert response.status_code == 200
        assert "테스트" in response.text

    def test_web_dist_디렉토리_미존재시_app_assets_마운트_안함(
        self,
        tmp_path: Path,
    ) -> None:
        """ui/web-dist가 없으면 React/Vite 산출물 라우트를 만들지 않는다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        nonexistent = tmp_path / "missing-web-dist"

        with patch("api.server._WEB_DIST_DIR", nonexistent):
            app = create_app(config, runtime_profile="api-test")

        route_paths = [getattr(route, "path", "") for route in app.routes]
        assert not any(path.startswith("/app-assets") for path in route_paths)

        with TestClient(app) as client:
            response = client.get("/app-assets/assets/missing.js")

        assert response.status_code == 404

    def test_web_dist_디렉토리_존재시_app_assets_서빙(
        self,
        tmp_path: Path,
    ) -> None:
        """ui/web-dist가 있으면 /app-assets에서 no-cache로 서빙한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        web_dist = tmp_path / "web-dist"
        assets_dir = web_dist / "assets"
        assets_dir.mkdir(parents=True)
        (assets_dir / "pilot.js").write_text(
            'console.log("pilot");\n',
            encoding="utf-8",
        )

        with patch("api.server._WEB_DIST_DIR", web_dist):
            app = create_app(config, runtime_profile="api-test")

        route_paths = [getattr(route, "path", "") for route in app.routes]
        assert "/app-assets" in route_paths

        with TestClient(app) as client:
            response = client.get("/app-assets/assets/pilot.js")

        assert response.status_code == 200
        assert 'console.log("pilot")' in response.text
        assert response.headers["cache-control"] == (
            "no-store, no-cache, must-revalidate, max-age=0"
        )
        assert response.headers["pragma"] == "no-cache"

    def test_web_dist_app_assets는_spa_catch_all과_충돌하지_않음(
        self,
        tmp_path: Path,
    ) -> None:
        """/app-assets는 /app catch-all 밖에서 실제 asset을 반환한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        static_dir = tmp_path / "web"
        static_dir.mkdir()
        (static_dir / "index.html").write_text("<html>SPA</html>", encoding="utf-8")
        (static_dir / "legacy.js").write_text("window.legacy = true;\n", encoding="utf-8")
        web_dist = tmp_path / "web-dist"
        web_dist.mkdir()
        (web_dist / "island.js").write_text("export const island = true;\n", encoding="utf-8")

        with (
            patch("api.server._STATIC_DIR", static_dir),
            patch("api.server._WEB_DIST_DIR", web_dist),
        ):
            app = create_app(config, runtime_profile="api-test")

        with TestClient(app) as client:
            asset_response = client.get("/app-assets/island.js")
            spa_response = client.get("/app/island.js")
            static_response = client.get("/static/legacy.js")
            health_response = client.get("/api/health")

        assert asset_response.status_code == 200
        assert "export const island" in asset_response.text
        assert asset_response.headers["content-type"].startswith("text/javascript")
        assert spa_response.status_code == 200
        assert spa_response.text == "<html>SPA</html>"
        assert static_response.status_code == 200
        assert "window.legacy" in static_response.text
        assert health_response.status_code == 200


# === TestLifespan ===


class TestLifespan:
    """lifespan 이벤트 (startup/shutdown) 테스트."""

    @pytest.mark.parametrize("failure", ["serving", "cleanup"])
    async def test_error_does_not_skip_queue_shutdown(self, tmp_path: Path, failure: str) -> None:
        """서버 실행이나 다른 구성요소 정리가 실패해도 큐와 하트비트는 종료한다."""
        from api.server import create_app

        app = create_app(_make_test_config(tmp_path), runtime_profile="api-test")
        with pytest.raises(RuntimeError, match="injected failure"):
            async with app.router.lifespan_context(app):
                queue = app.state.job_queue.queue
                heartbeat = app.state.ws_manager._heartbeat_task
                if failure == "serving":
                    raise RuntimeError("injected failure")
                app.state.folder_watcher = AsyncMock()
                app.state.folder_watcher.stop.side_effect = RuntimeError("injected failure")

        assert not queue._initialized
        assert not queue._all_conns
        assert heartbeat.done()

    def test_startup시_job_queue_초기화(self, tmp_path: Path) -> None:
        """서버 시작 시 JobQueue가 초기화되고 app.state에 저장되는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")

        with TestClient(app) as _client:
            # lifespan startup 완료 후 state 확인
            assert hasattr(app.state, "job_queue")
            assert app.state.job_queue is not None

    def test_startup시_start_time_설정(self, tmp_path: Path) -> None:
        """서버 시작 시 start_time이 설정되는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")

        before = time.time()

        with TestClient(app) as _client:
            assert hasattr(app.state, "start_time")
            assert app.state.start_time >= before

    def test_shutdown시_job_queue_종료(self, tmp_path: Path) -> None:
        """서버 종료 시 JobQueue 연결이 닫히는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")

        with TestClient(app):
            queue = app.state.job_queue
            assert queue is not None

        # TestClient __exit__ 후 lifespan shutdown 실행됨
        # JobQueue 내부 모든 conn 이 닫히고 _initialized=False 이어야 함
        # (per-thread connection 패턴: _conn 단일 필드는 더 이상 존재하지 않음)
        assert queue.queue._initialized is False
        assert queue.queue._all_conns == []

    def test_lifespan_db_파일_생성(self, tmp_path: Path) -> None:
        """lifespan startup 후 pipeline.db 파일이 생성되는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")

        with TestClient(app):
            db_path = config.paths.resolved_pipeline_db
            assert db_path.exists()


# === TestLifespanPartialFailure ===


class TestLifespanPartialFailure:
    """lifespan 부분 초기화 실패 테스트.

    검색/Chat 엔진은 startup 이 아니라 요청 시점에 지연 초기화된다.
    """

    def test_health는_search_chat_엔진을_초기화하지_않음(self, tmp_path: Path) -> None:
        """헬스체크는 검색/Chat 엔진 생성 없이 응답한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")

        with (
            patch("search.hybrid_search.HybridSearchEngine") as mock_search_cls,
            patch("search.chat.ChatEngine") as mock_chat_cls,
            TestClient(app) as client,
        ):
            response = client.get("/api/health")
            assert response.status_code == 200
            assert app.state.search_engine is None
            assert app.state.chat_engine is None
            assert hasattr(app.state, "search_engine_lock")
            assert hasattr(app.state, "chat_engine_lock")
            mock_search_cls.assert_not_called()
            mock_chat_cls.assert_not_called()

    def test_search_engine_지연_초기화_실패는_503(self, tmp_path: Path) -> None:
        """HybridSearchEngine 생성 실패는 검색 의존성에서 503으로 드러난다."""
        from api.dependencies import get_search_engine
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")

        with (
            patch(
                "search.hybrid_search.HybridSearchEngine",
                side_effect=RuntimeError("검색 엔진 초기화 실패"),
            ),
            TestClient(app),
        ):
            request = MagicMock()
            request.app = app
            with pytest.raises(HTTPException) as exc_info:
                get_search_engine(request)
            assert exc_info.value.status_code == 503
            assert exc_info.value.detail == "검색 엔진이 초기화되지 않았습니다."
            assert app.state.search_engine is None

    def test_chat_engine_지연_초기화는_search_engine을_공유(self, tmp_path: Path) -> None:
        """ChatEngine 지연 생성 시 기존 검색 엔진을 주입해 중복 생성을 피한다."""
        from api.dependencies import get_chat_engine
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")
        search_engine = MagicMock()
        chat_engine = MagicMock()

        with (
            patch(
                "search.hybrid_search.HybridSearchEngine", return_value=search_engine
            ) as search_cls,
            patch("search.chat.ChatEngine", return_value=chat_engine) as chat_cls,
            TestClient(app),
        ):
            request = MagicMock()
            request.app = app
            assert get_chat_engine(request) is chat_engine
            assert app.state.search_engine is search_engine
            assert app.state.chat_engine is chat_engine
            search_cls.assert_called_once_with(
                config=config, model_manager=app.state.model_manager
            )
            chat_cls.assert_called_once_with(
                config=config, search_engine=search_engine, model_manager=app.state.model_manager
            )

    def test_chat_engine_지연_초기화_실패는_503(self, tmp_path: Path) -> None:
        """ChatEngine 생성 실패는 Chat 의존성에서 503으로 드러난다."""
        from api.dependencies import get_chat_engine
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")

        with (
            patch("search.hybrid_search.HybridSearchEngine", return_value=MagicMock()),
            patch("search.chat.ChatEngine", side_effect=RuntimeError("Chat 엔진 초기화 실패")),
            TestClient(app),
        ):
            request = MagicMock()
            request.app = app
            with pytest.raises(HTTPException) as exc_info:
                get_chat_engine(request)
            assert exc_info.value.status_code == 503
            assert exc_info.value.detail == "Chat 엔진이 초기화되지 않았습니다."
            assert app.state.chat_engine is None

    def test_search_engine_동시_첫_요청에서도_한번만_생성(self, tmp_path: Path) -> None:
        """동시 첫 접근에서도 HybridSearchEngine은 1회만 생성된다."""
        from api.dependencies import get_search_engine
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")
        search_engine = MagicMock()

        with (
            patch(
                "search.hybrid_search.HybridSearchEngine", return_value=search_engine
            ) as search_cls,
            TestClient(app),
            ThreadPoolExecutor(max_workers=4) as executor,
        ):
            requests = []
            for _ in range(4):
                request = MagicMock()
                request.app = app
                requests.append(request)
            results = list(executor.map(get_search_engine, requests))

        assert results == [search_engine, search_engine, search_engine, search_engine]
        search_cls.assert_called_once_with(config=config, model_manager=app.state.model_manager)


# === TestExceptionHandler ===


class TestExceptionHandler:
    """글로벌 예외 핸들러 테스트."""

    def test_처리되지_않은_예외_500_응답(self, tmp_path: Path) -> None:
        """처리되지 않은 예외 발생 시 500 JSON 응답을 반환하는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")

        # 의도적으로 예외를 발생시키는 엔드포인트 추가
        @app.get("/api/test-error")
        async def raise_error() -> None:
            """테스트용 예외 발생 엔드포인트."""
            raise RuntimeError("테스트 에러")

        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.get("/api/test-error")

        assert response.status_code == 500
        data = response.json()
        assert "error" in data
        assert data["error"] == "서버 내부 오류가 발생했습니다."

    def test_500_응답에_detail_미포함(self, tmp_path: Path) -> None:
        """500 에러 응답에 예외 상세 정보가 노출되지 않아야 한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")

        @app.get("/api/test-error-detail")
        async def raise_error() -> None:
            """테스트용 예외 발생 엔드포인트."""
            raise RuntimeError("내부 비밀 정보가 담긴 에러")

        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.get("/api/test-error-detail")

        assert response.status_code == 500
        data = response.json()
        # 응답에 detail 필드가 없어야 함 (내부 에러 정보 비노출)
        assert "detail" not in data
        # 예외 메시지 원문이 응답에 포함되지 않아야 함
        assert "내부 비밀 정보가 담긴 에러" not in str(data)

    def test_예외_응답_json_형식(self, tmp_path: Path) -> None:
        """예외 응답의 Content-Type이 JSON인지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")

        @app.get("/api/test-error-json")
        async def raise_error() -> None:
            """테스트용 예외 발생 엔드포인트."""
            raise ValueError("JSON 테스트")

        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.get("/api/test-error-json")

        assert "application/json" in response.headers["content-type"]


# === TestServerConfig ===


class TestServerConfig:
    """서버 설정 관련 테스트."""

    def test_커스텀_포트_설정(self, tmp_path: Path) -> None:
        """커스텀 포트가 설정에 반영되는지 확인한다."""
        from config import PathsConfig

        config = AppConfig(
            paths=PathsConfig(base_dir=str(tmp_path)),
            server=ServerConfig(host="127.0.0.1", port=9999),
        )

        from api.server import create_app

        app = create_app(config)

        assert app.state.config.server.port == 9999

    def test_호스트_127_0_0_1_설정(self, tmp_path: Path) -> None:
        """서버 호스트가 127.0.0.1로 고정되는지 확인한다."""
        config = _make_test_config(tmp_path)

        assert config.server.host == "127.0.0.1"

    def test_기본_로그_레벨_info(self) -> None:
        """기본 로그 레벨이 info인지 확인한다."""
        config = ServerConfig()

        assert config.log_level == "info"


# === TestNotFoundRoute ===


class TestNotFoundRoute:
    """존재하지 않는 경로 접근 테스트."""

    def test_존재하지_않는_API_경로_404(self, tmp_path: Path) -> None:
        """존재하지 않는 API 경로 접근 시 404를 반환하는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        app = create_app(config, runtime_profile="api-test")

        with TestClient(app) as client:
            response = client.get("/api/nonexistent")

        assert response.status_code == 404


# === TestSPARouting ===


class TestSPARouting:
    """SPA 라우팅 테스트.

    /app 및 /app/{path} 요청에 index.html을 반환하는지 확인한다.
    """

    def test_app_루트_200(self, tmp_path: Path) -> None:
        """GET /app이 200 OK를 반환하는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)

        test_static = tmp_path / "web"
        test_static.mkdir()
        (test_static / "index.html").write_text(
            "<html><body>SPA</body></html>",
            encoding="utf-8",
        )

        with patch("api.server._STATIC_DIR", test_static):
            app = create_app(config, runtime_profile="api-test")

        with TestClient(app) as client:
            response = client.get("/app")

        assert response.status_code == 200

    def test_app_viewer_경로_200(self, tmp_path: Path) -> None:
        """GET /app/viewer/123이 200 OK를 반환하는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)

        test_static = tmp_path / "web"
        test_static.mkdir()
        (test_static / "index.html").write_text("<html>SPA</html>", encoding="utf-8")

        with patch("api.server._STATIC_DIR", test_static):
            app = create_app(config, runtime_profile="api-test")

        with TestClient(app) as client:
            response = client.get("/app/viewer/meeting-123")

        assert response.status_code == 200

    def test_app_chat_경로_200(self, tmp_path: Path) -> None:
        """GET /app/chat이 200 OK를 반환하는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)

        test_static = tmp_path / "web"
        test_static.mkdir()
        (test_static / "index.html").write_text("<html>SPA</html>", encoding="utf-8")

        with patch("api.server._STATIC_DIR", test_static):
            app = create_app(config, runtime_profile="api-test")

        with TestClient(app) as client:
            response = client.get("/app/chat")

        assert response.status_code == 200

    def test_app_깊은_경로_200(self, tmp_path: Path) -> None:
        """GET /app/a/b/c가 200 OK를 반환하는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)

        test_static = tmp_path / "web"
        test_static.mkdir()
        (test_static / "index.html").write_text("<html>SPA</html>", encoding="utf-8")

        with patch("api.server._STATIC_DIR", test_static):
            app = create_app(config, runtime_profile="api-test")

        with TestClient(app) as client:
            response = client.get("/app/a/b/c")

        assert response.status_code == 200

    def test_app_content_type_html(self, tmp_path: Path) -> None:
        """SPA 응답의 Content-Type이 HTML인지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)

        test_static = tmp_path / "web"
        test_static.mkdir()
        (test_static / "index.html").write_text("<html>SPA</html>", encoding="utf-8")

        with patch("api.server._STATIC_DIR", test_static):
            app = create_app(config, runtime_profile="api-test")

        with TestClient(app) as client:
            response = client.get("/app")

        assert "text/html" in response.headers["content-type"]

    def test_api_경로_영향_없음(self, tmp_path: Path) -> None:
        """SPA 라우팅이 기존 API 경로에 영향을 주지 않는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)

        test_static = tmp_path / "web"
        test_static.mkdir()
        (test_static / "index.html").write_text("<html>SPA</html>", encoding="utf-8")

        with patch("api.server._STATIC_DIR", test_static):
            app = create_app(config, runtime_profile="api-test")

        with TestClient(app) as client:
            response = client.get("/api/health")

        assert response.status_code == 200
        assert response.json()["status"] == "ok"

    def test_index_html_없을때_404(self, tmp_path: Path) -> None:
        """index.html이 존재하지 않으면 404를 반환하는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)

        # 디렉토리는 존재하지만 index.html이 없는 경우
        test_static = tmp_path / "web_empty"
        test_static.mkdir()

        with patch("api.server._STATIC_DIR", test_static):
            app = create_app(config, runtime_profile="api-test")

        with TestClient(app) as client:
            response = client.get("/app")

        assert response.status_code == 404


# === TestLifespanOrchestration ===


class TestLifespanOrchestration:
    """lifespan 오케스트레이션 통합 테스트.

    ThermalManager, PipelineManager, FolderWatcher, JobProcessor가
    lifespan에서 올바르게 초기화/정리되는지 확인한다.
    모든 컴포넌트는 mock으로 대체하여 부작용을 방지한다.
    """

    def _get_orchestration_patches(self) -> dict[str, MagicMock]:
        """오케스트레이션 4개 컴포넌트의 공통 패치를 반환한다.

        Returns:
            패치에 사용할 mock 딕셔너리
        """
        # ThermalManager mock
        mock_thermal_cls = MagicMock()
        mock_thermal_instance = MagicMock()
        mock_thermal_cls.return_value = mock_thermal_instance

        # PipelineManager mock
        mock_pipeline_cls = MagicMock()
        mock_pipeline_instance = MagicMock()
        mock_pipeline_cls.return_value = mock_pipeline_instance

        # FolderWatcher mock
        mock_watcher_cls = MagicMock()
        mock_watcher_instance = MagicMock()
        mock_watcher_instance.start = AsyncMock()
        mock_watcher_instance.stop = AsyncMock()
        mock_watcher_instance.scan_existing = AsyncMock(return_value=[])
        mock_watcher_cls.return_value = mock_watcher_instance

        # JobProcessor mock
        mock_processor_cls = MagicMock()
        mock_processor_instance = MagicMock()
        mock_processor_instance.start = AsyncMock()
        mock_processor_instance.stop = AsyncMock()
        mock_processor_cls.return_value = mock_processor_instance

        return {
            "thermal_cls": mock_thermal_cls,
            "thermal": mock_thermal_instance,
            "pipeline_cls": mock_pipeline_cls,
            "pipeline": mock_pipeline_instance,
            "watcher_cls": mock_watcher_cls,
            "watcher": mock_watcher_instance,
            "processor_cls": mock_processor_cls,
            "processor": mock_processor_instance,
        }

    def test_thermal_manager_초기화(self, tmp_path: Path) -> None:
        """lifespan 후 app.state.thermal_manager가 존재하는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        config.recording.enabled = False
        app = create_app(config)
        mocks = self._get_orchestration_patches()

        with (
            patch(
                "core.thermal_manager.ThermalManager",
                mocks["thermal_cls"],
            ),
            patch(
                "core.pipeline.PipelineManager",
                mocks["pipeline_cls"],
            ),
            patch(
                "core.watcher.FolderWatcher",
                mocks["watcher_cls"],
            ),
            patch(
                "core.orchestrator.JobProcessor",
                mocks["processor_cls"],
            ),
            TestClient(app) as _client,
        ):
            assert hasattr(app.state, "thermal_manager")
            assert app.state.thermal_manager is not None

    def test_folder_watcher_초기화_및_시작(self, tmp_path: Path) -> None:
        """app.state.folder_watcher가 존재하고 start가 호출되었는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        config.recording.enabled = False
        app = create_app(config)
        mocks = self._get_orchestration_patches()

        with (
            patch(
                "core.thermal_manager.ThermalManager",
                mocks["thermal_cls"],
            ),
            patch(
                "core.pipeline.PipelineManager",
                mocks["pipeline_cls"],
            ),
            patch(
                "core.watcher.FolderWatcher",
                mocks["watcher_cls"],
            ),
            patch(
                "core.orchestrator.JobProcessor",
                mocks["processor_cls"],
            ),
            TestClient(app) as _client,
        ):
            assert hasattr(app.state, "folder_watcher")
            assert app.state.folder_watcher is not None
            mocks["watcher"].start.assert_called_once()

    def test_folder_watcher_start_실패시_scan하지_않고_부분상태_정리(
        self,
        tmp_path: Path,
    ) -> None:
        """observer start 실패 객체를 startup scan에 재사용하지 않는다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        config.recording.enabled = False
        app = create_app(config)
        mocks = self._get_orchestration_patches()
        mocks["watcher"].start.side_effect = RuntimeError("observer start failed")

        with (
            patch("core.thermal_manager.ThermalManager", mocks["thermal_cls"]),
            patch("core.pipeline.PipelineManager", mocks["pipeline_cls"]),
            patch("core.watcher.FolderWatcher", mocks["watcher_cls"]),
            patch("core.orchestrator.JobProcessor", mocks["processor_cls"]),
            TestClient(app) as client,
        ):
            assert client.get("/api/health").status_code == 200
            assert app.state.folder_watcher is None
            assert app.state.startup_scan_status == "unavailable"
            mocks["watcher"].scan_existing.assert_not_awaited()
            mocks["watcher"].stop.assert_awaited_once()
            mocks["processor"].start.assert_awaited_once()

    def test_pipeline_manager_초기화(self, tmp_path: Path) -> None:
        """app.state.pipeline_manager가 존재하는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        config.recording.enabled = False
        app = create_app(config)
        mocks = self._get_orchestration_patches()

        with (
            patch(
                "core.thermal_manager.ThermalManager",
                mocks["thermal_cls"],
            ),
            patch(
                "core.pipeline.PipelineManager",
                mocks["pipeline_cls"],
            ),
            patch(
                "core.watcher.FolderWatcher",
                mocks["watcher_cls"],
            ),
            patch(
                "core.orchestrator.JobProcessor",
                mocks["processor_cls"],
            ),
            TestClient(app) as _client,
        ):
            assert hasattr(app.state, "pipeline_manager")
            assert app.state.pipeline_manager is not None

    def test_job_processor_초기화_및_시작(self, tmp_path: Path) -> None:
        """app.state.job_processor가 존재하고 start가 호출되었는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        config.recording.enabled = False
        app = create_app(config)
        mocks = self._get_orchestration_patches()

        with (
            patch(
                "core.thermal_manager.ThermalManager",
                mocks["thermal_cls"],
            ),
            patch(
                "core.pipeline.PipelineManager",
                mocks["pipeline_cls"],
            ),
            patch(
                "core.watcher.FolderWatcher",
                mocks["watcher_cls"],
            ),
            patch(
                "core.orchestrator.JobProcessor",
                mocks["processor_cls"],
            ),
            TestClient(app) as _client,
        ):
            assert hasattr(app.state, "job_processor")
            assert app.state.job_processor is not None
            mocks["processor"].start.assert_called_once()

    def test_기존_파일_스캔_중에도_HTTP는_먼저_readiness(self, tmp_path: Path) -> None:
        """220건 스캔이 느려도 API는 5초 예산 안에 응답한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        config.recording.enabled = False
        app = create_app(config)
        mocks = self._get_orchestration_patches()
        scan_started = threading.Event()
        scan_release = threading.Event()

        async def _slow_scan() -> list[int]:
            scan_started.set()
            await asyncio.to_thread(scan_release.wait)
            return []

        mocks["watcher"].scan_existing.side_effect = _slow_scan
        started_at = time.monotonic()
        try:
            with (
                patch("core.thermal_manager.ThermalManager", mocks["thermal_cls"]),
                patch("core.pipeline.PipelineManager", mocks["pipeline_cls"]),
                patch("core.watcher.FolderWatcher", mocks["watcher_cls"]),
                patch("core.orchestrator.JobProcessor", mocks["processor_cls"]),
                TestClient(app) as client,
            ):
                startup_elapsed = time.monotonic() - started_at
                assert scan_started.wait(timeout=1.0)
                assert startup_elapsed < 5.0
                assert client.get("/api/health").status_code == 200
                assert client.get("/api/status").status_code == 200
                assert app.state.startup_scan_status == "running"
                mocks["processor"].start.assert_not_awaited()

                scan_release.set()
                deadline = time.monotonic() + 1.0
                while mocks["processor"].start.await_count == 0 and time.monotonic() < deadline:
                    time.sleep(0.01)
                mocks["processor"].start.assert_awaited_once()
        finally:
            scan_release.set()

    def test_startup_scan_실패해도_JobProcessor는_시작(self, tmp_path: Path) -> None:
        """파일 하나의 startup 감사 실패가 큐 소비자를 영구 정지하지 않는다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        config.recording.enabled = False
        app = create_app(config)
        mocks = self._get_orchestration_patches()
        mocks["watcher"].scan_existing.side_effect = RuntimeError("scan failed")

        with (
            patch("core.thermal_manager.ThermalManager", mocks["thermal_cls"]),
            patch("core.pipeline.PipelineManager", mocks["pipeline_cls"]),
            patch("core.watcher.FolderWatcher", mocks["watcher_cls"]),
            patch("core.orchestrator.JobProcessor", mocks["processor_cls"]),
            TestClient(app),
        ):
            mocks["processor"].start.assert_awaited_once()
            assert app.state.startup_scan_status == "failed"

    def test_shutdown은_startup_scan을_먼저_취소(self, tmp_path: Path) -> None:
        """닫힌 watcher/DB 접근을 막기 위해 scan cancel를 watcher.stop보다 앞서 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        config.recording.enabled = False
        app = create_app(config)
        mocks = self._get_orchestration_patches()
        scan_started = threading.Event()
        events: list[str] = []

        async def _blocked_scan() -> list[int]:
            scan_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                events.append("scan_cancelled")
                raise

        async def _watcher_stop() -> None:
            events.append("watcher_stopped")

        mocks["watcher"].scan_existing.side_effect = _blocked_scan
        mocks["watcher"].stop.side_effect = _watcher_stop

        with (
            patch("core.thermal_manager.ThermalManager", mocks["thermal_cls"]),
            patch("core.pipeline.PipelineManager", mocks["pipeline_cls"]),
            patch("core.watcher.FolderWatcher", mocks["watcher_cls"]),
            patch("core.orchestrator.JobProcessor", mocks["processor_cls"]),
            TestClient(app),
        ):
            assert scan_started.wait(timeout=1.0)
            mocks["processor"].start.assert_not_awaited()

        assert events == ["scan_cancelled", "watcher_stopped"]
        mocks["processor"].start.assert_not_awaited()

    def test_shutdown시_job_processor_stop(self, tmp_path: Path) -> None:
        """종료 시 JobProcessor.stop()이 호출되는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        config.recording.enabled = False
        app = create_app(config)
        mocks = self._get_orchestration_patches()

        with (
            patch(
                "core.thermal_manager.ThermalManager",
                mocks["thermal_cls"],
            ),
            patch(
                "core.pipeline.PipelineManager",
                mocks["pipeline_cls"],
            ),
            patch(
                "core.watcher.FolderWatcher",
                mocks["watcher_cls"],
            ),
            patch(
                "core.orchestrator.JobProcessor",
                mocks["processor_cls"],
            ),
            TestClient(app) as _client,
        ):
            pass  # TestClient __exit__에서 shutdown 실행

        mocks["processor"].stop.assert_called_once()

    def test_shutdown시_folder_watcher_stop(self, tmp_path: Path) -> None:
        """종료 시 FolderWatcher.stop()이 호출되는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        config.recording.enabled = False
        app = create_app(config)
        mocks = self._get_orchestration_patches()

        with (
            patch(
                "core.thermal_manager.ThermalManager",
                mocks["thermal_cls"],
            ),
            patch(
                "core.pipeline.PipelineManager",
                mocks["pipeline_cls"],
            ),
            patch(
                "core.watcher.FolderWatcher",
                mocks["watcher_cls"],
            ),
            patch(
                "core.orchestrator.JobProcessor",
                mocks["processor_cls"],
            ),
            TestClient(app) as _client,
        ):
            pass  # TestClient __exit__에서 shutdown 실행

        mocks["watcher"].stop.assert_called_once()

    def test_초기화_실패시_서버_시작_가능(self, tmp_path: Path) -> None:
        """모든 오케스트레이션 컴포넌트 초기화가 실패해도 서버가 정상 시작되는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        config.recording.enabled = False
        app = create_app(config)

        with (
            patch(
                "core.thermal_manager.ThermalManager",
                side_effect=RuntimeError("ThermalManager 실패"),
            ),
            patch(
                "core.pipeline.PipelineManager",
                side_effect=RuntimeError("PipelineManager 실패"),
            ),
            patch(
                "core.watcher.FolderWatcher",
                side_effect=RuntimeError("FolderWatcher 실패"),
            ),
            TestClient(app) as client,
        ):
            response = client.get("/api/health")
            assert response.status_code == 200

            assert app.state.thermal_manager is None
            assert app.state.pipeline_manager is None
            assert app.state.folder_watcher is None
            assert app.state.job_processor is None

    def test_pipeline_없으면_job_processor_비활성(self, tmp_path: Path) -> None:
        """PipelineManager가 None이면 JobProcessor가 생성되지 않는지 확인한다."""
        from api.server import create_app

        config = _make_test_config(tmp_path)
        config.recording.enabled = False
        app = create_app(config)
        mocks = self._get_orchestration_patches()

        with (
            patch(
                "core.thermal_manager.ThermalManager",
                mocks["thermal_cls"],
            ),
            patch(
                "core.pipeline.PipelineManager",
                side_effect=RuntimeError("PipelineManager 실패"),
            ),
            patch(
                "core.watcher.FolderWatcher",
                mocks["watcher_cls"],
            ),
            patch(
                "core.orchestrator.JobProcessor",
                mocks["processor_cls"],
            ),
        ):
            with TestClient(app) as _client:
                assert app.state.pipeline_manager is None
                assert app.state.job_processor is None

            # JobProcessor 생성자가 호출되지 않아야 함
            mocks["processor_cls"].assert_not_called()
