# 🎬 초고속 용량 압축기 

약 **5TB(수만 개 파일) 규모의 대용량 영상을 화질 손실 없이 효율적으로 압축**하기 위해 설계·개발한 일괄 인코딩 데스크톱 애플리케이션입니다.

단순한 FFmpeg 래퍼(Wrapper)를 넘어, **20,000개 이상의 대규모 대기열 환경에서 발생하는 UI 프리징, 디스크 I/O 병목, 무의미한 재인코딩(용량 증가) 문제**를 직접 측정하고 해결하는 데 초점을 맞추어 구현했습니다.

---

## 📌 프로젝트 개요

* **개발 배경:** 수 테라바이트 단위의 대용량 로컬 영상 라이브러리를 정리하면서 기존 수동 인코딩 도구의 느린 처리 속도와 대량 대기열 관리 한계를 해결하고자 개발
* **핵심 목표:**
  * 하드웨어 가속 및 멀티 워커(동시 실행)를 통한 처리 속도 극대화
  * 원본의 **8-bit / 10-bit 픽셀 포맷 및 색공간 메타데이터** 보존
  * 수일에 걸친 장기 연속 작업에서도 중단 없이 이어할 수 있는 상태 저장·복구 아키텍처 구축
  * 유지보수를 위한 기능별 모듈 분리(`probe_utils.py`, `worker.py`, `ui.py`, `main.py`)

---

## 📁 프로젝트 구조

```text
video_compressor/
├── main.py          # 애플리케이션 진입점 (QApplication 초기화 및 실행)
├── ui.py            # 메인 윈도우, 테이블 큐, 순차 스케줄러, 상태 저장·복구, 트레이/토스트 UI
├── worker.py        # 백그라운드 인코딩 워커 (ffprobe 메타데이터 추출, hevc_amf 실행, 조기 중단)
└── probe_utils.py   # 화질 프리셋, 리소스 경로 해결, 파일 필터, 휴지통 이동, 사전 점검 로직


```

🛠 기술 스택

구분,기술 및 도구
Language,Python 3
GUI Framework,PySide6 (Qt for Python)
Media Engine,"FFmpeg (hevc_amf CQP), FFprobe"
System / OS API,"Windows Shell API (SHFileOperationW 휴지통 안전 이동), subprocess"
Build & Packaging,PyInstaller (--onefile --windowed)



✨ 주요 기능
재귀적 멀티 폴더 드래그 앤 드롭: 여러 폴더와 파일을 한 번에 드래그하면 하위 디렉터리(os.walk)를 자동 탐색하고, 이미 압축된 결과물(*_compressed)은 자동 필터링합니다.

화질/압축률 프리셋 & 색공간 유지: 고화질(QP 19/21/23), 균형(QP 22/24/26), 극한 압축(QP 25/27/29) 프리셋을 지원하며, 원본의 10-bit(p010le) 및 색공간(colorspace, color_primaries, color_trc)을 자동 감지해 유지합니다.

이중 용량 증가 방지 (사전 예측 + 인코딩 중 조기 감지):

인코딩 전 ffprobe로 코덱·해상도·비트레이트를 분석해 손상 파일이나 이미 저비트레이트인 HEVC/AV1 파일을 자동 건너뜁니다.

인코딩 도중에도 진행률 25% 및 8초 경과 시점부터 예상 최종 용량을 실시간 추정해 원본의 1.10배를 초과하면 즉시 프로세스를 종료하고 임시 파일을 정리합니다.

시스템 트레이 상주 및 비침투 알림: 창 닫기(X) 시 백그라운드 트레이로 전환되며, 전체 대기열 완료 시 포커스를 빼앗지 않는 우측 하단 토스트 배너(WA_ShowWithoutActivating)로 결과를 알립니다.

원본 안전 보호: 압축 성공 및 용량 감소가 검증된 경우에만 선택적으로 Windows 휴지통으로 이동하며, 실패·취소 시에는 미완성 출력 파일만 제거합니다.

🔥 핵심 트러블슈팅 및 성능 최적화 (Troubleshooting)
대규모 실사용 데이터(5TB, 약 20,000개 파일)를 처리하면서 마주친 병목과 이를 해결한 과정입니다.

1. 20,000개 파일 대기열 시작 시 UI 프리징(응답 없음) 해결
문제 상황:

동시 인코딩 개수를 2개로 제한했음에도 작업 시작 버튼을 누르면 화면이 수십 초 이상 멈추는 현상 발생.

원인 분석:

시작 직후 메인 UI 스레드에서 대기열 전체(20,000행)를 순회하며 동기적으로 ffprobe 프로세스를 생성해 사전 전수조사를 수행하고, 대량 위젯 갱신과 JSON 전체 직렬화를 동시에 실행한 것이 원인이었습니다.

해결 방법:

일괄 전수조사를 제거하고 schedule_next()에서 실제 실행 차례가 된 상위 항목만 순차 검사하도록 구조를 전환했습니다.

앞단에 건너뛸 파일이 연속될 때도 메인 스레드가 점유되지 않도록 틱당 최대 검사 수를 제한(max_scan_per_tick = 25)하고 QTimer.singleShot으로 이벤트 루프에 제어권을 양보했습니다.

대량 드롭 및 복원 시 table.setUpdatesEnabled(False)를 적용해 렌더링 비용을 절감했습니다.

결과: 20,000개 이상 목록에서도 작업 시작 클릭 즉시 지연 없이 인코딩 워커가 가동되도록 개선했습니다.

2. 장기 연속 작업 중 빈번한 디스크 I/O 병목 및 상태 파일 손상 방지
문제 상황:

수만 개 파일을 며칠에 걸쳐 처리할 때 작업이 끝날 때마다 전체 대기열 상태를 JSON으로 즉시 저장하면서 디스크 I/O 부하가 누적되고, 강제 종료 시 상태 파일이 깨질 위험이 존재했습니다.

해결 방법:

QTimer 기반 2.5초 디바운스(schedule_state_save)를 도입해 짧은 시간 내 연속 발생하는 완료/건너뜀 이벤트를 묶어서 저장하도록 최적화했습니다.

임시 파일(.tmp)에 먼저 기록한 뒤 os.replace()로 원자적 교체(Atomic Write)를 수행해 예기치 않은 종료 시에도 기존 compressor_queue_state.json의 무결성을 보장했습니다.

앱 재실행 시 기존 변환 중 상태였던 항목은 자동으로 예약됨 (대기 중)으로 복원해 중단 지점부터 재개할 수 있게 설계했습니다.

3. 이미 압축된 영상의 역압축(용량 증가) 시간 낭비 개선
문제 상황:

이미 고효율 코덱(HEVC/AV1)이나 낮은 비트레이트로 인코딩된 영상을 끝까지 재인코딩한 뒤 용량이 커진 것을 확인하고 삭제하느라 GPU 시간과 전력이 낭비되었습니다.

해결 방법:

1단계(사전 필터링): ffprobe 메타데이터로 해상도 대비 비트레이트 하한선을 계산해 역압축 가능성이 높은 파일을 사전 제외했습니다.

2단계(인코딩 중 조기 중단): 앞부분 고모션 구간 편차로 인한 오탐을 줄이기 위해 진행률 25% 이상 및 8초 경과 시점부터 현재 출력 크기 / 진행률로 최종 용량을 추정하고, 원본 대비 1.10배 초과 시 즉시 terminate() 및 출력 파일을 삭제하도록 구현했습니다.

4. PySide6 열거형(Enum) 네임스페이스 호환성 및 PyInstaller 패키징 이슈 해결
문제 상황:

PySide6 환경에서 Qt.WA_ShowWithoutActivating 등 구버전 스타일 속성 참조로 AttributeError가 발생하고, --onefile 재빌드 시 기존 백그라운드 프로세스 잔존으로 WinError 5 (액세스 거부) 및 OneDrive 동기화 간섭 발생.

해결 방법:

PySide6 표준 네임스페이스(Qt.WidgetAttribute, Qt.WindowType, Qt.GlobalColor, QHeaderView.ResizeMode)로 전면 정비했습니다.

개발 환경(.py)과 단일 실행 파일(sys._MEIPASS) 모두에서 아이콘 등 리소스를 안전하게 로드하는 resource_path() 유틸리티를 분리했습니다.


🚀 설치 및 실행 방법
1. 사전 요구사항
OS: Windows 10 / 11

Hardware: AMD Radeon GPU (VCN / AMF H.265 인코딩 지원)

External Tools: ffmpeg 및 ffprobe 설치 후 시스템 환경 변수(PATH) 등록

2. 실행
```
# 의존성 설치
pip install PySide6

# 애플리케이션 실행
python main.py
```

3. 단일 실행 파일(.exe) 빌드
```
터미널

pyinstaller --onefile --windowed --clean --paths . --name "Video2X_Compressor" main.py
```

4. 파일 빌드 후
   https://www.gyan.dev/ffmpeg/builds/ -> release builds에서 ffmpeg-release-essentials.zip 파일을 다운 -> 파일 내 bin 폴더에 있는 ffmpeg.exe , ffprobe.exe파일을 빌드 후 생성된 dist 폴더에 넣어야합니다.

