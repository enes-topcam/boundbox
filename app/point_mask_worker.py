"""BoundBox nokta aracının SAM 2.1 çıkarım süreci."""
import json
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path

from . import segment as S


class PointPredictor:
    def __init__(self):
        try:
            import numpy as np
            import torch
            from ultralytics.models.sam import SAM2Predictor
        except ImportError as e:
            raise RuntimeError("SAM 2.1 için requirements-sam.txt bağımlılıklarını kurun.") from e

        self.np, self.torch = np, torch
        self.predictor_class = SAM2Predictor
        self.device = "0" if torch.cuda.is_available() else "cpu"
        self.predictor = None
        self.crop = None

    def set_image(self, shape, payload):
        height, width, stride = shape
        scanlines = self.np.frombuffer(payload, dtype=self.np.uint8).reshape(height, stride)
        self.crop = scanlines[:, :width * 3].reshape(height, width, 3).copy()
        if self.predictor is not None:
            self.predictor.reset_image()

    def predict(self, points, labels, box):
        try:
            return self._predict(points, labels, box)
        except self.torch.cuda.OutOfMemoryError:
            self.predictor = None
        self.torch.cuda.empty_cache()
        self.device = "cpu"
        return self._predict(points, labels, box)

    def _predict(self, points, labels, box):
        if self.predictor is None:
            root = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".cache")) / "BoundBox" / "models"
            root.mkdir(parents=True, exist_ok=True)
            self.predictor = self.predictor_class(overrides={
                "model": str(root / "sam2.1_s.pt"),
                "device": self.device,
                "task": "segment",
                "mode": "predict",
                "imgsz": 1024,
                "save": False,
                "verbose": False,
            })
        if self.predictor.features is None:
            self.predictor.set_image(self.crop)

        height, width = self.crop.shape[:2]
        masks, detections = self.predictor.inference_features(
            self.predictor.features, (height, width), bboxes=box,
            points=[points], labels=[labels], multimask_output=True,
        )
        if masks is None or len(masks) == 0:
            return []
        np = self.np
        masks = masks.cpu().numpy()
        scores = detections[:, 4].cpu().tolist()
        xs = np.clip(np.rint([x for x, _ in points]).astype(int), 0, width - 1)
        ys = np.clip(np.rint([y for _, y in points]).astype(int), 0, height - 1)
        hits = (masks[:, ys, xs] == labels).sum(axis=1)
        mask_index = max(range(len(masks)), key=lambda i: (hits[i], scores[i]))
        mask = masks[mask_index].astype(np.uint8)
        return S.rows_to_rings([row.tobytes() for row in mask])


def main():
    # Standart çıktı protokole ayrılır. Model kütüphanesinin günlükleri hata kanalına gider.
    send = sys.stdout.buffer
    predictor = None
    with redirect_stdout(sys.stderr):
        for line in sys.stdin.buffer:
            try:
                request = json.loads(line)
                shape = request.get("image")
                if shape is not None:
                    height, _, stride = shape
                    size = height * stride
                    payload = sys.stdin.buffer.read(size)
                    if len(payload) != size:
                        return
                if predictor is None:
                    predictor = PointPredictor()
                if shape is not None:
                    predictor.set_image(shape, payload)
                rings = predictor.predict(request["points"], request["labels"], request.get("box"))
                response = {"rings": rings, "device": predictor.device}
            except Exception as e:
                response = {"error": str(e) or type(e).__name__}
            send.write(json.dumps(response).encode("utf-8") + b"\n")
            send.flush()


if __name__ == "__main__":
    main()
