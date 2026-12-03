/* =================================================================
 * 회의 전사 시스템 — 공통 JavaScript 모듈 (app.js)
 *
 * 목적: 모든 웹 UI 페이지에서 공유하는 유틸리티 함수, API 요청,
 *       에러 배너 관리, 마크다운 파서, WebSocket 연결 관리를 제공한다.
 * 의존성: /api/* API 엔드포인트, /ws/events WebSocket 엔드포인트
 * 공개 API: window.MeetingApp 네임스페이스
 * ================================================================= */
(function () {
    "use strict";

    // === 상수 ===
    var ApiClient = window.MeetingApi || null;
    var API_BASE = ApiClient && ApiClient.API_BASE ? ApiClient.API_BASE : "/api";

    // 상태별 한국어 레이블 (회의 상태 표시에 사용)
    var STATUS_LABELS = {
        completed: "완료",
        recorded: "녹음 완료",
        recording: "녹음 중",
        transcribing: "전사 중",
        diarizing: "화자분리 중",
        merging: "병합 중",
        embedding: "임베딩 중",
        queued: "대기 중",
        failed: "실패",
    };

    // 처리 로그 단계 정의 (관찰된 단계만 표시, 선택적 Wiki 정리 포함)
    var PIPELINE_STEPS = [
        { key: "convert",    label: "변환",  labelFull: "오디오 변환" },
        { key: "transcribe", label: "전사",  labelFull: "음성 인식" },
        { key: "diarize",    label: "화자",  labelFull: "화자 분리" },
        { key: "merge",      label: "병합",  labelFull: "결과 병합" },
        { key: "correct",    label: "보정",  labelFull: "텍스트 보정" },
        { key: "summarize",  label: "요약",  labelFull: "회의록 생성" },
        { key: "chunk",      label: "검색 준비", labelFull: "검색 청크 생성" },
        { key: "embed",      label: "검색 반영", labelFull: "검색 인덱스 저장" },
        { key: "wiki_compile", label: "Wiki 정리", labelFull: "Wiki 정리" },
    ];

    // 화자별 CSS 변수 색상 매핑 (최대 10명)
    var SPEAKER_COLORS = [
        "var(--speaker-0)", "var(--speaker-1)", "var(--speaker-2)",
        "var(--speaker-3)", "var(--speaker-4)", "var(--speaker-5)",
        "var(--speaker-6)", "var(--speaker-7)", "var(--speaker-8)",
        "var(--speaker-9)",
    ];


    // =================================================================
    // === 유틸리티 함수 ===
    // =================================================================

    /**
     * 초 단위 시간을 MM:SS 또는 HH:MM:SS 형식으로 변환한다.
     * @param {number} seconds - 초
     * @returns {string} 포맷된 시간 문자열
     */
    function formatTime(seconds) {
        if (seconds == null || isNaN(seconds)) return "--:--";
        var totalSec = Math.floor(seconds);
        var h = Math.floor(totalSec / 3600);
        var m = Math.floor((totalSec % 3600) / 60);
        var s = totalSec % 60;
        var pad = function (n) { return n < 10 ? "0" + n : "" + n; };
        if (h > 0) return h + ":" + pad(m) + ":" + pad(s);
        return pad(m) + ":" + pad(s);
    }

    function formatRecordingClock(seconds) {
        var time = formatTime(Math.max(0, seconds));
        return time.split(":").length === 2 ? "00:" + time : time.padStart(8, "0");
    }

    function formatRecordingGaps(gaps) {
        if (!Array.isArray(gaps)) return "";
        var ranges = [];
        gaps.forEach(function (gap) {
            if (!gap || !Number.isFinite(gap.start_seconds) || gap.start_seconds < 0) return;
            var start = formatRecordingClock(gap.start_seconds);
            if (Number.isFinite(gap.end_seconds) && gap.end_seconds > gap.start_seconds) {
                // 짧은 공백도 보이도록 시작과 끝을 바깥쪽 초로 표시한다.
                ranges.push(start + "–" + formatRecordingClock(Math.ceil(gap.end_seconds)));
            }
        });
        return ranges.length ? "녹음이 비어 있는 구간(약) " + ranges.join(", ") : "";
    }

    /**
     * ISO 날짜 문자열을 한국어 날짜 형식(YYYY-MM-DD HH:MM)으로 포맷한다.
     * @param {string} dateStr - ISO 날짜 문자열
     * @returns {string} 포맷된 날짜
     */
    function formatDate(dateStr) {
        if (!dateStr) return "-";
        try {
            var d = new Date(dateStr);
            if (isNaN(d.getTime())) return dateStr;
            var pad = function (n) { return n < 10 ? "0" + n : "" + n; };
            return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" +
                pad(d.getDate()) + " " + pad(d.getHours()) + ":" + pad(d.getMinutes());
        } catch (e) {
            return dateStr;
        }
    }

    /**
     * HTML 특수 문자를 이스케이프한다 (XSS 방지).
     * @param {string} text - 원본 텍스트
     * @returns {string} 이스케이프된 텍스트
     */
    function escapeHtml(text) {
        return text
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");
    }

    /**
     * 엘리먼트에 안전하게 텍스트를 설정한다 (XSS 방지).
     * @param {HTMLElement} el - 대상 엘리먼트
     * @param {string} text - 설정할 텍스트
     */
    function safeText(el, text) {
        if (el) el.textContent = text;
    }

    /**
     * 파일 경로에서 파일명만 추출한다.
     * @param {string} path - 전체 경로
     * @returns {string} 파일명
     */
    function getFileName(path) {
        if (!path) return "-";
        var parts = path.split("/");
        return parts[parts.length - 1];
    }

    /**
     * 상태 문자열을 한국어 레이블로 변환한다.
     * @param {string} status - 영문 상태
     * @returns {string} 한국어 레이블
     */
    function getStatusLabel(status) {
        if (status && typeof status === "object") {
            return status.status_label || STATUS_LABELS[status.status] || status.status;
        }
        return STATUS_LABELS[status] || status;
    }


    // =================================================================
    // === API 요청 ===
    // =================================================================

    // HTTP 상태 코드별 한국어 에러 메시지 매핑
    var HTTP_ERROR_MESSAGES = (ApiClient && ApiClient.HTTP_ERROR_MESSAGES) || {
        400: "잘못된 요청입니다. 입력 내용을 확인해 주세요.",
        401: "인증이 필요합니다.",
        403: "접근 권한이 없습니다.",
        404: "요청한 데이터를 찾을 수 없습니다.",
        408: "요청 시간이 초과되었습니다. 다시 시도해 주세요.",
        429: "요청이 너무 많습니다. 잠시 후 다시 시도해 주세요.",
        500: "서버 내부 오류가 발생했습니다.",
        502: "서버에 연결할 수 없습니다.",
        503: "서비스가 일시적으로 이용 불가합니다. 잠시 후 다시 시도해 주세요.",
        504: "서버 응답 시간이 초과되었습니다.",
    };

    /**
     * HTTP 상태 코드에 해당하는 한국어 에러 메시지를 반환한다.
     * @param {number} status - HTTP 상태 코드
     * @param {string} [fallback] - 매핑되지 않은 경우 사용할 기본 메시지
     * @returns {string} 한국어 에러 메시지
     */
    function getHttpErrorMessage(status, fallback) {
        if (ApiClient && typeof ApiClient.getHttpErrorMessage === "function") {
            return ApiClient.getHttpErrorMessage(status, fallback);
        }
        return HTTP_ERROR_MESSAGES[status] || fallback || "알 수 없는 오류가 발생했습니다.";
    }

    /**
     * API 요청을 수행한다 (GET/POST 모두 지원).
     * @param {string} endpoint - API 경로 (예: "/status", "/chat")
     * @param {Object} [options] - fetch 옵션 (method, headers, body 등)
     * @returns {Promise<Object>} 응답 JSON
     * @throws {Error} API 에러 (status 속성 포함)
     */
    async function apiRequest(endpoint, options) {
        if (ApiClient && typeof ApiClient.request === "function") {
            return ApiClient.request(endpoint, options);
        }
        var url = API_BASE + endpoint;
        var response;
        try {
            response = await fetch(url, options || {});
        } catch (networkError) {
            // 네트워크 오류 (서버 미연결, 오프라인 등) 한국어 처리
            var err = new Error("서버에 연결할 수 없습니다. 네트워크 상태를 확인해 주세요.");
            err.status = 0;
            throw err;
        }
        if (!response.ok) {
            var errorData;
            try {
                errorData = await response.json();
            } catch (e) {
                errorData = { detail: response.statusText };
            }
            var detail = errorData.detail || getHttpErrorMessage(response.status);
            var err = new Error(detail);
            err.status = response.status;
            if (endpoint === "/recording/start") err.recordingError = errorData.recording_error;
            throw err;
        }
        // 204 No Content 등 body 가 없는 응답 처리
        if (response.status === 204 || response.headers.get("content-length") === "0") {
            return null;
        }
        return response.json();
    }

    /**
     * API POST 요청을 수행한다.
     * @param {string} endpoint - API 경로
     * @param {Object} body - 요청 본문 (JSON으로 직렬화됨)
     * @returns {Promise<Object>} 응답 JSON
     */
    async function apiPost(endpoint, body) {
        if (ApiClient && typeof ApiClient.post === "function") {
            return ApiClient.post(endpoint, body);
        }
        return apiRequest(endpoint, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
        });
    }


    // =================================================================
    // === 에러 배너 관리 ===
    // =================================================================

    /**
     * 에러 배너를 초기화한다. 닫기 버튼 이벤트를 바인딩한다.
     * @param {string} bannerId - 배너 엘리먼트 ID
     * @param {string} messageId - 메시지 텍스트 엘리먼트 ID
     * @param {string} closeId - 닫기 버튼 엘리먼트 ID
     * @returns {Object} { show, hide } 함수를 가진 객체
     */
    function initErrorBanner(bannerId, messageId, closeId) {
        var banner = document.getElementById(bannerId);
        var message = document.getElementById(messageId);
        var closeBtn = document.getElementById(closeId);

        function show(text) {
            safeText(message, text);
            if (banner) {
                banner.hidden = false;
                banner.inert = false;
                banner.setAttribute("aria-hidden", "false");
                banner.classList.add("visible");
            }
        }

        function hide() {
            if (banner) {
                banner.classList.remove("visible");
                banner.setAttribute("aria-hidden", "true");
                banner.inert = true;
                banner.hidden = true;
            }
        }

        if (closeBtn) {
            closeBtn.addEventListener("click", hide);
        }

        return { show: show, hide: hide };
    }


    // =================================================================
    // === 간이 마크다운 파서 ===
    // =================================================================

    /**
     * 마크다운 텍스트를 안전한 HTML로 변환한다.
     * 지원: ## 제목, ### 부제목, - 리스트, 1. 순서 리스트,
     *       **볼드**, *이탤릭*, `코드`, - [ ] 체크박스
     * @param {string} md - 마크다운 텍스트
     * @returns {string} HTML 문자열
     */
    function renderMarkdown(md) {
        if (!md) return "";

        var lines = md.split("\n");
        var html = [];
        var inList = false;
        var inOl = false;

        function closeList() {
            if (inList) { html.push("</ul>"); inList = false; }
            if (inOl) { html.push("</ol>"); inOl = false; }
        }

        /** 인라인 포맷 변환 (코드, 볼드, 이탤릭) */
        function inlineFormat(text) {
            text = text.replace(/`([^`]+)`/g, "<code>$1</code>");
            text = text.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
            text = text.replace(/\*([^*]+)\*/g, "<em>$1</em>");
            return text;
        }

        lines.forEach(function (line) {
            var trimmed = line.trim();

            // 할 일의 저장용 식별 정보는 읽기 화면에 표시하지 않는다.
            if (/^<!-- action-identity-v1: [A-Za-z0-9+/=]+ -->$/.test(trimmed)) return;
            // 생성기의 내부 점수 마커를 일반 본문으로 보여주지 않는다.
            if (/^<!--\s*confidence:\s*\d+\s*-->$/.test(trimmed)) return;

            // 빈 줄
            if (!trimmed) {
                closeList();
                return;
            }

            // ## 제목
            var h2Match = trimmed.match(/^##\s+(.+)/);
            if (h2Match) {
                closeList();
                html.push("<h2>" + inlineFormat(escapeHtml(h2Match[1])) + "</h2>");
                return;
            }

            // ### 부제목
            var h3Match = trimmed.match(/^###\s+(.+)/);
            if (h3Match) {
                closeList();
                html.push("<h3>" + inlineFormat(escapeHtml(h3Match[1])) + "</h3>");
                return;
            }

            // 체크박스 - [ ] 또는 - [x]
            var checkMatch = trimmed.match(/^-\s+\[([ xX])\]\s+(.*)/);
            if (checkMatch) {
                if (!inList) {
                    html.push("<ul>");
                    inList = true;
                }
                var checked = checkMatch[1].toLowerCase() === "x" ? " checked" : "";
                html.push(
                    '<li class="checkbox-item"><input type="checkbox" disabled' +
                    checked + "> " + inlineFormat(escapeHtml(checkMatch[2])) + "</li>"
                );
                return;
            }

            // 비순서 리스트 (- 또는 * 항목)
            var ulMatch = trimmed.match(/^[-*]\s+(.*)/);
            if (ulMatch) {
                if (inOl) { closeList(); }
                if (!inList) {
                    html.push("<ul>");
                    inList = true;
                }
                html.push("<li>" + inlineFormat(escapeHtml(ulMatch[1])) + "</li>");
                return;
            }

            // 순서 리스트 (1. 항목)
            var olMatch = trimmed.match(/^\d+\.\s+(.*)/);
            if (olMatch) {
                if (inList) { closeList(); }
                if (!inOl) {
                    html.push("<ol>");
                    inOl = true;
                }
                html.push("<li>" + inlineFormat(escapeHtml(olMatch[1])) + "</li>");
                return;
            }

            // 들여쓰기 서브 리스트 항목
            var subMatch = trimmed.match(/^\s{2,}[-*]\s+(.*)/);
            if (subMatch && (inList || inOl)) {
                html.push('<li style="margin-left:20px">' +
                    inlineFormat(escapeHtml(subMatch[1])) + "</li>");
                return;
            }

            // 일반 단락
            closeList();
            html.push("<p>" + inlineFormat(escapeHtml(trimmed)) + "</p>");
        });

        closeList();
        return html.join("\n");
    }


    // =================================================================
    // === 검색어 하이라이팅 ===
    // =================================================================

    /**
     * 텍스트에서 검색어를 <mark> 태그로 감싸 하이라이팅한다.
     * XSS 방지: HTML 이스케이프 후 하이라이팅 마크업 삽입.
     * @param {string} text - 원본 텍스트
     * @param {string} query - 검색어
     * @returns {string} 하이라이팅된 HTML
     */
    function highlightText(text, query) {
        if (!query || !text) return escapeHtml(text || "");

        var escaped = escapeHtml(text);
        var escapedQuery = escapeHtml(query);
        // 정규식 특수문자 이스케이프
        var regexSafe = escapedQuery.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

        try {
            var regex = new RegExp("(" + regexSafe + ")", "gi");
            return escaped.replace(regex, "<mark>$1</mark>");
        } catch (e) {
            return escaped;
        }
    }


    // =================================================================
    // === WebSocket 연결 관리 ===
    // =================================================================

    var _ws = null;              // WebSocket 인스턴스
    var _wsReconnectAttempts = 0; // 재연결 시도 횟수
    var _wsReconnectTimer = null; // 재연결 타이머 ID
    var _wsConnected = false;     // 연결 상태

    // WebSocket 설정 상수
    var _WS_INITIAL_DELAY = 1000;   // 초기 재연결 지연 (1초)
    var _WS_MAX_DELAY = 30000;      // 최대 재연결 지연 (30초)
    var _WS_MAX_RETRIES = 0;        // 0 = 무제한 재시도 (로컬 환경)

    /**
     * WebSocket 서버에 연결한다.
     * 자동 재연결(지수 백오프)과 이벤트 디스패치를 포함한다.
     *
     * 수신한 이벤트는 document에 CustomEvent로 디스패치된다:
     *   - 이벤트 이름: "ws:" + event_type (예: "ws:pipeline_status")
     *   - detail: 이벤트 데이터 객체
     *
     * 연결 상태 변경 시 document에 "ws:connection" 이벤트를 디스패치한다:
     *   - detail: { connected: boolean }
     *
     * 사용 예:
     *   MeetingApp.connectWebSocket();
     *   document.addEventListener("ws:pipeline_status", function(e) {
     *       console.log(e.detail);
     *   });
     */
    function connectWebSocket() {
        // 이미 연결 중이면 무시
        if (_ws && (_ws.readyState === WebSocket.CONNECTING ||
                    _ws.readyState === WebSocket.OPEN)) {
            return;
        }

        // WebSocket URL 구성 (현재 호스트 기준 상대 경로)
        var protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
        var wsUrl = protocol + "//" + window.location.host + "/ws/events";

        try {
            _ws = new WebSocket(wsUrl);
        } catch (e) {
            _scheduleReconnect();
            return;
        }

        // --- 연결 성공 ---
        _ws.onopen = function () {
            _wsReconnectAttempts = 0;
            _wsConnected = true;

            // 연결 상태 이벤트 디스패치
            document.dispatchEvent(new CustomEvent("ws:connection", {
                detail: { connected: true },
            }));
        };

        // --- 메시지 수신 ---
        _ws.onmessage = function (event) {
            try {
                var data = JSON.parse(event.data);
                var eventType = data.event_type || "unknown";

                // CustomEvent로 디스패치 (예: "ws:pipeline_status")
                document.dispatchEvent(new CustomEvent("ws:" + eventType, {
                    detail: data.data || {},
                }));

                // 전체 이벤트도 디스패치 (범용 리스너용)
                document.dispatchEvent(new CustomEvent("ws:event", {
                    detail: data,
                }));

            } catch (e) {
                // 파싱 실패한 메시지는 무시 (로깅만)
                console.warn("WebSocket 메시지 파싱 실패:", e);
            }
        };

        // --- 연결 종료 ---
        _ws.onclose = function (event) {
            _wsConnected = false;

            // 연결 해제 이벤트 디스패치
            document.dispatchEvent(new CustomEvent("ws:connection", {
                detail: { connected: false, code: event.code, reason: event.reason },
            }));

            // 정상 종료가 아닌 경우에만 재연결
            if (event.code !== 1000) {
                _scheduleReconnect();
            }
        };

        // --- 에러 ---
        _ws.onerror = function () {
            // onclose가 자동으로 호출되므로 여기서는 추가 처리 불필요
        };
    }

    /**
     * 지수 백오프로 재연결을 스케줄링한다.
     * 지연 시간: min(초기지연 * 2^시도횟수, 최대지연)
     */
    function _scheduleReconnect() {
        if (_wsReconnectTimer) return; // 이미 스케줄됨

        // 최대 재시도 횟수 확인 (0 = 무제한)
        if (_WS_MAX_RETRIES > 0 && _wsReconnectAttempts >= _WS_MAX_RETRIES) {
            return;
        }

        var delay = Math.min(
            _WS_INITIAL_DELAY * Math.pow(2, _wsReconnectAttempts),
            _WS_MAX_DELAY
        );

        _wsReconnectTimer = setTimeout(function () {
            _wsReconnectTimer = null;
            _wsReconnectAttempts++;
            connectWebSocket();
        }, delay);
    }

    /**
     * WebSocket 연결을 종료한다.
     * 재연결 타이머도 취소한다.
     */
    function disconnectWebSocket() {
        if (_wsReconnectTimer) {
            clearTimeout(_wsReconnectTimer);
            _wsReconnectTimer = null;
        }

        if (_ws) {
            _ws.onclose = null; // 재연결 방지
            _ws.close(1000, "클라이언트 종료");
            _ws = null;
        }

        _wsConnected = false;
    }

    /**
     * WebSocket 연결 상태를 반환한다.
     * @returns {boolean} 연결 여부
     */
    function isWebSocketConnected() {
        return _wsConnected;
    }


    // =================================================================
    // === 공개 API ===
    // =================================================================

    /**
     * API DELETE 요청을 수행한다.
     * @param {string} endpoint - API 경로
     * @returns {Promise<Object>} 응답 JSON
     */
    async function apiDelete(endpoint) {
        if (ApiClient && typeof ApiClient.delete === "function") {
            return ApiClient.delete(endpoint);
        }
        return apiRequest(endpoint, {
            method: "DELETE",
        });
    }

    /**
     * 텍스트를 클립보드에 복사한다.
     * @param {string} text - 복사할 텍스트
     * @returns {Promise<boolean>} 복사 성공 여부
     */
    async function copyToClipboard(text) {
        try {
            if (navigator.clipboard && navigator.clipboard.writeText) {
                await navigator.clipboard.writeText(text);
                return true;
            }
            // 폴백: 임시 textarea 사용 (구형 브라우저)
            var textarea = document.createElement("textarea");
            textarea.value = text;
            textarea.style.position = "fixed";
            textarea.style.opacity = "0";
            document.body.appendChild(textarea);
            textarea.select();
            var ok = document.execCommand("copy");
            document.body.removeChild(textarea);
            return ok;
        } catch (e) {
            return false;
        }
    }

    /**
     * 로딩 스켈레톤 카드를 생성한다.
     * @param {number} count - 생성할 스켈레톤 카드 수
     * @returns {DocumentFragment} 스켈레톤 카드 프래그먼트
     */
    function createSkeletonCards(count) {
        var fragment = document.createDocumentFragment();
        for (var i = 0; i < count; i++) {
            var card = document.createElement("div");
            card.className = "skeleton-card";
            card.setAttribute("aria-hidden", "true");

            var line1 = document.createElement("div");
            line1.className = "skeleton-line short";
            var line2 = document.createElement("div");
            line2.className = "skeleton-line medium";
            var line3 = document.createElement("div");
            line3.className = "skeleton-line";

            card.appendChild(line1);
            card.appendChild(line2);
            card.appendChild(line3);
            fragment.appendChild(card);
        }
        return fragment;
    }

    /**
     * 저장된 회의 제목을 반환한다. 제목이 없으면 날짜와 구분되는 이름을 쓴다.
     * @param {Object} meeting - { meeting_id, created_at, title }
     * @returns {string} 표시용 제목
     */
    function extractMeetingTitle(meeting) {
        return (meeting && typeof meeting.title === "string" && meeting.title.trim()) || "제목 없는 회의";
    }

    function recordingStart(meeting) {
        if (typeof meeting.recorded_at === "string") return meeting.recorded_at;
        var match = String(meeting.meeting_id || "").match(/^meeting_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})(?:$|_| \(\d+\)$)/);
        return match ? match[1] + "-" + match[2] + "-" + match[3] + "T" + match[4] + ":" + match[5] + ":" + match[6] : "";
    }

    /** 녹음 시작 시각을 우선하고, 과거 파일에 등록 시각만 있으면 이를 명시한다. */
    function meetingDateLabel(meeting) {
        var started = recordingStart(meeting);
        if (started) return formatDate(started);
        if (meeting.date && /^\d{4}-\d{2}-\d{2}$/.test(meeting.date)) return meeting.date + " · 시간 미상";
        if (meeting.created_at) return "등록 " + formatDate(meeting.created_at);
        return "일시 미상";
    }

    function compareMeetingTimes(a, b, oldestFirst) {
        var left = Date.parse(recordingStart(a) || a.created_at || "");
        var right = Date.parse(recordingStart(b) || b.created_at || "");
        if (isNaN(left)) return isNaN(right) ? 0 : 1;
        if (isNaN(right)) return -1;
        return oldestFirst ? left - right : right - left;
    }

    /** 목록·출처에서 같은 순서의 두 줄을 쓰며 전체 제목은 보조기술과 툴팁에도 유지한다. */
    function renderMeetingHeading(host, meeting) {
        var date = document.createElement("span");
        date.className = "meeting-heading-date";
        date.textContent = meetingDateLabel(meeting);
        var title = document.createElement("span");
        title.className = "meeting-heading-name";
        title.textContent = extractMeetingTitle(meeting);
        title.title = title.textContent;
        host.classList.add("meeting-heading");
        host.replaceChildren(date, document.createTextNode(" "), title);
    }

    // 검색 청크에 저장되지 않는 편집 가능한 회의 제목은 목록 또는 현재 회의 정보에서 읽는다.
    var headingRequests = new Map();
    function renderReferenceHeading(host, reference, meetings) {
        var id = reference.meeting_id;
        var known = (meetings || []).find(function (entry) { return entry.meeting_id === id; });
        if (known || Object.prototype.hasOwnProperty.call(reference, "title") || !id) {
            renderMeetingHeading(host, Object.assign({}, reference, known));
            return;
        }
        renderMeetingHeading(host, Object.assign({}, reference, { title: "제목 확인 중…" }));
        if (!headingRequests.has(id)) {
            headingRequests.set(id, apiRequest("/meetings/" + encodeURIComponent(id))
                .finally(function () { headingRequests.delete(id); }));
        }
        headingRequests.get(id).then(function (meeting) {
            renderMeetingHeading(host, Object.assign({}, reference, meeting));
        }).catch(function () {
            renderMeetingHeading(host, Object.assign({}, reference, { title: "회의 제목 확인 불가" }));
        });
    }

    /** 회의 일시와 제목을 함께 읽을 수 있는 단일 선택기. 기존 폼의 value/change를 유지한다. */
    function createMeetingPicker(select, label, emptyLabel, showStatus) {
        var wrap = document.createElement("div");
        wrap.className = "meeting-picker";
        var trigger = document.createElement("button");
        trigger.id = select.id + "Picker";
        trigger.type = "button";
        trigger.className = "meeting-picker-trigger";
        trigger.setAttribute("role", "combobox");
        trigger.setAttribute("aria-haspopup", "listbox");
        trigger.setAttribute("aria-expanded", "false");
        var value = document.createElement("span");
        value.id = trigger.id + "Value";
        trigger.setAttribute("aria-labelledby", label.id + " " + value.id);
        trigger.appendChild(value);
        var list = document.createElement("div");
        list.id = trigger.id + "Options";
        list.className = "meeting-picker-options";
        list.setAttribute("role", "listbox");
        list.setAttribute("aria-labelledby", label.id);
        list.hidden = true;
        trigger.setAttribute("aria-controls", list.id);
        select.hidden = true;
        select.after(wrap);
        wrap.append(trigger, list);
        var active = 0;
        var meetings = [];
        var prefix = "";
        var lastTyped = 0;

        function display(host, index) {
            host.classList.remove("meeting-heading");
            if (index > 0) renderMeetingHeading(host, meetings[index - 1]);
            else host.textContent = emptyLabel;
        }
        function sync() {
            display(value, select.selectedIndex);
            Array.from(list.children).forEach(function (option, index) {
                option.setAttribute("aria-selected", String(index === select.selectedIndex));
            });
        }
        function focusOption(index) {
            if (!list.children.length) return;
            list.children[active]?.classList.remove("active");
            active = Math.min(Math.max(index, 0), list.children.length - 1);
            var option = list.children[active];
            option.classList.add("active");
            trigger.setAttribute("aria-activedescendant", option.id);
            if (!list.hidden) {
                var top = option.offsetTop, bottom = top + option.offsetHeight;
                if (top < list.scrollTop) list.scrollTop = top;
                else if (bottom > list.scrollTop + list.clientHeight) list.scrollTop = bottom - list.clientHeight;
            }
        }
        function outside(event) {
            if (!wrap.contains(event.target)) close();
        }
        function open() {
            if (!list.hidden) return;
            trigger.focus({preventScroll: true});
            list.hidden = false;
            trigger.setAttribute("aria-expanded", "true");
            focusOption(select.selectedIndex);
            document.addEventListener("pointerdown", outside, true);
        }
        function close() {
            list.hidden = true;
            trigger.setAttribute("aria-expanded", "false");
            trigger.removeAttribute("aria-activedescendant");
            document.removeEventListener("pointerdown", outside, true);
            prefix = "";
        }
        function choose(index) {
            var changed = select.selectedIndex !== index;
            select.selectedIndex = index;
            close();
            sync();
            if (changed) select.dispatchEvent(new Event("change", {bubbles: true}));
        }
        function setMeetings(rows, selectedId) {
            var highlightedId = !list.hidden && select.options[active] ? select.options[active].value : null;
            var restore = selectedId === undefined ? select.value : selectedId;
            meetings = rows;
            select.replaceChildren();
            list.replaceChildren();
            [null].concat(meetings).forEach(function (meeting, index) {
                var option = document.createElement("option");
                option.value = meeting ? meeting.meeting_id : "";
                option.textContent = meeting ? meetingDateLabel(meeting) + " · " + extractMeetingTitle(meeting) : emptyLabel;
                select.appendChild(option);
                var row = document.createElement("div");
                row.setAttribute("role", "option");
                row.id = list.id + "-" + index;
                row.dataset.value = option.value;
                var text = document.createElement("span");
                display(text, index);
                row.appendChild(text);
                if (meeting && showStatus && meeting.status) {
                    var status = document.createElement("span");
                    status.className = "meeting-picker-status";
                    status.textContent = getStatusLabel(meeting);
                    row.appendChild(status);
                }
                list.appendChild(row);
            });
            select.value = restore || "";
            if (select.selectedIndex < 0) select.selectedIndex = 0;
            sync();
            if (!list.hidden) {
                var index = Array.from(select.options).findIndex(function (opt) { return opt.value === highlightedId; });
                focusOption(index < 0 ? select.selectedIndex : index);
            }
        }
        trigger.addEventListener("click", function () { if (list.hidden) open(); else close(); });
        trigger.addEventListener("blur", close);
        list.addEventListener("mousedown", function (event) { event.preventDefault(); });
        list.addEventListener("click", function (event) {
            var row = event.target.closest('[role="option"]');
            if (row) choose(Array.prototype.indexOf.call(list.children, row));
        });
        trigger.addEventListener("keydown", function (event) {
            if (event.metaKey || event.ctrlKey || event.isComposing) return;
            var key = event.key;
            if (key === "Escape" && !list.hidden) {
                close();
                event.stopPropagation();
            } else if (key === "Enter" || key === " ") {
                if (list.hidden) open(); else choose(active);
            } else if (["ArrowDown", "ArrowUp", "Home", "End"].includes(key)) {
                open();
                if (key === "Home") focusOption(0);
                else if (key === "End") focusOption(list.children.length - 1);
                else focusOption(active + (key === "ArrowDown" ? 1 : -1));
            } else if (key.length === 1 && !event.altKey) {
                open();
                var now = Date.now();
                prefix = (now - lastTyped < 700 ? prefix : "") + key.toLowerCase();
                lastTyped = now;
                var found = meetings.findIndex(function (meeting) {
                    return extractMeetingTitle(meeting).toLowerCase().startsWith(prefix) || meetingDateLabel(meeting).startsWith(prefix);
                });
                if (found >= 0) focusOption(found + 1);
            } else return;
            event.preventDefault();
        });
        select.addEventListener("change", sync);
        setMeetings([]);
        return {setMeetings: setMeetings, sync: sync, destroy: close};
    }

    /** 전체 전사문의 첫 등장 순서로 회의 안에서만 쓰는 표시명을 만든다. */
    function buildSpeakerLabels(utterances) {
        var labels = Object.create(null);
        (utterances || []).forEach(function (u) {
            var raw = u && u.speaker;
            if (typeof raw !== "string" || !raw.trim() || Object.prototype.hasOwnProperty.call(labels, raw)) return;
            var number = Object.keys(labels).length + 1;
            labels[raw] = raw === "UNKNOWN" ? "참석자 ?" : (/^SPEAKER_\d+$/i.test(raw) ? "참석자 " + number : raw);
        });
        return labels;
    }

    /** 원문 ID를 덮어쓰지 않고 확인된 표시명만 사용한다. */
    function speakerLabel(raw, labels) {
        raw = String(raw || "");
        if (labels && Object.prototype.hasOwnProperty.call(labels, raw) && typeof labels[raw] === "string") {
            return labels[raw];
        }
        return raw === "UNKNOWN" ? "참석자 ?" : raw;
    }

    async function startRecording() {
        try {
            return await apiRequest("/recording/start", { method: "POST" });
        } catch (err) {
            var failure = err.recordingError;
            if (failure && failure.code === "capture_failed" && failure.phase === "startup" && failure.occurred_at) {
                var event = new CustomEvent("recap:recording-start-failed", { detail: failure, cancelable: true });
                if (!document.dispatchEvent(event)) return null;
            }
            throw err;
        }
    }

    window.MeetingApp = {
        startRecording: startRecording,
        // 상수
        API_BASE: API_BASE,
        STATUS_LABELS: STATUS_LABELS,
        SPEAKER_COLORS: SPEAKER_COLORS,
        PIPELINE_STEPS: PIPELINE_STEPS,
        HTTP_ERROR_MESSAGES: HTTP_ERROR_MESSAGES,

        // 유틸리티
        formatTime: formatTime,
        formatRecordingClock: formatRecordingClock,
        formatRecordingGaps: formatRecordingGaps,
        formatDate: formatDate,
        escapeHtml: escapeHtml,
        safeText: safeText,
        getFileName: getFileName,
        getStatusLabel: getStatusLabel,
        getHttpErrorMessage: getHttpErrorMessage,
        highlightText: highlightText,
        copyToClipboard: copyToClipboard,
        createSkeletonCards: createSkeletonCards,
        extractMeetingTitle: extractMeetingTitle,
        meetingDateLabel: meetingDateLabel,
        compareMeetingTimes: compareMeetingTimes,
        renderMeetingHeading: renderMeetingHeading,
        renderReferenceHeading: renderReferenceHeading,
        createMeetingPicker: createMeetingPicker,
        buildSpeakerLabels: buildSpeakerLabels,
        speakerLabel: speakerLabel,

        // API 요청
        apiRequest: apiRequest,
        apiPost: apiPost,
        apiDelete: apiDelete,

        // UI 컴포넌트
        initErrorBanner: initErrorBanner,
        renderMarkdown: renderMarkdown,

        // WebSocket
        connectWebSocket: connectWebSocket,
        disconnectWebSocket: disconnectWebSocket,
        isWebSocketConnected: isWebSocketConnected,
    };

})();
