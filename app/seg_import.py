"""SAM vb. segmentasyon çıktılarını içe aktarma.

Dosya ya da klasör verilir, biçim kendiliğinden tanınır:
- COCO JSON (segmentation: poligon ya da RLE)
- SAM / SAM2 otomatik maske çıktısı: fotoğraf başına JSON (RLE listesi) ya da SA-1B biçimi
- LabelMe / AnyLabeling / X-AnyLabeling JSON (polygon ve mask şekilleri)
- YOLO-seg TXT (sınıf adları data.yaml / classes.txt'ten)
- CVAT XML (polygon ve mask)
- Maske görselleri (PNG / BMP / TIF):
    foto.png            -> fotoğrafın tüm maskesi (her renk / gri ton ayrı nesne)
    foto_0.png, foto-mask-3.png ...  -> her dosya bir nesne
    foto/0.png, foto/1.png ...       -> (SAM amg.py çıktısı) her dosya bir nesne

Sonra plan() ile mevcut etiketlerle eşleştirilir: kutuyla örtüşen maske o etiketin poligonu
olur (sınıf ve seçenekler korunur), örtüşmeyenler yeni etiket olarak eklenebilir.
"""
import base64
import copy
import itertools
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from . import segment as S
from .imageutil import image_size
from .project import clean_name

MASK_EXTS = {".png", ".bmp", ".tif", ".tiff"}
_SEP = re.compile(r"^[ _\-.]")


class SegSource:
    """Okunan şekiller: resim adı -> [{"etiket": ad ya da None, "poligonlar": halkalar}]."""

    def __init__(self, project):
        self.p = project
        self.formats = []
        self.shapes = {}
        self.orphans = set()          # projede karşılığı bulunamayan fotoğraf adları
        self.skipped_boxes = 0        # poligonu olmayan (sadece kutu) şekiller
        self.warnings = []
        self.files = 0
        names = project.list_images()
        self._by_name = {n.lower(): n for n in names}
        stems = {}
        for n in names:
            stems.setdefault(Path(n).stem.lower(), []).append(n)
        self._by_stem = {k: v[0] for k, v in stems.items() if len(v) == 1}
        self._stems_by_len = sorted(self._by_stem, key=len, reverse=True)
        self._sizes = {}

    # ---------- eşleme ----------
    def resolve(self, ref):
        """'klasor/IMG_1.jpg', 'IMG_1.jpg' ya da 'IMG_1' -> projedeki resim adı."""
        if not ref:
            return None
        base = str(ref).replace("\\", "/").rsplit("/", 1)[-1]
        low = base.lower()
        if low in self._by_name:
            return self._by_name[low]
        return self._by_stem.get(Path(low).stem) or self._by_stem.get(low)

    def resolve_prefix(self, stem):
        """'IMG_1_mask_3' -> 'IMG_1.jpg' (en uzun eşleşen fotoğraf adı + ayraç)."""
        low = stem.lower()
        for s in self._stems_by_len:
            if low.startswith(s) and len(low) > len(s) and _SEP.match(low[len(s):]):
                return self._by_stem[s]
        return None

    def size(self, name):
        if name not in self._sizes:
            ann = self.p.annotations.get(name)
            self._sizes[name] = ((ann["genislik"], ann["yukseklik"]) if ann
                                 else image_size(self.p.image_path(name)))
        return self._sizes[name]

    def add(self, name, label, rings, src_size=None, score=None):
        if name is None:
            return
        w, h = self.size(name)
        if src_size and src_size[0] and src_size[1] and (src_size[0], src_size[1]) != (w, h):
            rings = S.scale_rings(rings, w / src_size[0], h / src_size[1])
        rings = S.clean_rings(rings, w, h)
        if rings:
            label = str(label).strip() if label not in (None, "") else None
            try:
                score = float(score) if score is not None else None
            except (TypeError, ValueError):
                score = None
            self.shapes.setdefault(name, []).append({"etiket": label, "poligonlar": rings, "skor": score})

    def orphan(self, ref):
        self.orphans.add(str(ref).replace("\\", "/").rsplit("/", 1)[-1])

    def _fmt(self, name):
        if name not in self.formats:
            self.formats.append(name)

    @property
    def count(self):
        return sum(len(v) for v in self.shapes.values())

    @property
    def labels(self):
        return sorted({s["etiket"] for v in self.shapes.values() for s in v if s["etiket"]})

    def label_counts(self):
        out = {}
        for v in self.shapes.values():
            for s in v:
                if s["etiket"]:
                    out[s["etiket"]] = out.get(s["etiket"], 0) + 1
        return out

    @property
    def has_scores(self):
        return any(s["skor"] is not None for v in self.shapes.values() for s in v)


# =====================================================================
#  Okuma
# =====================================================================
def load(project, path, progress=None):
    """Dosya ya da klasörü okur, SegSource döner."""
    progress = progress or (lambda text: None)
    src = SegSource(project)
    path = Path(path)
    files = sorted(f for f in path.rglob("*") if f.is_file()) if path.is_dir() else [path]
    names_cache = {}
    for i, f in enumerate(files, start=1):
        if i % 20 == 0:
            progress(f"Okunuyor... {i}/{len(files)}")
        ext = f.suffix.lower()
        try:
            if ext == ".json":
                _read_json(src, f)
            elif ext == ".xml":
                _read_cvat(src, f)
            elif ext == ".txt" and not _is_names_file(f):
                _read_yolo(src, f, names_cache)
            elif ext in MASK_EXTS:
                _read_mask_file(src, f, single_file=not path.is_dir())
        except Exception as e:  # noqa: BLE001  (bozuk tek dosya bütün içe aktarmayı durdurmasın)
            src.warnings.append(f"{f.name} okunamadı: {e}")
    return src


# ---------- JSON ----------
def _read_json(src, f):
    with open(f, encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict) and "images" in data and "annotations" in data:
        _read_coco(src, data)
    elif isinstance(data, dict) and "shapes" in data:
        _read_labelme(src, f, data)
    elif isinstance(data, dict) and isinstance(data.get("image"), dict) and "annotations" in data:
        # SA-1B: {"image": {"file_name", "width", "height"}, "annotations": [...]}
        im = data["image"]
        ref = im.get("file_name") or f.stem
        _read_sam_list(src, ref, data["annotations"], (im.get("width"), im.get("height")))
    elif isinstance(data, list) and data and isinstance(data[0], dict) and "segmentation" in data[0]:
        _read_sam_list(src, f.stem, data, None)
    else:
        return
    src.files += 1


def _segmentation_rings(seg):
    """COCO segmentation alanı -> (halkalar, kaynak boyutu ya da None)."""
    if isinstance(seg, list):
        rings = [[[p[i], p[i + 1]] for i in range(0, len(p) - 1, 2)] for p in seg if len(p) >= 6]
        return rings, None
    if isinstance(seg, dict) and "counts" in seg:
        rows, w, h = S.rle_to_rows(seg)
        return S.rows_to_rings(rows), (w, h)
    return [], None


def _read_coco(src, data):
    src._fmt("COCO JSON")
    images = {im["id"]: im for im in data.get("images", [])}
    cats = {c["id"]: c.get("name") for c in data.get("categories", [])}
    for a in data.get("annotations", []):
        im = images.get(a.get("image_id"))
        if not im:
            continue
        name = src.resolve(im.get("file_name"))
        if name is None:
            src.orphan(im.get("file_name"))
            continue
        rings, rsize = _segmentation_rings(a.get("segmentation"))
        if not rings:
            src.skipped_boxes += 1
            continue
        size = rsize or (im.get("width"), im.get("height"))
        src.add(name, cats.get(a.get("category_id")), rings, size, _score(a))


def _read_sam_list(src, ref, anns, size):
    src._fmt("SAM maske JSON")
    name = src.resolve(ref)
    if name is None:
        src.orphan(ref)
        return
    for a in anns:
        rings, rsize = _segmentation_rings(a.get("segmentation"))
        src.add(name, a.get("label") or a.get("category_name") or a.get("prompt") or a.get("text"),
                rings, rsize or size, _score(a))


def _read_labelme(src, f, data):
    src._fmt("LabelMe JSON")
    ref = data.get("imagePath") or f.stem
    name = src.resolve(ref) or src.resolve(f.stem)
    if name is None:
        src.orphan(ref)
        return
    size = (data.get("imageWidth"), data.get("imageHeight"))
    groups = {}          # (etiket, group_id) -> halkalar (aynı grup tek nesne)
    scores = {}
    order = []
    for i, sh in enumerate(data.get("shapes", [])):
        kind = sh.get("shape_type") or "polygon"
        pts = sh.get("points") or []
        rings = []
        if kind == "polygon" and len(pts) >= 3:
            rings = [[[float(x), float(y)] for x, y in pts]]
        elif kind == "mask" and sh.get("mask") and len(pts) >= 1:
            rings = _labelme_mask(sh["mask"], pts[0])
        else:
            src.skipped_boxes += 1
            continue
        gid = sh.get("group_id")
        key = (sh.get("label"), gid) if gid is not None else (sh.get("label"), f"#{i}")
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].extend(rings)
        if _score(sh) is not None:
            scores[key] = max(scores.get(key, 0.0), _score(sh))
    for key in order:
        src.add(name, key[0], groups[key], size, scores.get(key))


def _score(d):
    """SAM / SAM2 / SAM3 / COCO sonuçlarındaki güven skoru (yoksa None)."""
    for k in ("score", "confidence", "conf", "predicted_iou"):
        v = d.get(k)
        if isinstance(v, (int, float)):
            return float(v)
    return None


def _labelme_mask(b64, origin):
    from PySide6.QtGui import QImage
    img = QImage.fromData(base64.b64decode(b64))
    res = S.image_objects(img)
    if not res:
        return []
    objects, _w, _h = res
    ox, oy = float(origin[0]), float(origin[1])
    rings = []
    for _v, rows in objects:
        rings += [[[x + ox, y + oy] for x, y in r] for r in S.rows_to_rings(rows)]
    return rings


# ---------- CVAT XML ----------
def _read_cvat(src, f):
    root = ET.parse(f).getroot()
    if root.tag != "annotations":
        return
    src._fmt("CVAT XML")
    src.files += 1
    for im in root.iter("image"):
        ref = im.get("name")
        polys = im.findall("polygon")
        masks = im.findall("mask")
        if not polys and not masks:
            continue
        name = src.resolve(ref)
        if name is None:
            src.orphan(ref)
            continue
        size = (_num(im.get("width")), _num(im.get("height")))
        for pg in polys:
            pts = [[float(v) for v in xy.split(",")] for xy in (pg.get("points") or "").split(";") if "," in xy]
            src.add(name, pg.get("label"), [pts], size)
        for m in masks:
            rings = _cvat_mask(m)
            src.add(name, m.get("label"), rings, size)


def _cvat_mask(m):
    """CVAT mask: rle="0'lar, 1'ler, ..." kutu içinde satır satır, left/top/width/height."""
    left, top = int(_num(m.get("left"))), int(_num(m.get("top")))
    w, h = int(_num(m.get("width"))), int(_num(m.get("height")))
    counts = [int(c) for c in (m.get("rle") or "").replace(" ", "").split(",") if c]
    buf = bytearray(w * h)
    pos, val = 0, 0
    for c in counts:
        if val and c > 0:
            buf[pos:pos + c] = b"\x01" * c
        pos += c
        val ^= 1
    rows = [bytes(buf[y * w:(y + 1) * w]) for y in range(h)]
    return [[[x + left, y + top] for x, y in r] for r in S.rows_to_rings(rows)]


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


# ---------- YOLO-seg ----------
def _is_names_file(f):
    n = f.name.lower()
    return n in ("classes.txt", "labels.txt", "readme.txt") or n.endswith(".names")


def _read_yolo(src, f, names_cache):
    lines = []
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if not parts:
            continue
        try:
            nums = [float(v) for v in parts]
        except ValueError:
            return                      # YOLO dosyası değil
        lines.append(nums)
    if not lines:
        return
    name = src.resolve(f.stem)
    src._fmt("YOLO-seg TXT")
    src.files += 1
    if name is None:
        src.orphan(f.stem)
        return
    names = _yolo_names(f.parent, names_cache)
    if names is None and "yolo_isim" not in names_cache:
        names_cache["yolo_isim"] = True
        src.warnings.append("YOLO sınıf adları (data.yaml / classes.txt) bulunamadı: "
                            "sınıf numaralarını aşağıdaki tablodan eşle.")
    w, h = src.size(name)
    for nums in lines:
        cid = int(nums[0])
        coords = nums[1:]
        score = None
        if len(coords) % 2 and len(coords) >= 7:
            score, coords = coords[-1], coords[:-1]     # save_conf: son sayı güven skoru
        if len(coords) < 6 or len(coords) % 2:
            src.skipped_boxes += 1      # 4 sayı: sadece kutu
            continue
        ring = [[coords[i] * w, coords[i + 1] * h] for i in range(0, len(coords), 2)]
        if names is not None:
            label = names[cid] if cid < len(names) else f"sınıf {cid}"
        else:
            label = f"sınıf {cid}"
        src.add(name, label, [ring], score=score)


def _yolo_names(folder, cache):
    """Etiket klasörünün kendisinde ya da 3 üst klasörde data.yaml / classes.txt arar."""
    key = str(folder)
    if key in cache:
        return cache[key]
    result = None
    d = folder
    for _ in range(4):
        for cand in sorted(d.glob("*.yaml")) + sorted(d.glob("*.yml")):
            result = _yaml_names(cand.read_text(encoding="utf-8", errors="replace"))
            if result:
                break
        if not result:
            for cand in [d / "classes.txt", d / "obj.names", *sorted(d.glob("*.names"))]:
                if cand.is_file():
                    result = [l.strip() for l in cand.read_text(encoding="utf-8").splitlines() if l.strip()]
                    break
        if result or d.parent == d:
            break
        d = d.parent
    cache[key] = result or None
    return cache[key]


def _yaml_names(text):
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^names\s*:\s*(.*)$", line)
        if not m:
            continue
        rest = m.group(1).split("#")[0].strip()
        if rest.startswith("["):
            return [v.strip().strip("'\"") for v in rest.strip("[]").split(",") if v.strip()]
        if rest.startswith("{"):
            items = [v.split(":", 1) for v in rest.strip("{}").split(",") if ":" in v]
            d = {int(k.strip()): v.strip().strip("'\"") for k, v in items}
            return [d[k] for k in sorted(d)]
        out = {}
        for j, nxt in enumerate(lines[i + 1:]):
            if nxt.strip() and not nxt.startswith((" ", "\t")):
                break
            s = nxt.strip()
            if s.startswith("- "):
                out[len(out)] = s[2:].strip().strip("'\"")
            elif ":" in s:
                k, v = s.split(":", 1)
                if k.strip().isdigit():
                    out[int(k.strip())] = v.strip().strip("'\"")
        if out:
            return [out[k] for k in sorted(out)]
    return None


# ---------- maske görselleri ----------
def _read_mask_file(src, f, single_file=False):
    try:
        if f.parent.resolve() == src.p.images_dir.resolve():
            return                      # projenin kendi fotoğrafları
    except OSError:
        pass
    parent = f.parent.name
    name = src.resolve(parent) if parent else None
    whole = False
    if name is None:
        name = src.resolve(f.stem)
        whole = name is not None
    if name is None:
        name = src.resolve_prefix(f.stem)
    if name is None:
        if single_file:
            src.orphan(f.name)
        return
    from PySide6.QtGui import QImage
    res = S.image_objects(QImage(str(f)))
    if res is None:
        return                          # renkli fotoğraf, maske değil
    objects, w, h = res
    src._fmt("Maske görseli")
    src.files += 1
    if whole:
        for _v, rows in objects:
            src.add(name, None, S.rows_to_rings(rows), (w, h))
    else:
        # tek nesnelik dosya: içindeki bütün renkler aynı nesne
        rings = []
        for _v, rows in objects:
            rings += S.rows_to_rings(rows)
        src.add(name, None, rings, (w, h))


# =====================================================================
#  Etiket adı -> sınıf / seçenek
# =====================================================================
class LabelResolver:
    """Dosyadaki etiket adını projedeki sınıfa çevirir.
    'corba' -> corba · 'corba_mercimek' (YOLO sınıf+seçenek adı) -> corba / mercimek ·
    'mercimek' (tek bir sınıfta geçen seçenek) -> corba / mercimek"""

    def __init__(self, project):
        self.map = {}
        option_hits = {}
        for c in project.classes:
            self.map[c["ad"].lower()] = (c["ad"], {})
            attrs = [a for a in c["attributeler"] if a["secenekler"]]
            for combo in itertools.product(*[a["secenekler"] for a in attrs]):
                if combo:
                    key = "_".join((c["ad"],) + combo).lower()
                    self.map.setdefault(key, (c["ad"], {a["ad"]: v for a, v in zip(attrs, combo)}))
            for a in attrs:
                for v in a["secenekler"]:
                    option_hits.setdefault(v.lower(), []).append((c["ad"], {a["ad"]: v}))
        for k, hits in option_hits.items():
            if len(hits) == 1:
                self.map.setdefault(k, hits[0])

    def resolve(self, label):
        if not label:
            return None
        hit = self.map.get(clean_name(label).lower())
        return (hit[0], dict(hit[1])) if hit else None


def targets(project):
    """Eşleme tablosunda seçilebilecek hedefler: [(yazı, (sınıf, {özellik: seçenek}))].
    Her sınıf tek başına ve seçeneklerinin her birleşimiyle (ör. corba › mercimek)."""
    out = []
    for c in project.classes:
        out.append((c["ad"], (c["ad"], {})))
        attrs = [a for a in c["attributeler"] if a["secenekler"]]
        if attrs:
            for combo in itertools.product(*[a["secenekler"] for a in attrs]):
                out.append((" › ".join((c["ad"],) + combo), (c["ad"], {a["ad"]: v for a, v in zip(attrs, combo)})))
    return out


def default_map(project, src):
    """Dosyadaki her etiket adı için önerilen hedef: projede tanınıyorsa o, yoksa None (atla)."""
    r = LabelResolver(project)
    return {label: r.resolve(label) for label in src.labels}


# =====================================================================
#  Plan ve uygulama
# =====================================================================
def _iou(a, b):
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def plan(project, src, match=True, overwrite=False, split=False, add_unmatched=True,
         label_map=None, default_target=None, min_score=None, iou_min=0.5):
    """Projeyi değiştirmeden ne olacağını hesaplar.

    match: kutuyla örtüşen (IoU >= iou_min) maske o etiketin poligonu olur (sınıf korunur;
           kutuda seçilmemiş seçenek varsa maskenin etiketinden doldurulur)
    overwrite: zaten poligonu olan etiketin poligonu değiştirilsin mi
    split: maskenin ayrık parçaları ayrı nesne sayılsın mı
    add_unmatched: hiçbir kutuyla örtüşmeyen maske yeni etiket olarak eklensin mi
    label_map: {dosyadaki etiket adı: hedef}; hedef (sınıf, {özellik: seçenek}), yeni sınıf için
               ("+", ad) ya da None (atla). Verilmezse default_map kullanılır.
    default_target: etiket adı olmayan (SAM) maskelerin hedefi (None: atla)
    min_score: bu güvenin altındaki maskeler atlanır (skoru olmayanlar her zaman alınır)"""
    if label_map is None:
        label_map = default_map(project, src)
    sam_project = project.has_sam3()
    res = {"kutular": {}, "eslesen": 0, "yeni": 0, "poligonlu": 0, "sinifsiz": 0, "eslesmeyen": 0,
           "dusuk_skor": 0, "yeni_siniflar": set()}

    def target_of(s):
        t = label_map.get(s["etiket"]) if s["etiket"] else default_target
        if t and t[0] == "+":
            cls = clean_name(t[1])
            if not cls:
                return None
            if not project.get_class(cls):
                res["yeni_siniflar"].add(cls)
            return cls, {}
        return t

    for name, shapes in src.shapes.items():
        if min_score is not None:
            low = [s for s in shapes if s.get("skor") is not None and s["skor"] < min_score]
            res["dusuk_skor"] += len(low)
            shapes = [s for s in shapes if not (s.get("skor") is not None and s["skor"] < min_score)]
        if split:
            shapes = [dict(s, poligonlar=[r]) for s in shapes for r in s["poligonlar"]]
        boxes = copy.deepcopy(project.get_boxes(name))
        changed = False
        used_s, used_b = set(), set()
        if match and boxes:
            pairs = []
            for si, s in enumerate(shapes):
                sb = S.bbox(s["poligonlar"])
                for bi, b in enumerate(boxes):
                    bb = (min(b["x1"], b["x2"]), min(b["y1"], b["y2"]), max(b["x1"], b["x2"]), max(b["y1"], b["y2"]))
                    v = _iou(sb, bb)
                    if v >= iou_min:
                        pairs.append((v, si, bi))
            for _v, si, bi in sorted(pairs, reverse=True):
                if si in used_s or bi in used_b:
                    continue
                used_s.add(si)
                used_b.add(bi)
                b = boxes[bi]
                if S.rings_of(b) and not overwrite:
                    res["poligonlu"] += 1
                    continue
                if sam_project and S.seg_of(b) is None:
                    b.pop("poligonlar", None)
                    b[S.SEG] = S.new_seg("yemek", [], source="ice_aktarim")
                S.set_rings(b, copy.deepcopy(shapes[si]["poligonlar"]))
                seg = S.seg_of(b)
                if seg is not None:
                    seg["kontrol_edildi"] = False
                t = target_of(shapes[si])
                if t and t[0] == b["sinif"]:                # kutuda boş kalan seçenekleri doldur
                    attrs = b.setdefault("attributeler", {})
                    for k, v in t[1].items():
                        if not attrs.get(k):
                            attrs[k] = v
                res["eslesen"] += 1
                changed = True
        for si, s in enumerate(shapes):
            if si in used_s:
                continue
            if not add_unmatched:
                res["eslesmeyen"] += 1
                continue
            lab = target_of(s)
            if lab is None:
                res["sinifsiz"] += 1
                continue
            nb = {"sinif": lab[0], "x1": 0, "y1": 0, "x2": 0, "y2": 0, "attributeler": lab[1],
                  "poligonlar": copy.deepcopy(s["poligonlar"])}
            S.apply_bbox(nb)
            if sam_project:
                nb[S.SEG] = S.new_seg("yemek", nb.pop("poligonlar"), source="ice_aktarim")
            boxes.append(nb)
            res["yeni"] += 1
            changed = True
        if changed:
            res["kutular"][name] = boxes
    return res


def apply(project, src, result):
    """plan() sonucunu projeye yazar. Değişen fotoğraf sayısını döner."""
    for cls in sorted(result["yeni_siniflar"]):
        project.add_class(cls)
    for name, boxes in result["kutular"].items():
        w, h = src.size(name)
        project.set_boxes(name, w, h, boxes)
    return len(result["kutular"])
