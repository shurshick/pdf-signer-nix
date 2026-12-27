from __future__ import annotations

import json
import logging
from dataclasses import asdict
from pathlib import Path

from PySide6.QtPdf import QPdfDocument
from PySide6.QtCore import QBuffer, QSize, QPointF, QRectF, QThread, Qt, QUrl, Signal
from PySide6.QtGui import QAction, QColor, QDesktopServices, QDragEnterEvent, QDropEvent, QIcon, QKeyEvent, QMouseEvent, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QPlainTextEdit,
    QProgressBar,
    QSlider, QMenu, QScrollArea,
    QSpinBox,
    QDoubleSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from . import __version__
from .crypto import CryptoProError, list_certificates
from .diagnostics import format_diagnostics_report, run_diagnostics
from .models import Certificate, SigningJob, StampSettings, VerificationReport, builtin_stamp_settings
from .paths import asset_path, installed_icon_path, log_dir
from .pdf_tools import Rect, make_overlay, validate_stamp_layout
from .settings import (
    default_settings,
    export_settings,
    import_settings,
    load_settings,
    load_stamp_profile,
    save_settings,
    save_stamp_profile,
    stamp_from_payload,
    stamp_to_payload,
)
from .update_service import ReleaseInfo, get_current_version_text, get_latest_release, is_newer_than_current
from .verification import report_to_html, report_to_text, verify_file
from .workflow import run_signing_job

LOG = logging.getLogger(__name__)


PROFILE_ITEMS = [
    ("gost-minimal", "ГОСТ минимальный"),
    ("gost-standard", "ГОСТ стандартный"),
    ("gost-detailed", "ГОСТ подробный"),
    ("custom", "Свой размер"),
]


class PdfListWidget(QListWidget):
    verification_files_dropped = Signal(list)

    def __init__(self) -> None:
        super().__init__()
        self.setAcceptDrops(True)
        self.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Delete:
            for item in self.selectedItems():
                self.takeItem(self.row(item))
            return
        if event.key() == Qt.Key.Key_A and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.selectAll()
            return
        super().keyPressEvent(event)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        pdfs: list[str] = []
        verification_files: list[str] = []
        for url in event.mimeData().urls():
            local = Path(url.toLocalFile())
            if not local.is_file():
                continue
            suffix = local.suffix.lower()
            if suffix == ".pdf":
                pdfs.append(str(local))
            elif suffix in {".sig", ".p7s"}:
                verification_files.append(str(local))
        for file in pdfs:
            if not self.findItems(file, Qt.MatchFlag.MatchExactly):
                self.addItem(file)
        if verification_files:
            self.verification_files_dropped.emit(verification_files)
        event.acceptProposedAction()


class SigningThread(QThread):
    finished_ok = Signal(list)
    failed = Signal(str)

    def __init__(self, job: SigningJob) -> None:
        super().__init__()
        self.job = job

    def run(self) -> None:
        try:
            from dataclasses import replace
            results = []
            for source in self.job.pdf_paths:
                try:
                    results.extend(asdict(item) for item in run_signing_job(replace(self.job, pdf_paths=[source])))
                except Exception as exc:
                    LOG.exception("Signing failed")
                    results.append({"source_pdf": source, "error": str(exc) or type(exc).__name__})
            self.finished_ok.emit(results)
        except Exception as exc:
            LOG.exception("Signing failed")
            self.failed.emit(str(exc))


class VerificationThread(QThread):
    finished_ok = Signal(list)
    failed = Signal(str)

    def __init__(self, files: list[Path]) -> None:
        super().__init__()
        self.files = files

    def run(self) -> None:
        try:
            self.finished_ok.emit([verify_file(path) for path in self.files])
        except Exception as exc:
            LOG.exception("Verification failed")
            self.failed.emit(str(exc))


class CertificateThread(QThread):
    loaded = Signal(list, str)

    def run(self):
        try:
            self.loaded.emit(list_certificates(), "")
        except Exception as exc:
            self.loaded.emit([], str(exc))


class UpdateCheckThread(QThread):
    finished_ok = Signal(object)
    failed = Signal(str)

    def run(self) -> None:
        try:
            self.finished_ok.emit(get_latest_release())
        except Exception as exc:
            LOG.exception("Update check failed")
            self.failed.emit(str(exc))


class StampPreviewWidget(QWidget):
    stamp_moved = Signal(float, float)

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumSize(280, 360)
        self._stamp = StampSettings()
        self._certificate = Certificate(subject="CN=Иван Иванов, O=ООО Ромашка, T=Директор", issuer="Тестовый УЦ", serial="1234567890")
        self.zoom = False
        self._image = None
        self._dragging = False

    def set_stamp(self, stamp: StampSettings) -> None:
        self._stamp = stamp.clone().normalize()
        self._image = None
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillRect(self.rect(), QColor("#eef3f9"))

        page = self.page_rect()
        painter.setBrush(Qt.GlobalColor.white)
        painter.setPen(QPen(QColor("#d0dae7"), 1))
        if not self.zoom:
            painter.drawRoundedRect(page, 12, 12)

        stamp = self._stamp
        target = QRectF(self.stamp_rect(page))
        if self._image is None:
            width, height = stamp.width_points, stamp.height_points
            data = make_overlay(width + 2, height + 2, Rect(1, 1, width, height), self._certificate, stamp)
            buffer = QBuffer()
            buffer.setData(data.getvalue())
            buffer.open(QBuffer.OpenModeFlag.ReadOnly)
            document = QPdfDocument(self)
            document.load(buffer)
            self._image = document.render(0, QSize(round(width * 3 + 6), round(height * 3 + 6)))
            document.close()
            document.deleteLater()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        if self.zoom:
            size = self._image.size().scaled(self.size() - QSize(36, 36), Qt.AspectRatioMode.KeepAspectRatio)
            target = QRectF(0, 0, size.width(), size.height())
            target.moveCenter(QRectF(self.rect()).center())
            painter.fillRect(target, Qt.GlobalColor.white)
        painter.drawImage(target, self._image)
        painter.end()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if not self.zoom and event.button() == Qt.MouseButton.LeftButton and self.page_rect().contains(event.position().toPoint()):
            self._dragging = True
            self.move_stamp(event.position())

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging:
            self.move_stamp(event.position())

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._dragging = False

    def page_rect(self):
        bounds = self.rect().adjusted(18, 18, -18, -18)
        page_ratio = 595 / 842
        if bounds.width() / max(bounds.height(), 1) > page_ratio:
            width = int(bounds.height() * page_ratio)
            left = bounds.left() + (bounds.width() - width) // 2
            return bounds.__class__(left, bounds.top(), width, bounds.height())
        height = int(bounds.width() / page_ratio)
        top = bounds.top() + (bounds.height() - height) // 2
        return bounds.__class__(bounds.left(), top, bounds.width(), height)

    def stamp_rect(self, page_rect):
        scale = min(page_rect.width() / 595.0, page_rect.height() / 842.0)
        width = self._stamp.width_points * scale
        height = self._stamp.height_points * scale
        preview_stamp = self._stamp.clone()
        preview_stamp.x *= scale
        preview_stamp.y *= scale
        preview_stamp.margin *= scale
        rect = rect_for_preview(preview_stamp, page_rect, width, height)
        return rect

    def move_stamp(self, position: QPointF) -> None:
        page = self.page_rect()
        scale = min(page.width() / 595.0, page.height() / 842.0)
        width = self._stamp.width_points * scale
        height = self._stamp.height_points * scale
        x = max(2, min(page.width() - width - 2 * scale, position.x() - page.left() - width / 2) / scale)
        y = max(2, min(page.height() - height - 2 * scale, page.bottom() - position.y() - height / 2) / scale)
        self.stamp_moved.emit(x, y)


class StampEditorDialog(QDialog):
    def __init__(self, stamp: StampSettings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Редактор штампа")
        self.resize(980, 720)
        self._loading = False
        self._stamp = stamp.clone().normalize()
        self.preview = StampPreviewWidget()
        self.preview.stamp_moved.connect(self.on_preview_stamp_moved)
        self._build_ui()
        self.load_stamp(self._stamp)

    @property
    def stamp(self) -> StampSettings:
        return self.collect_stamp()

    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(left)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(scroll)
        right = QWidget()
        preview_layout = QVBoxLayout(right)
        preview_layout.addWidget(self.preview, 1)
        zoom = QCheckBox("Показать штамп крупно")
        zoom.toggled.connect(self.toggle_zoom)
        preview_layout.addWidget(zoom)
        splitter.addWidget(right)
        splitter.setSizes([570, 390])
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        root.addWidget(splitter)

        top_buttons = QHBoxLayout()
        self.profile_combo = combo(PROFILE_ITEMS)
        self.profile_combo.currentIndexChanged.connect(self.apply_selected_profile)
        load_profile = QPushButton("Загрузить")
        load_profile.clicked.connect(self.load_profile_dialog)
        save_profile = QPushButton("Сохранить")
        save_profile.clicked.connect(self.save_profile_dialog)
        reset_position = QPushButton("Сброс позиции")
        reset_position.clicked.connect(self.reset_position)
        top_buttons.addWidget(QLabel("Профиль"))
        top_buttons.addWidget(self.profile_combo)
        top_buttons.addWidget(load_profile)
        top_buttons.addWidget(save_profile)
        top_buttons.addWidget(reset_position)
        left_layout.addLayout(top_buttons)

        form = QGridLayout()
        self.page_mode = combo([("first", "Первая"), ("last", "Последняя"), ("all", "Все"), ("specific", "Указанная")])
        self.page_mode.currentIndexChanged.connect(self.refresh_preview)
        self.specific_page = spin(1, 999, 1)
        self.specific_page.valueChanged.connect(self.refresh_preview)
        self.position = combo(
            [
                ("top-left", "Сверху слева"),
                ("top-right", "Сверху справа"),
                ("bottom-left", "Снизу слева"),
                ("bottom-right", "Снизу справа"),
                ("custom", "Своя"),
            ]
        )
        self.position.currentIndexChanged.connect(self.refresh_preview)
        self.x = dspin(0, 2000, 36, 1)
        self.x.valueChanged.connect(self.refresh_preview)
        self.y = dspin(0, 2000, 36, 1)
        self.y.valueChanged.connect(self.refresh_preview)
        self.width_mm = spin(60, 200, 90)
        self.width_mm.valueChanged.connect(self.refresh_preview)
        self.height_mm = spin(20, 100, 35)
        self.height_mm.valueChanged.connect(self.refresh_preview)
        self.font_size = dspin(6, 16, 7, 0.5)
        self.font_size.valueChanged.connect(self.refresh_preview)
        self.min_font_size = dspin(6, 16, 7, 0.5)
        self.min_font_size.valueChanged.connect(self.refresh_preview)
        self.logo_scale = spin(10, 300, 100)
        self.logo_scale.valueChanged.connect(self.refresh_preview)
        self.opacity = QSlider(Qt.Orientation.Horizontal)
        self.opacity.setRange(0, 100)
        self.opacity.valueChanged.connect(self.refresh_preview)
        self.reason = QLineEdit()
        self.reason.textChanged.connect(self.refresh_preview)
        self.custom_text = QTextEdit()
        self.custom_text.setFixedHeight(72)
        self.custom_text.textChanged.connect(self.refresh_preview)
        self.logo_path = QLineEdit()
        self.logo_path.setReadOnly(True)

        add_form_row(form, 0, "Страницы", self.page_mode, "Конкретная", self.specific_page)
        add_form_row(form, 1, "Позиция", self.position, "X", self.x)
        add_form_row(form, 2, "Ширина, мм", self.width_mm, "Y", self.y)
        add_form_row(form, 3, "Высота, мм", self.height_mm, "Шрифт, pt", self.font_size)
        add_form_row(form, 4, "Мин. шрифт", self.min_font_size, "Логотип, %", self.logo_scale)
        form.addWidget(QLabel("Прозрачность"), 5, 0)
        form.addWidget(self.opacity, 5, 1, 1, 3)
        form.addWidget(QLabel("Причина"), 6, 0)
        form.addWidget(self.reason, 6, 1, 1, 3)
        logo_row = QHBoxLayout()
        choose_logo = QPushButton("Логотип")
        choose_logo.clicked.connect(self.choose_logo)
        clear_logo = QPushButton("Убрать")
        clear_logo.clicked.connect(self.clear_logo)
        logo_row.setContentsMargins(0, 0, 0, 0)
        logo_row.addWidget(self.logo_path)
        logo_row.addWidget(choose_logo)
        logo_row.addWidget(clear_logo)
        form.addWidget(QLabel("Файл логотипа"), 7, 0)
        logo_widget = QWidget()
        logo_widget.setLayout(logo_row)
        form.addWidget(logo_widget, 7, 1, 1, 3)
        form.addWidget(QLabel("Свой текст"), 8, 0)
        form.addWidget(self.custom_text, 8, 1, 1, 3)
        left_layout.addWidget(section("Положение и оформление"))
        left_layout.addLayout(form)

        self.auto_place = QCheckBox("Автоматически подобрать место")
        self.include_owner = QCheckBox("Владелец")
        self.include_organization = QCheckBox("Организация")
        self.include_position = QCheckBox("Должность")
        self.include_inn = QCheckBox("ИНН")
        self.include_snils = QCheckBox("СНИЛС")
        self.include_issuer = QCheckBox("Издатель")
        self.include_serial = QCheckBox("Серийный номер")
        self.include_thumbprint = QCheckBox("Отпечаток")
        self.include_reason = QCheckBox("Причина")
        self.include_date = QCheckBox("Дата")
        self.include_time = QCheckBox("Время")
        self.include_signing_date_time = QCheckBox("Дата и время подписи")
        self.include_custom_text = QCheckBox("Включить свой текст")
        checks = [
            self.auto_place,
            self.include_owner,
            self.include_organization,
            self.include_position,
            self.include_inn,
            self.include_snils,
            self.include_issuer,
            self.include_serial,
            self.include_thumbprint,
            self.include_reason,
            self.include_date,
            self.include_time,
            self.include_signing_date_time,
            self.include_custom_text,
        ]
        checks_box = QGridLayout()
        for index, check in enumerate(checks):
            check.stateChanged.connect(self.refresh_preview)
            checks_box.addWidget(check, index // 2, index % 2)
        left_layout.addWidget(section("Состав штампа"))
        left_layout.addLayout(checks_box)

        self.warning = QLabel()
        self.warning.setWordWrap(True)
        left_layout.addWidget(self.warning)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Применить")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Отмена")
        buttons.rejected.connect(self.reject)
        left_layout.addWidget(buttons)

    def toggle_zoom(self, checked):
        self.preview.zoom = checked
        self.preview.update()

    def load_stamp(self, stamp: StampSettings) -> None:
        self._stamp = stamp.clone()
        self._loading = True
        try:
            set_combo(self.profile_combo, stamp.template_name)
            set_combo(self.page_mode, stamp.page_mode)
            set_combo(self.position, stamp.position)
            self.specific_page.setValue(stamp.specific_page)
            self.x.setValue(stamp.x)
            self.y.setValue(stamp.y)
            self.width_mm.setValue(int(stamp.width_mm))
            self.height_mm.setValue(int(stamp.height_mm))
            self.font_size.setValue(stamp.font_size)
            self.min_font_size.setValue(stamp.min_font_size)
            self.opacity.setValue(int(round(stamp.opacity * 100)))
            self.reason.setText(stamp.reason)
            self.logo_path.setText(stamp.logo_path)
            self.logo_scale.setValue(int(round(stamp.logo_scale * 100)))
            self.custom_text.setPlainText(stamp.custom_text)
            self.auto_place.setChecked(stamp.auto_place)
            self.include_owner.setChecked(stamp.include_owner)
            self.include_organization.setChecked(stamp.include_organization)
            self.include_position.setChecked(stamp.include_position)
            self.include_inn.setChecked(stamp.include_inn)
            self.include_snils.setChecked(stamp.include_snils)
            self.include_issuer.setChecked(stamp.include_issuer)
            self.include_serial.setChecked(stamp.include_serial)
            self.include_thumbprint.setChecked(stamp.include_thumbprint)
            self.include_reason.setChecked(stamp.include_reason)
            self.include_date.setChecked(stamp.include_date)
            self.include_time.setChecked(stamp.include_time)
            self.include_signing_date_time.setChecked(stamp.include_signing_date_time)
            self.include_custom_text.setChecked(stamp.include_custom_text)
        finally:
            self._loading = False
        self.refresh_preview()

    def collect_stamp(self) -> StampSettings:
        stamp = StampSettings(
            template_name=self.profile_combo.currentData(),
            size_mode="custom" if self.profile_combo.currentData() == "custom" else self.profile_combo.currentData().replace("gost-", ""),
            page_mode=self.page_mode.currentData(),
            specific_page=self.specific_page.value(),
            position=self.position.currentData(),
            auto_place=self.auto_place.isChecked(),
            margin=self._stamp.margin,
            x=self.x.value(),
            y=self.y.value(),
            width_mm=self.width_mm.value(),
            height_mm=self.height_mm.value(),
            opacity=self.opacity.value() / 100.0,
            font_size=self.font_size.value(),
            min_font_size=self.min_font_size.value(),
            reason=self.reason.text().strip(),
            include_owner=self.include_owner.isChecked(),
            include_organization=self.include_organization.isChecked(),
            include_position=self.include_position.isChecked(),
            include_inn=self.include_inn.isChecked(),
            include_snils=self.include_snils.isChecked(),
            include_issuer=self.include_issuer.isChecked(),
            include_serial=self.include_serial.isChecked(),
            include_thumbprint=self.include_thumbprint.isChecked(),
            include_reason=self.include_reason.isChecked(),
            include_date=self.include_date.isChecked(),
            include_time=self.include_time.isChecked(),
            include_signing_date_time=self.include_signing_date_time.isChecked(),
            include_custom_text=self.include_custom_text.isChecked(),
            custom_text=self.custom_text.toPlainText(),
            logo_path=self.logo_path.text(),
            logo_scale=self.logo_scale.value() / 100.0,
        )
        stamp.name = dict(PROFILE_ITEMS).get(stamp.template_name, "Custom")
        return stamp.normalize()

    def refresh_preview(self) -> None:
        if self._loading:
            return
        stamp = self.collect_stamp()
        self.specific_page.setEnabled(stamp.page_mode == "specific")
        for control in (self.width_mm, self.height_mm):
            control.setEnabled(stamp.template_name == "custom")
        for control in (self.x, self.y):
            control.setEnabled(stamp.position == "custom")
        layout = validate_stamp_layout(stamp, self.preview._certificate)
        self.warning.setText("\n".join(layout.errors + layout.warnings))
        self.preview.set_stamp(stamp)

    def apply_selected_profile(self) -> None:
        if self._loading:
            return
        profile_id = self.profile_combo.currentData()
        if profile_id == "custom":
            custom = self.collect_stamp()
            custom.template_name = "custom"
            custom.size_mode = "custom"
            self.load_stamp(custom.normalize())
            return
        preset = builtin_stamp_settings()[profile_id].clone()
        preset.reason = self.reason.text().strip() or preset.reason
        self.load_stamp(preset)

    def reset_position(self) -> None:
        self.position.setCurrentIndex(self.position.findData("bottom-right"))
        self.x.setValue(36)
        self.y.setValue(36)
        self.refresh_preview()

    def choose_logo(self) -> None:
        file, _ = QFileDialog.getOpenFileName(self, "Логотип", "", "Images (*.png *.jpg *.jpeg)")
        if file:
            self.logo_path.setText(file)
            self.refresh_preview()

    def clear_logo(self) -> None:
        self.logo_path.clear()
        self.refresh_preview()

    def load_profile_dialog(self) -> None:
        file, _ = QFileDialog.getOpenFileName(self, "Профиль штампа", "", "JSON (*.json)")
        if not file:
            return
        try:
            self.load_stamp(load_stamp_profile(Path(file)))
        except (ValueError, TypeError, OSError, AttributeError, OverflowError) as exc:
            QMessageBox.warning(self, "Ошибка профиля", str(exc))

    def save_profile_dialog(self) -> None:
        file, _ = QFileDialog.getSaveFileName(self, "Сохранить профиль", "stamp-profile.json", "JSON (*.json)")
        if not file:
            return
        save_stamp_profile(Path(file), self.collect_stamp())

    def on_preview_stamp_moved(self, x: float, y: float) -> None:
        self.auto_place.setChecked(False)
        self.position.setCurrentIndex(self.position.findData("custom"))
        self.x.setValue(x)
        self.y.setValue(y)
        self.refresh_preview()


class WorkerDialog(QDialog):
    def done(self, result):
        if self.worker and self.worker.isRunning():
            return
        super().done(result)


class VerificationDialog(WorkerDialog):
    def __init__(self, files: list[str] | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Проверка подписи")
        self.resize(900, 620)
        self.worker: VerificationThread | None = None
        self.reports: list[VerificationReport] = []
        self._build_ui()
        for file in files or []:
            self.add_file(file)

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        self.file_list = PdfListWidget()
        self.file_list.setAccessibleName("Файлы для проверки")
        self.file_list.verification_files_dropped.connect(self.add_signatures)
        self.file_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self.file_list.setAcceptDrops(True)
        layout.addWidget(self.file_list, stretch=2)

        buttons = QHBoxLayout()
        for text, handler in (
            ("Добавить", self.select_files),
            ("Убрать", self.remove_selected),
            ("Очистить", self.clear_files),
            ("Проверить", self.verify_files),
            ("Копировать отчет", self.copy_report),
            ("Экспорт TXT", lambda: self.save_report("txt")),
            ("Экспорт HTML", lambda: self.save_report("html")),
        ):
            button = QPushButton(text)
            button.clicked.connect(handler)
            if handler == self.verify_files:
                button.setObjectName("primary")
            buttons.addWidget(button)
        layout.addLayout(buttons)

        self.report = QPlainTextEdit()
        self.report.setReadOnly(True)
        layout.addWidget(self.report, stretch=4)
        model = self.file_list.model()
        for signal in (model.rowsInserted, model.rowsRemoved, model.modelReset):
            signal.connect(self.invalidate_report)

    def invalidate_report(self):
        self.reports = []
        self.report.clear()

    def add_signatures(self, files):
        for file in files:
            self.add_file(file)

    def select_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "Проверить подпись", "", "PDF/SIG/P7S (*.pdf *.sig *.p7s)")
        for file in files:
            self.add_file(file)

    def add_file(self, file: str) -> None:
        if not file.lower().endswith((".pdf", ".sig", ".p7s")):
            return
        if not self.file_list.findItems(file, Qt.MatchFlag.MatchExactly):
            self.file_list.addItem(file)

    def remove_selected(self) -> None:
        for item in self.file_list.selectedItems():
            self.file_list.takeItem(self.file_list.row(item))

    def clear_files(self) -> None:
        self.file_list.clear()
        self.report.clear()
        self.reports = []

    def verify_files(self) -> None:
        files = [Path(self.file_list.item(i).text()) for i in range(self.file_list.count())]
        if not files:
            QMessageBox.information(self, "PDF Signer Nix", "Добавьте файлы для проверки.")
            return
        if self.worker and self.worker.isRunning():
            return
        self.invalidate_report()
        self.report.setPlainText("Идёт проверка…")
        self.setEnabled(False)
        self.worker = VerificationThread(files)
        self.worker.finished.connect(lambda: self.setEnabled(True))
        self.worker.finished_ok.connect(self.verification_done)
        self.worker.failed.connect(self.verification_failed)
        self.worker.start()

    def verification_done(self, reports: list[VerificationReport]) -> None:
        self.reports = reports
        blocks = [report_to_text(report) for report in reports]
        self.report.setPlainText(("\n" + "-" * 72 + "\n").join(blocks))

    def verification_failed(self, message: str) -> None:
        self.report.setPlainText(message)

    def copy_report(self) -> None:
        if self.report.toPlainText().strip():
            QApplication.clipboard().setText(self.report.toPlainText())

    def save_report(self, fmt: str) -> None:
        if not self.reports:
            return
        file, _ = QFileDialog.getSaveFileName(
            self,
            "Экспорт отчета",
            f"verification-report.{fmt}",
            "HTML (*.html)" if fmt == "html" else "Text (*.txt)",
        )
        if not file:
            return
        target = Path(file)
        if fmt == "html":
            documents = [report_to_html(report) for report in self.reports]
            head = documents[0].partition("<body>")[0]
            bodies = [doc.partition("<body>")[2].partition("</body>")[0] for doc in documents]
            html_body = head + "<body>" + "<hr>".join(bodies) + "</body></html>"
            target.write_text(html_body, encoding="utf-8")
        else:
            text_body = ("\n" + "-" * 72 + "\n").join(report_to_text(report) for report in self.reports)
            target.write_text(text_body, encoding="utf-8")


class DiagnosticsDialog(QDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Диагностика")
        self.resize(820, 560)
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        buttons = QHBoxLayout()
        for text, handler in (
            ("Обновить", self.run_diagnostics),
            ("Копировать", self.copy_report),
            ("Сохранить", self.save_report),
            ("Открыть логи", self.open_logs_dir),
        ):
            button = QPushButton(text)
            button.clicked.connect(handler)
            buttons.addWidget(button)
        layout.addLayout(buttons)

        self.report = QPlainTextEdit()
        self.report.setReadOnly(True)
        layout.addWidget(self.report, stretch=1)
        self.run_diagnostics()

    def run_diagnostics(self) -> None:
        self.report.setPlainText(format_diagnostics_report())

    def copy_report(self) -> None:
        QApplication.clipboard().setText(self.report.toPlainText())

    def save_report(self) -> None:
        file, _ = QFileDialog.getSaveFileName(self, "Сохранить отчет", "pdf-signer-nix-diagnostics.txt", "Text (*.txt)")
        if file:
            Path(file).write_text(self.report.toPlainText(), encoding="utf-8")

    def open_logs_dir(self) -> None:
        directory = log_dir()
        directory.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))


class AboutDialog(WorkerDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("О приложении")
        self.setMinimumSize(480, 260)
        self.worker: UpdateCheckThread | None = None
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        icon_label = QLabel()
        icon_label.setFixedSize(96, 96)
        icon_label.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        for path in (asset_path("pdf-signer-nix.png"), installed_icon_path()):
            if path.exists():
                pixmap = QPixmap(str(path))
                if not pixmap.isNull():
                    icon_label.setPixmap(
                        pixmap.scaled(
                            96,
                            96,
                            Qt.AspectRatioMode.KeepAspectRatio,
                            Qt.TransformationMode.SmoothTransformation,
                        )
                    )
                    break
        header.addWidget(icon_label, 0, Qt.AlignmentFlag.AlignTop)

        info_layout = QVBoxLayout()
        title = QLabel("PDF Signer Nix")
        title_font = title.font()
        title_font.setBold(True)
        title_font.setPointSize(title_font.pointSize() + 2)
        title.setFont(title_font)
        info_layout.addWidget(title)
        info_layout.addWidget(QLabel(f"Версия: {get_current_version_text()}"))
        info_layout.addWidget(QLabel("Copyright (c) 2026 Александр Коваленко"))
        info_layout.addWidget(QLabel("shurshick@bk.ru"))

        project_link = QLabel('<a href="https://github.com/shurshick/pdf-signer-nix">https://github.com/shurshick/pdf-signer-nix</a>')
        project_link.setOpenExternalLinks(True)
        info_layout.addWidget(project_link)
        info_layout.addStretch(1)
        header.addLayout(info_layout, stretch=1)
        layout.addLayout(header)

        self.update_button = QPushButton("Проверить обновления")
        self.update_button.clicked.connect(self.check_updates)
        layout.addWidget(self.update_button)

        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status, stretch=1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)

    def check_updates(self) -> None:
        if self.worker and self.worker.isRunning():
            return
        self.update_button.setEnabled(False)
        self.status.setText("Проверяю релизы на GitHub...")
        self.worker = UpdateCheckThread()
        self.worker.finished_ok.connect(self.update_check_done)
        self.worker.failed.connect(self.update_check_failed)
        self.worker.start()

    def update_check_done(self, release: ReleaseInfo) -> None:
        self.update_button.setEnabled(True)
        if is_newer_than_current(release.tag_name):
            self.status.setText(f"Доступно обновление: {release.tag_name}")
            answer = QMessageBox.question(
                self,
                "Обновление",
                f"Найден новый релиз {release.tag_name}. Открыть страницу релиза?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if answer == QMessageBox.StandardButton.Yes:
                QDesktopServices.openUrl(QUrl(release.url))
        else:
            self.status.setText("Новых релизов нет.")

    def update_check_failed(self, message: str) -> None:
        self.update_button.setEnabled(True)
        self.status.setText(f"Не удалось проверить обновления: {message}")


def section(text):
    label = QLabel(text)
    label.setObjectName("section")
    return label


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.settings = load_settings()
        self.stamp_settings = stamp_from_payload(self.settings.get("stamp", {}))
        self.certificates: list[Certificate] = []
        self.worker: SigningThread | None = None
        self.setWindowTitle("PDF Signer Nix")
        self.apply_window_icon()
        self.resize(1120, 740)
        self.setStyleSheet("""
            QWidget#workspace, QDialog { background: palette(window); }
            QWidget#options { background: palette(base); border-radius: 10px; }
            QLabel#section { font-weight: bold; font-size: 15px; }
            QLabel#brand { font-size: 19px; font-weight: bold; }
            QPushButton, QLineEdit, QComboBox {
                border: 1px solid palette(mid); border-radius: 5px;
                padding: 5px 9px; min-height: 18px; background: palette(base);
            }
            QPushButton:hover { border-color: #3184d6; }
            QPushButton:pressed { background: palette(midlight); }
            QPushButton#primary { background: #0756b5; border-color: #0756b5;
                color: white; font-weight: bold; padding: 10px; }
            QPushButton#primary:hover { background: #004591; }
            QPushButton:disabled, QLineEdit:disabled { background: palette(window); color: palette(placeholder-text); }
            QListWidget, QTableWidget, QPlainTextEdit, QTextEdit {
                background: palette(base); border: 1px solid palette(mid);
                border-radius: 6px; padding: 4px; selection-background-color: #0756b5; selection-color: white;
            }
            QListWidget::item { padding: 6px; }
            QHeaderView::section { border: none; background: palette(window); padding: 6px; }
            QPushButton:focus, QLineEdit:focus, QComboBox:focus, QAbstractItemView:focus { border-color: #0873d0; }
            QPushButton#primary:focus { border: 2px solid palette(text); }
            QProgressBar { border: none; background: palette(midlight); }
            QProgressBar::chunk { background: #0873d0; }
        """)
        self._build_ui()
        self._load_settings_to_controls()
        self.cert_worker = CertificateThread(self)
        self.cert_worker.loaded.connect(self.display_certificates)
        self.refresh_certificates()

    def apply_window_icon(self) -> None:
        for path in (asset_path("pdf-signer-nix.png"), installed_icon_path()):
            if path.exists():
                self.setWindowIcon(QIcon(str(path)))
                return

    def _build_ui(self) -> None:
        root = QWidget()
        root.setObjectName("workspace")
        outer = QVBoxLayout(root)
        outer.setContentsMargins(20, 16, 20, 20)
        outer.setSpacing(16)
        self.setCentralWidget(root)
        bar = QHBoxLayout()
        logo = QLabel()
        logo.setPixmap(self.windowIcon().pixmap(36, 36))
        bar.addWidget(logo)
        bar.addWidget(QLabel("PDF Signer Nix", objectName="brand"))
        bar.addStretch()
        verify = QPushButton("Проверить подпись")
        verify.clicked.connect(lambda: self.open_verification_dialog())
        bar.addWidget(verify)
        tools = QPushButton("Сервис")
        menu = QMenu(tools)
        for text, handler in (
            ("Диагностика", self.show_diagnostics),
            ("Экспорт настроек", self.export_settings_dialog),
            ("Импорт настроек", self.import_settings_dialog),
            ("О приложении", self.about),
        ):
            menu.addAction(text, handler)
        tools.setMenu(menu)
        bar.addWidget(tools)
        outer.addLayout(bar)

        body = QHBoxLayout()
        body.setSpacing(20)
        outer.addLayout(body, 1)
        layout = QVBoxLayout()
        layout.setSpacing(10)
        body.addLayout(layout, 2)
        file_buttons = QHBoxLayout()
        file_buttons.addWidget(section("Документы"))
        file_buttons.addStretch()
        self.pdf_list = PdfListWidget()
        self.pdf_list.setAccessibleName("Документы для подписания")
        self.pdf_list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.pdf_list.verification_files_dropped.connect(self.open_verification_dialog)
        for text, handler in (
            ("Добавить PDF", self.add_pdfs),
            ("Убрать", self.remove_selected_pdfs),
            ("Очистить", self.clear_pdfs),
        ):
            button = QPushButton(text)
            button.clicked.connect(handler)
            if handler == self.add_pdfs:
                button.setShortcut("Ctrl+O")
                button.setToolTip("Добавить PDF (Ctrl+O)")
            file_buttons.addWidget(button)
        layout.addLayout(file_buttons)
        layout.addWidget(self.pdf_list, 3)
        self.file_summary = QLabel()
        layout.addWidget(self.file_summary)
        model = self.pdf_list.model()
        for signal in (model.rowsInserted, model.rowsRemoved, model.modelReset):
            signal.connect(self.update_file_summary)

        cert_bar = QHBoxLayout()
        cert_bar.addWidget(section("Сертификаты"))
        cert_bar.addStretch()
        refresh = self.refresh_button = QPushButton("Обновить")
        refresh.clicked.connect(self.refresh_certificates)
        cert_bar.addWidget(refresh)
        layout.addLayout(cert_bar)
        self.cert_table = QTableWidget(0, 6)
        self.cert_table.setHorizontalHeaderLabels(["Владелец", "Организация", "Срок", "Ключ", "Статус", "SHA1"])
        self.cert_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.cert_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.cert_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.cert_table.setAccessibleName("Сертификаты КриптоПро")
        self.cert_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.cert_table.setShowGrid(False)
        self.cert_table.verticalHeader().hide()
        self.cert_table.horizontalHeader().setMinimumSectionSize(55)
        for col, width in enumerate((180, 114, 94, 58, 90, 105)):
            self.cert_table.setColumnWidth(col, width)
        layout.addWidget(self.cert_table, 2)

        panel = QWidget(objectName="options")
        body.addWidget(panel, 1)
        options = QVBoxLayout(panel)
        options.setContentsMargins(18, 18, 18, 18)
        options.setSpacing(9)
        options.addWidget(section("Параметры подписи"))
        self.output_dir = QLineEdit()
        browse = QPushButton("Выбрать")
        browse.clicked.connect(self.choose_output_dir)
        self.reason = QLineEdit()
        self.reason.textChanged.connect(self.update_reason)
        self.signature_mode = QComboBox()
        self.signature_mode.addItem("Встроенная подпись PDF", "embedded")
        self.signature_mode.addItem("Открепленная подпись .sig", "detached")
        self.verify_after = QCheckBox("Проверить подпись после создания")
        self.save_next = QCheckBox("Сохранять рядом с исходным PDF")

        self.signature_mode.setAccessibleName("Режим подписи")
        self.reason.setAccessibleName("Причина подписания")
        self.output_dir.setAccessibleName("Папка результата")
        options.addWidget(self.signature_mode)
        options.addWidget(QLabel("Причина подписания"))
        options.addWidget(self.reason)
        editor = QPushButton("Редактор штампа")
        editor.clicked.connect(self.open_stamp_editor)
        options.addWidget(editor)
        options.addSpacing(8)
        options.addWidget(section("Сохранение"))
        options.addWidget(self.save_next)
        folder = QHBoxLayout()
        folder.addWidget(self.output_dir)
        folder.addWidget(browse)
        options.addLayout(folder)
        self.save_next.toggled.connect(self.output_dir.setDisabled)
        self.save_next.toggled.connect(browse.setDisabled)
        options.addWidget(self.verify_after)
        options.addStretch()
        self.output_hint = QLabel()
        self.output_hint.setWordWrap(True)
        self.signature_mode.currentIndexChanged.connect(self.update_output_hint)
        self.update_output_hint()
        options.addWidget(self.output_hint)
        self.sign_button = QPushButton("Подписать", objectName="primary")
        self.sign_button.clicked.connect(self.sign)
        options.addWidget(self.sign_button)
        self.progress = QProgressBar()
        self.progress.setFixedHeight(4)
        self.progress.setTextVisible(False)
        self.progress.hide()
        options.addWidget(self.progress)
        report_bar = QHBoxLayout()
        report_bar.addWidget(section("Результат"))
        report_bar.addStretch()
        copy = QPushButton("Копировать отчёт")
        copy.clicked.connect(lambda: QApplication.clipboard().setText(self.report.toPlainText()))
        report_bar.addWidget(copy)
        layout.addLayout(report_bar)
        self.report = QPlainTextEdit()
        self.report.setReadOnly(True)
        self.report.setAccessibleName("Результат операции")
        self.report.setPlaceholderText("Здесь появятся пути к файлам и результат проверки.")
        layout.addWidget(self.report, 2)
        self.update_file_summary()

    def update_output_hint(self):
        self.output_hint.setText("Один PDF со встроенной подписью" if self.signature_mode.currentData() == "embedded"
                                 else "PDF со штампом и отдельный файл подписи .sig")

    def closeEvent(self, event):
        if self.cert_worker.isRunning() or (self.worker and self.worker.isRunning()):
            event.ignore()
            return
        super().closeEvent(event)

    def _load_settings_to_controls(self) -> None:
        self.output_dir.setText(self.settings.get("last_output_dir", ""))
        self.reason.setText(self.stamp_settings.reason)
        signature_mode = str(self.settings.get("signature_mode", "embedded")).lower()
        index = self.signature_mode.findData(signature_mode)
        self.signature_mode.setCurrentIndex(index if index >= 0 else 0)
        self.verify_after.setChecked(bool(self.settings.get("verify_after_signing", False)))
        self.save_next.setChecked(bool(self.settings.get("save_next_to_source", True)))

    def collect_settings(self) -> dict:
        settings = default_settings()
        settings["last_output_dir"] = self.output_dir.text()
        settings["save_next_to_source"] = self.save_next.isChecked()
        settings["signature_mode"] = self.signature_mode_from_controls()
        settings["create_detached_sig"] = settings["signature_mode"] == "detached"
        settings["detached_only"] = settings["signature_mode"] == "detached"
        settings["verify_after_signing"] = self.verify_after.isChecked()
        self.stamp_settings.reason = self.reason.text().strip()
        settings["stamp"] = stamp_to_payload(self.stamp_settings)
        return settings

    def signature_mode_from_controls(self) -> str:
        return str(self.signature_mode.currentData() or "embedded")

    def add_pdfs(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "Добавить PDF", "", "PDF (*.pdf)")
        for file in files:
            if not self.pdf_list.findItems(file, Qt.MatchFlag.MatchExactly):
                self.pdf_list.addItem(file)
        self.update_file_summary()

    def remove_selected_pdfs(self) -> None:
        for item in self.pdf_list.selectedItems():
            self.pdf_list.takeItem(self.pdf_list.row(item))
        self.update_file_summary()

    def clear_pdfs(self) -> None:
        self.pdf_list.clear()
        self.update_file_summary()

    def update_file_summary(self) -> None:
        total = 0
        for index in range(self.pdf_list.count()):
            file = Path(self.pdf_list.item(index).text())
            if file.exists():
                total += file.stat().st_size
        if not self.pdf_list.count():
            self.file_summary.setText("Перетащите PDF в список или нажмите Ctrl+O")
            return
        self.file_summary.setText(f"Файлов: {self.pdf_list.count()} | Размер: {format_bytes(total)}")

    def choose_output_dir(self) -> None:
        directory = QFileDialog.getExistingDirectory(self, "Папка результата")
        if directory:
            self.output_dir.setText(directory)

    def update_reason(self) -> None:
        self.stamp_settings.reason = self.reason.text().strip()

    def open_stamp_editor(self) -> None:
        dialog = StampEditorDialog(self.stamp_settings, self)
        if self.selected_certificate():
            dialog.preview._certificate = self.selected_certificate()
            dialog.refresh_preview()
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.stamp_settings = dialog.stamp
            self.reason.setText(self.stamp_settings.reason)
            self.settings = self.collect_settings()
            save_settings(self.settings)

    def refresh_certificates(self) -> None:
        if self.cert_worker.isRunning():
            return
        self.refresh_button.setEnabled(False)
        self.cert_table.setEnabled(False)
        self.sign_button.setEnabled(False)
        self.refresh_button.setText("Поиск…")
        self.cert_worker.start()

    def display_certificates(self, certificates, error):
        previous = self.selected_certificate()
        self.cert_table.setRowCount(0)
        self.certificates = certificates
        self.refresh_button.setEnabled(True)
        self.cert_table.setEnabled(True)
        self.sign_button.setEnabled(True)
        self.refresh_button.setText("Обновить")
        if not certificates:
            self.report.setPlainText(error or "Сертификаты не найдены. Проверьте хранилища в разделе «Сервис».")
        else:
            self.report.clear()
        for cert in self.certificates:
            row = self.cert_table.rowCount()
            self.cert_table.insertRow(row)
            values = [
                cert.owner,
                cert.organization,
                cert.not_after.partition(" ")[0],
                "?" if cert.has_private_key is None else ("Есть" if cert.has_private_key else "Нет"),
                certificate_status(cert),
                cert.thumbprint,
            ]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(cert.not_after if col == 2 else value)
                self.cert_table.setItem(row, col, item)
            if previous and previous.thumbprint and previous.thumbprint == cert.thumbprint:
                self.cert_table.selectRow(row)

    def selected_certificate(self) -> Certificate | None:
        if not self.cert_table.selectedItems():
            return None
        row = self.cert_table.currentRow()
        if row < 0 or row >= len(self.certificates):
            return None
        return self.certificates[row]

    def sign(self) -> None:
        if self.worker and self.worker.isRunning():
            return
        if not self.save_next.isChecked() and not self.output_dir.text().strip():
            QMessageBox.warning(self, "Сохранение", "Выберите папку результата.")
            return
        cert = self.selected_certificate()
        if cert and certificate_status(cert) not in ("Готов", "Ключ не проверен"):
            QMessageBox.warning(self, "Сертификат", certificate_status(cert))
            return
        if cert is None:
            QMessageBox.information(self, "PDF Signer Nix", "Выберите сертификат.")
            return
        pdfs = [Path(self.pdf_list.item(i).text()) for i in range(self.pdf_list.count())]
        if not pdfs:
            QMessageBox.information(self, "PDF Signer Nix", "Добавьте PDF.")
            return
        self.settings = self.collect_settings()
        save_settings(self.settings)
        self.stamp_settings = stamp_from_payload(self.settings["stamp"])
        layout = validate_stamp_layout(self.stamp_settings, cert)
        if not layout.is_valid:
            QMessageBox.warning(self, "Штамп", "\n".join(layout.errors))
            return
        if layout.warnings:
            proceed = QMessageBox.question(
                self,
                "Штамп",
                "\n".join(layout.warnings) + "\n\nПродолжить?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if proceed != QMessageBox.StandardButton.Yes:
                return
        job = SigningJob(
            pdf_paths=pdfs,
            output_dir=Path(self.output_dir.text() or Path.home()),
            certificate=cert,
            stamp=self.stamp_settings.clone(),
            signature_mode=self.signature_mode_from_controls(),
            save_next_to_source=self.save_next.isChecked(),
            verify_after_signing=self.verify_after.isChecked(),
        )
        self.centralWidget().setEnabled(False)
        self.report.setPlainText("Идёт подписание…")
        self.progress.show()
        self.progress.setRange(0, 0)
        self.worker = SigningThread(job)
        self.worker.finished.connect(lambda: self.centralWidget().setEnabled(True))
        self.worker.finished.connect(self.progress.hide)
        self.worker.finished_ok.connect(self.signing_done)
        self.worker.failed.connect(self.signing_failed)
        self.worker.start()

    def signing_done(self, results: list) -> None:
        self.progress.setRange(0, 100)
        self.progress.setValue(100)
        lines: list[str] = []
        for result in results:
            lines.append(f"Источник: {result['source_pdf']}")
            if "error" in result:
                lines.extend([f"Ошибка: {result['error']}", ""])
                continue
            lines.append(f"PDF: {result['output_pdf']}")
            if result.get("signature_path"):
                lines.append(f"SIG: {result['signature_path']}")
            if result.get("verified") is not None:
                lines.append(f"Проверка: {'OK' if result['verified'] else 'Ошибка'}")
            if result.get("message"):
                lines.append(f"Сообщение: {result['message']}")
            lines.append("")
        self.report.setPlainText("\n".join(lines).strip())

    def signing_failed(self, message: str) -> None:
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.report.setPlainText(message)

    def open_verification_dialog(self, files: list[str] | None = None) -> None:
        dialog = VerificationDialog(files, self)
        dialog.exec()

    def show_diagnostics(self) -> None:
        dialog = DiagnosticsDialog(self)
        dialog.exec()

    def export_settings_dialog(self) -> None:
        file, _ = QFileDialog.getSaveFileName(self, "Экспорт настроек", "pdf-signer-nix-settings.json", "JSON (*.json)")
        if not file:
            return
        self.settings = self.collect_settings()
        export_settings(Path(file), self.settings)
        self.report.setPlainText(f"Настройки экспортированы: {file}")

    def import_settings_dialog(self) -> None:
        file, _ = QFileDialog.getOpenFileName(self, "Импорт настроек", "", "JSON (*.json)")
        if not file:
            return
        try:
            self.settings = import_settings(Path(file), self.collect_settings())
        except Exception as exc:
            QMessageBox.warning(self, "Ошибка", f"Не удалось импортировать настройки.\n{exc}")
            return
        save_settings(self.settings)
        self.stamp_settings = stamp_from_payload(self.settings.get("stamp", {}))
        self._load_settings_to_controls()
        self.report.setPlainText("Настройки импортированы.")

    def about(self) -> None:
        dialog = AboutDialog(self)
        dialog.exec()


def combo(items: list[tuple[str, str]]) -> QComboBox:
    box = QComboBox()
    for value, text in items:
        box.addItem(text, value)
    return box


def set_combo(box: QComboBox, value: str) -> None:
    index = box.findData(value)
    if index >= 0:
        box.setCurrentIndex(index)


def spin(minimum: int, maximum: int, value: int) -> QSpinBox:
    widget = QSpinBox()
    widget.setRange(minimum, maximum)
    widget.setValue(value)
    return widget


def dspin(minimum: float, maximum: float, value: float, step: float) -> QDoubleSpinBox:
    widget = QDoubleSpinBox()
    widget.setRange(minimum, maximum)
    widget.setDecimals(1)
    widget.setSingleStep(step)
    widget.setValue(value)
    return widget


def add_form_row(layout: QGridLayout, row: int, left_label: str, left_widget: QWidget, right_label: str, right_widget: QWidget) -> None:
    layout.addWidget(QLabel(left_label), row, 0)
    layout.addWidget(left_widget, row, 1)
    layout.addWidget(QLabel(right_label), row, 2)
    layout.addWidget(right_widget, row, 3)


def rect_for_preview(stamp: StampSettings, page_rect, width: float, height: float):
    margin = stamp.margin
    page_right = page_rect.x() + page_rect.width()
    page_bottom = page_rect.y() + page_rect.height()
    if stamp.position == "top-left":
        x = page_rect.left() + margin
        y = page_rect.top() + margin
    elif stamp.position == "top-right":
        x = page_right - width - margin
        y = page_rect.top() + margin
    elif stamp.position == "bottom-left":
        x = page_rect.left() + margin
        y = page_bottom - height - margin
    elif stamp.position == "custom":
        x = page_rect.left() + stamp.x
        y = page_bottom - height - stamp.y
    else:
        x = page_right - width - margin
        y = page_bottom - height - margin
    return page_rect.__class__(int(x), int(y), int(width), int(height))


def certificate_status(cert: Certificate) -> str:
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    for value, expired in ((cert.not_before, False), (cert.not_after, True)):
        try:
            date = datetime.strptime(value, "%d/%m/%Y %H:%M:%S UTC").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if expired and now > date:
            return "Истёк"
        if not expired and now < date:
            return "Ещё не действует"
    if cert.has_private_key is None:
        return "Ключ не проверен"
    if cert.has_private_key is False:
        return "Нет закрытого ключа"
    return "Готов"


def format_bytes(value: int) -> str:
    if value >= 1024**3:
        return f"{value / 1024**3:.2f} ГБ"
    if value >= 1024**2:
        return f"{value / 1024**2:.2f} МБ"
    if value >= 1024:
        return f"{value / 1024:.2f} КБ"
    return f"{value} Б"


def run_gui() -> int:
    app = QApplication([])
    app.setApplicationName("PDF Signer Nix")
    for path in (asset_path("pdf-signer-nix.png"), installed_icon_path()):
        if path.exists():
            app.setWindowIcon(QIcon(str(path)))
            break
    window = MainWindow()
    window.show()
    return app.exec()
