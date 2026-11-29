import json
import os
import subprocess
import sys
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QDragEnterEvent, QDropEvent, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QSystemTrayIcon,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from probe_utils import (
    ENCODER_CANDIDATES,
    QUALITY_PRESETS,
    check_skip_before_encode,
    detect_best_encoders,
    is_already_compressed_file,
    resource_path,
)
from worker import EncodeWorker


class ToastNotification(QWidget):
    """모든 파일 변환 완료 시 화면 우측 하단에 살짝 뜨는 알림 배너"""

    def __init__(self, parent=None):
        super().__init__(
            parent,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.X11BypassWindowManagerHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        card = QFrame()
        card.setStyleSheet("""
            QFrame {
                background-color: #1f2937;
                border: 1px solid #10b981;
                border-radius: 10px;
            }
            QLabel {
                color: #f9fafb;
                border: none;
                background: transparent;
            }
        """)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(16, 12, 16, 12)
        card_layout.setSpacing(4)

        self.title_lbl = QLabel("✅ 모든 변환 작업 완료")
        self.title_lbl.setStyleSheet(
            "font-size: 14px; font-weight: bold; color: #34d399;"
        )
        self.msg_lbl = QLabel("대기열의 모든 영상 처리가 끝났습니다.")
        self.msg_lbl.setStyleSheet("font-size: 12px; color: #e5e7eb;")

        card_layout.addWidget(self.title_lbl)
        card_layout.addWidget(self.msg_lbl)
        layout.addWidget(card)

        self.hide_timer = QTimer(self)
        self.hide_timer.setSingleShot(True)
        self.hide_timer.timeout.connect(self.hide)

    def show_toast(self, title: str, message: str, duration_ms: int = 3800):
        self.title_lbl.setText(title)
        self.msg_lbl.setText(message)
        self.adjustSize()

        screen = QApplication.primaryScreen()
        if screen:
            avail = screen.availableGeometry()
            x = avail.right() - self.width() - 20
            y = avail.bottom() - self.height() - 24
            self.move(max(x, 0), max(y, 0))

        self.show()
        self.raise_()
        self.hide_timer.start(duration_ms)


class VideoCompressorApp(QMainWindow):

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Video2X 초고속 용량 압축기 (Auto GPU / H.265)")
        self.resize(1240, 660)
        self.setAcceptDrops(True)

        self.workers = {}
        self.is_queue_running = False
        self._allow_quit = False
        self.completed_count = 0
        self.skipped_count = 0
        self._state_dirty = False
        self.detected_encoders = []

        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.timeout.connect(self.save_queue_state_now)

        self.toast = ToastNotification()
        self.apply_stylesheet()
        self.init_ui()
        self.init_tray()
        self.refresh_detected_encoders(show_status=False)
        self.load_queue_state()

    def get_state_file_path(self) -> str:
        base_dir = (
            os.path.dirname(sys.executable)
            if getattr(sys, "frozen", False)
            else os.path.dirname(os.path.abspath(__file__))
        )
        return os.path.join(base_dir, "compressor_queue_state.json")

    def refresh_detected_encoders(self, show_status: bool = True):
        """현재 PC에서 사용 가능한 GPU/CPU 인코더를 자동 감지합니다."""
        self.detected_encoders = detect_best_encoders()
        usable_names = ", ".join(name for name, _ in self.detected_encoders)
        self.encoder_info_lbl.setText(f"감지된 인코더: {usable_names}")
        if show_status:
            self.toast.show_toast(
                "🔍 인코더 감지 완료",
                f"사용 가능: {usable_names}",
                duration_ms=2800,
            )

    def get_encoder_chain(self) -> list[str]:
        """선택한 모드 또는 자동 감지 결과에 따른 인코더 실행 순서(폴백 포함)를 반환합니다."""
        selected_mode = self.encoder_combo.currentData()
        detected_codes = [enc for enc, _ in self.detected_encoders]

        if selected_mode and selected_mode != "auto":
            chain = [selected_mode]
            for fallback_enc in detected_codes + ["libx265"]:
                if fallback_enc not in chain:
                    chain.append(fallback_enc)
            return chain

        chain = list(detected_codes)
        if "libx265" not in chain:
            chain.append("libx265")
        return chain

    def schedule_state_save(self, delay_ms: int = 2500):
        self._state_dirty = True
        self.save_timer.start(delay_ms)

    def save_queue_state_now(self):
        if not self._state_dirty and not self.save_timer.isActive():
            return
        self.save_timer.stop()
        self._state_dirty = False

        items = []
        for r in range(self.table.rowCount()):
            name_item = self.table.item(r, 0)
            status_item = self.table.item(r, 3)
            reason_item = self.table.item(r, 4)
            out_item = self.table.item(r, 5)
            pbar = self.get_progressbar(r)

            if not name_item:
                continue

            input_path = name_item.data(Qt.ItemDataRole.UserRole) or ""
            output_path = (
                out_item.data(Qt.ItemDataRole.UserRole) if out_item else ""
            )
            status_text = (
                status_item.text() if status_item else "예약됨 (대기 중)"
            )

            if status_text.startswith("변환 중") or status_text == "준비 중...":
                status_text = "예약됨 (대기 중)"
                percent = 0
            else:
                percent = pbar.value() if pbar else 0

            items.append({
                "input_path": input_path,
                "output_path": output_path,
                "percent": percent,
                "status": status_text,
                "reason": reason_item.text() if reason_item else "-",
            })

        data = {
            "preset": self.get_selected_preset(),
            "concurrent": self.concurrent_spin.value(),
            "trash": self.trash_checkbox.isChecked(),
            "encoder_mode": self.encoder_combo.currentData() or "auto",
            "items": items,
        }

        try:
            state_path = self.get_state_file_path()
            tmp_path = state_path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, state_path)
        except Exception:
            pass

    def load_queue_state(self):
        state_path = self.get_state_file_path()
        if not os.path.exists(state_path):
            return

        try:
            with open(state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return

        preset = data.get("preset")
        if preset == "high":
            self.radio_high.setChecked(True)
        elif preset == "compact":
            self.radio_compact.setChecked(True)
        else:
            self.radio_balanced.setChecked(True)

        if "concurrent" in data:
            self.concurrent_spin.setValue(int(data["concurrent"]))
        if "trash" in data:
            self.trash_checkbox.setChecked(bool(data["trash"]))

        saved_mode = data.get("encoder_mode", "auto")
        idx = self.encoder_combo.findData(saved_mode)
        if idx >= 0:
            self.encoder_combo.setCurrentIndex(idx)

        items = data.get("items", [])
        if not items:
            return

        self.table.setUpdatesEnabled(False)
        try:
            for item in items:
                in_path = item.get("input_path", "")
                if not in_path:
                    continue

                row = self.table.rowCount()
                self.table.insertRow(row)
                self.table.setRowHeight(row, 40)

                file_name = os.path.basename(in_path)
                size_text = (
                    f"{os.path.getsize(in_path) / (1024 * 1024):.1f} MB"
                    if os.path.exists(in_path)
                    else "휴지통/이동됨"
                )
                out_path = item.get("output_path", "")
                status_text = item.get("status", "예약됨 (대기 중)")
                reason_text = item.get("reason", "-")
                percent = int(item.get("percent", 0))

                name_item = QTableWidgetItem(file_name)
                name_item.setData(Qt.ItemDataRole.UserRole, in_path)

                size_item = QTableWidgetItem(size_text)
                size_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

                pbar = QProgressBar()
                pbar.setRange(0, 100)
                pbar.setValue(percent)
                pbar.setFormat(
                    "건너뜀" if status_text.startswith("건너뜀") else "%p%"
                )
                pbar_container = QWidget()
                pbar_layout = QHBoxLayout(pbar_container)
                pbar_layout.setContentsMargins(6, 4, 6, 4)
                pbar_layout.addWidget(pbar)

                status_item = QTableWidgetItem(status_text)
                status_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

                reason_item = QTableWidgetItem(reason_text)

                out_item = QTableWidgetItem(out_path)
                out_item.setData(Qt.ItemDataRole.UserRole, out_path)

                folder_btn = QPushButton("폴더 열기")
                folder_btn.setObjectName("FolderBtn")
                folder_btn.clicked.connect(
                    lambda checked=False, p=out_path: self.open_output_folder(
                        p
                    )
                )
                btn_container = QWidget()
                btn_layout = QHBoxLayout(btn_container)
                btn_layout.setContentsMargins(4, 2, 4, 2)
                btn_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
                btn_layout.addWidget(folder_btn)

                self.table.setItem(row, 0, name_item)
                self.table.setItem(row, 1, size_item)
                self.table.setCellWidget(row, 2, pbar_container)
                self.table.setItem(row, 3, status_item)
                self.table.setItem(row, 4, reason_item)
                self.table.setItem(row, 5, out_item)
                self.table.setCellWidget(row, 6, btn_container)
        finally:
            self.table.setUpdatesEnabled(True)

    def create_tray_icon(self) -> QIcon:
        for candidate in (
            resource_path("icon.ico"),
            os.path.join(os.getcwd(), "icon.ico"),
        ):
            if candidate and os.path.exists(candidate):
                icon = QIcon(candidate)
                if not icon.isNull():
                    return icon

        pixmap = QPixmap(32, 32)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(Qt.GlobalColor.blue)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(2, 2, 28, 28)
        painter.setPen(Qt.GlobalColor.white)
        font = painter.font()
        font.setBold(True)
        font.setPointSize(11)
        painter.setFont(font)
        painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "2X")
        painter.end()
        return QIcon(pixmap)

    def init_tray(self):
        app_icon = self.create_tray_icon()
        self.setWindowIcon(app_icon)

        self.tray_icon = QSystemTrayIcon(self)
        self.tray_icon.setIcon(app_icon)
        self.tray_icon.setToolTip("Video2X 초고속 용량 압축기")

        tray_menu = QMenu(self)
        open_action = QAction("창 열기", self)
        open_action.triggered.connect(self.restore_from_tray)
        quit_action = QAction("완전 종료", self)
        quit_action.triggered.connect(self.quit_application)

        tray_menu.addAction(open_action)
        tray_menu.addSeparator()
        tray_menu.addAction(quit_action)

        self.tray_icon.setContextMenu(tray_menu)
        self.tray_icon.activated.connect(self.on_tray_activated)
        self.tray_icon.show()

    def on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.restore_from_tray()

    def restore_from_tray(self):
        self.showNormal()
        self.activateWindow()
        self.raise_()

    def quit_application(self):
        self._state_dirty = True
        self.save_queue_state_now()
        self._allow_quit = True
        self.is_queue_running = False
        for worker in list(self.workers.values()):
            worker.cancel()
        self.workers.clear()
        self.tray_icon.hide()
        QApplication.quit()

    def closeEvent(self, event):
        self._state_dirty = True
        self.save_queue_state_now()
        if not self._allow_quit:
            event.ignore()
            self.hide()
            self.toast.show_toast(
                "📥 트레이로 이동됨",
                "작업 상태가 저장되었으며, 창을 닫아도 변환은 계속됩니다.",
                duration_ms=3200,
            )
            return
        super().closeEvent(event)

    def apply_stylesheet(self):
        self.setStyleSheet("""
            QMainWindow, QWidget {
                background-color: #18191c;
                color: #e4e6eb;
                font-family: 'Malgun Gothic', 'Segoe UI', sans-serif;
                font-size: 13px;
            }
            QFrame#Card {
                background-color: #242529;
                border: 1px solid #32343a;
                border-radius: 10px;
                padding: 12px;
            }
            QLabel#TitleLabel {
                font-size: 16px;
                font-weight: bold;
                color: #ffffff;
            }
            QLabel#SubLabel {
                color: #9ca3af;
                font-size: 12px;
            }
            QRadioButton, QCheckBox {
                spacing: 8px;
                padding: 6px 12px;
                border-radius: 6px;
                border: 1px solid #32343a;
                background-color: #1f2024;
                color: #9ca3af;
                font-weight: normal;
            }
            QRadioButton:hover, QCheckBox:hover {
                border-color: #60a5fa;
                color: #e4e6eb;
            }
            QRadioButton:checked, QCheckBox:checked {
                border: 1px solid #3b82f6;
                background-color: #1e3a5f;
                color: #ffffff;
                font-weight: bold;
            }
            QRadioButton::indicator {
                width: 16px;
                height: 16px;
                border-radius: 9px;
                border: 2px solid #6b7280;
                background-color: #18191c;
            }
            QRadioButton::indicator:hover {
                border-color: #60a5fa;
            }
            QRadioButton::indicator:checked {
                border: 2px solid #60a5fa;
                background-color: #3b82f6;
            }
            QCheckBox::indicator {
                width: 16px;
                height: 16px;
                border-radius: 4px;
                border: 2px solid #6b7280;
                background-color: #18191c;
            }
            QCheckBox::indicator:checked {
                border: 2px solid #34d399;
                background-color: #10b981;
            }
            QPushButton {
                background-color: #32343a;
                color: #ffffff;
                border: none;
                border-radius: 6px;
                padding: 7px 14px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #3e4047;
            }
            QPushButton#StartBtn {
                background-color: #2563eb;
                color: #ffffff;
            }
            QPushButton#StartBtn:hover {
                background-color: #1d4ed8;
            }
            QPushButton#StopBtn {
                background-color: #dc2626;
                color: #ffffff;
            }
            QPushButton#StopBtn:hover {
                background-color: #b91c1c;
            }
            QPushButton#FolderBtn {
                background-color: #2b3440;
                color: #93c5fd;
                padding: 4px 10px;
                font-size: 12px;
            }
            QPushButton#FolderBtn:hover {
                background-color: #374151;
            }
            QSpinBox, QComboBox {
                background-color: #18191c;
                border: 1px solid #3e4047;
                border-radius: 5px;
                padding: 5px 8px;
                color: #ffffff;
            }
            QTableWidget {
                background-color: #242529;
                border: 1px solid #32343a;
                border-radius: 8px;
                gridline-color: #32343a;
                selection-background-color: #2d3748;
            }
            QHeaderView::section {
                background-color: #1f2024;
                color: #9ca3af;
                padding: 8px;
                border: none;
                border-bottom: 1px solid #32343a;
                font-weight: bold;
            }
            QProgressBar {
                background-color: #18191c;
                border: 1px solid #3e4047;
                border-radius: 6px;
                text-align: center;
                color: #ffffff;
                font-weight: bold;
                height: 22px;
            }
            QProgressBar::chunk {
                background-color: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #2563eb, stop:1 #10b981);
                border-radius: 5px;
            }
        """)

    def init_ui(self):
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(18, 18, 18, 18)
        main_layout.setSpacing(12)

        top_card = QFrame()
        top_card.setObjectName("Card")
        top_layout = QHBoxLayout(top_card)

        title_box = QVBoxLayout()
        title_lbl = QLabel("🎬 Video2X 초고속 용량 압축기")
        title_lbl.setObjectName("TitleLabel")
        sub_lbl = QLabel(
            "AMD / NVIDIA / Intel GPU 자동 감지 및 스위칭과 용량 증가 조기 감지를 지원합니다."
        )
        sub_lbl.setObjectName("SubLabel")
        title_box.addWidget(title_lbl)
        title_box.addWidget(sub_lbl)
        top_layout.addLayout(title_box)

        top_layout.addStretch()

        top_layout.addWidget(QLabel("인코더:"))
        self.encoder_combo = QComboBox()
        self.encoder_combo.addItem("자동 감지 (추천)", "auto")
        for enc_code, enc_label in ENCODER_CANDIDATES:
            self.encoder_combo.addItem(enc_label, enc_code)
        top_layout.addWidget(self.encoder_combo)

        self.detect_btn = QPushButton("감지 새로고침")
        self.detect_btn.clicked.connect(
            lambda: self.refresh_detected_encoders(show_status=True)
        )
        top_layout.addWidget(self.detect_btn)

        top_layout.addWidget(QLabel("동시 실행:"))
        self.concurrent_spin = QSpinBox()
        self.concurrent_spin.setRange(1, 4)
        self.concurrent_spin.setValue(2)
        top_layout.addWidget(self.concurrent_spin)

        self.start_btn = QPushButton("▶ 작업 시작")
        self.start_btn.setObjectName("StartBtn")
        self.start_btn.clicked.connect(self.start_queue)
        top_layout.addWidget(self.start_btn)

        self.stop_btn = QPushButton("■ 전체 중지")
        self.stop_btn.setObjectName("StopBtn")
        self.stop_btn.clicked.connect(self.stop_all)
        top_layout.addWidget(self.stop_btn)

        self.clear_btn = QPushButton("목록 비우기")
        self.clear_btn.clicked.connect(self.clear_list)
        top_layout.addWidget(self.clear_btn)

        main_layout.addWidget(top_card)

        options_card = QFrame()
        options_card.setObjectName("Card")
        options_layout = QVBoxLayout(options_card)
        options_layout.setSpacing(8)

        preset_header = QHBoxLayout()
        preset_title = QLabel("⚙️ 화질 및 압축률 설정 (변환 시작 전 선택)")
        preset_title.setStyleSheet("font-weight: bold; color: #60a5fa;")
        preset_header.addWidget(preset_title)
        preset_header.addStretch()

        self.encoder_info_lbl = QLabel("감지된 인코더: 확인 중...")
        self.encoder_info_lbl.setStyleSheet(
            "color: #34d399; font-size: 12px; font-weight: bold;"
        )
        preset_header.addWidget(self.encoder_info_lbl)
        options_layout.addLayout(preset_header)

        radio_layout = QHBoxLayout()
        self.preset_group = QButtonGroup(self)
        self.radio_high = QRadioButton(QUALITY_PRESETS["high"]["name"])
        self.radio_balanced = QRadioButton(QUALITY_PRESETS["balanced"]["name"])
        self.radio_compact = QRadioButton(QUALITY_PRESETS["compact"]["name"])
        self.radio_balanced.setChecked(True)

        for rb in (self.radio_high, self.radio_balanced, self.radio_compact):
            self.preset_group.addButton(rb)
            radio_layout.addWidget(rb)
        options_layout.addLayout(radio_layout)

        trash_layout = QHBoxLayout()
        self.trash_checkbox = QCheckBox(
            "🗑️ 압축 성공 시 기존 원본 파일을 휴지통으로 자동 이동"
        )
        self.trash_checkbox.setChecked(True)
        trash_layout.addWidget(self.trash_checkbox)

        hint_lbl = QLabel(
            "※ 닫기(X) 시 트레이로 이동하며, 하드웨어 인코더 오류 시 CPU 폴백 및 용량 증가 조기 감지를 수행합니다."
        )
        hint_lbl.setStyleSheet("color: #9ca3af; font-size: 12px;")
        trash_layout.addWidget(hint_lbl)
        trash_layout.addStretch()

        options_layout.addLayout(trash_layout)
        main_layout.addWidget(options_card)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels([
            "파일명",
            "원본 용량",
            "진행률",
            "상태 및 결과",
            "건너뛴 사유",
            "저장 경로",
            "폴더",
        ])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(2, 155)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(6, 95)

        main_layout.addWidget(self.table)

    def get_selected_preset(self) -> str:
        if self.radio_high.isChecked():
            return "high"
        elif self.radio_compact.isChecked():
            return "compact"
        return "balanced"

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent):
        valid_exts = (".mp4", ".mkv", ".mov", ".avi", ".webm")
        urls = event.mimeData().urls()

        collected_paths = []
        for u in urls:
            local_path = u.toLocalFile()
            if not local_path:
                continue

            if os.path.isfile(local_path):
                if local_path.lower().endswith(
                    valid_exts
                ) and not is_already_compressed_file(local_path):
                    collected_paths.append(local_path)

            elif os.path.isdir(local_path):
                for root, _, files in os.walk(local_path):
                    for fname in sorted(files):
                        if fname.lower().endswith(valid_exts):
                            full_path = os.path.join(root, fname)
                            if os.path.isfile(
                                full_path
                            ) and not is_already_compressed_file(full_path):
                                collected_paths.append(full_path)

        if not collected_paths:
            return

        existing_paths = set()
        for r in range(self.table.rowCount()):
            item = self.table.item(r, 0)
            if item:
                existing_paths.add(item.data(Qt.ItemDataRole.UserRole))

        new_paths = [p for p in collected_paths if p not in existing_paths]
        if not new_paths:
            return

        self.table.setUpdatesEnabled(False)
        try:
            for p in new_paths:
                self.add_file_to_table(p)
        finally:
            self.table.setUpdatesEnabled(True)

        self.schedule_state_save(1500)
        if self.is_queue_running:
            self.schedule_next()

    def add_file_to_table(self, input_path: str):
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setRowHeight(row, 40)

        file_name = os.path.basename(input_path)
        size_mb = os.path.getsize(input_path) / (1024 * 1024)

        dir_name = os.path.dirname(input_path)
        base_name, _ = os.path.splitext(file_name)
        output_path = os.path.join(dir_name, f"{base_name}_compressed.mp4")

        name_item = QTableWidgetItem(file_name)
        name_item.setData(Qt.ItemDataRole.UserRole, input_path)

        size_item = QTableWidgetItem(f"{size_mb:.1f} MB")
        size_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

        pbar = QProgressBar()
        pbar.setRange(0, 100)
        pbar.setValue(0)
        pbar.setFormat("%p%")
        pbar_container = QWidget()
        pbar_layout = QHBoxLayout(pbar_container)
        pbar_layout.setContentsMargins(6, 4, 6, 4)
        pbar_layout.addWidget(pbar)

        status_item = QTableWidgetItem("예약됨 (대기 중)")
        status_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

        reason_item = QTableWidgetItem("-")

        out_item = QTableWidgetItem(output_path)
        out_item.setData(Qt.ItemDataRole.UserRole, output_path)

        folder_btn = QPushButton("폴더 열기")
        folder_btn.setObjectName("FolderBtn")
        folder_btn.clicked.connect(
            lambda checked=False, p=output_path: self.open_output_folder(p)
        )
        btn_container = QWidget()
        btn_layout = QHBoxLayout(btn_container)
        btn_layout.setContentsMargins(4, 2, 4, 2)
        btn_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        btn_layout.addWidget(folder_btn)

        self.table.setItem(row, 0, name_item)
        self.table.setItem(row, 1, size_item)
        self.table.setCellWidget(row, 2, pbar_container)
        self.table.setItem(row, 3, status_item)
        self.table.setItem(row, 4, reason_item)
        self.table.setItem(row, 5, out_item)
        self.table.setCellWidget(row, 6, btn_container)

    def open_output_folder(self, output_path: str):
        folder = os.path.dirname(output_path)
        if not os.path.isdir(folder):
            QMessageBox.warning(
                self, "경로 없음", "해당 폴더가 존재하지 않습니다."
            )
            return

        if os.path.exists(output_path):
            norm_path = os.path.normpath(output_path)
            subprocess.Popen(["explorer", "/select,", norm_path])
        else:
            os.startfile(os.path.normpath(folder))

    def get_progressbar(self, row: int) -> QProgressBar:
        container = self.table.cellWidget(row, 2)
        if container:
            return container.findChild(QProgressBar)
        return None

    def mark_row_skipped(self, row: int, status_text: str, reason_text: str):
        status_item = self.table.item(row, 3)
        reason_item = self.table.item(row, 4)
        if status_item:
            status_item.setText(status_text)
        if reason_item:
            reason_item.setText(reason_text)
        pbar = self.get_progressbar(row)
        if pbar:
            pbar.setValue(0)
            pbar.setFormat("건너뜀")
        self.skipped_count += 1
        self.schedule_state_save(2500)

    def start_queue(self):
        if self.table.rowCount() == 0:
            QMessageBox.information(
                self, "알림", "먼저 영상 파일이나 폴더를 드래그해서 추가해주세요."
            )
            return

        self.completed_count = 0
        self.skipped_count = 0
        self.is_queue_running = True
        self.schedule_next()

    def schedule_next(self):
        max_concurrent = self.concurrent_spin.value()
        preset_key = self.get_selected_preset()
        send_to_trash = self.trash_checkbox.isChecked()
        encoder_chain = self.get_encoder_chain()

        checked_in_batch = 0
        max_scan_per_tick = 25

        while len(self.workers) < max_concurrent:
            next_row = self.find_next_waiting_row()
            if next_row == -1:
                break

            input_path = self.table.item(next_row, 0).data(
                Qt.ItemDataRole.UserRole
            )
            should_skip, skip_reason = check_skip_before_encode(
                input_path, preset_key
            )
            if should_skip:
                if "용량 증가" in skip_reason:
                    self.mark_row_skipped(
                        next_row, "건너뜀 (용량 증가)", skip_reason
                    )
                else:
                    self.mark_row_skipped(
                        next_row, "건너뜀 (손상/깨짐 위험)", skip_reason
                    )
                checked_in_batch += 1
                if checked_in_batch >= max_scan_per_tick:
                    QTimer.singleShot(10, self.schedule_next)
                    return
                continue

            output_path = self.table.item(next_row, 5).data(
                Qt.ItemDataRole.UserRole
            )
            self.table.item(next_row, 3).setText("준비 중...")

            worker = EncodeWorker(
                next_row,
                input_path,
                output_path,
                preset_key,
                send_to_trash,
                encoder_chain=encoder_chain,
            )
            worker.progress_signal.connect(self.update_progress)
            worker.finished_signal.connect(self.on_worker_finished)
            self.workers[next_row] = worker
            worker.start()

        if not self.workers and self.find_next_waiting_row() == -1:
            if self.is_queue_running:
                self.is_queue_running = False
                self._state_dirty = True
                self.save_queue_state_now()
                summary = (
                    f"변환 완료 {self.completed_count}개, 건너뜀 {self.skipped_count}개"
                )
                self.toast.show_toast(
                    "✅ 변환 작업 전부 완료!", summary, duration_ms=4200
                )

    def find_next_waiting_row(self) -> int:
        for r in range(self.table.rowCount()):
            status = self.table.item(r, 3).text()
            if status.startswith("예약됨"):
                return r
        return -1

    def update_progress(self, row: int, percent: int, status_text: str):
        if row < self.table.rowCount():
            pbar = self.get_progressbar(row)
            if pbar:
                pbar.setValue(percent)
            self.table.item(row, 3).setText(status_text)

    def on_worker_finished(
        self, row: int, result_type: str, status_msg: str, skip_reason: str
    ):
        if row in self.workers:
            del self.workers[row]

        if row < self.table.rowCount():
            self.table.item(row, 3).setText(status_msg)
            if skip_reason:
                self.table.item(row, 4).setText(skip_reason)

            pbar = self.get_progressbar(row)
            if result_type == "success":
                self.completed_count += 1
                if pbar:
                    pbar.setValue(100)
            elif result_type in ("skipped_larger", "error"):
                self.skipped_count += 1
                if pbar:
                    pbar.setValue(0)
                    pbar.setFormat("건너뜀")

        self.schedule_state_save(2500)

        if self.is_queue_running:
            self.schedule_next()

    def stop_all(self):
        self.is_queue_running = False
        for worker in list(self.workers.values()):
            worker.cancel()
        self.workers.clear()
        self._state_dirty = True
        self.save_queue_state_now()

    def clear_list(self):
        if self.workers:
            QMessageBox.warning(
                self, "경고", "현재 변환 중인 작업이 있어 비울 수 없습니다."
            )
            return
        self.table.setRowCount(0)
        self.is_queue_running = False
        self.completed_count = 0
        self.skipped_count = 0
        self._state_dirty = True
        self.save_queue_state_now()