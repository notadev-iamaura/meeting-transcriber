# Meeting Transcriber — AI 에이전트 프로젝트 가이드

> 이 파일은 Codex, Cursor, Windsurf 등 AI 코딩 에이전트가
> 프로젝트를 이해하고 셋업/개발/디버깅할 때 참조하는 문서입니다.

## 프로젝트 요약

MacBook Air (Apple Silicon, 16GB)에서 로컬 우선으로 동작하는 한국어 회의 전사 시스템.
기본은 음성→텍스트→화자분리→AI교정→벡터검색→AI채팅까지 로컬 처리한다.
사용자가 OpenAI 전사와 외부 업로드에 명시적으로 동의한 경우에만 해당 음성을
`api.openai.com`으로 전송하며, 교정·요약·검색·채팅은 계속 로컬에서 처리한다.

---

## 셋업 가이드 (AI 에이전트용)

> **"이 프로젝트 셋업해줘"** 라고 하면 아래 순서대로 실행하세요.

### 전제 조건 확인

```bash
# 1. macOS + Apple Silicon 확인
uname -m  # arm64여야 함

# 2. 하드웨어 사양 확인 (LLM 백엔드 선택에 필요)
sysctl -n machdep.cpu.brand_string   # 칩 종류 (M1/M2/M3/M4)
echo "$(( $(sysctl -n hw.memsize) / 1073741824 ))GB"  # RAM 용량

# 3. Python 3.11+ 확인
python3 --version

# 4. Homebrew 확인
brew --version

# 5. ffmpeg 확인 (없으면: brew install ffmpeg)
ffmpeg -version

# 6. (Ollama 백엔드 선택 시만) Ollama 확인
ollama --version
```

> **중요**: 2단계에서 확인한 칩 종류와 RAM을 기반으로
> "LLM 백엔드 선택 가이드" 섹션을 참고하여 적합한 백엔드를 결정하세요.
> M3/M4 + 16GB 이상이면 MLX 백엔드를 권장합니다.

### 자동 셋업 (권장)

```bash
# 가상환경 생성 + 의존성 + 시스템 도구 + AI 모델 다운로드
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
bash scripts/install.sh
```

### 수동 셋업 (단계별)

```bash
# 1단계: 가상환경
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# 2단계: ffmpeg
brew install ffmpeg

# 3단계: LLM 모델 (MLX 기본, 추가 설치 불필요)
# mlx-lm(EXAONE 등) 과 mlx-vlm(Gemma 4 등) 둘 다 pip install -e ".[dev]" 에 포함됨
# 첫 실행 시 Gemma 4 E4B 4bit 모델이 자동 다운로드됨
#
# [선택] Gemma 4로 모델 변경 시:
# config.yaml의 llm.mlx_model_name을 변경하면 자동 다운로드
# 예: mlx-community/gemma-4-e4b-it-4bit
# Gemma 4 는 멀티모달 모델이라 mlx-vlm 패키지가 자동 사용됨 (core/mlx_client.py 가 분기).
#
# [선택] Ollama 백엔드 사용 시 (별도 서버 프로세스):
# ollama pull exaone3.5:7.8b-instruct-q4_K_M
# config.yaml의 llm.backend: "ollama"로 변경

# 4단계: HuggingFace CLI 로그인 (화자분리용, 아래 "수동 개입 필요" 참고)
hf auth login
chmod 600 ~/.cache/huggingface/token

# 5단계: 데이터 디렉토리 생성
mkdir -p ~/.meeting-transcriber/audio_input
chmod 700 ~/.meeting-transcriber
```

### 수동 개입이 필요한 항목

> AI 에이전트가 자동으로 완료할 수 없는 단계입니다. 사용자에게 안내하세요.
> 네트워크·SSL·방화벽 문제가 생기면 **"🤖 AI 에이전트용: 네트워크·다운로드 장애 처리 원칙"
> 섹션을 반드시 먼저 읽고** 우회 시도 금지 규칙을 지키세요.

1. **Ollama 앱 설치**: https://ollama.com 에서 macOS 앱 다운로드 (brew 불가)
2. **community-1 선택 시 HuggingFace 토큰**: pyannote 화자분리 모델은 게이트 모델(gated model)이라 **최초 다운로드·약관 동의**에 사용자가 직접:
   - https://huggingface.co/join 가입
   - https://huggingface.co/pyannote/speaker-diarization-community-1 → "Agree" 클릭
   - https://huggingface.co/pyannote/segmentation-3.0 → "Agree" 클릭
   - https://huggingface.co/settings/tokens → Read 토큰 발급
   - `hf auth login` 실행 후 토큰 입력
   - `chmod 600 ~/.cache/huggingface/token`으로 소유자 전용 권한 확인
   - 셸 환경변수는 수동 실행 폴백일 뿐 LaunchAgent에 전달되지 않으므로, 로그인 자동
     시작·새벽 자동 처리에는 CLI 캐시가 필수(또는 이미 완전 캐시된 모델)
   - 로컬 HF 캐시(가중치 포함)가 완전하면 토큰 없이 오프라인 worker 실행이 가능하다.
     캐시 삭제·모델 변경 시에는 다시 토큰이 필요하다.
   - ⚠️ 게이트/약관 우회 금지 — 에이전트가 대신 동의하거나 공개 미러·비공식
     재배포본을 찾아 사용하면 안 됩니다. "캐시가 있다"는 사용자가 직접 동의한
     뒤 받은 로컬 파일에만 해당합니다.
3. **BlackHole 2ch 설치**: 시스템 오디오 루프백을 위한 가상 드라이버.
   `brew install blackhole-2ch` 실행. 설치 후 macOS 가 장치를 인식하려면
   로그아웃·재로그인 또는 재부팅이 필요할 수 있음. ⚠️ 에이전트가 자동 설치
   시도 가능하나, 커널 드라이버 특성상 사용자 확인을 받는 것이 안전.

### 오디오 녹음 환경 자동 셋업 (Aggregate Device)

macOS 14.2 이상 MacBook의 Zoom 데스크톱 녹음은 기본적으로 Recap의 Core Audio Tap을
사용한다. 마이크·시스템 오디오 권한은 사용자가 macOS 창에서 승인한다. 아래 가상 장치
설정은 다른 회의 앱이나 구버전 macOS 및 명시적인 기존 입력 구성에 적용한다.

> 본인 마이크 + 시스템 오디오(상대방 목소리) 를 하나의 WAV 로 동시 녹음하려면
> macOS **Aggregate Device** 가 필요하다. 이 절차는 `scripts/install.sh` 실행
> 시 9단계에서 자동으로 수행되며, 별도 스크립트로도 실행 가능하다.

#### AI 에이전트용 지침

**사용자가 "오디오 녹음 셋업해줘" 또는 "Aggregate Device 만들어줘" 라고 할 때**,
아래 절차를 순서대로 수행하세요:

```bash
# 1. 상태 점검 (BlackHole 존재 여부 + Aggregate 존재 여부 동시 확인)
bash scripts/setup_audio.sh --check

# 2. 모두 미구성이면 자동 셋업
bash scripts/setup_audio.sh

# 3. 실패 시 에러 메시지를 사용자에게 그대로 전달하고 docs/AGGREGATE_DEVICE_SETUP.md 안내
```

**스크립트 내부 동작**:
1. BlackHole 2ch 설치 여부 ffmpeg 로 검사 → 없으면 `brew install blackhole-2ch` 안내 후 종료
2. `Meeting Transcriber Aggregate` 장치 존재 여부 확인 → 있으면 skip
3. `scripts/create_aggregate_device.swift` 를 `/tmp/` 에 컴파일 후 실행
4. Swift 스크립트가 CoreAudio `AudioHardwareCreateAggregateDevice` API 로
   `기본 입력 장치 + BlackHole 2ch` 를 묶은 Aggregate 를 프로그램 방식으로 생성
5. `ffmpeg -list_devices` 로 최종 등록 재검증

**에이전트가 하면 안 되는 것**:
- ❌ 사용자 오디오 장치 설정을 임의로 변경 (Zoom 마이크/스피커 바꾸는 등)
- ❌ Audio MIDI 설정의 기존 Aggregate/Multi-Output 삭제
- ❌ `~/Library/Preferences/com.apple.audio.DeviceSettings.plist` 직접 편집
- ❌ BlackHole kext/driver 를 재설치하거나 권한 우회

**자동 셋업이 실패하는 대표 시나리오**:
- `swiftc` 없음 → `xcode-select --install` 안내
- BlackHole 미설치 → `brew install blackhole-2ch` 안내
- 스크립트는 성공이나 ffmpeg 목록에 안 보임 → 로그아웃·재로그인 안내
- 위 모두 실패 → `docs/AGGREGATE_DEVICE_SETUP.md` 의 GUI 수동 절차로 안내

**Zoom 등 앱 설정은 자동화하지 않는다**:
스피커를 `BlackHole 2ch` 로, 마이크를 원래 마이크로 유지하는 조합은 사용자가
직접 설정하는 것이 안전. 에이전트는 `docs/AGGREGATE_DEVICE_SETUP.md` 의 "2. Zoom
설정" 섹션을 그대로 인용하여 안내하세요.

### 셋업 검증

```bash
# 단위/통합 테스트 (E2E 자동 제외)
pytest tests/ -x -q

# 실행 테스트
python main.py --no-menubar  # Ctrl+C로 종료
```

---

## 🤖 AI 에이전트용: 네트워크·다운로드 장애 처리 원칙

> **다른 Codex 인스턴스가 이 프로젝트를 셋업하거나 STT 모델을 다운로드할 때
> 반드시 이 규칙을 따르세요.** 이 섹션의 규칙은 사용자의 보안·시스템 안정성을 보호하며,
> 우회 시도가 오히려 더 큰 문제를 일으킬 수 있습니다.

### 절대 금지 — 에이전트가 스스로 하면 안 되는 것

HuggingFace·`pip install`·네트워크 호출이 SSL/인증/방화벽/프록시 이유로 실패할 때,
**다음 우회 시도는 절대 하지 마세요**:

- ❌ `pip install --trusted-host` / `--index-url http://...` 같은 SSL 우회
- ❌ `REQUESTS_CA_BUNDLE=""` / `PYTHONHTTPSVERIFY=0` 같은 환경변수 설정
- ❌ `verify=False` / `ssl._create_unverified_context()` 같은 코드 수정
- ❌ `/etc/hosts` 편집, DNS 변경, VPN 설정
- ❌ `curl -k`, `wget --no-check-certificate` 같은 인증서 검증 스킵
- ❌ HuggingFace 토큰·API 키를 사용자 몰래 추측·생성·재사용
- ❌ 사용자 방화벽·코퍼릿 프록시 설정 수정

**이유**: 대부분의 네트워크 실패는 사용자의 회사·학교 네트워크 정책, 국가 단위 차단,
또는 잠깐의 서비스 장애 때문입니다. 에이전트가 우회를 시도하면 (1) 보안 정책 위반,
(2) 맬웨어 설치 위험, (3) 디버깅 어려워진 상태로 진행되는 문제를 일으킵니다.

### 대신 해야 할 것 — 브라우저 다운로드 안내

자동 다운로드가 실패하면 **사용자에게 브라우저로 직접 받도록 안내**하세요.
이 프로젝트는 이 흐름을 위한 API + UI를 이미 제공합니다.

#### Python 패키지 설치 실패 시 (`pip install` SSL/네트워크 오류)

1. 사용자에게 에러 전체를 보여주고 원인을 한국어로 설명
2. `pip install` 은 건들지 말고, 사용자에게 다음을 권장:
   - 회사 네트워크면 IT팀에 `pypi.org` / `files.pythonhosted.org` / `huggingface.co`
     화이트리스트 요청
   - 개인 네트워크면 모바일 핫스팟·다른 네트워크 시도
   - 또는 [`uv`](https://github.com/astral-sh/uv) 같은 대체 패키지 매니저 사용
3. 해결 안 되면 **원인을 명확히 문서화**하고 작업 중단, 사용자 판단 대기

#### STT 모델 다운로드 실패 시

앱 내 자동 다운로드가 실패하면, **로컬 양자화를 시도하거나 SSL 우회하지 말고**
브라우저 다운로드 경로를 이용:

```bash
# 1) API 로 수동 다운로드 정보 조회
curl -s http://127.0.0.1:8765/api/stt-models/seastar-medium-4bit/manual-download-info | jq
# 응답 예시:
# {
#   "supported": true,
#   "files": [
#     {"name": "config.json", "url": "https://huggingface.co/youngouk/seastar-medium-ko-4bit-mlx/resolve/main/config.json"},
#     {"name": "weights.safetensors", "url": "https://huggingface.co/.../weights.safetensors"}
#   ],
#   "target_directory": "/Users/{user}/.meeting-transcriber/stt_models/seastar-medium-4bit-manual",
#   "instructions": "..."
# }
```

2) 에이전트는 사용자에게 **해당 모델의 파일 URL을 모두 보여주고** 다음과 같이 안내:
   ```
   자동 다운로드가 실패했어요. 아래 두 URL을 브라우저로 열어 파일을 받으신 후,
   한 폴더(예: ~/Downloads/seastar)에 같이 저장해 주세요:

   1. [config.json URL]
   2. [weights.safetensors URL]

   저장 후 다음 명령으로 가져오기를 할 수 있어요:
     curl -X POST http://127.0.0.1:8765/api/stt-models/seastar-medium-4bit/import-manual \
       -H "Content-Type: application/json" \
       -d '{"source_dir": "/Users/{user}/Downloads/seastar"}'
   ```

3) 또는 GUI에서: `http://127.0.0.1:8765/app/settings` → 음성 인식 모델 → 해당 카드
   → "▸ 브라우저로 직접 받기" 펼침 → 링크 클릭 → 다운로드 → 폴더 경로 입력 → "가져오기"

4) **절대 금지**: `~/.meeting-transcriber/stt_models/` 아래에 직접 파일 생성/복사
   하지 마세요. 반드시 `POST /api/stt-models/{id}/import-manual` 엔드포인트를 통해
   가져와야 앱이 올바른 위치(`{id}-manual/`)에 배치하고 상태를 갱신합니다.

#### `pip install` 자체가 완전히 불가능할 때

의존성 설치 자체가 안 되면 앱을 실행할 수 없으므로:
1. 문제 원인을 사용자에게 보고 (네트워크 타입, 에러 메시지, 시도한 방법)
2. **작업 중단** — 추측으로 진행하지 말 것
3. 사용자가 환경 문제를 해결한 뒤 재개

### 수동 다운로드 엔드포인트 계약 요약

| 엔드포인트 | 역할 |
|---|---|
| `GET /api/stt-models` | 전체 모델 목록 + 상태 (`ready` / `not_downloaded` / `downloading` / `error`) |
| `POST /api/stt-models/{id}/download` | 자동 다운로드 시작 (HF snapshot_download) |
| `GET /api/stt-models/{id}/manual-download-info` | 모델별 필수 파일의 직접 URL + 타겟 폴더 경로 반환 |
| `POST /api/stt-models/{id}/import-manual` | `{source_dir: "..."}` 받아서 파일 검증 후 복사 |
| `POST /api/stt-models/{id}/activate` | `config.yaml` 의 `stt.model_name` 업데이트 |

수동 임포트된 모델은 `get_effective_model_path()`가 자동으로 감지하여
`{id}-manual/` 로컬 경로를 HF repo ID보다 우선 사용합니다.

---

## 기술 스택 (절대 변경 금지)

| 영역 | 기술 | 디바이스 | 비고 |
|------|------|---------|------|
| STT | **Cohere Transcribe 2 BF16 기본** (mlx-audio 0.6.10), 로컬 Whisper 선택 가능. 선택적 OpenAI `gpt-4o-transcribe-diarize` | MPS(GPU) / OpenAI | 기본 로컬·자동 cloud fallback 없음. OpenAI는 명시적 동의 시만 음성 업로드 |
| 화자분리 | **Senko 기본**, community-1 / speakrs 선택 | CoreML / **community-1 CPU 강제** | `diarization.engine`으로 선택 |
| LLM | **Gemma 4 E4B 기본** (EXAONE 3.5 / Gemma 4 E2B 선택 가능) — **MLX 기본** (Ollama 선택 가능) | GPU | `config.yaml`의 `llm.mlx_model_name` |
| 임베딩 | intfloat/multilingual-e5-small (384차원) | MPS(GPU) | query:/passage: 접두사 필수 |
| 벡터DB | ChromaDB PersistentClient | — | |
| 키워드검색 | SQLite FTS5 (unicode61) | — | |
| 웹서버 | FastAPI + uvicorn | — | 단일 프로세스, 데몬 스레드 |
| macOS UI | rumps | — | 메인 스레드 점유 |
| 네이티브 창 | pywebview 4.x | — | 서브프로세스로 실행 (rumps와 메인스레드 충돌 방지) |
| 프론트엔드 | 순수 HTML/CSS/JS (SPA) | — | 프레임워크 없음, History API 라우팅 |

### 화자분리 엔진 (2026-09-29 제품 결정)

- `diarization.engine`: **senko 기본** / `community-1` / `speakrs`.
- engine 없는 과거 config도 senko. 기존 `model_name`에서 community-1을 추론하지 않는다.
  명시된 engine/model_name을 보존하고 파일을 자동 변경하지 않는다.
- 설정 API `diarization_engine`과 UI **화자분리 엔진**에서 선택한다.
- Senko: 앱 venv에서 `python -m pip install "git+https://github.com/narcotic-sh/senko.git@1bcb09041bfa170b4a5a4b0af92f66eff76204d5"`.
  macOS 14+ Apple Silicon, Xcode CLT 필요. Python worker 내 CoreML 실행.
- speakrs: OpenBLAS/pkg-config 설치 후 README의 `cargo install --path tools/speakrs-sidecar --locked` 절차를 따르고
  `diarization.speakrs_binary`에 설치된 `recap-speakrs` 절대 경로를 설정한다.
  Rust speakrs 0.5.0/CoreML sidecar로 exec하여 기존 PID 감시·모델 lease를 유지한다.
- 플랫폼/설치 실패는 명확한 오류. 자동 fallback 없음. community-1 CPU 경로만 HF 토큰 및
  완전 캐시 토큰 생략(#76)을 적용한다. CoreML 모델의 최초 다운로드는 upstream이 담당한다.
- 화자 수 범위와 pyannote output_mode는 community-1 전용. 기존 체크포인트 재사용은 유지한다.
- 실제 CoreML 실행은 Mac 검증 대상이며 Linux CI는 모킹한다. 사람 RTTM 검증은 대기 중이다.
- 상세 설치·마이그레이션은 README의 **화자분리 엔진**을 따른다.

### LLM 모델 선택 가이드

> MLX가 기본 백엔드입니다. 추가 설치 없이 `pip install -e ".[dev]"`로 완료됩니다.
> 모델은 첫 실행 시 HuggingFace에서 자동 다운로드됩니다.

**지원 모델:**

| 모델 | config.yaml `mlx_model_name` | 크기 | 특징 |
|------|------------------------------|------|------|
| **Gemma 4 E4B** (기본) | `mlx-community/gemma-4-e4b-it-4bit` | ~6GB | Google, 다국어 140+, Thinking 모드, 벤치마크 기반 기본값 |
| **EXAONE 3.5** | `mlx-community/EXAONE-3.5-7.8B-Instruct-4bit` | ~5GB | LG, 한국어 특화. 한국어 고유명사 정확도 우선 시 권장 |
| **Gemma 4 E2B** | `mlx-community/gemma-4-e2b-it-4bit` | ~3GB | 경량, 8GB RAM 가능 |

**모델 변경 방법:**

```yaml
# config.yaml — mlx_model_name만 교체하면 됨
llm:
  backend: "mlx"
  mlx_model_name: "mlx-community/gemma-4-e4b-it-4bit"  # ← 여기를 변경 (기본값)
```

```bash
# 또는 환경변수로 오버라이드
export MT_LLM_MODEL=mlx-community/gemma-4-e4b-it-4bit
```

**하드웨어별 권장 모델:**

| 조건 | 권장 모델 | 이유 |
|------|----------|------|
| M3/M4 + 16GB 이상 | **Gemma 4 E4B** (기본) | 벤치마크 우수, 멀티모달, Thinking 모드 |
| M1/M2 + 16GB 이상 | **Gemma 4 E4B** (기본) | 동일 |
| 한국어 고유명사 정확도 우선 | EXAONE 3.5 (수동 전환) | 한국어 특화 — 영어/중국어 병기 회피 |
| M1/M2 + 8GB | Gemma 4 E2B (수동 전환) | ~3GB 로 메모리 절약 |

> ℹ️ **Gemma 계열 한국어 특이사항**
> Gemma 4 는 다국어 모델이라 한국어 고유명사를 만나면 `배미령(Baimilong)` 같은
> 영어/중국어 병기를 덧붙이는 경향이 있습니다. 요약·교정 프롬프트에 병기 금지
> 지시가 포함되어 있어 대부분 차단되지만, 회의록의 인명/조직명 정확도가 매우
> 중요한 경우 EXAONE 3.5 로 전환을 고려하세요.

**EXAONE 3.5 로 수동 전환:**

```yaml
# config.yaml
llm:
  mlx_model_name: "mlx-community/EXAONE-3.5-7.8B-Instruct-4bit"
```
또는 환경변수: `export MT_LLM_MODEL=mlx-community/EXAONE-3.5-7.8B-Instruct-4bit`

**8GB 환경에서 Gemma 4 E2B 로 수동 전환:**

```yaml
# config.yaml
llm:
  mlx_model_name: "mlx-community/gemma-4-e2b-it-4bit"
```
또는 환경변수: `export MT_LLM_MODEL=mlx-community/gemma-4-e2b-it-4bit`

**Ollama 백엔드 (선택, 별도 서버 필요):**

```yaml
# Ollama를 사용하려면 backend를 변경하고 Ollama 앱 설치 필요
llm:
  backend: "ollama"
  model_name: "exaone3.5:7.8b-instruct-q4_K_M"
  host: "http://127.0.0.1:11434"
```

```bash
# Ollama 앱 설치: https://ollama.com
ollama pull exaone3.5:7.8b-instruct-q4_K_M
```

### STT 모델 선택 가이드 (한국어 음성 인식)

> **웹 UI에서 다운로드/활성화 가능** (`/app/settings` → "음성 인식 모델 (STT)")
> 또는 `config.yaml`의 `stt.model_name`을 직접 수정.

**처리 위치 선택:** `stt.provider`의 기본값은 `local`이다. 설정 화면에서 OpenAI
`gpt-4o-transcribe-diarize`를 기본값으로 선택할 수 있지만 macOS Keychain에 API 키를
등록하고 외부 업로드에 한 번 동의해야 한다. 기본값을 OpenAI로 유지하는 동안 이후 새
전사 작업의 음성도 OpenAI로 전송된다. 녹음 완료 회의의 **전사 시작**에서는 전역 기본값을
바꾸지 않고 해당 회의에만 local/OpenAI를 선택할 수 있으며, OpenAI는 파일마다 외부 전송
동의를 다시 요구하고 선택을 queue-time provider/model snapshot으로 고정한다. 전사가 완료된
회의의 **다른 모델로 텍스트 변환하기…**는
기존 산출물을 보존한 격리 A/B 작업이며 실행할 때마다 별도로 동의를 요구한다. 일반
`gpt-4o-transcribe`는 현재 파이프라인이 요구하는 화자/시간 세그먼트를 제공하지 않으므로
프로덕션 회의 전사 교체 모델로 사용하지 않는다. diarize 모델에는 지원되지 않는
`language`, `prompt`, `timestamp_granularities` 필드를 보내지 않는다.

**지원 모델 (MLX용 Hugging Face 배포):**

| 모델 ID | 베이스 | CER | WER | RAM | 디스크 | HuggingFace | 추천 |
|--------|--------|-----|-----|-----|--------|-------------|------|
| `cohere-transcribe-2-bf16` **(기본)** | Cohere Transcribe 2 BF16 | 3.98% | 8.84% | MLX 4.38GiB | 4.34GB | [MLX 가중치](https://huggingface.co/mlx-community/cohere-transcribe-2.0-bf16) | 한국어 FLEURS 382건, M4 24GB에서 비교 |
| `whisper-large-v3-turbo` | Whisper Large-v3 Turbo | — | — | ~2GB | ~1.6GB | [`mlx-community/whisper-large-v3-turbo`](https://huggingface.co/mlx-community/whisper-large-v3-turbo) | **6 회의 벤치마크 1위 — komixv2 대비 CER −16%p** |
| `komixv2` | Whisper Medium fp16 | 11.88% | 33.26% | 1.88GB | 1.5GB | [`youngouk/whisper-medium-komixv2-mlx`](https://huggingface.co/youngouk/whisper-medium-komixv2-mlx) | 한국어 fine-tune fp16, 환각 최소 |
| `seastar-medium-4bit` | Medium + Zeroth (4bit) | 1.25% | 3.21% | 1.26GB | 420MB | [`youngouk/seastar-medium-ko-4bit-mlx`](https://huggingface.co/youngouk/seastar-medium-ko-4bit-mlx) | Zeroth 벤치 CER 최저 (단, 회의 환각 위험) |
| `ghost613-turbo-4bit` | Large-v3-turbo + Zeroth (4bit) | 1.60% | 4.36% | 1.31GB | 442MB | [`youngouk/ghost613-turbo-korean-4bit-mlx`](https://huggingface.co/youngouk/ghost613-turbo-korean-4bit-mlx) | 속도 우선 (단, 회의 환각 위험) |

> ⚠️ **벤치마크 CER vs 실제 회의 품질**
> CER/WER 수치는 Zeroth 벤치마크(깨끗한 읽기 음성) 기준입니다. 실제 회의
> 오디오(잡음, 에코, 원거리 마이크, 줌 오디오)에서 6 회의 A/B 테스트를 수행한 결과:
> - **whisper-large-v3-turbo (선택 가능)**: 회의 음성에서 가장 안정적, komixv2 대비 CER −16%p (`docs/BENCHMARK.md §1`)
> - **komixv2 (fp16)**: 환각 최소, 가독성 양호, 영어 용어 정확
> - **seastar (4bit)**: 세그먼트 세밀하지만 무음 구간 반복 환각 ("ohn ohn", "네 네 네") 빈번
> - **ghost613 (4bit)**: 대량 환각 ("옷 옷 옷...", 뉴스 텍스트 삽입) → **실사용 부적합**
>
> 4bit 양자화 모델은 무음 구간에서 환각에 취약합니다. VAD(음성 구간 감지)를
> 활성화하면 환각이 줄 수 있지만 이 환경에서는 실행시간 증가와 커버리지 저하가
> 관찰되어 **`vad.enabled: false`가 기본**입니다. 필요할 때만 샘플별로 비교하세요.

**모델 변경 방법:**

```bash
# 1) GUI: http://127.0.0.1:8765/app/settings → "음성 인식 모델 (STT)" → 다운로드 → 활성화
#    자동 다운로드가 안 되면 "브라우저로 직접 받기" 펼침 → URL 복사 → 브라우저로 받기 → 폴더 경로 입력 → 가져오기

# 2) API
curl -X POST http://127.0.0.1:8765/api/stt-models/seastar-medium-4bit/download
curl -X POST http://127.0.0.1:8765/api/stt-models/seastar-medium-4bit/activate

# 3) config.yaml 직접 수정
# stt.model_name: "youngouk/seastar-medium-ko-4bit-mlx"   # HF repo ID 직접 사용
```

**구현 모듈:**

- `core/stt_model_registry.py` — 로컬 STT 모델 메타데이터 + 수동 다운로드 URL 헬퍼
- `core/stt_model_status.py` — 상태 판정 (수동 임포트 > HF 캐시 > 로컬 경로)
- `core/stt_model_downloader.py` — 백그라운드 HF 스냅샷 다운로드 + 검증
- `api/routes.py` — `/api/stt-models/*` (list, download, download-status, activate, manual-download-info, import-manual)
- `core/transcription_models.py` — 로컬/OpenAI 전사 선택 화이트리스트
- `api/routers/transcription_models.py` — `/api/transcription-models`와
  `/api/openai-credentials` 상태·등록·삭제 API. API 키 값은 쓰기 전용이며
  `GET`은 등록 상태만 반환한다.
- `steps/openai_transcriber.py` — 동의가 검증된 파일만 diarized transcription으로 전송
- `PUT /api/settings`의 OpenAI 전환과 `POST /api/ab-tests/stt`는
  `external_upload_confirmed`를 서버에서도 검증한다.

**배포 전략:** 모든 모델은 MLX용으로 변환한 가중치를 HuggingFace에서 직접 받습니다. 사용자 환경에 `mlx-examples` 같은 추가 의존성이 필요 없고, 다운로드 1회로 완료됩니다. 네트워크·방화벽 이슈가 있는 사용자는 GUI의 "브라우저로 직접 받기" 섹션에서 HF 직접 URL을 받아 수동 다운로드 후 "가져오기"로 설치할 수 있습니다.

---

## 아키텍처

### 핵심 규칙

1. **한 번에 하나의 대형 모델만 메모리 적재** — `ModelLoadManager` 뮤텍스
   동기 load/cleanup의 기다림은 서버 루프 밖에서 수행한다. Cohere, Whisper 및 MLX LLM은
   각각 전용 스레드에서 로딩·추론·캐시 정리를 수행하며, 취소 뒤에도 실제 native
   종료까지 모델 admission을 유지한다. `residency_scope`는 모델 재사용 정책만
   설정하고 묶음 전체에 걸쳐 잠금을 잡지 않는다.
2. **순차 실행**: STT → 화자분리 → 병합 → LLM보정 → 회의록 → 청크 → 임베딩 (회의록 생성이 검색 인덱싱 실패에 의해 차단되지 않도록 순서 결정). OpenAI 단일 업로드 응답에 화자/시간 세그먼트가 있으면 pyannote를 우회하고, 여러 client-side 청크는 기존 로컬 pyannote를 사용한다.
3. **피크 RAM 9.5GB 이하** 유지 (16GB 중 나머지는 OS + 앱)
4. **community-1 선택 시 pyannote는 반드시 CPU** (`device="cpu"`) — MPS 버그
5. **MLX는 in-process** (기본), Ollama 사용 시 localhost만 (`http://127.0.0.1:11434`)
6. **rumps는 메인 스레드**, FastAPI는 데몬 스레드
7. **모든 중간 결과는 JSON 체크포인트** — 실패 시 재개 가능. 상태 JSON의 부모는
   no-follow `mkdirat` chain으로 만들고, 기존 상태와 새 상태를 원자 교환하며 이전
   inode는 숨김 previous entry로 보존한다. correct 스킵 의도는 회의 ID에 결합된
   no-replace `llm_deferred.json` marker로 별도 보존한다. 지연 LLM 산출물은 최종 이름을
   `O_EXCL`로 직접 생성하며, 기존 부분 산출물이나 generation hard-link는 자동 재개
   근거로 신뢰하지 않고 모두 보존·차단한다.
   로컬 저장소는 현재 macOS 사용자 계정 소유의 신뢰 경계다. no-follow/pinned-FD는
   symlink 탈출과 관측된 namespace 경쟁의 외부 overwrite/delete를 막지만, 같은 사용자
   권한의 악성 프로세스가 파일·DB·코드를 변조하는 경우의 authenticity는 보장하지 않는다.
   전체 `run()`, 지연 `run_llm_steps()`, 재색인, 재전사, 삭제, 회의록·전사문 편집은 앱과
   `PipelineManager`가 공유하는 회의별 mutation coordinator를 반드시 거친다. 지연 요약과
   수동 편집은 DB `completed` 상태에서만 시작하고 background task는 응답 전에 같은
   회의의 FIFO lease 대기열에 등록한다. 재색인은 source read부터 index/checkpoint 게시까지
   lease를 유지하고 lexical no-follow source와 pinned checkpoint writer만 사용한다.
8. **서멀 관리**: 2건 처리 후 3분 쿨다운 (팬리스 MacBook Air)
   시험 옵션 `pipeline.bulk_stage_batching: true`는 같은 local/full/STT 모델의 대기
   회의를 최대 2건 고정하여 전사→화자분리·병합→교정·요약→검색 순으로 묶는다.
   기본은 false이며 서멀 잔여 여유가 2건 미만이면 단건 경로를 사용한다.
   중간 결과는 `paused`와 완료 prefix로 저장한다. 복구 기준은 기존 JobQueue와
   체크포인트이며, StageWorkQueue는 실행 기록이다. 상세 계약은
   `docs/design-decisions/bulk-stage-processing.md`를 따른다.
9. **야간 자동 처리** — 기본값은 현지 시각 01:00~06:00, 최근 48시간 내 등록, 전체 처리, 상한 0이다. 시작을 놓치면 실행 시간 안에서 따라잡고, 종료 시각에 야간 작업을 중단해 완료한 단계를 보존한다. 수동 작업은 야간 시간 제한을 적용받지 않는다.
10. **짧거나 측정 불가능한 오디오는 전사 금지** — `audio_quality.min_duration_seconds` 기본 30초. 16 kHz mono full-decode sample count와 성공한 ffprobe duration 중 더 짧은 값으로 경계를 판정한다. 파일 자체 결함이 확정된 `MEDIA_INVALID`만 `audio_quarantine/`으로 격리하고, 길이를 확정할 수 없는 인프라·busy·보안 실패는 원본을 보존한 채 큐/STT 진입을 차단한다. 입력 및 저장 경로의 symlink는 지원하지 않는다.
11. **HTTP readiness와 startup 감사 분리** — 기존 오디오 감사는 app-scoped background task로 실행하고 최초·최종 `lsof` 확인을 bounded concurrency와 설정된 단일 probe timeout으로 제한한다. 대상과 무관한 macOS 임시 HFS/APFS stat warning만 좁게 허용하고 권한·대상 mount·unknown stderr는 보류한다. 기존 DB 작업이 없는 startup 신규 ACCEPT만 짧은 writer attestation을 fingerprint 재검사와 함께 재사용하며, 기존 큐 복원·quarantine은 적용 직전에 다시 확인한다. ffmpeg 품질 검증과 DB/quarantine mutation은 순차 실행하고, JobProcessor·Lifecycle·AutoProcessing은 감사 완료 후 시작한다. 수동 복구는 missing-only preserve 경로로만 수행하며 기존 row·원본·quarantine을 변경하지 않는다. 메뉴바는 FastAPI readiness 실패 시 실행하지 않는다.
12. **긴 회의 화자분리 실행 예산** — 실제 필드는 `diarization.timeout_seconds`이며 동적 예산은 기본 `max(1800, ceil(duration × 1.25))`다. 동적 연장분 상한은 10800초이고, 사용자가 더 크게 설정한 고정 하한은 보존한다. Zoom pause는 실행 시간에서 제외하고 timeout 로그에는 실제 실행·pause·전체 경과와 redacted worker stderr tail을 남긴다. diarize 실패는 원본·WAV·`transcribe.json`을 보존하며 재시도는 diarize부터 시작한다.

### 파이프라인 흐름

PIPELINE_STEPS 순서:
`CONVERT → TRANSCRIBE → DIARIZE → MERGE → CORRECT → SUMMARIZE → CHUNK → EMBED`

```
오디오 파일 (WAV/MP3/M4A)
    │
    ▼
[1] AudioConverter  ──→  16kHz mono WAV
    │
    ▼
[2] Transcriber     ──→  TranscriptResult
    │                     기본 Cohere Transcribe 2 BF16, 선택 가능한 로컬 Whisper와 동의 기반 OpenAI
    ▼
[3] Diarizer        ──→  DiarizationResult
    │                     OpenAI 단일 청크 재사용 또는 Senko / community-1(CPU) / speakrs
    ▼
[4] Merger          ──→  MergedResult (단어 시각별 화자 배정, 구형 체크포인트는 구간 기준)
    │
    ▼
[5] Corrector       ──→  CorrectedResult (설정된 로컬 LLM: Gemma 4 기본 / EXAONE 선택)
    │                     백엔드 로드 → 배치 교정 → 백엔드 언로드
    ▼
[6] Summarizer      ──→  요약 텍스트 (설정된 로컬 LLM)
    │                     회의록은 핵심 산출물 — 검색 인덱싱 실패에 차단 안 됨
    ▼
[7] Chunker         ──→  ChunkedResult (화자+시간 기반 분할)
    │                     RAG 검색용 청크. 외부 모델 로드 없음.
    ▼
[8] Embedder        ──→  EmbeddedResult (e5-small, MPS)
    │                     모델 로드 → 벡터화 → ChromaDB+FTS5 저장 (fail-loud)
    │                     ChromaDB 또는 FTS5 어느 쪽이라도 실패 시 StorageError 전파
```

> **기존 회의 백필**: PR 머지 이전에 완료된 회의는 ChromaDB / FTS5 인덱스가 없을 수
> 있다. 설정 → 검색 인덱스 탭에서 "전체 누락분 백필 시작" 버튼으로 일괄 복구 가능.
> 또는 API 직접 호출: `POST /api/reindex/all` / `POST /api/meetings/{id}/reindex`.

### 디렉토리 구조

```
meeting-transcriber/
├── main.py                  # 앱 진입점 (rumps 메인스레드 + FastAPI 데몬스레드)
├── config.py                # 설정 관리 (Pydantic + YAML + 환경변수 오버라이드)
├── config.yaml              # 설정 파일 (모든 설정값의 단일 진실 공급원)
│
├── core/                    # 핵심 엔진
│   ├── pipeline.py          # 전사 파이프라인 오케스트레이터 (8단계 순차)
│   ├── model_manager.py     # ModelLoadManager — 뮤텍스 기반 모델 수명 관리
│   ├── job_queue.py         # SQLite 기반 작업 큐
│   ├── thermal_manager.py   # 서멀 관리 (2-job 배치 + 쿨다운)
│   ├── watcher.py           # 폴더 감시 (watchdog)
│   ├── stt_model_registry.py    # 로컬 STT 모델 메타데이터
│   ├── stt_model_status.py      # STT 모델 다운로드 상태 판정
│   ├── stt_model_downloader.py  # 백그라운드 HF snapshot_download + 검증 (사전 양자화 모델 대상)
│   └── transcription_models.py  # 로컬/OpenAI 전사 선택 화이트리스트
│
├── steps/                   # 파이프라인 각 단계 (독립 모듈)
│   ├── audio_converter.py   # ffmpeg 기반 WAV 변환
│   ├── transcriber.py       # 로컬 STT (Cohere / Whisper)
│   ├── openai_transcriber.py # 명시적 외부 전사 + diarized_json 변환
│   ├── diarizer.py          # 화자분리 (pyannote, CPU 강제)
│   ├── merger.py            # 전사+화자 병합 (시간 겹침 매칭)
│   ├── corrector.py         # 설정된 로컬 LLM 교정 (Gemma 4 기본 / EXAONE 선택)
│   ├── chunker.py           # 시맨틱 청크 분할
│   ├── embedder.py          # 벡터 임베딩 + ChromaDB/FTS5 저장
│   ├── summarizer.py        # AI 요약
│   └── zoom_detector.py     # Zoom 회의 종료 감지
│
├── search/                  # 검색 엔진
│   ├── hybrid_search.py     # 하이브리드 검색 (벡터 0.6 + FTS5 0.4, RRF k=60)
│   └── chat.py              # RAG 채팅 (검색→컨텍스트→설정된 로컬 LLM 답변)
│
├── api/                     # REST API + WebSocket
│   ├── server.py            # FastAPI 앱 팩토리
│   ├── routes.py            # API 라우트 정의
│   └── websocket.py         # WebSocket 실시간 진행 통신
│
├── ui/                      # 사용자 인터페이스
│   ├── menubar.py           # macOS 메뉴바 (rumps) — 네이티브 창 통합
│   ├── native_window.py     # PyWebView 네이티브 창 (서브프로세스 실행)
│   ├── launcher.py          # 경량 .app 런처용 read-only preflight/command 계약
│   ├── desktop_app.py       # .app 전용 창 실행 + 직접 시작한 서버의 수명 관리
│   └── web/                 # 웹 UI (SPA, 순수 HTML/CSS/JS)
│       ├── index.html       # SPA 셸 (사이드바 + 콘텐츠 영역)
│       ├── viewer.html      # SPA 리다이렉트 스텁 → /app/viewer/{id}
│       ├── chat.html        # SPA 리다이렉트 스텁 → /app/chat
│       ├── style.css        # macOS 디자인 언어 (light/dark 자동 전환)
│       ├── app.js           # 공용 유틸리티 (API, WebSocket, escapeHtml 등)
│       └── spa.js           # SPA 라우터 + 뷰 컨트롤러 (Home/Viewer/Chat)
│
├── security/                # 보안
│   ├── secure_dir.py        # 디렉토리 권한 설정 (chmod 700)
│   ├── lifecycle.py         # 회의 보존 등급 분류
│   ├── audio_retention.py   # 사용자가 활성화한 45일 음성 보관 정책
│   ├── health_check.py      # 시스템 상태 점검
│   ├── openai_keychain.py   # OpenAI API 키 Keychain 저장/조회
│   └── setup_readiness.py   # 최초 설정 마법사용 read-only 준비 상태
│
├── scripts/                 # 설치/배포 스크립트
│   ├── install.sh           # 통합 설치 스크립트
│   ├── build_launcher_app.py # unsigned local .app 런처 번들 생성
│   ├── validate_launcher_app.py # .app 구조/서명 readiness read-only 검증
│   ├── build_launcher_dmg.py # unsigned local DMG 패키징
│   ├── build_release_manifest.py # unsigned local 산출물 manifest 생성
│   ├── build_unsigned_release.py # unsigned local release 산출물 일괄 생성
│   └── setup_launchagent.sh # macOS 로그인 시 자동 시작
│
├── tests/                   # 단위·통합·UI·하네스 테스트
├── pyproject.toml           # PEP 621 패키지 설정
├── config.yaml              # 애플리케이션 설정
└── AGENTS.md                # 이 파일 (AI 에이전트용 가이드)
```

### 웹 UI 아키텍처 (SPA + 네이티브 창)

#### SPA 구조

웹 UI는 **SPA(Single Page Application)** 로 동작한다. 3개 HTML 페이지가 아닌 `index.html` 하나로 모든 뷰를 처리한다.

```
/app              → HomeView (회의 목록 대시보드)
/app/viewer/{id}  → ViewerView (회의록 뷰어)
/app/chat         → ChatView (AI 채팅)
```

- **서버 라우팅**: `api/server.py`의 `_setup_spa_routes()`가 `/app` 및 `/app/{path:path}` catch-all 라우트로 `index.html` 반환
- **클라이언트 라우팅**: `spa.js`의 `Router`가 History API(`pushState`/`popstate`)로 뷰 전환
- **레이아웃**: 왼쪽 250px 사이드바(회의 목록 항상 표시) + 오른쪽 콘텐츠 영역
- **WebSocket**: 뷰 전환 시에도 연결 유지 (app.js가 관리)
- **하위 호환**: `viewer.html`, `chat.html`은 SPA 경로로 리다이렉트하는 스텁

#### 파일 역할 분리

| 파일 | 역할 | 로드 순서 |
|------|------|----------|
| `app.js` | 공용 유틸리티 (API, WebSocket, escapeHtml, 마크다운 파서) | 1번째 |
| `spa.js` | SPA 라우터, Sidebar, HomeView, ViewerView, ChatView | 2번째 (app.js 의존) |
| `style.css` | macOS 디자인 언어 CSS (light/dark 자동 전환) | — |

#### 프론트엔드 전환 경계

React/TypeScript 전환은 뷰 단위 island 방식으로 점진 진행한다. 기존
`window.Meeting*`, `window.SPA`, `window.ListPanel` 전역은 legacy bridge로만
허용되며, 허용 목록은 `tests/harness/test_frontend_boundaries.py`가 고정한다.
신규 프론트엔드 코드는 `window.*`/`globalThis` 전역 의존을 추가하지 않는다.
세부 규약은 `docs/design-decisions/frontend-react-migration.md`를 따른다. React,
Vite, TanStack Query 같은 production 의존성 추가는 별도 사용자 승인 후 진행한다.
FastAPI는 `ui/web-dist`가 있을 때만 `/app-assets`로 build output을 서빙한다.
이 prefix는 `/app/{path}` catch-all 밖에 두는 계약이며, 파일럿 Vite base는
`/app-assets/`에 맞춘다.

#### 네이티브 창

메뉴바 "웹 UI 열기" 클릭 시 PyWebView 네이티브 창으로 열린다. 실패 시 브라우저 폴백.

```
rumps (메인 스레드)
  → _on_open_web_ui()
    → launch_native_window()  # subprocess.Popen으로 별도 프로세스 실행
      → python -m ui.native_window --url http://127.0.0.1:8765/app
        → webview.create_window() + webview.start()
    → 실패 시: webbrowser.open() 폴백
```

- `ui/native_window.py`: `NativeWindowConfig`(dataclass) + `build_window_config()` + `launch_native_window()` + `run_webview_window()`
- `ui/launcher.py`: 경량 `.app` 런처가 서버 시작 전에 사용할 read-only preflight/command 계약. `main.py --no-menubar` argv, cwd, 비밀 없는 환경변수 override, `/app/setup` URL을 JSON으로 반환하며 프로세스 실행·설치·권한 변경은 하지 않음.
- `ui/desktop_app.py`: 생성된 `.app`의 실행 진입점. 브라우저 대신 `ui.native_window` 전용 창을 별도 프로세스로 열고, 기존 로컬 서버에 연결하거나 서버를 직접 시작한다. 창 종료·실패 시 직접 시작한 서버만 SIGINT로 정상 종료하고 기존 서버는 보존한다. 창 크기는 `window`, 서버 준비 대기는 `server.startup_timeout_seconds`를 사용하며 브라우저 폴백은 하지 않는다.
- `scripts/build_launcher_app.py`: unsigned local `.app`를 생성. `--bundle-source`를 명시하면 allowlist 기반 런타임 소스(`main.py`, config/pyproject, `api/core/steps/search/security/ui`)만 `Contents/Resources/project`에 포함하며 `.env*`, `.git`, `.venv`, 캐시, 테스트, benchmark/build/dist/output/state, 모델/오디오/DB 산출물, symlink escape는 제외. 번들 `config.yaml` 복사본의 HuggingFace 토큰 값/comment도 제거. 앱 실행·설치·네트워크 작업은 하지 않음.
- `scripts/validate_launcher_app.py`: 생성된 unsigned `.app`의 Info.plist, executable 권한, launcher metadata, optional source bundle 계약, secret marker, optional codesign readiness를 read-only로 검증. 앱 실행·서명·공증·네트워크·파일 mutation 금지.
- `scripts/build_launcher_dmg.py`: `local_ready` unsigned `.app`만 `hdiutil create -format UDZO`로 unsigned local DMG에 패키징. `.app` 내부 출력, symlink/디렉토리 overwrite, 앱 실행, attach, 서명, 공증, 네트워크, 설치 작업 금지. 생성된 `.dmg`는 일반 파일/non-empty로 재검증하며 distribution readiness와 서명/공증은 별도 범위.
- `scripts/build_release_manifest.py`: 생성된 `.app`/`.dmg`를 read-only로 검사해 unsigned local release manifest를 출력. SHA-256/byte size/app file count, local_ready/distribution_ready, codesign summary를 기록하며 DMG mount/open, 앱 실행, 서명, 공증, 네트워크, 설치 작업 금지.
- `scripts/build_unsigned_release.py`: `build_launcher_app` → `build_launcher_dmg` → `build_release_manifest`를 순서대로 호출해 output 디렉토리 안에 `Recap.app`, `Recap.dmg`, `Recap.release-manifest.json` 생성. `release_type=unsigned_local`이며 output_dir symlink, 산출물 symlink/디렉토리, 기존 산출물(`--force` 없음)을 거부. 앱/서버 실행, attach/open, 서명/공증, 네트워크, 설치 작업 금지.
- `config.py`: `WindowConfig`(Pydantic) — `use_native`, `width`, `height`, `title` 등 설정
- **서브프로세스 필수**: rumps와 pywebview 모두 NSApplication 메인 스레드를 요구하므로 같은 프로세스 불가

#### CSS 디자인 시스템

macOS Finder/메모 앱 스타일. CSS 변수 기반으로 light/dark 자동 전환.

```css
/* 핵심 디자인 토큰 (style.css :root) */
--bg-canvas, --bg-sidebar, --bg-card, --bg-secondary, --bg-input
--text-primary, --text-secondary, --text-muted
--accent (#007aff / #0a84ff)
--border (0.5px hairline), --shadow, --radius

/* @media (prefers-color-scheme: dark) 에서 자동 전환 */
/* [data-theme="dark"] 로 수동 토글도 지원 */
```

> **🎨 디자인 작업 시 반드시 참고**: [`docs/design.md`](docs/design.md)
>
> macOS 네이티브 디자인 원칙(Vibrancy, 0.5px hairline, Independent Dark Mode, macOS easing),
> 디자인 토큰(컬러/타이포/스페이싱/radius/shadow), 컴포넌트 패턴(카드/버튼/입력/모달/툴팁/빈상태/스켈레톤),
> SaaS 패턴(Command Palette, Hidden AI, Progressive Disclosure),
> 안티 패턴 금지 목록, 우리 프로젝트 적용 우선순위까지 전부 정리되어 있다.
>
> **UI/CSS/스타일 관련 작업 전에 반드시 docs/design.md 를 먼저 읽고 시작할 것.**

---

## 코딩 규칙

### 필수 패턴

- Python 타입 힌트 필수 (모든 함수 시그니처)
- docstring은 한국어로 작성
- 로깅: `logging` 모듈, `logger = logging.getLogger(__name__)`
- 에러 처리: 구체적 예외 타입, bare except 금지
- 설정값은 `config.yaml`에서 로드 (하드코딩 금지)
- 비동기: `asyncio` 사용. rumps/FastAPI 연동과 native 모델의 전용 worker만 스레드를
  사용하며 모델 연산은 `ModelLoadManager`의 취소 안전 lease 안에서 실행한다.
- 문자열: f-string (`.format()` 또는 `%` 금지)
- 경로: `pathlib.Path` (os.path 금지)
- **UI/CSS/디자인 작업**: 반드시 [`docs/design.md`](docs/design.md) 먼저 읽고 시작 (디자인 토큰/컴포넌트 패턴/안티 패턴)

### 금지 사항

- 사용자 동의·provider 화이트리스트·loopback gate를 거치지 않은 외부 API 호출
- OpenAI API 키를 config/YAML/DB/로그/체크포인트/프론트 저장소에 기록하거나 응답에 반사
- `pyannote`에서 `device="mps"` 사용
- 모델 동시 로드 (반드시 이전 모델 언로드 후 다음 로드)
- `print()` 사용 (logger 사용)
- 하드코딩된 경로/수치 (config.yaml 관리)
- bare except

### 환경변수

| 변수 | 용도 | 예시 |
|------|------|------|
| `HUGGINGFACE_TOKEN` | 현재 프로세스용 pyannote 인증 폴백 | `hf_xxxxx` |
| `HF_TOKEN` | 현재 프로세스용 huggingface_hub 인증 폴백 | `hf_xxxxx` (위와 동일값) |
| `MT_BASE_DIR` | 데이터 디렉토리 오버라이드 | `~/.meeting-transcriber` |
| `MT_SERVER_PORT` | 웹서버 포트 오버라이드 | `8765` |
| `MT_LLM_HOST` | Ollama 호스트 오버라이드 | `http://127.0.0.1:11434` |
| `MT_LLM_BACKEND` | LLM 백엔드 오버라이드 | `ollama` 또는 `mlx` |
| `MT_LLM_MODEL` | MLX 모델명 오버라이드 | `mlx-community/gemma-4-e4b-it-4bit` |
| `MT_LOG_LEVEL` | 로그 레벨 | `debug` |
| `OPENAI_API_KEY` | 개발/CI용 OpenAI 키 읽기 전용 폴백 (일반 사용은 macOS Keychain) | `sk-...` |

---

## 빌드/실행 명령어

```bash
# 가상환경 활성화
source .venv/bin/activate

# 실행 (메뉴바 + 웹서버)
python main.py

# 헤드리스 모드 (서버만)
python main.py --no-menubar

# 단위/통합 테스트 (E2E 자동 제외)
pytest tests/ -v

# 빠른 테스트
pytest tests/ -x -q

# 특정 모듈 테스트
pytest tests/test_diarizer.py -v

# Playwright E2E 테스트 (브라우저 기반, 약 25초, 별도 실행)
# 전제: `pip install -e ".[dev]"` + `playwright install chromium`
pytest -m e2e tests/test_e2e_edit_playwright.py \
  tests/test_e2e_transcription_model_playwright.py -v

# 린트
python -m py_compile config.py
python -m py_compile main.py
```

---

## 알려진 호환성 이슈

### pyannote-audio 4.x

- `Pipeline.from_pretrained()`의 인증 파라미터: `token=` 사용 (`use_auth_token` 아님)
- 반환 타입이 `DiarizeOutput`으로 변경됨 (기존 `Annotation` 아님)
- `DiarizeOutput`에서 `.speaker_diarization` 속성으로 `Annotation` 추출 필요
- `callable(getattr(obj, "itertracks", None))`으로 타입 판별

### mlx-whisper 0.4.x

- `beam_size` 파라미터 미구현 (`NotImplementedError`)
- greedy 디코딩만 지원, beam_size 전달하지 않아야 함

### ChromaDB 메타데이터

- `str`, `int`, `float`, `bool`만 허용
- `datetime` 객체는 `str()`로 변환 후 저장

---

## 트러블슈팅

| 증상 | 원인 | 해결 |
|------|------|------|
| `TokenNotConfiguredError` | HuggingFace 토큰 미설정 | `hf auth login` 후 CLI 캐시 권한 확인 |
| pyannote 모델 403 에러 | 게이트 모델 미동의 | HuggingFace에서 모델 페이지 방문 후 Agree 클릭 |
| `NotImplementedError: beam_size` | mlx-whisper 0.4.x | transcriber.py에서 beam_size 파라미터 제거 |
| Ollama 연결 실패 | Ollama 미실행 (backend=ollama일 때) | Ollama 앱 실행 또는 `ollama serve` |
| EXAONE 모델 없음 | 모델 미다운로드 (backend=ollama일 때) | `ollama pull exaone3.5:7.8b-instruct-q4_K_M` |
| MLXLoadError (EXAONE 등) | mlx-lm 미설치 (오래된 설치 환경) | `pip install -e .` 재실행 또는 `pip install mlx-lm` |
| MLXLoadError (Gemma 4) | mlx-vlm 미설치 (오래된 설치 환경) | `pip install -e .` 재실행 또는 `pip install mlx-vlm` |
| MLX 메모리 부족 | RAM 부족 (8GB 이하에서 MLX 사용) | `llm.backend: "ollama"`로 변경 |
| MPS 관련 크래시 | pyannote MPS 버그 | config.yaml에서 `diarization.device: "cpu"` 확인 |
| ChromaDB ValueError | datetime 메타데이터 | `str()` 변환 확인 |
| 네이티브 창 미열림 | pywebview 미설치 | `pip install pywebview` (브라우저 폴백 자동 작동) |
| SPA 라우팅 404 | 서버에 `/app` 라우트 미등록 | `_setup_spa_routes(app)` 호출 확인 (server.py) |
| `/api/chat` 이 "회의 전사문이 제공되지 않았습니다" 답변 | RAG 인덱스 누락 (chunk/embed 미실행) | 설정 → 검색 인덱스 → 전체 백필 시작. 또는 `POST /api/reindex/all`. 신규 회의는 자동 인덱싱됨. |
| /api/reindex/all 이 409 반환 | 이미 백필 진행 중 (글로벌 lock busy) | 진행 완료 대기. WebSocket `reindex_progress` 이벤트로 추적. |
