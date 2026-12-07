"""Main Windows PySide6 desktop application for TRICK A4IF COPYRIGHT REMOVER.

Connects Video Maker, SHORTS, and MOVIE CUT workflows with shared real-frame
preview, interactive crop overlay, timeline trim controls, QThread background
rendering with CancellationToken, hardware performance tiers, FFmpeg/FFprobe
diagnostics, and Trial/License activation UI.
"""

from __future__ import annotations

import os
import platform
import subprocess
import sys
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

from app_config import (
    APP_NAME,
    APP_VERSION,
    BLOCKER_PLACEMENTS,
    DEFAULT_BLOCKER_PLACEMENT,
    DEFAULT_MOVIE_CUT_CROP_MODE,
    DEFAULT_MOVIE_CUT_FIT_MODE,
    DEFAULT_MOVIE_CUT_PLAY_FOR_SEC,
    DEFAULT_PERSONAL_VIDEO_SCALE,
    DEFAULT_TRIAL_DAYS,
    DEFAULT_TRIAL_MAX_EXPORTS,
    DEFAULT_VIDEO_MAKER_TEMPLATE,
    DEFAULT_VOICE_CLEAR_STRENGTH,
    MOVIE_CUT_CROP_MODES,
    MOVIE_CUT_FIT_MODES,
    PERFORMANCE_PROFILES,
    PerformanceTier,
    SUPPORTED_AUDIO_EXTENSIONS,
    SUPPORTED_VIDEO_EXTENSIONS,
    VIDEO_MAKER_TEMPLATES,
    detect_recommended_tier,
    ensure_directories,
    get_app_paths,
    get_device_capability_warning,
    get_performance_profile,
)
from ffmpeg_core import (
    BinaryLocations,
    CancellationToken,
    FFmpegCoreError,
    FFmpegProgress,
    MediaInfo,
    check_binaries,
    probe_media,
)
from movie_cut_feature import (
    ColourGradingSettings,
    ManualCropRect,
    MovieCutConfig,
    MovieCutResult,
    PERSONAL_POSITIONS as MOVIE_CUT_PERSONAL_POSITIONS,
    execute_movie_cut,
)
from preview_widgets import (
    DARK_THEME_STYLESHEET,
    PYSIDE6_AVAILABLE,
    RenderProgressPanel,
    TimelineTrimWidget,
    VideoPreviewWidget,
    format_timecode,
)
from shorts_reframe_feature import (
    SHORTS_CROP_MODES,
    SHORTS_FRAMING_STYLES,
    ShortsConfig,
    ShortsResult,
    execute_shorts_reframe,
    is_opencv_tracking_available,
)
from trial_license_engine import (
    AccessMode,
    LicenseStatus,
    TrialLicenseEngine,
    TrialPolicy,
)
from free_ai_model_connector import (
    FreeAIModelConnector,
    mask_secret_key,
)
from free_ai_workflow_bridge import (
    FreeAIWorkflowBridge,
)
from video_maker_feature import (
    BLOCKER_AUDIO_MODES,
    PERSONAL_VIDEO_POSITIONS,
    VideoMakerConfig,
    VideoMakerResult,
    execute_video_maker,
)

if PYSIDE6_AVAILABLE:
    from PySide6 import QtCore, QtGui, QtWidgets  # type: ignore
else:
    QtCore = None  # type: ignore
    QtGui = None  # type: ignore
    QtWidgets = None  # type: ignore


def _video_file_filter() -> str:
    exts = " ".join(f"*{ext}" for ext in SUPPORTED_VIDEO_EXTENSIONS)
    return f"Video Files ({exts});;All Files (*)"


def _audio_file_filter() -> str:
    exts = " ".join(f"*{ext}" for ext in SUPPORTED_AUDIO_EXTENSIONS)
    return f"Audio Files ({exts});;All Files (*)"


def _open_folder_in_explorer(folder: Path) -> None:
    target = str(folder.resolve())
    system_name = platform.system().lower()
    try:
        if system_name == "windows":
            os.startfile(target)  # type: ignore[attr-defined]
        elif system_name == "darwin":
            subprocess.Popen(["open", target])
        else:
            subprocess.Popen(["xdg-open", target])
    except OSError:
        pass


if PYSIDE6_AVAILABLE:
    class RenderWorker(QtCore.QObject):
        """Background worker executing a real feature render function off the UI thread."""

        progressUpdated = QtCore.Signal(object)
        completed = QtCore.Signal(object)
        failed = QtCore.Signal(str)

        def __init__(
            self,
            task_fn: Callable[[Callable[[FFmpegProgress], None], CancellationToken], object],
            cancel_token: CancellationToken,
        ) -> None:
            super().__init__()
            self._task_fn = task_fn
            self._cancel_token = cancel_token

        @QtCore.Slot()
        def run(self) -> None:
            try:
                result = self._task_fn(self.progressUpdated.emit, self._cancel_token)
                self.completed.emit(result)
            except Exception as exc:
                self.failed.emit(str(exc))


    class AITaskWorker(QtCore.QObject):
        """Background worker executing HTTPS free-tier AI requests off the UI thread."""

        completed = QtCore.Signal(object)
        failed = QtCore.Signal(str)

        def __init__(self, task_fn: Callable[[], object]) -> None:
            super().__init__()
            self._task_fn = task_fn

        @QtCore.Slot()
        def run(self) -> None:
            try:
                result = self._task_fn()
                self.completed.emit(result)
            except Exception as exc:
                self.failed.emit(str(exc))


    class FreeAIBridgeDialog(QtWidgets.QDialog):
        """Configuration, catalog sync, live model fetch, and quota monitor for free-tier AI."""

        def __init__(
            self,
            connector: FreeAIModelConnector,
            parent: Optional[QtWidgets.QWidget] = None,
        ) -> None:
            super().__init__(parent)
            self._connector = connector
            self._bg_thread: Optional[QtCore.QThread] = None
            self._bg_worker: Optional[AITaskWorker] = None

            self.setWindowTitle(f"Free-Tier AI Bridges — {APP_NAME}")
            self.setMinimumWidth(620)
            self.setModal(True)

            root = QtWidgets.QVBoxLayout(self)
            root.setSpacing(10)

            info = QtWidgets.QLabel(
                "Connects to user-configured free-tier AI REST endpoints (Bridge #1) for captions, "
                "DSP tuning, and framing suggestions (Bridge #2). Keys are never hardcoded or scraped; "
                "offline/rate-limited calls fall back to deterministic local rules."
            )
            info.setWordWrap(True)
            info.setStyleSheet("color: #9CA3AF; font-size: 12px;")
            root.addWidget(info)

            form_box = QtWidgets.QGroupBox("Provider, Model & Remote Catalog Settings")
            form = QtWidgets.QFormLayout(form_box)

            self._provider_combo = QtWidgets.QComboBox()
            for prof in self._connector.list_providers():
                self._provider_combo.addItem(prof.display_name, prof.provider_id)
            self._provider_combo.currentIndexChanged.connect(self._on_provider_changed)

            self._model_combo = QtWidgets.QComboBox()
            self._model_combo.setEditable(True)

            self._api_key_edit = QtWidgets.QLineEdit()
            self._api_key_edit.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
            self._api_key_edit.setPlaceholderText("Paste your own API key (saved locally) or leave blank for env var")
            self._key_status_lbl = QtWidgets.QLabel("")
            self._key_status_lbl.setStyleSheet("color: #93C5FD; font-size: 11px;")

            key_row = QtWidgets.QHBoxLayout()
            key_row.addWidget(self._api_key_edit, 1)
            clear_key_btn = QtWidgets.QPushButton("Clear Key")
            clear_key_btn.clicked.connect(self._on_clear_key)
            key_row.addWidget(clear_key_btn)

            self._custom_ep_edit = QtWidgets.QLineEdit()
            self._custom_ep_edit.setPlaceholderText("Custom OpenAI-compatible URL (e.g. http://127.0.0.1:11434/v1)")

            self._catalog_url_edit = QtWidgets.QLineEdit()
            self._catalog_url_edit.setPlaceholderText("Optional HTTPS JSON catalog URL ({'providers': [...]})")

            form.addRow("Provider:", self._provider_combo)
            form.addRow("Model:", self._model_combo)
            form.addRow("API Key:", key_row)
            form.addRow("Key Source:", self._key_status_lbl)
            form.addRow("Custom Endpoint:", self._custom_ep_edit)
            form.addRow("Remote Catalog URL:", self._catalog_url_edit)
            root.addWidget(form_box)

            quota_box = QtWidgets.QGroupBox("Client-Side Free-Tier Quota, Catalog Sync & Fallback")
            q_layout = QtWidgets.QVBoxLayout(quota_box)
            self._sync_status_lbl = QtWidgets.QLabel("")
            self._sync_status_lbl.setWordWrap(True)
            self._sync_status_lbl.setStyleSheet("color: #CBD5E1; font-size: 12px;")
            self._quota_lbl = QtWidgets.QLabel("")
            self._quota_lbl.setWordWrap(True)
            self._status_lbl = QtWidgets.QLabel("Ready.")
            self._status_lbl.setWordWrap(True)
            self._status_lbl.setStyleSheet("color: #34D399;")
            q_layout.addWidget(self._sync_status_lbl)
            q_layout.addWidget(self._quota_lbl)
            q_layout.addWidget(self._status_lbl)
            root.addWidget(quota_box)

            btn_row = QtWidgets.QHBoxLayout()
            self._save_btn = QtWidgets.QPushButton("Save Settings")
            self._save_btn.clicked.connect(self._on_save)
            self._sync_btn = QtWidgets.QPushButton("Sync Remote Catalog")
            self._sync_btn.clicked.connect(self._on_sync_catalog)
            self._fetch_btn = QtWidgets.QPushButton("Fetch Live Models")
            self._fetch_btn.clicked.connect(self._on_fetch_models)
            self._test_btn = QtWidgets.QPushButton("Test Connection")
            self._test_btn.setObjectName("PrimaryButton")
            self._test_btn.clicked.connect(self._on_test_connection)
            btn_row.addWidget(self._save_btn)
            btn_row.addWidget(self._sync_btn)
            btn_row.addWidget(self._fetch_btn)
            btn_row.addWidget(self._test_btn)
            root.addLayout(btn_row)

            close_row = QtWidgets.QHBoxLayout()
            close_row.addStretch(1)
            close_btn = QtWidgets.QPushButton("Close")
            close_btn.clicked.connect(self.accept)
            close_row.addWidget(close_btn)
            root.addLayout(close_row)

            self._load_fields_from_connector()

        def _load_fields_from_connector(self) -> None:
            cfg = self._connector.get_config()
            idx = self._provider_combo.findData(cfg.active_provider_id)
            if idx >= 0:
                self._provider_combo.blockSignals(True)
                self._provider_combo.setCurrentIndex(idx)
                self._provider_combo.blockSignals(False)
            self._custom_ep_edit.setText(cfg.custom_endpoint_url)
            self._catalog_url_edit.setText(cfg.remote_catalog_url)
            self._refresh_provider_details(cfg.active_model)

        def _refresh_provider_details(self, preferred_model: Optional[str] = None) -> None:
            pid = self._provider_combo.currentData()
            prof = self._connector.get_provider(pid)
            self._model_combo.clear()
            for m in prof.models:
                self._model_combo.addItem(m)
            target_model = preferred_model or prof.default_model
            if target_model and self._model_combo.findText(target_model) < 0:
                self._model_combo.addItem(target_model)
            if target_model:
                self._model_combo.setCurrentText(target_model)

            key, src = self._connector.resolve_api_key(prof.provider_id)
            self._key_status_lbl.setText(f"{mask_secret_key(key)} (source: {src}) | {prof.notes}")
            snap = self._connector.get_quota_snapshot(prof.provider_id)
            summary = self._connector.get_catalog_status_summary()
            cooldown_txt = (
                f" | Cooldown: {summary['cooldown_remaining_sec']}s"
                if summary["cooldown_remaining_sec"] > 0
                else ""
            )
            self._quota_lbl.setText(
                f"RPM: {snap.requests_in_minute}/{prof.free_tier_rpm_limit or 'unlim'} | "
                f"RPD: {snap.requests_today}/{prof.free_tier_rpd_limit or 'unlim'} | "
                f"Last HTTP: {snap.last_http_status or 'none'}{cooldown_txt}"
            )
            cat_url = summary["remote_catalog_url"] or "(not configured — using local defaults/cache)"
            sync_time = summary["last_catalog_sync_iso"] or "never"
            fb_state = (
                f"Local deterministic fallback ({summary['fallback_reason']})"
                if summary["offline_fallback_active"]
                else "Ready for live HTTPS AI requests"
            )
            self._sync_status_lbl.setText(
                f"Catalog Source: {summary['last_sync_source']} | Providers: {summary['providers_count']} | "
                f"Last Sync: {sync_time}\nCatalog URL: {cat_url}\nWorkflow Mode: {fb_state}"
            )

        def _on_provider_changed(self) -> None:
            self._api_key_edit.clear()
            self._refresh_provider_details()

        def _save_current_inputs(self) -> None:
            pid = self._provider_combo.currentData()
            self._connector.update_settings(
                active_provider_id=pid,
                active_model=self._model_combo.currentText().strip() or None,
                api_key=self._api_key_edit.text().strip() or None,
                custom_endpoint_url=self._custom_ep_edit.text(),
                remote_catalog_url=self._catalog_url_edit.text(),
            )
            self._api_key_edit.clear()
            self._refresh_provider_details(self._connector.get_config().active_model)

        def _on_save(self) -> None:
            try:
                self._save_current_inputs()
                self._status_lbl.setStyleSheet("color: #34D399;")
                self._status_lbl.setText("AI Bridge settings saved locally.")
            except ValueError as exc:
                self._status_lbl.setStyleSheet("color: #F87171;")
                self._status_lbl.setText(str(exc))

        def _on_clear_key(self) -> None:
            pid = self._provider_combo.currentData()
            self._connector.update_settings(active_provider_id=pid, clear_api_key=True)
            self._api_key_edit.clear()
            self._refresh_provider_details()
            self._status_lbl.setStyleSheet("color: #FBBF24;")
            self._status_lbl.setText("Stored API key cleared for active provider.")

        def _set_busy(self, busy: bool, message: str = "") -> None:
            for btn in (self._save_btn, self._sync_btn, self._fetch_btn, self._test_btn):
                btn.setEnabled(not busy)
            if message:
                self._status_lbl.setStyleSheet("color: #93C5FD;")
                self._status_lbl.setText(message)

        def _run_bg(self, label: str, fn: Callable[[], object], on_done: Callable[[object], None]) -> None:
            if self._bg_thread is not None:
                return
            try:
                self._save_current_inputs()
            except ValueError as exc:
                self._status_lbl.setStyleSheet("color: #F87171;")
                self._status_lbl.setText(str(exc))
                return

            self._set_busy(True, label)
            thread = QtCore.QThread(self)
            worker = AITaskWorker(fn)
            worker.moveToThread(thread)
            thread.started.connect(worker.run)
            worker.completed.connect(on_done)
            worker.failed.connect(self._on_bg_failed)
            worker.completed.connect(thread.quit)
            worker.failed.connect(thread.quit)
            thread.finished.connect(worker.deleteLater)
            thread.finished.connect(thread.deleteLater)
            thread.finished.connect(self._clear_bg)
            self._bg_thread = thread
            self._bg_worker = worker
            thread.start()

        def _clear_bg(self) -> None:
            self._bg_thread = None
            self._bg_worker = None
            self._set_busy(False)

        def _on_bg_failed(self, err: str) -> None:
            self._status_lbl.setStyleSheet("color: #F87171;")
            self._status_lbl.setText(err)

        def _on_sync_catalog(self) -> None:
            url = self._catalog_url_edit.text().strip()
            self._run_bg(
                "Syncing remote JSON model catalog over HTTPS...",
                lambda: self._connector.sync_remote_catalog(url),
                self._handle_catalog_result,
            )

        def _on_fetch_models(self) -> None:
            pid = self._provider_combo.currentData()
            self._run_bg(
                "Fetching live model list from provider...",
                lambda: self._connector.fetch_live_models_for_provider(pid),
                self._handle_catalog_result,
            )

        def _handle_catalog_result(self, res: object) -> None:
            self._refresh_provider_details(self._connector.get_config().active_model)
            ok = bool(getattr(res, "success", False))
            self._status_lbl.setStyleSheet("color: #34D399;" if ok else "color: #FBBF24;")
            if ok:
                self._status_lbl.setText(
                    f"Loaded {getattr(res, 'models_loaded', 0)} model entries via {getattr(res, 'source', '')}."
                )
            else:
                self._status_lbl.setText(str(getattr(res, "error_message", "Catalog sync failed.")))

        def _on_test_connection(self) -> None:
            pid = self._provider_combo.currentData()
            self._run_bg(
                "Testing HTTPS connection & quota...",
                lambda: self._connector.test_provider_connection(pid),
                self._handle_test_result,
            )

        def _handle_test_result(self, res: object) -> None:
            self._refresh_provider_details(self._connector.get_config().active_model)
            ok = bool(getattr(res, "success", False))
            self._status_lbl.setStyleSheet("color: #34D399;" if ok else "color: #F87171;")
            self._status_lbl.setText(
                f"{getattr(res, 'message', '')} ({getattr(res, 'latency_ms', 0.0)} ms) | "
                f"{getattr(res, 'rate_limit_info', '')}"
            )

        def closeEvent(self, event: QtGui.QCloseEvent) -> None:
            if self._bg_thread is not None:
                self._bg_thread.quit()
                self._bg_thread.wait(2000)
            super().closeEvent(event)


    class LicenseDialog(QtWidgets.QDialog):
        """Trial status, License Key activation, and verified Owner tools dialog."""

        statusChanged = QtCore.Signal()

        def __init__(
            self,
            engine: TrialLicenseEngine,
            parent: Optional[QtWidgets.QWidget] = None,
        ) -> None:
            super().__init__(parent)
            self._engine = engine
            self.setWindowTitle(f"Trial & License — {APP_NAME}")
            self.setMinimumWidth(560)
            self.setModal(True)

            root = QtWidgets.QVBoxLayout(self)
            root.setSpacing(12)

            # Status Summary Card
            status_box = QtWidgets.QGroupBox("Current License / Trial Status")
            status_form = QtWidgets.QFormLayout(status_box)
            self._mode_lbl = QtWidgets.QLabel("")
            self._mode_lbl.setWordWrap(True)
            self._plan_lbl = QtWidgets.QLabel("")
            self._quota_lbl = QtWidgets.QLabel("")
            self._expiry_lbl = QtWidgets.QLabel("")
            self._device_id_edit = QtWidgets.QLineEdit()
            self._device_id_edit.setReadOnly(True)
            self._fp_edit = QtWidgets.QLineEdit()
            self._fp_edit.setReadOnly(True)
            self._warning_lbl = QtWidgets.QLabel("")
            self._warning_lbl.setWordWrap(True)
            self._warning_lbl.setStyleSheet("color: #FBBF24;")

            dev_row = QtWidgets.QHBoxLayout()
            dev_row.addWidget(self._device_id_edit, 1)
            copy_id_btn = QtWidgets.QPushButton("Copy ID")
            copy_id_btn.clicked.connect(self._copy_device_id)
            dev_row.addWidget(copy_id_btn)

            fp_row = QtWidgets.QHBoxLayout()
            fp_row.addWidget(self._fp_edit, 1)
            copy_fp_btn = QtWidgets.QPushButton("Copy Fingerprint")
            copy_fp_btn.clicked.connect(self._copy_fingerprint)
            fp_row.addWidget(copy_fp_btn)

            status_form.addRow("Status:", self._mode_lbl)
            status_form.addRow("Plan / Tier:", self._plan_lbl)
            status_form.addRow("Exports:", self._quota_lbl)
            status_form.addRow("Expires:", self._expiry_lbl)
            status_form.addRow("Device ID:", dev_row)
            status_form.addRow("Device Fingerprint:", fp_row)
            status_form.addRow("Notices:", self._warning_lbl)
            root.addWidget(status_box)

            # Activation Group
            act_box = QtWidgets.QGroupBox("Activate Owner-Issued License Key")
            act_layout = QtWidgets.QVBoxLayout(act_box)
            self._key_input = QtWidgets.QLineEdit()
            self._key_input.setPlaceholderText("Paste signed key (TA4IF1.<payload>.<signature>)")
            act_layout.addWidget(self._key_input)

            act_btns = QtWidgets.QHBoxLayout()
            activate_btn = QtWidgets.QPushButton("Activate License")
            activate_btn.setObjectName("PrimaryButton")
            activate_btn.clicked.connect(self._on_activate)
            deactivate_btn = QtWidgets.QPushButton("Deactivate Stored License")
            deactivate_btn.clicked.connect(self._on_deactivate)
            act_btns.addWidget(activate_btn)
            act_btns.addWidget(deactivate_btn)
            act_btns.addStretch(1)
            act_layout.addLayout(act_btns)
            root.addWidget(act_box)

            # Owner Admin Tools (strictly requires verified owner_secret)
            owner_box = QtWidgets.QGroupBox("Owner Tools (Requires Private Owner Secret)")
            owner_layout = QtWidgets.QGridLayout(owner_box)
            self._owner_secret_edit = QtWidgets.QLineEdit()
            self._owner_secret_edit.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
            self._owner_secret_edit.setPlaceholderText("Enter TRICK_A4IF_LICENSE_SECRET")
            self._trial_days_spin = QtWidgets.QSpinBox()
            self._trial_days_spin.setRange(1, 365)
            self._trial_days_spin.setValue(DEFAULT_TRIAL_DAYS)
            self._trial_exports_spin = QtWidgets.QSpinBox()
            self._trial_exports_spin.setRange(0, 10000)
            self._trial_exports_spin.setValue(DEFAULT_TRIAL_MAX_EXPORTS)

            owner_layout.addWidget(QtWidgets.QLabel("Owner Secret:"), 0, 0)
            owner_layout.addWidget(self._owner_secret_edit, 0, 1, 1, 3)
            owner_layout.addWidget(QtWidgets.QLabel("Trial Days:"), 1, 0)
            owner_layout.addWidget(self._trial_days_spin, 1, 1)
            owner_layout.addWidget(QtWidgets.QLabel("Max Exports (0=unlim):"), 1, 2)
            owner_layout.addWidget(self._trial_exports_spin, 1, 3)

            unlock_btn = QtWidgets.QPushButton("Clear Clock Tamper Lock")
            unlock_btn.clicked.connect(self._on_clear_tamper)
            reset_trial_btn = QtWidgets.QPushButton("Owner Reset Trial")
            reset_trial_btn.clicked.connect(self._on_reset_trial)
            owner_layout.addWidget(unlock_btn, 2, 0, 1, 2)
            owner_layout.addWidget(reset_trial_btn, 2, 2, 1, 2)
            root.addWidget(owner_box)

            close_row = QtWidgets.QHBoxLayout()
            close_row.addStretch(1)
            close_btn = QtWidgets.QPushButton("Close")
            close_btn.clicked.connect(self.accept)
            close_row.addWidget(close_btn)
            root.addLayout(close_row)

            self.refresh_status()

        def refresh_status(self) -> None:
            st: LicenseStatus = self._engine.get_status(persist_last_seen=False)
            color = "#34D399" if st.is_active else "#F87171"
            self._mode_lbl.setStyleSheet(f"color: {color}; font-weight: 600;")
            self._mode_lbl.setText(f"[{st.mode.value.upper()}] {st.status_message}")
            self._plan_lbl.setText(st.plan_name)

            if st.is_licensed:
                lim = str(st.license_exports_limit) if st.license_exports_limit is not None else "Unlimited"
                self._quota_lbl.setText(f"{st.license_exports_used} / {lim}")
                self._expiry_lbl.setText(
                    "Lifetime" if st.is_lifetime else (st.license_expires_iso or "N/A")
                )
            else:
                lim = str(st.trial_exports_limit) if st.trial_exports_limit is not None else "Unlimited"
                self._quota_lbl.setText(f"{st.trial_exports_used} / {lim}")
                self._expiry_lbl.setText(st.trial_expires_iso or "N/A")

            self._device_id_edit.setText(st.device_id)
            self._fp_edit.setText(st.device_fingerprint)

            notes = []
            if st.tamper_warning:
                notes.append(st.tamper_warning)
            if st.using_default_secret:
                notes.append(
                    "Default local signing salt active. Set TRICK_A4IF_LICENSE_SECRET "
                    "in production builds for owner-private key signing."
                )
            self._warning_lbl.setText(" | ".join(notes) if notes else "None")

        def _copy_device_id(self) -> None:
            QtWidgets.QApplication.clipboard().setText(self._device_id_edit.text())

        def _copy_fingerprint(self) -> None:
            QtWidgets.QApplication.clipboard().setText(self._fp_edit.text())

        def _on_activate(self) -> None:
            key = self._key_input.text().strip()
            if not key:
                QtWidgets.QMessageBox.warning(self, "Missing Key", "Please paste a license key first.")
                return
            decision = self._engine.activate_license(key)
            self.refresh_status()
            self.statusChanged.emit()
            if decision.allowed:
                QtWidgets.QMessageBox.information(self, "Activated", decision.reason)
                self._key_input.clear()
            else:
                QtWidgets.QMessageBox.warning(self, "Activation Failed", decision.reason)

        def _on_deactivate(self) -> None:
            self._engine.deactivate_license()
            self.refresh_status()
            self.statusChanged.emit()

        def _on_clear_tamper(self) -> None:
            try:
                self._engine.owner_clear_clock_tamper(
                    owner_secret=self._owner_secret_edit.text(),
                )
                self.refresh_status()
                self.statusChanged.emit()
                QtWidgets.QMessageBox.information(self, "Unlocked", "Clock-tamper flag cleared.")
            except (PermissionError, ValueError) as exc:
                QtWidgets.QMessageBox.warning(self, "Owner Verification Failed", str(exc))

        def _on_reset_trial(self) -> None:
            try:
                policy = TrialPolicy(
                    duration_hours=float(self._trial_days_spin.value()) * 24.0,
                    max_exports=int(self._trial_exports_spin.value()),
                )
                self._engine.owner_reset_trial(
                    owner_secret=self._owner_secret_edit.text(),
                    policy=policy,
                )
                self.refresh_status()
                self.statusChanged.emit()
                QtWidgets.QMessageBox.information(self, "Trial Reset", "Trial policy reset by owner.")
            except (PermissionError, ValueError) as exc:
                QtWidgets.QMessageBox.warning(self, "Owner Verification Failed", str(exc))


    class MainWindow(QtWidgets.QMainWindow):
        """Primary desktop window hosting Video Maker, SHORTS, MOVIE CUT, preview, and licensing."""

        def __init__(self) -> None:
            super().__init__()
            self._paths = ensure_directories(get_app_paths())
            self._engine = TrialLicenseEngine(paths=self._paths)
            self._binaries: BinaryLocations = check_binaries(self._paths)
            self._recommended_tier: PerformanceTier = detect_recommended_tier()

            self._active_thread: Optional[QtCore.QThread] = None
            self._active_worker: Optional[RenderWorker] = None
            self._active_cancel_token: Optional[CancellationToken] = None
            self._last_output_path: Optional[Path] = None
            self._ai_connector = FreeAIModelConnector(paths=self._paths)
            self._ai_bridge = FreeAIWorkflowBridge(self._ai_connector)
            self._ai_thread: Optional[QtCore.QThread] = None
            self._ai_worker: Optional[AITaskWorker] = None

            # Per-tab loaded media and trim state so switching tabs restores preview & timeline
            self._tab_media: Dict[int, Tuple[Optional[Path], Optional[MediaInfo]]] = {
                0: (None, None),
                1: (None, None),
                2: (None, None),
            }
            self._tab_trims: Dict[int, Tuple[float, float]] = {}

            self.setWindowTitle(f"{APP_NAME} v{APP_VERSION}")
            self.resize(1280, 820)
            self.setMinimumSize(980, 660)

            self._build_ui()
            self._apply_tier_change()
            self._refresh_binary_status()
            self._refresh_license_status(persist_last_seen=True)
            self._refresh_ai_status()

            if not self._binaries.ffmpeg_available or not self._binaries.ffprobe_available:
                self._append_log(
                    f"[BINARY CHECK] {self._binaries.missing_message or 'FFmpeg/FFprobe missing.'}"
                )

        # ------------------------------------------------------------------
        # UI Construction
        # ------------------------------------------------------------------

        def _build_ui(self) -> None:
            central = QtWidgets.QWidget()
            self.setCentralWidget(central)
            root = QtWidgets.QVBoxLayout(central)
            root.setContentsMargins(14, 12, 14, 12)
            root.setSpacing(10)

            root.addWidget(self._build_header_bar())

            splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
            splitter.setChildrenCollapsible(False)

            # Left: Feature Tabs
            self._tabs = QtWidgets.QTabWidget()
            self._tabs.addTab(self._wrap_scroll(self._build_video_maker_tab()), "Video Maker")
            self._tabs.addTab(self._wrap_scroll(self._build_shorts_tab()), "SHORTS")
            self._tabs.addTab(self._wrap_scroll(self._build_movie_cut_tab()), "MOVIE CUT")
            self._tabs.currentChanged.connect(self._on_tab_changed)
            splitter.addWidget(self._tabs)

            # Right: Shared Preview, Interactive Crop, Timeline, Progress & Diagnostics
            right_pane = QtWidgets.QWidget()
            right_layout = QtWidgets.QVBoxLayout(right_pane)
            right_layout.setContentsMargins(6, 0, 0, 0)
            right_layout.setSpacing(8)

            self._preview = VideoPreviewWidget()
            self._preview.cropChanged.connect(self._on_preview_crop_changed)
            right_layout.addWidget(self._preview, 3)

            self._timeline = TimelineTrimWidget()
            self._timeline.positionChanged.connect(self._preview.seek_to)
            self._timeline.trimRangeChanged.connect(self._on_trim_range_changed)
            right_layout.addWidget(self._timeline)

            self._progress_panel = RenderProgressPanel()
            right_layout.addWidget(self._progress_panel)

            log_header = QtWidgets.QHBoxLayout()
            log_lbl = QtWidgets.QLabel("Diagnostics, Warnings & Output Log")
            log_lbl.setStyleSheet("font-weight: 600; color: #93C5FD;")
            self._open_out_btn = QtWidgets.QPushButton("Open Output Folder")
            self._open_out_btn.clicked.connect(self._on_open_output_folder)
            log_header.addWidget(log_lbl)
            log_header.addStretch(1)
            log_header.addWidget(self._open_out_btn)
            right_layout.addLayout(log_header)

            self._log_box = QtWidgets.QPlainTextEdit()
            self._log_box.setReadOnly(True)
            self._log_box.setMaximumHeight(130)
            right_layout.addWidget(self._log_box, 1)

            splitter.addWidget(right_pane)
            splitter.setSizes([520, 740])
            root.addWidget(splitter, 1)

        def _wrap_scroll(self, widget: QtWidgets.QWidget) -> QtWidgets.QScrollArea:
            scroll = QtWidgets.QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
            scroll.setWidget(widget)
            return scroll

        def _build_header_bar(self) -> QtWidgets.QFrame:
            bar = QtWidgets.QFrame()
            bar.setObjectName("PanelCard")
            layout = QtWidgets.QHBoxLayout(bar)
            layout.setContentsMargins(14, 10, 14, 10)
            layout.setSpacing(12)

            title_col = QtWidgets.QVBoxLayout()
            title_col.setSpacing(2)
            title = QtWidgets.QLabel(f"{APP_NAME}  v{APP_VERSION}")
            title.setStyleSheet("font-size: 16px; font-weight: 700; color: #22D3EE;")
            subtitle = QtWidgets.QLabel(
                "Desktop Media Processing Suite — Local FFmpeg/DSP & Manual Framing Tools"
            )
            subtitle.setStyleSheet("font-size: 11px; color: #9CA3AF;")
            title_col.addWidget(title)
            title_col.addWidget(subtitle)
            layout.addLayout(title_col, 1)

            layout.addWidget(QtWidgets.QLabel("Performance:"))
            self._tier_combo = QtWidgets.QComboBox()
            for tier in (PerformanceTier.LOW, PerformanceTier.MEDIUM, PerformanceTier.HIGH):
                prof = PERFORMANCE_PROFILES[tier]
                suffix = " (Recommended)" if tier == self._recommended_tier else ""
                self._tier_combo.addItem(f"{prof.label}{suffix}", tier.value)
            rec_idx = self._tier_combo.findData(self._recommended_tier.value)
            if rec_idx >= 0:
                self._tier_combo.setCurrentIndex(rec_idx)
            self._tier_combo.currentIndexChanged.connect(self._apply_tier_change)
            layout.addWidget(self._tier_combo)

            self._ai_btn = QtWidgets.QPushButton("AI Bridges")
            self._ai_btn.clicked.connect(self._on_open_ai_bridge_dialog)
            layout.addWidget(self._ai_btn)

            self._bin_badge = QtWidgets.QPushButton("FFmpeg: Checking...")
            self._bin_badge.clicked.connect(self._on_show_binary_diagnostics)
            layout.addWidget(self._bin_badge)

            self._lic_badge = QtWidgets.QPushButton("License: Checking...")
            self._lic_badge.setObjectName("PrimaryButton")
            self._lic_badge.clicked.connect(self._on_open_license_dialog)
            layout.addWidget(self._lic_badge)

            return bar

        # ------------------------------------------------------------------
        # Tab 1: Video Maker
        # ------------------------------------------------------------------

        def _build_video_maker_tab(self) -> QtWidgets.QWidget:
            panel = QtWidgets.QWidget()
            layout = QtWidgets.QVBoxLayout(panel)
            layout.setSpacing(10)

            # Inputs Group
            in_group = QtWidgets.QGroupBox("Main Video & Output")
            in_form = QtWidgets.QFormLayout(in_group)
            self._vm_main_edit, vm_main_row = self._make_file_picker_row(
                "Select main video...",
                lambda: self._pick_video_for_tab(0, self._vm_main_edit),
                lambda: self._clear_tab_video(0, self._vm_main_edit),
            )
            self._vm_out_dir_edit, vm_out_row = self._make_folder_picker_row(
                str(self._paths.output_dir)
            )
            self._vm_filename_edit = QtWidgets.QLineEdit()
            self._vm_filename_edit.setPlaceholderText("Optional output filename (e.g. my_edit.mp4)")
            self._vm_template_combo = QtWidgets.QComboBox()
            self._vm_template_combo.addItems(list(VIDEO_MAKER_TEMPLATES))
            self._vm_template_combo.setCurrentText(DEFAULT_VIDEO_MAKER_TEMPLATE)

            in_form.addRow("Main Video:", vm_main_row)
            in_form.addRow("Output Folder:", vm_out_row)
            in_form.addRow("Filename:", self._vm_filename_edit)
            in_form.addRow("Template:", self._vm_template_combo)
            layout.addWidget(in_group)

            # Personal Reaction Video Group
            pers_group = QtWidgets.QGroupBox("Personal Video Overlay (Optional)")
            pers_form = QtWidgets.QFormLayout(pers_group)
            self._vm_pers_edit, vm_pers_row = self._make_file_picker_row(
                "Optional personal/reaction video...",
                lambda: self._pick_simple_file(self._vm_pers_edit, "Select Personal Video", _video_file_filter()),
                lambda: self._vm_pers_edit.clear(),
            )
            self._vm_pers_pos = QtWidgets.QComboBox()
            self._vm_pers_pos.addItems(list(PERSONAL_VIDEO_POSITIONS))
            self._vm_pers_pos.setCurrentText("bottom_right")

            self._vm_pers_scale = QtWidgets.QDoubleSpinBox()
            self._vm_pers_scale.setRange(0.12, 0.55)
            self._vm_pers_scale.setSingleStep(0.02)
            self._vm_pers_scale.setValue(DEFAULT_PERSONAL_VIDEO_SCALE)

            self._vm_pers_start = QtWidgets.QDoubleSpinBox()
            self._vm_pers_start.setRange(0.0, 36000.0)
            self._vm_pers_start.setSingleStep(1.0)

            self._vm_pers_dur = QtWidgets.QDoubleSpinBox()
            self._vm_pers_dur.setRange(0.0, 36000.0)
            self._vm_pers_dur.setSpecialValueText("Full Clip")

            self._vm_pers_audio = QtWidgets.QCheckBox("Mix Personal Video Audio")

            pers_form.addRow("Personal Video:", vm_pers_row)
            pers_form.addRow("Position:", self._vm_pers_pos)
            pers_form.addRow("Scale (0.12-0.55):", self._vm_pers_scale)
            pers_form.addRow("Start Time (s):", self._vm_pers_start)
            pers_form.addRow("Max Duration (s):", self._vm_pers_dur)
            pers_form.addRow("", self._vm_pers_audio)
            layout.addWidget(pers_group)

            # Blocker & Frame Text Group
            blk_group = QtWidgets.QGroupBox("Blocker Video & Frame Text (Optional)")
            blk_form = QtWidgets.QFormLayout(blk_group)
            self._vm_blk_edit, vm_blk_row = self._make_file_picker_row(
                "Optional blocker cutaway video...",
                lambda: self._pick_simple_file(self._vm_blk_edit, "Select Blocker Video", _video_file_filter()),
                lambda: self._vm_blk_edit.clear(),
            )
            self._vm_blk_place = QtWidgets.QComboBox()
            self._vm_blk_place.addItems(list(BLOCKER_PLACEMENTS))
            self._vm_blk_place.setCurrentText(DEFAULT_BLOCKER_PLACEMENT)

            self._vm_blk_audio = QtWidgets.QComboBox()
            self._vm_blk_audio.addItems(list(BLOCKER_AUDIO_MODES))

            self._vm_text_edit = QtWidgets.QLineEdit()
            self._vm_text_edit.setPlaceholderText("Optional frame caption text...")
            self._vm_text_pos = QtWidgets.QComboBox()
            self._vm_text_pos.addItems(["top", "bottom"])

            blk_form.addRow("Blocker Video:", vm_blk_row)
            blk_form.addRow("Placement:", self._vm_blk_place)
            blk_form.addRow("Blocker Audio:", self._vm_blk_audio)
            blk_form.addRow("Frame Text:", self._vm_text_edit)
            blk_form.addRow("Text Position:", self._vm_text_pos)
            layout.addWidget(blk_group)

            self._vm_start_btn = QtWidgets.QPushButton("Start Video Maker Render")
            self._vm_start_btn.setObjectName("PrimaryButton")
            self._vm_start_btn.setMinimumHeight(42)
            self._vm_start_btn.clicked.connect(self._on_run_video_maker)
            layout.addWidget(self._vm_start_btn)
            layout.addStretch(1)
            return panel

        # ------------------------------------------------------------------
        # Tab 2: SHORTS
        # ------------------------------------------------------------------

        def _build_shorts_tab(self) -> QtWidgets.QWidget:
            panel = QtWidgets.QWidget()
            layout = QtWidgets.QVBoxLayout(panel)
            layout.setSpacing(10)

            in_group = QtWidgets.QGroupBox("Vertical 9:16 Input & Output")
            in_form = QtWidgets.QFormLayout(in_group)
            self._sh_input_edit, sh_in_row = self._make_file_picker_row(
                "Select source video for SHORTS...",
                lambda: self._pick_video_for_tab(1, self._sh_input_edit),
                lambda: self._clear_tab_video(1, self._sh_input_edit),
            )
            self._sh_out_dir_edit, sh_out_row = self._make_folder_picker_row(
                str(self._paths.output_dir)
            )
            self._sh_filename_edit = QtWidgets.QLineEdit()
            self._sh_filename_edit.setPlaceholderText("Optional output filename (e.g. my_short.mp4)")
            self._sh_res_combo = QtWidgets.QComboBox()
            self._sh_res_combo.addItem("720x1280 (9:16 Default)", (720, 1280))
            self._sh_res_combo.addItem("1080x1920 (9:16 Full HD)", (1080, 1920))
            self._sh_res_combo.addItem("540x960 (9:16 Lite)", (540, 960))

            in_form.addRow("Source Video:", sh_in_row)
            in_form.addRow("Output Folder:", sh_out_row)
            in_form.addRow("Filename:", self._sh_filename_edit)
            in_form.addRow("Resolution:", self._sh_res_combo)
            layout.addWidget(in_group)

            # Framing & Subject Tracking
            frm_group = QtWidgets.QGroupBox("Framing & Subject Tracking")
            frm_form = QtWidgets.QFormLayout(frm_group)
            self._sh_crop_mode = QtWidgets.QComboBox()
            self._sh_crop_mode.addItems(list(SHORTS_CROP_MODES))
            self._sh_crop_mode.currentTextChanged.connect(self._on_shorts_crop_mode_changed)

            self._sh_style_combo = QtWidgets.QComboBox()
            self._sh_style_combo.addItems(list(SHORTS_FRAMING_STYLES))

            self._sh_x_spin = QtWidgets.QDoubleSpinBox()
            self._sh_x_spin.setRange(0.0, 1.0)
            self._sh_x_spin.setSingleStep(0.05)
            self._sh_x_spin.setValue(0.5)
            self._sh_x_spin.setEnabled(False)

            self._sh_y_spin = QtWidgets.QDoubleSpinBox()
            self._sh_y_spin.setRange(0.0, 1.0)
            self._sh_y_spin.setSingleStep(0.05)
            self._sh_y_spin.setValue(0.5)
            self._sh_y_spin.setEnabled(False)

            track_note = QtWidgets.QLabel(
                "OpenCV Face/Motion Tracking: Available"
                if is_opencv_tracking_available()
                else "OpenCV/NumPy not installed — AUTO uses deterministic center-crop fallback."
            )
            track_note.setWordWrap(True)
            track_note.setStyleSheet(
                "color: #34D399; font-size: 12px;"
                if is_opencv_tracking_available()
                else "color: #FBBF24; font-size: 12px;"
            )

            frm_form.addRow("Crop Mode:", self._sh_crop_mode)
            frm_form.addRow("Framing Style:", self._sh_style_combo)
            frm_form.addRow("Manual X (0-1):", self._sh_x_spin)
            frm_form.addRow("Manual Y (0-1):", self._sh_y_spin)
            frm_form.addRow("Tracker:", track_note)
            layout.addWidget(frm_group)

            # Silence Cut & Audio/BGM Balance
            aud_group = QtWidgets.QGroupBox("Silence Cut & Voice / BGM Balance")
            aud_form = QtWidgets.QFormLayout(aud_group)
            self._sh_remove_silence = QtWidgets.QCheckBox("Cut Silent Gaps (FFmpeg silencedetect)")
            self._sh_sil_thresh = QtWidgets.QDoubleSpinBox()
            self._sh_sil_thresh.setRange(-70.0, -5.0)
            self._sh_sil_thresh.setValue(-35.0)
            self._sh_sil_min = QtWidgets.QDoubleSpinBox()
            self._sh_sil_min.setRange(0.15, 5.0)
            self._sh_sil_min.setSingleStep(0.1)
            self._sh_sil_min.setValue(0.6)

            self._sh_bgm_edit, sh_bgm_row = self._make_file_picker_row(
                "Optional BGM audio track...",
                lambda: self._pick_simple_file(self._sh_bgm_edit, "Select BGM Audio", _audio_file_filter()),
                lambda: self._sh_bgm_edit.clear(),
            )
            self._sh_voice_gain = QtWidgets.QDoubleSpinBox()
            self._sh_voice_gain.setRange(-24.0, 18.0)
            self._sh_voice_gain.setValue(0.0)
            self._sh_bgm_gain = QtWidgets.QDoubleSpinBox()
            self._sh_bgm_gain.setRange(-36.0, 12.0)
            self._sh_bgm_gain.setValue(-12.0)
            self._sh_ducking = QtWidgets.QCheckBox("Auto-Duck BGM Under Speech")
            self._sh_ducking.setChecked(True)
            self._sh_voice_clean = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
            self._sh_voice_clean.setRange(0, 100)
            self._sh_voice_clean.setValue(0)
            self._sh_voice_clean_lbl = QtWidgets.QLabel("0%")
            self._sh_voice_clean.valueChanged.connect(
                lambda v: self._sh_voice_clean_lbl.setText(f"{v}%")
            )
            sh_vc_row = QtWidgets.QHBoxLayout()
            sh_vc_row.addWidget(self._sh_voice_clean, 1)
            sh_vc_row.addWidget(self._sh_voice_clean_lbl)
            self._sh_loudnorm = QtWidgets.QCheckBox("Loudness Normalize (-16 LUFS)")

            self._sh_caption_edit = QtWidgets.QLineEdit()
            self._sh_caption_edit.setPlaceholderText("Optional vertical caption text...")
            self._sh_caption_pos = QtWidgets.QComboBox()
            self._sh_caption_pos.addItems(["bottom", "center", "top"])
            self._sh_ai_btn = QtWidgets.QPushButton("AI Suggest Caption & Audio")
            self._sh_ai_btn.clicked.connect(self._on_ai_suggest_shorts)

            aud_form.addRow("", self._sh_remove_silence)
            aud_form.addRow("Silence Threshold (dB):", self._sh_sil_thresh)
            aud_form.addRow("Min Silence (s):", self._sh_sil_min)
            aud_form.addRow("BGM Audio:", sh_bgm_row)
            aud_form.addRow("Voice Gain (dB):", self._sh_voice_gain)
            aud_form.addRow("BGM Gain (dB):", self._sh_bgm_gain)
            aud_form.addRow("", self._sh_ducking)
            aud_form.addRow("Voice Clean DSP:", sh_vc_row)
            aud_form.addRow("", self._sh_loudnorm)
            aud_form.addRow("Caption Text:", self._sh_caption_edit)
            aud_form.addRow("Caption Position:", self._sh_caption_pos)
            aud_form.addRow("AI Helper:", self._sh_ai_btn)
            layout.addWidget(aud_group)

            self._sh_start_btn = QtWidgets.QPushButton("Generate SHORTS Video")
            self._sh_start_btn.setObjectName("PrimaryButton")
            self._sh_start_btn.setMinimumHeight(42)
            self._sh_start_btn.clicked.connect(self._on_run_shorts)
            layout.addWidget(self._sh_start_btn)
            layout.addStretch(1)
            return panel

        # ------------------------------------------------------------------
        # Tab 3: MOVIE CUT
        # ------------------------------------------------------------------

        def _build_movie_cut_tab(self) -> QtWidgets.QWidget:
            panel = QtWidgets.QWidget()
            layout = QtWidgets.QVBoxLayout(panel)
            layout.setSpacing(10)

            # Input & Personal Overlay
            in_group = QtWidgets.QGroupBox("Movie Input, Output & Personal Video")
            in_form = QtWidgets.QFormLayout(in_group)
            self._mc_input_edit, mc_in_row = self._make_file_picker_row(
                "Select movie / video clip...",
                lambda: self._pick_video_for_tab(2, self._mc_input_edit),
                lambda: self._clear_tab_video(2, self._mc_input_edit),
            )
            self._mc_out_dir_edit, mc_out_row = self._make_folder_picker_row(
                str(self._paths.output_dir)
            )
            self._mc_filename_edit = QtWidgets.QLineEdit()
            self._mc_filename_edit.setPlaceholderText("Optional output filename (e.g. my_movie_cut.mp4)")
            self._mc_pers_edit, mc_pers_row = self._make_file_picker_row(
                "Optional personal video...",
                lambda: self._pick_simple_file(self._mc_pers_edit, "Select Personal Video", _video_file_filter()),
                lambda: self._mc_pers_edit.clear(),
            )
            self._mc_pers_pos = QtWidgets.QComboBox()
            self._mc_pers_pos.addItems(list(MOVIE_CUT_PERSONAL_POSITIONS))
            self._mc_pers_pos.setCurrentText("bottom_right")

            self._mc_pers_scale = QtWidgets.QDoubleSpinBox()
            self._mc_pers_scale.setRange(0.12, 0.55)
            self._mc_pers_scale.setSingleStep(0.02)
            self._mc_pers_scale.setValue(DEFAULT_PERSONAL_VIDEO_SCALE)

            self._mc_pers_start = QtWidgets.QDoubleSpinBox()
            self._mc_pers_start.setRange(0.0, 36000.0)
            self._mc_pers_start.setSingleStep(1.0)

            self._mc_pers_audio = QtWidgets.QCheckBox("Mix Personal Video Audio")

            in_form.addRow("Movie Clip:", mc_in_row)
            in_form.addRow("Output Folder:", mc_out_row)
            in_form.addRow("Filename:", self._mc_filename_edit)
            in_form.addRow("Personal Video:", mc_pers_row)
            in_form.addRow("Personal Position:", self._mc_pers_pos)
            in_form.addRow("Personal Scale:", self._mc_pers_scale)
            in_form.addRow("Personal Start (s):", self._mc_pers_start)
            in_form.addRow("", self._mc_pers_audio)
            layout.addWidget(in_group)

            # Crop, Fit, Mirror & Freeze
            geo_group = QtWidgets.QGroupBox("Crop, Fit, Mirror & FREEZE")
            geo_form = QtWidgets.QFormLayout(geo_group)
            self._mc_crop_mode = QtWidgets.QComboBox()
            self._mc_crop_mode.addItems(list(MOVIE_CUT_CROP_MODES))
            self._mc_crop_mode.setCurrentText(DEFAULT_MOVIE_CUT_CROP_MODE)
            self._mc_crop_mode.currentTextChanged.connect(self._on_mc_crop_mode_changed)

            self._mc_fit_mode = QtWidgets.QComboBox()
            self._mc_fit_mode.addItems(list(MOVIE_CUT_FIT_MODES))
            self._mc_fit_mode.setCurrentText(DEFAULT_MOVIE_CUT_FIT_MODE)
            self._mc_fit_mode.currentTextChanged.connect(self._preview_fit_changed)

            self._mc_crop_summary = QtWidgets.QLabel("Full frame (drag crop box in preview when MANUAL)")
            self._mc_crop_summary.setStyleSheet("color: #9CA3AF; font-size: 12px;")

            self._mc_mirror = QtWidgets.QCheckBox("Mirror (Horizontal Flip)")
            self._mc_mirror.toggled.connect(self._on_mc_mirror_toggled)

            self._mc_flip_every = QtWidgets.QDoubleSpinBox()
            self._mc_flip_every.setRange(0.0, 600.0)
            self._mc_flip_every.setSingleStep(1.0)
            self._mc_flip_every.setSpecialValueText("Off")

            freeze_row = QtWidgets.QHBoxLayout()
            self._mc_play_for = QtWidgets.QDoubleSpinBox()
            self._mc_play_for.setRange(0.5, 600.0)
            self._mc_play_for.setValue(DEFAULT_MOVIE_CUT_PLAY_FOR_SEC)
            self._mc_freeze_for = QtWidgets.QDoubleSpinBox()
            self._mc_freeze_for.setRange(0.0, 15.0)
            self._mc_freeze_for.setSingleStep(0.5)
            self._mc_freeze_for.setSpecialValueText("Off")
            freeze_row.addWidget(QtWidgets.QLabel("Play (s):"))
            freeze_row.addWidget(self._mc_play_for)
            freeze_row.addWidget(QtWidgets.QLabel("Freeze (s):"))
            freeze_row.addWidget(self._mc_freeze_for)

            self._mc_subtle_zoom = QtWidgets.QDoubleSpinBox()
            self._mc_subtle_zoom.setRange(1.0, 1.25)
            self._mc_subtle_zoom.setSingleStep(0.02)
            self._mc_subtle_zoom.setDecimals(2)
            self._mc_subtle_zoom.setValue(1.0)
            self._mc_subtle_zoom.setSpecialValueText("1.00 (Off)")

            geo_form.addRow("Crop Mode:", self._mc_crop_mode)
            geo_form.addRow("Fit Mode:", self._mc_fit_mode)
            geo_form.addRow("Crop Box:", self._mc_crop_summary)
            geo_form.addRow("", self._mc_mirror)
            geo_form.addRow("Flip Every (s):", self._mc_flip_every)
            geo_form.addRow("FREEZE:", freeze_row)
            geo_form.addRow("Subtle Zoom (1.00-1.25):", self._mc_subtle_zoom)
            layout.addWidget(geo_group)

            # Audio DSP
            aud_group = QtWidgets.QGroupBox("Audio DSP (FFmpeg Filtering)")
            aud_form = QtWidgets.QFormLayout(aud_group)
            self._mc_ai_voice_cut = QtWidgets.QCheckBox("AI Voice Cut (Stereo Center/Vocal Attenuation DSP)")
            self._mc_bgm_remover = QtWidgets.QCheckBox("Background Music Remover (Speech Bandpass/Denoise DSP)")
            self._mc_voice_strength = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
            self._mc_voice_strength.setRange(0, 100)
            self._mc_voice_strength.setValue(int(DEFAULT_VOICE_CLEAR_STRENGTH * 100))
            self._mc_voice_strength_lbl = QtWidgets.QLabel(f"{int(DEFAULT_VOICE_CLEAR_STRENGTH * 100)}%")
            self._mc_voice_strength.valueChanged.connect(
                lambda v: self._mc_voice_strength_lbl.setText(f"{v}%")
            )
            str_row = QtWidgets.QHBoxLayout()
            str_row.addWidget(self._mc_voice_strength, 1)
            str_row.addWidget(self._mc_voice_strength_lbl)

            self._mc_nr_mode = QtWidgets.QComboBox()
            self._mc_nr_mode.addItems(["off", "gentle", "balanced", "aggressive"])
            self._mc_nr_mode.setCurrentText("balanced")
            self._mc_loudnorm = QtWidgets.QCheckBox("Loudness Normalize (-16 LUFS)")
            self._mc_ai_btn = QtWidgets.QPushButton("AI Recommend DSP & Variation")
            self._mc_ai_btn.clicked.connect(self._on_ai_recommend_movie_cut)

            dsp_note = QtWidgets.QLabel(
                "Uses real FFmpeg DSP filters (highpass/lowpass/afftdn/loudnorm/stereo pan), "
                "not an external neural vocal separation model."
            )
            dsp_note.setWordWrap(True)
            dsp_note.setStyleSheet("color: #9CA3AF; font-size: 11px;")

            aud_form.addRow("", self._mc_ai_voice_cut)
            aud_form.addRow("", self._mc_bgm_remover)
            aud_form.addRow("Voice Clear Strength:", str_row)
            aud_form.addRow("Noise Reduction:", self._mc_nr_mode)
            aud_form.addRow("", self._mc_loudnorm)
            aud_form.addRow("AI Helper:", self._mc_ai_btn)
            aud_form.addRow("", dsp_note)
            layout.addWidget(aud_group)

            # Colour Grading
            cg_group = QtWidgets.QGroupBox("COLOUR GRADING")
            cg_form = QtWidgets.QFormLayout(cg_group)
            defaults = ColourGradingSettings.reset_defaults()

            self._cg_brightness = self._make_cg_spin(-1.0, 1.0, 0.05, defaults.brightness)
            self._cg_contrast = self._make_cg_spin(0.0, 3.0, 0.05, defaults.contrast)
            self._cg_saturation = self._make_cg_spin(0.0, 3.0, 0.05, defaults.saturation)
            self._cg_gamma = self._make_cg_spin(0.1, 5.0, 0.05, defaults.gamma)
            self._cg_hue = self._make_cg_spin(-180.0, 180.0, 2.0, defaults.hue)
            self._cg_temp = self._make_cg_spin(-1.0, 1.0, 0.05, defaults.temperature)

            reset_cg_btn = QtWidgets.QPushButton("Reset Colours")
            reset_cg_btn.clicked.connect(self._on_reset_colours)

            cg_form.addRow("Brightness (-1..1):", self._cg_brightness)
            cg_form.addRow("Contrast (0..3):", self._cg_contrast)
            cg_form.addRow("Saturation (0..3):", self._cg_saturation)
            cg_form.addRow("Gamma (0.1..5):", self._cg_gamma)
            cg_form.addRow("Hue (-180..180):", self._cg_hue)
            cg_form.addRow("Temperature (-1..1):", self._cg_temp)
            cg_form.addRow("", reset_cg_btn)
            layout.addWidget(cg_group)

            self._mc_start_btn = QtWidgets.QPushButton("Start MOVIE CUT Render")
            self._mc_start_btn.setObjectName("PrimaryButton")
            self._mc_start_btn.setMinimumHeight(42)
            self._mc_start_btn.clicked.connect(self._on_run_movie_cut)
            layout.addWidget(self._mc_start_btn)
            layout.addStretch(1)
            return panel

        # ------------------------------------------------------------------
        # Shared UI Helpers
        # ------------------------------------------------------------------

        def _make_cg_spin(self, low: float, high: float, step: float, val: float) -> QtWidgets.QDoubleSpinBox:
            spin = QtWidgets.QDoubleSpinBox()
            spin.setRange(low, high)
            spin.setSingleStep(step)
            spin.setDecimals(2)
            spin.setValue(val)
            return spin

        def _make_file_picker_row(
            self,
            placeholder: str,
            on_browse: Callable[[], None],
            on_clear: Callable[[], None],
        ) -> Tuple[QtWidgets.QLineEdit, QtWidgets.QWidget]:
            container = QtWidgets.QWidget()
            row = QtWidgets.QHBoxLayout(container)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            edit = QtWidgets.QLineEdit()
            edit.setPlaceholderText(placeholder)
            edit.setReadOnly(True)
            browse_btn = QtWidgets.QPushButton("Browse")
            browse_btn.clicked.connect(on_browse)
            clear_btn = QtWidgets.QPushButton("Clear")
            clear_btn.clicked.connect(on_clear)
            row.addWidget(edit, 1)
            row.addWidget(browse_btn)
            row.addWidget(clear_btn)
            return edit, container

        def _make_folder_picker_row(self, initial: str) -> Tuple[QtWidgets.QLineEdit, QtWidgets.QWidget]:
            container = QtWidgets.QWidget()
            row = QtWidgets.QHBoxLayout(container)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            edit = QtWidgets.QLineEdit(initial)
            edit.setReadOnly(True)
            browse_btn = QtWidgets.QPushButton("Folder")

            def _pick() -> None:
                chosen = QtWidgets.QFileDialog.getExistingDirectory(
                    self, "Select Output Folder", edit.text() or str(self._paths.output_dir)
                )
                if chosen:
                    edit.setText(chosen)

            browse_btn.clicked.connect(_pick)
            row.addWidget(edit, 1)
            row.addWidget(browse_btn)
            return edit, container

        def _pick_simple_file(self, target_edit: QtWidgets.QLineEdit, title: str, file_filter: str) -> None:
            chosen, _ = QtWidgets.QFileDialog.getOpenFileName(self, title, "", file_filter)
            if chosen:
                target_edit.setText(chosen)

        def _pick_video_for_tab(self, tab_idx: int, target_edit: QtWidgets.QLineEdit) -> None:
            chosen, _ = QtWidgets.QFileDialog.getOpenFileName(
                self, "Select Video File", "", _video_file_filter()
            )
            if not chosen:
                return
            path = Path(chosen)
            target_edit.setText(str(path))
            try:
                info = probe_media(path, paths=self._paths)
            except (FileNotFoundError, FFmpegCoreError) as exc:
                self._tab_media[tab_idx] = (path, None)
                self._append_log(f"[PROBE ERROR] {exc}")
                QtWidgets.QMessageBox.warning(self, "Media Inspection Failed", str(exc))
                return

            self._tab_media[tab_idx] = (path, info)
            self._tab_trims[tab_idx] = (0.0, info.duration_sec)
            self._append_log(
                f"Loaded '{path.name}': {info.width}x{info.height}, "
                f"{format_timecode(info.duration_sec)}, audio={'yes' if info.has_audio else 'no'}"
            )
            if self._tabs.currentIndex() == tab_idx:
                self._sync_preview_for_tab(tab_idx)

        def _clear_tab_video(self, tab_idx: int, target_edit: QtWidgets.QLineEdit) -> None:
            target_edit.clear()
            self._tab_media[tab_idx] = (None, None)
            self._tab_trims.pop(tab_idx, None)
            if self._tabs.currentIndex() == tab_idx:
                self._preview.clear_preview()
                self._timeline.set_duration(0.0)

        def _sync_preview_for_tab(self, tab_idx: int) -> None:
            path, info = self._tab_media.get(tab_idx, (None, None))
            if path is None or not path.is_file():
                self._preview.clear_preview()
                self._timeline.set_duration(0.0)
                self._preview.set_crop_mode("AUTO")
                self._preview.set_mirror_preview(False)
                return

            self._preview.load_video_frame(path, 0.0)
            dur = info.duration_sec if info else 0.0
            self._timeline.set_duration(dur)
            saved_trim = self._tab_trims.get(tab_idx)
            if saved_trim is not None and dur > 0.0:
                self._timeline.set_trim_range(saved_trim[0], saved_trim[1])
            if tab_idx == 2:
                self._preview.set_crop_mode(self._mc_crop_mode.currentText())
                self._preview.set_fit_mode(self._mc_fit_mode.currentText())
                self._preview.set_mirror_preview(self._mc_mirror.isChecked())
                self._update_mc_crop_summary(self._preview.get_manual_crop())
            else:
                self._preview.set_crop_mode("AUTO")
                self._preview.set_fit_mode("Fit - no stretch")
                self._preview.set_mirror_preview(False)

        def _on_trim_range_changed(self, start_s: float, end_s: float) -> None:
            tab_idx = self._tabs.currentIndex()
            if self._tab_media.get(tab_idx, (None, None))[0] is not None:
                self._tab_trims[tab_idx] = (start_s, end_s)

        def _on_tab_changed(self, tab_idx: int) -> None:
            self._sync_preview_for_tab(tab_idx)

        def _on_shorts_crop_mode_changed(self, mode: str) -> None:
            is_manual = mode.strip().upper() == "MANUAL"
            self._sh_x_spin.setEnabled(is_manual)
            self._sh_y_spin.setEnabled(is_manual)

        def _on_mc_crop_mode_changed(self, mode: str) -> None:
            if self._tabs.currentIndex() == 2:
                self._preview.set_crop_mode(mode)
            self._update_mc_crop_summary(self._preview.get_manual_crop())

        def _preview_fit_changed(self, fit_mode: str) -> None:
            if self._tabs.currentIndex() == 2:
                self._preview.set_fit_mode(fit_mode)

        def _on_mc_mirror_toggled(self, checked: bool) -> None:
            if self._tabs.currentIndex() == 2:
                self._preview.set_mirror_preview(checked)
            self._update_mc_crop_summary(self._preview.get_manual_crop())

        def _effective_mc_crop_rect(self, preview_rect: ManualCropRect) -> ManualCropRect:
            """Map preview crop coordinates to unflipped source coordinates when Mirror is enabled."""
            if not self._mc_mirror.isChecked():
                return preview_rect
            mirrored_x = max(0.0, min(1.0 - preview_rect.width_ratio, 1.0 - preview_rect.x_ratio - preview_rect.width_ratio))
            return ManualCropRect(
                x_ratio=round(mirrored_x, 4),
                y_ratio=preview_rect.y_ratio,
                width_ratio=preview_rect.width_ratio,
                height_ratio=preview_rect.height_ratio,
            )

        def _update_mc_crop_summary(self, rect: ManualCropRect) -> None:
            if self._mc_crop_mode.currentText().strip().upper() != "MANUAL":
                self._mc_crop_summary.setText("Full frame (drag crop box in preview when MANUAL)")
                return
            eff = self._effective_mc_crop_rect(rect)
            mirror_note = " [mirrored preview -> source X]" if self._mc_mirror.isChecked() else ""
            self._mc_crop_summary.setText(
                f"x={eff.x_ratio:.2f}, y={eff.y_ratio:.2f}, "
                f"w={eff.width_ratio:.2f}, h={eff.height_ratio:.2f}{mirror_note}"
            )

        def _on_preview_crop_changed(self, rect: ManualCropRect) -> None:
            self._update_mc_crop_summary(rect)

        def _on_reset_colours(self) -> None:
            d = ColourGradingSettings.reset_defaults()
            self._cg_brightness.setValue(d.brightness)
            self._cg_contrast.setValue(d.contrast)
            self._cg_saturation.setValue(d.saturation)
            self._cg_gamma.setValue(d.gamma)
            self._cg_hue.setValue(d.hue)
            self._cg_temp.setValue(d.temperature)
            self._append_log("Colour grading reset to neutral defaults.")

        # ------------------------------------------------------------------
        # Status, Hardware Tier, Licensing & Diagnostics
        # ------------------------------------------------------------------

        def _selected_tier(self) -> PerformanceTier:
            val = self._tier_combo.currentData()
            for tier in PerformanceTier:
                if tier.value == val:
                    return tier
            return PerformanceTier.MEDIUM

        def _apply_tier_change(self) -> None:
            tier = self._selected_tier()
            profile = get_performance_profile(tier)
            self._preview.set_performance_profile(profile)
            warn = get_device_capability_warning(tier)
            if warn:
                self._append_log(f"[HARDWARE ADVISORY] {warn}")

        def _refresh_binary_status(self) -> None:
            self._binaries = check_binaries(self._paths)
            ok = self._binaries.ffmpeg_available and self._binaries.ffprobe_available
            if ok:
                self._bin_badge.setStyleSheet("color: #34D399; border-color: #065F46;")
                self._bin_badge.setText("FFmpeg: Ready")
            else:
                self._bin_badge.setStyleSheet("color: #F87171; border-color: #991B1B;")
                self._bin_badge.setText("FFmpeg: Missing")

        def _refresh_license_status(self, *, persist_last_seen: bool = False) -> None:
            st = self._engine.get_status(persist_last_seen=persist_last_seen)
            if st.is_active:
                if st.is_licensed:
                    rem = "Lifetime" if st.is_lifetime else f"{st.remaining_days:.1f}d"
                    label = f"{st.plan_name} ({rem})"
                else:
                    exp_txt = (
                        f"{st.remaining_exports} left"
                        if st.remaining_exports is not None
                        else "Unlimited"
                    )
                    label = f"TRIAL: {st.remaining_days:.1f}d | {exp_txt}"
                self._lic_badge.setText(label)
                self._progress_panel.set_license_banner(st.status_message, is_warning=False)
            else:
                self._lic_badge.setText(f"{st.mode.value.upper()} — Activate")
                self._progress_panel.set_license_banner(st.status_message, is_warning=True)

        def _on_show_binary_diagnostics(self) -> None:
            self._refresh_binary_status()
            lines = [
                f"FFmpeg: {self._binaries.ffmpeg_path or 'NOT FOUND'}",
                f"FFprobe: {self._binaries.ffprobe_path or 'NOT FOUND'}",
                f"OpenCV (cv2): {'Available' if is_opencv_tracking_available() else 'Not installed (optional)'}",
                "",
                "Search directories:",
                *[f"  - {loc}" for loc in self._binaries.search_locations],
            ]
            if self._binaries.missing_message:
                lines.extend(["", self._binaries.missing_message])
            QtWidgets.QMessageBox.information(self, "Runtime Diagnostics", "\n".join(lines))

        def _on_open_license_dialog(self) -> None:
            dlg = LicenseDialog(self._engine, self)
            dlg.statusChanged.connect(lambda: self._refresh_license_status(persist_last_seen=False))
            dlg.exec()

        def _refresh_ai_status(self) -> None:
            summary = self._ai_connector.get_catalog_status_summary()
            model_name = str(summary.get("active_model") or "model")
            short_model = model_name if len(model_name) <= 18 else (model_name[:15] + "...")
            sync_src = str(summary.get("last_sync_source") or "builtin_defaults")
            if summary.get("cooldown_remaining_sec", 0) > 0:
                tag = f"Cooldown {summary['cooldown_remaining_sec']}s"
                style = "color: #FBBF24; border-color: #92400E;"
            elif summary.get("last_sync_error"):
                tag = "Catalog Fallback"
                style = "color: #FBBF24; border-color: #92400E;"
            elif not summary.get("has_api_key"):
                tag = "Local Fallback"
                style = "color: #FBBF24; border-color: #92400E;"
            elif sync_src == "remote_url":
                tag = "Synced"
                style = "color: #34D399; border-color: #065F46;"
            else:
                tag = "Ready"
                style = "color: #34D399; border-color: #065F46;"

            self._ai_btn.setText(f"AI: {short_model} ({tag})")
            self._ai_btn.setStyleSheet(style)
            cat_url = summary.get("remote_catalog_url") or "(none)"
            self._ai_btn.setToolTip(
                f"Provider: {summary.get('active_provider_name')}\n"
                f"Model: {model_name}\n"
                f"Catalog Source: {sync_src}\n"
                f"Remote Catalog URL: {cat_url}\n"
                f"Last Sync: {summary.get('last_catalog_sync_iso') or 'never'}\n"
                f"Mode: {summary.get('fallback_reason') or 'Live HTTPS AI enabled'}"
            )

        def _on_open_ai_bridge_dialog(self) -> None:
            dlg = FreeAIBridgeDialog(self._ai_connector, self)
            dlg.exec()
            self._refresh_ai_status()
            summary = self._ai_connector.get_catalog_status_summary()
            self._append_log(
                f"[AI STATUS] {summary['active_provider_id']} / {summary['active_model']} | "
                f"Catalog: {summary['last_sync_source']} | "
                f"{summary['fallback_reason'] or 'Live HTTPS AI ready'}"
            )

        def _run_ai_helper(
            self,
            label: str,
            task_fn: Callable[[], object],
            on_done: Callable[[object], None],
        ) -> None:
            if self._ai_thread is not None:
                QtWidgets.QMessageBox.information(
                    self, "AI Bridge Busy", "Another AI suggestion request is already running."
                )
                return
            self._sh_ai_btn.setEnabled(False)
            self._mc_ai_btn.setEnabled(False)
            self._append_log(f"[AI BRIDGE] {label}")

            thread = QtCore.QThread(self)
            worker = AITaskWorker(task_fn)
            worker.moveToThread(thread)
            thread.started.connect(worker.run)
            worker.completed.connect(on_done)
            worker.failed.connect(lambda err: self._append_log(f"[AI BRIDGE ERROR] {err}"))
            worker.completed.connect(thread.quit)
            worker.failed.connect(thread.quit)
            thread.finished.connect(worker.deleteLater)
            thread.finished.connect(thread.deleteLater)
            thread.finished.connect(self._clear_ai_refs)
            self._ai_thread = thread
            self._ai_worker = worker
            thread.start()

        def _clear_ai_refs(self) -> None:
            self._ai_thread = None
            self._ai_worker = None
            self._sh_ai_btn.setEnabled(True)
            self._mc_ai_btn.setEnabled(True)

        def _on_ai_suggest_shorts(self) -> None:
            path, info = self._tab_media.get(1, (None, None))
            topic = path.stem if path is not None else "Highlight Clip"
            dur = info.duration_sec if info else 30.0
            self._run_ai_helper(
                f"Requesting SHORTS caption & audio pacing for '{topic}'...",
                lambda: self._ai_bridge.suggest_shorts_hooks_and_captions(
                    topic_or_filename=topic,
                    duration_sec=dur,
                ),
                self._apply_ai_shorts_suggestion,
            )

        def _apply_ai_shorts_suggestion(self, res: object) -> None:
            hook = getattr(res, "hook_caption", "")
            if hook:
                self._sh_caption_edit.setText(hook)
            self._sh_sil_thresh.setValue(float(getattr(res, "recommended_silence_threshold_db", -35.0)))
            self._sh_sil_min.setValue(float(getattr(res, "recommended_min_silence_sec", 0.55)))
            self._sh_bgm_gain.setValue(float(getattr(res, "recommended_bgm_gain_db", -13.0)))
            if self._sh_voice_clean.value() == 0:
                self._sh_voice_clean.setValue(45)
            self._sh_loudnorm.setChecked(True)
            self._append_log(
                f"[AI SHORTS ({getattr(res, 'source', 'local')})] {getattr(res, 'notice', '')} | "
                f"Hook: '{hook}'"
            )
            self._refresh_ai_status()

        def _on_ai_recommend_movie_cut(self) -> None:
            _, info = self._tab_media.get(2, (None, None))
            tier = self._selected_tier()
            goal = "vocal_cut" if self._mc_ai_voice_cut.isChecked() else "voice_clarity"
            self._run_ai_helper(
                f"Requesting Audio DSP & Visual Variation plan (tier={tier.value})...",
                lambda: (
                    self._ai_bridge.recommend_audio_dsp_settings(media_info=info, goal=goal),
                    self._ai_bridge.recommend_visual_variation_plan(media_info=info, tier=tier, workflow="movie_cut"),
                ),
                self._apply_ai_movie_cut_plan,
            )

        def _apply_ai_movie_cut_plan(self, pair: object) -> None:
            dsp, vis = pair  # type: ignore[misc]
            self._mc_ai_voice_cut.setChecked(bool(dsp.ai_voice_cut))
            self._mc_bgm_remover.setChecked(bool(dsp.background_music_remover))
            self._mc_voice_strength.setValue(int(round(float(dsp.voice_clear_strength) * 100)))
            self._mc_nr_mode.setCurrentText(str(dsp.noise_reduction_mode))
            self._mc_loudnorm.setChecked(bool(dsp.loudness_normalize))

            self._mc_mirror.setChecked(bool(vis.mirror))
            self._mc_flip_every.setValue(float(vis.flip_every_sec))
            self._mc_play_for.setValue(float(vis.play_for_sec))
            self._mc_freeze_for.setValue(float(vis.freeze_for_sec))
            self._mc_subtle_zoom.setValue(float(vis.subtle_zoom))
            self._cg_brightness.setValue(float(vis.brightness))
            self._cg_contrast.setValue(float(vis.contrast))
            self._cg_saturation.setValue(float(vis.saturation))
            self._cg_temp.setValue(float(vis.temperature))

            self._append_log(
                f"[AI DSP ({dsp.source})] {dsp.explanation} ({dsp.notice})"
            )
            self._append_log(
                f"[AI VISUAL ({vis.source})] {vis.rationale} (Zoom {vis.subtle_zoom:.2f}x, Freeze {vis.freeze_for_sec:.1f}s)"
            )
            self._refresh_ai_status()

        def _on_open_output_folder(self) -> None:
            if self._last_output_path and self._last_output_path.parent.exists():
                _open_folder_in_explorer(self._last_output_path.parent)
            else:
                _open_folder_in_explorer(self._paths.output_dir)

        def _append_log(self, text: str) -> None:
            self._log_box.appendPlainText(text)

        # ------------------------------------------------------------------
        # Background Render Execution
        # ------------------------------------------------------------------

        def _set_render_buttons_enabled(self, enabled: bool) -> None:
            self._vm_start_btn.setEnabled(enabled)
            self._sh_start_btn.setEnabled(enabled)
            self._mc_start_btn.setEnabled(enabled)

        def _start_background_render(
            self,
            job_label: str,
            task_fn: Callable[[Callable[[FFmpegProgress], None], CancellationToken], object],
        ) -> None:
            if self._active_thread is not None:
                QtWidgets.QMessageBox.warning(
                    self, "Render Busy", "Another render job is currently running."
                )
                return

            self._refresh_binary_status()
            if not self._binaries.ffmpeg_available or not self._binaries.ffprobe_available:
                QtWidgets.QMessageBox.critical(
                    self,
                    "Missing FFmpeg / FFprobe",
                    self._binaries.missing_message or "FFmpeg and FFprobe are required.",
                )
                return

            token = CancellationToken()
            self._active_cancel_token = token
            self._set_render_buttons_enabled(False)
            self._progress_panel.start_job(job_label, token)
            self._append_log(f"--- {job_label} ---")

            thread = QtCore.QThread(self)
            worker = RenderWorker(task_fn, token)
            worker.moveToThread(thread)

            thread.started.connect(worker.run)
            worker.progressUpdated.connect(
                self._progress_panel.update_progress,
                QtCore.Qt.ConnectionType.QueuedConnection,
            )
            worker.completed.connect(self._on_render_completed)
            worker.failed.connect(self._on_render_failed)
            worker.completed.connect(thread.quit)
            worker.failed.connect(thread.quit)
            thread.finished.connect(worker.deleteLater)
            thread.finished.connect(thread.deleteLater)
            thread.finished.connect(self._clear_worker_refs)

            self._active_thread = thread
            self._active_worker = worker
            thread.start()

        def _clear_worker_refs(self) -> None:
            self._active_thread = None
            self._active_worker = None
            self._active_cancel_token = None
            self._set_render_buttons_enabled(True)

        def _on_render_completed(self, result: object) -> None:
            self._refresh_license_status(persist_last_seen=False)
            warnings = getattr(result, "warnings", []) or []
            for warn in warnings:
                self._append_log(f"[WARNING] {warn}")

            cancelled = bool(getattr(result, "cancelled", False))
            success = bool(getattr(result, "success", False))
            out_path = getattr(result, "output_path", None)
            err_msg = getattr(result, "error_message", None)

            if cancelled:
                self._progress_panel.finish_cancelled(err_msg or "Render cancelled.")
                self._append_log(f"[CANCELLED] {err_msg or 'User cancelled render.'}")
                return

            if success and out_path is not None:
                self._last_output_path = Path(out_path)
                msg = f"Completed: {self._last_output_path.name}"
                self._progress_panel.finish_success(msg)
                self._append_log(f"[SUCCESS] Saved to {self._last_output_path}")
                QtWidgets.QMessageBox.information(
                    self, "Render Complete", f"Export saved successfully:\n{self._last_output_path}"
                )
            else:
                self._progress_panel.finish_error(err_msg or "Render failed.")
                self._append_log(f"[ERROR] {err_msg or 'Unknown error'}")
                QtWidgets.QMessageBox.critical(
                    self, "Render Failed", err_msg or "FFmpeg failed to complete export."
                )

        def _on_render_failed(self, error_text: str) -> None:
            self._refresh_license_status(persist_last_seen=False)
            self._progress_panel.finish_error(error_text)
            self._append_log(f"[ERROR] {error_text}")
            QtWidgets.QMessageBox.critical(self, "Render Error", error_text)

        # ------------------------------------------------------------------
        # Feature Tab Launch Actions
        # ------------------------------------------------------------------

        def _on_run_video_maker(self) -> None:
            main_txt = self._vm_main_edit.text().strip()
            if not main_txt:
                QtWidgets.QMessageBox.warning(self, "Missing Input", "Select a Main Video first.")
                return

            pers_txt = self._vm_pers_edit.text().strip()
            blk_txt = self._vm_blk_edit.text().strip()
            dur_val = self._vm_pers_dur.value()
            cfg = VideoMakerConfig(
                main_video_path=Path(main_txt),
                output_dir=Path(self._vm_out_dir_edit.text().strip() or self._paths.output_dir),
                output_filename=self._vm_filename_edit.text().strip() or None,
                template_name=self._vm_template_combo.currentText(),
                personal_video_path=Path(pers_txt) if pers_txt else None,
                personal_scale=float(self._vm_pers_scale.value()),
                personal_position=self._vm_pers_pos.currentText(),
                personal_start_sec=float(self._vm_pers_start.value()),
                personal_duration_sec=float(dur_val) if dur_val > 0.0 else None,
                personal_audio_mix=self._vm_pers_audio.isChecked(),
                blocker_video_path=Path(blk_txt) if blk_txt else None,
                blocker_placement=self._vm_blk_place.currentText(),
                blocker_audio_mode=self._vm_blk_audio.currentText(),
                frame_text=self._vm_text_edit.text(),
                frame_text_position=self._vm_text_pos.currentText(),
                performance_tier=self._selected_tier(),
            )

            self._start_background_render(
                f"Video Maker ({cfg.template_name})",
                lambda cb, tok: execute_video_maker(
                    cfg,
                    license_engine=self._engine,
                    paths=self._paths,
                    progress_callback=cb,
                    cancel_token=tok,
                ),
            )

        def _on_run_shorts(self) -> None:
            in_txt = self._sh_input_edit.text().strip()
            if not in_txt:
                QtWidgets.QMessageBox.warning(self, "Missing Input", "Select a Source Video first.")
                return

            res = self._sh_res_combo.currentData() or (720, 1280)
            bgm_txt = self._sh_bgm_edit.text().strip()
            cfg = ShortsConfig(
                input_video_path=Path(in_txt),
                output_dir=Path(self._sh_out_dir_edit.text().strip() or self._paths.output_dir),
                output_filename=self._sh_filename_edit.text().strip() or None,
                target_width=int(res[0]),
                target_height=int(res[1]),
                crop_mode=self._sh_crop_mode.currentText(),
                framing_style=self._sh_style_combo.currentText(),
                x_offset_ratio=float(self._sh_x_spin.value()),
                y_offset_ratio=float(self._sh_y_spin.value()),
                bgm_audio_path=Path(bgm_txt) if bgm_txt else None,
                voice_gain_db=float(self._sh_voice_gain.value()),
                bgm_gain_db=float(self._sh_bgm_gain.value()),
                bgm_ducking=self._sh_ducking.isChecked(),
                voice_clean_strength=float(self._sh_voice_clean.value()) / 100.0,
                loudness_normalize=self._sh_loudnorm.isChecked(),
                remove_silence=self._sh_remove_silence.isChecked(),
                silence_threshold_db=float(self._sh_sil_thresh.value()),
                min_silence_sec=float(self._sh_sil_min.value()),
                caption_text=self._sh_caption_edit.text(),
                caption_position=self._sh_caption_pos.currentText(),
                performance_tier=self._selected_tier(),
            )

            self._start_background_render(
                f"SHORTS ({cfg.target_width}x{cfg.target_height} {cfg.crop_mode})",
                lambda cb, tok: execute_shorts_reframe(
                    cfg,
                    license_engine=self._engine,
                    paths=self._paths,
                    progress_callback=cb,
                    cancel_token=tok,
                ),
            )

        def _on_run_movie_cut(self) -> None:
            in_txt = self._mc_input_edit.text().strip()
            if not in_txt:
                QtWidgets.QMessageBox.warning(self, "Missing Input", "Select a Movie Clip first.")
                return

            start_s, end_s = self._timeline.trim_range()
            pers_txt = self._mc_pers_edit.text().strip()
            crop_mode = self._mc_crop_mode.currentText()
            manual_rect = (
                self._effective_mc_crop_rect(self._preview.get_manual_crop())
                if crop_mode == "MANUAL"
                else None
            )

            cg = ColourGradingSettings(
                brightness=float(self._cg_brightness.value()),
                contrast=float(self._cg_contrast.value()),
                saturation=float(self._cg_saturation.value()),
                gamma=float(self._cg_gamma.value()),
                hue=float(self._cg_hue.value()),
                temperature=float(self._cg_temp.value()),
            )
            cfg = MovieCutConfig(
                input_video_path=Path(in_txt),
                output_dir=Path(self._mc_out_dir_edit.text().strip() or self._paths.output_dir),
                output_filename=self._mc_filename_edit.text().strip() or None,
                start_sec=start_s,
                end_sec=end_s if end_s > start_s else None,
                personal_video_path=Path(pers_txt) if pers_txt else None,
                personal_position=self._mc_pers_pos.currentText(),
                personal_scale=float(self._mc_pers_scale.value()),
                personal_start_sec=float(self._mc_pers_start.value()),
                personal_audio_mix=self._mc_pers_audio.isChecked(),
                crop_mode=crop_mode,
                fit_mode=self._mc_fit_mode.currentText(),
                manual_crop=manual_rect,
                ai_voice_cut=self._mc_ai_voice_cut.isChecked(),
                background_music_remover=self._mc_bgm_remover.isChecked(),
                voice_clear_strength=float(self._mc_voice_strength.value()) / 100.0,
                noise_reduction_mode=self._mc_nr_mode.currentText(),
                loudness_normalize=self._mc_loudnorm.isChecked(),
                mirror=self._mc_mirror.isChecked(),
                flip_every_sec=float(self._mc_flip_every.value()),
                play_for_sec=float(self._mc_play_for.value()),
                freeze_for_sec=float(self._mc_freeze_for.value()),
                subtle_zoom=float(self._mc_subtle_zoom.value()),
                colour_grading=cg,
                performance_tier=self._selected_tier(),
            )

            self._start_background_render(
                "MOVIE CUT Render",
                lambda cb, tok: execute_movie_cut(
                    cfg,
                    license_engine=self._engine,
                    paths=self._paths,
                    progress_callback=cb,
                    cancel_token=tok,
                ),
            )

        def closeEvent(self, event: QtGui.QCloseEvent) -> None:
            if self._active_thread is not None and self._active_cancel_token is not None:
                self._active_cancel_token.cancel()
                self._active_thread.quit()
                self._active_thread.wait(3000)
            if self._ai_thread is not None:
                self._ai_thread.quit()
                self._ai_thread.wait(2000)
            super().closeEvent(event)


def main() -> int:
    """Launch the TRICK A4IF COPYRIGHT REMOVER Windows desktop application."""
    if not PYSIDE6_AVAILABLE:
        sys.stderr.write(
            f"{APP_NAME}: PySide6 is not installed. "
            "Install PySide6 (e.g. 'pip install PySide6') to run the desktop GUI.\n"
        )
        return 1

    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    app.setStyleSheet(DARK_THEME_STYLESHEET)

    window = MainWindow()
    window.show()
    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(main())
