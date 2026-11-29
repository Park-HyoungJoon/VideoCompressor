import ctypes
from ctypes import wintypes
import json
import os
import subprocess
import sys

# 화질 프리셋 정의 (AMD AMF CQP 기준 및 타 인코더 매핑)
QUALITY_PRESETS = {
    "high": {
        "name": "고화질 우선 (원본급 화질, 용량 약 60~75% 감소)",
        "qp": ("19", "21", "23"),
        "est_hevc_ratio": 0.65,
    },
    "balanced": {
        "name": "균형 모드 (추천 - 화질 유지 + 용량 약 80~85% 감소)",
        "qp": ("22", "24", "26"),
        "est_hevc_ratio": 0.45,
    },
    "compact": {
        "name": "극한 압축 (최소 용량 우선, 용량 약 90% 감소)",
        "qp": ("25", "27", "29"),
        "est_hevc_ratio": 0.30,
    },
}

# 하드웨어 / 소프트웨어 인코더 후보 정의 (우선순위 순)
ENCODER_CANDIDATES = [
    ("hevc_amf", "AMD AMF (H.265)"),
    ("hevc_nvenc", "NVIDIA NVENC (H.265)"),
    ("hevc_qsv", "Intel QSV (H.265)"),
    ("libx265", "CPU x265 (폴백)"),
]

# Windows Shell 휴지통 이동 상수
FO_DELETE = 3
FOF_ALLOWUNDO = 0x0040
FOF_NOCONFIRMATION = 0x0010
FOF_SILENT = 0x0004
FOF_NOERRORUI = 0x0400


class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", wintypes.LPCWSTR),
        ("pTo", wintypes.LPCWSTR),
        ("fFlags", wintypes.WORD),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", wintypes.LPVOID),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


def resource_path(relative_path: str) -> str:
    """개발 환경(.py)과 PyInstaller(.exe) 환경 모두에서 리소스 파일 경로를 찾습니다."""
    base_path = getattr(
        sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))
    )
    return os.path.join(base_path, relative_path)


def is_already_compressed_file(file_path: str) -> bool:
    """확장자를 제외한 파일명 끝이 '_compressed'인 결과 파일인지 판별합니다."""
    stem, _ = os.path.splitext(os.path.basename(file_path))
    return stem.lower().endswith("_compressed")


def send_to_recycle_bin(file_path: str) -> tuple[bool, str]:
    """Windows 휴지통으로 파일을 이동합니다."""
    if not os.path.exists(file_path):
        return False, "원본 파일 없음"

    abs_path = os.path.abspath(file_path)
    p_from = abs_path + "\0\0"

    file_op = SHFILEOPSTRUCTW()
    file_op.hwnd = None
    file_op.wFunc = FO_DELETE
    file_op.pFrom = p_from
    file_op.pTo = None
    file_op.fFlags = (
        FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
    )
    file_op.fAnyOperationsAborted = False
    file_op.hNameMappings = None
    file_op.lpszProgressTitle = None

    try:
        res = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(file_op))
        if res == 0 and not file_op.fAnyOperationsAborted:
            return True, "원본 휴지통 이동 완료"
        return False, f"휴지통 이동 코드({res})"
    except Exception as e:
        return False, f"휴지통 이동 오류({e})"


def get_compiled_encoders() -> set[str]:
    """현재 ffmpeg 바이너리에 포함된 인코더 이름 목록을 조회합니다."""
    try:
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        found = set()
        for line in res.stdout.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1] in {
                enc for enc, _ in ENCODER_CANDIDATES
            }:
                found.add(parts[1])
        return found
    except Exception:
        return set()


def is_encoder_usable(encoder_name: str) -> bool:
    """짧은 더미 프레임을 인코딩해 실제 하드웨어/드라이버에서 동작 가능한지 검증합니다."""
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=128x128:r=30:d=0.2",
        "-c:v",
        encoder_name,
        "-f",
        "null",
        "-",
    ]
    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return res.returncode == 0
    except Exception:
        return False


def detect_best_encoders() -> list[tuple[str, str]]:
    """현재 PC에서 실제 사용 가능한 H.265 인코더 목록을 우선순위대로 반환합니다."""
    compiled = get_compiled_encoders()
    usable = []
    for enc, label in ENCODER_CANDIDATES:
        if compiled and enc not in compiled:
            continue
        if is_encoder_usable(enc):
            usable.append((enc, label))

    if not usable:
        usable.append(("libx265", "CPU x265 (폴백)"))
    return usable


def build_video_encode_args(
    encoder: str, preset_key: str, target_pix_fmt: str, color_info: dict
) -> list[str]:
    """선택된 인코더(AMD AMF / NVIDIA NVENC / Intel QSV / CPU x265)에 맞는 옵션을 생성합니다."""
    qp_map = {
        "high": ("19", "21", "23", "19", "slow"),
        "balanced": ("22", "24", "26", "23", "medium"),
        "compact": ("25", "27", "29", "27", "fast"),
    }
    qp_i, qp_p, qp_b, crf_or_q, cpu_preset = qp_map.get(
        preset_key, qp_map["balanced"]
    )

    args = ["-c:v", encoder]

    if encoder == "hevc_amf":
        args += [
            "-quality",
            "quality",
            "-rc",
            "cqp",
            "-qp_i",
            qp_i,
            "-qp_p",
            qp_p,
            "-qp_b",
            qp_b,
        ]
    elif encoder == "hevc_nvenc":
        nv_preset = {"high": "p6", "balanced": "p5", "compact": "p4"}.get(
            preset_key, "p5"
        )
        args += [
            "-preset",
            nv_preset,
            "-rc",
            "constqp",
            "-qp",
            qp_p,
        ]
    elif encoder == "hevc_qsv":
        qsv_preset = {
            "high": "slow",
            "balanced": "medium",
            "compact": "veryfast",
        }.get(preset_key, "medium")
        args += [
            "-preset",
            qsv_preset,
            "-q",
            qp_p,
        ]
    else:  # libx265
        args += [
            "-crf",
            crf_or_q,
            "-preset",
            cpu_preset,
        ]

    if target_pix_fmt:
        pix = (
            "yuv420p10le"
            if (encoder == "libx265" and target_pix_fmt == "p010le")
            else target_pix_fmt
        )
        args += ["-pix_fmt", pix]

    if color_info.get("colorspace") and color_info["colorspace"] != "unknown":
        args += ["-colorspace", color_info["colorspace"]]
    if (
        color_info.get("color_primaries")
        and color_info["color_primaries"] != "unknown"
    ):
        args += ["-color_primaries", color_info["color_primaries"]]
    if color_info.get("color_trc") and color_info["color_trc"] != "unknown":
        args += ["-color_trc", color_info["color_trc"]]

    return args


def check_skip_before_encode(
    file_path: str, preset_key: str
) -> tuple[bool, str]:
    """
    변환 전에 파일 깨짐/손상 위험이나 용량 증가 가능성을 점검합니다.
    팝업 없이 자동으로 건너뛸지 여부를 반환합니다.
    """
    if not os.path.exists(file_path) or os.path.getsize(file_path) == 0:
        return True, "파일 손상/빈 파일: 크기가 0이거나 파일이 존재하지 않음"

    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        file_path,
    ]
    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if res.returncode != 0 or not res.stdout.strip():
            err_msg = (res.stderr or "스트림 정보를 읽을 수 없음").strip()
            return True, f"파일 깨짐/손상 의심: {err_msg[:80]}"
        info = json.loads(res.stdout)
    except Exception as e:
        return True, f"파일 분석 실패(손상 의심): {str(e)[:80]}"

    fmt = info.get("format", {})
    try:
        duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0

    video_stream = next(
        (s for s in info.get("streams", []) if s.get("codec_type") == "video"),
        None,
    )
    if not video_stream:
        return True, "파일 깨짐/비정상: 비디오 스트림이 없음"

    codec = (video_stream.get("codec_name") or "").strip().lower()
    width = int(video_stream.get("width") or 0)
    height = int(video_stream.get("height") or 0)

    if not codec or codec in ("unknown", "none") or duration <= 0:
        return True, "파일 깨짐/비정상: 코덱 또는 재생 길이 정보를 읽을 수 없음"

    if width <= 0 or height <= 0:
        return True, f"파일 깨짐/비정상: 해상도 정보({width}x{height})가 유효하지 않음"

    size_bytes = os.path.getsize(file_path)
    bitrate_mbps = (size_bytes * 8.0) / (duration * 1_000_000.0)
    max_pix = max(width, height)

    if max_pix >= 3840:
        hevc_floor_mbps = 12.0
    elif max_pix >= 2560:
        hevc_floor_mbps = 7.0
    elif max_pix >= 1920:
        hevc_floor_mbps = 4.0
    else:
        hevc_floor_mbps = 2.5

    ratio = QUALITY_PRESETS[preset_key]["est_hevc_ratio"]
    if codec in ("hevc", "h265", "av1") and bitrate_mbps <= hevc_floor_mbps / max(
        ratio, 0.25
    ):
        return (
            True,
            f"용량 증가 예상: 이미 {codec.upper()} 저비트레이트({bitrate_mbps:.1f}Mbps) 파일",
        )

    if bitrate_mbps <= 1.5:
        return (
            True,
            f"용량 증가 예상: 원본 비트레이트({bitrate_mbps:.1f}Mbps)가 매우 낮음",
        )

    return False, ""