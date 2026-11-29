import json
import os
import re
import subprocess
from PySide6.QtCore import QThread, Signal
from probe_utils import QUALITY_PRESETS, send_to_recycle_bin


class EncodeWorker(QThread):
    """백그라운드에서 AMD AMF 하드웨어 가속으로 영상을 압축하는 스레드"""

    progress_signal = Signal(int, int, str)
    finished_signal = Signal(int, str, str, str)

    def __init__(
        self,
        row: int,
        input_path: str,
        output_path: str,
        preset_key: str,
        send_orig_to_trash: bool,
    ):
        super().__init__()
        self.row = row
        self.input_path = input_path
        self.output_path = output_path
        self.preset_key = preset_key
        self.send_orig_to_trash = send_orig_to_trash
        self.process = None
        self._is_cancelled = False

    def get_duration(self) -> float:
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            self.input_path,
        ]
        try:
            result = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return float(result.stdout.strip())
        except Exception:
            return 0.0

    def get_video_color_info(self) -> dict:
        """원본 영상의 픽셀 포맷(8-bit/10-bit) 및 색공간 메타데이터를 추출합니다."""
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=pix_fmt,color_space,color_primaries,color_transfer",
            "-of",
            "json",
            self.input_path,
        ]
        default_info = {
            "pix_fmt": "",
            "colorspace": "",
            "color_primaries": "",
            "color_trc": "",
        }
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
            data = json.loads(res.stdout)
            streams = data.get("streams", [])
            if not streams:
                return default_info

            s = streams[0]
            return {
                "pix_fmt": (s.get("pix_fmt") or "").strip(),
                "colorspace": (s.get("color_space") or "").strip(),
                "color_primaries": (s.get("color_primaries") or "").strip(),
                "color_trc": (s.get("color_transfer") or "").strip(),
            }
        except Exception:
            return default_info

    def _map_pix_fmt_for_amf(self, pix_fmt: str) -> str:
        lower_fmt = pix_fmt.lower()
        if not lower_fmt or lower_fmt == "unknown":
            return ""
        if "10le" in lower_fmt or "p010" in lower_fmt:
            return "p010le"
        if lower_fmt in ("yuv420p", "nv12"):
            return "yuv420p"
        return pix_fmt

    def _cleanup_output_file(self):
        if os.path.exists(self.output_path):
            try:
                os.remove(self.output_path)
            except Exception:
                pass

    def run(self):
        duration = self.get_duration()
        color_info = self.get_video_color_info()
        target_pix_fmt = self._map_pix_fmt_for_amf(color_info["pix_fmt"])
        qp_i, qp_p, qp_b = QUALITY_PRESETS[self.preset_key]["qp"]

        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            self.input_path,
            "-c:v",
            "hevc_amf",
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

        if target_pix_fmt:
            cmd += ["-pix_fmt", target_pix_fmt]

        if color_info["colorspace"] and color_info["colorspace"] != "unknown":
            cmd += ["-colorspace", color_info["colorspace"]]
        if (
            color_info["color_primaries"]
            and color_info["color_primaries"] != "unknown"
        ):
            cmd += ["-color_primaries", color_info["color_primaries"]]
        if color_info["color_trc"] and color_info["color_trc"] != "unknown":
            cmd += ["-color_trc", color_info["color_trc"]]

        cmd += [
            "-c:a",
            "copy",
            self.output_path,
        ]

        orig_bytes = (
            os.path.getsize(self.input_path)
            if os.path.exists(self.input_path)
            else 0
        )
        early_skipped_larger = False

        try:
            self.process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                universal_newlines=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )

            time_pattern = re.compile(r"time=(\d+):(\d+):(\d+\.\d+)")

            for line in self.process.stdout:
                if self._is_cancelled:
                    self.process.terminate()
                    break

                match = time_pattern.search(line)
                if match and duration > 0:
                    h, m, s = map(float, match.groups())
                    current_sec = h * 3600 + m * 60 + s
                    progress_ratio = min(current_sec / duration, 0.99)
                    percent = min(int(progress_ratio * 100), 99)
                    self.progress_signal.emit(
                        self.row, percent, f"변환 중 ({percent}%)"
                    )

                    # 진행률 25% 이상, 8초 이상 경과 시점부터 예상 용량 증가 조기 판별
                    if (
                        orig_bytes > 0
                        and progress_ratio >= 0.25
                        and current_sec >= 8.0
                        and os.path.exists(self.output_path)
                    ):
                        try:
                            cur_out_bytes = os.path.getsize(self.output_path)
                            projected_bytes = cur_out_bytes / progress_ratio
                            if cur_out_bytes >= orig_bytes or projected_bytes > (
                                orig_bytes * 1.10
                            ):
                                early_skipped_larger = True
                                self._is_cancelled = True
                                self.process.terminate()
                                break
                        except OSError:
                            pass

            self.process.wait()

            if early_skipped_larger:
                self._cleanup_output_file()
                orig_mb = orig_bytes / (1024 * 1024)
                self.finished_signal.emit(
                    self.row,
                    "skipped_larger",
                    "건너뜀 (조기 감지: 용량 증가)",
                    f"진행 중 예상 용량이 원본({orig_mb:.0f}MB) 초과로 조기 중단 및 삭제됨",
                )
                return

            if self._is_cancelled:
                self._cleanup_output_file()
                self.finished_signal.emit(self.row, "cancelled", "취소됨", "")
                return

            if self.process.returncode == 0 and os.path.exists(
                self.output_path
            ):
                new_bytes = os.path.getsize(self.output_path)
                orig_mb = orig_bytes / (1024 * 1024)
                new_mb = new_bytes / (1024 * 1024)

                if new_bytes >= orig_bytes:
                    self._cleanup_output_file()
                    reason = f"용량 증가/동일 ({orig_mb:.0f}MB → {new_mb:.0f}MB)로 압축본 삭제됨"
                    self.finished_signal.emit(
                        self.row,
                        "skipped_larger",
                        "건너뜀 (용량 증가)",
                        reason,
                    )
                    return

                ratio = (1 - (new_bytes / orig_bytes)) * 100
                trash_note = ""
                if self.send_orig_to_trash:
                    ok, trash_msg = send_to_recycle_bin(self.input_path)
                    trash_note = f" / {trash_msg}"

                self.progress_signal.emit(self.row, 100, "완료")
                self.finished_signal.emit(
                    self.row,
                    "success",
                    f"완료 ({orig_mb:.0f}MB → {new_mb:.0f}MB, -{ratio:.1f}%){trash_note}",
                    "",
                )
            else:
                self._cleanup_output_file()
                self.finished_signal.emit(
                    self.row,
                    "error",
                    "건너뜀 (인코딩 오류)",
                    "파일 손상 또는 비표준 스트림으로 인코딩 실패",
                )

        except Exception as e:
            self._cleanup_output_file()
            self.finished_signal.emit(
                self.row, "error", f"실패: {str(e)}", str(e)
            )

    def cancel(self):
        self._is_cancelled = True
        if self.process:
            self.process.terminate()