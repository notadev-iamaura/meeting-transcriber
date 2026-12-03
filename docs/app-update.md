# 기존 Mac의 Recap.app 업데이트

이 업데이트 키트는 소스가 내장된 `Recap.app`을 사용하는 Mac에서 기존 Python 가상환경과 설정으로 새 앱을 만듭니다. 새 앱을 준비하는 동안 사용 중인 앱과 회의 기록은 그대로 둘 수 있습니다. Apple Silicon Mac과 기존 설치의 Python 3.11 또는 3.12, Xcode Command Line Tools의 Swift 컴파일러가 필요합니다. 소스 체크아웃으로 실행하는 설치는 저장소를 업데이트하고 Recap 서버를 재시작하면 됩니다.

1. GitHub 릴리스의 **Recap-Update-Kit** ZIP을 받아 압축을 풉니다. 터미널에서 압축을 푼 폴더로 이동합니다.
2. 다음 명령을 실행합니다.

   ```bash
   python3 scripts/prepare_app_update.py
   ```

   [2026.12.5](https://github.com/notadev-iamaura/meeting-transcriber/blob/recap-2026.12.03-recording-recovery/docs/releases/2026-12-03-zoom-recording-recovery.md)부터 기존 앱의 에코 탐색 범위를 새 앱에서 1,000ms까지 늘리려면 위 명령에 `--extend-echo-delay`를 붙입니다. 옵션을 생략하면 기존에 지정한 값을 유지합니다.

   기존 앱이 다른 위치에 있거나 같은 이름의 앱이 두 개라면 사용할 앱을 지정합니다.

   ```bash
   python3 scripts/prepare_app_update.py --installed-app "/Applications/Recap.app"
   ```

3. 완료 메시지에 표시된 경로에 새 `Recap.app`이 생깁니다. 진행 중인 녹음과 전사가 끝나면 기존 앱을 종료합니다. 별도로 실행 중인 Recap 서버가 있다면 그 서버도 정상 종료합니다. 새 앱을 실행해 익숙한 회의 목록이 보이는지 확인합니다. 기존 앱 위치에 새 앱을 옮길 때는 이전 앱을 보관해 두면 되돌릴 수 있습니다.
4. 기존 녹취의 **더 보기 → 마이크 전사 구간 확인**을 엽니다. **현재 기준으로 다시 확인**은 원본 분리 WAV와 기존 자막의 시간을 대조합니다. **짧은 발화를 로컬 음성 인식으로 대조**를 누르면 짧은 후보 구간에서 들리는 말이 양옆 자막에 이미 있는지도 검사합니다. 대상은 원본이 남은 완료 회의입니다. 전사문은 보존하며, 화면에 재검사 전후의 후보 수와 원음을 들을 수 있는 구간이 표시됩니다.

이전 버전과 같은 화면이 계속 열리면 별도로 실행 중이던 서버가 있는지 확인합니다. 새 서버의 `/api/openapi.json`에는 마이크 재검사 요청의 선택 매개변수 `verify_short_speech`가 있습니다. 마이크·상대방이 한 채널로 합쳐진 녹음이나 원본이 만료된 회의에서는 분리 트랙 재검사를 제공할 수 없습니다.
