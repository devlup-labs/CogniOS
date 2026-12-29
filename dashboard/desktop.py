"""Native desktop shell for the existing Streamlit dashboard."""

from __future__ import annotations

import sys

from PySide6.QtCore import QEvent, QObject, QTimer, QUrl
from PySide6.QtWidgets import QApplication, QMainWindow
from PySide6.QtWebEngineCore import QWebEnginePage
from PySide6.QtWebEngineWidgets import QWebEngineView


class DashboardWindow(QMainWindow):
    """Main window that pauses the dashboard page while it is minimized.

    The views refresh themselves on a browser-side timer. Freezing the page
    stops that timer, so a minimized window costs no renderer or Streamlit
    CPU. Restoring the window resumes the page and it refreshes at once.

    X11 reports minimizing as a window state change. Wayland never tells a
    client it was minimized; the window just stops being exposed (Qt marks it
    so once the compositor stops sending frame callbacks), so both are watched.
    """

    HIDDEN_GRACE_MS = 2000  # ignore brief exposure flickers

    def __init__(self, url: str) -> None:
        super().__init__()
        self.setWindowTitle("CogniOS - System Observability")
        self.resize(1440, 900)
        self.view = QWebEngineView()
        self.view.setUrl(QUrl(url))
        self.setCentralWidget(self.view)
        self._paused = False
        self._hidden_timer = QTimer(self, singleShot=True, interval=self.HIDDEN_GRACE_MS)
        self._hidden_timer.timeout.connect(self._update_paused)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        handle = self.windowHandle()
        if handle is not None:
            handle.installEventFilter(self)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Expose and obj is self.windowHandle():
            if obj.isExposed():
                self._update_paused()  # resume at once
            else:
                self._hidden_timer.start()
        return super().eventFilter(obj, event)

    def _should_pause(self) -> bool:
        handle = self.windowHandle()
        return self.isMinimized() or (handle is not None and not handle.isExposed())

    def _update_paused(self) -> None:
        paused = self._should_pause()
        if paused != self._paused:
            self._paused = paused
            self.set_paused(paused)

    def set_paused(self, paused: bool) -> None:
        page = self.view.page()
        if paused:
            # Chromium freezes only pages that are not visible.
            self.view.hide()
            page.setLifecycleState(QWebEnginePage.LifecycleState.Frozen)
        else:
            page.setLifecycleState(QWebEnginePage.LifecycleState.Active)
            self.view.show()

    def changeEvent(self, event) -> None:
        if event.type() == QEvent.Type.WindowStateChange:
            self._update_paused()
        super().changeEvent(event)


def run_dashboard(url: str = "http://127.0.0.1:8501") -> int:
    app = QApplication(sys.argv)
    window = DashboardWindow(url)
    window.show()

    return app.exec()
