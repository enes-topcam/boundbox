"""Resim gösterme, iki tıkla kutu çizme, zoom ve gezinme alanı.

- Sol tık: 1. tık sol üst köşe, 2. tık sağ alt köşe
- Tekerlek: yakınlaştırırken imlecin gösterdiği noktayı yavaşça merkeze yaklaştırır
- Sağ tık basılı tutup sürükle (veya orta tuş): fotoğrafta gezin
- Sağ tık (sürüklemeden): çizimi iptal eder; çizim yokken kutunun üstünde menü açar
- Kutu kenarını düzenleme sadece düzenleme tuşu (varsayılan Shift, ayarlardan değişir) basılıyken
  ya da sağ tık > "Kutuyu düzenle" denince açılır. O zaman kenara / köşeye sol tık: kenar fareyi
  takip eder, ikinci tıkla yerine oturur (basılı tutup sürüklemek de olur).

Poligon (segmentasyon):
- Poligon aracı: nesnenin çevresine tıkla (basılı tutup sürüklersen serbest çizer); ilk noktaya tıkla,
  çift tıkla ya da Enter: bitir. Sağ tık / Backspace son noktayı siler, Esc iptal.
- Düzenleme tuşu basılıyken (ya da sağ tık > "Poligonu düzenle"): noktayı sürükle, çizginin üstüne
  tıkla = araya nokta ekle, noktaya sağ tık = noktayı sil.
- "Bir kısmını yeniden çiz": poligonun çizgisine tıkla, doğru sınırı tıklayarak çiz, yine çizgiye tıkla;
  aradaki kısa bölüm yenisiyle değişir.

Fırça:
- Sürükleyerek boya; düzenleme tuşu basılıyken sürükle: sil. [ ] ya da Ctrl + tekerlek: fırça boyutu.
- Hedef: seçili etiket; seçili yoksa boyamaya başlanan yerdeki etiket; boş yerde yeni etiket.
- Boyanan alan bırakınca poligona çevrilir (veri yine poligon, dışa aktarma aynı). Art arda darbelerde
  kayma olmasın diye hedefin maskesi saklanır (_BrushMask).

SAM3 çıktısı (kutu["segmentasyon"], iki katman: tabak / yemek):
- Araçlar aktif katmanı düzenler (self.layer, T tuşu). Diğer katman kesikli çizgiyle görünür.
- Bu kutularda kutu poligona bağlı değildir; sağ tık > "Kutuyu düzenle" ile ayrıca düzenlenir (armed_box).
"""
import copy
import math
from time import monotonic

from PySide6.QtCore import QEasingCurve, QEvent, QPointF, QRectF, Qt, QVariantAnimation, Signal
from PySide6.QtGui import (
    QBrush, QColor, QFont, QImage, QPainter, QPainterPath, QPainterPathStroker, QPen, QPixmap, QPolygonF,
)
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from . import segment as S
from . import theme
from .imageutil import box_label, plate_label
from .point_mask import PointMaskJobs

MAX_SCALE = 12.0     # en fazla 1 resim pikseli = 12 ekran pikseli
ZOOM_STEP = 1.2
ZOOM_DURATION = 145  # ms
ZOOM_CENTER_PULL = 0.26
ZOOM_GESTURE_PAUSE = 0.35
ZOOM_POINTER_SLOP = 4
DRAG_THRESHOLD = 4
EDGE_PAD = 30        # resmin çevresinde bırakılan boşluk (ekran pikseli); kenara tıklamayı kolaylaştırır
HANDLE_TOL = 6       # kutu kenarını yakalama mesafesi (ekran pikseli)
VERTEX_TOL = 8       # poligon noktasını yakalama mesafesi (ekran pikseli)
FREEHAND_STEP = 8    # basılı tutup çizerken iki nokta arası (ekran pikseli)
MIN_BOX = 3          # en küçük kutu (resim pikseli)

_HANDLE_CURSORS = {
    frozenset("l"): Qt.CursorShape.SizeHorCursor, frozenset("r"): Qt.CursorShape.SizeHorCursor,
    frozenset("t"): Qt.CursorShape.SizeVerCursor, frozenset("b"): Qt.CursorShape.SizeVerCursor,
    frozenset("lt"): Qt.CursorShape.SizeFDiagCursor, frozenset("rb"): Qt.CursorShape.SizeFDiagCursor,
    frozenset("rt"): Qt.CursorShape.SizeBDiagCursor, frozenset("lb"): Qt.CursorShape.SizeBDiagCursor,
}

_MODIFIERS = {"Shift": Qt.KeyboardModifier.ShiftModifier,
              "Ctrl": Qt.KeyboardModifier.ControlModifier,
              "Alt": Qt.KeyboardModifier.AltModifier}
_MODIFIER_KEYS = (Qt.Key.Key_Shift, Qt.Key.Key_Control, Qt.Key.Key_Alt, Qt.Key.Key_Meta)

TOOLS = ("kutu", "poligon", "firca")
BRUSH_MIN, BRUSH_MAX = 2, 150     # fırça yarıçapı (ekran pikseli)
_HALF = bytes(1 if v >= 128 else 0 for v in range(256))


def _rings_path(rings):
    path = QPainterPath()
    path.setFillRule(Qt.FillRule.WindingFill)
    for ring in rings:
        path.addPolygon(QPolygonF([QPointF(x, y) for x, y in ring]))
        path.closeSubpath()
    return path


def _stroke_path(points, radius):
    path = QPainterPath()
    if len(points) == 1:
        path.addEllipse(QPointF(*points[0]), radius, radius)
        return path
    path.moveTo(*points[0])
    for point in points[1:]:
        path.lineTo(*point)
    stroker = QPainterPathStroker()
    stroker.setWidth(2 * radius)
    stroker.setCapStyle(Qt.PenCapStyle.RoundCap)
    stroker.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    return stroker.createStroke(path)


def _smooth_brushed_ring(ring, region, radius, width, height):
    def inside(point):
        x, y = point
        return 0 < x < width and 0 < y < height and region.contains(QPointF(x, y))

    def boundary(outside, inside_point):
        for _ in range(14):
            mid = ((outside[0] + inside_point[0]) / 2, (outside[1] + inside_point[1]) / 2)
            if inside(mid):
                inside_point = mid
            else:
                outside = mid
        return inside_point

    touched = [inside(point) for point in ring]
    if not any(touched) or all(touched):
        return ring
    start = touched.index(False)
    points = ring[start:] + ring[:start + 1]
    selected = touched[start:] + touched[:start + 1]
    result = [points[0]]
    arc = []
    for prev, point, was_inside, is_inside in zip(points, points[1:], selected, selected[1:]):
        if is_inside:
            if not was_inside:
                arc = [boundary(prev, point)]
            arc.append(point)
        else:
            if was_inside:
                arc.append(boundary(point, prev))
                result.extend(S.smooth_arc(arc, radius, inside))
            result.append(point)
    return result[:-1]


def _round_brushed_edge(rings, brush, width, height):
    """Fırça darbesini vektör olarak uygular ve yalnız temas ettiği kenarı yumuşatır."""
    radius = brush["r"]
    footprint = _stroke_path(brush["pts"], radius)
    bounds = QRectF(0, 0, width, height)
    if not bounds.contains(footprint.boundingRect()):
        frame = QPainterPath()
        frame.addRect(bounds)
        footprint = footprint.intersected(frame)
    original = _rings_path(rings)
    if not original.contains(footprint) and (not brush["erase"] or original.intersects(footprint)):
        path = original.subtracted(footprint) if brush["erase"] else original.united(footprint)
        parts = [[[p.x(), p.y()] for p in polygon] for polygon in path.toSubpathPolygons()]
        # Etiket biçimi yalnız dış sınırları saklar. İçte kalan delikleri atla.
        rings = []
        for ring in sorted(parts, key=lambda r: abs(S.ring_signed_area(r)), reverse=True):
            if ring and not S.contains(rings, *ring[0]):
                rings.append(ring)
    region = _stroke_path(brush["pts"], radius + 0.15)  # fırça izinin tam sınırını da kapsa
    outlines = S.clean_rings(rings, width, height)
    rounded = [_smooth_brushed_ring(ring, region, radius, width, height) for ring in outlines]
    return S.clean_rings(rounded, width, height)


class _BrushMask:
    """Fırçayla boyanan etiketin maskesi (resmin sadece gereken bölgesi, gri tonlu QImage).

    Poligon -> maske -> poligon çevrimi her darbede tekrarlanırsa kenarlar azar azar kayar; bu yüzden
    aynı etikete art arda boyanırken maske saklanır. Poligon başka yoldan değiştiyse (geri al, nokta
    taşıma...) `rings` artık eşit olmaz ve maske poligondan yeniden çizilir."""

    def __init__(self, i, rings, iw, ih):
        self.i = i
        self.rings = rings
        self.iw, self.ih = iw, ih
        self.x = self.y = 0
        self.img = None
        if rings:
            self._ensure(*S.bbox(rings))
            if self.img is not None:
                p = QPainter(self.img)
                p.translate(-self.x, -self.y)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(255, 255, 255))
                p.drawPath(_rings_path(rings))
                p.end()

    def _ensure(self, x1, y1, x2, y2):
        """Maske bu dikdörtgeni (resim koordinatı) kapsasın; gerekirse büyütülür."""
        x1, y1 = max(0, math.floor(x1) - 2), max(0, math.floor(y1) - 2)
        x2, y2 = min(self.iw, math.ceil(x2) + 2), min(self.ih, math.ceil(y2) + 2)
        if self.img is not None:
            ox2, oy2 = self.x + self.img.width(), self.y + self.img.height()
            if x1 >= self.x and y1 >= self.y and x2 <= ox2 and y2 <= oy2:
                return
            x1, y1, x2, y2 = min(x1, self.x), min(y1, self.y), max(x2, ox2), max(y2, oy2)
        if x2 <= x1 or y2 <= y1:
            return
        img = QImage(x2 - x1, y2 - y1, QImage.Format.Format_Grayscale8)
        img.fill(0)
        if self.img is not None:
            p = QPainter(img)
            p.drawImage(self.x - x1, self.y - y1, self.img)
            p.end()
        self.img, self.x, self.y = img, x1, y1

    def paint(self, pts, r, erase):
        xs = [q[0] for q in pts]
        ys = [q[1] for q in pts]
        self._ensure(min(xs) - r, min(ys) - r, max(xs) + r, max(ys) + r)
        if self.img is None:
            return
        p = QPainter(self.img)
        p.translate(-self.x, -self.y)
        pen = QPen(QColor(0, 0, 0) if erase else QColor(255, 255, 255), max(1.0, 2 * r))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        if len(pts) == 1:
            p.drawPoint(QPointF(*pts[0]))
        else:
            p.drawPolyline(QPolygonF([QPointF(x, y) for x, y in pts]))
        p.end()

    def to_rings(self):
        if self.img is None:
            return []
        w = self.img.width()
        rows = [bytes(self.img.constScanLine(y))[:w].translate(_HALF) for y in range(self.img.height())]
        rings = S.rows_to_rings(rows, eps=1.0, min_area=4, keep_ratio=0)
        return S.clean_rings([[[x + self.x, y + self.y] for x, y in r] for r in rings], self.iw, self.ih)


class Canvas(QWidget):
    boxDrawn = Signal(float, float, float, float)    # resim koordinatı x1, y1, x2, y2
    polygonDrawn = Signal(object)                     # yeni nesnenin poligon halkaları
    polygonChanged = Signal(int, object)              # kutu index, yeni poligon halkaları
    toolChanged = Signal(str)                         # "kutu" / "poligon" / "firca"
    layerChanged = Signal(str)                        # SAM3 katmanı: "yemek" / "tabak"
    selectRequested = Signal(int)                     # tabak kutusu seç veya fırça hedefini bırak (-1)
    boxRightClicked = Signal(int, object)             # kutu index, global pozisyon
    boxResized = Signal(int, float, float, float, float)  # kutu index, yeni x1, y1, x2, y2
    hint = Signal(str)
    zoomChanged = Signal(int)                         # yüzde
    pressed = Signal()                                # fotoğraf alanına tıklandı
    emptyAction = Signal()                            # boş durumdaki düğmeye tıklandı

    def __init__(self, color_fn, parent=None):
        super().__init__(parent)
        self.color_fn = color_fn
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMinimumSize(400, 300)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self._dots = None          # noktalı zemin dokusu
        self.empty_text = ""
        self.empty_btn = QPushButton(self)
        self.empty_btn.setProperty("primary", True)
        self.empty_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.empty_btn.clicked.connect(self.emptyAction)
        self.empty_btn.hide()
        theme.notifier().changed.connect(self._theme_changed)
        self.image = None
        self.pix = None
        self.cache = None          # küçültülmüş resim (hız için)
        self.cache_scale = None
        self.scale = 1.0
        self.ox = self.oy = 0.0
        self.fitted = True
        self._centered_zoom = False
        self._wheel_anchor = None
        self._zoom_end = None
        self._zoom_animation = QVariantAnimation(self)
        self._zoom_animation.setStartValue(0.0)
        self._zoom_animation.setEndValue(1.0)
        self._zoom_animation.setDuration(ZOOM_DURATION)
        self._zoom_animation.setEasingCurve(QEasingCurve.Type.OutQuad)
        self._zoom_animation.valueChanged.connect(self._advance_zoom)
        self._zoom_animation.finished.connect(self._finish_zoom)
        self.boxes = []
        self.first = None          # ilk tık (resim koordinatı)
        self.mouse = None          # mouse (widget koordinatı)
        self.selected = -1
        self.hover = -1
        self.pan = None            # {"start", "ox", "oy", "button", "moved"}
        self.edit = None           # kenar düzenleme: {"i", "sides", "orig", "rect", "press", "held", "moved"}
        self.armed = -1            # sağ tık > "Kutuyu düzenle" ile düzenlemeye açılan kutu
        self.edit_mod_name = "Shift"
        self.edit_mod = Qt.KeyboardModifier.ShiftModifier
        self._hint_text = None
        self.focus = None          # yakın bakış: sadece bu bölge (resim koordinatı x1, y1, x2, y2) gösterilir
        self.focus_label = ""
        self.tool = "kutu"         # sol tıkla ne çizilir: "kutu" / "poligon"
        self.draft = None          # çizilen poligon: {"mode": yeni|parca|bastan|bolum, "i", "pts", "start", "held"}
        self.vedit = None          # poligon noktası taşıma: {"i", "r", "k", "rings", "base", "press", "held", ...}
        self.hov = None            # farenin altındaki tutamak: ("nokta"|"kenar"|"cizgi", bilgi)
        self.brush = None          # süren fırça darbesi: {"i", "erase", "pts", "r"}
        self.brush_r = 14          # fırça yarıçapı (ekran pikseli)
        self.elliptic_brush = False
        self._mask = None          # _BrushMask: son boyanan etiketin maskesi
        self.layer = "yemek"       # SAM3 kutularında düzenlenen katman: "yemek" / "tabak"
        self.show_reference_boxes = False
        self.plate_review = False
        self._point_jobs = None
        self._point_revision = 0
        self.armed_box = False     # armed kutu poligon değil dikdörtgen olarak düzenleniyor (SAM3 kutusu)
        # düzenleme tuşuna basınca / bırakınca imleç fare kımıldamadan da değişsin
        QApplication.instance().installEventFilter(self)

    # ================================================================
    #  Dışarıdan çağrılanlar
    # ================================================================
    def set_image(self, image, boxes):
        if self._point_jobs is not None:
            self._point_jobs.cancel_pending()
        self.image = image if image is not None and not image.isNull() else None
        self.pix = QPixmap.fromImage(self.image) if self.image is not None else None
        self.cache = None
        self.boxes = boxes
        self.first = None
        self.edit = None
        self.draft = None
        self.vedit = None
        self.brush = None
        self._mask = None
        self.armed = -1
        self.selected = -1
        self.hover = -1
        self.focus = None
        self.focus_label = ""
        self._place_empty_button()
        self.fit()
        self._emit_hint()

    def set_focus(self, rect, label=""):
        """Yakın bakış: resmin sadece bu bölgesi (x1, y1, x2, y2) büyütülüp gösterilir; None: tamamı."""
        if self.image is None:
            rect = None
        if rect is not None:
            x1, y1 = self._clamp_full(rect[0], rect[1])
            x2, y2 = self._clamp_full(rect[2], rect[3])
            rect = (x1, y1, x2, y2) if x2 - x1 >= 1 and y2 - y1 >= 1 else None
        self.focus = rect
        self.focus_label = label if rect is not None else ""
        self.first = None
        self.edit = None
        self.draft = None
        self.vedit = None
        self.brush = None
        self.fit()
        self._emit_hint()

    def set_empty(self, text, button=""):
        """Fotoğraf yokken ortada görünen yazı ve (varsa) düğme."""
        self.empty_text = text
        self.empty_btn.setText(button)
        self.empty_btn.adjustSize()
        self._place_empty_button()
        self.update()

    def _place_empty_button(self):
        show = self.image is None and bool(self.empty_btn.text())
        self.empty_btn.setVisible(show)
        if show:
            b = self.empty_btn
            b.move(round((self.width() - b.width()) / 2), round(self.height() / 2 + 14))

    def _theme_changed(self):
        self._dots = None
        self.update()

    def set_boxes(self, boxes):
        self.boxes = boxes
        if self.edit and self.edit["i"] >= len(boxes):
            self.edit = None
        if self.vedit and self.vedit["i"] >= len(boxes):
            self.vedit = None
        if self.draft and self.draft["i"] is not None and self.draft["i"] >= len(boxes):
            self.draft = None
        if self.brush and self.brush["i"] is not None and self.brush["i"] >= len(boxes):
            self.brush = None
        if self.armed >= len(boxes):
            self.armed = -1
        if self.selected >= len(boxes):
            self.selected = -1
        self._update_cursor()
        self.update()

    def set_selected(self, index):
        point_prompt = self.draft is not None and self.draft["mode"] == "sam"
        if index != self.selected and (self.plate_review or point_prompt):
            self._cancel_active()
        self.selected = index
        if self.armed >= 0 and index != self.armed:
            self.armed = -1
            self._update_cursor()
        self._emit_hint()                    # fırçada "Hedef: ..." güncellensin
        self.update()

    def set_edit_modifier(self, name):
        """Kenar düzenlemek için basılı tutulacak tuş: "Shift", "Ctrl" ya da "Alt"."""
        self.edit_mod_name = name if name in _MODIFIERS else "Shift"
        self.edit_mod = _MODIFIERS[self.edit_mod_name]
        self._hint_text = None
        self._update_cursor()

    def _rings(self, b):
        """Kutunun düzenlenen poligonu (SAM3 kutusunda aktif katman)."""
        return S.rings_of(b, self.layer)

    def set_reference_boxes_visible(self, visible):
        self.show_reference_boxes = visible
        self.update()

    def set_plate_review(self, active):
        self._cancel_active()
        self.plate_review = active
        if active:
            self.set_layer("tabak")
        self._update_cursor()
        self.update()

    def _visible_indices(self):
        if self.plate_review:
            visible = [i for i, box in enumerate(self.boxes) if i != self.selected and S.plate_mask_missing(box)]
            if 0 <= self.selected < len(self.boxes):
                visible.append(self.selected)
            return visible
        return range(len(self.boxes))

    def set_layer(self, layer):
        """SAM3 kutularında hangi katman düzenlensin: "yemek" / "tabak"."""
        layer = layer if layer in S.LAYERS else "yemek"
        if layer == self.layer:
            return
        self._cancel_active()
        self.layer = layer
        self._mask = None
        self.layerChanged.emit(layer)
        self._hint_text = None
        self._update_cursor()
        self.update()

    def toggle_layer(self):
        """Yemek <-> tabak (T)."""
        self.set_layer("tabak" if self.layer == "yemek" else "yemek")

    def set_tool(self, tool):
        """Sol tıkla ne yapılacağı: "kutu", "poligon" ya da "firca"."""
        tool = tool if tool in TOOLS else "kutu"
        if tool == self.tool:
            return
        self.tool = tool
        self.first = None
        self.brush = None
        if self.draft is not None and self.draft["mode"] in ("yeni", "sam"):
            self._cancel_active()
        self.toolChanged.emit(tool)
        self._update_cursor()
        self.update()

    def toggle_tool(self):
        """Kutu <-> poligon (P)."""
        self.set_tool("kutu" if self.tool == "poligon" else "poligon")

    def toggle_brush(self):
        """Fırça aç / kapat (B)."""
        self.set_tool("kutu" if self.tool == "firca" else "firca")

    def cycle_tool(self):
        """Üstteki araç düğmesi: kutu -> poligon -> fırça -> kutu."""
        self.set_tool(TOOLS[(TOOLS.index(self.tool) + 1) % len(TOOLS)])

    def change_brush(self, steps):
        r = self.brush_r * (1.15 ** steps)
        self.brush_r = round(min(max(r, BRUSH_MIN), BRUSH_MAX), 1)
        self._hint_text = None
        self._emit_hint()
        self.update()

    def set_elliptic_brush(self, active):
        self.elliptic_brush = active

    def start_point_mask(self, i):
        if self.image is None or not 0 <= i < len(self.boxes):
            return
        if self.draft and self.draft["mode"] == "sam" and self.draft["i"] == i:
            return
        self.start_polygon(i, "sam")

    def start_polygon(self, i, mode):
        """Var olan etiket için poligon çizimi başlatır.
        mode: "bastan" (poligonu baştan çiz), "parca" (yeni parça ekle), "bolum" (bir kısmını yeniden çiz)."""
        if self.image is None or not (0 <= i < len(self.boxes)):
            return
        if mode == "bolum" and not self._rings(self.boxes[i]):
            return
        self.first = None
        self.edit = None
        self.vedit = None
        self.armed = -1
        self.selected = i
        self.draft = {"mode": mode, "i": i, "pts": [], "start": None, "held": False}
        if mode == "sam":
            self.draft.update(labels=[], rings=[], waiting=False, error="", revision=None)
        self.setFocus()
        self._update_cursor()
        self.update()

    def arm_edit(self, i, box=False):
        """Sağ tık > "Kutuyu düzenle" / "Poligonu düzenle": tuşa basmadan bu kutunun kenarları ya da
        poligon noktaları tutulabilir (Esc ile biter). box=True: poligonu olsa da dikdörtgen düzenlenir."""
        if not (0 <= i < len(self.boxes)):
            return
        self.first = None
        self.edit = None
        self.vedit = None
        self.draft = None
        self.armed = i
        self.armed_box = box
        self.selected = i
        self.setFocus()
        self._update_cursor()
        self.update()

    def _mod_held(self, mods=None):
        if mods is None:
            mods = QApplication.queryKeyboardModifiers()
        return bool(mods & self.edit_mod)

    def cancel(self):
        """Esc: süren işi iptal eder; fırçada bir şey yoksa hedef etiketi bırakır."""
        if self._cancel_active():
            return True
        if self.tool == "firca" and self.selected >= 0 and not self.plate_review:
            self.selectRequested.emit(-1)
            return True
        return False

    def _cancel_active(self):
        if self.brush is not None:
            self.brush = None
            self.update()
            return True
        if self.vedit is not None:
            self.vedit = None
            self._update_cursor()
            self.update()
            return True
        if self.draft is not None:
            if self.draft["mode"] == "sam" and self._point_jobs is not None:
                self._point_jobs.cancel_pending()
            self.draft = None
            self._update_cursor()
            self.update()
            return True
        if self.edit is not None:
            self.edit = None
            self._update_cursor()
            self.update()
            return True
        if self.armed >= 0:
            self.armed = -1
            self._update_cursor()
            self.update()
            return True
        if self.first is not None:
            self.first = None
            self.update()
            self._emit_hint()
            return True
        return False

    def fit(self):
        self._stop_zoom()
        self.fitted = True
        self._centered_zoom = False
        self._wheel_anchor = None
        if self.image is not None:
            self.scale, self.ox, self.oy = self._fit_view()
        self.update()
        self.zoomChanged.emit(round(self.scale * 100) if self.image is not None else 0)

    def _animate_zoom(self, view):
        self._zoom_animation.stop()
        self._zoom_start = (self.scale, self.ox, self.oy)
        self._zoom_end = view
        self.fitted = False
        self._centered_zoom = True
        self._zoom_animation.start()

    def _advance_zoom(self, progress):
        self.scale, self.ox, self.oy = (a + (b - a) * progress for a, b in zip(self._zoom_start, self._zoom_end))
        self.update()
        self.zoomChanged.emit(round(self.scale * 100))

    def _finish_zoom(self):
        if self._zoom_end[0] == self._fit_scale():
            self.fitted = True
            self._centered_zoom = False
            self._wheel_anchor = None
        self._zoom_end = None

    def _stop_zoom(self):
        self._zoom_animation.stop()
        self._zoom_end = None

    # ================================================================
    #  Koordinatlar
    # ================================================================
    def _bounds(self):
        """Gösterilen bölge (resim koordinatı): yakın bakışta odak, yoksa bütün resim."""
        if self.focus is not None:
            return self.focus
        return 0.0, 0.0, float(self.image.width()), float(self.image.height())

    def _fit_scale(self):
        x1, y1, x2, y2 = self._bounds()
        w = max(1, self.width() - 2 * EDGE_PAD)
        h = max(1, self.height() - 2 * EDGE_PAD)
        return min(w / (x2 - x1), h / (y2 - y1))

    def _fit_view(self):
        x1, y1, x2, y2 = self._bounds()
        scale = self._fit_scale()
        return (scale, (self.width() - (x1 + x2) * scale) / 2,
                (self.height() - (y1 + y2) * scale) / 2)

    def to_widget(self, x, y):
        return QPointF(self.ox + x * self.scale, self.oy + y * self.scale)

    def to_image(self, p):
        return (p.x() - self.ox) / self.scale, (p.y() - self.oy) / self.scale

    def _inside(self, p):
        """Resmin üstünde ya da kenarına EDGE_PAD kadar yakın mı (yakınsa kenara yapıştırılır)."""
        x, y = self.to_image(p)
        pad = EDGE_PAD / self.scale
        x1, y1, x2, y2 = self._bounds()
        return x1 - pad <= x <= x2 + pad and y1 - pad <= y <= y2 + pad

    def _clamp(self, x, y):
        """Gösterilen bölgenin içine yapıştırır (yakın bakışta görünmeyen yere kutu çizilmesin)."""
        x1, y1, x2, y2 = self._bounds()
        return min(max(x, x1), x2), min(max(y, y1), y2)

    def _clamp_full(self, x, y):
        return (min(max(x, 0.0), float(self.image.width())),
                min(max(y, 0.0), float(self.image.height())))

    def _center_view_on(self, x, y):
        self.ox = self.width() / 2 - x * self.scale
        self.oy = self.height() / 2 - y * self.scale

    def _bounded_offset(self, scale, ox, oy, *, centered):
        """Yakınlaştırılan görünümde resmin her noktası ekranın ortasına getirilebilir."""
        bx1, by1, bx2, by2 = self._bounds()

        def bound(view, start, end, offset):
            size = (end - start) * scale
            o = offset + start * scale
            if centered:
                half = view / 2
                o = min(half, max(half - size, o))
            elif size + 2 * EDGE_PAD <= view:
                o = (view - size) / 2
            else:
                o = min(float(EDGE_PAD), max(view - size - EDGE_PAD, o))
            return o - start * scale

        return bound(self.width(), bx1, bx2, ox), bound(self.height(), by1, by2, oy)

    def _clamp_offset(self):
        self.ox, self.oy = self._bounded_offset(self.scale, self.ox, self.oy, centered=self._centered_zoom)

    def _box_at(self, p):
        x, y = self.to_image(p)
        hits = []
        for i in self._visible_indices():
            b = self.boxes[i]
            if not (b["x1"] <= x <= b["x2"] and b["y1"] <= y <= b["y2"]):
                continue
            rings = self._rings(b)
            if self.plate_review or not rings or S.contains(rings, x, y):
                hits.append((abs((b["x2"] - b["x1"]) * (b["y2"] - b["y1"])), i))
        return min(hits)[1] if hits else -1

    # ---------- poligon tutamakları ----------
    def _poly_candidates(self, mods=None):
        """Noktaları tutulabilecek poligonlar: düzenleme tuşu basılıysa hepsi, yoksa sadece
        sağ tıkla düzenlemeye açılan."""
        if self._mod_held(mods):
            return [i for i in self._visible_indices() if self._rings(self.boxes[i])]
        if 0 <= self.armed < len(self.boxes) and not self.armed_box and self._rings(self.boxes[self.armed]):
            return [self.armed]
        return []

    def _vertex_at(self, p, mods=None):
        """Farenin altındaki poligon noktası: (kutu, halka, nokta) ya da None."""
        best = None
        for i in self._poly_candidates(mods):
            for r, ring in enumerate(self._rings(self.boxes[i])):
                for k, (x, y) in enumerate(ring):
                    q = self.to_widget(x, y)
                    d = math.hypot(q.x() - p.x(), q.y() - p.y())
                    if d <= VERTEX_TOL:
                        key = (d, i != self.selected)
                        if best is None or key < best[0]:
                            best = (key, (i, r, k))
        return best[1] if best else None

    def _nearest_on_rings(self, i, p, tol):
        """Kutu i'nin poligon çizgisinde p'ye en yakın nokta: (halka, kenar, (x, y), uzaklık) ya da None."""
        best = None
        for r, ring in enumerate(self._rings(self.boxes[i])):
            n = len(ring)
            for k in range(n):
                a = self.to_widget(*ring[k])
                b = self.to_widget(*ring[(k + 1) % n])
                t, qx, qy, d2 = S.project_on_segment(p.x(), p.y(), a.x(), a.y(), b.x(), b.y())
                d = math.sqrt(d2)
                if d <= tol and (best is None or d < best[3]):
                    ax, ay = ring[k]
                    bx, by = ring[(k + 1) % n]
                    best = (r, k, (ax + t * (bx - ax), ay + t * (by - ay)), d)
        return best

    def _edge_at(self, p, mods=None):
        """Farenin altındaki poligon çizgisi (araya nokta eklemek için): (kutu, halka, kenar, (x, y))."""
        best = None
        for i in self._poly_candidates(mods):
            hit = self._nearest_on_rings(i, p, HANDLE_TOL)
            if hit and (best is None or (hit[3], i != self.selected) < best[0]):
                best = ((hit[3], i != self.selected), (i,) + hit[:3])
        return best[1] if best else None

    # ---------- fırça ----------
    def _brush_target(self):
        """Fırçanın boyayacağı etiket: seçili olan (yoksa None)."""
        return self.selected if 0 <= self.selected < len(self.boxes) else None

    def _start_brush(self, p, mods):
        erase = self._mod_held(mods)
        i = self._brush_target()
        if self.plate_review and i is None:
            return
        if i is None:
            hit = self._box_at(p)
            i = hit if hit >= 0 else None
        if erase and (i is None or not self._rings(self.boxes[i])):
            self.hint.emit("Silmek için önce poligonu olan bir etiketin üstünde başla")
            self._hint_text = None
            return
        if not self._inside(p):
            return
        self.brush = {"i": i, "erase": erase, "pts": [self._clamp_full(*self.to_image(p))],
                      "r": self.brush_r / self.scale}
        self.hover = -1

    def _finish_brush(self):
        b, self.brush = self.brush, None
        i = b["i"]
        rings = copy.deepcopy(self._rings(self.boxes[i])) if i is not None else []
        w, h = self.image.width(), self.image.height()
        if rings and self.elliptic_brush and self.layer == "tabak":
            new = _round_brushed_edge(rings, b, w, h)
            self._mask = None
        else:
            mask = self._mask
            if mask is None or mask.i != i or mask.rings != rings:
                mask = _BrushMask(i, rings, w, h)
            mask.paint(b["pts"], b["r"], b["erase"])
            new = mask.to_rings()
            mask.rings = new
            self._mask = mask
        self.update()
        if new == rings:
            return
        if i is None:
            if new:
                self._mask.i = len(self.boxes)  # etiket sorulup eklenince bu index'i alır
                self.polygonDrawn.emit(new)
        else:
            self.polygonChanged.emit(i, new)

    def _hover_target(self, p, mods=None):
        if self.tool == "firca" and self.armed < 0:
            return None                      # fırçada düzenleme tuşu "sil" demek
        v = self._vertex_at(p, mods)
        if v:
            return ("nokta", v)
        h = None if self.plate_review else self._handle_at(p, mods)
        if h:
            return ("kenar", h)
        e = self._edge_at(p, mods)
        if e:
            return ("cizgi", e)
        return None

    # ---------- poligon noktası taşıma / ekleme / silme ----------
    def _start_vedit(self, i, r, k, p, rings=None, inserted=False):
        rings = rings if rings is not None else copy.deepcopy(self._rings(self.boxes[i]))
        self.vedit = {"i": i, "r": r, "k": k, "rings": rings, "base": tuple(rings[r][k]),
                      "press": p, "held": True, "moved": False, "inserted": inserted}
        self.hover = -1
        self._update_cursor()

    def _move_vedit(self, p):
        v = self.vedit
        px, py = self.to_image(v["press"])
        mx, my = self.to_image(p)
        x, y = self._clamp(v["base"][0] + mx - px, v["base"][1] + my - py)
        v["rings"][v["r"]][v["k"]] = [x, y]

    def _finish_vedit(self):
        v, self.vedit = self.vedit, None
        self._update_cursor()
        self.update()
        rings = S.clean_rings(v["rings"])
        if rings and (v["inserted"] or rings != self._rings(self.boxes[v["i"]])):
            self.polygonChanged.emit(v["i"], rings)

    def _delete_vertex(self, i, r, k):
        rings = copy.deepcopy(self._rings(self.boxes[i]))
        if len(rings[r]) > 3:
            del rings[r][k]
        elif len(rings) > 1:
            del rings[r]                     # 3 noktalı parça: parçanın tamamı silinir
        else:
            self.hint.emit("Poligonda en az 3 nokta kalmalı · etiketi silmek için Del")
            self._hint_text = None
            return
        self.polygonChanged.emit(i, rings)

    # ---------- poligon çizimi ----------
    def _draft_anchor(self):
        """Çizimin son noktası (resim koordinatı) ya da None."""
        d = self.draft
        if d["pts"]:
            return d["pts"][-1]
        if d["mode"] == "bolum" and d["start"]:
            return d["start"][2]
        return None

    def _near_first(self, p):
        pts = self.draft["pts"]
        if len(pts) < 3 or self.draft["mode"] in ("bolum", "sam"):
            return False
        q = self.to_widget(*pts[0])
        return math.hypot(q.x() - p.x(), q.y() - p.y()) <= VERTEX_TOL

    def _add_draft_point(self, p, min_dist=2.0):
        x, y = self._clamp(*self.to_image(p))
        last = self._draft_anchor()
        if last is not None:
            q = self.to_widget(*last)
            if math.hypot(q.x() - p.x(), q.y() - p.y()) < min_dist:
                return
        self.draft["pts"].append((x, y))

    def _draft_click(self, p, mods=Qt.KeyboardModifier.NoModifier):
        d = self.draft
        if d["mode"] == "sam":
            positive = not bool(mods & Qt.KeyboardModifier.ShiftModifier)
            if self._inside(p) and (positive or d["pts"]):
                d["pts"].append(self._clamp(*self.to_image(p)))
                d["labels"].append(int(positive))
                self._request_point_mask()
            return
        d["held"] = True
        if d["mode"] == "bolum":
            snap = self._nearest_on_rings(d["i"], p, VERTEX_TOL)
            if d["start"] is None:
                if snap:
                    d["start"] = snap[:3]
                return
            if snap and snap[0] == d["start"][0]:
                s = self.to_widget(*d["start"][2])
                e = self.to_widget(*snap[2])
                if d["pts"] or math.hypot(s.x() - e.x(), s.y() - e.y()) > VERTEX_TOL:
                    self._finish_section(snap[:3])
                    return
            self._add_draft_point(p)
            return
        if self._near_first(p):
            self._close_draft()
            return
        self._add_draft_point(p)

    def _finish_section(self, end):
        d, self.draft = self.draft, None
        i = d["i"]
        r, ks, ps = d["start"]
        _r, ke, pe = end
        rings = copy.deepcopy(self._rings(self.boxes[i]))
        rings[r] = S.replace_section(rings[r], (ks, ps), (ke, pe), d["pts"])
        rings = S.clean_rings(rings)
        self._update_cursor()
        self.update()
        if rings:
            self.polygonChanged.emit(i, rings)

    def _request_point_mask(self):
        d = self.draft
        self._point_revision += 1
        d.update(revision=self._point_revision, rings=[], error="", waiting=bool(d["pts"]))
        if d["pts"]:
            if self._point_jobs is None:
                self._point_jobs = PointMaskJobs(self)
                self._point_jobs.ready.connect(self._point_mask_ready)
            b = self.boxes[d["i"]]
            bounds = (b["x1"], b["y1"], b["x2"], b["y2"])
            self._point_jobs.submit(d["revision"], self.image, bounds, d["pts"], d["labels"], self.layer)
        elif self._point_jobs is not None:
            self._point_jobs.cancel_pending()
        self._emit_hint()
        self.update()

    def _point_mask_ready(self, revision, rings, error):
        d = self.draft
        if d is None or d["mode"] != "sam" or d["revision"] != revision:
            return
        d.update(rings=rings, error=error, waiting=False)
        self._emit_hint()
        self.update()

    def _close_draft(self):
        d = self.draft
        if d["mode"] == "sam":
            rings = d["rings"]
            if not rings or d["waiting"]:
                return
        else:
            rings = S.clean_rings([[list(q) for q in d["pts"]]])
            if len(d["pts"]) < 3 or not rings:
                self.hint.emit("Poligon için en az 3 nokta gerekli")
                self._hint_text = None
                return
        self.draft = None
        self._update_cursor()
        self.update()
        if d["mode"] == "yeni":
            self.polygonDrawn.emit(rings)
        elif d["mode"] == "parca":
            self.polygonChanged.emit(d["i"], copy.deepcopy(self._rings(self.boxes[d["i"]])) + rings)
        else:
            self.polygonChanged.emit(d["i"], rings)

    def _draft_undo(self):
        """Son noktayı siler; nokta kalmadıysa çizimi iptal eder."""
        d = self.draft
        if d["pts"]:
            d["pts"].pop()
            if d["mode"] == "sam":
                d["labels"].pop()
                self._request_point_mask()
        elif d["mode"] == "bolum" and d["start"] is not None:
            d["start"] = None
        else:
            self.draft = None
        self._update_cursor()
        self.update()

    def _handle_at(self, p, mods=None):
        """Farenin altındaki kutu kenarı / köşesi: (kutu index, {"l","r","t","b"} alt kümesi) ya da None.
        Düzenleme tuşu basılı değilse sadece sağ tıkla düzenlemeye açılan kutu yakalanır."""
        if self._mod_held(mods):
            candidates = self._visible_indices()
        elif 0 <= self.armed < len(self.boxes):
            candidates = (self.armed,)
        else:
            return None
        best = None
        for i in candidates:
            b = self.boxes[i]
            if self._rings(b) and not (i == self.armed and self.armed_box):
                continue                     # poligonda kenar değil noktalar tutulur
            a, c = self.to_widget(b["x1"], b["y1"]), self.to_widget(b["x2"], b["y2"])
            left, right = sorted((a.x(), c.x()))
            top, bottom = sorted((a.y(), c.y()))
            if not (left - HANDLE_TOL <= p.x() <= right + HANDLE_TOL
                    and top - HANDLE_TOL <= p.y() <= bottom + HANDLE_TOL):
                continue
            d = {"l": abs(p.x() - left), "r": abs(p.x() - right),
                 "t": abs(p.y() - top), "b": abs(p.y() - bottom)}
            sides = set()
            for h, v in (("l", "r"), ("t", "b")):
                near = min((h, v), key=d.get)        # küçük kutuda iki kenar da yakınsa yakın olan
                if d[near] <= HANDLE_TOL:
                    sides.add(near)
            if not sides:
                continue
            dist = min(d[x] for x in sides)
            key = (dist, i != self.selected, (right - left) * (bottom - top))
            if best is None or key < best[0]:
                best = (key, i, frozenset(sides))
        return (best[1], best[2]) if best else None

    def _start_edit(self, i, sides, p):
        b = self.boxes[i]
        x1, x2 = sorted((b["x1"], b["x2"]))
        y1, y2 = sorted((b["y1"], b["y2"]))
        self.edit = {"i": i, "sides": sides, "orig": (x1, y1, x2, y2), "rect": [x1, y1, x2, y2],
                     "press": p, "held": True, "moved": False}
        self.hover = -1
        self._emit_hint()

    def _move_edit(self, p):
        e = self.edit
        x1, y1, x2, y2 = e["orig"]
        px, py = self.to_image(e["press"])
        mx, my = self.to_image(p)
        dx, dy = mx - px, my - py
        nx1, ny1, nx2, ny2 = x1, y1, x2, y2
        if "l" in e["sides"]:
            nx1 = x1 + dx
        if "r" in e["sides"]:
            nx2 = x2 + dx
        if "t" in e["sides"]:
            ny1 = y1 + dy
        if "b" in e["sides"]:
            ny2 = y2 + dy
        nx1, ny1 = self._clamp(nx1, ny1)
        nx2, ny2 = self._clamp(nx2, ny2)
        e["rect"] = [nx1, ny1, nx2, ny2]

    def _finish_edit(self):
        e, self.edit = self.edit, None
        x1, x2 = sorted((e["rect"][0], e["rect"][2]))
        y1, y2 = sorted((e["rect"][1], e["rect"][3]))
        self._update_cursor()
        self.update()
        if x2 - x1 >= MIN_BOX and y2 - y1 >= MIN_BOX and (x1, y1, x2, y2) != e["orig"]:
            self.boxResized.emit(e["i"], x1, y1, x2, y2)

    def _update_cursor(self):
        shape = Qt.CursorShape.CrossCursor
        self.hov = None
        if self.vedit is not None:
            shape = Qt.CursorShape.SizeAllCursor
        elif self.edit is not None:
            shape = _HANDLE_CURSORS[self.edit["sides"]]
        elif self.draft is not None:
            if self.mouse is not None and (self._near_first(self.mouse) or (
                    self.draft["mode"] == "bolum"
                    and self._nearest_on_rings(self.draft["i"], self.mouse, VERTEX_TOL))):
                shape = Qt.CursorShape.PointingHandCursor
        elif self.first is None and self.pan is None and self.mouse is not None and self.image is not None:
            self.hov = self._hover_target(self.mouse)
            if self.hov:
                kind, info = self.hov
                shape = (Qt.CursorShape.SizeAllCursor if kind == "nokta"
                         else _HANDLE_CURSORS[info[1]] if kind == "kenar"
                         else Qt.CursorShape.PointingHandCursor)
        if self.cursor().shape() != shape:
            self.setCursor(shape)
        self._emit_hint()

    def _emit_hint(self):
        armed_poly = (0 <= self.armed < len(self.boxes) and not self.armed_box
                      and bool(self._rings(self.boxes[self.armed])))
        kind = self.hov[0] if self.hov else None
        if self.image is None:
            text = "Soldan bir fotoğraf seç"
        elif self.brush is not None:
            text = ("Siliniyor · bırakınca uygulanır" if self.brush["erase"]
                    else "Boyanıyor · bırakınca uygulanır") + " · Esc iptal"
        elif self.vedit is not None:
            text = ("Bırakınca yerine oturur · Esc iptal" if self.vedit["held"]
                    else "Noktayı yeni yerine götürüp tıkla · Esc iptal")
        elif self.edit is not None:
            text = ("Bırakınca yerine oturur · Esc iptal" if self.edit["held"]
                    else "Kenarı yeni yerine götürüp tıkla · Esc iptal")
        elif self.draft is not None:
            d = self.draft
            if d["mode"] == "sam":
                if d["waiting"]:
                    text = "SAM 2.1 maskeyi hesaplıyor…"
                elif d["error"]:
                    text = "SAM 2.1: " + d["error"].splitlines()[0][:150]
                elif d["rings"]:
                    text = "Tıkla: ekle · Shift+tık: çıkar · Enter: kaydet · Esc: iptal"
                elif d["pts"]:
                    text = "Maske bulunamadı · Bir nokta daha ekle veya sağ tıkla son noktayı sil"
                else:
                    text = "Cismin içine tıkla · Shift+tık: dışarıda kalacak yeri işaretle"
            elif d["mode"] == "bolum" and d["start"] is None:
                text = "Düzelteceğin kısmın başında poligonun çizgisine tıkla · Esc iptal"
            elif d["mode"] == "bolum":
                text = ("Doğru sınırı tıklayarak çiz, bitirmek için yine çizgiye tıkla · "
                        "Sağ tık: son noktayı sil · Esc iptal")
            elif len(d["pts"]) < 3:
                text = ("Nesnenin çevresine tıkla (basılı tutup sürükleyerek de çizebilirsin) · "
                        "Sağ tık: son noktayı sil · Esc iptal")
            else:
                text = "İlk noktaya tıkla, çift tıkla ya da Enter: bitir · Sağ tık: son noktayı sil · Esc iptal"
        elif self.first is not None:
            text = "Sağ alt köşeye tıkla · Esc iptal"
        elif kind == "nokta":
            text = "Noktayı taşımak için tıkla ya da sürükle · Sağ tık: noktayı sil"
        elif kind == "cizgi":
            text = "Tıkla: araya nokta ekle · Sürükle: ekleyip yerleştir"
        elif kind == "kenar":
            text = "Kenarı taşımak için tıkla ya da sürükle"
            if self.armed >= 0:
                text += " · Esc: düzenlemeyi bitir"
        elif armed_poly:
            text = ("Noktayı sürükle · çizgiye tıkla: nokta ekle · noktaya sağ tık: sil · "
                    "Esc ya da boşa tık: bitir")
        elif self.armed >= 0:
            text = "Düzenlenecek kutunun kenarını / köşesini tut · Esc ya da boşa tık: bitir"
        elif self.tool == "firca":
            t = self._brush_target()
            if self.plate_review:
                target = f"Hedef: {plate_label(t)}" if t is not None else "Sağdaki listeden tabağı seç"
            else:
                target = (f"Hedef: {box_label(self.boxes[t])} · Esc: hedefi bırak" if t is not None
                          else "Boş yere boya: yeni etiket · etiketin üstünde başla: ona ekle")
            text = (f"Fırça ({round(self.brush_r)} px): sürükle boya · {self.edit_mod_name} basılı: sil · "
                    f"[ ] boyut · {target}")
        elif self.tool == "poligon":
            text = f"Poligon: nesnenin çevresine tıkla · {self.edit_mod_name} basılı: noktaları düzenle"
        elif self.plate_review:
            text = f"Sağ tık: tabak araçları · {self.edit_mod_name} basılı: noktaları düzenle"
        else:
            text = f"Sol üst köşeye tıkla · {self.edit_mod_name} basılı: kutu kenarını / poligonu düzenle"
        if text != self._hint_text:
            self._hint_text = text
            self.hint.emit(text)

    # ================================================================
    #  Olaylar
    # ================================================================
    def resizeEvent(self, e):
        self._place_empty_button()
        self._stop_zoom()
        self._wheel_anchor = None
        if self.image is not None:
            if self.fitted or self.scale <= self._fit_scale():
                self.fit()
            else:
                old_size = e.oldSize()
                if self._centered_zoom and old_size.isValid():
                    old_center = QPointF(old_size.width() / 2, old_size.height() / 2)
                    self._center_view_on(*self.to_image(old_center))
                self._clamp_offset()
        super().resizeEvent(e)

    def wheelEvent(self, e):
        if self.image is None:
            return
        if e.phase() in (Qt.ScrollPhase.ScrollBegin, Qt.ScrollPhase.ScrollEnd):
            self._wheel_anchor = None
        steps = e.angleDelta().y() / 120
        if not steps:
            return
        if self.tool == "firca" and e.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self._wheel_anchor = None
            self.change_brush(steps)         # Ctrl + tekerlek: fırça boyutu
            return
        if e.buttons() != Qt.MouseButton.NoButton:
            return
        fit = self._fit_scale()
        scale, ox, oy = self._zoom_end or (self.scale, self.ox, self.oy)
        new = min(max(scale * (ZOOM_STEP ** steps), fit), max(MAX_SCALE, fit))
        if new == scale:
            return
        if new == fit:
            self._wheel_anchor = None
            self._animate_zoom(self._fit_view())
            return
        p = e.position()
        now = monotonic()
        center = QPointF(self.width() / 2, self.height() / 2)
        cursor, target, last = self._wheel_anchor or (p, None, now)
        if target is None or now - last > ZOOM_GESTURE_PAUSE or (p - cursor).manhattanLength() > ZOOM_POINTER_SLOP:
            cursor = p
            aim = p if self._inside(p) else center
            target = self._clamp(*self.to_image(aim))
            point = self.to_widget(*target)
        else:
            point = QPointF(ox + target[0] * scale, oy + target[1] * scale)
        self._wheel_anchor = (cursor, target, now)
        pull = 1 - (1 - ZOOM_CENTER_PULL) ** abs(steps)
        point += (center - point) * pull
        offsets = self._bounded_offset(new, point.x() - target[0] * new, point.y() - target[1] * new, centered=True)
        self._animate_zoom((new, *offsets))

    def mousePressEvent(self, e):
        self._stop_zoom()
        self._wheel_anchor = None
        self.pressed.emit()
        if self.image is None:
            return
        p = e.position()
        if e.button() == Qt.MouseButton.LeftButton:
            if self.vedit is not None:           # tıkla-götür-tıkla: ikinci tık noktayı oturtur
                self._move_vedit(p)
                self._finish_vedit()
                return
            if self.edit is not None:            # tıkla-götür-tıkla: ikinci tık yerine oturtur
                self._move_edit(p)
                self._finish_edit()
                return
            if self.draft is not None:
                self._draft_click(p, e.modifiers())
                self._update_cursor()
                self.update()
                return
            target = self._hover_target(p, e.modifiers()) if self.first is None else None
            if target:
                kind, info = target
                if kind == "nokta":
                    self._start_vedit(*info, p)
                elif kind == "kenar":
                    self._start_edit(info[0], info[1], p)
                else:                            # çizgiye tık: araya nokta ekle
                    i, r, k, (x, y) = info
                    rings = copy.deepcopy(self._rings(self.boxes[i]))
                    rings[r].insert(k + 1, [x, y])
                    self._start_vedit(i, r, k + 1, p, rings, inserted=True)
                self.update()
                return
            if self.armed >= 0 and self.first is None:
                # düzenleme modundayken boşa tık: modu bitirir, yanlışlıkla kutu başlatmaz
                self.armed = -1
                self._update_cursor()
                self.update()
                return
            if self.tool == "firca":
                self._start_brush(p, e.modifiers())
                self._update_cursor()
                self.update()
                return
            if self.plate_review:
                if self.tool == "poligon" and self.selected >= 0 and self._inside(p):
                    self.start_polygon(self.selected, "bastan")
                    self._draft_click(p)
                elif self.tool == "kutu":
                    i = self._box_at(p)
                    if i >= 0 and i != self.selected:
                        self.selectRequested.emit(i)
                return
            if self.tool == "poligon" and self.first is None:
                if self._inside(p):
                    self.draft = {"mode": "yeni", "i": None, "pts": [], "start": None, "held": True}
                    self._add_draft_point(p)
                    self._update_cursor()
                self.update()
                return
            if self.first is None:
                if self._inside(p):
                    self.first = self._clamp(*self.to_image(p))
            else:
                x1, y1 = self.first
                x2, y2 = self._clamp(*self.to_image(p))
                self.first = None
                left, right = sorted((x1, x2))
                top, bottom = sorted((y1, y2))
                if right - left >= 3 and bottom - top >= 3:
                    self.boxDrawn.emit(left, top, right, bottom)
            self.update()
            self._emit_hint()
        elif e.button() in (Qt.MouseButton.RightButton, Qt.MouseButton.MiddleButton):
            self.pan = {"start": p, "ox": self.ox, "oy": self.oy, "button": e.button(), "moved": False}

    def mouseMoveEvent(self, e):
        self.mouse = e.position()
        if self.image is None:
            return
        if self.pan is not None:
            d = self.mouse - self.pan["start"]
            if not self.pan["moved"] and math.hypot(d.x(), d.y()) >= DRAG_THRESHOLD:
                self.pan["moved"] = True
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
            if self.pan["moved"]:
                self.ox = self.pan["ox"] + d.x()
                self.oy = self.pan["oy"] + d.y()
                self.fitted = False
                self._clamp_offset()
        if self.edit is not None:
            d = self.mouse - self.edit["press"]
            if self.edit["held"] and math.hypot(d.x(), d.y()) >= DRAG_THRESHOLD:
                self.edit["moved"] = True
            if self.pan is None:
                self._move_edit(self.mouse)
        if self.vedit is not None:
            d = self.mouse - self.vedit["press"]
            if self.vedit["held"] and math.hypot(d.x(), d.y()) >= DRAG_THRESHOLD:
                self.vedit["moved"] = True
            if self.pan is None and (self.vedit["moved"] or not self.vedit["held"]):
                self._move_vedit(self.mouse)
        if (self.draft is not None and self.draft["held"] and self.pan is None
                and e.buttons() & Qt.MouseButton.LeftButton and self._draft_anchor() is not None):
            self._add_draft_point(self.mouse, FREEHAND_STEP)     # basılı tutup serbest çizim
        if self.brush is not None and self.pan is None and e.buttons() & Qt.MouseButton.LeftButton:
            x, y = self._clamp_full(*self.to_image(self.mouse))
            lx, ly = self.brush["pts"][-1]
            if math.hypot(x - lx, y - ly) * self.scale >= 2:
                self.brush["pts"].append((x, y))
        self.hover = (self._box_at(self.mouse)
                      if self.first is None and self.pan is None and self.edit is None
                      and self.vedit is None and self.draft is None and self.brush is None else -1)
        if self.pan is None:
            self._update_cursor()
        self.update()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton and self.brush is not None:
            self._finish_brush()
            self._update_cursor()
            return
        if e.button() == Qt.MouseButton.LeftButton and self.draft is not None:
            self.draft["held"] = False
        if self.vedit is not None and self.vedit["held"] and e.button() == Qt.MouseButton.LeftButton:
            if self.vedit["moved"]:              # sürükle-bırak
                self._move_vedit(e.position())
                self._finish_vedit()
            elif self.vedit["inserted"]:         # çizgiye tıklandı: nokta oraya eklenir
                self._finish_vedit()
            else:                                # sadece tıklandı: nokta fareyi takip etsin
                self.vedit["held"] = False
                self._emit_hint()
            return
        if self.edit is not None and self.edit["held"] and e.button() == Qt.MouseButton.LeftButton:
            if self.edit["moved"]:               # sürükle-bırak
                self._move_edit(e.position())
                self._finish_edit()
            else:                                # sadece tıklandı: kenar fareyi takip etsin
                self.edit["held"] = False
                self._emit_hint()
            return
        if self.pan is None or e.button() != self.pan["button"]:
            return
        moved = self.pan["moved"]
        self.pan = None
        self._update_cursor()
        if moved or e.button() != Qt.MouseButton.RightButton:
            return
        # sürüklemeden sağ tık: poligon çiziminde son noktayı siler
        if self.draft is not None:
            self._draft_undo()
            return
        # düzenlenebilir poligon noktasına sağ tık: noktayı siler
        if self.vedit is None and self.edit is None and self.first is None:
            v = self._vertex_at(e.position(), e.modifiers())
            if v:
                self._delete_vertex(*v)
                return
        # yoksa iptal ya da kutu menüsü
        if not self._cancel_active():
            i = self._box_at(e.position())
            if i >= 0:
                self.boxRightClicked.emit(i, e.globalPosition().toPoint())

    def mouseDoubleClickEvent(self, e):
        # çift tık poligonu kapatır; diğer her durumda normal tık gibi davranır
        # (hızlı iki tıkla kutu çizerken ikinci köşe kaybolmasın)
        d = self.draft
        if (e.button() == Qt.MouseButton.LeftButton and d is not None and d["mode"] not in ("bolum", "sam")
                and len(d["pts"]) >= 3):
            self._close_draft()
            return
        self.mousePressEvent(e)

    def keyPressEvent(self, e):
        if self.tool == "firca" and e.key() in (Qt.Key.Key_BracketLeft, Qt.Key.Key_BracketRight):
            self.change_brush(1 if e.key() == Qt.Key.Key_BracketRight else -1)
            return
        if self.draft is not None:
            if e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self.draft["mode"] != "bolum":
                self._close_draft()
                return
            if e.key() == Qt.Key.Key_Backspace:
                self._draft_undo()
                return
        super().keyPressEvent(e)

    def leaveEvent(self, e):
        self._wheel_anchor = None
        self.mouse = None
        self.hover = -1
        self._update_cursor()
        self.update()

    def eventFilter(self, obj, ev):
        # düzenleme tuşuna basılınca / bırakılınca imleç ve ipucu hemen güncellensin
        if ev.type() in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease) and ev.key() in _MODIFIER_KEYS \
                and self.mouse is not None and self.isVisible():
            self._update_cursor()
            if self.tool == "firca":
                self.update()                # fırça dairesi silgi rengine dönsün
        return False

    # ================================================================
    #  Çizim
    # ================================================================
    def _draw_image(self, p):
        s = self.scale
        iw, ih = self.image.width(), self.image.height()
        if s < 1 and self._zoom_end is None:
            # küçültülmüş hâli önbellekte tut, her harekette yeniden ölçekleme
            if self.cache is None or self.cache_scale != s:
                self.cache = self.pix.scaled(max(1, round(iw * s)), max(1, round(ih * s)),
                                             Qt.AspectRatioMode.IgnoreAspectRatio,
                                             Qt.TransformationMode.SmoothTransformation)
                self.cache_scale = s
            p.drawPixmap(QPointF(self.ox, self.oy), self.cache)
        else:
            # Geçiş boyunca önbelleği yeniden üretmeden görünen kısmı çiz.
            x0 = max(0, math.floor(-self.ox / s))
            y0 = max(0, math.floor(-self.oy / s))
            x1 = min(iw, math.ceil((self.width() - self.ox) / s))
            y1 = min(ih, math.ceil((self.height() - self.oy) / s))
            if x1 > x0 and y1 > y0:
                target = QRectF(self.ox + x0 * s, self.oy + y0 * s, (x1 - x0) * s, (y1 - y0) * s)
                p.save()
                p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, s < 1)
                p.drawPixmap(target, self.pix, QRectF(x0, y0, x1 - x0, y1 - y0))
                p.restore()

    def _dot_brush(self):
        """Tuval zeminindeki silik nokta deseni (16 px aralıklı)."""
        if self._dots is None:
            dpr = self.devicePixelRatioF()
            pm = QPixmap(round(16 * dpr), round(16 * dpr))
            pm.fill(theme.qc("paper"))
            q = QPainter(pm)
            q.setRenderHint(QPainter.RenderHint.Antialiasing)
            q.setPen(Qt.PenStyle.NoPen)
            q.setBrush(QColor(175, 193, 211, 34))
            q.drawEllipse(QPointF(pm.width() / 2, pm.height() / 2), dpr, dpr)
            q.end()
            pm.setDevicePixelRatio(dpr)
            self._dots = QBrush(pm)
        return self._dots

    @staticmethod
    def _handle(p, center, size):
        r = QRectF(center.x() - size / 2, center.y() - size / 2, size, size)
        p.setPen(QPen(QColor(theme.LABEL_BG), 1))
        p.setBrush(QColor("#FFFFFF"))
        p.drawRoundedRect(r, 2, 2)

    def _draw_label(self, p, rect, text, short, color, fm, strong=False):
        """Kutunun içinde sol alt köşede küçük koyu etiket: ● sınıf › seçenek.
        Yan yana / üst üste kutularda etiketler birbirini kapatmasın diye kutu genişliğine sığdırılır;
        sığmazsa sadece seçenek (ör. "Mercimek") yazılır. Kutu çok alçaksa etiket kutunun hemen altına çıkar."""
        pad, dot, gap, inset = 4, 5, 4, 4
        th = fm.height() + 2
        # kutu genişliği kadar (çok küçük kutuda en az 64 px), ekranın sağından da taşmasın
        avail = min(max(64.0, rect.width() - 2 * inset), self.width() - rect.left() - inset - 2)
        room = int(max(16.0, avail - pad * 2 - dot - gap))
        if fm.horizontalAdvance(text) > room:
            text = short
        text = fm.elidedText(text, Qt.TextElideMode.ElideRight, room)
        tw = fm.horizontalAdvance(text) + pad * 2 + dot + gap
        x = rect.left() + inset
        if rect.height() >= th + 2 * inset:
            y = rect.bottom() - th - inset                 # içeride, sol alt
        elif rect.bottom() + 2 + th <= self.height():
            y = rect.bottom() + 3                          # kutu alçak: hemen altına
        else:
            y = rect.top() - th - 3                        # en alttaysa üstüne
        r = QRectF(x, y, tw, th)
        path = QPainterPath()
        path.addRoundedRect(r, 3, 3)
        bg = QColor(theme.LABEL_BG)
        bg.setAlpha(240 if strong else 200)
        p.setPen(QPen(QColor(255, 255, 255, 60 if strong else 30), 1))
        p.setBrush(bg)
        p.drawPath(path)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        p.drawEllipse(QRectF(x + pad, r.center().y() - dot / 2, dot, dot))
        p.setPen(QColor("#FFFFFF"))
        p.drawText(QRectF(x + pad + dot + gap, y, tw, th), Qt.AlignmentFlag.AlignVCenter, text)

    def _draw_focus_chip(self, p):
        """Sol üstte: yakın bakışta olduğumuzu ve hangi etikete bakıldığını gösterir."""
        p.setFont(theme.ui_font(11, QFont.Weight.DemiBold))
        fm = p.fontMetrics()
        text = "Yakın bakış" + (f" · {self.focus_label}" if self.focus_label else "")
        text = fm.elidedText(text, Qt.TextElideMode.ElideRight, max(40, self.width() - 40))
        r = QRectF(10, 10, fm.horizontalAdvance(text) + 18, fm.height() + 8)
        bg = QColor(theme.LABEL_BG)
        bg.setAlpha(225)
        p.setPen(QPen(QColor(255, 255, 255, 50), 1))
        p.setBrush(bg)
        p.drawRoundedRect(r, 6, 6)
        p.setPen(QColor("#FFFFFF"))
        p.drawText(r, Qt.AlignmentFlag.AlignCenter, text)

    def _rings_path(self, rings):
        path = QPainterPath()
        path.setFillRule(Qt.FillRule.WindingFill)
        for ring in rings:
            path.addPolygon(QPolygonF([self.to_widget(x, y) for x, y in ring]))
            path.closeSubpath()
        return path

    def _draw_polygon(self, p, i, rings, color, outline, reference=None):
        """Poligonlu etiket: yarı saydam dolgu + çizgi; seçiliyse / düzenlenirken noktalar."""
        path = self._rings_path(rings)
        editing = self.vedit is not None and self.vedit["i"] == i
        armed = i == self.armed
        selected = i == self.selected or editing or armed
        hovered = i == self.hover
        width = 3 if selected else 2
        fill = QColor(color)
        fill.setAlpha(95 if selected or hovered else 55)
        p.setPen(QPen(outline, width + 2))
        p.setBrush(fill)
        p.drawPath(path)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(color, width))
        p.drawPath(path)
        if reference is not None:
            self._draw_layer_outline(p, *reference, outline)
        target = self.draft is not None and self.draft["i"] == i and self.draft["mode"] == "bolum"
        if armed or target:
            p.setPen(QPen(QColor(theme.EDIT_EDGE), 2, Qt.PenStyle.DashLine))
            p.drawPath(path)
        if self.tool == "firca" and not (armed or editing):
            show = False                     # fırçada noktalar kalabalık etmesin
        else:
            show = selected or (hovered and self._mod_held()) or (
                self.hov and self.hov[0] in ("nokta", "cizgi") and self.hov[1][0] == i)
        if show:
            hv = self.hov[1] if self.hov and self.hov[0] == "nokta" and self.hov[1][0] == i else None
            for r, ring in enumerate(rings):
                for k, (x, y) in enumerate(ring):
                    big = (hv is not None and hv[1:] == (r, k)) or (
                        editing and (self.vedit["r"], self.vedit["k"]) == (r, k))
                    self._handle(p, self.to_widget(x, y), 10 if big else 6)
        return path.boundingRect()

    def _draw_layer_outline(self, p, rings, color, outline):
        """SAM3 kutusunun düzenlenmeyen katmanı: dolgusuz, kesikli çizgi."""
        if not rings:
            return
        path = self._rings_path(rings)
        p.setBrush(Qt.BrushStyle.NoBrush)
        for stroke, width in ((outline, 4), (color, 2)):
            pen = QPen(stroke, width)
            pen.setCapStyle(Qt.PenCapStyle.FlatCap)
            pen.setDashPattern([8 / width, 5 / width])
            p.setPen(pen)
            p.drawPath(path)

    def _draw_point_draft(self, painter, draft):
        if draft["rings"]:
            color = QColor(theme.SAM3_LAYER_COLORS[self.layer])
            fill = QColor(color)
            fill.setAlpha(82)
            path = self._rings_path(draft["rings"])
            painter.setPen(QPen(QColor(18, 24, 38, 168), 4))
            painter.setBrush(fill)
            painter.drawPath(path)
            painter.setPen(QPen(color, 2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(path)
        painter.setPen(QPen(QColor("#FFFFFF"), 1.6))
        for xy, positive in zip(draft["pts"], draft["labels"]):
            painter.setBrush(QColor("#16A34A" if positive else "#DC2626"))
            painter.drawEllipse(self.to_widget(*xy), 5, 5)

    def _draw_draft(self, p):
        d = self.draft
        if d["mode"] == "sam":
            self._draw_point_draft(p, d)
            return
        pts = [self.to_widget(*q) for q in d["pts"]]
        if d["mode"] == "bolum" and d["start"] is not None:
            pts.insert(0, self.to_widget(*d["start"][2]))
        mouse = None
        if self.mouse is not None and (pts or d["mode"] != "bolum"):
            mouse = self.to_widget(*self._clamp(*self.to_image(self.mouse)))
        line = pts + ([mouse] if mouse is not None and pts else [])
        if d["mode"] != "bolum" and len(line) >= 3:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 213, 110, 40))
            p.drawPolygon(QPolygonF(line))
        if len(line) >= 2:
            poly = QPolygonF(line)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(22, 32, 52, 168), 4))
            p.drawPolyline(poly)
            p.setPen(QPen(QColor(theme.DRAFT), 2, Qt.PenStyle.DashLine))
            p.drawPolyline(poly)
        for k, q in enumerate(pts):
            first = k == 0 and d["mode"] != "bolum" and len(pts) >= 3
            near = first and self.mouse is not None and self._near_first(self.mouse)
            self._handle(p, q, 11 if near else 8 if first else 5)
        # bölüm çiziminde: çizgiye yapışılacak nokta
        if d["mode"] == "bolum" and self.mouse is not None:
            snap = self._nearest_on_rings(d["i"], self.mouse, VERTEX_TOL)
            if snap and (d["start"] is None or snap[0] == d["start"][0]):
                q = self.to_widget(*snap[2])
                p.setPen(QPen(QColor(theme.LABEL_BG), 1.5))
                p.setBrush(QColor(theme.EDIT_EDGE))
                p.drawEllipse(q, 5.5, 5.5)

    def _draw_brush_stroke(self, p):
        """Süren fırça darbesinin önizlemesi (bırakınca poligona işlenir)."""
        b = self.brush
        if b["erase"]:
            color = QColor(15, 20, 30, 150)
        else:
            if b["i"] is None:
                color = QColor(theme.DRAFT)
            else:
                target = self.boxes[b["i"]]
                color = QColor(theme.SAM3_LAYER_COLORS[self.layer] if self.plate_review or S.seg_of(target) is not None
                               else self.color_fn(target["sinif"]))
            color.setAlpha(120)
        pen = QPen(color, 2 * b["r"] * self.scale)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        pts = [self.to_widget(x, y) for x, y in b["pts"]]
        if len(pts) == 1:
            p.drawPoint(pts[0])
        else:
            p.drawPolyline(QPolygonF(pts))

    def paintEvent(self, e):
        p = QPainter(self)
        p.fillRect(self.rect(), self._dot_brush())
        if self.image is None:
            if self.empty_text:
                p.setFont(theme.ui_font(14, QFont.Weight.DemiBold))
                p.setPen(QColor("#C3CDDE"))
                r = QRectF(self.rect())
                r.setBottom(r.center().y() + 4)
                p.drawText(r, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignBottom, self.empty_text)
            return
        # fotoğrafın altına hafif gölge
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        bx1, by1, bx2, by2 = self._bounds()
        img_rect = QRectF(self.to_widget(bx1, by1), self.to_widget(bx2, by2))
        for k, a in ((10, 18), (5, 30), (2, 45)):
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(0, 0, 0, a))
            p.drawRoundedRect(img_rect.adjusted(-k, -k + 4, k, k + 4), k, k)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        if self.focus is not None:
            p.setClipRect(img_rect)        # yakın bakış: resmin geri kalanı görünmez
        self._draw_image(p)
        if self.focus is not None:
            p.setClipRect(img_rect.adjusted(-3, -3, 3, 3))
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        outline = QColor(18, 24, 38, 143)
        labels = []                # (öncelik, rect, yazı, renk): kutulardan sonra, en üstte çizilir

        other_layer = "tabak" if self.layer == "yemek" else "yemek"
        for i in self._visible_indices():
            b = self.boxes[i]
            missing_plate = self.plate_review and S.plate_mask_missing(b)
            if self.plate_review:
                short = plate_label(i)
                text = f"{short} · Maske eksik" if missing_plate else short
                color = QColor(theme.SAM3_LAYER_COLORS["tabak"])
            else:
                text = box_label(b)
                short = " › ".join(v for v in b.get("attributeler", {}).values() if v) or b["sinif"]
                color = QColor(self.color_fn(b["sinif"]))
            rings = (self.vedit["rings"] if self.vedit is not None and self.vedit["i"] == i
                     else self._rings(b))
            point_prompt = self.draft and self.draft["mode"] == "sam" and self.draft["i"] == i
            if point_prompt:
                rings = []
            box_mode = (self.edit is not None and self.edit["i"] == i) or (i == self.armed and self.armed_box)
            seg = S.seg_of(b)
            if rings and not box_mode:
                mask_color = color
                reference = None
                if seg is not None:
                    mask_color = QColor(theme.SAM3_LAYER_COLORS[self.layer])
                    if not self.plate_review:
                        reference = (S.rings_of(b, other_layer), QColor(theme.SAM3_LAYER_COLORS[other_layer]))
                rect = self._draw_polygon(p, i, rings, mask_color, outline, reference)
                if self.show_reference_boxes:
                    bounds = QRectF(self.to_widget(b["x1"], b["y1"]), self.to_widget(b["x2"], b["y2"])).normalized()
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.setPen(QPen(outline, 3))
                    p.drawRect(bounds)
                    p.setPen(QPen(QColor("#E2E8F0"), 1, Qt.PenStyle.DotLine))
                    p.drawRect(bounds)
                selected = i == self.selected or i == self.armed or (self.vedit is not None and self.vedit["i"] == i)
                labels.append((2 if selected else 1 if i == self.hover else 0, i, rect, text, short, color))
                continue
            if not self.plate_review and (seg is not None or self.layer == "tabak"):
                for layer in S.LAYERS:
                    if not point_prompt or layer != self.layer:
                        self._draw_layer_outline(p, S.rings_of(b, layer),
                                                 QColor(theme.SAM3_LAYER_COLORS[layer]), outline)
            editing = self.edit is not None and self.edit["i"] == i
            if editing:
                x1, y1, x2, y2 = self.edit["rect"]
                rect = QRectF(self.to_widget(x1, y1), self.to_widget(x2, y2)).normalized()
            else:
                rect = QRectF(self.to_widget(b["x1"], b["y1"]), self.to_widget(b["x2"], b["y2"])).normalized()
            armed = i == self.armed and not editing
            selected = i == self.selected or editing or armed
            width = 3 if selected else 2
            if i == self.hover or selected:
                fill = QColor(color)
                fill.setAlpha(26)
                p.fillRect(rect, fill)
            # ince koyu dış hat: açık / koyu fotoğrafta kutu seçilsin
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(outline, 1))
            p.drawRect(rect.adjusted(-width / 2 - 0.5, -width / 2 - 0.5, width / 2 + 0.5, width / 2 + 0.5))
            style = Qt.PenStyle.DashLine if missing_plate else Qt.PenStyle.SolidLine
            p.setPen(QPen(color, width, style))
            p.drawRect(rect)
            if armed:
                # sağ tıkla düzenlemeye açıldı: bütün kenarlar kesikli
                p.setPen(QPen(QColor(theme.EDIT_EDGE), 2, Qt.PenStyle.DashLine))
                p.drawRect(rect)
            if editing:
                # taşınan kenar(lar) kesikli
                p.setPen(QPen(QColor(theme.EDIT_EDGE), 3, Qt.PenStyle.DashLine))
                sides = self.edit["sides"]
                lines = {"l": (rect.topLeft(), rect.bottomLeft()), "r": (rect.topRight(), rect.bottomRight()),
                         "t": (rect.topLeft(), rect.topRight()), "b": (rect.bottomLeft(), rect.bottomRight())}
                for s in sides:
                    p.drawLine(*lines[s])
            if selected and not missing_plate:
                for corner in (rect.topLeft(), rect.topRight(), rect.bottomLeft(), rect.bottomRight()):
                    self._handle(p, corner, 7)
                if editing:
                    sides = self.edit["sides"]
                    cx = rect.left() if "l" in sides else rect.right() if "r" in sides else rect.center().x()
                    cy = rect.top() if "t" in sides else rect.bottom() if "b" in sides else rect.center().y()
                    self._handle(p, QPointF(cx, cy), 11)
            labels.append((2 if selected else 1 if i == self.hover else 0, i, rect, text, short, color))

        # etiketler: seçili / üstüne gelinen kutununki en üstte kalsın
        p.setFont(theme.ui_font(10, QFont.Weight.DemiBold))
        fm = p.fontMetrics()
        for prio, _i, rect, text, short, color in sorted(labels, key=lambda t: (t[0], t[1])):
            self._draw_label(p, rect, text, short, color, fm, strong=prio > 0)
        p.setClipping(False)
        if self.focus is not None:
            self._draw_focus_chip(p)

        if self.draft is not None:
            self._draw_draft(p)
        if self.brush is not None:
            self._draw_brush_stroke(p)
        if self.hov and self.hov[0] == "cizgi":
            # çizginin üstünde: eklenecek noktanın yeri
            q = self.to_widget(*self.hov[1][3])
            p.setPen(QPen(QColor(theme.LABEL_BG), 1))
            p.setBrush(QColor(theme.EDIT_EDGE))
            p.drawEllipse(q, 4.5, 4.5)

        # çizim önizlemesi
        if self.first is not None and self.mouse is not None:
            a = self.to_widget(*self.first)
            b = self.to_widget(*self._clamp(*self.to_image(self.mouse)))
            r = QRectF(a, b).normalized()
            p.setPen(QPen(QColor(22, 32, 52, 168), 1))
            p.setBrush(QColor(255, 213, 110, 23))
            p.drawRect(r.adjusted(-1.5, -1.5, 1.5, 1.5))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(theme.DRAFT), 2, Qt.PenStyle.DashLine))
            p.drawRect(r)

        # fırçada imleç: fırçanın boyutunda daire (silerken kırmızı, kesikli)
        if self.tool == "firca" and self.mouse is not None and self.pan is None and self._inside(self.mouse) \
                and self.armed < 0:
            erase = self.brush["erase"] if self.brush is not None else self._mod_held()
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(0, 0, 0, 160), 3))
            p.drawEllipse(self.mouse, self.brush_r, self.brush_r)
            p.setPen(QPen(QColor("#FF6B6B") if erase else QColor("#FFFFFF"), 1.5,
                          Qt.PenStyle.DashLine if erase else Qt.PenStyle.SolidLine))
            p.drawEllipse(self.mouse, self.brush_r, self.brush_r)
        # artı imleç çizgileri (köşeyi tam denk getirmek için)
        elif self.mouse is not None and self.pan is None and self._inside(self.mouse):
            p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            p.setPen(QPen(QColor(255, 255, 255, 153), 1, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(self.mouse.x(), 0), QPointF(self.mouse.x(), self.height()))
            p.drawLine(QPointF(0, self.mouse.y()), QPointF(self.width(), self.mouse.y()))

        # yakınlaştırma oranı (sağ alt köşe)
        p.setFont(theme.ui_font(11))
        p.setPen(QColor("#C3CDDE"))
        p.drawText(QRectF(0, 0, self.width() - 10, self.height() - 8),
                   Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom, f"%{round(self.scale * 100)}")
