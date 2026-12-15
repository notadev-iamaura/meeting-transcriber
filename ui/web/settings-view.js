/* =================================================================
 * Recap SettingsView boundary
 *
 * 목적: 설정 셸과 설정 패널들을 SPA 라우터 본문에서 분리한다.
 * 공개 API: window.MeetingSettingsView
 * ================================================================= */
(function () {
    "use strict";

    function create(deps) {
        deps = deps || {};
        var App = deps.App || window.MeetingApp;
        var Router = deps.Router || (window.SPA && window.SPA.Router);
        var errorBanner = deps.errorBanner || { show: function () {} };

        if (!App || !Router) {
            throw new Error("MeetingSettingsView requires App and Router");
        }

        // =================================================================
        // === SettingsView — 설정 셸 + 3개 탭 (일반 / 프롬프트 / 용어집) ===
        // =================================================================
        //
        // 구조:
        //   SettingsView (셸)
        //     ├─ 헤더 + segmented control (탭)
        //     └─ 활성 패널 렌더링 영역
        //          ├─ GeneralPanel      (기존 config.yaml 조회/수정)
        //          ├─ PromptsPanel      (/api/prompts)
        //          └─ VocabularyPanel   (/api/vocabulary)
        //
        // 각 패널은 독립된 생명주기: _render / _bind / isDirty / destroy.
        // 탭 전환 시 현재 패널이 dirty 이면 confirm 으로 이탈 확인.
        // 페이지 레벨 이탈은 Router.navigate의 canLeave 훅에서 처리.
        // =================================================================

        /**
         * 설정 셸 뷰. 탭으로 하위 패널을 스위칭한다.
         * @param {{initialTab: string}} opts
         * @constructor
         */
        function SettingsView(opts) {
            var self = this;
            self._opts = opts || { initialTab: "general" };
            self._currentPanel = null;
            self._currentTab = null;
            self._render();
            self._showTab(self._opts.initialTab || "general");
            document.title = "설정 · Recap";

            // 브라우저 탭 닫기/새로고침 가드: 편집 중이면 네이티브 경고 표시
            self._beforeUnloadHandler = function (e) {
                if (
                    self._currentPanel &&
                    typeof self._currentPanel.isDirty === "function" &&
                    self._currentPanel.isDirty()
                ) {
                    e.preventDefault();
                    // 최신 브라우저는 커스텀 메시지 무시하고 기본 경고만 표시
                    e.returnValue = "";
                    return "";
                }
            };
            window.addEventListener("beforeunload", self._beforeUnloadHandler);
        }

        SettingsView.prototype._render = function () {
            var contentEl = Router.getContentEl();
            contentEl.innerHTML = [
                '<div class="settings-view">',
                '  <div class="settings-header">',
                '    <h2 class="settings-title">설정</h2>',
                '  </div>',
                '  <div class="settings-tabs" role="tablist" aria-label="설정 카테고리">',
                '    <button type="button" class="settings-tab" data-tab="general" role="tab">일반</button>',
                '    <button type="button" class="settings-tab" data-tab="prompts" role="tab">프롬프트</button>',
                '    <button type="button" class="settings-tab" data-tab="vocabulary" role="tab">용어집</button>',
                '    <button type="button" class="settings-tab" data-tab="reindex" role="tab">검색 인덱스</button>',
                '    <button type="button" class="settings-tab" data-tab="wiki-backfill" role="tab">Decision Wiki</button>',
                '  </div>',
                '  <div class="settings-panel-host" id="settingsPanelHost" role="tabpanel"></div>',
                '</div>',
            ].join("\n");

            var self = this;
            var tabs = contentEl.querySelectorAll(".settings-tab");
            Array.prototype.forEach.call(tabs, function (btn) {
                btn.addEventListener("click", function () {
                    self._showTab(btn.getAttribute("data-tab"));
                });
            });
        };

        SettingsView.prototype._showTab = function (name) {
            if (this._currentTab === name) return;

            // 현재 패널이 dirty이면 이탈 확인
            if (
                this._currentPanel &&
                typeof this._currentPanel.isDirty === "function" &&
                this._currentPanel.isDirty()
            ) {
                var ok = window.confirm(
                    "저장하지 않은 변경사항이 있어요. 이동하시겠어요?"
                );
                if (!ok) return;
            }

            // 기존 패널 정리
            if (this._currentPanel && typeof this._currentPanel.destroy === "function") {
                this._currentPanel.destroy();
            }
            this._currentPanel = null;

            // 탭 버튼 활성 상태
            var tabs = document.querySelectorAll(".settings-tab");
            Array.prototype.forEach.call(tabs, function (btn) {
                var isActive = btn.getAttribute("data-tab") === name;
                btn.classList.toggle("active", isActive);
                btn.setAttribute("aria-selected", isActive ? "true" : "false");
            });

            // URL 동기화 (general 은 기본 경로)
            var targetPath = name === "general" ? "/app/settings" : "/app/settings/" + name;
            if (window.location.pathname !== targetPath) {
                history.replaceState(null, "", targetPath);
            }

            var host = document.getElementById("settingsPanelHost");
            host.innerHTML = "";

            // 패널 생성
            if (name === "general") {
                this._currentPanel = new GeneralSettingsPanel(host);
            } else if (name === "prompts") {
                this._currentPanel = new PromptsSettingsPanel(host);
            } else if (name === "vocabulary") {
                this._currentPanel = new VocabularySettingsPanel(host);
            } else if (name === "reindex") {
                this._currentPanel = new ReindexSettingsPanel(host);
            } else if (name === "wiki-backfill") {
                this._currentPanel = new WikiBackfillSettingsPanel(host);
            } else {
                this._currentPanel = new GeneralSettingsPanel(host);
                name = "general";
            }
            this._currentTab = name;
        };

        SettingsView.prototype.canLeave = function () {
            if (
                this._currentPanel &&
                typeof this._currentPanel.isDirty === "function" &&
                this._currentPanel.isDirty()
            ) {
                return window.confirm(
                    "저장하지 않은 변경사항이 있어요. 떠나시겠어요?"
                );
            }
            return true;
        };

        SettingsView.prototype.destroy = function () {
            if (this._currentPanel && typeof this._currentPanel.destroy === "function") {
                this._currentPanel.destroy();
            }
            this._currentPanel = null;
            if (this._beforeUnloadHandler) {
                window.removeEventListener("beforeunload", this._beforeUnloadHandler);
                this._beforeUnloadHandler = null;
            }
            var listPanel = document.getElementById("list-panel");
            if (listPanel) listPanel.classList.remove("chat-mode");
            document.title = "회의록 · Recap";
        };


        // =====================================================================
        // ReindexSettingsPanel — RAG 검색 인덱스 백필 패널
        // =====================================================================
        //
        // 기존 회의가 ChromaDB / FTS5 인덱스 없이 completed 처리된 경우를
        // 사용자가 직접 백필할 수 있는 진입점.
        //
        // 카드 1: 현황 요약 (전체 N / 인덱싱됨 M / 누락 K)
        // 카드 2: 일괄 백필 트리거 + WebSocket 진행 상황 progress bar
        // 카드 3: 누락 회의 목록 + 개별 재색인 버튼
        function ReindexSettingsPanel(host) {
            var self = this;
            self._host = host;
            self._status = null;        // 마지막 GET /api/reindex/status 응답
            self._isRunning = false;    // 일괄 백필 진행 중 여부
            self._progress = { processed: 0, total: 0, failed: [] };
            self._currentMeetingId = null;
            self._wsHandler = null;
            self._render();
            self._loadStatus();
            self._bindWebSocket();
        }

        ReindexSettingsPanel.prototype._render = function () {
            this._host.innerHTML = [
                '<div class="reindex-panel">',
                '  <section class="settings-section">',
                '    <h3 class="settings-section-title">인덱싱 현황</h3>',
                '    <p class="settings-section-desc">',
                '      RAG 검색 (벡터 + 키워드) 인덱스에 등록된 회의 수를 표시합니다.',
                '      누락된 회의는 채팅 검색에서 응답 컨텍스트로 사용되지 않습니다.',
                '    </p>',
                '    <div class="reindex-summary" id="reindexSummary" aria-live="polite">',
                '      <div class="reindex-summary-loading">불러오는 중…</div>',
                '    </div>',
                '  </section>',
                '  <section class="settings-section">',
                '    <h3 class="settings-section-title">일괄 백필</h3>',
                '    <p class="settings-section-desc">',
                '      청크가 누락된 모든 회의를 자동으로 재색인합니다. 백그라운드에서',
                '      순차적으로 진행되며 (메모리 보호), 회의록이나 전사문은 변경되지',
                '      않습니다. 창을 닫아도 계속 실행됩니다.',
                '    </p>',
                '    <div class="reindex-batch-controls">',
                '      <button type="button" class="btn btn-primary" id="reindexAllBtn" disabled>',
                '        전체 누락분 백필 시작',
                '      </button>',
                '    </div>',
                '    <div class="reindex-progress" id="reindexProgress" hidden aria-live="polite">',
                '      <div class="reindex-progress-text" id="reindexProgressText"></div>',
                '      <div class="reindex-progress-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100">',
                '        <div class="reindex-progress-bar-fill" id="reindexProgressFill"></div>',
                '      </div>',
                '    </div>',
                '  </section>',
                '  <section class="settings-section">',
                '    <h3 class="settings-section-title">누락 회의 목록</h3>',
                '    <p class="settings-section-desc">',
                '      개별 회의만 즉시 재색인하려면 옆의 "재색인" 버튼을 누르세요.',
                '    </p>',
                '    <div class="reindex-missing-list" id="reindexMissingList" aria-live="polite">',
                '      <div class="reindex-missing-empty">불러오는 중…</div>',
                '    </div>',
                '  </section>',
                '</div>',
            ].join("\n");

            var self = this;
            var btn = document.getElementById("reindexAllBtn");
            if (btn) {
                btn.addEventListener("click", function () {
                    self._startReindexAll();
                });
            }
        };

        ReindexSettingsPanel.prototype._loadStatus = async function () {
            var self = this;
            try {
                var data = await App.apiRequest("/reindex/status");
                self._status = data;
                self._renderSummary(data);
                self._renderMissingList(data.missing_meeting_ids || [], data.details || {});
                var btn = document.getElementById("reindexAllBtn");
                if (btn) {
                    btn.disabled = self._isRunning || data.missing === 0;
                }
            } catch (e) {
                var summary = document.getElementById("reindexSummary");
                if (summary) {
                    summary.innerHTML = '<div class="reindex-summary-error">현황 조회 실패: ' + App.escapeHtml(e.message) + '</div>';
                }
            }
        };

        ReindexSettingsPanel.prototype._renderSummary = function (data) {
            var summary = document.getElementById("reindexSummary");
            if (!summary) return;
            var missingClass = data.missing > 0 ? " reindex-stat-warning" : "";
            summary.innerHTML = [
                '<div class="reindex-stats">',
                '  <div class="reindex-stat">',
                '    <div class="reindex-stat-label">전체 회의</div>',
                '    <div class="reindex-stat-value">' + data.total + '</div>',
                '  </div>',
                '  <div class="reindex-stat">',
                '    <div class="reindex-stat-label">인덱싱됨</div>',
                '    <div class="reindex-stat-value">' + data.indexed + '</div>',
                '  </div>',
                '  <div class="reindex-stat' + missingClass + '">',
                '    <div class="reindex-stat-label">복구 필요</div>',
                '    <div class="reindex-stat-value">' + data.missing + '</div>',
                '  </div>',
                '</div>',
            ].join("\n");
        };

        ReindexSettingsPanel.prototype._renderMissingList = function (ids, details) {
            var list = document.getElementById("reindexMissingList");
            if (!list) return;
            if (!ids || ids.length === 0) {
                list.innerHTML = '<div class="reindex-missing-empty">누락된 회의가 없습니다 — 모든 회의가 인덱싱되어 있어요.</div>';
                return;
            }
            var self = this;
            var labels = { pending: "수정본 반영 대기", running: "수정본 반영 작업 중", failed: "반영 실패", incomplete: "일부 인덱스 누락", missing: "인덱스 없음", unverified: "검증 정보 없음", unavailable: "상태 확인 필요" };
            var rows = ids.map(function (mid) {
                return [
                    '<div class="reindex-missing-row" data-meeting-id="' + App.escapeHtml(mid) + '">',
                    '  <div class="reindex-missing-id">' + App.escapeHtml(mid) + ' · ' + App.escapeHtml(labels[(details || {})[mid]] || "복구 필요") + '</div>',
                    '  <button type="button" class="btn btn-secondary reindex-single-btn" data-meeting-id="' + App.escapeHtml(mid) + '">재색인</button>',
                    '</div>',
                ].join("\n");
            }).join("\n");
            list.innerHTML = rows;

            var btns = list.querySelectorAll(".reindex-single-btn");
            Array.prototype.forEach.call(btns, function (btn) {
                btn.addEventListener("click", function () {
                    var mid = btn.getAttribute("data-meeting-id");
                    self._reindexSingle(mid, btn);
                });
            });
        };

        ReindexSettingsPanel.prototype._reindexSingle = async function (meetingId, btn) {
            if (!meetingId) return;
            if (btn) {
                btn.disabled = true;
                btn.textContent = "처리 중…";
            }
            try {
                await App.apiRequest("/meetings/" + encodeURIComponent(meetingId) + "/reindex", {
                    method: "POST",
                });
                // 성공 시 목록 갱신
                await this._loadStatus();
            } catch (e) {
                if (btn) {
                    btn.disabled = false;
                    btn.textContent = "재시도";
                }
                window.alert("재색인 실패: " + e.message);
            }
        };

        ReindexSettingsPanel.prototype._startReindexAll = async function () {
            var btn = document.getElementById("reindexAllBtn");
            if (btn) btn.disabled = true;
            try {
                var data = await App.apiRequest("/reindex/all", { method: "POST" });
                this._isRunning = true;
                this._progress = { processed: 0, total: data.total || 0, failed: [] };
                this._showProgress();
                this._updateProgress();
            } catch (e) {
                if (btn) btn.disabled = false;
                if (e.status === 409) {
                    window.alert("이미 진행 중인 일괄 백필 작업이 있습니다.");
                } else {
                    window.alert("일괄 백필 시작 실패: " + e.message);
                }
            }
        };

        ReindexSettingsPanel.prototype._showProgress = function () {
            var el = document.getElementById("reindexProgress");
            if (el) el.hidden = false;
        };

        ReindexSettingsPanel.prototype._hideProgress = function () {
            var el = document.getElementById("reindexProgress");
            if (el) el.hidden = true;
        };

        ReindexSettingsPanel.prototype._updateProgress = function () {
            var text = document.getElementById("reindexProgressText");
            var fill = document.getElementById("reindexProgressFill");
            if (!text || !fill) return;
            var p = this._progress;
            var ratio = p.total > 0 ? Math.round((p.processed / p.total) * 100) : 0;
            var failedCount = (p.failed || []).length;
            var failedSuffix = failedCount > 0 ? " (실패 " + failedCount + ")" : "";
            var current = this._currentMeetingId ? " · 현재: " + this._currentMeetingId : "";
            text.textContent = p.processed + " / " + p.total + " 완료 (" + ratio + "%)" + failedSuffix + current;
            fill.style.width = ratio + "%";
            var bar = fill.parentElement;
            if (bar) bar.setAttribute("aria-valuenow", String(ratio));
        };

        ReindexSettingsPanel.prototype._bindWebSocket = function () {
            var self = this;
            self._wsHandler = function (event) {
                var data = (event && event.detail) || {};
                switch (data.phase) {
                    case "all_started":
                        self._isRunning = true;
                        self._progress = {
                            processed: data.processed || 0,
                            total: data.total || 0,
                            failed: [],
                        };
                        self._currentMeetingId = null;
                        self._showProgress();
                        self._updateProgress();
                        break;
                    case "start":
                        self._currentMeetingId = data.meeting_id || null;
                        self._updateProgress();
                        break;
                    case "complete":
                        if (typeof data.processed === "number") {
                            self._progress.processed = data.processed;
                        }
                        if (typeof data.total === "number") {
                            self._progress.total = data.total;
                        }
                        self._currentMeetingId = null;
                        self._updateProgress();
                        break;
                    case "failed":
                        if (data.meeting_id) {
                            self._progress.failed.push(data.meeting_id);
                        }
                        if (typeof data.processed === "number") {
                            self._progress.processed = data.processed;
                        }
                        self._updateProgress();
                        break;
                    case "all_complete":
                        self._isRunning = false;
                        self._currentMeetingId = null;
                        self._updateProgress();
                        // 짧게 보여준 뒤 숨김 + 현황 갱신
                        setTimeout(function () {
                            self._hideProgress();
                            self._loadStatus();
                        }, 1500);
                        break;
                    default:
                        break;
                }
            };
            document.addEventListener("ws:reindex_progress", self._wsHandler);
        };

        ReindexSettingsPanel.prototype.isDirty = function () {
            return false;
        };

        ReindexSettingsPanel.prototype.destroy = function () {
            if (this._wsHandler) {
                document.removeEventListener("ws:reindex_progress", this._wsHandler);
                this._wsHandler = null;
            }
        };

        function WikiBackfillSettingsPanel(host) {
            this._host = host;
            this._jobId = window.localStorage.getItem("wikiBackfillJobId") || "";
            this._pollTimer = null;
            this._render();
            if (this._jobId) this._loadStatus();
        }

        WikiBackfillSettingsPanel.prototype._render = function () {
            this._host.innerHTML = [
                '<div class="reindex-panel">',
                '  <section class="settings-section">',
                '    <h3 class="settings-section-title">기존 회의 Wiki 재검수</h3>',
                '    <p class="settings-section-desc">전사·교정·요약이 완료된 회의를 원문 근거와 대조합니다. 게시된 결과와 검토가 필요한 후보를 따로 표시하며, 준비되지 않은 회의는 사유를 안내합니다.</p>',
                '    <div class="reindex-batch-controls">',
                '      <button type="button" class="btn btn-primary" id="wikiBackfillStartBtn">기존 회의 검수</button>',
                '      <button type="button" class="btn btn-secondary" id="wikiBackfillCancelBtn" disabled>취소</button>',
                '      <button type="button" class="btn btn-secondary" id="wikiBackfillResumeBtn" disabled>재개</button>',
                '      <button type="button" class="btn btn-secondary" id="wikiBackfillRetryBtn" disabled>실패 재시도</button>',
                '    </div>',
                '    <div class="reindex-progress" id="wikiBackfillProgress" aria-live="polite">',
                '      <div class="reindex-progress-text" id="wikiBackfillProgressText">대기 중</div>',
                '      <div class="reindex-progress-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100">',
                '        <div class="reindex-progress-bar-fill" id="wikiBackfillProgressFill"></div>',
                '      </div>',
                '    </div>',
                '  </section>',
                '  <section class="settings-section">',
                '    <h3 class="settings-section-title">검토·오류 내역</h3>',
                '    <div class="reindex-missing-list" id="wikiBackfillErrors"><div class="reindex-missing-empty">표시할 검토·오류 내역이 없습니다.</div></div>',
                '  </section>',
                '</div>',
            ].join("\n");

            var self = this;
            document.getElementById("wikiBackfillStartBtn").addEventListener("click", function () { self._start(); });
            document.getElementById("wikiBackfillCancelBtn").addEventListener("click", function () { self._cancel(); });
            document.getElementById("wikiBackfillResumeBtn").addEventListener("click", function () { self._resume(); });
            document.getElementById("wikiBackfillRetryBtn").addEventListener("click", function () { self._retryFailed(); });
        };

        WikiBackfillSettingsPanel.prototype._start = async function () {
            try {
                var data = await App.apiRequest("/wiki/backfill", {
                    method: "POST",
                    body: JSON.stringify({ dry_run: false }),
                });
                this._setJob(data.job_id);
                this._loadStatus();
            } catch (e) {
                window.alert("Wiki 백필 시작 실패: " + e.message);
            }
        };

        WikiBackfillSettingsPanel.prototype._cancel = async function () {
            if (!this._jobId) return;
            await App.apiRequest("/wiki/backfill/" + encodeURIComponent(this._jobId) + "/cancel", { method: "POST" });
            this._loadStatus();
        };

        WikiBackfillSettingsPanel.prototype._resume = async function () {
            if (!this._jobId) return;
            var data = await App.apiRequest("/wiki/backfill/" + encodeURIComponent(this._jobId) + "/resume", { method: "POST" });
            this._setJob(data.job_id);
            this._loadStatus();
        };

        WikiBackfillSettingsPanel.prototype._retryFailed = async function () {
            if (!this._jobId) return;
            var data = await App.apiRequest("/wiki/backfill/" + encodeURIComponent(this._jobId) + "/retry-failed", { method: "POST" });
            this._setJob(data.job_id);
            this._loadStatus();
        };

        WikiBackfillSettingsPanel.prototype._setJob = function (jobId) {
            this._jobId = jobId || "";
            if (this._jobId) window.localStorage.setItem("wikiBackfillJobId", this._jobId);
        };

        WikiBackfillSettingsPanel.prototype._loadStatus = async function () {
            if (!this._jobId) return;
            try {
                var data = await App.apiRequest("/wiki/backfill/" + encodeURIComponent(this._jobId));
                this._renderStatus(data);
                if (data.status === "running") this._schedulePoll();
            } catch (e) {
                var text = document.getElementById("wikiBackfillProgressText");
                if (text) text.textContent = "상태 조회 실패: " + e.message;
            }
        };

        WikiBackfillSettingsPanel.prototype._schedulePoll = function () {
            var self = this;
            if (self._pollTimer) clearTimeout(self._pollTimer);
            self._pollTimer = setTimeout(function () { self._loadStatus(); }, 1500);
        };

        WikiBackfillSettingsPanel.prototype._renderStatus = function (data) {
            var processed = data.processed || 0;
            var total = data.total || 0;
            var ratio = total > 0 ? Math.round((processed / total) * 100) : 0;
            var text = document.getElementById("wikiBackfillProgressText");
            var fill = document.getElementById("wikiBackfillProgressFill");
            if (text) {
                var statusLabel = ({ running: "검수 중", completed: "완료", completed_with_issues: "완료 · 검토 필요 항목 있음", failed: "실패", cancelled: "취소", interrupted: "중단" })[data.status] || data.status;
                var published = data.published == null ? data.succeeded || 0 : data.published;
                text.textContent = statusLabel + " · " + processed + " / " + total +
                    " · 게시 " + published + " · 검토 필요 " + (data.pending || 0) +
                    " · 실패 " + (data.failed || 0) +
                    (data.empty ? " (산출물 없음 " + data.empty + ")" : "");
            }
            if (fill) fill.style.width = ratio + "%";
            if (fill && fill.parentElement) fill.parentElement.setAttribute("aria-valuenow", String(ratio));

            document.getElementById("wikiBackfillCancelBtn").disabled = data.status !== "running";
            document.getElementById("wikiBackfillResumeBtn").disabled = data.status !== "interrupted" && data.status !== "cancelled";
            document.getElementById("wikiBackfillRetryBtn").disabled = !(data.failed > 0);

            var errorsEl = document.getElementById("wikiBackfillErrors");
            var errors = data.errors || [];
            if (!errorsEl) return;
            if (errors.length === 0) {
                errorsEl.innerHTML = '<div class="reindex-missing-empty">표시할 검토·오류 내역이 없습니다.</div>';
                return;
            }
            errorsEl.innerHTML = errors.map(function (err) {
                return '<div class="reindex-missing-row"><div class="reindex-missing-id">' +
                    App.escapeHtml(err.meeting_id || "(unknown)") + '</div><div>' +
                    App.escapeHtml(err.error_type + ": " + err.message) + '</div></div>';
            }).join("");
        };

        WikiBackfillSettingsPanel.prototype.isDirty = function () {
            return false;
        };

        WikiBackfillSettingsPanel.prototype.destroy = function () {
            if (this._pollTimer) {
                clearTimeout(this._pollTimer);
                this._pollTimer = null;
            }
        };

        // =================================================================
        // === GeneralSettingsPanel (기존 /api/settings) ===
        // =================================================================

        /**
         * 일반 설정 패널: LLM 모델, 백엔드, 온도, STT 언어 등 config.yaml 기반 설정.
         * 기존 SettingsView의 본문을 그대로 옮겨온 것.
         * @param {HTMLElement} host
         * @constructor
         */
        function GeneralSettingsPanel(host) {
            var self = this;
            self._host = host;
            self._els = {};
            self._listeners = [];
            self._dirty = false;
            self._otherDirty = false;
            self._otherEditVersion = 0;
            self._settingsSavePending = false;
            self._loadingSettings = true;
            self._nightRequestPending = false;
            self._settingsData = null;
            self._transcriptionCatalog = null;
            self._openAIKeyStatus = { configured: false, source: "none" };
            self._focusTimer = null;
            self._render();
            self._bind();
            self._syncSaveAvailability();
            Promise.all([self._loadSettings(), self._loadTranscriptionModels()]).finally(function () {
                self._loadingSettings = false;
                self._syncSaveAvailability();
            });
        }

        GeneralSettingsPanel.prototype._render = function () {
            this._host.innerHTML = [
                '<div class="settings-content">',
                document.getElementById("audioMidiGuideTemplate").innerHTML,
                '  <section class="settings-section">',
                '    <h3 class="settings-section-title">LLM 모델</h3>',
                '    <div class="settings-group">',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsModel">모델</label>',
                '        <div class="setting-control-with-help">',
                '          <select class="setting-select" id="settingsModel"></select>',
                '          <span class="setting-help" id="settingsModelHelp" tabindex="0" role="button" aria-label="현재 선택된 모델 설명 보기"',
                '                data-tooltip="모델을 선택하면 설명이 여기에 표시됩니다.">?</span>',
                '        </div>',
                '      </div>',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsBackend">백엔드</label>',
                '        <select class="setting-select" id="settingsBackend">',
                '          <option value="mlx">MLX (기본, in-process)</option>',
                '          <option value="ollama">Ollama (외부 서버)</option>',
                '        </select>',
                '      </div>',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsTemp">Temperature</label>',
                '        <div class="setting-slider-group">',
                '          <input type="range" class="setting-slider" id="settingsTemp" min="0" max="2" step="0.1">',
                '          <span class="setting-slider-value" id="settingsTempValue">0.3</span>',
                '        </div>',
                '      </div>',
                '    </div>',
                '  </section>',
                '  <section class="settings-section">',
                '    <h3 class="settings-section-title">파이프라인</h3>',
                '    <div class="settings-group">',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsSkipLlm">LLM 보정/요약 스킵</label>',
                '        <label class="setting-toggle">',
                '          <input type="checkbox" id="settingsSkipLlm">',
                '          <span class="toggle-track"><span class="toggle-thumb"></span></span>',
                '        </label>',
                '      </div>',
                '    </div>',
                '  </section>',
                '  <section class="settings-section">',
                '    <h3 class="settings-section-title">야간 자동 처리</h3>',
                '    <p class="settings-section-desc">Mac의 현지 시각을 기준으로 처리합니다. Mac이 깨어 있고 Recap이 실행 중이면 화면을 잠가도 계속됩니다. 종료 시각에는 야간 작업을 멈추고 진행 내용을 보존합니다.</p>',
                '    <div class="settings-group">',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsAutoProcessingEnabled">자동 처리</label>',
                '        <label class="setting-toggle">',
                '          <input type="checkbox" id="settingsAutoProcessingEnabled">',
                '          <span class="toggle-track"><span class="toggle-thumb"></span></span>',
                '        </label>',
                '      </div>',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsAutoProcessingRunAt">시작 시각</label>',
                '        <input type="time" class="setting-input" id="settingsAutoProcessingRunAt" step="60" value="01:00">',
                '      </div>',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsAutoProcessingStopAt">종료 시각</label>',
                '        <input type="time" class="setting-input" id="settingsAutoProcessingStopAt" step="60" value="06:00">',
                '      </div>',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsAutoProcessingRecentHours">파일 등록 후</label>',
                '        <div class="setting-number-group">',
                '          <input type="number" class="setting-input" id="settingsAutoProcessingRecentHours" min="1" max="720" step="1" value="48">',
                '          <span class="setting-unit">시간 이내</span>',
                '        </div>',
                '      </div>',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsAutoProcessingMaxItems">1회 처리 상한</label>',
                '        <div class="setting-number-group">',
                '          <input type="number" class="setting-input" id="settingsAutoProcessingMaxItems" min="0" max="100" step="1" value="0">',
                '          <span class="setting-unit">건 (0: 제한 없음)</span>',
                '        </div>',
                '      </div>',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsAutoProcessingAction">처리 방식</label>',
                '        <select class="setting-select" id="settingsAutoProcessingAction">',
                '          <option value="full">전체 처리 · 전사부터 검색까지</option>',
                '          <option value="transcribe">전사만</option>',
                '          <option value="summarize">요약만</option>',
                '        </select>',
                '      </div>',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsAutoProcessingRunOnStartup">놓친 일정 보정</label>',
                '        <label class="setting-toggle">',
                '          <input type="checkbox" id="settingsAutoProcessingRunOnStartup">',
                '          <span class="toggle-track"><span class="toggle-thumb"></span></span>',
                '        </label>',
                '      </div>',
                '      <div class="setting-row">',
                '        <div class="setting-label">실행 상태</div>',
                '        <div class="setting-inline-status" id="settingsAutoProcessingStatus">불러오는 중…</div>',
                '      </div>',
                '      <div class="setting-row">',
                '        <div class="setting-label">수동 실행</div>',
                '        <span class="setting-inline-status" id="settingsAutoProcessingPreview"></span>',
                '        <button type="button" class="btn-secondary" id="settingsAutoProcessingRunNow" aria-describedby="settingsAutoProcessingPreview" disabled>지금 실행</button>',
                '      </div>',
                '    </div>',
                '  </section>',
                '  <section class="settings-section">',
                '    <h3 class="settings-section-title">음성 인식</h3>',
                '    <div class="settings-group">',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsDiarizationEngine">화자분리 엔진</label>',
                '        <select class="setting-select" id="settingsDiarizationEngine" aria-describedby="settingsEngineDescription">',
                '          <option value="senko">Senko (CoreML, 기본)</option>',
                '          <option value="community-1">community-1 (pyannote CPU)</option>',
                '          <option value="speakrs">speakrs (CoreML)</option>',
                '        </select>',
                '      </div>',
                '      <p class="settings-section-desc engine-description" id="settingsEngineDescription">Senko와 speakrs는 Apple Silicon Mac에서 실행됩니다. 선택한 엔진이 설치되어 있어야 하며, 화자 수 제한은 community-1에서 설정할 수 있습니다.</p>',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsLang">전사 언어</label>',
                '        <select class="setting-select" id="settingsLang">',
                '          <option value="ko">한국어</option>',
                '          <option value="en">English</option>',
                '          <option value="ja">日本語</option>',
                '          <option value="zh">中文</option>',
                '        </select>',
                '      </div>',
                '      <div class="setting-row transcription-default-row">',
                '        <label class="setting-label" for="settingsDefaultTranscriptionModel">기본 전사 모델</label>',
                '        <select class="setting-select transcription-default-select" id="settingsDefaultTranscriptionModel" aria-describedby="settingsTranscriptionLocation" disabled>',
                '          <option value="">불러오는 중…</option>',
                '        </select>',
                '      </div>',
                '      <div class="processing-location-note" id="settingsTranscriptionLocation" role="status" aria-live="polite">',
                '        기본값은 이 Mac에서 처리되며 음성 파일이 외부로 전송되지 않습니다.',
                '      </div>',
                '      <label class="external-upload-confirmation" id="settingsDefaultExternalConsentRow" hidden>',
                '        <input type="checkbox" id="settingsDefaultExternalConsent">',
                '        <span>기본 전사 시 음성 파일이 OpenAI 서버로 업로드되는 것에 동의합니다.</span>',
                '      </label>',
                '    </div>',
                '  </section>',
                '  <section class="settings-section openai-credential-section" id="settingsOpenAICredentialSection">',
                '    <h3 class="settings-section-title">OpenAI 전사</h3>',
                '    <p class="settings-section-desc">필요할 때만 OpenAI 전사 모델을 사용할 수 있습니다. 키는 응답이나 입력창에 다시 표시하지 않습니다.</p>',
                '    <div class="settings-group">',
                '      <div class="setting-row credential-status-row">',
                '        <span class="setting-label">API 키</span>',
                '        <span class="credential-status" id="settingsOpenAIKeyState" role="status" aria-live="polite">확인 중…</span>',
                '      </div>',
                '      <div class="openai-credential-control">',
                '        <label class="sr-only" for="settingsOpenAIApiKey">OpenAI API 키</label>',
                '        <div class="secret-input-row">',
                '          <input class="setting-input secret-input" id="settingsOpenAIApiKey" type="password"',
                '                 autocomplete="new-password" autocapitalize="none" spellcheck="false"',
                '                 placeholder="새 API 키 입력" aria-describedby="settingsOpenAIKeyHelp">',
                '          <button type="button" class="btn-secondary" id="settingsOpenAIKeySave">키 저장</button>',
                '        </div>',
                '        <div class="credential-help" id="settingsOpenAIKeyHelp">입력한 키는 저장 요청 직후 이 화면에서 지워집니다.</div>',
                '        <div class="credential-actions">',
                '          <button type="button" class="btn-text-destructive" id="settingsOpenAIKeyDelete" hidden>저장된 키 삭제</button>',
                '        </div>',
                '        <div class="credential-operation-status" id="settingsOpenAIKeyOperationStatus" role="status" aria-live="polite"></div>',
                '      </div>',
                '    </div>',
                '  </section>',
                '  <section class="settings-section">',
                '    <h3 class="settings-section-title">환각(Hallucination) 필터</h3>',
                '    <p class="settings-section-desc">Cohere는 구간 전체가 반복될 때 반복 필터를 적용해요. Whisper는 구간 안의 반복과 무음 확률도 확인해요.</p>',
                '    <div class="settings-group">',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsHfEnabled">필터 사용</label>',
                '        <label class="setting-toggle">',
                '          <input type="checkbox" id="settingsHfEnabled">',
                '          <span class="toggle-track"><span class="toggle-thumb"></span></span>',
                '        </label>',
                '      </div>',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsHfNoSpeech">무음 임계값 (no_speech)</label>',
                '        <div class="setting-slider-group">',
                '          <input type="range" class="setting-slider" id="settingsHfNoSpeech" min="0" max="1" step="0.05">',
                '          <span class="setting-slider-value" id="settingsHfNoSpeechValue">0.9</span>',
                '        </div>',
                '      </div>',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsHfCompRatio">압축비 임계값</label>',
                '        <div class="setting-slider-group">',
                '          <input type="range" class="setting-slider" id="settingsHfCompRatio" min="1" max="5" step="0.1">',
                '          <span class="setting-slider-value" id="settingsHfCompRatioValue">2.4</span>',
                '        </div>',
                '      </div>',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsHfRepetition">반복 감지 임계값</label>',
                '        <div class="setting-slider-group">',
                '          <input type="range" class="setting-slider" id="settingsHfRepetition" min="2" max="10" step="1">',
                '          <span class="setting-slider-value" id="settingsHfRepetitionValue">3</span>',
                '        </div>',
                '      </div>',
                '    </div>',
                '  </section>',
                '  <section class="settings-section">',
                '    <h3 class="settings-section-title">저장소 관리</h3>',
                '    <div class="settings-group">',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsAudioRetention">녹음 45일 후 음성 자동 삭제</label>',
                '        <label class="setting-toggle">',
                '          <input type="checkbox" id="settingsAudioRetention" aria-describedby="settingsAudioRetentionHelp" disabled>',
                '          <span class="toggle-track"><span class="toggle-thumb"></span></span>',
                '        </label>',
                '      </div>',
                '    </div>',
                '    <p class="settings-section-desc" id="settingsAudioRetentionHelp">켜고 저장하면 기존 녹음과 미전사 녹음도 삭제 대상에 포함됩니다. 녹음일을 알 수 없는 가져온 파일은 등록일로 계산합니다. 전사문과 요약은 계속 열고 검색할 수 있습니다. 삭제된 음성은 재생하거나 다시 전사할 수 없습니다.</p>',
                '    <div class="settings-group">',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsLifecycleEnabled">회의 보존 등급 자동 분류</label>',
                '        <label class="setting-toggle">',
                '          <input type="checkbox" id="settingsLifecycleEnabled">',
                '          <span class="toggle-track"><span class="toggle-thumb"></span></span>',
                '        </label>',
                '      </div>',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsLifecycleInterval">분류 주기</label>',
                '        <div class="setting-number-group">',
                '          <input type="number" class="setting-input" id="settingsLifecycleInterval" min="1" max="168" step="1">',
                '          <span class="setting-unit">시간</span>',
                '        </div>',
                '      </div>',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsLifecycleHotDays">Warm 분류</label>',
                '        <div class="setting-number-group">',
                '          <input type="number" class="setting-input" id="settingsLifecycleHotDays" min="1" max="3650" step="1">',
                '          <span class="setting-unit">일</span>',
                '        </div>',
                '      </div>',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsLifecycleWarmDays">Cold 분류</label>',
                '        <div class="setting-number-group">',
                '          <input type="number" class="setting-input" id="settingsLifecycleWarmDays" min="1" max="3650" step="1">',
                '          <span class="setting-unit">일 이후</span>',
                '        </div>',
                '      </div>',
                '      <div class="setting-row">',
                '        <label class="setting-label" for="settingsLifecycleRunOnStartup">시작 시 분류</label>',
                '        <label class="setting-toggle">',
                '          <input type="checkbox" id="settingsLifecycleRunOnStartup">',
                '          <span class="toggle-track"><span class="toggle-thumb"></span></span>',
                '        </label>',
                '      </div>',
                '    </div>',
                '  </section>',
                '  <section class="settings-section">',
                '    <h3 class="settings-section-title">로컬 음성 인식 모델 (STT)</h3>',
                '    <p class="settings-section-desc">이 Mac에서 처리할 로컬 모델을 관리합니다. 다운로드 완료 후 활성화하면 로컬 전사에 적용돼요.</p>',
                '    <div class="stt-models" id="settingsSttModels" aria-live="polite">',
                '      <div class="stt-models-loading">불러오는 중…</div>',
                '    </div>',
                '    <div class="stt-models-status" id="settingsSttStatus" role="status" aria-live="polite"></div>',
                '  </section>',
                '  <div class="settings-actions settings-actions-sticky" role="region" aria-label="설정 저장 상태">',
                '    <button class="settings-save-btn" id="settingsSaveBtn">변경사항 저장</button>',
                '    <span class="settings-save-status" id="settingsSaveStatus">변경 전</span>',
                '  </div>',
                '  <section class="settings-advanced">',
                '    <h3 class="settings-advanced-title">고급 기능</h3>',
                '    <div class="settings-advanced-item" id="settingsAbTestLink" tabindex="0" role="button">',
                '      <div class="settings-advanced-item-text">',
                '        <span class="settings-advanced-item-label">A/B 모델 테스트</span>',
                '        <span class="settings-advanced-item-desc">동일 회의를 서로 다른 모델로 처리하여 결과를 비교합니다.</span>',
                '      </div>',
                '      <span class="settings-advanced-item-arrow">&#x203A;</span>',
                '    </div>',
                '  </section>',
                '</div>',
            ].join("\n");

            this._els = {
                model: document.getElementById("settingsModel"),
                modelHelp: document.getElementById("settingsModelHelp"),
                backend: document.getElementById("settingsBackend"),
                temp: document.getElementById("settingsTemp"),
                tempValue: document.getElementById("settingsTempValue"),
                skipLlm: document.getElementById("settingsSkipLlm"),
                diarizationEngine: document.getElementById("settingsDiarizationEngine"),
                lang: document.getElementById("settingsLang"),
                defaultTranscriptionModel: document.getElementById("settingsDefaultTranscriptionModel"),
                transcriptionLocation: document.getElementById("settingsTranscriptionLocation"),
                defaultExternalConsentRow: document.getElementById("settingsDefaultExternalConsentRow"),
                defaultExternalConsent: document.getElementById("settingsDefaultExternalConsent"),
                openAICredentialSection: document.getElementById("settingsOpenAICredentialSection"),
                openAIKeyState: document.getElementById("settingsOpenAIKeyState"),
                openAIKeyInput: document.getElementById("settingsOpenAIApiKey"),
                openAIKeySave: document.getElementById("settingsOpenAIKeySave"),
                openAIKeyDelete: document.getElementById("settingsOpenAIKeyDelete"),
                openAIKeyOperationStatus: document.getElementById("settingsOpenAIKeyOperationStatus"),
                saveBtn: document.getElementById("settingsSaveBtn"),
                saveStatus: document.getElementById("settingsSaveStatus"),
                sttModels: document.getElementById("settingsSttModels"),
                sttStatus: document.getElementById("settingsSttStatus"),
                hfEnabled: document.getElementById("settingsHfEnabled"),
                hfNoSpeech: document.getElementById("settingsHfNoSpeech"),
                hfNoSpeechValue: document.getElementById("settingsHfNoSpeechValue"),
                hfCompRatio: document.getElementById("settingsHfCompRatio"),
                hfCompRatioValue: document.getElementById("settingsHfCompRatioValue"),
                hfRepetition: document.getElementById("settingsHfRepetition"),
                hfRepetitionValue: document.getElementById("settingsHfRepetitionValue"),
                lifecycleEnabled: document.getElementById("settingsLifecycleEnabled"),
                audioRetention: document.getElementById("settingsAudioRetention"),
                lifecycleInterval: document.getElementById("settingsLifecycleInterval"),
                lifecycleHotDays: document.getElementById("settingsLifecycleHotDays"),
                lifecycleWarmDays: document.getElementById("settingsLifecycleWarmDays"),
                lifecycleRunOnStartup: document.getElementById("settingsLifecycleRunOnStartup"),
                autoProcessingEnabled: document.getElementById("settingsAutoProcessingEnabled"),
                autoProcessingRunAt: document.getElementById("settingsAutoProcessingRunAt"),
                autoProcessingStopAt: document.getElementById("settingsAutoProcessingStopAt"),
                autoProcessingRecentHours: document.getElementById("settingsAutoProcessingRecentHours"),
                autoProcessingMaxItems: document.getElementById("settingsAutoProcessingMaxItems"),
                autoProcessingAction: document.getElementById("settingsAutoProcessingAction"),
                autoProcessingRunOnStartup: document.getElementById("settingsAutoProcessingRunOnStartup"),
                autoProcessingStatus: document.getElementById("settingsAutoProcessingStatus"),
                autoProcessingRunNow: document.getElementById("settingsAutoProcessingRunNow"),
                autoProcessingPreview: document.getElementById("settingsAutoProcessingPreview"),
            };
            // 모델별 description 캐시 (툴팁 갱신용)
            this._modelDescriptions = {};
            // STT 모델 폴링 타이머 (다운로드 중일 때 3초 간격 상태 갱신)
            this._sttPollTimers = [];
            // 다운로드 중인 모델 id (있으면 다른 카드의 다운로드 버튼 비활성화)
            this._sttDownloadingId = null;
        };

        GeneralSettingsPanel.prototype._bind = function () {
            var self = this;
            var els = self._els;
            var onTempInput = function () {
                els.tempValue.textContent = els.temp.value;
            };
            els.temp.addEventListener("input", onTempInput);
            self._listeners.push({ el: els.temp, type: "input", fn: onTempInput });

            // 환각 필터 슬라이더 라이브 값 표시
            var onHfNoSpeech = function () { els.hfNoSpeechValue.textContent = els.hfNoSpeech.value; };
            var onHfCompRatio = function () { els.hfCompRatioValue.textContent = els.hfCompRatio.value; };
            var onHfRepetition = function () { els.hfRepetitionValue.textContent = els.hfRepetition.value; };
            els.hfNoSpeech.addEventListener("input", onHfNoSpeech);
            els.hfCompRatio.addEventListener("input", onHfCompRatio);
            els.hfRepetition.addEventListener("input", onHfRepetition);
            self._listeners.push({ el: els.hfNoSpeech, type: "input", fn: onHfNoSpeech });
            self._listeners.push({ el: els.hfCompRatio, type: "input", fn: onHfCompRatio });
            self._listeners.push({ el: els.hfRepetition, type: "input", fn: onHfRepetition });

            // LLM 모델 변경 시 (?) 툴팁 description 갱신
            var onModelChange = function () {
                self._updateModelHelp();
            };
            els.model.addEventListener("change", onModelChange);
            self._listeners.push({ el: els.model, type: "change", fn: onModelChange });

            var onDefaultTranscriptionChange = function () {
                // 외부 모델을 새로 선택할 때마다 전송 동의를 다시 확인한다.
                els.defaultExternalConsent.checked = false;
                self._updateDefaultTranscriptionUi();
                self._setDirty(true);
            };
            els.defaultTranscriptionModel.addEventListener(
                "change",
                onDefaultTranscriptionChange
            );
            self._listeners.push({
                el: els.defaultTranscriptionModel,
                type: "change",
                fn: onDefaultTranscriptionChange,
            });

            var onExternalConsentChange = function () {
                self._setDirty(true);
                self._updateDefaultTranscriptionUi();
            };
            els.defaultExternalConsent.addEventListener("change", onExternalConsentChange);
            self._listeners.push({
                el: els.defaultExternalConsent,
                type: "change",
                fn: onExternalConsentChange,
            });

            var onOpenAIKeySave = function () {
                self._saveOpenAIKey();
            };
            els.openAIKeySave.addEventListener("click", onOpenAIKeySave);
            self._listeners.push({
                el: els.openAIKeySave,
                type: "click",
                fn: onOpenAIKeySave,
            });

            var onOpenAIKeyInput = function (event) {
                if (event.key === "Enter") {
                    event.preventDefault();
                    self._saveOpenAIKey();
                }
            };
            els.openAIKeyInput.addEventListener("keydown", onOpenAIKeyInput);
            self._listeners.push({
                el: els.openAIKeyInput,
                type: "keydown",
                fn: onOpenAIKeyInput,
            });

            var onOpenAIKeyDelete = function () {
                self._deleteOpenAIKey();
            };
            els.openAIKeyDelete.addEventListener("click", onOpenAIKeyDelete);
            self._listeners.push({
                el: els.openAIKeyDelete,
                type: "click",
                fn: onOpenAIKeyDelete,
            });

            var markDirty = function (event) {
                self._setDirty(true, event.target.id.startsWith("settingsAutoProcessing"));
            };
            [
                els.model, els.backend, els.temp, els.skipLlm, els.lang, els.diarizationEngine,
                els.hfEnabled, els.hfNoSpeech, els.hfCompRatio, els.hfRepetition,
                els.lifecycleEnabled, els.audioRetention, els.lifecycleInterval, els.lifecycleHotDays,
                els.lifecycleWarmDays, els.lifecycleRunOnStartup,
                els.autoProcessingEnabled, els.autoProcessingRunAt, els.autoProcessingStopAt,
                els.autoProcessingRecentHours, els.autoProcessingMaxItems,
                els.autoProcessingAction,
                els.autoProcessingRunOnStartup,
            ].forEach(function (el) {
                if (!el) return;
                var type = el.tagName === "INPUT" ? "input" : "change";
                if (el.type === "checkbox" || el.tagName === "SELECT") type = "change";
                el.addEventListener(type, markDirty);
                self._listeners.push({ el: el, type: type, fn: markDirty });
            });

            var onSave = function () {
                self._saveSettings();
            };
            els.saveBtn.addEventListener("click", onSave);
            self._listeners.push({ el: els.saveBtn, type: "click", fn: onSave });

            var onRunNow = function () {
                self._runAutoProcessingNow();
            };
            els.autoProcessingRunNow.addEventListener("click", onRunNow);
            self._listeners.push({ el: els.autoProcessingRunNow, type: "click", fn: onRunNow });

            // STT 모델 목록 로드
            self._loadSttModels();
            self._loadAutoProcessingStatus();

            if (new URLSearchParams(window.location.search).get("focus") === "openai") {
                self._focusTimer = setTimeout(function () {
                    if (!self._els.openAICredentialSection) return;
                    self._els.openAICredentialSection.scrollIntoView({
                        behavior: "smooth",
                        block: "center",
                    });
                    self._els.openAIKeyInput.focus();
                }, 0);
            }

            // 고급 기능 — A/B 테스트 링크
            var abTestLink = document.getElementById("settingsAbTestLink");
            if (abTestLink) {
                var onAbTest = function () { Router.navigate("/app/ab-test"); };
                abTestLink.addEventListener("click", onAbTest);
                self._listeners.push({ el: abTestLink, type: "click", fn: onAbTest });
                // 키보드 접근성
                abTestLink.addEventListener("keydown", function (e) {
                    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); onAbTest(); }
                });
            }
        };

        GeneralSettingsPanel.prototype._loadSettings = async function () {
            var self = this;
            var els = this._els;
            try {
                var data = await App.apiRequest("/settings");
                self._settingsData = data;
                if (data.available_models && data.available_models.length > 0) {
                    // 모델 description 캐시 (툴팁 갱신용)
                    self._modelDescriptions = {};
                    data.available_models.forEach(function (m) {
                        self._modelDescriptions[m.id] = m.description || "";
                    });

                    els.model.innerHTML = "";
                    data.available_models.forEach(function (m) {
                        var opt = document.createElement("option");
                        opt.value = m.id;
                        opt.textContent = m.label + " (" + m.size + ")";
                        els.model.appendChild(opt);
                    });
                }
                if (data.llm_mlx_model_name) els.model.value = data.llm_mlx_model_name;
                self._updateModelHelp();
                if (data.llm_backend) els.backend.value = data.llm_backend;
                if (data.llm_temperature !== undefined && data.llm_temperature !== null) {
                    els.temp.value = data.llm_temperature;
                    els.tempValue.textContent = data.llm_temperature;
                }
                els.skipLlm.checked = !!data.llm_skip_steps;
                els.diarizationEngine.value = data.diarization_engine || "senko";
                if (data.stt_language) els.lang.value = data.stt_language;
                self._syncDefaultTranscriptionSelection(
                    self._dirty ? els.defaultTranscriptionModel.value : ""
                );
                // 환각 필터
                els.hfEnabled.checked = !!data.hf_enabled;
                if (data.hf_no_speech_threshold !== undefined && data.hf_no_speech_threshold !== null) {
                    els.hfNoSpeech.value = data.hf_no_speech_threshold;
                    els.hfNoSpeechValue.textContent = data.hf_no_speech_threshold;
                }
                if (data.hf_compression_ratio_threshold !== undefined && data.hf_compression_ratio_threshold !== null) {
                    els.hfCompRatio.value = data.hf_compression_ratio_threshold;
                    els.hfCompRatioValue.textContent = data.hf_compression_ratio_threshold;
                }
                if (data.hf_repetition_threshold !== undefined && data.hf_repetition_threshold !== null) {
                    els.hfRepetition.value = data.hf_repetition_threshold;
                    els.hfRepetitionValue.textContent = data.hf_repetition_threshold;
                }
                els.lifecycleEnabled.checked = !!data.lifecycle_enabled;
                els.audioRetention.checked = data.lifecycle_audio_retention_enabled === true;
                els.audioRetention.disabled = typeof data.lifecycle_audio_retention_enabled !== "boolean";
                if (data.lifecycle_interval_hours !== undefined && data.lifecycle_interval_hours !== null) {
                    els.lifecycleInterval.value = data.lifecycle_interval_hours;
                }
                if (data.lifecycle_hot_days !== undefined && data.lifecycle_hot_days !== null) {
                    els.lifecycleHotDays.value = data.lifecycle_hot_days;
                }
                if (data.lifecycle_warm_days !== undefined && data.lifecycle_warm_days !== null) {
                    els.lifecycleWarmDays.value = data.lifecycle_warm_days;
                }
                els.lifecycleRunOnStartup.checked = !!data.lifecycle_run_on_startup;
                els.autoProcessingEnabled.checked = !!data.auto_processing_enabled;
                if (data.auto_processing_run_at) {
                    els.autoProcessingRunAt.value = data.auto_processing_run_at;
                }
                if (data.auto_processing_stop_at) {
                    els.autoProcessingStopAt.value = data.auto_processing_stop_at;
                }
                if (data.auto_processing_recent_hours !== undefined && data.auto_processing_recent_hours !== null) {
                    els.autoProcessingRecentHours.value = data.auto_processing_recent_hours;
                }
                if (data.auto_processing_max_items_per_run !== undefined && data.auto_processing_max_items_per_run !== null) {
                    els.autoProcessingMaxItems.value = data.auto_processing_max_items_per_run;
                }
                if (data.auto_processing_action) {
                    els.autoProcessingAction.value = data.auto_processing_action;
                }
                els.autoProcessingRunOnStartup.checked = !!data.auto_processing_run_on_startup_if_missed;
                // 구버전 응답에 빠진 필드는 화면에 표시한 초기값과 비교한다.
                // 최초 로드만으로 이탈 경고를 띄우거나 실행 전에 기본값을 덮어쓰지 않는다.
                var shown = self._nightSettings();
                Object.keys(shown).forEach(function (key) {
                    if (data[key] == null) self._settingsData[key] = shown[key];
                });
                self._loadAutoProcessingStatus();
                self._setDirty(false);
            } catch (err) {
                errorBanner.show("설정 불러오기 실패: " + (err.message || err));
            }
        };

        /**
         * 로컬/OpenAI 전사 모델 카탈로그와 비밀키 등록 상태를 불러온다.
         * API는 키 원문을 반환하지 않으며, 이 메서드도 상태값만 보관한다.
         * @param {boolean} [preserveSelection=false] 사용자가 선택한 모델 유지 여부
         */
        GeneralSettingsPanel.prototype._loadTranscriptionModels = async function (preserveSelection) {
            var self = this;
            var els = self._els;
            var preferredId = preserveSelection ? els.defaultTranscriptionModel.value : "";
            try {
                var data = await App.apiRequest("/transcription-models");
                self._transcriptionCatalog = data || {};
                self._transcriptionCatalog.models = Array.isArray(data && data.models)
                    ? data.models
                    : [];
                self._openAIKeyStatus = (data && data.openai_key) || {
                    configured: false,
                    source: "none",
                };
                self._renderTranscriptionModelOptions(preferredId);
                self._renderOpenAIKeyStatus();
            } catch (err) {
                els.defaultTranscriptionModel.innerHTML = "";
                var option = document.createElement("option");
                option.value = "";
                option.textContent = "모델 목록을 불러올 수 없음";
                els.defaultTranscriptionModel.appendChild(option);
                els.defaultTranscriptionModel.disabled = true;
                els.transcriptionLocation.textContent =
                    "전사 모델 상태 조회 실패: " + (err.message || String(err));
                els.transcriptionLocation.className = "processing-location-note error";
                els.openAIKeyState.textContent = "상태 확인 실패";
                els.openAIKeyState.className = "credential-status error";
            }
        };

        /**
         * 전사 모델 선택지를 안전한 DOM API로 구성한다.
         * @param {string} preferredId 유지할 모델 ID
         */
        GeneralSettingsPanel.prototype._renderTranscriptionModelOptions = function (preferredId) {
            var self = this;
            var els = self._els;
            var models = self._transcriptionCatalog.models || [];
            els.defaultTranscriptionModel.innerHTML = "";

            models.forEach(function (model) {
                var option = document.createElement("option");
                option.value = model.id;
                var location = model.external_upload ? "OpenAI 서버" : "이 Mac에서 처리";
                var label = String(model.label || model.id);
                option.textContent = label.indexOf(location) >= 0
                    ? label
                    : location + " · " + label;
                if (!model.available) {
                    option.textContent += " · 사용 불가";
                    option.disabled = true;
                }
                els.defaultTranscriptionModel.appendChild(option);
            });

            if (models.length === 0) {
                var emptyOption = document.createElement("option");
                emptyOption.value = "";
                emptyOption.textContent = "사용 가능한 모델 없음";
                els.defaultTranscriptionModel.appendChild(emptyOption);
                els.defaultTranscriptionModel.disabled = true;
                self._updateDefaultTranscriptionUi();
                return;
            }

            els.defaultTranscriptionModel.disabled = false;
            self._syncDefaultTranscriptionSelection(preferredId);
        };

        /**
         * /api/settings와 카탈로그의 기본값을 모델 선택 UI에 동기화한다.
         * @param {string} preferredId 사용자 선택을 우선 유지할 모델 ID
         */
        GeneralSettingsPanel.prototype._syncDefaultTranscriptionSelection = function (preferredId) {
            var self = this;
            var els = self._els;
            if (!self._transcriptionCatalog) return;
            var models = self._transcriptionCatalog.models || [];
            if (models.length === 0) return;

            var desiredId = preferredId || "";
            var settings = self._settingsData || {};
            if (!desiredId && settings.stt_provider === "openai" && settings.stt_openai_model) {
                var configuredOpenAI = models.find(function (model) {
                    return model.provider === "openai" && (
                        model.id === settings.stt_openai_model ||
                        model.model === settings.stt_openai_model
                    );
                });
                desiredId = configuredOpenAI ? configuredOpenAI.id : "";
            }
            if (!desiredId && settings.stt_provider === "local") {
                var configuredLocal = models.find(function (model) {
                    return model.provider === "local" && model.is_default;
                });
                if (configuredLocal) desiredId = configuredLocal.id;
            }
            if (!desiredId) {
                desiredId = self._transcriptionCatalog.default_model_id || "";
            }
            if (!models.some(function (model) { return model.id === desiredId; })) {
                var localFallback = models.find(function (model) {
                    return model.provider === "local" && model.available;
                });
                var anyFallback = models.find(function (model) { return model.available; });
                desiredId = (localFallback || anyFallback || models[0]).id;
            }

            els.defaultTranscriptionModel.value = desiredId;
            if (!self._dirty) {
                var selected = self._getSelectedTranscriptionModel();
                var alreadyConfiguredAsOpenAI = !!(
                    selected &&
                    selected.provider === "openai" &&
                    settings.stt_provider === "openai" &&
                    (
                        !settings.stt_openai_model ||
                        selected.id === settings.stt_openai_model ||
                        selected.model === settings.stt_openai_model
                    )
                );
                els.defaultExternalConsent.checked = !!(
                    selected &&
                    selected.external_upload &&
                    (settings.external_upload_confirmed || alreadyConfiguredAsOpenAI)
                );
            }
            self._updateDefaultTranscriptionUi();
        };

        /**
         * 현재 기본 전사 모델 선택을 반환한다.
         * @returns {Object|null}
         */
        GeneralSettingsPanel.prototype._getSelectedTranscriptionModel = function () {
            var catalog = this._transcriptionCatalog;
            if (!catalog || !Array.isArray(catalog.models)) return null;
            var selectedId = this._els.defaultTranscriptionModel.value;
            return catalog.models.find(function (model) {
                return model.id === selectedId;
            }) || null;
        };

        /**
         * 선택 모델의 처리 위치와 외부 업로드 동의 게이트를 갱신한다.
         */
        GeneralSettingsPanel.prototype._updateDefaultTranscriptionUi = function () {
            var els = this._els;
            var model = this._getSelectedTranscriptionModel();
            if (!model) {
                els.defaultExternalConsentRow.hidden = true;
                return;
            }

            if (!model.external_upload) {
                els.defaultExternalConsentRow.hidden = true;
                els.transcriptionLocation.textContent =
                    "이 Mac에서 처리 · 음성 파일이 외부로 전송되지 않습니다.";
                els.transcriptionLocation.className = "processing-location-note local";
                return;
            }

            els.defaultExternalConsentRow.hidden = false;
            els.transcriptionLocation.className = "processing-location-note external";
            if (!this._openAIKeyStatus.configured) {
                els.transcriptionLocation.textContent =
                    "OpenAI API 키가 필요합니다. 아래 OpenAI 전사 섹션에서 키를 등록해 주세요.";
            } else if (!model.available) {
                els.transcriptionLocation.textContent =
                    model.unavailable_reason || "현재 이 OpenAI 모델을 사용할 수 없습니다.";
            } else {
                els.transcriptionLocation.textContent =
                    "OpenAI 서버에서 처리 · 전사할 때마다 음성 파일이 외부로 업로드됩니다.";
            }
        };

        /** OpenAI 비밀키 상태를 원문 없이 표시한다. */
        GeneralSettingsPanel.prototype._renderOpenAIKeyStatus = function () {
            var els = this._els;
            var status = this._openAIKeyStatus || {};
            var source = String(status.source || "").toLowerCase();
            var fromEnvironment = source.indexOf("env") >= 0 || source.indexOf("environment") >= 0;

            if (!status.configured) {
                els.openAIKeyState.textContent = "등록되지 않음";
                els.openAIKeyState.className = "credential-status unconfigured";
                els.openAIKeyDelete.hidden = true;
                return;
            }

            els.openAIKeyState.textContent = fromEnvironment
                ? "등록됨 · 환경 변수"
                : "등록됨 · macOS 키체인";
            els.openAIKeyState.className = "credential-status configured";
            // 환경 변수는 앱이 소유한 값이 아니므로 UI에서 삭제하지 않는다.
            els.openAIKeyDelete.hidden = fromEnvironment;
        };

        /** 사용자가 입력한 OpenAI 키를 전용 자격 증명 API로 저장한다. */
        GeneralSettingsPanel.prototype._saveOpenAIKey = async function () {
            var self = this;
            var els = self._els;
            var apiKey = els.openAIKeyInput.value.trim();
            if (!apiKey) {
                els.openAIKeyOperationStatus.textContent = "새 API 키를 입력해 주세요.";
                els.openAIKeyOperationStatus.className = "credential-operation-status error";
                els.openAIKeyInput.focus();
                return;
            }

            // 비밀값은 요청 데이터로 옮긴 즉시 DOM에서 제거한다.
            els.openAIKeyInput.value = "";
            els.openAIKeySave.disabled = true;
            els.openAIKeyOperationStatus.textContent = "키 저장 중…";
            els.openAIKeyOperationStatus.className = "credential-operation-status";
            try {
                await App.apiRequest("/openai-credentials", {
                    method: "PUT",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ api_key: apiKey }),
                });
                els.openAIKeyOperationStatus.textContent = "키를 저장했습니다.";
                els.openAIKeyOperationStatus.className = "credential-operation-status success";
                await self._loadTranscriptionModels(true);
            } catch (err) {
                els.openAIKeyOperationStatus.textContent =
                    "키 저장 실패: " + (err.message || String(err));
                els.openAIKeyOperationStatus.className = "credential-operation-status error";
            } finally {
                apiKey = "";
                els.openAIKeySave.disabled = false;
            }
        };

        /** 앱이 저장한 OpenAI 키를 삭제한다. */
        GeneralSettingsPanel.prototype._deleteOpenAIKey = async function () {
            var self = this;
            var els = self._els;
            if (!window.confirm("이 Mac에 저장된 OpenAI API 키를 삭제하시겠습니까?")) return;

            els.openAIKeyDelete.disabled = true;
            els.openAIKeyOperationStatus.textContent = "저장된 키 삭제 중…";
            els.openAIKeyOperationStatus.className = "credential-operation-status";
            try {
                await App.apiRequest("/openai-credentials", { method: "DELETE" });
                els.openAIKeyOperationStatus.textContent = "저장된 키를 삭제했습니다.";
                els.openAIKeyOperationStatus.className = "credential-operation-status success";
                await self._loadTranscriptionModels(true);
            } catch (err) {
                els.openAIKeyOperationStatus.textContent =
                    "키 삭제 실패: " + (err.message || String(err));
                els.openAIKeyOperationStatus.className = "credential-operation-status error";
            } finally {
                els.openAIKeyDelete.disabled = false;
            }
        };

        GeneralSettingsPanel.prototype._syncSaveAvailability = function () {
            var save = this._els.saveBtn;
            save.disabled = this._loadingSettings || !this._settingsData ||
                this._nightRequestPending || this._settingsSavePending;
            save.title = this._loadingSettings ? "일반 설정과 전사 모델을 확인하고 있어요." : "";
        };

        GeneralSettingsPanel.prototype._setDirty = function (dirty, nightly) {
            if (!nightly) this._otherDirty = !!dirty;
            if (dirty && !nightly) this._otherEditVersion++;
            this._dirty = this._otherDirty || this._nightChanged();
            var els = this._els;
            this._syncNightButton();
            if (!els.saveStatus || !els.saveBtn) return;
            if (this._dirty) {
                els.saveStatus.textContent = "저장되지 않은 변경";
                els.saveStatus.className = "settings-save-status warning";
                this._syncSaveAvailability();
            } else {
                els.saveStatus.textContent = "변경 전";
                els.saveStatus.className = "settings-save-status";
            }
        };

        /**
         * 현재 선택된 LLM 모델의 설명을 (?) 툴팁에 반영한다.
         */
        GeneralSettingsPanel.prototype._updateModelHelp = function () {
            var els = this._els;
            if (!els.modelHelp || !this._modelDescriptions) return;
            var currentId = els.model.value;
            var desc = this._modelDescriptions[currentId];
            if (desc) {
                els.modelHelp.setAttribute("data-tooltip", desc);
            } else {
                els.modelHelp.setAttribute("data-tooltip", "선택된 모델의 설명이 없습니다.");
            }
        };

        GeneralSettingsPanel.prototype._saveSettings = async function () {
            var els = this._els;
            if (this._settingsSavePending || this._nightRequestPending || els.saveBtn.disabled) return;
            var selectedTranscriptionModel = this._getSelectedTranscriptionModel();
            if (!selectedTranscriptionModel) {
                els.saveStatus.textContent = "저장 실패: 기본 전사 모델을 선택해 주세요.";
                els.saveStatus.className = "settings-save-status error";
                els.defaultTranscriptionModel.focus();
                return;
            }
            if (!selectedTranscriptionModel.available) {
                els.saveStatus.textContent =
                    "저장 실패: " +
                    (selectedTranscriptionModel.unavailable_reason || "선택한 모델을 사용할 수 없습니다.");
                els.saveStatus.className = "settings-save-status error";
                if (selectedTranscriptionModel.provider === "openai" && !this._openAIKeyStatus.configured) {
                    els.openAIKeyInput.focus();
                } else {
                    els.defaultTranscriptionModel.focus();
                }
                return;
            }
            if (
                selectedTranscriptionModel.external_upload &&
                !els.defaultExternalConsent.checked
            ) {
                els.saveStatus.textContent = "저장 실패: 외부 업로드 동의를 확인해 주세요.";
                els.saveStatus.className = "settings-save-status error";
                els.defaultExternalConsent.focus();
                return;
            }

            var otherEditVersion = this._otherEditVersion;
            this._settingsSavePending = true;
            this._syncNightButton();
            this._syncSaveAvailability();
            els.saveBtn.textContent = "저장 중…";
            els.saveStatus.textContent = "";

            var configuredOpenAIModel = (this._settingsData && this._settingsData.stt_openai_model) || "";
            if (selectedTranscriptionModel.provider === "openai") {
                configuredOpenAIModel =
                    selectedTranscriptionModel.model || selectedTranscriptionModel.id;
            } else if (!configuredOpenAIModel && this._transcriptionCatalog) {
                var firstOpenAIModel = (this._transcriptionCatalog.models || []).find(function (model) {
                    return model.provider === "openai";
                });
                configuredOpenAIModel = firstOpenAIModel
                    ? (firstOpenAIModel.model || firstOpenAIModel.id)
                    : "";
            }

            var payload = {
                llm_mlx_model_name: els.model.value,
                llm_backend: els.backend.value,
                llm_temperature: parseFloat(els.temp.value),
                llm_skip_steps: els.skipLlm.checked,
                diarization_engine: els.diarizationEngine.value,
                stt_language: els.lang.value,
                stt_provider: selectedTranscriptionModel.provider === "openai" ? "openai" : "local",
                stt_openai_model: configuredOpenAIModel,
                external_upload_confirmed: !!(
                    selectedTranscriptionModel.external_upload &&
                    els.defaultExternalConsent.checked
                ),
                hf_enabled: els.hfEnabled.checked,
                hf_no_speech_threshold: parseFloat(els.hfNoSpeech.value),
                hf_compression_ratio_threshold: parseFloat(els.hfCompRatio.value),
                hf_repetition_threshold: parseInt(els.hfRepetition.value, 10),
                lifecycle_enabled: els.lifecycleEnabled.checked,
                lifecycle_interval_hours: parseInt(els.lifecycleInterval.value, 10),
                lifecycle_hot_days: parseInt(els.lifecycleHotDays.value, 10),
                lifecycle_warm_days: parseInt(els.lifecycleWarmDays.value, 10),
                lifecycle_run_on_startup: els.lifecycleRunOnStartup.checked,
            };
            Object.assign(payload, this._nightSettings());
            // 다른 창에서 변경된 삭제 정책을 관련 없는 설정 저장으로 덮어쓰지 않는다.
            if (!els.audioRetention.disabled &&
                this._settingsData.lifecycle_audio_retention_enabled !== els.audioRetention.checked) {
                payload.lifecycle_audio_retention_enabled = els.audioRetention.checked;
            }
            els.audioRetention.disabled = true;

            try {
                var saved = await App.apiRequest("/settings", {
                    method: "PUT",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });
                this._settingsData = Object.assign({}, this._settingsData || {}, payload, saved && saved.settings);
                this._setDirty(this._otherEditVersion !== otherEditVersion);
                if (!this._dirty) {
                    els.saveStatus.textContent = "저장 완료";
                    els.saveStatus.className = "settings-save-status success";
                }
                els.audioRetention.checked = this._settingsData.lifecycle_audio_retention_enabled === true;
                await this._loadAutoProcessingStatus();
            } catch (err) {
                els.saveStatus.textContent = "저장 실패: " + (err.message || String(err));
                els.saveStatus.className = "settings-save-status error";
            } finally {
                this._settingsSavePending = false;
                this._syncNightButton();
                els.audioRetention.disabled = !this._settingsData ||
                    typeof this._settingsData.lifecycle_audio_retention_enabled !== "boolean";
                this._syncSaveAvailability();
                els.saveBtn.textContent = "변경사항 저장";
            }
        };

        GeneralSettingsPanel.prototype._loadAutoProcessingStatus = async function () {
            var els = this._els;
            if (!els.autoProcessingStatus) return;
            try {
                var data = await App.apiRequest("/auto-processing/status");
                this._renderAutoProcessingStatus(data);
            } catch (err) {
                els.autoProcessingStatus.textContent = "상태 조회 실패";
                this._syncNightButton();
            }
        };

        GeneralSettingsPanel.prototype._renderAutoProcessingStatus = function (data) {
            var els = this._els;
            if (!els.autoProcessingStatus) return;

            var parts = [];
            if (data.processing) {
                parts.push("처리 중");
            } else if (data.enabled) {
                parts.push("대기 중");
            } else {
                parts.push("꺼짐");
            }

            if (data.next_run_at && data.enabled) {
                var next = new Date(data.next_run_at);
                if (!isNaN(next.getTime())) {
                    parts.push("다음 " + next.toLocaleString());
                }
            }

            if (data.max_items_per_run !== undefined && data.max_items_per_run !== null) {
                if (data.max_items_per_run === 0) {
                    parts.push("1회 제한 없음");
                } else {
                    parts.push("1회 상한 " + data.max_items_per_run + "건");
                }
            }

            if (data.last_result) {
                var result = data.last_result;
                var matched = result.matched || 0;
                var queued = result.queued || 0;
                var summarized = result.summarized || 0;
                var skipped = result.skipped || 0;
                var skippedByLimit = result.skipped_by_limit || 0;
                var otherSkipped = Math.max(0, skipped - skippedByLimit);
                parts.push("최근 대상 " + matched + "건");
                parts.push("큐 등록 " + queued + "건");
                if (summarized > 0) {
                    parts.push("요약 완료 " + summarized + "건");
                }
                if (skippedByLimit > 0) {
                    parts.push("상한 보류 " + skippedByLimit + "건");
                }
                Object.entries(result.skipped_reasons || {}).forEach(function (entry) {
                    parts.push(entry[0] + " " + entry[1] + "건");
                    otherSkipped -= entry[1];
                });
                if (otherSkipped > 0) parts.push("기타 보류 " + otherSkipped + "건");
                if ((result.failed || 0) > 0) {
                    parts.push("등록/처리 실패 " + result.failed + "건");
                }
            } else if (data.last_error) {
                parts.push("최근 실패");
            }

            els.autoProcessingStatus.textContent = parts.join(" · ");
            this._nightProcessing = !!data.processing;
            this._syncNightButton();
        };

        GeneralSettingsPanel.prototype._nightSettings = function () {
            var e = this._els;
            return {
                auto_processing_enabled: e.autoProcessingEnabled.checked,
                auto_processing_run_at: e.autoProcessingRunAt.value,
                auto_processing_stop_at: e.autoProcessingStopAt.value,
                auto_processing_recent_hours: e.autoProcessingRecentHours.valueAsNumber,
                auto_processing_max_items_per_run: e.autoProcessingMaxItems.valueAsNumber,
                auto_processing_action: e.autoProcessingAction.value,
                auto_processing_run_on_startup_if_missed: e.autoProcessingRunOnStartup.checked,
            };
        };
        GeneralSettingsPanel.prototype._nightChanged = function () {
            if (!this._settingsData) return false;
            return Object.entries(this._nightSettings()).some(([key, value]) => this._settingsData[key] !== value);
        };
        GeneralSettingsPanel.prototype._syncNightButton = function () {
            var e = this._els;
            if (!e.autoProcessingRunNow) return;
            var busy = this._nightRequestPending || this._nightProcessing;
            e.autoProcessingRunNow.disabled = !!busy || this._settingsSavePending || !this._settingsData;
            e.autoProcessingRunNow.textContent = busy ? "실행 중…" : this._nightChanged() ? "저장 후 실행" : "지금 실행";
            var limit = e.autoProcessingMaxItems.valueAsNumber;
            var hours = e.autoProcessingRecentHours.valueAsNumber;
            e.autoProcessingPreview.textContent = Number.isInteger(limit) && Number.isInteger(hours)
                ? "최근 " + hours + "시간 · " + (limit === 0 ? "건수 제한 없음" : "최대 " + limit + "건") +
                    " · " + e.autoProcessingAction.selectedOptions[0].textContent
                : "대상 기간과 건수를 입력해 주세요.";
        };

        GeneralSettingsPanel.prototype._runAutoProcessingNow = async function () {
            var els = this._els;
            if (!this._settingsData || this._nightRequestPending || this._nightProcessing || this._settingsSavePending) return;
            var fields = [els.autoProcessingRecentHours, els.autoProcessingMaxItems, els.autoProcessingRunAt, els.autoProcessingStopAt];
            var invalid = fields.find(function (input) { return !input.value || !input.checkValidity(); });
            if (invalid) {
                els.autoProcessingStatus.textContent = "대상 기간·시간과 처리 상한을 확인해 주세요.";
                invalid.focus();
                return;
            }
            var options = this._nightSettings();
            var changes = Object.fromEntries(Object.entries(options).filter(([key, value]) => this._settingsData[key] !== value));
            this._nightRequestPending = true;
            this._syncNightButton();
            this._syncSaveAvailability();
            if (els.autoProcessingStatus) {
                els.autoProcessingStatus.textContent = "처리 중";
            }
            try {
                if (Object.keys(changes).length) {
                    await App.apiRequest("/settings", {
                        method: "PUT", headers: {"Content-Type": "application/json"}, body: JSON.stringify(changes)
                    });
                    Object.assign(this._settingsData, changes);
                    this._setDirty(this._otherDirty);
                }
                var data = await App.apiRequest("/auto-processing/run-now", {
                    method: "POST",
                    headers: {"Content-Type": "application/json"},
                    body: JSON.stringify(Object.fromEntries(Object.entries(options).map(([key, value]) =>
                        [key.slice("auto_processing_".length), value]))),
                });
                var result = data.result || {};
                if (els.autoProcessingStatus) {
                    var parts = [
                        "요청 처리 결과",
                        "대상 " + (result.matched || 0) + "건",
                        "전사 큐 등록 " + (result.queued || 0) + "건 (대기 중)",
                    ];
                    if ((result.summarized || 0) > 0) {
                        parts.push("요약 완료 " + result.summarized + "건");
                    }
                    if ((result.skipped_by_limit || 0) > 0) {
                        parts.push("상한 보류 " + result.skipped_by_limit + "건");
                    }
                    var otherSkipped = Math.max(
                        0,
                        (result.skipped || 0) - (result.skipped_by_limit || 0)
                    );
                    if (otherSkipped > 0) {
                        parts.push("기타 보류 " + otherSkipped + "건");
                    }
                    if ((result.failed || 0) > 0) {
                        parts.push("등록/처리 실패 " + result.failed + "건");
                    }
                    els.autoProcessingStatus.textContent = parts.join(" · ");
                }
                await this._loadAutoProcessingStatus();
            } catch (err) {
                if (els.autoProcessingStatus) {
                    els.autoProcessingStatus.textContent = "실행 실패: " + (err.message || err);
                }
            } finally {
                this._nightRequestPending = false;
                this._syncSaveAvailability();
                this._syncNightButton();
            }
        };

        GeneralSettingsPanel.prototype.isDirty = function () {
            return this._dirty;
        };

        GeneralSettingsPanel.prototype.destroy = function () {
            this._listeners.forEach(function (e) {
                e.el.removeEventListener(e.type, e.fn);
            });
            this._listeners = [];
            clearTimeout(this._focusTimer);
            this._focusTimer = null;
            if (this._els.openAIKeyInput) {
                this._els.openAIKeyInput.value = "";
            }
            // STT 폴링 타이머 정리 (메모리 누수 방지)
            if (this._sttPollTimers) {
                this._sttPollTimers.forEach(function (t) { clearInterval(t); });
                this._sttPollTimers = [];
            }
            this._sttDownloadingId = null;
        };

        // =================================================================
        // === STT 모델 관리 메서드 (Phase 6) ===
        // =================================================================

        /**
         * STT 모델 목록을 API에서 가져와 카드로 렌더링한다.
         * 폴링 루프에서도 호출되며, 실패 시 에러 배너 + 컨테이너에 에러 표시.
         */
        GeneralSettingsPanel.prototype._loadSttModels = async function () {
            var self = this;
            if (!self._els || !self._els.sttModels) return;
            try {
                var data = await App.apiRequest("/stt-models");
                self._renderSttModels((data && data.models) || []);
            } catch (err) {
                // API 미구현 상태(404)에서도 전체 설정 페이지가 무너지지 않도록 graceful degradation
                var msg = (err && err.message) ? err.message : String(err);
                self._els.sttModels.innerHTML = "";
                var errDiv = document.createElement("div");
                errDiv.className = "stt-models-error";
                errDiv.textContent = "STT 모델 목록을 불러오지 못했어요: " + msg;
                self._els.sttModels.appendChild(errDiv);
                // 재시도 버튼
                var retryBtn = document.createElement("button");
                retryBtn.type = "button";
                retryBtn.className = "stt-action-btn";
                retryBtn.textContent = "다시 시도";
                retryBtn.setAttribute("aria-label", "STT 모델 목록 다시 불러오기");
                retryBtn.addEventListener("click", function () { self._loadSttModels(); });
                self._els.sttModels.appendChild(retryBtn);
            }
        };

        /**
         * 모델 배열을 카드 UI로 렌더링한다.
         * 각 카드: 헤더(이름+배지), 설명, 메트릭, 액션(다운로드/활성화/진행률).
         * @param {Array} models /api/stt-models 응답의 models 배열
         */
        GeneralSettingsPanel.prototype._renderSttModels = function (models) {
            var self = this;
            var container = self._els.sttModels;
            container.innerHTML = "";

            if (!models || models.length === 0) {
                var empty = document.createElement("div");
                empty.className = "stt-models-empty";
                empty.textContent = "사용할 수 있는 STT 모델이 없어요.";
                container.appendChild(empty);
                return;
            }

            // 다운로드 중인 모델이 있는지 스캔 (다른 카드의 다운로드 버튼 비활성화용)
            var downloadingId = null;
            models.forEach(function (m) {
                if (m.status === "downloading" || m.status === "quantizing") {
                    downloadingId = m.id;
                }
            });
            self._sttDownloadingId = downloadingId;

            models.forEach(function (m) {
                var card = document.createElement("div");
                card.className = "stt-model-card";
                if (m.is_active) card.classList.add("active");
                if (m.is_recommended) card.classList.add("recommended");

                // 헤더: 이름 + 배지 (추천/활성)
                var header = document.createElement("div");
                header.className = "stt-model-header";

                var name = document.createElement("div");
                name.className = "stt-model-name";
                name.textContent = m.label || m.id;
                header.appendChild(name);

                // (?) 도움말 — description을 한 줄 요약으로 표시
                if (m.description) {
                    var help = document.createElement("span");
                    help.className = "setting-help";
                    help.tabIndex = 0;
                    help.setAttribute("role", "button");
                    help.setAttribute("aria-label", (m.label || m.id) + " 모델 설명 보기");
                    help.setAttribute("data-tooltip", m.description);
                    help.textContent = "?";
                    header.appendChild(help);
                }

                if (m.is_recommended) {
                    var rec = document.createElement("span");
                    rec.className = "stt-model-badge recommended";
                    rec.textContent = "추천";
                    header.appendChild(rec);
                }
                if (m.is_active) {
                    var act = document.createElement("span");
                    act.className = "stt-model-badge active";
                    act.textContent = "활성";
                    header.appendChild(act);
                }

                // 설명 (카드 본문) — 헤더 (?) 와 동일 내용을 더 자세히 노출
                var desc = document.createElement("div");
                desc.className = "stt-model-desc";
                desc.textContent = m.description || "";

                // 메트릭: CER / WER / 크기 / 메모리 (XSS 방지: textContent 기반 조립)
                // 각 라벨에 비개발자용 1줄 설명 툴팁 첨부
                var metrics = document.createElement("div");
                metrics.className = "stt-model-metrics";
                var metricPairs = [
                    {
                        label: "CER",
                        value: (m.cer_percent != null ? m.cer_percent + "%" : "-"),
                        tooltip: "글자 오류율 — 100글자 중 몇 글자가 틀렸는지. 낮을수록 정확합니다.",
                    },
                    {
                        label: "WER",
                        value: (m.wer_percent != null ? m.wer_percent + "%" : "-"),
                        tooltip: "단어 오류율 — 100단어 중 몇 단어가 틀렸는지. 낮을수록 정확합니다.",
                    },
                    {
                        label: "크기",
                        value: (m.expected_size_mb != null ? m.expected_size_mb + "MB" : "-"),
                        tooltip: "디스크에 저장되는 모델 파일 크기입니다.",
                    },
                    {
                        label: "RAM",
                        value: (m.memory_gb != null ? m.memory_gb + "GB" : "-"),
                        tooltip: "전사 실행 중 사용하는 메모리 사용량입니다. 16GB 맥북에서 다른 앱과 함께 쓸 때 참고하세요.",
                    },
                ];
                metricPairs.forEach(function (pair) {
                    var span = document.createElement("span");
                    span.className = "metric";
                    span.setAttribute("data-tooltip", pair.tooltip);
                    var strong = document.createElement("strong");
                    strong.textContent = pair.label;
                    span.appendChild(strong);
                    span.appendChild(document.createTextNode(" " + pair.value));
                    metrics.appendChild(span);
                });

                // 액션 영역
                var actions = document.createElement("div");
                actions.className = "stt-model-actions";

                if (m.status === "not_downloaded" || m.status === "error") {
                    var dlBtn = document.createElement("button");
                    dlBtn.type = "button";
                    dlBtn.className = "stt-action-btn download";
                    dlBtn.textContent = m.status === "error" ? "다시 다운로드" : "다운로드";
                    dlBtn.setAttribute("aria-label", (m.label || m.id) + " 모델 다운로드");
                    // 다른 모델이 다운로드 중이면 비활성화
                    if (downloadingId && downloadingId !== m.id) {
                        dlBtn.disabled = true;
                        dlBtn.title = "다른 모델을 다운로드 중이에요";
                    }
                    dlBtn.addEventListener("click", function () {
                        self._downloadModel(m.id);
                    });
                    actions.appendChild(dlBtn);
                } else if (m.status === "downloading" || m.status === "quantizing") {
                    var progress = document.createElement("div");
                    progress.className = "stt-model-progress";
                    var pct = (m.download_progress && typeof m.download_progress.progress_percent === "number")
                        ? m.download_progress.progress_percent
                        : (typeof m.download_progress === "number" ? m.download_progress : 0);
                    var stepLabel = m.status === "downloading" ? "다운로드 중" : "양자화 중";
                    var pText = document.createElement("div");
                    pText.className = "progress-text";
                    pText.textContent = stepLabel + " " + pct + "%";
                    var pBar = document.createElement("div");
                    pBar.className = "progress-bar";
                    pBar.setAttribute("role", "progressbar");
                    pBar.setAttribute("aria-valuenow", String(pct));
                    pBar.setAttribute("aria-valuemin", "0");
                    pBar.setAttribute("aria-valuemax", "100");
                    var pFill = document.createElement("div");
                    pFill.className = "progress-fill";
                    pFill.style.width = pct + "%";
                    pBar.appendChild(pFill);
                    progress.appendChild(pText);
                    progress.appendChild(pBar);
                    actions.appendChild(progress);
                } else if (m.status === "ready" && !m.is_active) {
                    var actBtn = document.createElement("button");
                    actBtn.type = "button";
                    actBtn.className = "stt-action-btn activate";
                    actBtn.textContent = "활성화";
                    actBtn.setAttribute("aria-label", (m.label || m.id) + " 모델 활성화");
                    actBtn.addEventListener("click", function () {
                        self._activateModel(m.id);
                    });
                    actions.appendChild(actBtn);
                } else if (m.is_active) {
                    // 이미 활성 — 별도 버튼 없음 (헤더 배지로 표시)
                    var activeLabel = document.createElement("span");
                    activeLabel.className = "stt-active-label";
                    activeLabel.textContent = "현재 사용 중";
                    actions.appendChild(activeLabel);
                }

                card.appendChild(header);
                card.appendChild(desc);
                card.appendChild(metrics);
                card.appendChild(actions);

                // 수동 다운로드 펼침 섹션 — 네트워크 이슈로 자동 다운로드가 안 되는 사용자용
                // 다운로드 중이거나 이미 ready 상태가 아닐 때만 노출
                if (m.status === "not_downloaded" || m.status === "error") {
                    var manualSection = self._buildManualDownloadSection(m);
                    if (manualSection) {
                        card.appendChild(manualSection);
                    }
                }

                // 에러 메시지 (있으면 카드 하단에)
                if (m.error_message) {
                    var errEl = document.createElement("div");
                    errEl.className = "stt-model-error";
                    errEl.setAttribute("role", "alert");
                    errEl.textContent = "오류: " + m.error_message;
                    card.appendChild(errEl);
                }

                container.appendChild(card);
            });
        };

        /**
         * 수동 다운로드 펼침 섹션을 생성한다.
         * HF 직접 URL 목록 + 복사 버튼 + 폴더 경로 입력 + 가져오기 버튼.
         * needs_quantization=True 모델은 supported=false 로 안내만 표시.
         * @param {Object} m 모델 정보
         * @returns {HTMLElement|null}
         */
        GeneralSettingsPanel.prototype._buildManualDownloadSection = function (m) {
            var self = this;
            var details = document.createElement("details");
            details.className = "stt-manual-download";

            var summary = document.createElement("summary");
            summary.textContent = "브라우저로 직접 받기";
            details.appendChild(summary);

            var body = document.createElement("div");
            body.className = "stt-manual-body";
            body.innerHTML = '<div class="stt-manual-loading">정보 불러오는 중…</div>';
            details.appendChild(body);

            // details가 열릴 때 처음 한 번만 데이터 로드 (lazy)
            var loaded = false;
            details.addEventListener("toggle", function () {
                if (!details.open || loaded) return;
                loaded = true;
                self._loadManualDownloadInfo(m.id, body);
            });

            return details;
        };

        /**
         * /api/stt-models/{id}/manual-download-info 를 호출해 UI 에 렌더링한다.
         * @param {string} modelId
         * @param {HTMLElement} bodyEl 렌더 대상 컨테이너
         */
        GeneralSettingsPanel.prototype._loadManualDownloadInfo = async function (
            modelId,
            bodyEl
        ) {
            var self = this;
            try {
                var info = await App.apiRequest(
                    "/stt-models/" + encodeURIComponent(modelId) + "/manual-download-info"
                );
                bodyEl.innerHTML = "";

                if (!info.supported) {
                    var msg = document.createElement("p");
                    msg.className = "stt-manual-unsupported";
                    msg.textContent = info.instructions || "이 모델은 수동 다운로드를 지원하지 않아요.";
                    bodyEl.appendChild(msg);
                    return;
                }

                // 옵션 1: 앱이 URL 로 대신 받기 (가장 간단한 경로)
                // huggingface_hub 를 건너뛰고 urllib 스트리밍으로 HF 직접 URL 다운로드.
                // 기업 프록시·SSL MITM·ISP 필터 환경에서 자주 성공한다.
                var directGroup = document.createElement("div");
                directGroup.className = "stt-direct-download-group";

                var directTitle = document.createElement("div");
                directTitle.className = "stt-direct-title";
                directTitle.textContent = "옵션 1 · 앱이 URL 로 대신 받기 (추천)";
                directGroup.appendChild(directTitle);

                var directDesc = document.createElement("p");
                directDesc.className = "stt-direct-desc";
                directDesc.textContent =
                    "앱이 HuggingFace 직접 URL로 파일을 받아 자동으로 배치해요. " +
                    "브라우저 왕복이나 폴더 경로 입력 없이 한 번 클릭으로 끝나요.";
                directGroup.appendChild(directDesc);

                var directBtn = document.createElement("button");
                directBtn.type = "button";
                directBtn.className = "stt-action-btn download";
                directBtn.textContent = "앱이 URL로 받기";
                directBtn.addEventListener("click", function () {
                    self._downloadModelDirect(modelId);
                });
                directGroup.appendChild(directBtn);

                bodyEl.appendChild(directGroup);

                // 옵션 2: 브라우저로 직접 받아서 폴더 가져오기
                var manualTitle = document.createElement("div");
                manualTitle.className = "stt-direct-title";
                manualTitle.style.marginTop = "18px";
                manualTitle.textContent = "옵션 2 · 브라우저로 직접 받기";
                bodyEl.appendChild(manualTitle);

                // 안내 문구
                var help = document.createElement("p");
                help.className = "stt-manual-instructions";
                help.style.whiteSpace = "pre-line";
                help.textContent = info.instructions;
                bodyEl.appendChild(help);

                // URL 목록
                var urlList = document.createElement("ul");
                urlList.className = "stt-manual-urls";
                info.files.forEach(function (f) {
                    var li = document.createElement("li");

                    var nameSpan = document.createElement("code");
                    nameSpan.className = "stt-manual-file-name";
                    nameSpan.textContent = f.name;
                    li.appendChild(nameSpan);

                    var link = document.createElement("a");
                    link.href = f.url;
                    link.target = "_blank";
                    link.rel = "noopener noreferrer";
                    link.className = "stt-manual-link";
                    link.textContent = "브라우저로 열기 ↗";
                    li.appendChild(link);

                    var copyBtn = document.createElement("button");
                    copyBtn.type = "button";
                    copyBtn.className = "btn-icon";
                    copyBtn.textContent = "URL 복사";
                    copyBtn.addEventListener("click", function () {
                        navigator.clipboard.writeText(f.url).then(function () {
                            copyBtn.textContent = "복사됨 ✓";
                            setTimeout(function () {
                                copyBtn.textContent = "URL 복사";
                            }, 1500);
                        });
                    });
                    li.appendChild(copyBtn);

                    urlList.appendChild(li);
                });
                bodyEl.appendChild(urlList);

                // 타겟 디렉토리 표시
                var targetInfo = document.createElement("div");
                targetInfo.className = "stt-manual-target";
                targetInfo.innerHTML =
                    '<strong>복사될 위치:</strong> <code>' +
                    App.escapeHtml(info.target_directory) +
                    "</code>";
                bodyEl.appendChild(targetInfo);

                // 폴더 경로 입력 + 가져오기 버튼
                var importGroup = document.createElement("div");
                importGroup.className = "stt-manual-import-group";

                var label = document.createElement("label");
                label.className = "stt-manual-label";
                label.textContent = "다운로드한 폴더 경로";
                importGroup.appendChild(label);

                var pathInput = document.createElement("input");
                pathInput.type = "text";
                pathInput.className = "stt-manual-path-input";
                pathInput.placeholder = "예: /Users/yourname/Downloads/" + modelId;
                importGroup.appendChild(pathInput);

                var importBtn = document.createElement("button");
                importBtn.type = "button";
                importBtn.className = "stt-action-btn activate";
                importBtn.textContent = "가져오기";
                importBtn.addEventListener("click", function () {
                    self._importManualModel(modelId, pathInput.value, bodyEl);
                });
                importGroup.appendChild(importBtn);

                bodyEl.appendChild(importGroup);
            } catch (err) {
                bodyEl.innerHTML = "";
                var errEl = document.createElement("div");
                errEl.className = "stt-manual-error";
                errEl.textContent = "정보를 불러오지 못했어요: " + (err.message || err);
                bodyEl.appendChild(errEl);
            }
        };

        /**
         * 수동 가져오기 엔드포인트 호출.
         * @param {string} modelId
         * @param {string} sourceDir 사용자 폴더 경로
         * @param {HTMLElement} bodyEl 결과 표시 컨테이너
         */
        GeneralSettingsPanel.prototype._importManualModel = async function (
            modelId,
            sourceDir,
            bodyEl
        ) {
            var self = this;
            sourceDir = (sourceDir || "").trim();
            if (!sourceDir) {
                self._showSttStatus("폴더 경로를 입력해 주세요.", "error");
                return;
            }

            self._showSttStatus("가져오는 중…", "info");
            try {
                var resp = await fetch(
                    "/api/stt-models/" + encodeURIComponent(modelId) + "/import-manual",
                    {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ source_dir: sourceDir }),
                    }
                );
                if (!resp.ok) {
                    var errData = await resp.json().catch(function () { return {}; });
                    throw new Error(errData.detail || "HTTP " + resp.status);
                }
                var data = await resp.json();
                self._showSttStatus(data.message || "가져오기 완료", "success");
                // 모델 목록 리로드 → 상태가 ready 로 바뀌어 '활성화' 버튼 노출됨
                self._loadSttModels();
            } catch (err) {
                self._showSttStatus(
                    "가져오기 실패: " + (err.message || String(err)),
                    "error"
                );
            }
        };

        /**
         * 인라인 상태 메시지를 표시한다 (토스트 대체).
         * @param {string} msg 표시할 메시지
         * @param {string} kind "info" | "success" | "error"
         */
        GeneralSettingsPanel.prototype._showSttStatus = function (msg, kind) {
            var el = this._els && this._els.sttStatus;
            if (!el) return;
            el.textContent = msg;
            el.className = "stt-models-status " + (kind || "info");
            // success/info는 3초 후 자동 숨김, error는 유지
            if (kind !== "error") {
                var self = this;
                setTimeout(function () {
                    if (self._els && self._els.sttStatus && self._els.sttStatus.textContent === msg) {
                        self._els.sttStatus.textContent = "";
                        self._els.sttStatus.className = "stt-models-status";
                    }
                }, 3000);
            }
        };

        /**
         * 특정 모델 다운로드를 시작하고, 3초 간격으로 상태를 폴링한다.
         * ready 또는 error 상태가 되면 폴링을 중지한다.
         * @param {string} modelId 모델 id
         */
        /**
         * HF 직접 URL 로 다운로드한다 (huggingface_hub 건너뜀).
         * 수동 다운로드 섹션의 "앱이 URL로 받기" 버튼에서 호출한다.
         * @param {string} modelId 모델 id
         */
        GeneralSettingsPanel.prototype._downloadModelDirect = function (modelId) {
            return this._downloadModel(modelId, { direct: true });
        };

        GeneralSettingsPanel.prototype._downloadModel = async function (modelId, opts) {
            var self = this;
            opts = opts || {};
            var direct = opts.direct === true;
            var endpoint = direct
                ? "/stt-models/" + modelId + "/download-direct"
                : "/stt-models/" + modelId + "/download";
            var startMsg = direct
                ? "URL 로 직접 다운로드를 시작해요…"
                : "다운로드를 시작합니다…";
            try {
                self._showSttStatus(startMsg, "info");
                await App.apiPost(endpoint, {});
                // 즉시 한 번 새로고침하여 진행률 바가 바로 표시되도록 함
                await self._loadSttModels();

                // 3초 간격 폴링 시작
                var pollTimer = setInterval(async function () {
                    try {
                        var data = await App.apiRequest("/stt-models");
                        self._renderSttModels((data && data.models) || []);
                        // 해당 모델의 현재 상태 확인
                        var target = null;
                        (data.models || []).forEach(function (m) {
                            if (m.id === modelId) target = m;
                        });
                        if (!target) {
                            clearInterval(pollTimer);
                            return;
                        }
                        if (target.status === "ready") {
                            clearInterval(pollTimer);
                            self._showSttStatus("다운로드 완료: " + (target.label || modelId), "success");
                        } else if (target.status === "error" || target.error_message) {
                            clearInterval(pollTimer);
                            self._showSttStatus(
                                "다운로드 실패: " + (target.error_message || "알 수 없는 오류"),
                                "error"
                            );
                        }
                    } catch (pollErr) {
                        // 폴링 중 네트워크 일시 오류는 그냥 다음 주기로 넘김
                    }
                }, 3000);
                self._sttPollTimers.push(pollTimer);
            } catch (err) {
                var msg = (err && err.message) ? err.message : String(err);
                self._showSttStatus("다운로드 시작 실패: " + msg, "error");
            }
        };

        /**
         * 특정 모델을 활성화한다. 성공 시 즉시 목록을 새로고침한다.
         * @param {string} modelId 모델 id
         */
        GeneralSettingsPanel.prototype._activateModel = async function (modelId) {
            var self = this;
            try {
                var resp = await App.apiPost("/stt-models/" + modelId + "/activate", {});
                await self._loadSttModels();
                await self._loadTranscriptionModels(true);
                var msg = (resp && resp.message)
                    ? resp.message
                    : "활성 모델이 변경되었어요. 다음 전사부터 적용돼요.";
                self._showSttStatus(msg, "success");
            } catch (err) {
                var m = (err && err.message) ? err.message : String(err);
                self._showSttStatus("활성화 실패: " + m, "error");
            }
        };


        // =================================================================
        // === PromptsSettingsPanel — 3개 프롬프트 편집 (보정/요약/채팅) ===
        // =================================================================

        /**
         * 프롬프트 편집 패널.
         * Segmented control 로 3개 프롬프트 탭 전환, textarea + 변경 감지 dot +
         * 글자수 카운터 + 저장/되돌리기 버튼 구성.
         * @param {HTMLElement} host
         * @constructor
         */
        function PromptsSettingsPanel(host) {
            var self = this;
            self._host = host;
            self._els = {};
            self._listeners = [];
            // 프롬프트 3종 현재 저장된 값
            self._initial = { corrector: "", summarizer: "", chat: "" };
            // 현재 편집 값 (dirty 비교용)
            self._current = { corrector: "", summarizer: "", chat: "" };
            // 현재 활성 탭
            self._activeKind = "corrector";
            // 기본값 (reset 버튼용)
            self._defaults = null;
            // 키보드 핸들러 (destroy에서 해제)
            self._keydownHandler = null;
            self._render();
            self._bind();
            self._load();
        }

        PromptsSettingsPanel.prototype._LABELS = {
            corrector: {
                title: "보정 프롬프트",
                desc: "STT 결과의 오타·문법·오인식을 교정할 때 사용해요. '[번호]' 출력 포맷 지시를 반드시 포함해야 해요.",
            },
            summarizer: {
                title: "요약 프롬프트",
                desc: "회의 전사문을 마크다운 회의록으로 요약할 때 사용해요.",
            },
            chat: {
                title: "채팅 프롬프트",
                desc: "회의록을 검색해 답변하는 채팅에 사용해요.",
            },
        };

        PromptsSettingsPanel.prototype._render = function () {
            this._host.innerHTML = [
                '<div class="settings-content prompts-panel">',
                '  <div class="prompt-subtabs" role="tablist" aria-label="프롬프트 종류">',
                '    <button type="button" class="prompt-subtab active" data-kind="corrector" role="tab" aria-selected="true">보정</button>',
                '    <button type="button" class="prompt-subtab" data-kind="summarizer" role="tab" aria-selected="false">요약</button>',
                '    <button type="button" class="prompt-subtab" data-kind="chat" role="tab" aria-selected="false">채팅</button>',
                '  </div>',
                '  <section class="settings-section prompt-editor-card">',
                '    <div class="prompt-editor-header">',
                '      <div>',
                '        <h3 class="settings-section-title" id="promptTitle">보정 프롬프트</h3>',
                '        <p class="prompt-editor-desc" id="promptDesc"></p>',
                '      </div>',
                '      <span class="prompt-dirty-indicator" id="promptDirtyDot" aria-live="polite"></span>',
                '    </div>',
                '    <textarea class="prompt-textarea" id="promptTextarea" spellcheck="false" aria-labelledby="promptTitle"></textarea>',
                '    <div class="prompt-meta">',
                '      <span id="promptCounter">0 / 8,000자</span>',
                '      <span id="promptSaveStatus" class="settings-save-status"></span>',
                '    </div>',
                '  </section>',
                '  <div class="settings-actions prompt-actions">',
                '    <button type="button" class="btn-text-destructive" id="promptResetBtn">기본값으로 되돌리기</button>',
                '    <div class="prompt-actions-right">',
                '      <button type="button" class="btn-secondary" id="promptRevertBtn" disabled>되돌리기</button>',
                '      <button type="button" class="settings-save-btn" id="promptSaveBtn" disabled>저장</button>',
                '    </div>',
                '  </div>',
                '</div>',
            ].join("\n");

            this._els = {
                subtabs: this._host.querySelectorAll(".prompt-subtab"),
                title: document.getElementById("promptTitle"),
                desc: document.getElementById("promptDesc"),
                textarea: document.getElementById("promptTextarea"),
                counter: document.getElementById("promptCounter"),
                dirtyDot: document.getElementById("promptDirtyDot"),
                saveStatus: document.getElementById("promptSaveStatus"),
                saveBtn: document.getElementById("promptSaveBtn"),
                revertBtn: document.getElementById("promptRevertBtn"),
                resetBtn: document.getElementById("promptResetBtn"),
            };
        };

        PromptsSettingsPanel.prototype._bind = function () {
            var self = this;
            var els = self._els;

            // 서브탭 클릭
            Array.prototype.forEach.call(els.subtabs, function (btn) {
                var onClick = function () {
                    self._switchKind(btn.getAttribute("data-kind"));
                };
                btn.addEventListener("click", onClick);
                self._listeners.push({ el: btn, type: "click", fn: onClick });
            });

            // textarea 입력
            var onInput = function () {
                self._current[self._activeKind] = els.textarea.value;
                self._updateMeta();
            };
            els.textarea.addEventListener("input", onInput);
            self._listeners.push({ el: els.textarea, type: "input", fn: onInput });

            // 저장 버튼
            var onSave = function () {
                self._save();
            };
            els.saveBtn.addEventListener("click", onSave);
            self._listeners.push({ el: els.saveBtn, type: "click", fn: onSave });

            // 되돌리기 (편집 되돌림)
            var onRevert = function () {
                self._current[self._activeKind] = self._initial[self._activeKind];
                els.textarea.value = self._initial[self._activeKind];
                self._updateMeta();
            };
            els.revertBtn.addEventListener("click", onRevert);
            self._listeners.push({ el: els.revertBtn, type: "click", fn: onRevert });

            // 기본값으로 되돌리기
            var onReset = function () {
                self._resetCurrent();
            };
            els.resetBtn.addEventListener("click", onReset);
            self._listeners.push({ el: els.resetBtn, type: "click", fn: onReset });

            // Cmd+S / Ctrl+S 단축키
            self._keydownHandler = function (e) {
                if ((e.metaKey || e.ctrlKey) && e.key === "s") {
                    if (self.isDirty()) {
                        e.preventDefault();
                        self._save();
                    }
                }
            };
            document.addEventListener("keydown", self._keydownHandler);
        };

        PromptsSettingsPanel.prototype._load = async function () {
            var self = this;
            try {
                var data = await App.apiRequest("/prompts");
                var p = data.prompts || data;
                self._initial.corrector = p.corrector.system_prompt;
                self._initial.summarizer = p.summarizer.system_prompt;
                self._initial.chat = p.chat.system_prompt;
                self._current = {
                    corrector: self._initial.corrector,
                    summarizer: self._initial.summarizer,
                    chat: self._initial.chat,
                };
                self._showKind(self._activeKind);
            } catch (err) {
                errorBanner.show("프롬프트 불러오기 실패: " + (err.message || err));
            }
        };

        PromptsSettingsPanel.prototype._switchKind = function (kind) {
            if (this._activeKind === kind) return;
            this._activeKind = kind;
            // 서브탭 활성 상태 업데이트
            Array.prototype.forEach.call(this._els.subtabs, function (btn) {
                var isActive = btn.getAttribute("data-kind") === kind;
                btn.classList.toggle("active", isActive);
                btn.setAttribute("aria-selected", isActive ? "true" : "false");
            });
            this._showKind(kind);
        };

        PromptsSettingsPanel.prototype._showKind = function (kind) {
            var els = this._els;
            var label = this._LABELS[kind];
            els.title.textContent = label.title;
            els.desc.textContent = label.desc;
            els.textarea.value = this._current[kind] || "";
            this._updateMeta();
        };

        PromptsSettingsPanel.prototype._updateMeta = function () {
            var els = this._els;
            var text = els.textarea.value || "";
            var len = text.length;
            var max = 8000;
            var isOver = len > max;
            els.counter.textContent = len.toLocaleString() + " / " + max.toLocaleString() + "자";
            els.counter.classList.toggle("over-limit", isOver);

            var dirty = this._current[this._activeKind] !== this._initial[this._activeKind];
            els.dirtyDot.classList.toggle("active", dirty);
            els.dirtyDot.textContent = dirty ? "· 변경됨" : "";

            // 저장 버튼: dirty 이고 길이 제한 안 넘고 최소 길이 이상일 때만 활성
            var canSave = dirty && !isOver && len >= 20;
            els.saveBtn.disabled = !canSave;
            els.revertBtn.disabled = !dirty;
        };

        PromptsSettingsPanel.prototype._save = async function () {
            var self = this;
            var els = self._els;
            var kind = self._activeKind;

            els.saveBtn.disabled = true;
            els.saveBtn.textContent = "저장 중…";
            els.saveStatus.textContent = "";
            els.saveStatus.className = "settings-save-status";

            var body = {};
            body[kind] = { system_prompt: self._current[kind] };

            try {
                var resp = await fetch("/api/prompts", {
                    method: "PUT",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(body),
                });
                if (!resp.ok) {
                    var errData = await resp.json().catch(function () { return {}; });
                    var msg = errData.detail || "HTTP " + resp.status;
                    if (typeof msg !== "string") msg = JSON.stringify(msg);
                    throw new Error(msg);
                }
                var data = await resp.json();
                var p = data.prompts || data;
                self._initial.corrector = p.corrector.system_prompt;
                self._initial.summarizer = p.summarizer.system_prompt;
                self._initial.chat = p.chat.system_prompt;
                // 활성 탭의 current 는 유지 (사용자가 계속 편집 가능)
                self._current[kind] = self._initial[kind];
                els.textarea.value = self._initial[kind];
                self._updateMeta();

                els.saveStatus.textContent = "저장되었어요";
                els.saveStatus.className = "settings-save-status success";
                setTimeout(function () {
                    els.saveStatus.textContent = "";
                    els.saveStatus.className = "settings-save-status";
                }, 2000);
            } catch (err) {
                els.saveStatus.textContent = "저장 실패: " + (err.message || String(err));
                els.saveStatus.className = "settings-save-status error";
            } finally {
                els.saveBtn.textContent = "저장";
                self._updateMeta();
            }
        };

        PromptsSettingsPanel.prototype._resetCurrent = async function () {
            var ok = window.confirm(
                "기본 프롬프트로 되돌릴까요? 현재 저장된 프롬프트 3개(보정/요약/채팅)가 모두 기본값으로 복원돼요."
            );
            if (!ok) return;

            var self = this;
            var els = self._els;
            els.resetBtn.disabled = true;
            try {
                var resp = await fetch("/api/prompts/reset", { method: "POST" });
                if (!resp.ok) {
                    var errData = await resp.json().catch(function () { return {}; });
                    throw new Error(errData.detail || "HTTP " + resp.status);
                }
                var data = await resp.json();
                var p = data.prompts || data;
                self._initial.corrector = p.corrector.system_prompt;
                self._initial.summarizer = p.summarizer.system_prompt;
                self._initial.chat = p.chat.system_prompt;
                self._current = {
                    corrector: self._initial.corrector,
                    summarizer: self._initial.summarizer,
                    chat: self._initial.chat,
                };
                self._showKind(self._activeKind);
                els.saveStatus.textContent = "기본값으로 복원되었어요";
                els.saveStatus.className = "settings-save-status success";
                setTimeout(function () {
                    els.saveStatus.textContent = "";
                    els.saveStatus.className = "settings-save-status";
                }, 2000);
            } catch (err) {
                els.saveStatus.textContent = "복원 실패: " + (err.message || String(err));
                els.saveStatus.className = "settings-save-status error";
            } finally {
                els.resetBtn.disabled = false;
            }
        };

        PromptsSettingsPanel.prototype.isDirty = function () {
            return (
                this._current.corrector !== this._initial.corrector ||
                this._current.summarizer !== this._initial.summarizer ||
                this._current.chat !== this._initial.chat
            );
        };

        PromptsSettingsPanel.prototype.destroy = function () {
            this._listeners.forEach(function (e) {
                e.el.removeEventListener(e.type, e.fn);
            });
            this._listeners = [];
            if (this._keydownHandler) {
                document.removeEventListener("keydown", this._keydownHandler);
                this._keydownHandler = null;
            }
        };


        // =================================================================
        // === VocabularySettingsPanel — 용어집 CRUD ===
        // =================================================================

        /**
         * 용어집 관리 패널.
         * 카드 리스트 + 검색 + 인라인 편집 모달 + 기본값 복원.
         * @param {HTMLElement} host
         * @constructor
         */
        function VocabularySettingsPanel(host) {
            var self = this;
            self._host = host;
            self._els = {};
            self._listeners = [];
            self._terms = [];
            self._filterQuery = "";
            self._memoryVersion = 0;
            self._editingId = null;
            self._render();
            self._bind();
            self._load();
        }

        VocabularySettingsPanel.prototype._render = function () {
            this._host.innerHTML = [
                '<div class="settings-content vocabulary-panel">',
                '  <section class="settings-section spelling-memory growth-report" id="memoryReport" hidden aria-labelledby="memoryReportHeading">',
                '    <div class="vocab-header"><h3 class="settings-section-title" id="memoryReportHeading">회의 검수 결과</h3></div>',
                '    <div id="memoryResults" aria-live="polite"></div>',
                '  </section>',
                '  <section class="settings-section spelling-memory" id="spellingMemory" aria-labelledby="spellingTitle">',
                '    <div class="vocab-header">',
                '      <h3 class="settings-section-title" id="spellingTitle">여러 회의에서 반복된 표기</h3>',
                '      <button type="button" class="btn-icon" id="spellingRefresh">새로고침</button>',
                '    </div>',
                '    <p class="vocab-desc" id="spellingGuide"></p>',
                '    <p class="vocab-note" role="status" id="spellingStatus">표기를 확인하고 있어요.</p>',
                '    <div class="vocab-list" id="spellingList"></div>',
                '  </section>',
                '  <section class="settings-section">',
                '    <div class="vocab-header">',
                '      <div>',
                '        <h3 class="settings-section-title">고유명사 용어집</h3>',
                '        <p class="vocab-desc">STT가 자주 잘못 인식하는 이름이나 전문용어를 등록하면 보정 단계에서 자동으로 교정해요.</p>',
                '      </div>',
                '      <button type="button" class="settings-save-btn" id="vocabAddBtn">＋ 용어 추가</button>',
                '    </div>',
                '    <div class="vocab-toolbar">',
                '      <input type="text" class="vocab-search" id="vocabSearch" placeholder="용어·별칭·메모 검색" />',
                '      <span class="vocab-count" id="vocabCount">0개 항목</span>',
                '    </div>',
                '    <div class="vocab-list" id="vocabList"></div>',
                '  </section>',
                '</div>',
                '<div class="modal-overlay hidden" id="vocabModal" role="dialog" aria-modal="true" aria-labelledby="vocabModalTitle">',
                '  <div class="modal-content">',
                '    <h3 class="modal-title" id="vocabModalTitle">용어 추가</h3>',
                '    <div class="modal-field">',
                '      <label class="modal-label" for="vocabFieldTerm">정답 표기 *</label>',
                '      <input type="text" class="modal-input" id="vocabFieldTerm" maxlength="100" placeholder="예: FastAPI" />',
                '    </div>',
                '    <div class="modal-field">',
                '      <label class="modal-label" for="vocabFieldAliases">별칭 (쉼표로 구분)</label>',
                '      <input type="text" class="modal-input" id="vocabFieldAliases" placeholder="예: 패스트api, 패스트에이피아이" />',
                '      <p class="modal-hint">STT가 잘못 들을 법한 표기를 쉼표로 구분해 입력해요.</p>',
                '    </div>',
                '    <div class="modal-field">',
                '      <label class="modal-label" for="vocabFieldNote">메모 (선택)</label>',
                '      <input type="text" class="modal-input" id="vocabFieldNote" maxlength="500" placeholder="예: 디자이너 이름" />',
                '    </div>',
                '    <div class="modal-error" id="vocabModalError"></div>',
                '    <div class="modal-actions">',
                '      <button type="button" class="btn-secondary" id="vocabModalCancel">취소</button>',
                '      <button type="button" class="settings-save-btn" id="vocabModalSave">저장</button>',
                '    </div>',
                '  </div>',
                '</div>',
            ].join("\n");

            this._els = {
                addBtn: document.getElementById("vocabAddBtn"),
                memory: document.getElementById("spellingMemory"),
                report: document.getElementById("memoryReport"),
                results: document.getElementById("memoryResults"),
                guide: document.getElementById("spellingGuide"),
                status: document.getElementById("spellingStatus"),
                refresh: document.getElementById("spellingRefresh"),
                patterns: document.getElementById("spellingList"),
                search: document.getElementById("vocabSearch"),
                count: document.getElementById("vocabCount"),
                list: document.getElementById("vocabList"),
                modal: document.getElementById("vocabModal"),
                modalTitle: document.getElementById("vocabModalTitle"),
                fieldTerm: document.getElementById("vocabFieldTerm"),
                fieldAliases: document.getElementById("vocabFieldAliases"),
                fieldNote: document.getElementById("vocabFieldNote"),
                modalError: document.getElementById("vocabModalError"),
                modalSave: document.getElementById("vocabModalSave"),
                modalCancel: document.getElementById("vocabModalCancel"),
            };
        };

        VocabularySettingsPanel.prototype._bind = function () {
            var self = this;
            var els = self._els;

            var onAdd = function () { self._openModal(null); };
            els.addBtn.addEventListener("click", onAdd);
            self._listeners.push({ el: els.addBtn, type: "click", fn: onAdd });

            var refresh = function () { self._loadMemory(); };
            els.refresh.addEventListener("click", refresh);
            self._listeners.push({ el: els.refresh, type: "click", fn: refresh });

            var onSearch = function () {
                self._filterQuery = els.search.value.trim().toLowerCase();
                self._renderList();
            };
            els.search.addEventListener("input", onSearch);
            self._listeners.push({ el: els.search, type: "input", fn: onSearch });

            var onModalSave = function () { self._submitModal(); };
            els.modalSave.addEventListener("click", onModalSave);
            self._listeners.push({ el: els.modalSave, type: "click", fn: onModalSave });

            var onModalCancel = function () { self._closeModal(); };
            els.modalCancel.addEventListener("click", onModalCancel);
            self._listeners.push({ el: els.modalCancel, type: "click", fn: onModalCancel });

            // 모달 오버레이 클릭으로 닫기
            var onOverlayClick = function (e) {
                if (e.target === els.modal) self._closeModal();
            };
            els.modal.addEventListener("click", onOverlayClick);
            self._listeners.push({ el: els.modal, type: "click", fn: onOverlayClick });

            // Esc 로 모달 닫기
            self._escHandler = function (e) {
                if (e.key === "Escape" && !els.modal.classList.contains("hidden")) {
                    self._closeModal();
                }
            };
            document.addEventListener("keydown", self._escHandler);

            // 카드 버튼 이벤트 위임 (편집/삭제) — 리스트 레벨에 한 번만 부착.
            // 재렌더 시에도 동일 핸들러가 재사용되어 리스너 누수가 없다.
            var onListClick = function (e) {
                var target = e.target;
                if (!target || typeof target.getAttribute !== "function") return;
                var action = target.getAttribute("data-action");
                if (!action) return;
                var id = target.getAttribute("data-id");
                if (!id) return;
                if (action === "edit") {
                    var term = self._terms.find(function (t) { return t.id === id; });
                    if (term) self._openModal(term);
                } else if (action === "delete") {
                    self._deleteTerm(id);
                }
            };
            els.list.addEventListener("click", onListClick);
            self._listeners.push({ el: els.list, type: "click", fn: onListClick });
        };

        VocabularySettingsPanel.prototype._load = async function () {
            var self = this;
            self._loadMemory();
            try {
                var data = await App.apiRequest("/vocabulary");
                self._terms = data.terms || [];
                self._renderList();
            } catch (err) {
                errorBanner.show("용어집 불러오기 실패: " + (err.message || err));
            }
        };

        VocabularySettingsPanel.prototype._loadMemory = async function (notice, focusKey) {
            var self = this, els = self._els;
            var version = ++self._memoryVersion;
            els.refresh.disabled = true;
            try {
                var data = await App.apiRequest("/vocabulary/memory");
                if (version !== self._memoryVersion) return;
                els.memory.hidden = !data.enabled;
                els.report.hidden = !data.enabled;
                if (!data.enabled) return;
                self._loadInsights(data.items, version);
                els.guide.textContent = "승인하면 다음 교정에 참고하고 전체 회의 채팅에서 두 표기를 함께 찾아요. 서로 다른 회의 " + data.min_meetings + "건에서 원음을 듣고 확인하면 정확히 일치하는 표기를 자동으로 바꾸도록 선택할 수 있어요.";
                if (data.nightly) {
                    var n = data.nightly;
                    els.guide.textContent += " " + n.date + " 야간 복기 · 검토 대기 " + n.pending + "개 · 보류 " + n.held + "개.";
                    if (n.improved + n.regressed + n.neither) {
                        els.guide.textContent += " 원음을 확인한 문장 중 자동 적용 후에만 일치 " + n.improved +
                            "건 · 적용 전에만 일치 " + n.regressed + "건 · 둘 다 불일치 " + n.neither + "건.";
                    }
                }
                els.patterns.replaceChildren();
                var hidden = document.createElement("details");
                var summary = document.createElement("summary");
                hidden.appendChild(summary);
                var hiddenCount = 0, active = 0, reviewable = 0;
                var focused;
                data.items.forEach(function (item) {
                    var row = self._memoryRow(item, data.min_meetings);
                    if (item.status === "active") active++;
                    if (item.status === "review") reviewable++;
                    if (item.status === "dismissed") {
                        hiddenCount++;
                        hidden.appendChild(row);
                    } else {
                        els.patterns.appendChild(row);
                    }
                    if (item.key === focusKey) focused = item.status === "dismissed" ? summary : row;
                });
                if (hiddenCount) {
                    summary.textContent = "숨긴 표기 " + hiddenCount + "개";
                    els.patterns.appendChild(hidden);
                }
                els.status.textContent = (notice ? notice + " " : "") + (data.items.length
                    ? "검토 대기 " + reviewable + "개 · 교정에 사용 중 " + active + "개"
                    : "아직 반복된 표기가 없어요.");
                if (focusKey) {
                    els.refresh.disabled = false;
                    (focused || els.refresh).focus();
                }
            } catch (err) {
                if (version !== self._memoryVersion) return;
                els.patterns.replaceChildren();
                els.status.textContent = "표기를 불러오지 못했어요. " + err.message;
            } finally {
                if (version === self._memoryVersion) els.refresh.disabled = false;
            }
        };

        VocabularySettingsPanel.prototype._loadInsights = async function (items, version) {
            var self = this, root = self._els.results;
            function add(parent, type, text, cls) {
                var node = document.createElement(type);
                if (cls) node.className = cls;
                if (text) node.textContent = text;
                parent.appendChild(node);
                return node;
            }
            root.textContent = "검수한 발화를 대조하고 있어요.";
            try {
                var info = await App.apiRequest("/vocabulary/memory/insights");
                if (version !== self._memoryVersion || !root.isConnected) return;
                if (!info.enabled) { self._els.report.hidden = true; return; }
                root.replaceChildren();
                var g = info.growth;
                var guide = "같은 전사 모델로 원음을 확인한 회의 " + g.count + "건";
                if (g.count < g.required) guide += " · " + (g.required - g.count) + "건 더 쌓이면 비교할 수 있어요.";
                if (g.excluded) guide += " · 다른 모델이나 정보 부족으로 " + g.excluded + "건 제외";
                add(root, "p", guide, "vocab-desc");
                var table = add(root, "table", "", "growth-table");
                var head = add(add(table, "thead"), "tr");
                ["지표", "처음 10회", "최근 10회", "각 표본"].forEach(function (title, i) {
                    var cell = add(head, "th", title);
                    cell.scope = "col";
                    if (g.dates && (i === 1 || i === 2)) add(cell, "small", g.dates[i - 1].join(" ~ "));
                });
                var body = add(table, "tbody");
                var counts = [];
                [
                    ["terms", "전문용어 정확도", "%"],
                    ["repeat", "반복 오인식", "건"],
                    ["seconds", "회의당 검수 시간", "초"],
                    ["search", "안건 검색 성공률", "%"],
                    ["harm", "잘못된 자동 교정", "건"]
                ].forEach(function (item) {
                    var metric = g.metrics[item[0]], row = add(body, "tr");
                    add(row, "th", item[1]).scope = "row";
                    ["first", "recent"].forEach(function (key) {
                        var text = "—";
                        if (metric && metric.n) {
                            text = item[2] === "%" ? (100 * metric[key] / metric.n).toFixed(1) + "%" : metric[key] + item[2];
                        }
                        var cell = add(row, "td", text);
                        if (key === "recent" && metric && metric.n) {
                            var rate = item[2] === "%";
                            var change = (metric.recent - metric.first) * (rate ? 100 / metric.n : 1);
                            var delta = Number(change.toFixed(1));
                            var unit = rate ? "%p" : item[2];
                            add(cell, "small", change === 0 ? "변화 없음" :
                                (change > 0 ? "+" : "−") + (delta ? Math.abs(delta) + unit : "0.1" + unit + " 미만"));
                        }
                    });
                    add(row, "td", metric && metric.n ? String(metric.n) : "—");
                    var coverage = g.coverage && g.coverage[item[0]];
                    if (coverage) {
                        var unit = item[0] === "seconds" ? "문장에 시간 기록" : "건";
                        counts.push(item[1] + " · 처음 " + coverage[0] + " / 최근 " + coverage[1] + unit);
                    }
                });
                var notes = add(root, "details");
                add(notes, "summary", "표본과 계산 방법");
                add(notes, "p", "서로 겹치지 않는 두 기간에서 같은 용어별로 검수한 문장 수를 맞췄어요. 듣기 전 화면의 표기가 정답과 일치한 비율과 이전에 고친 오인식이 다시 남은 건수를 봅니다. 잘못된 자동 교정은 적용 직전 문장이 정답이었던 경우예요.");
                add(notes, "p", "검수 시간은 첫 재생부터 확정까지 화면에 머문 시간의 회의당 평균이에요. 검색은 검색 당시 최신 회의를 기준으로 같은 질문에 직접 남긴 평가를 비교해요. — 표시는 비교할 근거가 부족하다는 뜻이에요.");
                if (counts.length) {
                    add(notes, "strong", "비교 전 검수량 · 처음 " + g.reviewed[0] + "문장 / 최근 " + g.reviewed[1] + "문장");
                    var countList = add(notes, "ul");
                    counts.forEach(function (line) { add(countList, "li", line); });
                    add(notes, "p", "같은 항목의 수가 다르면 처음 기간에서는 가장 이른 기록, 최근 기간에서는 가장 늦은 기록을 씁니다. 검수량이나 난이도 차이도 결과에 영향을 줍니다.");
                }
                var comparisons = new Map();
                info.agenda.forEach(function (pair) {
                    var key = JSON.stringify([pair.before, pair.after]);
                    if (!comparisons.has(key)) comparisons.set(key, {pair: pair, kinds: new Set()});
                    comparisons.get(key).kinds.add(pair.kind);
                });
                var agendas = add(root, "details");
                add(agendas, "summary", "결정 충돌과 통합 후보 · " + comparisons.size + "건");
                if (!comparisons.size) add(agendas, "p", "비교할 안건이 아직 없어요.");
                comparisons.forEach(function (entry) {
                    var pair = entry.pair;
                    var block = add(agendas, "div", "", "memory-comparison");
                    var label = entry.kinds.has("conflict") ? "결정 충돌 확인 필요" : "같은 안건인지 검토해 주세요";
                    if (entry.kinds.size > 1) label = "같은 안건이라면 두 결정의 차이를 확인해 주세요";
                    add(block, "strong", label);
                    [pair.before, pair.after].forEach(function (event) {
                        var link = add(block, "a", event.day + " " + App.formatTime(event.start) + " · " + event.text);
                        var path = "/app/viewer/" + encodeURIComponent(event.meeting_id) + "?t=" + encodeURIComponent(event.start);
                        link.href = path;
                        link.addEventListener("click", function (e) {
                            if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
                            e.preventDefault();
                            Router.navigate(path);
                        });
                    });
                });
                var history = add(root, "details");
                add(history, "summary", "표기 변경 이력 · " + info.history.changes.length + "건");
                if (!info.history.changes.length) add(history, "p", "표기를 승인하거나 보류하면 변경 전 상태를 여기에서 복원할 수 있어요.");
                var labels = {approve: "승인", apply: "자동 적용", pause: "승인 취소", dismiss: "숨김", restore: "다시 검토",
                    review: "검토 대기", disabled: "사용 중지", dismissed: "숨김", disable: "오교정 반복으로 자동 중지", archive: "근거 소실로 정리", rollback: "이전 상태 복원"};
                var names = new Map(items.map(function (item) { return [item.key, item.alias + " → " + item.term]; }));
                info.history.changes.forEach(function (change) {
                    var row = add(history, "div", "", "memory-comparison");
                    add(row, "span", change.at.slice(0, 16).replace("T", " ") + " · " + (names.get(change.key) || "이전 표기") + " · " + labels[change.action]);
                    if (!change.restorable) return;
                    var restore = add(row, "button", "‘" + labels[change.previous] + "’ 상태로 복원", "btn-icon");
                    restore.type = "button";
                    restore.addEventListener("click", async function () {
                        restore.disabled = true;
                        try {
                            await App.apiPost("/vocabulary/memory/rollback", {change: change.id, revision: info.history.revision});
                            if (root.isConnected) self._loadMemory("선택한 표기를 복원했어요.", change.key);
                        } catch (err) {
                            restore.disabled = false;
                            add(row, "p", err.message, "vocab-note").setAttribute("role", "alert");
                        }
                    });
                });
            } catch (err) {
                if (version === self._memoryVersion) root.textContent = "검수 결과를 불러오지 못했어요. " + err.message;
            }
        };

        VocabularySettingsPanel.prototype._memoryRow = function (item, threshold) {
            var self = this;
            var row = document.createElement("div");
            row.className = "vocab-card";
            row.tabIndex = -1;
            var label = {
                review: "검토 대기", active: "교정에 사용 중", dismissed: "숨김",
                conflict: "다른 표기도 있어 사용 보류", manual: "직접 등록한 용어 우선",
                insufficient: "근거가 줄어 사용 보류", reverted: "원음 확인 후 되돌린 표기 · 사용 보류",
                disabled: "오교정 반복으로 자동 중지"
            }[item.status];
            if (item.automatic && item.status === "active") {
                label = item.scope ? "‘" + item.scope + "’가 있는 문장에서 자동 적용" : "표기와 문맥이 맞으면 자동 적용";
            }
            if (item.stale) label += " · 오래된 근거로 우선순위 낮춤";
            row.innerHTML = '<div class="vocab-card-main"><div class="vocab-term"></div>' +
                '<details><summary></summary></details></div><div class="vocab-card-actions"></div>';
            var pair = item.alias + " → " + item.term;
            row.querySelector(".vocab-term").textContent = pair;
            var details = row.querySelector("details");
            details.querySelector("summary").textContent = label + " · 원음 확인 " + item.listened + "건 · 회의 " + item.sources.length + "건 보기";
            item.sources.forEach(function (source) {
                var link = document.createElement("a");
                var path = "/app/viewer/" + encodeURIComponent(source.meeting_id) + "?t=" + encodeURIComponent(source.start);
                var time = Math.floor(source.start);
                link.href = path;
                link.textContent = source.meeting_id.replace(/^meeting_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})\d{2}.*$/, "$1.$2.$3 $4:$5") +
                    " · " + Math.floor(time / 60) + ":" + String(time % 60).padStart(2, "0") +
                    (source.listened ? " · 원음 확인함" : " · 원음 확인 전");
                link.addEventListener("click", function (event) {
                    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
                    event.preventDefault();
                    Router.navigate(path);
                });
                details.appendChild(link);
            });
            var scope;
            if (item.status === "review" && item.listened >= threshold) {
                scope = document.createElement("input");
                scope.type = "text";
                scope.maxLength = 32;
                scope.placeholder = "자동 적용할 프로젝트명 · 비우면 전체";
                scope.setAttribute("aria-label", pair + " 자동 적용 범위");
                row.querySelector(".vocab-card-main").appendChild(scope);
            }
            function action(name, title, message) {
                var button = document.createElement("button");
                button.type = "button";
                button.className = name === "approve" ? "settings-save-btn" : "btn-icon";
                button.textContent = title;
                button.setAttribute("aria-label", pair + " " + title);
                button.addEventListener("click", async function () {
                    var els = self._els;
                    els.patterns.querySelectorAll("button").forEach(function (b) { b.disabled = true; });
                    els.refresh.disabled = true;
                    var notice = message;
                    try {
                        await App.apiPost("/vocabulary/memory", {key: item.key, revision: item.revision, action: name,
                            scope: name === "apply" ? scope.value.trim() : ""});
                    } catch (err) {
                        notice = "변경하지 못했어요. " + err.message;
                    }
                    if (els.memory.isConnected) self._loadMemory(notice, item.key);
                });
                row.querySelector(".vocab-card-actions").appendChild(button);
            }
            if (item.status === "review") action("approve", "승인", "교정과 안건 검색에 반영했어요.");
            if (scope) action("apply", "자동 적용", "다음 회의부터 확인한 표기를 적용해요.");
            if (item.approved) action("pause", "승인 취소", "교정과 안건 검색에서 제외했어요.");
            else if (item.status === "dismissed") action("restore", "다시 검토", "검토 목록에 복원했어요.");
            else action("dismiss", "숨기기", "표기를 숨겼어요.");
            return row;
        };

        VocabularySettingsPanel.prototype._renderList = function () {
            var els = this._els;
            var query = this._filterQuery;
            var filtered = this._terms;
            if (query) {
                filtered = this._terms.filter(function (t) {
                    var hay = (t.term || "") + " " + (t.aliases || []).join(" ") + " " + (t.note || "");
                    return hay.toLowerCase().indexOf(query) !== -1;
                });
            }

            els.count.textContent = filtered.length.toLocaleString() + "개 항목";

            if (filtered.length === 0) {
                if (this._terms.length === 0) {
                    els.list.innerHTML = [
                        '<div class="vocab-empty">',
                        '  <div class="vocab-empty-title">아직 등록된 용어가 없어요</div>',
                        '  <div class="vocab-empty-desc">자주 잘못 인식되는 이름·전문용어를 추가하면 자동으로 교정해 드려요.</div>',
                        '</div>',
                    ].join("\n");
                } else {
                    els.list.innerHTML = '<div class="vocab-empty"><div class="vocab-empty-desc">검색 결과가 없어요.</div></div>';
                }
                return;
            }

            var self = this;
            var html = filtered.map(function (t) {
                var aliases = (t.aliases || [])
                    .map(function (a) {
                        return '<span class="vocab-chip">' + App.escapeHtml(a) + "</span>";
                    })
                    .join(" ");
                var note = t.note
                    ? '<div class="vocab-note">' + App.escapeHtml(t.note) + "</div>"
                    : "";
                return [
                    '<div class="vocab-card" data-id="' + App.escapeHtml(t.id) + '">',
                    '  <div class="vocab-card-main">',
                    '    <div class="vocab-term">' + App.escapeHtml(t.term) + "</div>",
                    aliases ? '<div class="vocab-aliases">' + aliases + "</div>" : "",
                    note,
                    "  </div>",
                    '  <div class="vocab-card-actions">',
                    '    <button type="button" class="btn-icon" data-action="edit" data-id="' + App.escapeHtml(t.id) + '" aria-label="편집">편집</button>',
                    '    <button type="button" class="btn-icon btn-icon-destructive" data-action="delete" data-id="' + App.escapeHtml(t.id) + '" aria-label="삭제">삭제</button>',
                    "  </div>",
                    "</div>",
                ].join("");
            }).join("");
            els.list.innerHTML = html;
            // 이벤트 위임은 _bind()에서 els.list에 한 번만 부착했으므로
            // 재렌더할 때 리스너를 다시 붙일 필요가 없다.
        };

        VocabularySettingsPanel.prototype._openModal = function (term) {
            var els = this._els;
            this._editingId = term ? term.id : null;
            els.modalTitle.textContent = term ? "용어 편집" : "용어 추가";
            els.fieldTerm.value = term ? term.term : "";
            els.fieldAliases.value = term && term.aliases ? term.aliases.join(", ") : "";
            els.fieldNote.value = term && term.note ? term.note : "";
            els.modalError.textContent = "";
            els.modal.classList.remove("hidden");
            setTimeout(function () { els.fieldTerm.focus(); }, 0);
        };

        VocabularySettingsPanel.prototype._closeModal = function () {
            this._els.modal.classList.add("hidden");
            this._editingId = null;
        };

        VocabularySettingsPanel.prototype._submitModal = async function () {
            var self = this;
            var els = self._els;
            var term = els.fieldTerm.value.trim();
            var aliasesRaw = els.fieldAliases.value || "";
            var aliases = aliasesRaw
                .split(",")
                .map(function (s) { return s.trim(); })
                .filter(function (s) { return s.length > 0; });
            var note = els.fieldNote.value.trim() || null;

            if (!term) {
                els.modalError.textContent = "정답 표기를 입력해 주세요.";
                return;
            }

            els.modalError.textContent = "";
            els.modalSave.disabled = true;
            els.modalSave.textContent = "저장 중…";

            try {
                var resp;
                if (self._editingId) {
                    resp = await fetch(
                        "/api/vocabulary/terms/" + encodeURIComponent(self._editingId),
                        {
                            method: "PUT",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({ term: term, aliases: aliases, note: note }),
                        }
                    );
                } else {
                    resp = await fetch("/api/vocabulary/terms", {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ term: term, aliases: aliases, note: note }),
                    });
                }
                if (!resp.ok) {
                    var errData = await resp.json().catch(function () { return {}; });
                    throw new Error(errData.detail || "HTTP " + resp.status);
                }
                self._closeModal();
                await self._load();
            } catch (err) {
                els.modalError.textContent = err.message || String(err);
            } finally {
                els.modalSave.disabled = false;
                els.modalSave.textContent = "저장";
            }
        };

        VocabularySettingsPanel.prototype._deleteTerm = async function (id) {
            var term = this._terms.find(function (t) { return t.id === id; });
            var name = term ? term.term : id;
            if (!window.confirm('"' + name + '" 용어를 삭제할까요?')) return;
            try {
                var resp = await fetch("/api/vocabulary/terms/" + encodeURIComponent(id), {
                    method: "DELETE",
                });
                if (!resp.ok && resp.status !== 204) {
                    var errData = await resp.json().catch(function () { return {}; });
                    throw new Error(errData.detail || "HTTP " + resp.status);
                }
                await this._load();
            } catch (err) {
                errorBanner.show("삭제 실패: " + (err.message || err));
            }
        };

        VocabularySettingsPanel.prototype.isDirty = function () {
            // CRUD 기반이라 뷰 레벨 dirty는 없음 (모달 편집 중에도 저장 전엔 persist 안 됨)
            return false;
        };

        VocabularySettingsPanel.prototype.destroy = function () {
            this._memoryVersion++;
            this._listeners.forEach(function (e) {
                e.el.removeEventListener(e.type, e.fn);
            });
            this._listeners = [];
            if (this._escHandler) {
                document.removeEventListener("keydown", this._escHandler);
                this._escHandler = null;
            }
        };

        return SettingsView;
    }

    window.MeetingSettingsView = {
        create: create,
    };
})();
