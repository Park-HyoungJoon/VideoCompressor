import json
import os
import re
import subprocess
from PySide6.QtCore import QThread, Signal
from probe_utils import build_video_encode_args, send_to_recycle_bin


class EncodeWorker(QThread):
    """백그라운드에서 감지/선택된 인코더(AMD/NVIDIA/Intel/CPU)로 영상을 압축하는 스레드"""

    progress_signal = Signal(int, int, str)
    finished_signal = Signal(int, str, str, str)

    def __init__(
        self,
        row: int,
        input_path: str,
        output_path: str,
        preset_key: str,
        send_orig_to_trash: bool,
        encoder_chain: list[str] | None = None,
    ):
        super().__init__()
        self.row = row
        self.input_path = input_path
        self.output_path = output_path
        self.preset_key = preset_key
        self.send_orig_to_trash = send_orig_to_trash
        self.encoder_chain = encoder_chain or ["hevc_amf", "libx265"]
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

    def _map_pix_fmt(self, pix_fmt: str) -> str:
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

    def _run_ffmpeg_once(
        self,
        encoder: str,
        duration: float,
        target_pix_fmt: str,
        color_info: dict,
        orig_bytes: int,
    ) -> tuple[str, str]:
        """단일 인코더로 인코딩을 수행하고 (상태코드, 상세메시지)를 반환합니다."""
        video_args = build_video_encode_args(
            encoder, self.preset_key, target_pix_fmt, color_info
        )
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            self.input_path,
            *video_args,
            "-c:a",
            "copy",
            self.output_path,
        ]

        early_skipped_larger = False
        time_pattern = re.compile(r"time=(\d+):(\d+):(\d+\.\d+)")

        self.process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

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
                    self.row, percent, f"변환 중 [{encoder}] ({percent}%)"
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
        rc = self.process.returncode
        self.process = None

        if early_skipped_larger:
            self._cleanup_output_file()
            orig_mb = orig_bytes / (1024 * 1024)
            return (
                "early_larger",
                f"진행 중 예상 용량이 원본({orig_mb:.0f}MB) 초과로 조기 중단 및 삭제됨",
            )

        if self._is_cancelled:
            self._cleanup_output_file()
            return "cancelled", ""

        if rc == 0 and os.path.exists(self.output_path):
            return "encoded", ""

        self._cleanup_output_file()
        return "encode_failed", f"{encoder} 인코딩 실패(코드 {rc})"

    def run(self):
        duration = self.get_duration()
        color_info = self.get_video_color_info()
        target_pix_fmt = self._map_pix_fmt(color_info["pix_fmt"])
        orig_bytes = (
            os.path.getsize(self.input_path)
            if os.path.exists(self.input_path)
            else 0
        )

        try:
            final_state = "encode_failed"
            last_err_detail = ""
            used_encoder = self.encoder_chain[-1]

            for idx, enc in enumerate(self.encoder_chain):
                used_encoder = enc
                state, detail = self._run_ffmpeg_once(
                    enc, duration, target_pix_fmt, color_info, orig_bytes
                )
                if state in ("encoded", "early_larger", "cancelled"):
                    final_state = state
                    last_err_detail = detail
                    break

                last_err_detail = detail
                if idx < len(self.encoder_chain) - 1:
                    self._cleanup_output_file()

            if final_state == "early_larger":
                self.finished_signal.emit(
                    self.row,
                    "skipped_larger",
                    "건너뜀 (조기 감지: 용량 증가)",
                    last_err_detail,
                )
                return

            if final_state == "cancelled":
                self.finished_signal.emit(self.row, "cancelled", "취소됨", "")
                return

            if final_state == "encoded" and os.path.exists(self.output_path):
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
                    f"완료 [{used_encoder}] ({orig_mb:.0f}MB → {new_mb:.0f}MB, -{ratio:.1f}%){trash_note}",
                    "",
                )
            else:
                self.finished_signal.emit(
                    self.row,
                    "error",
                    "건너뜀 (인코딩 오류)",
                    last_err_detail or "파일 손상 또는 지원되지 않는 스트림",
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