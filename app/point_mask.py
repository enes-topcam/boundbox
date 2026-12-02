"""Seçili etiketi yerel SAM 2.1 modeliyle tıklamalardan maskeleme."""
import json
import math
import os
import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Qt, Signal
from PySide6.QtGui import QImage


def _region(image, bounds, points):
    x1, y1, x2, y2 = bounds
    margin_x = max(32, (x2 - x1) * 0.22)
    margin_y = max(32, (y2 - y1) * 0.22)
    xs, ys = zip(*points)
    return (
        max(0, math.floor(min(x1 - margin_x, min(xs) - 24))),
        max(0, math.floor(min(y1 - margin_y, min(ys) - 24))),
        min(image.width(), math.ceil(max(x2 + margin_x, max(xs) + 24))),
        min(image.height(), math.ceil(max(y2 + margin_y, max(ys) + 24))),
    )


class PointMaskModel:
    """Model sürecine ilk sefer kırpımı, sonraki seferlerde yalnızca noktaları yollar."""
    def __init__(self):
        self.process = None
        self.device = None
        self.cached_region = None

    def _start(self):
        if getattr(sys, "frozen", False):
            raise RuntimeError("Noktayla maskeleme için BoundBox'ın kaynak kod sürümünü çalıştırın.")
        executable = Path(sys.executable)
        if executable.name.lower() == "pythonw.exe":
            executable = executable.with_name("python.exe")
        self.process = subprocess.Popen(
            [str(executable), "-m", "app.point_mask_worker"],
            cwd=Path(__file__).resolve().parents[1],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        self.cached_region = None

    def predict(self, image, bounds, points, labels, layer):
        if self.process is None or self.process.poll() is not None:
            self._start()
        x1, y1, x2, y2 = bounds
        bounds = min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)
        left, top, right, bottom = _region(image, bounds, points)
        width, height = right - left, bottom - top
        key = (image.cacheKey(), left, top, right, bottom)
        request = {
            "points": [[x - left, y - top] for x, y in points],
            "labels": list(labels),
        }
        if layer == "tabak":
            a, b, c, d = bounds
            if c - a > 1 and d - b > 1:
                request["box"] = [[max(0, a - left), max(0, b - top),
                                   min(width, c - left), min(height, d - top)]]
        pixels = None
        if key != self.cached_region:
            pixels = image.copy(left, top, width, height).convertToFormat(QImage.Format.Format_BGR888)
            request["image"] = [height, width, pixels.bytesPerLine()]
            self.cached_region = None
        try:
            self.process.stdin.write(json.dumps(request).encode("utf-8") + b"\n")
            if pixels is not None:
                self.process.stdin.write(pixels.constBits())
            self.process.stdin.flush()
            reply = self.process.stdout.readline()
        except (OSError, ValueError) as e:
            raise RuntimeError("SAM 2.1 modeliyle bağlantı kesildi.") from e
        if not reply:
            raise RuntimeError("SAM 2.1 model süreci kapandı. Sonraki tıklamada yeniden başlatılacak.")
        output = json.loads(reply)
        if output.get("error"):
            raise RuntimeError(output["error"])
        self.cached_region = key
        self.device = output["device"]
        return [[[x + left, y + top] for x, y in ring] for ring in output["rings"]]


class _ResultSignals(QObject):
    finished = Signal(int, object, str)


class _MaskJob(QRunnable):
    def __init__(self, model, signals, request):
        super().__init__()
        self.model = model
        self.signals = signals
        self.request = request

    def run(self):
        revision, image, bounds, points, labels, layer = self.request
        try:
            rings = self.model.predict(image, bounds, points, labels, layer)
        except Exception as e:
            self.signals.finished.emit(revision, [], str(e))
        else:
            self.signals.finished.emit(revision, rings, "")


class PointMaskJobs(QObject):
    """Tek model örneği kullanır ve beklerken yalnızca son tıklama listesini saklar."""
    ready = Signal(int, object, str)

    def __init__(self, parent):
        super().__init__(parent)
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self.model = PointMaskModel()
        self.signals = _ResultSignals(self)
        self.signals.finished.connect(self._finished, Qt.ConnectionType.QueuedConnection)
        self.running = False
        self.pending = None

    def submit(self, revision, image, bounds, points, labels, layer):
        self.pending = revision, QImage(image), bounds, tuple(points), tuple(labels), layer
        if not self.running:
            self._start_next()

    def cancel_pending(self):
        self.pending = None

    def _start_next(self):
        if self.pending is None:
            return
        request, self.pending = self.pending, None
        self.running = True
        self.pool.start(_MaskJob(self.model, self.signals, request))

    def _finished(self, revision, rings, error):
        self.running = False
        self._start_next()
        self.ready.emit(revision, rings, error)
