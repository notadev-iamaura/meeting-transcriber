/* =================================================================
 * Recap ListPanel boundary
 *
 * 목적: 회의 목록/선택/녹음 HUD/가져오기 패널을 SPA 라우터 본문에서 분리한다.
 * 공개 API: window.MeetingListPanel
 * ================================================================= */
(function () {
    "use strict";

    function create(deps) {
        deps = deps || {};
        var App = deps.App || window.MeetingApp;
        var Router = deps.Router || (window.SPA && window.SPA.Router);
        var errorBanner = deps.errorBanner || { show: function () {} };
        var STATUS_SORT_ORDER = deps.STATUS_SORT_ORDER || {};
        var STATUS_POLL_INTERVAL = deps.STATUS_POLL_INTERVAL || 5000;
        var MEETINGS_POLL_INTERVAL = deps.MEETINGS_POLL_INTERVAL || 15000;
        var MEETINGS_PAGE_SIZE = 50;
        var MEETINGS_SCROLL_THRESHOLD = 120;

        if (!App || !Router) {
            throw new Error("MeetingListPanel requires App and Router");
        }

        var ListPanel = (function () {
            var _meetings = [];           // 전체 회의 목록 데이터
            var _activeId = null;         // 현재 활성화된 회의 ID
            var _seenMicWarnings = new Map();
            var _pendingMicWarnings = new Map();
            var _listEl = null;           // #listContent 엘리먼트
            var _searchEl = null;         // #listSearchInput 엘리먼트
            var _sortEl = null;           // #listSortSelect 엘리먼트
            var _countEl = null;          // #listCount 엘리먼트
            var _statusDot = null;        // #statusDot 엘리먼트
            var _statusText = null;       // #statusText 엘리먼트
            var _statusTimer = null;      // 상태 폴링 타이머
            var _meetingsTimer = null;    // 회의 목록 폴링 타이머
            var _recordingStatusTimer = null;
            var _searchTimeout = null;    // 검색 디바운스 타이머
            var _meetingsTotal = 0;       // 서버 기준 전체 회의 수
            var _meetingsHasMore = false; // 추가 페이지 존재 여부
            var _meetingsLoading = false; // 첫 페이지/새로고침 로딩 중
            var _meetingsLoadingMore = false; // 추가 페이지 로딩 중
            var _pageOrder = "newest";
            var _loadedOrder = "newest";
            var _pageGeneration = 0;

            // 다중 선택 상태 (bulk-actions §A)
            // _selectedIds: 현재 체크된 meeting_id 의 Set
            // _lastClickedId: Shift+클릭 범위 선택의 앵커 (마지막 단일 토글 id)
            var _selectedIds = new Set();
            var _lastClickedId = null;

            /**
             * 선택 변경 시 호출 — UI 동기화 + recap:selection-changed 이벤트 발행.
             * BulkActionBar 가 이 이벤트를 받아 슬라이드 다운/업.
             */
            function _emitSelectionChanged() {
                var ids = [];
                _selectedIds.forEach(function (id) { ids.push(id); });
                _syncSelectionUI();
                try {
                    document.dispatchEvent(new CustomEvent("recap:selection-changed", {
                        detail: { count: ids.length, ids: ids },
                    }));
                } catch (_) { /* 구버전 브라우저 폴백 — 무시 */ }
            }

            /**
             * 모든 .meeting-item 의 aria-checked / .selected 클래스를
             * _selectedIds 와 동기화. 옵션 B (ARIA-only) — span 체크박스는
             * aria-hidden 이고 부모 .meeting-item 의 aria-checked 가 SR 단일 진실.
             */
            function _syncSelectionUI() {
                if (!_listEl) return;
                var items = _listEl.querySelectorAll(".meeting-item");
                items.forEach(function (item) {
                    var id = item.getAttribute("data-meeting-id");
                    var checked = id != null && _selectedIds.has(id);
                    item.classList.toggle("selected", checked);
                    item.setAttribute("aria-checked", checked ? "true" : "false");
                });
                // 부모 컨테이너에 selection-mode 클래스 토글 (체크박스 항상 표시 등 CSS 대상)
                if (_selectedIds.size > 0) {
                    _listEl.classList.add("selection-mode-active");
                    _listEl.classList.add("meetings-list--selecting");
                } else {
                    _listEl.classList.remove("selection-mode-active");
                    _listEl.classList.remove("meetings-list--selecting");
                }
            }

            /**
             * 단일 항목 토글.
             */
            function _toggleSelection(id) {
                if (_selectedIds.has(id)) {
                    _selectedIds.delete(id);
                } else {
                    _selectedIds.add(id);
                }
                _lastClickedId = id;
                _emitSelectionChanged();
            }

            /**
             * Shift+클릭 범위 선택 — 앵커(_lastClickedId) 부터 현재 항목까지 모두 선택.
             */
            function _selectRange(fromId, toId) {
                if (!_listEl) return;
                var items = Array.prototype.slice.call(
                    _listEl.querySelectorAll(".meeting-item")
                );
                var fromIdx = -1;
                var toIdx = -1;
                items.forEach(function (it, idx) {
                    var mid = it.getAttribute("data-meeting-id");
                    if (mid === fromId) fromIdx = idx;
                    if (mid === toId) toIdx = idx;
                });
                if (fromIdx < 0 || toIdx < 0) {
                    // 앵커 없으면 단순 토글
                    _toggleSelection(toId);
                    return;
                }
                var lo = Math.min(fromIdx, toIdx);
                var hi = Math.max(fromIdx, toIdx);
                for (var i = lo; i <= hi; i++) {
                    var mid2 = items[i].getAttribute("data-meeting-id");
                    if (mid2) _selectedIds.add(mid2);
                }
                _lastClickedId = toId;
                _emitSelectionChanged();
            }

            /**
             * 외부에서 선택 전체 해제 (BulkActionBar dismiss / 액션 후 자동 종료).
             */
            function clearSelection() {
                if (_selectedIds.size === 0) return;
                _selectedIds.clear();
                _lastClickedId = null;
                _emitSelectionChanged();
            }

            function clearSelectedIds(ids) {
                ids.forEach(function (id) { _selectedIds.delete(id); });
                _emitSelectionChanged();
            }

            /**
             * 외부에서 현재 선택된 id 목록 조회 (BulkActionBar 액션 클릭 시).
             */
            function getSelectedIds() {
                var arr = [];
                _selectedIds.forEach(function (id) { arr.push(id); });
                return arr;
            }

            /**
             * 리스트 패널을 초기화한다.
             */
            function init() {
                _listEl = document.getElementById("listContent");
                _searchEl = document.getElementById("listSearchInput");
                _sortEl = document.getElementById("listSortSelect");
                _countEl = document.getElementById("listCount");
                _statusDot = document.getElementById("statusDot");
                _statusText = document.getElementById("statusText");

                // 검색 입력 디바운스
                if (_searchEl) {
                    _searchEl.addEventListener("input", function () {
                        clearTimeout(_searchTimeout);
                        _searchTimeout = setTimeout(function () {
                            _applyFilterAndSort();
                        }, 250);
                    });
                }

                // 정렬 변경
                if (_sortEl) {
                    _sortEl.addEventListener("change", function () {
                        var order = _sortEl.value === "oldest" ? "oldest" : "newest";
                        if (order !== _pageOrder) {
                            _pageOrder = order;
                            _pageGeneration++;
                            _meetingsLoading = false;
                            _meetingsLoadingMore = false;
                            if (_meetingsHasMore || !_meetings.length) loadMeetings();
                            else _loadedOrder = order;
                        }
                        _applyFilterAndSort();
                    });
                }

                // 목록 끝 근처에 도달하면 다음 50건을 이어서 로드한다.
                if (_listEl) {
                    _listEl.addEventListener("scroll", _handleListScroll, { passive: true });
                }

                // WebSocket 이벤트 리스닝 — 회의 목록 자동 갱신
                var micWarning = document.getElementById("micGlobalWarning");
                var micWarningOpen = document.getElementById("micGlobalWarningOpen");
                var micWarningClose = document.getElementById("micGlobalWarningClose");
                document.addEventListener("ws:mic_transcription_warning", function (event) {
                    var detail = event.detail || {};
                    if (!detail.meeting_id || !micWarning) return;
                    if (!["empty", "low_volume", "retry_failed"].includes(detail.status)) return;
                    var id = detail.meeting_id;
                    var stamp = JSON.stringify([detail.job_id, detail.status]);
                    var seen = _seenMicWarnings.get(id);
                    try { seen = seen || sessionStorage.getItem("recap.micWarning." + id); } catch (_) {}
                    if (seen === stamp) return;
                    if (_activeId === id) {
                        _acknowledgeMicWarning(id, stamp);
                        return;
                    }
                    _pendingMicWarnings.set(id, { stamp: stamp, message: detail.message });
                    _renderPendingMicWarning();
                });
                if (micWarningOpen) micWarningOpen.addEventListener("click", function () {
                    if (micWarning.dataset.meetingId) {
                        Router.navigate("/app/viewer/" + encodeURIComponent(micWarning.dataset.meetingId));
                    }
                });
                if (micWarningClose) micWarningClose.addEventListener("click", function () {
                    _acknowledgeMicWarning(micWarning.dataset.meetingId, micWarning.dataset.stamp);
                    _renderPendingMicWarning();
                });
                document.addEventListener("ws:pipeline_status", function (event) {
                    var detail = event.detail || {};
                    if (!detail.meeting_id || detail.step !== "transcribe" || detail.status !== "transcribing") return;
                    _seenMicWarnings.delete(detail.meeting_id);
                    _pendingMicWarnings.delete(detail.meeting_id);
                    try { sessionStorage.removeItem("recap.micWarning." + detail.meeting_id); } catch (_) {}
                    _renderPendingMicWarning();
                });
                document.addEventListener("ws:job_completed", function () {
                    loadMeetings({ preserveLoaded: true });
                });
                document.addEventListener("ws:job_added", function () {
                    loadMeetings({ preserveLoaded: true });
                });

                // WebSocket 연결 상태 표시
                document.addEventListener("ws:connection", function (e) {
                    if (e.detail.connected) {
                        _statusDot.className = "status-dot connected";
                        App.safeText(_statusText, "연결됨");
                    } else {
                        _statusDot.className = "status-dot disconnected";
                        App.safeText(_statusText, "연결 끊김 — 재연결 중...");
                    }
                });

                // 녹음 이벤트 처리 (플로팅 바)
                // ──────────────────────────────────────────────
                // 녹음 경과시간 표시 전략:
                //   - 백엔드는 10초마다 `ws:recording_duration` 을 쏜다 (싱크 포인트)
                //   - 프론트는 싱크 포인트를 기준선으로 잡고, 로컬 1초 타이머로
                //     부드럽게 증가시킨다. 다음 싱크가 오면 드리프트를 보정한다.
                //   - 탭 전환(SPA 뷰 이동)에는 영향받지 않지만, 브라우저 탭
                //     자체가 백그라운드로 가면 setInterval 이 throttle 되므로
                //     포커스 복귀 시 다음 싱크 포인트(최대 10초)에 정확히 보정된다.
                // ──────────────────────────────────────────────
                var _recTickTimer = null;
                var _recBaseSeconds = 0;          // 마지막 싱크 시점의 서버 초
                var _recBaseWallClock = 0;        // 그 싱크를 받은 로컬 타임스탬프 (ms)
                var _recMeetingId = null;
                var _recTerminal = false;
                var _recActive = false;
                var _recRecovering = false;
                var _recEpoch = 0;
                var _recUpdate = 0;
                var _recMinimum = 0;
                var shortDialog = document.getElementById("shortRecordingDialog");
                var _recStatusPending = null;
                var _recFailureSignature = "";
                var failureIdentity = null;
                var failureNotice = document.getElementById("recordingFailure");
                var failureDismissKey = "recap.dismissedRecordingFailure";
                var dismissedFailure = "";
                try { dismissedFailure = localStorage.getItem(failureDismissKey) || ""; } catch (_) {}
                function _dismissRecordingFailure() {
                    dismissedFailure = _recFailureSignature;
                    failureNotice.hidden = true;
                    try { localStorage.setItem(failureDismissKey, dismissedFailure); } catch (_) {}
                    if (failureIdentity && failureIdentity.occurred_at) {
                        // 네이티브 창의 웹 저장소는 창을 닫으면 초기화된다.
                        App.apiRequest("/recording/error/acknowledge", {
                            method: "POST",
                            headers: {"Content-Type": "application/json"},
                            body: JSON.stringify(failureIdentity),
                            keepalive: true,
                        }).catch(function () { /* 오프라인에서도 이 창에서는 확인 상태를 유지한다. */ });
                    }
                }
                var closeFailure = document.getElementById("recordingFailureClose");
                if (closeFailure) closeFailure.addEventListener("click", _dismissRecordingFailure);
                if (failureNotice) failureNotice.addEventListener("keydown", function (event) {
                    if (event.key === "Escape") {
                        event.stopPropagation();
                        _dismissRecordingFailure();
                    }
                });
                window.addEventListener("storage", function (event) {
                    if (event.key !== failureDismissKey) return;
                    dismissedFailure = event.newValue || "";
                    if (failureNotice && dismissedFailure === _recFailureSignature) failureNotice.hidden = true;
                });
                var outcomeNotice = document.getElementById("recordingOutcome");
                var outcome = null;
                var outcomeQuery = null;
                var outcomeStamp = "";
                var shortFolder = document.getElementById("recordingOutcomeShortFolder");
                shortFolder.addEventListener("click", async function () {
                    try {
                        var opened = await App.apiPost("/system/open-audio-folder?short_recordings=true", {});
                        if (!opened.opened) errorBanner.show("짧은 녹음 폴더: " + opened.path);
                    } catch (error) { errorBanner.show(error.message); }
                });

                function _hideOutcome() {
                    if (outcomeNotice) outcomeNotice.hidden = true;
                    outcome = null;
                    outcomeQuery = null;
                }

                var closeOutcome = document.getElementById("recordingOutcomeClose");
                if (closeOutcome) closeOutcome.addEventListener("click", function () {
                    _hideOutcome();
                    try { sessionStorage.setItem("recap.dismissedRecording", outcomeStamp); } catch (_) {}
                });

                async function _refreshOutcomeTracks() {
                    if (!outcome || !outcome.saved || outcome.short_recording || outcome.low_signal || outcomeQuery || outcomeNotice.hidden) return;
                    var current = outcome;
                    outcomeQuery = current;
                    try {
                        var tracks = await Promise.all(current.files.map(async function (name) {
                            var id = name.replace(/\.[^.]+$/, "");
                            try {
                                var meeting = await App.apiRequest("/meetings/" + encodeURIComponent(id));
                                if (meeting.meeting_id !== id) return {name: name, label: "전사 상태 확인 필요"};
                                var label = App.getStatusLabel(meeting);
                                if (meeting.status === "recorded") label = "전사 시작 전";
                                if (meeting.status === "queued") label = "전사 대기열에 등록됨";
                                if (label === "완료") label = "전사 완료";
                                return {name: name, id: id, label: label || "전사 상태 확인 필요"};
                            } catch (error) {
                                return {name: name, label: error.status === 404 ? "미등록 · 전사 시작 전" : "전사 상태 확인 필요"};
                            }
                        }));
                        if (outcome !== current) return;
                        var message = tracks.map(function (track) {
                            return tracks.length > 1 ? track.name + " · " + track.label : track.label;
                        }).join("\n");
                        if (current.reason) message += "\n" + current.reason;
                        var messageEl = document.getElementById("recordingOutcomeMessage");
                        if (messageEl.textContent !== message) App.safeText(messageEl, message);
                        var links = document.getElementById("recordingOutcomeLinks");
                        var registered = tracks.filter(function (track) { return track.id; });
                        var ids = JSON.stringify(registered.map(function (track) { return track.id; }));
                        if (links.dataset.ids !== ids) {
                            links.dataset.ids = ids;
                            links.replaceChildren();
                            registered.forEach(function (track) {
                                var link = document.createElement("a");
                                link.href = "/app/viewer/" + encodeURIComponent(track.id);
                                link.textContent = tracks.length > 1 ? track.name + " 열기" : "회의 열기";
                                link.addEventListener("click", function (event) {
                                    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
                                    event.preventDefault();
                                    Router.navigate(link.getAttribute("href"));
                                });
                                links.appendChild(link);
                            });
                        }
                    } finally {
                        if (outcomeQuery === current) outcomeQuery = null;
                    }
                }

                function _onOutcomeJobUpdate(event) {
                    if (!outcome || !outcome.saved) return;
                    var id = (event.detail || {}).meeting_id;
                    if (outcome.files.some(function (name) { return name.replace(/\.[^.]+$/, "") === id; })) {
                        _refreshOutcomeTracks();
                    }
                }
                ["ws:job_added", "ws:job_completed", "ws:pipeline_status"].forEach(function (name) {
                    document.addEventListener(name, _onOutcomeJobUpdate);
                });

                function _showOutcome(detail) {
                    if (!outcomeNotice || !detail || !detail.ended_at || !Array.isArray(detail.files) || typeof detail.saved !== "boolean") return;
                    var stamp = detail.meeting_id + "/" + detail.ended_at;
                    if (outcomeStamp !== stamp) {
                        _hideOutcome();
                        outcomeStamp = stamp;
                        try { if (sessionStorage.getItem("recap.dismissedRecording") === stamp) return; } catch (_) {}
                        outcome = detail;
                        var files = detail.files || [];
                        var title = detail.saved ? "녹음 파일을 저장했습니다" : "녹음 파일을 저장하지 않았습니다";
                        if (detail.saved && files.length < detail.expected_files) {
                            title = "녹음 파일 " + detail.expected_files + "개 중 " + files.length + "개를 저장했습니다";
                        }
                        App.safeText(document.getElementById("recordingOutcomeTitle"), title);
                        var message = detail.saved ? "전사 상태 확인 중…" : detail.reason + " 전사를 시작하지 않았습니다.";
                        if (detail.short_recording || detail.low_signal) {
                            message = detail.reason + "\n" + files.join(", ");
                            var homeShortFolder = document.getElementById("homeShortFolder");
                            if (homeShortFolder) homeShortFolder.hidden = false;
                        }
                        shortFolder.hidden = !(detail.short_recording || detail.low_signal);
                        shortFolder.textContent = detail.low_signal ? "보관 원본 폴더 열기" : "짧은 녹음 폴더 열기";
                        App.safeText(document.getElementById("recordingOutcomeMessage"), message);
                        _setRecordingText("recordingOutcomeGaps", App.formatRecordingGaps(detail.gaps));
                        var links = document.getElementById("recordingOutcomeLinks");
                        links.replaceChildren();
                        delete links.dataset.ids;
                        outcomeNotice.hidden = false;
                    }
                    _refreshOutcomeTracks();
                }
                function _formatRecDuration(sec) {
                    var s0 = Math.floor(sec);
                    if (s0 < 0) s0 = 0;
                    var m = Math.floor(s0 / 60);
                    var s = s0 % 60;
                    var pad = function (n) { return n < 10 ? "0" + n : "" + n; };
                    return pad(m) + ":" + pad(s);
                }
                function _elapsedRecordingSeconds() {
                    return _recRecovering ? _recBaseSeconds : _recBaseSeconds + (Date.now() - _recBaseWallClock) / 1000;
                }
                function _renderRecDuration() {
                    var cur = _elapsedRecordingSeconds();
                    var remaining = Math.ceil(_recMinimum - cur);
                    ["recordingPillCountdown", "recordingOverlayCountdown"].forEach(function (id) {
                        var label = document.getElementById(id);
                        label.hidden = _recRecovering || remaining <= 0;
                        if (!label.hidden) App.safeText(label, "전사 최소 길이까지 " + remaining + "초");
                    });
                    if (remaining <= 0 && shortDialog.open) shortDialog.close("continue");
                    var pillDur = document.getElementById("recordingDuration");
                    if (pillDur) App.safeText(pillDur, _formatRecDuration(cur));
                    var overlayTimer = document.getElementById("recordingOverlayTimer");
                    if (overlayTimer) App.safeText(overlayTimer, App.formatRecordingClock(cur));
                    var overlayMeta = document.getElementById("recordingOverlayMetaDuration");
                    if (overlayMeta) App.safeText(overlayMeta, App.formatRecordingClock(cur));
                }
                function _stopRecTicker() {
                    if (_recTickTimer) {
                        clearInterval(_recTickTimer);
                        _recTickTimer = null;
                    }
                    _recBaseSeconds = 0;
                    _recBaseWallClock = 0;
                    App.safeText(document.getElementById("recordingDuration"), "00:00");
                    App.safeText(document.getElementById("recordingOverlayTimer"), "00:00:00");
                    App.safeText(document.getElementById("recordingOverlayMetaDuration"), "00:00:00");
                }

                // 녹음 HUD 상태 제어 — overlay(기본) ↔ pill(최소화) 배타 표시.
                // _recOverlayShown 이 true 면 pill 은 숨김, false 면 pill 표시.
                function _setHudA11y(el, visible) {
                    if (!el) return;
                    el.hidden = !visible;
                    el.inert = !visible;
                    el.setAttribute("aria-hidden", visible ? "false" : "true");
                }

                function _showRecHUD(mode) {
                    // mode: "overlay" | "pill" | "none"
                    var pill = document.getElementById("recordingStatus");
                    var overlay = document.getElementById("recordingOverlay");
                    if (mode === "overlay") {
                        if (pill) {
                            pill.classList.remove("visible");
                            _setHudA11y(pill, false);
                        }
                        if (overlay) {
                            _setHudA11y(overlay, true);
                            overlay.classList.add("visible");
                        }
                    } else if (mode === "pill") {
                        if (overlay) {
                            overlay.classList.remove("visible");
                            _setHudA11y(overlay, false);
                        }
                        if (pill) {
                            _setHudA11y(pill, true);
                            pill.classList.add("visible");
                        }
                    } else {
                        if (pill) {
                            pill.classList.remove("visible");
                            _setHudA11y(pill, false);
                        }
                        if (overlay) {
                            overlay.classList.remove("visible");
                            _setHudA11y(overlay, false);
                        }
                    }
                }

                function _renderRecLevels(levels) {
                    var panel = document.getElementById("recordingChannelLevels");
                    if (!panel) return;
                    var wave = document.querySelector("#recordingOverlay .recording-wave");
                    var caption = document.getElementById("recordingOverlayMetaLevel");
                    var valid = levels && Number.isFinite(levels.mic_dbfs)
                        && Number.isFinite(levels.system_dbfs);
                    panel.hidden = !valid;
                    if (wave) wave.hidden = _recRecovering || Boolean(valid);
                    if (caption) App.safeText(caption, valid ? "채널별 입력 음량" : "녹음 진행 중");
                    if (valid) {
                        document.getElementById("recordingMicLevel").value = Math.max(-72, levels.mic_dbfs);
                        document.getElementById("recordingSystemLevel").value = Math.max(-72, levels.system_dbfs);
                    }
                }

                function _setRecordingText(id, text) {
                    var el = document.getElementById(id);
                    // 상태 폴링 때 같은 안내를 화면 읽기 프로그램이 다시 읽지 않도록 한다.
                    if (el.textContent !== text) App.safeText(el, text);
                    if (el.hidden !== !text) el.hidden = !text;
                }

                function _syncRecHUD(detail) {
                    var recovering = detail.state === "recovering";
                    _recMeetingId = detail.meeting_id || _recMeetingId;
                    if (!recovering || !_recRecovering) _recBaseSeconds = detail.duration_seconds || 0;
                    if (recovering !== _recRecovering) {
                        _recRecovering = recovering;
                        if (shortDialog.open) shortDialog.close("continue");
                        if (!document.getElementById("recordingOverlayStopBtn").disabled) _setRecStopping(false);
                    }
                    _recBaseWallClock = Date.now();
                    if (Number.isFinite(detail.min_duration_seconds)) _recMinimum = detail.min_duration_seconds;
                    if (recovering && _recTickTimer) {
                        clearInterval(_recTickTimer);
                        _recTickTimer = null;
                    }
                    if (!recovering && !_recTickTimer) _recTickTimer = setInterval(_renderRecDuration, 1000);
                    _renderRecDuration();
                    _renderRecLevels(recovering ? null : detail.audio_levels);
                    document.getElementById("recordingOverlay").toggleAttribute("data-recovering", recovering);
                    document.getElementById("recordingStatus").toggleAttribute("data-recovering", recovering);
                    var gaps = App.formatRecordingGaps(detail.gaps);
                    var label = gaps ? "녹음 재개됨" : "녹음 중";
                    var notes = [];
                    if (recovering) {
                        label = "녹음 중단 · 재연결 중";
                        notes.push("연결될 때까지 음성이 저장되지 않습니다.");
                    }
                    if (gaps) notes.push(gaps);
                    var quiet = "";
                    if (!recovering && detail.quiet_channel === "mic") {
                        quiet = "마이크 음량 낮음";
                        notes.push("내 마이크가 한동안 조용합니다. 음소거 중이면 정상입니다. 말하고 있다면 입력 장치를 확인하세요.");
                    } else if (!recovering && detail.quiet_channel === "system") {
                        quiet = "상대 음량 낮음";
                        notes.push("Zoom·시스템 소리가 한동안 작습니다. 상대방이 말하고 있다면 Zoom의 스피커 설정을 확인하세요.");
                    }
                    if (!recovering && !quiet && detail.weak_channel) {
                        quiet = detail.weak_channel === "mic" ? "마이크 신호 약함" : "상대 신호 약함";
                        notes.push("한쪽에 매우 작은 소리만 들어옵니다. 대화 중이라면 입력과 출력 장치를 확인하세요.");
                    }
                    var sources = {zoom_split: "내 마이크와 Zoom 분리", split: "마이크와 시스템 분리",
                        mixed: "마이크와 시스템 혼합", multi: "마이크와 시스템 개별 파일",
                        system: "시스템 소리만", mic: "마이크만"};
                    var source = sources[detail.capture_mode] || "입력 확인 중";
                    if (!recovering && ["system", "mic", "mixed"].indexOf(detail.capture_mode) >= 0) {
                        notes.push("현재 입력에서는 내 목소리와 상대 소리를 별도 채널로 저장할 수 없습니다.");
                    }
                    _setRecordingText("recordingPillLabel", label + (quiet ? " · " + quiet : ""));
                    _setRecordingText("recordingOverlayTitle", label);
                    _setRecordingText("recordingSourceLabel", recovering ? label : label + " · " + source);
                    _setRecordingText("recordingContinuity", notes.join("\n"));
                }

                function _finishRecHUD() {
                    if (shortDialog.open) shortDialog.close("continue");
                    _recEpoch += 1;
                    _recActive = false;
                    _recRecovering = false;
                    _recTerminal = true;
                    _showRecHUD("none");
                    _stopRecTicker();
                    _renderRecLevels(null);
                }

                function _renderRecordingFailure(detail) {
                    detail = detail || {};
                    // 상태 조회와 실시간 알림은 같은 실패를 서로 다른 필드 순서로 전달할 수 있다.
                    var identity = {meeting_id: detail.meeting_id || null, occurred_at: detail.occurred_at || ""};
                    var signature = JSON.stringify(identity);
                    if (detail.acknowledged) dismissedFailure = signature;
                    if (_recFailureSignature === signature) {
                        if (failureNotice && detail.acknowledged) failureNotice.hidden = true;
                        return;
                    }
                    failureIdentity = identity;
                    _recFailureSignature = signature;
                    _hideOutcome();
                    _finishRecHUD();
                    _recMeetingId = detail.meeting_id || _recMeetingId;
                    if (!failureNotice) return;
                    if (dismissedFailure === signature) {
                        failureNotice.hidden = true;
                        return;
                    }
                    var message = detail.error || detail.message;
                    // 기존 헬퍼에서 입력을 받기 전에만 반환하던 고정 안내.
                    var legacyInput = !detail.phase && message === "Core Audio에서 마이크와 Zoom 입력 채널을 열 수 없습니다.";
                    var startup = detail.phase === "startup" || legacyInput;
                    var storage = detail.stage === "wav_write" || detail.stage === "wav_finalize";
                    var advice = "오류 내용을 확인한 뒤 새 녹음을 시작해 주세요.";
                    if (storage || (!startup && !detail.phase)) {
                        advice = "저장 공간과 폴더 접근 권한을 확인한 뒤 새 녹음을 시작해 주세요.";
                    } else if (detail.error_domain === "RecapCapture" && detail.error_code === 1) {
                        advice = "마이크 접근을 허용한 뒤 녹음을 다시 시도해 주세요.";
                    } else if (legacyInput || detail.stage === "input_layout" || detail.stage === "first_frame_wait") {
                        advice = "Mac의 사운드 입력 장치를 확인한 뒤 녹음을 다시 시도해 주세요.";
                    }
                    App.safeText(document.getElementById("recordingFailureTitle"),
                        startup ? "녹음을 시작하지 못했습니다" : "오류로 녹음이 중단됐습니다");
                    var failureTime = document.getElementById("recordingFailureTime");
                    failureTime.hidden = !detail.occurred_at;
                    App.safeText(failureTime, detail.occurred_at
                        ? (startup ? "시작 실패 시각 " : "중단 시각 ") + App.formatDate(detail.occurred_at) : "");
                    App.safeText(document.getElementById("recordingFailureMessage"), message ||
                        (startup ? "녹음 준비를 완료하지 못했습니다." : "녹음을 정상적으로 완료하지 못했습니다."));
                    var diagnostic = document.getElementById("recordingFailureDiagnostic");
                    var info = _recordingFailureDiagnostic(detail);
                    App.safeText(diagnostic, info);
                    diagnostic.hidden = !info;
                    var preserved = document.getElementById("recordingFailurePreserved");
                    preserved.hidden = startup && !detail.partial_files_preserved;
                    App.safeText(preserved, detail.partial_files_preserved
                        ? (startup && detail.partial_audio_detected !== true ? "준비 중 생성된 파일에서 재생할 수 있는 음성은 확인되지 않았습니다."
                            : "부분 녹음 파일을 보존했습니다. 불완전할 수 있어 자동 전사하지 않았습니다. 복구 가능한 파일은 홈의 ‘남은 녹음 복구’에서 저장할 수 있습니다.")
                        : (startup ? "" : "저장된 부분 파일은 확인되지 않았습니다. 이번 녹음은 자동 전사하지 않았습니다."));
                    App.safeText(document.getElementById("recordingFailureAdvice"), advice);
                    _setRecordingText("recordingFailureGaps", App.formatRecordingGaps(detail.gaps));
                    var names = Array.isArray(detail.partial_file_names) ? detail.partial_file_names : [];
                    var list = document.getElementById("recordingFailureFileList");
                    list.textContent = "";
                    names.forEach(function (name) {
                        var item = document.createElement("li");
                        item.textContent = String(name);
                        list.appendChild(item);
                    });
                    var files = document.getElementById("recordingFailureFiles");
                    App.safeText(files.querySelector("summary"),
                        startup && detail.partial_audio_detected !== true ? "준비 중 생성된 파일" : "보존된 부분 파일");
                    files.open = false;
                    files.hidden = names.length === 0;
                    failureNotice.hidden = false;
                }

                function _recordingFailureDiagnostic(detail) {
                    var stages = {
                        startup: "시작 준비", input_layout: "입력 채널", first_frame_wait: "첫 입력 대기",
                        helper_prepare: "헬퍼 준비", helper_launch: "헬퍼 시작", input_queue: "입력 대기열",
                        writer_queue: "저장 대기열", audio_convert: "오디오 변환", wav_write: "WAV 쓰기",
                        meter_write: "음량 기록", stop_wait: "종료 대기", device_stop: "장치 종료",
                        wav_finalize: "WAV 마무리", process_exit: "프로세스 종료", frame_stall: "입력 프레임 중단"
                    };
                    var stage = Object.hasOwn(stages, detail.stage) ? stages[detail.stage] : "";
                    var domain = detail.error_domain;
                    var known = ["RecapCapture", "NSOSStatusErrorDomain", "NSPOSIXErrorDomain",
                        "NSCocoaErrorDomain", "AVFoundationErrorDomain", "other"].includes(domain);
                    if (detail.stage === "input_layout" && domain === "RecapCapture") {
                        if (detail.error_code === 6) stage = "입력 형식";
                        if (detail.error_code === 7) stage = "입력 버퍼";
                    }
                    var parts = stage ? [stage] : [];
                    if (known) {
                        parts.push(domain + (Number.isSafeInteger(detail.error_code) ? " " + detail.error_code : ""));
                    } else if (Number.isSafeInteger(detail.error_code)) {
                        parts.push("코드 " + detail.error_code);
                    }
                    if (Number.isSafeInteger(detail.exit_code)) parts.push("종료 " + detail.exit_code);
                    return parts.join(" · ");
                }

                function _beginRecHUD(detail, mode) {
                    if (shortDialog.open) shortDialog.close("continue");
                    _recMinimum = Number(detail.min_duration_seconds) || 0;
                    _recEpoch += 1;
                    _recActive = true;
                    _recRecovering = false;
                    _recTerminal = false;
                    _recMeetingId = detail.meeting_id || null;
                    _recFailureSignature = "";
                    failureIdentity = null;
                    _hideOutcome();
                    if (failureNotice) failureNotice.hidden = true;
                    _showRecHUD(mode);
                    _syncRecHUD(detail);
                    _setRecStopping(false);
                }

                function _setRecStopping(stopping) {
                    var label = _recRecovering ? "재개 취소하고 끝내기" : "녹음 끝내기";
                    if (stopping) label = "저장 확인 중…";
                    var overlayStop = document.getElementById("recordingOverlayStopBtn");
                    var pillStop = document.getElementById("recordingStopBtn");
                    if (overlayStop) {
                        overlayStop.disabled = stopping;
                        App.safeText(overlayStop, label);
                    }
                    if (pillStop) {
                        pillStop.disabled = stopping;
                        pillStop.title = label;
                        pillStop.setAttribute("aria-label", label);
                    }
                }

                function _currentRecEvent(detail) {
                    return !_recMeetingId || !detail.meeting_id || detail.meeting_id === _recMeetingId;
                }

                function _refreshRecordingStatus() {
                    if (_recStatusPending) return _recStatusPending;
                    var epoch = _recEpoch;
                    var update = _recUpdate;
                    _recStatusPending = App.apiRequest("/recording/status").then(function (rec) {
                        // 조회 중 도착한 재연결·재개 알림을 이전 상태 응답으로 되돌리지 않는다.
                        if (!rec || epoch !== _recEpoch || update !== _recUpdate) return false;
                        _recMinimum = Number(rec.min_duration_seconds) || 0;
                        if (rec.last_error) {
                            _renderRecordingFailure(rec.last_error);
                            return true;
                        }
                        if (rec.is_recording) {
                            if (!_recActive || (rec.meeting_id && rec.meeting_id !== _recMeetingId)) {
                                _beginRecHUD(rec, "pill");
                            } else {
                                _syncRecHUD(rec);
                            }
                        } else if (_recActive && rec.state !== "stopping") {
                            _finishRecHUD();
                        }
                        if (!rec.is_recording && rec.last_stop && rec.state === "idle") _showOutcome(rec.last_stop);
                        return false;
                    }).catch(function () { return false; }).finally(function () { _recStatusPending = null; });
                    return _recStatusPending;
                }

                // 채널별 음량이 없는 녹음에서는 진행 표시를 사용한다.
                (function mountRecordingWaveBars() {
                    var wave = document.querySelector("#recordingOverlay .recording-wave");
                    if (!wave || wave.childElementCount > 0) return;
                    for (var i = 0; i < 48; i++) {
                        var span = document.createElement("span");
                        // 각 bar 에 다른 animation-delay 로 자연스러운 파도 효과
                        span.style.animationDelay = (-(Math.random() * 1.2)).toFixed(2) + "s";
                        wave.appendChild(span);
                    }
                })();

                document.addEventListener("ws:recording_started", function (event) {
                    // 새 녹음 → overlay 기본 표시
                    _beginRecHUD(event.detail || {}, "overlay");
                    loadMeetings();
                });
                document.addEventListener("ws:recording_stopped", function (event) {
                    var detail = event.detail || {};
                    if (!_currentRecEvent(detail) || _recFailureSignature) return;
                    _finishRecHUD();
                    _showOutcome(detail);
                    loadMeetings();
                });
                document.addEventListener("ws:recording_duration", function (e) {
                    // 백엔드 싱크 포인트: 기준선을 갱신하고 즉시 렌더
                    var detail = e.detail || {};
                    if (_recTerminal || !_currentRecEvent(detail)) return;
                    _recUpdate += 1;
                    if (!_recActive) _beginRecHUD(detail, "overlay");
                    else _syncRecHUD(detail);
                });
                function onRecordingError(e) {
                    var detail = e.detail || {};
                    if (!_currentRecEvent(detail)) {
                        // 시작 이벤트를 놓쳤을 수도 있으므로 현재 녹음의 서버 상태로 확인한다.
                        _refreshRecordingStatus();
                        return;
                    }
                    _renderRecordingFailure(detail);
                    loadMeetings();
                }
                document.addEventListener("ws:recording_error", onRecordingError);
                document.addEventListener("recap:recording-start-failed", function (e) {
                    onRecordingError(e);
                    e.preventDefault();
                });

                // Overlay ↔ pill 전환 버튼들
                (function bindRecOverlayControls() {
                    var expandBtn = document.getElementById("recordingExpandBtn");
                    if (expandBtn) {
                        expandBtn.addEventListener("click", function () {
                            _showRecHUD("overlay");
                        });
                    }

                    async function sendStop() {
                        if (!_recActive) return;
                        var stopEpoch = _recEpoch;
                        if (document.getElementById("recordingOverlayStopBtn").disabled) return;
                        _setRecStopping(true);
                        try {
                            var detail = await App.apiRequest("/recording/stop", {
                                method: "POST", headers: {"Content-Type": "application/json"},
                                body: JSON.stringify({meeting_id: _recMeetingId})
                            });
                            if (!_currentRecEvent(detail) || _recFailureSignature || (stopEpoch !== _recEpoch && _recActive)) return;
                            if (_recActive) _finishRecHUD();
                            _showOutcome(detail);
                        } catch (err) {
                            if (stopEpoch !== _recEpoch && _recActive) return;
                            var failure = err.recordingError;
                            if (failure && failure.code === "capture_failed" && failure.occurred_at && _currentRecEvent(failure)) {
                                onRecordingError({detail: failure});
                                return;
                            }
                            if (_recStatusPending) await _recStatusPending;
                            var failedCapture = await _refreshRecordingStatus();
                            if (!failedCapture && !_recFailureSignature && !outcome) errorBanner.show("녹음 종료 결과 확인 필요: " + (err.message || "알 수 없는 오류"));
                            if (stopEpoch === _recEpoch) _setRecStopping(false);
                        }
                    }

                    var confirmedEpoch = null;
                    function requestStop() {
                        if (!_recRecovering && _recMinimum > _elapsedRecordingSeconds() && _recActive) {
                            confirmedEpoch = _recEpoch;
                            shortDialog.returnValue = "continue";
                            shortDialog.showModal();
                        } else {
                            sendStop();
                        }
                    }
                    shortDialog.addEventListener("close", function () {
                        if (shortDialog.returnValue === "save" && confirmedEpoch === _recEpoch) sendStop();
                        confirmedEpoch = null;
                    });
                    var pillStop = document.getElementById("recordingStopBtn");
                    if (pillStop) pillStop.addEventListener("click", requestStop);
                    // Overlay 내부 버튼들 — data-recording-action 속성으로 delegate
                    var overlay = document.getElementById("recordingOverlay");
                    if (overlay) {
                        overlay.addEventListener("click", function (e) {
                            var t = e.target.closest("[data-recording-action]");
                            if (!t) return;
                            var action = t.getAttribute("data-recording-action");
                            if (action === "minimize") {
                                _showRecHUD("pill");
                            } else if (action === "stop") {
                                requestStop();
                            }
                        });
                    }
                })();

                // 범용 안내 모달 (#infoModal) — 아직 구현되지 않은 기능 안내 등에 재사용.
                // 사용: showInfoModal("제목", "본문")
                function showInfoModal(title, message) {
                    var modal = document.getElementById("infoModal");
                    if (!modal) return;
                    var t = document.getElementById("infoModalTitle");
                    var m = document.getElementById("infoModalMessage");
                    if (t) App.safeText(t, title || "안내");
                    if (m) App.safeText(m, message || "");
                    modal.classList.remove("hidden");
                    var closeBtn = document.getElementById("infoModalClose");
                    if (closeBtn) closeBtn.focus();
                }
                function hideInfoModal() {
                    var modal = document.getElementById("infoModal");
                    if (!modal) return;
                    modal.classList.add("hidden");
                }
                // 닫기 버튼 + 배경 클릭 + ESC 키로 닫기
                var _infoModalEl = document.getElementById("infoModal");
                if (_infoModalEl) {
                    var _infoCloseBtn = document.getElementById("infoModalClose");
                    if (_infoCloseBtn) _infoCloseBtn.addEventListener("click", hideInfoModal);
                    _infoModalEl.addEventListener("click", function (e) {
                        // 컨테이너(= overlay)를 직접 눌렀을 때만 — 내부 모달 콘텐츠 클릭은 무시
                        if (e.target === _infoModalEl) hideInfoModal();
                    });
                    document.addEventListener("keydown", function (e) {
                        if (e.key === "Escape" && !_infoModalEl.classList.contains("hidden")) {
                            hideInfoModal();
                        }
                    });
                }

                // 가져오기 모달 (#importModal) — dropzone + 큐 + /api/uploads 업로드.
                var _importModalEl = document.getElementById("importModal");
                var _importDropzone = document.getElementById("importDropzone");
                var _importFileInput = document.getElementById("importFileInput");
                var _zoomFolderInput = document.getElementById("importZoomFolderInput");
                var _zoomFolderButton = document.getElementById("importZoomFolderButton");
                var _zoomFolders = new WeakMap();
                var _importQueue = document.getElementById("importQueue");
                var _importQueueList = document.getElementById("importQueueList");
                var _importNotice = document.getElementById("importNotice");
                var _importCancelBtn = document.getElementById("importModalCancel");
                var _importStartBtn = document.getElementById("importModalStart");
                var _importFiles = [];

                function _importFormatSize(bytes) {
                    if (!bytes || bytes < 0) return "—";
                    if (bytes < 1024) return bytes + " B";
                    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
                    if (bytes < 1024 * 1024 * 1024) return (bytes / 1024 / 1024).toFixed(1) + " MB";
                    return (bytes / 1024 / 1024 / 1024).toFixed(2) + " GB";
                }

                function _renderImportQueue() {
                    if (!_importQueueList) return;
                    _importQueueList.innerHTML = "";
                    _importFiles.forEach(function (f, idx) {
                        var row = document.createElement("div");
                        row.className = "import-queue-item";

                        var name = document.createElement("span");
                        name.className = "import-queue-item-name";
                        var displayName = _zoomFolders.has(f) ? _zoomFolders.get(f) + " / " + f.name : f.name;
                        name.textContent = displayName;
                        name.title = displayName;

                        var meta = document.createElement("span");
                        meta.className = "import-queue-item-meta";
                        meta.textContent = _importFormatSize(f.size);

                        var remove = document.createElement("button");
                        remove.type = "button";
                        remove.className = "import-queue-item-remove";
                        remove.setAttribute("aria-label", "제거");
                        remove.innerHTML = '<svg width="14" height="14" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="5" y1="5" x2="15" y2="15"></line><line x1="15" y1="5" x2="5" y2="15"></line></svg>';
                        remove.addEventListener("click", function () {
                            _importFiles.splice(idx, 1);
                            _renderImportQueue();
                        });

                        row.appendChild(name);
                        row.appendChild(meta);
                        row.appendChild(remove);
                        _importQueueList.appendChild(row);
                    });

                    if (_importQueue) _importQueue.hidden = _importFiles.length === 0;
                    if (_importStartBtn) _importStartBtn.disabled = _importFiles.length === 0;
                    if (_importNotice) {
                        _importNotice.hidden = _importFiles.length === 0;
                        if (_importFiles.length > 0) {
                            _importNotice.textContent =
                                _importFiles.length + "개 파일이 준비되었습니다. 가져온 파일은 확인 후 회의 목록에 표시됩니다.";
                        }
                    }
                }

                function _addImportFiles(fileList) {
                    if (!fileList) return;
                    for (var i = 0; i < fileList.length; i++) {
                        _importFiles.push(fileList[i]);
                    }
                    _renderImportQueue();
                }

                function _openImportModal() {
                    if (!_importModalEl) return;
                    _importModalEl.classList.remove("hidden");
                    if (_importDropzone) _importDropzone.focus();
                }

                function _closeImportModal() {
                    if (!_importModalEl) return;
                    _importModalEl.classList.add("hidden");
                }

                var _importBtn = document.getElementById("importBtn");
                if (_importBtn) {
                    _importBtn.addEventListener("click", _openImportModal);
                }

                if (_zoomFolderButton && _zoomFolderInput) {
                    _zoomFolderButton.hidden = !("webkitdirectory" in _zoomFolderInput);
                    _zoomFolderButton.addEventListener("click", function () { _zoomFolderInput.click(); });
                    _zoomFolderInput.addEventListener("change", function () {
                        var recordings = Array.from(_zoomFolderInput.files || []).filter(function (file) {
                            var parts = file.webkitRelativePath.split("/");
                            if (parts.length !== 2 || !/^audio(?:_only|\d+)\.m4a$/i.test(file.name)) return false;
                            _zoomFolders.set(file, parts[0]);
                            return true;
                        });
                        _addImportFiles(recordings);
                        if (!recordings.length && _importNotice) {
                            _importNotice.hidden = false;
                            _importNotice.textContent = "이 폴더에서 Zoom의 전체 회의 오디오를 찾지 못했습니다. 회의 하나의 녹음 폴더를 선택하거나 오디오 파일을 직접 가져오세요.";
                        }
                        _zoomFolderInput.value = "";
                    });
                }
                if (_importDropzone && _importFileInput) {
                    _importDropzone.addEventListener("click", function () {
                        _importFileInput.click();
                    });
                    _importDropzone.addEventListener("keydown", function (e) {
                        if (e.key === "Enter" || e.key === " ") {
                            e.preventDefault();
                            _importFileInput.click();
                        }
                    });
                    _importDropzone.addEventListener("dragover", function (e) {
                        e.preventDefault();
                        _importDropzone.classList.add("dragging");
                    });
                    _importDropzone.addEventListener("dragleave", function () {
                        _importDropzone.classList.remove("dragging");
                    });
                    _importDropzone.addEventListener("drop", function (e) {
                        e.preventDefault();
                        _importDropzone.classList.remove("dragging");
                        _addImportFiles(e.dataTransfer && e.dataTransfer.files);
                    });
                    _importFileInput.addEventListener("change", function () {
                        _addImportFiles(_importFileInput.files);
                        _importFileInput.value = ""; // 같은 파일 재선택 허용
                    });
                }

                if (_importCancelBtn) {
                    _importCancelBtn.addEventListener("click", function () {
                        _importFiles = [];
                        _renderImportQueue();
                        _closeImportModal();
                    });
                }
                if (_importStartBtn) {
                    _importStartBtn.addEventListener("click", async function () {
                        if (_importFiles.length === 0) return;
                        var originalLabel = _importStartBtn.textContent;
                        _importStartBtn.disabled = true;
                        if (_importNotice) {
                            _importNotice.hidden = false;
                            _importNotice.textContent = "업로드 시작…";
                        }

                        var succeeded = 0;
                        var failed = [];
                        // 직렬 업로드 — 동시 업로드는 디스크/네트워크 경합만 늘림.
                        for (var i = 0; i < _importFiles.length; i++) {
                            var file = _importFiles[i];
                            if (_importNotice) {
                                _importNotice.textContent =
                                    "업로드 중 (" + (i + 1) + "/" + _importFiles.length + ") · " +
                                    file.name;
                            }
                            try {
                                var headers = {
                                    "Content-Type": "application/octet-stream",
                                    "X-Filename": encodeURIComponent(file.name),
                                };
                                if (_zoomFolders.has(file)) {
                                    headers["X-Zoom-Recording-Folder"] = encodeURIComponent(_zoomFolders.get(file));
                                }
                                var resp = await fetch("/api/uploads", { method: "POST", headers: headers, body: file });
                                if (!resp.ok) {
                                    var errText = "";
                                    try {
                                        var errJson = await resp.json();
                                        errText = errJson && errJson.detail ? errJson.detail : "";
                                    } catch (_e) {
                                        errText = String(resp.status);
                                    }
                                    failed.push({ file: file, name: file.name, reason: errText });
                                } else {
                                    succeeded++;
                                }
                            } catch (e) {
                                failed.push({ file: file, name: file.name, reason: e.message || String(e) });
                            }
                        }

                        _importStartBtn.disabled = false;
                        _importStartBtn.textContent = originalLabel;

                        if (failed.length === 0) {
                            _importFiles = [];
                            _renderImportQueue();
                            if (_importNotice) {
                                _importNotice.hidden = false;
                                _importNotice.textContent =
                                    succeeded + "건을 저장했습니다. 파일을 확인한 뒤 회의 목록에 표시합니다.";
                            }
                            // 업로드 직후 사이드바 + 대시보드를 즉시 한 번 갱신.
                            if (window.ListPanel && ListPanel.loadMeetings) {
                                try { ListPanel.loadMeetings(); } catch (_) {}
                            }
                            document.dispatchEvent(new CustomEvent("recap:dashboard-refresh"));
                            // 사용자가 결과를 인지할 수 있게 짧게 노출 후 닫기.
                            setTimeout(_closeImportModal, 800);
                        } else {
                            _importFiles = failed.map(function (f) { return f.file; });
                            _renderImportQueue();
                            if (_importNotice) {
                                _importNotice.hidden = false;
                                var lines = failed
                                    .slice(0, 5)
                                    .map(function (f) { return "• " + f.name + ": " + (f.reason || "오류"); })
                                    .join("\n");
                                _importNotice.textContent =
                                    succeeded + "건 성공, " + failed.length +
                                    "건 실패. 실패한 파일만 큐에 남겼습니다.\n" + lines;
                            }
                        }
                    });
                }
                // importModal 배경 클릭으로 닫기 + ESC 로 닫기 (infoModal 과 동일 패턴)
                if (_importModalEl) {
                    _importModalEl.addEventListener("click", function (e) {
                        if (e.target === _importModalEl) _closeImportModal();
                    });
                    document.addEventListener("keydown", function (e) {
                        if (e.key === "Escape" && !_importModalEl.classList.contains("hidden")) {
                            _closeImportModal();
                        }
                    });
                }

                // 다중 선택 키보드 핸들러 (bulk-actions §A.9)
                //  - Esc: 사이드바 또는 액션 바 포커스 시 전체 해제
                //  - Cmd/Ctrl+A: 사이드바 컨테이너에 포커스가 있을 때만 가로채기
                //                (회의 0 건이면 no-op — B10 정책)
                document.addEventListener("keydown", function (e) {
                    // Esc — selection 활성 시 전체 해제
                    if (e.key === "Escape") {
                        if (_selectedIds.size > 0) {
                            // 사이드바·액션바·문서 어느 곳에 포커스가 있어도 동작
                            clearSelection();
                        }
                        return;
                    }
                    // Cmd+A / Ctrl+A — 사이드바 한정 전체 선택
                    var isMeta = e.metaKey || e.ctrlKey;
                    if (!isMeta || (e.key !== "a" && e.key !== "A")) return;
                    if (!_listEl) return;
                    var active = document.activeElement;
                    var inSidebar =
                        active === _listEl ||
                        (active && _listEl.contains(active));
                    if (!inSidebar) return;
                    var items = _listEl.querySelectorAll(".meeting-item");
                    if (items.length === 0) {
                        // B10 — 빈 사이드바면 no-op (브라우저 기본도 차단해 텍스트 전체선택 방지)
                        e.preventDefault();
                        return;
                    }
                    e.preventDefault();
                    items.forEach(function (it) {
                        var id = it.getAttribute("data-meeting-id");
                        if (id) _selectedIds.add(id);
                    });
                    _emitSelectionChanged();
                });

                // 초기 데이터 로드
                loadMeetings();
                fetchStatus();

                // 새로고침/재방문 시 진행 중인 녹음 상태 복원
                // (백엔드는 녹음을 계속하지만 ws:recording_started 이벤트는 다시 안 오므로
                //  프론트 플로팅 바가 사라지는 UX 결함을 방지)
                _refreshRecordingStatus();
                _recordingStatusTimer = setInterval(_refreshRecordingStatus, STATUS_POLL_INTERVAL);

                // 주기적 폴링 (WebSocket 폴백)
                _statusTimer = setInterval(fetchStatus, STATUS_POLL_INTERVAL);
                _meetingsTimer = setInterval(function () {
                    loadMeetings({ preserveLoaded: true });
                }, MEETINGS_POLL_INTERVAL);
            }

            /**
             * 시스템 상태를 폴링한다.
             */
            async function fetchStatus() {
                try {
                    var data = await App.apiRequest("/status");
                    _statusDot.className = "status-dot connected";
                    var activeCount = data.active_jobs || 0;
                    if (activeCount > 0) {
                        App.safeText(_statusText, "처리 중 " + activeCount + "건");
                    } else {
                        App.safeText(_statusText, "대기 중");
                    }
                } catch (e) {
                    _statusDot.className = "status-dot error";
                    App.safeText(_statusText, "서버 미연결");
                }
            }

            /**
             * 회의 목록을 API에서 가져와 렌더링한다.
             *
             * 초기 로딩 (목록이 비어있을 때) 만 스켈레톤 카드 4 개를 표시한다.
             * 폴링 (이미 데이터가 렌더링된 상태) 에서는 깜빡임 방지를 위해
             * 스켈레톤을 표시하지 않는다. mockup §3.3 표 (회의 목록 = 카드형 × 4).
             * render() 진입 시 _listEl.innerHTML="" 으로 자동 cleanup.
             */
            function _meetingsEndpoint(offset, limit) {
                return "/meetings?offset=" + encodeURIComponent(offset) +
                    "&limit=" + encodeURIComponent(limit) + (_pageOrder === "oldest" ? "&order=oldest" : "");
            }

            function _meetingKey(meeting) {
                if (!meeting) return "";
                return meeting.meeting_id || String(meeting.id || "");
            }

            function _mergeMeetingPages(primary, secondary) {
                var seen = {};
                var merged = [];

                function pushUnique(meeting) {
                    var key = _meetingKey(meeting);
                    if (!key || seen[key]) return;
                    seen[key] = true;
                    merged.push(meeting);
                }

                (primary || []).forEach(pushUnique);
                (secondary || []).forEach(pushUnique);
                return merged;
            }

            function _normaliseTotal(data, fallbackCount) {
                if (data && typeof data.total === "number") {
                    return data.total;
                }
                return Math.max(fallbackCount || 0, _meetings.length);
            }

            function _updatePaginationState(total) {
                _meetingsTotal = Math.max(total || 0, _meetings.length);
                _meetingsHasMore = _meetings.length < _meetingsTotal;
            }

            async function _fetchMeetingsPage(offset) {
                return App.apiRequest(_meetingsEndpoint(offset, MEETINGS_PAGE_SIZE));
            }

            function _handleListScroll() {
                if (!_listEl || !_meetingsHasMore || _meetingsLoadingMore || _meetingsLoading) {
                    return;
                }
                var remaining = _listEl.scrollHeight - _listEl.scrollTop - _listEl.clientHeight;
                if (remaining <= MEETINGS_SCROLL_THRESHOLD) {
                    loadMeetings({ append: true });
                }
            }

            async function loadMeetings(options) {
                options = options || {};
                var append = options.append === true;
                var preserveLoaded = options.preserveLoaded === true;
                var generation = _pageGeneration;

                if (append) {
                    if (_meetingsLoadingMore || _meetingsLoading || !_meetingsHasMore || _loadedOrder !== _pageOrder) {
                        return;
                    }
                    _meetingsLoadingMore = true;
                    _applyFilterAndSort();
                    try {
                        var pageData = await _fetchMeetingsPage(_meetings.length);
                        if (generation !== _pageGeneration) return;
                        var pageMeetings = pageData.meetings || [];
                        _meetings = _mergeMeetingPages(_meetings, pageMeetings);
                        _updatePaginationState(_normaliseTotal(pageData, _meetings.length));
                        _applyFilterAndSort();
                    } catch (e) {
                        // 추가 페이지 로드 실패는 현재 목록을 유지한다.
                    } finally {
                        if (generation === _pageGeneration) {
                            _meetingsLoadingMore = false;
                            _applyFilterAndSort();
                        }
                    }
                    return;
                }

                if (_meetingsLoading) {
                    return;
                }
                _meetingsLoading = true;
                // 최초 로딩 시점 (목록 비어있고 _meetings 도 비어있음) 에만 스켈레톤 노출
                if (_listEl && _meetings.length === 0 && _listEl.children.length === 0) {
                    _listEl.appendChild(App.createSkeletonCards(4));
                }
                try {
                    var data = await _fetchMeetingsPage(0);
                    if (generation !== _pageGeneration) return;
                    var firstPage = data.meetings || [];
                    var nextTotal = _normaliseTotal(data, firstPage.length);
                    if (preserveLoaded && _loadedOrder === _pageOrder && nextTotal >= _meetingsTotal) {
                        _meetings = _mergeMeetingPages(firstPage, _meetings);
                    } else {
                        _meetings = firstPage;
                    }
                    _loadedOrder = _pageOrder;
                    _updatePaginationState(nextTotal);
                    _applyFilterAndSort();
                } catch (e) {
                    // 조용히 처리 (리스트 로드 실패는 치명적이지 않음)
                    // 실패 시 스켈레톤이 남아있을 수 있으므로 정리
                    if (generation === _pageGeneration && _listEl) {
                        var skeletons = _listEl.querySelectorAll(".skeleton-card");
                        if (skeletons.length > 0) {
                            _listEl.innerHTML = "";
                        }
                    }
                } finally {
                    if (generation === _pageGeneration) _meetingsLoading = false;
                }
            }

            /**
             * 현재 검색어와 정렬 기준으로 필터링 및 정렬 후 렌더링한다.
             */
            function _applyFilterAndSort() {
                var query = _searchEl ? _searchEl.value.trim() : "";
                var filtered = _meetings;

                // 검색 필터 — meeting_id 의 날짜를 YYYY-MM-DD 형식으로 정규화한 idNorm
                // 도 함께 매칭해 사용자가 "2026-04-30" 같은 하이픈 포함 날짜를 입력해도
                // meeting_20260430_xxx 같은 raw ID 와 일치하도록 한다. title 필드도 누락
                // 되어 있어 추가 (사용자가 회의 제목으로도 검색 가능하게).
                if (query) {
                    var lower = query.toLowerCase();
                    filtered = _meetings.filter(function (m) {
                        var rawId = (m.meeting_id || "").toLowerCase();
                        var idMatch = rawId.indexOf(lower) >= 0;
                        var idNorm = rawId.replace(
                            /^meeting_(\d{4})(\d{2})(\d{2})_.*$/,
                            "$1-$2-$3"
                        );
                        var idNormMatch = idNorm.indexOf(lower) >= 0;
                        var titleMatch = (m.title || "").toLowerCase().indexOf(lower) >= 0;
                        var summaryMatch = (m.summary_preview || "").toLowerCase().indexOf(lower) >= 0;
                        return idMatch || idNormMatch || titleMatch || summaryMatch;
                    });
                }

                // 정렬
                var sortBy = _sortEl ? _sortEl.value : "newest";
                filtered = _sortMeetings(filtered, sortBy);

                // 카운트 업데이트
                if (_countEl) {
                    var totalForLabel = _meetingsTotal || _meetings.length;
                    var countText = query
                        ? filtered.length + "/" + _meetings.length
                        : _meetings.length + "/" + totalForLabel;
                    App.safeText(_countEl, countText);
                }

                // Progressive Disclosure: 회의가 하나도 없을 때 검색/정렬/카운트 UI 숨김
                // (§5.3 Progressive Onboarding — 빈 상태에서 사용자를 압도하지 않음)
                var listPanelEl = document.getElementById("list-panel");
                if (listPanelEl) {
                    listPanelEl.classList.toggle("list-panel-empty", _meetings.length === 0);
                }

                render(filtered);
            }

            /**
             * 회의 목록을 정렬한다.
             * @param {Array} meetings - 회의 목록
             * @param {string} sortBy - 정렬 기준
             * @returns {Array} 정렬된 배열
             */
            function _sortMeetings(meetings, sortBy) {
                var sorted = meetings.slice();

                if (sortBy === "newest" || sortBy === "oldest") {
                    sorted.sort(function (a, b) {
                        return App.compareMeetingTimes(a, b, sortBy === "oldest");
                    });
                } else if (sortBy === "status") {
                    sorted.sort(function (a, b) {
                        var oa = STATUS_SORT_ORDER[a.status] != null ? STATUS_SORT_ORDER[a.status] : 99;
                        var ob = STATUS_SORT_ORDER[b.status] != null ? STATUS_SORT_ORDER[b.status] : 99;
                        if (oa !== ob) return oa - ob;
                        return App.compareMeetingTimes(a, b);
                    });
                }

                return sorted;
            }

            /**
             * 회의 목록을 렌더링한다.
             * @param {Array} meetings - 회의 목록
             */
            function render(meetings) {
                _listEl.innerHTML = "";

                if (meetings.length === 0 && _meetings.length && _searchEl && _searchEl.value.trim()) {
                    var noResults = document.createElement("div");
                    noResults.className = "empty-state";
                    noResults.setAttribute("role", "status");
                    noResults.innerHTML = '<h2 class="empty-state-title">검색 결과가 없습니다</h2>' +
                        '<p class="empty-state-description"></p>' +
                        '<button class="empty-state-cta secondary" type="button">검색어 지우기</button>';
                    noResults.querySelector("p").textContent = _meetingsHasMore
                        ? "불러온 회의에서 찾지 못했습니다. 더 보기를 눌러 이전 회의도 확인하세요."
                        : "다른 제목이나 날짜로 찾아보세요. 발언을 찾으려면 회의 내용 검색을 이용하세요.";
                    noResults.querySelector("button").addEventListener("click", function () {
                        _searchEl.value = "";
                        _applyFilterAndSort();
                        _searchEl.focus();
                    });
                    _listEl.appendChild(noResults);
                } else if (meetings.length === 0) {
                    // 빈 상태 (mockup §5.1) — fixture 의 마크업 인터페이스와 일치
                    var empty = document.createElement("div");
                    empty.className = "empty-state-container";
                    empty.setAttribute("data-empty", "meeting-list");
                    empty.innerHTML =
                        '<div class="empty-state" role="status" aria-live="polite">' +
                        '  <svg class="empty-state-icon" width="48" height="48" viewBox="0 0 48 48" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
                        '    <circle cx="24" cy="24" r="20"/>' +
                        '    <line x1="14" y1="20" x2="14" y2="28"/>' +
                        '    <line x1="19" y1="16" x2="19" y2="32"/>' +
                        '    <line x1="24" y1="14" x2="24" y2="34"/>' +
                        '    <line x1="29" y1="16" x2="29" y2="32"/>' +
                        '    <line x1="34" y1="20" x2="34" y2="28"/>' +
                        '  </svg>' +
                        '  <h2 class="empty-state-title">아직 회의가 없어요</h2>' +
                        '  <p class="empty-state-description">첫 회의를 녹음하면 자동으로 전사·요약돼요.</p>' +
                        '  <div class="empty-state-actions">' +
                        '    <button class="empty-state-cta" type="button" data-action="start-recording">녹음 시작</button>' +
                        '    <button class="empty-state-cta secondary" type="button" data-action="import-audio">오디오 가져오기</button>' +
                        '  </div>' +
                        '</div>';
                    _listEl.appendChild(empty);
                    // CTA → /api/recording/start 호출 (메뉴바 _on_start_recording 과 동일 엔드포인트)
                    var cta = empty.querySelector('[data-action="start-recording"]');
                    if (cta) {
                        cta.addEventListener("click", function () {
                            cta.disabled = true;
                            App.startRecording().catch(function (err) {
                                errorBanner.show("녹음 시작 실패: " + (err.message || "오디오 입력 상태를 확인해 주세요."));
                            }).finally(function () {
                                cta.disabled = false;
                            });
                        });
                    }
                    var importCta = empty.querySelector('[data-action="import-audio"]');
                    if (importCta) {
                        importCta.addEventListener("click", _openImportModal);
                    }
                    return;
                }

                meetings.forEach(function (meeting) {
                    var item = document.createElement("div");
                    item.className = "meeting-item";
                    item.setAttribute("data-meeting-id", meeting.meeting_id);
                    item.setAttribute("role", "option");
                    item.setAttribute("tabindex", "0");
                    item.setAttribute("aria-label",
                        App.meetingDateLabel(meeting) + " · " + App.extractMeetingTitle(meeting) +
                        " — " + App.getStatusLabel(meeting));
                    // 다중 선택 상태 (bulk-actions §A) — multi-select listbox 표준
                    // aria-checked: 'true' | 'false' (체크박스 의미) — SR 단일 진실
                    var isSelectedInit = _selectedIds.has(meeting.meeting_id);
                    item.setAttribute("aria-checked", isSelectedInit ? "true" : "false");
                    if (isSelectedInit) {
                        item.classList.add("selected");
                    }
                    if (meeting.meeting_id === _activeId) {
                        item.classList.add("active");
                    }

                    // 처리 중인 항목: pulse 애니메이션
                    var isProcessing = (
                        meeting.status !== "completed" &&
                        meeting.status !== "failed" &&
                        meeting.status !== "recorded" &&
                        meeting.status !== "queued"
                    );
                    if (isProcessing) {
                        item.classList.add("processing");
                    }

                    // 다중 선택 시각 체크박스 (옵션 B — span + aria-hidden)
                    // SR 단일 진실은 부모 .meeting-item 의 aria-checked.
                    // hover 또는 selection-mode-active 시 opacity 1 (CSS 처리).
                    var checkboxEl = document.createElement("span");
                    checkboxEl.className = "meeting-item-checkbox";
                    checkboxEl.setAttribute("aria-hidden", "true");
                    checkboxEl.setAttribute("data-checkbox", "true");

                    // 상태 도트
                    var statusDot = document.createElement("span");
                    statusDot.className = "meeting-item-dot";
                    if (meeting.status === "completed") {
                        statusDot.classList.add("completed");
                    } else if (meeting.status === "failed") {
                        statusDot.classList.add("failed");
                    } else if (isProcessing) {
                        statusDot.classList.add("processing");
                    } else if (meeting.status === "recorded") {
                        statusDot.classList.add("recorded");
                    } else {
                        statusDot.classList.add("queued");
                    }

                    // 텍스트 컨테이너
                    var textContainer = document.createElement("div");
                    textContainer.className = "meeting-item-text";

                    var titleEl = document.createElement("div");
                    titleEl.className = "meeting-item-title";
                    App.renderMeetingHeading(titleEl, meeting);

                    // 요약 프리뷰 1줄 — summary 가 있으면 우선, 없으면 상태 라벨
                    // 전체 요약을 native tooltip 으로 노출해 한 줄 잘림 보완.
                    var previewEl = document.createElement("div");
                    previewEl.className = "meeting-item-preview";
                    if (meeting.summary_preview && meeting.status !== "failed") {
                        previewEl.textContent = meeting.summary_preview;
                        item.setAttribute("title", meeting.summary_preview);
                    } else {
                        previewEl.textContent = App.getStatusLabel(meeting);
                    }

                    textContainer.appendChild(titleEl);
                    textContainer.appendChild(previewEl);

                    // DOM 순서: 체크박스 → 상태 도트 → 텍스트 (좌측 정렬)
                    item.appendChild(checkboxEl);
                    item.appendChild(statusDot);
                    item.appendChild(textContainer);

                    // 클릭 분기 (bulk-actions §A.3):
                    //  - 체크박스 영역(closest [data-checkbox]) → 토글 + stopPropagation
                    //  - Cmd/Ctrl+클릭 (본문) → 토글 (뷰어 이동 X)
                    //  - Shift+클릭 (본문) → 마지막 앵커 ↔ 현재 항목 사이 범위 토글
                    //  - 단일 클릭 (modifier 없음, 본문) → 기존 라우팅
                    item.addEventListener("click", function (e) {
                        var meetingId = meeting.meeting_id;
                        var cbHit = e.target && e.target.closest
                            ? e.target.closest("[data-checkbox]")
                            : null;
                        if (cbHit && item.contains(cbHit)) {
                            e.stopPropagation();
                            e.preventDefault();
                            _toggleSelection(meetingId);
                            return;
                        }
                        if (e.metaKey || e.ctrlKey) {
                            e.preventDefault();
                            _toggleSelection(meetingId);
                            return;
                        }
                        if (e.shiftKey) {
                            e.preventDefault();
                            if (_lastClickedId) {
                                _selectRange(_lastClickedId, meetingId);
                            } else {
                                _toggleSelection(meetingId);
                            }
                            return;
                        }
                        // 일반 클릭 — 기존대로 라우팅 (선택 상태는 변경하지 않음)
                        Router.navigate(
                            "/app/viewer/" + encodeURIComponent(meetingId)
                        );
                    });

                    // 키보드 접근성:
                    //  - Enter → 라우팅 (뷰어 열기)
                    //  - Space → 토글 (선택)
                    item.addEventListener("keydown", function (e) {
                        if (e.key === "Enter") {
                            e.preventDefault();
                            Router.navigate(
                                "/app/viewer/" + encodeURIComponent(meeting.meeting_id)
                            );
                        } else if (e.key === " ") {
                            e.preventDefault();
                            _toggleSelection(meeting.meeting_id);
                        }
                    });

                    _listEl.appendChild(item);
                });

                if (_meetingsHasMore || _meetingsLoadingMore) {
                    var footer = document.createElement("div");
                    footer.className = "meeting-list-footer";
                    if (_meetingsLoadingMore) {
                        footer.setAttribute("role", "status");
                        footer.setAttribute("aria-live", "polite");
                        footer.textContent = "불러오는 중...";
                    } else {
                        var moreBtn = document.createElement("button");
                        moreBtn.type = "button";
                        moreBtn.className = "meeting-list-load-more";
                        moreBtn.textContent = "더 보기";
                        moreBtn.addEventListener("click", function () {
                            loadMeetings({ append: true });
                        });
                        footer.appendChild(moreBtn);
                    }
                    _listEl.appendChild(footer);
                }

                // render() 재호출 후에도 selection 보존 — DOM 이 새로 만들어졌으므로
                // _selectedIds 상태를 시각/ARIA 에 다시 반영 (B12 정책).
                _syncSelectionUI();
            }

            function _acknowledgeMicWarning(id, stamp) {
                _pendingMicWarnings.delete(id);
                _seenMicWarnings.set(id, stamp);
                try { sessionStorage.setItem("recap.micWarning." + id, stamp); } catch (_) {}
            }

            function _renderPendingMicWarning() {
                var warning = document.getElementById("micGlobalWarning");
                if (!warning) return;
                var entry = _pendingMicWarnings.entries().next();
                if (!/^\/app\/?$/.test(window.location.pathname) || entry.done) {
                    warning.hidden = true;
                    return;
                }
                var id = entry.value[0];
                var issue = entry.value[1];
                if (!warning.hidden && warning.dataset.meetingId === id && warning.dataset.stamp === issue.stamp) return;
                var meeting = _meetings.find(function (item) { return item.meeting_id === id; });
                warning.dataset.meetingId = id;
                warning.dataset.stamp = issue.stamp;
                App.safeText(warning.querySelector("strong"), (meeting && meeting.title || id) + " · 마이크 전사 확인");
                App.safeText(document.getElementById("micGlobalWarningMessage"), issue.message ||
                    "마이크 음성을 전사하지 못했습니다. 해당 회의에서 처리 상태를 확인해 주세요.");
                warning.hidden = false;
            }

            /**
             * 활성 항목을 설정한다 (하이라이트).
             * @param {string} meetingId - 활성화할 회의 ID (null이면 해제)
             */
            function setActive(meetingId) {
                _activeId = meetingId;
                var issue = _pendingMicWarnings.get(meetingId);
                if (issue) _acknowledgeMicWarning(meetingId, issue.stamp);
                _renderPendingMicWarning();
                // 라우팅 active 표시. 다중 선택의 aria-checked 와는 별도 차원.
                var items = _listEl.querySelectorAll(".meeting-item");
                items.forEach(function (item) {
                    var itemId = item.getAttribute("data-meeting-id");
                    if (itemId === meetingId) {
                        item.classList.add("active");
                    } else {
                        item.classList.remove("active");
                    }
                });
            }

            /**
             * URL 경로에서 활성 회의를 추출하여 설정한다.
             * @param {string} path - URL 경로
             */
            function setActiveFromPath(path) {
                var match = path.match(/^\/app\/viewer\/(.+)$/);
                if (match) {
                    setActive(decodeURIComponent(match[1]));
                } else {
                    setActive(null);
                }
            }

            /**
             * 현재 회의 목록 데이터를 반환한다.
             * @returns {Array}
             */
            function getMeetings() {
                return _meetings;
            }

            /**
             * 리스트 패널 타이머를 정리한다.
             */
            function destroy() {
                if (_recordingStatusTimer) clearInterval(_recordingStatusTimer);
                if (_statusTimer) { clearInterval(_statusTimer); _statusTimer = null; }
                if (_meetingsTimer) { clearInterval(_meetingsTimer); _meetingsTimer = null; }
                if (_searchTimeout) { clearTimeout(_searchTimeout); _searchTimeout = null; }
                if (_listEl) { _listEl.removeEventListener("scroll", _handleListScroll); }
            }

            return {
                init: init,
                loadMeetings: loadMeetings,
                setActive: setActive,
                setActiveFromPath: setActiveFromPath,
                getMeetings: getMeetings,
                destroy: destroy,
                // 다중 선택 API — BulkActionBar 가 사용
                clearSelection: clearSelection,
                clearSelectedIds: clearSelectedIds,
                getSelectedIds: getSelectedIds,
            };
        })();

        return ListPanel;
    }

    window.MeetingListPanel = {
        create: create,
    };
})();
