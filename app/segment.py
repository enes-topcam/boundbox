"""Segmentasyon yardımcıları: poligon geometrisi, maske -> poligon, COCO RLE çözme.

Etiketteki biçim (uygulamada çizilen):
    kutu["poligonlar"] = [[[x, y], [x, y], ...], ...]   # bir nesne birden çok parçadan oluşabilir
Kutunun x1, y1, x2, y2'si her zaman poligonun çevresindeki dikdörtgendir (apply_bbox).
SAM3 çıktısı ise kutu["segmentasyon"] içinde iki katman taşır (tabak / yemek), bkz. seg_of.

numpy / OpenCV kullanılmaz (exe küçük kalsın). Maskeler satır satır `bytes` olarak işlenir:
her bayt bir piksel, 1 = nesne, 0 = arka plan. Ağır işler (satır çevirme, koşu bulma)
bytes.translate / re gibi C'de çalışan işlemlerle yapılır.
"""
import math
import re

MIN_PART_AREA = 16        # bundan küçük maske parçaları (piksel²) gürültü sayılıp atılır
KEEP_RATIO = 0.02         # en büyük parçanın %2'sinden küçük parçalar da atılır

_RUN = re.compile(rb"\x01+")


# =====================================================================
#  Poligon geometrisi
# =====================================================================
SEG = "segmentasyon"
LAYERS = ("yemek", "tabak")
LAYER_NAMES = {"yemek": "Yemek", "tabak": "Tabak"}
TABAK_CLASS = "tabak"     # dışa aktarmada "ikisi" seçilince tabak maskelerinin sınıfı
SUSPECT_NAMES = {
    "elipse_uymuyor": "tabak elipse uymuyor",
    "yemek_bos": "yemek maskesi boş",
    "yemek_tabakla_ayni": "yemek tabakla aynı",
    "tabak_kucuk": "tabak küçük",
}


def seg_of(box):
    """SAM3 çıktısı (iki katmanlı) kutunun segmentasyon bilgisi ya da None.

    kutu["segmentasyon"] = {"tabak": halkalar, "yemek": halkalar, "kaynak": "sam3",
                            "kontrol_edildi": bool, "supheli": [neden, ...]}
    Bu kutularda x1..y2 tespit kutusudur, poligona göre değişmez."""
    s = box.get(SEG)
    return s if isinstance(s, dict) else None


def plate_status(box):
    """Tabak incelemesi. Eski tam kontrollerde kayıtlı tabak da onaylıdır."""
    seg = seg_of(box) or {}
    state = seg.get("tabak_durumu")
    if state == "yok":
        return "yok"
    if seg.get("tabak") and (state == "kontrol" or state is None and seg.get("kontrol_edildi")):
        return "kontrol"
    return "bekliyor"


def rings_of(box, layer=None):
    """Seçilen katmanın poligonları. Eski poligonlar yemek katmanına karşılık gelir."""
    s = seg_of(box)
    if s is not None:
        if layer == "tabak" and s.get("tabak_durumu") == "yok":
            return []
        return s.get(layer or "yemek") or []
    return [] if layer == "tabak" else box.get("poligonlar") or []


def plate_mask_missing(box):
    return not rings_of(box, "tabak") and plate_status(box) != "yok"


def set_rings(box, rings, layer=None):
    """Düzeltilen poligonu yazar. Sıradan kutuda x1..y2 poligona uyar; SAM3 kutusunda kutu yerinde kalır."""
    s = seg_of(box)
    if s is not None:
        if layer == "tabak":
            s["tabak_durumu"] = "bekliyor"
        elif "tabak_durumu" not in s and plate_status(box) == "kontrol":
            s["tabak_durumu"] = "kontrol"
        s[layer or "yemek"] = rings
    elif rings:
        box["poligonlar"] = rings
        apply_bbox(box)
    else:
        box.pop("poligonlar", None)
    return box


def new_seg(layer, rings, *, source="elle"):
    """Yeni segmentasyon kaydı oluşturur."""
    s = {"tabak": [], "yemek": [], "kaynak": source, "kontrol_edildi": False, "supheli": []}
    s[layer or "yemek"] = rings
    return s


def missing_poly(box, *, two_layers=False):
    """Projenin istediği poligonlardan biri eksik mi?"""
    if two_layers or seg_of(box) is not None:
        return not rings_of(box, "yemek") or plate_mask_missing(box)
    return not rings_of(box)


def suspects(box):
    """Kontrol edilmemiş SAM3 kutusunun şüphe nedenleri (okunur adlarıyla)."""
    s = seg_of(box)
    if s is None or s.get("kontrol_edildi"):
        return []
    return [SUSPECT_NAMES.get(r, str(r)) for r in s.get("supheli") or []]


def review_state(boxes):
    """Fotoğrafın SAM3 kontrol durumu: None (SAM3 kutusu yok), "kontrol", "supheli" ya da "bekliyor"."""
    segs = [seg_of(b) for b in boxes]
    segs = [s for s in segs if s is not None]
    if not segs:
        return None
    if all(s.get("kontrol_edildi") for s in segs):
        return "kontrol"
    if any(s.get("supheli") and not s.get("kontrol_edildi") for s in segs):
        return "supheli"
    return "bekliyor"


def export_box(box, layer):
    """Dışa aktarma için SAM3 kutusunu sıradan poligonlu kutuya çevirir (kopya).
    Seçilen katman boşsa kayıtlı kutuyu poligonsuz döndürür."""
    nb = {k: v for k, v in box.items() if k not in (SEG, "poligonlar")}
    rings = rings_of(box, layer)
    if rings:
        nb["poligonlar"] = rings
        apply_bbox(nb)
    return nb


def ring_signed_area(ring):
    s = 0.0
    n = len(ring)
    for i in range(n):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % n]
        s += x1 * y2 - x2 * y1
    return s / 2


def area(rings):
    return sum(abs(ring_signed_area(r)) for r in rings)


def bbox(rings):
    xs = [p[0] for r in rings for p in r]
    ys = [p[1] for r in rings for p in r]
    return min(xs), min(ys), max(xs), max(ys)


def smooth_arc(points, radius, inside):
    """Açık bir kenar parçasını, uçlarını ve fırça alanını koruyarak yumuşatır."""
    distances = [0.0]
    for a, b in zip(points, points[1:]):
        distances.append(distances[-1] + math.dist(a, b))
    length = distances[-1]
    if length < 0.01:
        return points
    # Noktalar eşit aralıklı olunca piksel basamakları ve seyrek noktalar aynı şekilde işlenir.
    steps = min(1024, max(2, math.ceil(length / max(0.6, radius / 5))))
    samples = [points[0]]
    edge = 1
    for i in range(1, steps):
        d = length * i / steps
        while distances[edge] < d:
            edge += 1
        a, b = points[edge - 1], points[edge]
        t = (d - distances[edge - 1]) / (distances[edge] - distances[edge - 1])
        samples.append((a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])))
    samples.append(points[-1])

    editable = [inside(point) for point in samples[1:-1]]
    for _ in range(5):
        smooth = [samples[0]]
        for a, b, c, selected in zip(samples, samples[1:], samples[2:], editable):
            point = ((a[0] + 2 * b[0] + c[0]) / 4, (a[1] + 2 * b[1] + c[1]) / 4)
            smooth.append(point if selected and inside(point) else b)
        smooth.append(samples[-1])
        samples = smooth
    return samples


def clean_rings(rings, w=None, h=None):
    """2 basamağa yuvarlar, (verildiyse) resmin içine kırpar, art arda aynı noktaları ve
    3'ten az noktalı halkaları atar."""
    out = []
    for r in rings:
        pts = []
        for x, y in r:
            if w is not None:
                x = min(max(float(x), 0.0), float(w))
                y = min(max(float(y), 0.0), float(h))
            p = [round(float(x), 2), round(float(y), 2)]
            if not pts or p != pts[-1]:
                pts.append(p)
        while len(pts) > 1 and pts[0] == pts[-1]:
            pts.pop()
        if len(pts) >= 3 and abs(ring_signed_area(pts)) > 0.5:
            out.append(pts)
    return out


def apply_bbox(box):
    """Poligonu olan kutunun x1..y2'sini poligona göre ayarlar."""
    rings = rings_of(box)
    if rings:
        x1, y1, x2, y2 = bbox(rings)
        box["x1"], box["y1"], box["x2"], box["y2"] = (round(v, 2) for v in (x1, y1, x2, y2))
    return box


def box_rect_ring(box):
    """Poligonu olmayan kutunun dikdörtgeni, 4 noktalı halka olarak."""
    x1, x2 = sorted((box["x1"], box["x2"]))
    y1, y2 = sorted((box["y1"], box["y2"]))
    return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]


def contains(rings, x, y):
    """Nokta poligonun (herhangi bir parçasının) içinde mi (ışın atma)."""
    for r in rings:
        inside = False
        n = len(r)
        j = n - 1
        for i in range(n):
            xi, yi = r[i]
            xj, yj = r[j]
            if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
                inside = not inside
            j = i
        if inside:
            return True
    return False


def project_on_segment(px, py, ax, ay, bx, by):
    """P noktasının AB doğru parçası üzerindeki en yakın noktası: (t, qx, qy, uzaklık²)."""
    dx, dy = bx - ax, by - ay
    L = dx * dx + dy * dy
    t = 0.0 if L == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L))
    qx, qy = ax + t * dx, ay + t * dy
    return t, qx, qy, (px - qx) ** 2 + (py - qy) ** 2


def _arc_length(ring, i, j):
    """Halkada i'den j'ye (ileri yönde) yolun uzunluğu."""
    n = len(ring)
    s = 0.0
    k = i
    while k != j:
        nk = (k + 1) % n
        s += math.dist(ring[k], ring[nk])
        k = nk
    return s


def replace_section(ring, start, end, path):
    """Halkanın bir bölümünü yeniden çizer.

    start, end: (kenar index'i k, (x, y)) — nokta k ile k+1 arasındaki kenarın üstünde.
    path: start ile end arasında çizilen ara noktalar.
    Halkanın start-end arasındaki iki yolundan kısa olanı path ile değiştirilir."""
    n = len(ring)
    (ks, ps), (ke, pe) = start, end
    # başlangıç ve bitişi halkaya nokta olarak ekle (aynı kenardaysa sırayı koru)
    pts = [list(p) for p in ring]
    marks = sorted([(ks, _seg_t(ring, ks, ps), "s", ps), (ke, _seg_t(ring, ke, pe), "e", pe)],
                   key=lambda m: (m[0], m[1]))
    new = []
    idx = {}
    mi = 0
    for k in range(n):
        new.append(pts[k])
        while mi < 2 and marks[mi][0] == k:
            idx[marks[mi][2]] = len(new)
            new.append([marks[mi][3][0], marks[mi][3][1]])
            mi += 1
    s, e = idx["s"], idx["e"]
    mid = [list(p) for p in path]          # çizilen ara noktalar, s'den e'ye doğru

    def walk(a, b):
        """Halkada a'dan b'ye ileri yönde noktalar (ikisi de dahil)."""
        pts, k = [], a
        while True:
            pts.append(new[k])
            if k == b:
                return pts
            k = (k + 1) % len(new)

    # A: ileri s -> e kısmı atılır; kalan e ... s, ardından yeni yol s -> e
    cand_a = walk(e, s) + mid
    # B: ileri e -> s kısmı atılır; kalan s ... e, ardından yeni yol e -> s (ters sıra)
    cand_b = walk(s, e) + mid[::-1]
    # kısa olan kısım değiştirilir (genelde düzeltilen yer küçük bir bölümdür)
    return cand_a if _arc_length(new, s, e) <= _arc_length(new, e, s) else cand_b


def _seg_t(ring, k, p):
    a, b = ring[k], ring[(k + 1) % len(ring)]
    return project_on_segment(p[0], p[1], a[0], a[1], b[0], b[1])[0]


def simplify(ring, eps):
    """Kapalı halkayı Douglas-Peucker ile sadeleştirir (eps: resim pikseli)."""
    n = len(ring)
    if n <= 4 or eps <= 0:
        return ring
    # birbirinden en uzak iki noktadan böl (0 ve ona en uzak nokta)
    far = max(range(n), key=lambda i: (ring[i][0] - ring[0][0]) ** 2 + (ring[i][1] - ring[0][1]) ** 2)
    if far == 0:
        return ring
    keep = [False] * n
    keep[0] = keep[far] = True
    eps2 = eps * eps
    stack = [(0, far), (far, n)]       # n: halkanın başına dönüş (index 0)
    while stack:
        a, b = stack.pop()
        if b - a < 2:
            continue
        ax, ay = ring[a]
        bx, by = ring[b % n]
        best, bi = -1.0, -1
        for i in range(a + 1, b):
            d = project_on_segment(ring[i][0], ring[i][1], ax, ay, bx, by)[3]
            if d > best:
                best, bi = d, i
        if best > eps2:
            keep[bi] = True
            stack.append((a, bi))
            stack.append((bi, b))
    out = [ring[i] for i in range(n) if keep[i]]
    return out if len(out) >= 3 else ring


def merge_rings(rings):
    """Çok parçalı poligonu tek halkaya çevirir (YOLO-seg satırı tek poligon alır).
    Parçalar en yakın noktalarından sıfır genişlikli bir köprüyle birleştirilir."""
    rings = [r for r in rings if len(r) >= 3]
    if not rings:
        return []
    out = [list(p) for p in rings[0]]
    for r in rings[1:]:
        best = None
        for i, p in enumerate(out):
            for j, q in enumerate(r):
                d = (p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2
                if best is None or d < best[0]:
                    best = (d, i, j)
        _, i, j = best
        part = [list(q) for q in r[j:] + r[:j + 1]]
        out = out[:i + 1] + part + out[i:]
    return out


def offset_rings(rings, dx, dy, w, h):
    """Kesilmiş fotoğraf için poligonu kaydırır ve yeni sınırlara kırpar."""
    return clean_rings([[[x + dx, y + dy] for x, y in r] for r in rings], w, h)


def scale_rings(rings, sx, sy):
    return [[[x * sx, y * sy] for x, y in r] for r in rings]


# =====================================================================
#  Maske -> poligon
# =====================================================================
def _diff(a, b):
    """a koşularında olup b'de olmayan aralıklar (ikisi de sıralı, kesişmeyen [s, e) listesi)."""
    out = []
    j = 0
    nb = len(b)
    for s, e in a:
        cur = s
        while j < nb and b[j][1] <= cur:
            j += 1
        k = j
        while k < nb and b[k][0] < e:
            bs, be = b[k]
            if bs > cur:
                out.append((cur, bs))
            cur = max(cur, be)
            if cur >= e:
                break
            k += 1
        if cur < e:
            out.append((cur, e))
    return out


def _right_first(d, options):
    """Köşede birden fazla çıkış varsa önce sağa dön (çapraz değen pikseller ayrı kalsın)."""
    dx, dy = d
    for want in ((-dy, dx), (dx, dy), (dy, -dx)):
        for o in options:
            if o[1] == want:
                return o
    return options[0]


def _sign(v):
    return (v > 0) - (v < 0)


def rows_to_rings(rows, eps=None, min_area=MIN_PART_AREA, keep_ratio=KEEP_RATIO):
    """Maske satırlarından (bytes, 1 = nesne) dış sınır poligonlarını çıkarır.

    Piksel kenarları boyunca sınır izlenir, delikler atlanır, küçük parçalar atılır,
    sonra her halka sadeleştirilir. Koordinatlar piksel köşeleridir (0..w, 0..h)."""
    out = {}

    def add(a, b):
        out.setdefault(a, []).append(b)

    prev = []
    for y in range(len(rows) + 1):
        cur = [m.span() for m in _RUN.finditer(rows[y])] if y < len(rows) else []
        for s, e in cur:                       # dikey kenarlar (iç taraf hep sağda kalacak yönde)
            add((s, y + 1), (s, y))
            add((e, y), (e, y + 1))
        for a, b in _diff(cur, prev):          # üst kenarlar: soldan sağa
            add((a, y), (b, y))
        for a, b in _diff(prev, cur):          # alt kenarlar: sağdan sola
            add((b, y), (a, y))
        prev = cur

    rings = []
    while out:
        start = next(iter(out))
        first = out[start].pop()
        if not out[start]:
            del out[start]
        ring = [start]
        prev_pt, cur_pt = start, first
        while True:
            d = (_sign(cur_pt[0] - prev_pt[0]), _sign(cur_pt[1] - prev_pt[1]))
            options = [(p, (_sign(p[0] - cur_pt[0]), _sign(p[1] - cur_pt[1]))) for p in out.get(cur_pt, [])]
            if cur_pt == start:
                options.append((first, (_sign(first[0] - start[0]), _sign(first[1] - start[1]))))
                choice = _right_first(d, options)
                if choice[0] == first:
                    break
            elif not options:
                break                           # olmamalı; bozuk veri olursa sonsuz döngüye girmesin
            else:
                choice = _right_first(d, options)
            nxt = choice[0]
            lst = out[cur_pt]
            lst.remove(nxt)
            if not lst:
                del out[cur_pt]
            ring.append(cur_pt)
            prev_pt, cur_pt = cur_pt, nxt
        ring = _drop_collinear(ring)
        if len(ring) >= 3:
            rings.append(ring)

    outer = [(ring_signed_area(r), r) for r in rings]
    outer = [(a, r) for a, r in outer if a > 0]           # pozitif: dış sınır, negatif: delik
    if not outer:
        return []
    biggest = max(a for a, _ in outer)
    limit = max(min_area, biggest * keep_ratio)
    result = []
    for a, r in sorted(outer, key=lambda t: -t[0]):
        if a < limit:
            continue
        if eps is None:
            per = sum(math.dist(r[i], r[(i + 1) % len(r)]) for i in range(len(r)))
            e = min(max(per * 0.0015, 1.0), 3.0)
        else:
            e = eps
        result.append([[float(x), float(y)] for x, y in simplify(r, e)])
    return result


def _drop_collinear(ring):
    n = len(ring)
    if n < 3:
        return ring
    out = []
    for i in range(n):
        a, b, c = ring[i - 1], ring[i], ring[(i + 1) % n]
        if (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0]) != 0:
            out.append(b)
    return out


# =====================================================================
#  COCO RLE
# =====================================================================
def _rle_counts_from_string(s):
    """pycocotools'un sıkıştırılmış RLE metnini sayı listesine çevirir."""
    counts = []
    p = 0
    n = len(s)
    while p < n:
        x = 0
        k = 0
        more = True
        while more:
            c = ord(s[p]) - 48
            x |= (c & 0x1F) << (5 * k)
            more = bool(c & 0x20)
            p += 1
            k += 1
            if not more and (c & 0x10):
                x |= -1 << (5 * k)
        if len(counts) > 2:
            x += counts[-2]
        counts.append(x)
    return counts


def rle_to_rows(rle):
    """COCO RLE ({"size": [h, w], "counts": metin ya da liste}) -> (satırlar, w, h)."""
    h, w = (int(v) for v in rle["size"])
    counts = rle["counts"]
    if isinstance(counts, bytes):
        counts = counts.decode("ascii")
    if isinstance(counts, str):
        counts = _rle_counts_from_string(counts)
    buf = bytearray(h * w)              # COCO maskesi sütun sütun (Fortran sırası)
    pos = 0
    val = 0
    for c in counts:
        c = int(c)
        if val and c > 0:
            buf[pos:pos + c] = b"\x01" * c
        pos += c
        val ^= 1
    return [bytes(buf[y::h]) for y in range(h)], w, h


# =====================================================================
#  Maske görseli -> nesneler
# =====================================================================
_IDENT = bytes(range(256))


def _table(fn):
    return bytes(1 if fn(v) else 0 for v in range(256))


def image_objects(img):
    """Maske görselindeki nesneler: [(değer, satırlar)], w, h.

    - İki renkli (siyah-beyaz) maske: tek nesne
    - Az sayıda gri ton / paletli PNG / az renkli RGB: her değer (renk) ayrı bir nesne,
      siyah (0) arka plan
    - Çok tonlu gri (kenarı yumuşatılmış): 128 eşiğiyle tek nesne
    - Saydam PNG: opak kısımlar tek nesne
    Maske gibi görünmüyorsa (ör. renkli fotoğraf) None döner."""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage

    if img.isNull():
        return None
    w, h = img.width(), img.height()
    F = QImage.Format
    fmt = img.format()

    if fmt == F.Format_Grayscale16:
        return _objects_16(img), w, h

    if img.hasAlphaChannel() and not img.allGray() and _has_transparency(img):
        img = img.convertToFormat(F.Format_Alpha8)
        rows = _rows8(img)
        table = _table(lambda v: v >= 128)
        return [(255, [r.translate(table) for r in rows])], w, h

    bg = 0
    if fmt in (F.Format_Grayscale8, F.Format_Mono, F.Format_MonoLSB) or (
            fmt != F.Format_Indexed8 and img.allGray()):
        img = img.convertToFormat(F.Format_Grayscale8)
        palette = False
    else:
        if fmt != F.Format_Indexed8:
            small = img.scaled(min(w, 256), min(h, 256), Qt.AspectRatioMode.IgnoreAspectRatio,
                               Qt.TransformationMode.FastTransformation).convertToFormat(F.Format_RGB32)
            sample = set()
            for y in range(small.height()):
                line = bytes(small.constScanLine(y))[:small.width() * 4]
                sample.update(memoryview(line).cast("I"))
                if len(sample) > 256:
                    return None                 # renkli fotoğraf, maske değil
            img = img.convertToFormat(F.Format_RGB32).convertToFormat(
                F.Format_Indexed8, Qt.ImageConversionFlag.ThresholdDither | Qt.ImageConversionFlag.AvoidDither)
        palette = True
        table = img.colorTable()
        black = [i for i, c in enumerate(table) if (c & 0xFFFFFF) == 0]
        bg = black[0] if black else None

    rows = _rows8(img)
    values = set()
    for r in rows:
        values.update(r)
    if palette and bg is None:
        # siyah yoksa en çok geçen renk arka plan
        counts = {v: sum(r.count(v) for r in rows) for v in values}
        bg = max(counts, key=counts.get)
    values.discard(bg)
    if not values:
        return [], w, h
    if not palette and len(values) > 63:
        # kenarı yumuşatılmış maskede pikseller ya koyu ya açıktır; ara tonlar çoksa gri fotoğraftır
        mid = _table(lambda v: 40 <= v <= 215)
        if sum(r.translate(mid).count(1) for r in rows) > 0.05 * w * h:
            return None
        table = _table(lambda v: v >= 128)
        return [(255, [r.translate(table) for r in rows])], w, h
    if not palette and len(values) == 1:
        table = _table(lambda v: v != bg)
        return [(next(iter(values)), [r.translate(table) for r in rows])], w, h
    objects = []
    for v in sorted(values):
        table = _table(lambda x, v=v: x == v)
        objects.append((v, [r.translate(table) for r in rows]))
    return objects, w, h


def _has_transparency(img):
    from PySide6.QtGui import QImage
    a = img.convertToFormat(QImage.Format.Format_Alpha8)
    for r in _rows8(a):
        if r.count(255) != len(r):
            return True
    return False


def _rows8(img):
    w = img.width()
    return [bytes(img.constScanLine(y))[:w] for y in range(img.height())]


def _objects_16(img):
    """16 bit gri maske: her değer ayrı nesne (0 arka plan)."""
    w = img.width()
    lo_rows, hi_rows, values = [], [], set()
    for y in range(img.height()):
        line = bytes(img.constScanLine(y))[:w * 2]
        values.update(memoryview(line).cast("H"))
        lo_rows.append(line[0::2])
        hi_rows.append(line[1::2])
    values.discard(0)
    objects = []
    for v in sorted(values):
        tl = _table(lambda x, v=v: x == (v & 0xFF))
        th = _table(lambda x, v=v: x == (v >> 8))
        rows = []
        for lo, hi in zip(lo_rows, hi_rows):
            a = int.from_bytes(lo.translate(tl), "little")
            b = int.from_bytes(hi.translate(th), "little")
            rows.append((a & b).to_bytes(w, "little"))
        objects.append((v, rows))
    return objects
