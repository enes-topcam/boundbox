import copy
import os
from bisect import bisect_left, bisect_right
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QSettings, QSize, Qt, QTimer
from PySide6.QtGui import QActionGroup, QCursor, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QAbstractSpinBox, QApplication, QButtonGroup, QComboBox, QFileDialog, QFrame, QHBoxLayout,
    QInputDialog, QKeySequenceEdit, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox,
    QPlainTextEdit, QProgressBar, QProgressDialog, QSizePolicy, QSplitter, QTextEdit, QToolButton,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from . import icons, panel, seg_import, shortcuts, theme, voice
from . import segment as S
from . import widgets as W
from .canvas import Canvas
from .dialogs import (DuplicateDialog, ExportDialog, LabelDialog, SegImportDialog, SettingsDialog, SetupDialog,
                      StatsDialog)
from .exporters import Exporter
from .image_list import ROLE_COUNT, ROLE_PATH, ImageList
from .imageutil import box_label, load_image, plate_label, plate_note
from .importers import merge_labels, read_cvat
from .project import IMAGE_EXTS, DuplicateFinder, Project
from .selection import KeySelector

FILTERS = ["Tüm fotoğraflar", "Etiketlenenler", "Etiket bekleyenler", "Poligonu eksik olanlar"]
# SAM3 çıktısı olan projelerde eklenir (index 4, 5, 6)
SAM_FILTERS = ["SAM3: şüpheliler", "SAM3: kontrol bekleyenler", "SAM3: kontrol edilenler"]
ROLE_KEY = Qt.ItemDataRole.UserRole + 1     # istatistik satırının altında fotoğraf listesi var: (sinif, attr, secenek)
ROLE_PHOTO = Qt.ItemDataRole.UserRole + 2   # istatistikte fotoğraf satırı: resim adı
UNSET = "(seçilmemiş)"


def _as_int(v):
    """Qt enum / bayrak -> int (PySide6 sürümleri arasında farklı tipler dönebiliyor)."""
    return v.value if hasattr(v, "value") else int(v)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Etiketleme")
        self.resize(1400, 850)
        self.setAcceptDrops(True)
        self.settings = QSettings("etiketleme", "etiketleme")
        self.project = None
        self.plate_mode = False
        self.images = []
        self.current = None          # aktif resim adı
        self.current_image = None    # QImage
        self.boxes = []              # aktif resmin kutuları
        self.undo_stack = []         # kutu değişikliği, fotoğraf silme veya toplu tabak onayı
        self.memory = {"attr": {}}   # menüde son seçilenler: {"sinif", "attr": {sinif: {attr: deger}}}
        self.sel = None              # tuşla seçim (KeySelector)
        self.key_objects = []        # oluşturulan QShortcut'lar
        self.browse = None           # etikete göre gezinme: (sinif, attr, secenek) — A/D sadece onlarda gezer
        self.stats_open = set()      # istatistikte fotoğraf listesi açık olan satırlar
        self.zoom_key = None         # yakın bakış: (sinif, attr, secenek) — fotoğrafta sadece o etiketin yeri
        self.stats_closed = set()    # istatistikte kapatılmış sınıf kartları

        # ---------- sesle seçim ----------
        self.voice_missing = voice.missing_packages()
        self.voice = None if self.voice_missing else voice.VoiceEngine()
        self.voice_matcher = None
        self.voice_state = "kapali"
        self.voice_speaking = False
        self.voice_mode = self.settings.value("ses/mod", "baskonus")
        self.ptt_key = ""
        self.ptt_held = False
        self.downloader = None
        self.dl_dialog = None
        self.last_heard = ""         # sesle seçimde en son duyulan (öğretmek için)
        if self.voice:
            self.voice.stateChanged.connect(self._on_voice_state)
            self.voice.error.connect(self._on_voice_error)
            self.voice.speaking.connect(self._on_voice_speaking)
            self.voice.partial.connect(self._on_voice_partial)
            self.voice.heard.connect(self._on_voice_heard)
            QApplication.instance().installEventFilter(self)

        self._build_ui()
        self._build_toolbar()
        self.apply_shortcuts()

        last = self.settings.value("last_project", "")
        if last and Project.is_project(last):
            self.open_project(last)
        else:
            self._update_enabled()
        if self.voice and self.settings.value("ses/acik", False, type=bool):
            self._voice_start(ask=False)

    # =================================================================
    #  Arayüz
    # =================================================================
    def _build_ui(self):
        # ---------- sol: fotoğraf listesi ----------
        left = QWidget()
        left.setProperty("surface", "panel")
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(0)
        head = QHBoxLayout()
        head.setContentsMargins(12, 10, 12, 6)
        head.addWidget(W.label("Fotoğraflar", "panelTitle"))
        head.addStretch()
        self.photo_count = W.label("", "count")
        head.addWidget(self.photo_count)
        ll.addLayout(head)
        self.filter = QComboBox()
        self.filter.setProperty("filter", True)
        self.filter.addItems(FILTERS)
        self.filter.setToolTip("Fotoğraf filtresi")
        self.filter.currentIndexChanged.connect(lambda _: self.refresh_image_list())
        frow = QHBoxLayout()
        frow.setContentsMargins(10, 0, 10, 6)
        frow.addWidget(self.filter)
        ll.addLayout(frow)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Fotoğraf ara (ad)")
        self.search.setClearButtonEnabled(True)
        self.search.setToolTip("Adın bir kısmını ya da tamamını yaz / yapıştır. Enter: ilk sonucu aç, "
                               "Esc: aramayı temizle.")
        self.search_icon = self.search.addAction(icons.icon("search", theme.c("dim")),
                                                 QLineEdit.ActionPosition.LeadingPosition)
        self.search.textChanged.connect(lambda _: self.refresh_image_list())
        self.search.returnPressed.connect(self._search_enter)
        self.search.installEventFilter(self)
        srow = QHBoxLayout()
        srow.setContentsMargins(10, 0, 10, 6)
        srow.addWidget(self.search)
        ll.addLayout(srow)
        self.image_list = ImageList()
        self.image_list.emptyClicked.connect(self.on_empty_list_click)
        self.image_list.filesDropped.connect(self.handle_drop)
        self.image_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.image_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.image_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.image_list.customContextMenuRequested.connect(self.on_image_menu)
        self.image_list.currentItemChanged.connect(self._on_image_selected)
        # en son soldaki listeye tıklandıysa Del fotoğrafı siler, yoksa kutuyu
        self.list_active = False
        self.image_list.itemPressed.connect(self._on_list_pressed)
        ll.addWidget(self.image_list, 1)
        foot = QFrame()
        foot.setProperty("strip", "foot")
        fl = QVBoxLayout(foot)
        fl.setContentsMargins(12, 10, 12, 12)
        fl.setSpacing(7)
        prow = QHBoxLayout()
        self.progress_title = W.label("Etiketlenen", "small")
        prow.addWidget(self.progress_title)
        prow.addStretch()
        self.progress_label = W.label("", "strong")
        prow.addWidget(self.progress_label)
        fl.addLayout(prow)
        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(False)
        fl.addWidget(self.progress_bar)
        self.progress_remaining = W.label("", "small")
        self.progress_remaining.hide()
        fl.addWidget(self.progress_remaining)
        ll.addWidget(foot)

        # ---------- orta: gezinme + çizim satırı + tuval ----------
        self.canvas = Canvas(lambda c: self.project.color(c) if self.project else "#fff")
        self.canvas.boxDrawn.connect(self.on_box_drawn)
        self.canvas.boxRightClicked.connect(self.on_box_menu)
        self.canvas.boxResized.connect(self.on_box_resized)
        self.canvas.polygonDrawn.connect(self.on_polygon_drawn)
        self.canvas.polygonChanged.connect(self.on_polygon_changed)
        self.canvas.toolChanged.connect(self._on_tool_changed)
        self.canvas.layerChanged.connect(self._on_layer_changed)
        self.canvas.selectRequested.connect(lambda i: self.box_list.setCurrentRow(i))
        self.canvas.pressed.connect(lambda: setattr(self, "list_active", False))
        self.canvas.hint.connect(lambda t: self.hint_label.setText(t))
        self.canvas.emptyAction.connect(self.on_empty_list_click)

        nav = QFrame()
        nav.setProperty("strip", "nav")
        top = QHBoxLayout(nav)
        top.setContentsMargins(10, 6, 10, 6)
        top.setSpacing(6)
        self.btn_prev = W.tool_button(icon="chevron-left", tip="Önceki fotoğraf", slot=lambda: self.step(-1),
                                      outline=True, square=True)
        self.btn_next = W.tool_button(icon="chevron-right", tip="Sonraki fotoğraf", slot=lambda: self.step(1),
                                      outline=True, square=True)
        self.title_label = W.label("", "strong")
        self.title_label.setMinimumWidth(60)
        self.btn_copy_name = W.tool_button(icon="copy", tip="Fotoğrafın adını kopyala", slot=self.copy_name,
                                           role="dim", square=True)
        self.pos_label = W.label("", "count")
        self.btn_browse = W.tool_button("", icon="x", tip="Etiket filtresini kapat (tüm fotoğraflarda gezin)",
                                        slot=self.end_browse, role="accent_ink")
        self.btn_browse.setProperty("chip", "filter")
        self.btn_browse.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.btn_browse.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.btn_browse.setIconSize(QSize(13, 13))
        self.btn_browse.hide()
        self.btn_fit = W.tool_button(icon="maximize", tip="Fotoğrafı sığdır", slot=self.canvas.fit, square=True)
        self.btn_del_img = W.tool_button(icon="trash-2", tip="Fotoğrafı sil", slot=self.delete_images, square=True)
        top.addWidget(self.btn_prev)
        top.addWidget(self.btn_next)
        top.addSpacing(4)
        top.addWidget(self.title_label)
        top.addWidget(self.btn_copy_name)
        top.addWidget(self.pos_label)
        top.addSpacing(6)
        self.review_btn = W.tool_button("", icon="circle", slot=lambda: self.project and self.toggle_review())
        self.review_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.review_btn.setIconSize(QSize(14, 14))
        self.review_btn.hide()
        top.addWidget(self.review_btn)
        self.no_plate_btn = W.tool_button("Tabak yok", icon="x", slot=self._toggle_no_plate)
        self.no_plate_btn.hide()
        top.addWidget(self.no_plate_btn)
        top.addWidget(self.btn_browse)
        top.addStretch(1)
        top.addWidget(self.btn_fit)
        top.addWidget(self.btn_del_img)

        draw = QFrame()
        draw.setProperty("strip", "draw")
        dl = QHBoxLayout(draw)
        dl.setContentsMargins(10, 6, 10, 6)
        dl.setSpacing(8)
        mode = W.tool_button("Kutu çiz", icon="square-dashed", slot=lambda: self.canvas.cycle_tool())
        mode.setProperty("chip", "info")
        mode.setIconSize(QSize(15, 15))
        self.tool_btn = mode
        self.seg_project = False
        self.ellipse_brush_btn = W.tool_button("Eliptik düzeltme", icon="circle",
                                             tip="Fırçanın geçtiği tabak kenarını yumuşak bir kavise dönüştürür.")
        self.ellipse_brush_btn.setProperty("chip", "info")
        self.ellipse_brush_btn.setCheckable(True)
        self.ellipse_brush_btn.toggled.connect(self.canvas.set_elliptic_brush)
        self._on_tool_changed("kutu")
        self.pill = QFrame()
        self.pill.setProperty("pill", "empty")
        pl = QHBoxLayout(self.pill)
        pl.setContentsMargins(7, 3, 8, 3)
        pl.setSpacing(6)
        self.pill_dot = W.dot_label("#888888", 8)
        self.pill_text = QLabel()
        pl.addWidget(self.pill_dot)
        pl.addWidget(self.pill_text)
        self.btn_clear_sel = W.tool_button(icon="x", tip="Aktif etiketi sıfırla",
                                           slot=lambda: self.project and self.clear_selection(), role="dim")
        self.btn_clear_sel.setFixedSize(24, 24)
        self.btn_clear_sel.setIconSize(QSize(14, 14))
        self.options_label = W.label("", "small")
        self.hint_label = W.label("", "small")
        dl.addWidget(mode)
        dl.addWidget(self.ellipse_brush_btn)
        self.point_mask_btn = W.tool_button("Noktayla maskele", icon="pentagon", slot=self._start_point_mask,
                                            tip="Cismin içine tıkla. Shift+tık dışarıda kalacak yeri işaretler.")
        self.point_mask_btn.setProperty("chip", "info")
        self.point_mask_btn.setEnabled(False)
        dl.addWidget(self.point_mask_btn)
        self.layer_buttons = {}
        layer_group = QButtonGroup(self)
        for layer in S.LAYERS:
            button = W.tool_button(S.LAYER_NAMES[layer], icon="circle", role=theme.SAM3_LAYER_COLORS[layer])
            button.setProperty("chip", "info")
            button.setIconSize(QSize(15, 15))
            button.setCheckable(True)
            button.setChecked(layer == self.canvas.layer)
            button.clicked.connect(lambda checked, layer=layer: self.canvas.set_layer(layer))
            layer_group.addButton(button)
            self.layer_buttons[layer] = button
            button.hide()
            dl.addWidget(button)
        self.reference_btn = W.tool_button("Kutular", icon="square-dashed",
                                          tip="Referans kutularını göster veya gizle")
        self.reference_btn.setProperty("chip", "info")
        self.reference_btn.setCheckable(True)
        self.reference_btn.toggled.connect(self.canvas.set_reference_boxes_visible)
        self.reference_btn.hide()
        dl.addWidget(self.reference_btn)
        self.plate_mode_btn = W.tool_button("Tabak sırası", icon="list-tree",
                                          tip="Tabak maskelerini etiket etiket incele")
        self.plate_mode_btn.setProperty("chip", "info")
        self.plate_mode_btn.setCheckable(True)
        self.plate_mode_btn.toggled.connect(self._toggle_plate_mode)
        self.plate_mode_btn.hide()
        dl.addWidget(self.plate_mode_btn)
        dl.addWidget(self.pill)
        dl.addWidget(self.btn_clear_sel)
        dl.addWidget(self.options_label)
        dl.addWidget(self.hint_label)
        dl.addStretch()

        center = QWidget()
        cl = QVBoxLayout(center)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(0)
        cl.addWidget(nav)
        cl.addWidget(draw)
        cl.addWidget(self.canvas, 1)

        # ---------- sağ: kutular + istatistik ----------
        right = panel.Panel()
        right.setProperty("surface", "panel")
        self.right_panel = right
        self.panel_compact = False
        self._want_scroll = False
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.setInterval(0)
        self._fit_timer.timeout.connect(self._fit_panel)
        right.resized.connect(self._fit_timer.start)
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(0)
        # ---------- Bu fotoğraftaki etiketler ----------
        def section_head(icon_name, title, right=None, margins=(12, 12, 12, 8)):
            row = QHBoxLayout()
            row.setContentsMargins(*margins)
            row.setSpacing(7)
            ic = QLabel()
            ic.setFixedSize(16, 16)
            self.panel_icons.append((ic, icon_name))
            row.addWidget(ic)
            row.addWidget(title)
            row.addStretch()
            if right is not None:
                row.addWidget(right)
            return row

        self.panel_icons = []
        self.box_count = W.label("", "countPill")
        self.box_count.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.box_panel_title = W.label("Bu fotoğraftaki etiketler", "panelTitle")
        rl.addLayout(section_head("tags", self.box_panel_title, self.box_count))
        self.box_list = QListWidget()
        self.box_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.box_list.setMouseTracking(True)
        self.box_list.setStyleSheet("QListView { margin: 0 8px; background: transparent; }"
                                    "QListView::item, QListView::item:hover, QListView::item:selected "
                                    "{ background: transparent; border: 0; padding: 0; margin: 0; }")
        self.box_list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.box_list.setItemDelegate(panel.BoxDelegate(
            self.box_list, on_edit=self._edit_box_row, on_delete=self._delete_box_row,
            color_fn=lambda c: self.project.color(c) if self.project else "#888888"))
        self.box_list.currentRowChanged.connect(self.canvas.set_selected)
        self.box_list.currentRowChanged.connect(lambda row: self.point_mask_btn.setEnabled(0 <= row < len(self.boxes)))
        self.box_list.currentRowChanged.connect(lambda _: self._update_box_buttons())
        self.box_list.currentRowChanged.connect(lambda _: self.plate_mode and self._update_review())
        self.box_list.itemPressed.connect(lambda _: setattr(self, "list_active", False))
        self.box_list.itemDoubleClicked.connect(lambda _: self.edit_box(self.box_list.currentRow()))
        self.box_empty = W.label("Bu fotoğrafta henüz etiket yok.", "muted", wrap=True)
        self.box_empty.setContentsMargins(12, 2, 12, 6)
        self.box_empty.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        rl.addWidget(self.box_list)
        rl.addWidget(self.box_empty)
        rl.addSpacing(10)
        rl.addWidget(W.hline())

        self.plate_panel = QWidget()
        plate_layout = QVBoxLayout(self.plate_panel)
        plate_layout.setContentsMargins(12, 10, 12, 0)
        self.plate_summary = W.label("", "small", wrap=True)
        plate_layout.addWidget(self.plate_summary)
        self.approve_through_btn = W.tool_button(
            "Buraya kadar onayla", icon="circle-check", outline=True, slot=self._approve_plates_through,
            tip="Açık listedeki ilk fotoğraftan seçili etikete kadar hazır tabak maskelerini onayla. "
                "Maskesi eksik olanlar bekler.")
        plate_layout.addWidget(self.approve_through_btn, alignment=Qt.AlignmentFlag.AlignLeft)
        plate_layout.addStretch()
        rl.addWidget(self.plate_panel, 2)
        self.plate_panel.hide()

        # ---------- Proje istatistikleri ----------
        self.food_stats = QWidget()
        stats_layout = QVBoxLayout(self.food_stats)
        stats_layout.setContentsMargins(0, 0, 0, 0)
        stats_layout.setSpacing(0)
        rl.addWidget(self.food_stats, 2)
        stats_help = W.tool_button(icon="info", role="dim", square=True)
        stats_help.setToolTip("Satıra tıkla: aktif etiket yap.\n"
                              "Yemeğin solundaki oka tıkla: o etiketli fotoğraflar (A / D sadece onlarda gezer).\n"
                              "Sınıfın sağındaki ok: kartı aç / kapat.\n\n"
                              "Etiket: çizilen her işaretleme. Fotoğraf: o etiketin geçtiği farklı fotoğraf sayısı\n"
                              "(bir fotoğrafta 3 mercimek varsa 3 etiket, 1 fotoğraf).")
        stats_help.setCursor(Qt.CursorShape.WhatsThisCursor)
        stats_layout.addLayout(section_head("chart-column", W.label("Proje istatistikleri", "panelTitle"),
                                            stats_help, (12, 12, 8, 8)))
        cards = QHBoxLayout()
        cards.setContentsMargins(10, 0, 10, 0)
        cards.setSpacing(8)
        self.card_boxes = panel.SummaryCard("tags", "Toplam etiket", "Fotoğraflardaki bütün işaretlemeler", short="etiket")
        self.card_photos = panel.SummaryCard("image", "Etiketli fotoğraf",
                                             "En az bir etiketi olan fotoğraflar (her fotoğraf bir kez sayılır)",
                                             short="fotoğraf")
        cards.addWidget(self.card_boxes, 1)
        cards.addWidget(self.card_photos, 1)
        stats_layout.addLayout(cards)
        self.stats_summary = W.label("", "small", wrap=True)
        self.stats_summary.setContentsMargins(13, 6, 12, 2)
        stats_layout.addWidget(self.stats_summary)
        self.stats_tree = QTreeWidget()
        self.stats_tree.setHeaderHidden(True)
        self.stats_tree.setColumnCount(1)
        self.stats_tree.setIndentation(0)
        self.stats_tree.setRootIsDecorated(False)
        self.stats_tree.setExpandsOnDoubleClick(False)
        self.stats_tree.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.stats_tree.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.stats_tree.setMouseTracking(True)
        self.stats_tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.stats_tree.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.stats_delegate = panel.StatsDelegate(self.stats_tree)
        self.stats_tree.setItemDelegate(self.stats_delegate)
        self.stats_tree.setStyleSheet("QTreeView { margin: 0 6px 6px 6px; background: transparent; }"
                                      "QTreeView::item, QTreeView::item:hover { background: transparent; "
                                      "padding: 0; }")
        self.stats_tree.itemClicked.connect(self._on_stats_clicked)
        self.stats_tree.itemExpanded.connect(self._on_stats_expanded)
        self.stats_tree.itemCollapsed.connect(self._on_stats_collapsed)
        # açık fotoğraf listesinde aşağı inince seçenek satırı (yakın bakış kutucuğuyla) üstte kalsın
        self.stats_sticky = panel.StickyRow(self.stats_tree, self.stats_delegate)
        self.stats_sticky.clicked.connect(self._on_sticky_clicked)
        self._sticky_item = None
        self._sticky_timer = QTimer(self)
        self._sticky_timer.setSingleShot(True)
        self._sticky_timer.setInterval(0)
        self._sticky_timer.timeout.connect(self._update_sticky)
        # kaydırırken hemen (aynı karede) güncellensin, yoksa satır bir an kaybolup sonra gelir
        self.stats_tree.verticalScrollBar().valueChanged.connect(self._update_sticky)
        stats_layout.addWidget(self.stats_tree, 2)
        self._refresh_panel_icons()

        split = QSplitter()
        split.setHandleWidth(1)
        split.setChildrenCollapsible(False)
        split.addWidget(left)
        split.addWidget(center)
        split.addWidget(right)
        left.setMinimumWidth(190)
        right.setMinimumWidth(260)
        split.setSizes([232, 840, 340])
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setStretchFactor(2, 0)
        self.setCentralWidget(split)

        # ---------- alt durum çubuğu ----------
        sb = self.statusBar()
        sb.setSizeGripEnabled(False)
        self.status_default = QLabel("İki tıkla kutu çiz")
        self.status_default.setContentsMargins(6, 0, 0, 0)
        sb.addWidget(self.status_default, 1)
        self.status_keys = QWidget()
        self.status_keys_lay = QHBoxLayout(self.status_keys)
        self.status_keys_lay.setContentsMargins(0, 0, 8, 0)
        self.status_keys_lay.setSpacing(4)
        sb.addPermanentWidget(self.status_keys)
        self.save_label = QLabel()
        self.save_label.setContentsMargins(0, 0, 8, 0)
        sb.addPermanentWidget(self.save_label)
        self._set_save_state(True)
        theme.notifier().changed.connect(self._on_theme_changed)

    def _set_save_state(self, ok, err=""):
        self.save_ok = ok
        self.save_label.setProperty("role", "saved" if ok else "saveError")
        self.save_label.setText("✓ Otomatik kayıt" if ok else "⚠ Kayıt başarısız")
        self.save_label.setToolTip("Her değişiklik anında diske yazılır." if ok
                                   else f"Son değişiklik diske yazılamadı:\n{err}\n\n"
                                        "Klasöre erişimi / disk alanını kontrol edip işlemi tekrarlayın.")
        theme.repolish(self.save_label)

    def _update_status_keys(self, g):
        lay = self.status_keys_lay
        while lay.count():
            w = lay.takeAt(0).widget()
            if w:
                w.deleteLater()
        groups = [([g["onceki"], g["sonraki"]], "Gezin"), ([g["sigdir"]], "Sığdır"), ([g["geri_al"]], "Geri al")]
        for keys, text in groups:
            keys = [k for k in keys if k]
            if not keys:
                continue
            for k in keys:
                lay.addWidget(W.kbd(k))
            lay.addWidget(QLabel(text))
            lay.addSpacing(6)

    def _on_theme_changed(self):
        self._show_theme(self.settings.value("tema", "sistem"))
        self._update_active_label()
        self._refresh_panel_icons()
        self.stats_tree.viewport().update()
        self.box_list.viewport().update()

    def _refresh_panel_icons(self):
        self.search_icon.setIcon(icons.icon("search", theme.c("dim")))
        for lb, name in self.panel_icons:
            lb.setPixmap(icons.icon(name, theme.c("dim")).pixmap(16, 16))
        self.card_boxes.refresh_icon()
        self.card_photos.refresh_icon()

    def _build_toolbar(self):
        tb = self.addToolBar("Araçlar")
        tb.setMovable(False)
        tb.setFloatable(False)
        tb.toggleViewAction().setEnabled(False)
        tb.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        tb.setIconSize(QSize(17, 17))

        # ---------- proje ----------
        self.project_btn = QToolButton()
        self.project_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.project_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.project_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        pl = QHBoxLayout(self.project_btn)
        pl.setContentsMargins(8, 2, 8, 2)
        pl.setSpacing(8)
        self.project_icon = QLabel()
        texts = QVBoxLayout()
        texts.setSpacing(0)
        self.project_name = W.label("", "strong")
        self.project_sub = W.label("", "small")
        texts.addWidget(self.project_name)
        texts.addWidget(self.project_sub)
        self.project_chev = QLabel()
        pl.addWidget(self.project_icon)
        pl.addLayout(texts)
        pl.addWidget(self.project_chev)
        for w in (self.project_icon, self.project_name, self.project_sub, self.project_chev):
            w.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        pm = QMenu(self.project_btn)
        a = pm.addAction("Proje aç / oluştur…", self.choose_project)
        W.set_icon(a, "folder-open")
        pm.addSeparator()
        self.a_refresh = pm.addAction("Yenile", self.reload_project)
        W.set_icon(self.a_refresh, "refresh-cw")
        self.a_open_dir = pm.addAction("Klasörü göster", self.show_folder)
        W.set_icon(self.a_open_dir, "folder-open")
        self.project_btn.setMenu(pm)
        tb.addWidget(self.project_btn)
        tb.addSeparator()

        # ---------- fotoğraf / sınıf / içe aktar ----------
        self.btn_add = W.tool_button("Fotoğraf ekle", icon="image-plus", tip="Fotoğraf ekle (dosya seç)",
                                     slot=self.add_images, outline=True)
        self.btn_add.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.btn_add.setProperty("split", True)
        am = QMenu(self.btn_add)
        a = am.addAction("Dosya seç…", self.add_images)
        W.set_icon(a, "image-plus")
        a = am.addAction("Klasörden ekle…", self.add_image_folder)
        W.set_icon(a, "folder-plus")
        self.btn_add.setMenu(am)
        self.btn_setup = W.tool_button("Sınıflar", icon="tags", tip="Sınıfları düzenle", slot=self.open_setup)
        self.btn_import = W.tool_button("İçe aktar", icon="upload", tip="İçe aktar",
                                        slot=lambda: self.import_cvat())
        self.btn_import.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        im = QMenu(self.btn_import)
        a = im.addAction("CVAT XML (kutular)…", lambda: self.import_cvat())
        W.set_icon(a, "upload")
        im.addSeparator()
        a = im.addAction("Segmentasyon / SAM çıktısı · dosya…", lambda: self.import_segmentation(folder=False))
        W.set_icon(a, "pentagon")
        a = im.addAction("Segmentasyon / SAM çıktısı · klasör…", lambda: self.import_segmentation(folder=True))
        W.set_icon(a, "folder-open")
        self.btn_import.setMenu(im)
        for b in (self.btn_add, self.btn_setup, self.btn_import):
            tb.addWidget(b)

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        tb.addWidget(spacer)

        # ---------- mikrofon / tema / ayarlar / dışa aktar ----------
        self.mic_btn = W.tool_button("Kapalı", icon="mic-off", slot=self.toggle_voice, role="dim")
        self.mic_btn.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.mic_btn.setProperty("split", True)
        mic_menu = QMenu(self.mic_btn)
        mic_menu.aboutToShow.connect(lambda: self._fill_mic_menu(mic_menu))
        self.mic_btn.setMenu(mic_menu)
        tb.addWidget(self.mic_btn)

        current = self.settings.value("tema", "sistem")
        self.theme_btn = W.tool_button(icon="monitor", square=True)
        self.theme_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(self.theme_btn)
        group = QActionGroup(self)
        for key, icon_name, name in theme.MODES:
            a = menu.addAction(name)
            W.set_icon(a, icon_name)
            a.setCheckable(True)
            a.setChecked(key == current)
            a.triggered.connect(lambda _=False, k=key: self.set_theme(k))
            group.addAction(a)
        self.theme_btn.setMenu(menu)
        tb.addWidget(self.theme_btn)

        self.btn_stats = W.tool_button("İstatistik", icon="chart-column", tip="İstatistik",
                                       slot=self.open_stats)
        tb.addWidget(self.btn_stats)
        self.btn_settings = W.tool_button(icon="settings", tip="Ayarlar", slot=lambda: self.open_settings(),
                                          square=True)
        tb.addWidget(self.btn_settings)
        self.btn_export = W.tool_button("Dışa aktar", icon="download", tip="Dışa aktar", slot=self.export,
                                        primary=True)
        tb.addWidget(self.btn_export)
        self._show_theme(current)

    def _update_project_button(self):
        self.project_icon.setPixmap(icons.icon("folder-open", theme.c("accent_ink")).pixmap(18, 18))
        self.project_chev.setPixmap(icons.icon("chevron-down", theme.c("dim")).pixmap(14, 14))
        if self.project:
            self.project_name.setText(self.project.name)
            parent = self.project.root.parent
            self.project_sub.setText(parent.name or str(parent))
            self.project_btn.setToolTip(f"{self.project.root}\n\nProje aç / oluştur, yenile, klasörü göster")
        else:
            self.project_name.setText("Proje aç")
            self.project_sub.setText("klasör seçilmedi")
            self.project_btn.setToolTip("Proje klasörü aç / oluştur")
        fm_name = self.project_name.fontMetrics()
        fm_sub = self.project_sub.fontMetrics()
        text_w = max(fm_name.horizontalAdvance(self.project_name.text()) + 8,
                     fm_sub.horizontalAdvance(self.project_sub.text()) + 8)
        self.project_btn.setFixedWidth(min(text_w, 260) + 18 + 14 + 16 + 16)
        self.project_btn.setMinimumHeight(38)

    def _show_theme(self, key):
        _, icon_name, name = next((m for m in theme.MODES if m[0] == key), theme.MODES[0])
        W.set_icon(self.theme_btn, icon_name)
        self.theme_btn.setToolTip(f"Tema: {name}  (değiştirmek için tıklayın)")
        self._update_project_button()

    def set_theme(self, key):
        self.settings.setValue("tema", key)
        theme.apply(key)

    def _update_enabled(self):
        on = self.project is not None
        for w in (self.btn_setup, self.btn_add, self.a_refresh, self.btn_import, self.btn_export, self.btn_stats,
                  self.a_open_dir, self.btn_settings, self.btn_fit, self.btn_del_img,
                  self.btn_prev, self.btn_next, self.mic_btn, self.search, self.btn_copy_name):
            w.setEnabled(on)
        self._update_project_button()
        if not on:
            self.title_label.setText("Proje açık değil")
            self.pos_label.setText("")
            self.photo_count.setText("")
            self.progress_label.setText("–")
            self.progress_bar.setValue(0)
            self.image_list.placeholder = "Önce proje aç / oluştur"
            self.image_list.viewport().update()
            self.canvas.set_empty("Proje açık değil", "Proje aç / oluştur")
            self.refresh_box_list()

    # =================================================================
    #  Kısayollar
    # =================================================================
    def apply_shortcuts(self):
        """Genel + sınıf/seçenek kısayollarını (yeniden) oluşturur."""
        for s in self.key_objects:
            s.setEnabled(False)
            s.deleteLater()
        self.key_objects = []

        def bind(key, fn):
            if key:
                s = QShortcut(QKeySequence(key), self)
                s.activated.connect(fn)
                self.key_objects.append(s)

        g = shortcuts.load_general(self.settings)
        self.canvas.set_edit_modifier(shortcuts.load_edit_modifier(self.settings))
        actions = {
            "onceki": lambda: self.step(-1), "sonraki": lambda: self.step(1),
            "sigdir": self.canvas.fit, "foto_sil": self.delete_images,
            "kutu_sil": self.delete_selected_box, "geri_al": self.undo,
            "iptal": self.canvas.cancel, "sifirla": self.clear_selection, "arac": self.canvas.toggle_tool,
            "firca": self.canvas.toggle_brush,
            "katman": lambda: self.seg_project and not self.plate_mode and self.canvas.toggle_layer(),
            "kontrol": self.mark_reviewed,
            "disa_aktar": self.export, "istatistik": self.open_stats, "yenile": self.reload_project,
            "ara": self.focus_search, "ad_kopyala": self.copy_name,
            "ses_ac_kapat": self.toggle_voice,
        }
        for k, fn in actions.items():
            bind(g[k], lambda fn=fn: self.project and fn())
        used = set(g.values())
        # ok tuşları da gezinsin (başka işe atanmadıysa)
        for key, d in (("Left", -1), ("Right", 1)):
            if key not in used:
                bind(key, lambda d=d: self.project and self.step(d))

        # sınıf / seçenek tuşları: aynı tuş (ör. 1) duruma göre sınıf ya da seçenek seçer
        if self.sel:
            for key in self.sel.all_keys() - used:
                bind(key, lambda k=key: self.on_label_key(k))

        tips = {"arac": self.tool_btn, "kontrol": self.review_btn, "onceki": self.btn_prev,
                "sonraki": self.btn_next, "sigdir": self.btn_fit,
                "foto_sil": self.btn_del_img, "sifirla": self.btn_clear_sel,
                "disa_aktar": self.btn_export, "istatistik": self.btn_stats,
                "ad_kopyala": self.btn_copy_name}
        for k, btn in tips.items():
            base = btn.toolTip().split("  (")[0]
            btn.setToolTip(base + (f"  ({g[k]})" if g[k] else ""))
        self._show_layer(self.canvas.layer)
        self.a_refresh.setText("Yenile" + (f"\t{g['yenile']}" if g["yenile"] else ""))
        self._update_status_keys(g)

        # sesle seçim: bas-konuş tuşu QShortcut değil (basılı tutma / bırakma gerekiyor), eventFilter'da
        self.ptt_key = g["ses_baskonus"]
        self.voice_matcher = voice.VoiceMatcher(self.project) if self.project else None
        if self.voice:
            self.voice.set_phrases(self.voice_matcher.phrases() if self.voice_matcher else [])
        self._voice_update_button()

    # =================================================================
    #  Tuşla seçim (1 → corba, sonra 3 → mantar)
    # =================================================================
    def on_label_key(self, key):
        if self.project and self.sel.press(key):
            self._selection_changed()

    def clear_selection(self):
        self.sel.reset()
        self._selection_changed()
        self.statusBar().showMessage("Seçim sıfırlandı — kutu çizince menü açılacak.", 3000)

    def set_active(self, cls, attr=None, value=None):
        """İstatistik listesine tıklayınca seçim."""
        if attr:
            attrs = dict(self.sel.attrs) if self.sel.cls == cls else {}
            attrs[attr] = value
            self.sel.set_class(cls, attrs)
        else:
            self.sel.set_class(cls)
        self._selection_changed()

    def _selection_changed(self):
        self._update_active_label()
        self.refresh_stats()
        self._want_scroll = True
        self._fit_timer.start()

    def _update_active_label(self):
        """Çizim satırındaki aktif etiket rozeti: Hazır / ... seç / Etiket seçilmedi."""
        self.pill.setVisible(not self.plate_mode)
        if self.plate_mode:
            self.btn_clear_sel.hide()
            self.options_label.hide()
            return
        sel = self.sel
        if not self.project or not sel or not sel.cls:
            W.prop(self.pill, "pill", "empty")
            self.pill_dot.hide()
            self.pill_text.setText("Etiket seçilmedi")
            self.pill.setToolTip("Kutu çizince etiket penceresi açılır. Sınıf tuşuna basarak "
                                 "önceden seçebilirsin.")
            self.btn_clear_sel.hide()
            self.options_label.hide()
            return
        self.pill_dot.setPixmap(W.dot_pixmap(self.project.color(sel.cls), 8, 2))
        self.pill_dot.show()
        self.btn_clear_sel.show()
        chosen = " › ".join([sel.cls] + list(sel.attrs.values()))
        if sel.complete():
            W.prop(self.pill, "pill", "ready")
            self.pill_text.setText(f"{chosen} · Hazır")
            self.pill.setToolTip("Kutular etiket penceresi açılmadan bu etiketle kaydedilir.")
            self.options_label.hide()
        else:
            W.prop(self.pill, "pill", "partial")
            self.pill_text.setText(f"{chosen} · {sel.pending} seç")
            self.pill.setToolTip(f"Sıradaki: {sel.pending}. Tuşuna bas ya da kutuyu çiz, pencerede seç.")
            self.options_label.setText(sel.options_hint())
            self.options_label.setVisible(bool(sel.options_hint()))

    def open_settings(self, tab=0):
        dlg = SettingsDialog(self.project, self.settings, self, tab=tab,
                             refresh_devices=self.refresh_voice_devices if self.voice else None)
        if dlg.exec():
            self.apply_shortcuts()
            self.sel.validate()
            self._selection_changed()
            self.set_voice_mode(self.settings.value("ses/mod", "baskonus"))
            if dlg.device_name != self.settings.value("ses/cihaz", ""):
                self.set_voice_device(dlg.device_name)

    # =================================================================
    #  Sesle seçim ("mercimek çorbası" → corba → mercimek)
    # =================================================================
    def _voice_update_button(self):
        if not hasattr(self, "mic_btn"):
            return
        mute_key = shortcuts.load_general(self.settings)["ses_ac_kapat"]
        mute = f" ({mute_key})" if mute_key else ""
        on = bool(self.voice and self.voice.running)
        if not self.voice:
            state, icon, role, text = "none", "mic-off", "disabled", "Kullanılamıyor"
            tip = "Sesle seçim için kütüphane eksik:\npip install " + " ".join(self.voice_missing)
        elif not on:
            state, icon, role, text = "off", "mic-off", "dim", "Kapalı"
            tip = f"Mikrofon kapalı. Açmak için tıkla{mute}.\nYanındaki ok: dinleme şekli, mikrofon seçimi"
        elif self.voice_state == "yukleniyor":
            state, icon, role, text = "wait", "mic", "warn", "Hazırlanıyor…"
            tip = "Ses modeli yükleniyor…"
        elif self.ptt_held or (self.voice_mode == "surekli" and self.voice_speaking):
            state, icon, role, text = "live", "mic", "good", "Dinliyor"
            tip = "Konuşuyorsun — söylediğin sınıf / seçenek seçilecek"
        elif self.voice_mode == "surekli":
            state, icon, role, text = "on", "mic", "good", "Sürekli"
            tip = f"Sürekli dinliyor. Sınıfı / seçeneği söylemen yeter.\nKapatmak (sessize almak) için tıkla{mute}."
        else:
            k = self.ptt_key or "tuş atanmamış"
            state, icon, role, text = "ptt", "mic", "ink", f"Bas-konuş ({k})"
            tip = (f"{k} tuşunu basılı tutarken söyle, bırakınca seçilir.\n"
                   f"Kapatmak (sessize almak) için tıkla{mute}.")
        self.mic_btn.setText(text)
        self.mic_btn.setToolTip(tip)
        W.set_icon(self.mic_btn, icon, role)
        W.prop(self.mic_btn, "mic", state)

    def _fill_mic_menu(self, menu):
        menu.clear()
        if not self.voice:
            menu.addAction("Kütüphane eksik: pip install " + " ".join(self.voice_missing)).setEnabled(False)
            return
        mute_key = shortcuts.load_general(self.settings)["ses_ac_kapat"]
        a = menu.addAction(("🔇 Mikrofonu kapat" if self.voice.running else "🎤 Mikrofonu aç")
                           + (f"\t{mute_key}" if mute_key else ""))
        a.triggered.connect(self.toggle_voice)
        menu.addSeparator()
        group = QActionGroup(menu)
        for key, text in voice.MODES:
            if key == "baskonus" and self.ptt_key:
                text += f"  [{self.ptt_key}]"
            a = menu.addAction(text)
            a.setCheckable(True)
            a.setChecked(key == self.voice_mode)
            a.triggered.connect(lambda _=False, k=key: self.set_voice_mode(k))
            group.addAction(a)
        menu.addSeparator()
        current = self.settings.value("ses/cihaz", "")
        devices = [n for _i, n in voice.input_devices()]
        shown = current if current in devices else "Varsayılan"
        dev_menu = menu.addMenu(f"🎙 Mikrofon: {shown}")
        dev_group = QActionGroup(dev_menu)
        for name in [""] + devices:
            a = dev_menu.addAction(name or "Varsayılan (Windows ayarı)")
            a.setCheckable(True)
            a.setChecked(name == (current if current in devices else ""))
            a.triggered.connect(lambda _=False, n=name: self.set_voice_device(n))
            dev_group.addAction(a)
        dev_menu.addSeparator()
        dev_menu.addAction("🔄 Listeyi yenile (yeni taktığın mikrofon yoksa)").triggered.connect(
            self.refresh_voice_devices)
        menu.addSeparator()
        a = menu.addAction(f"Son duyulanı öğret: “{self.last_heard}”…" if self.last_heard
                           else "Son duyulanı öğret… (henüz bir şey duyulmadı)")
        a.setEnabled(bool(self.last_heard and self.project))
        a.triggered.connect(self.teach_last_heard)
        menu.addAction("Sesli adlar ve tuşlar…").triggered.connect(
            lambda: self.project and self.open_settings(SettingsDialog.TAB_SES))

    def teach_last_heard(self):
        """Program bir adı yanlış duyuyorsa: duyduğunu o sınıfa / seçeneğe sesli ad olarak ekle."""
        heard = self.last_heard
        if not heard or not self.project:
            return
        targets = []          # (görünen ad, sınıf, attr, değer)
        for c in self.project.classes:
            targets.append((c["ad"], c["ad"], None, None))
            for a in c["attributeler"]:
                for v in a["secenekler"]:
                    targets.append((f"{c['ad']} → {v}", c["ad"], a["ad"], v))
        labels = [t[0] for t in targets]
        cur = f"{self.sel.cls} → {next(iter(self.sel.attrs.values()))}" if self.sel and self.sel.attrs else ""
        label, ok = QInputDialog.getItem(
            self, "Son duyulanı öğret",
            f"Program son olarak “{heard}” duydu.\nBunu söylediğinde hangisi seçilsin?",
            labels, labels.index(cur) if cur in labels else 0, False)
        if not ok:
            return
        _l, cls, attr, val = targets[labels.index(label)]
        c = self.project.get_class(cls)
        if attr:
            a = next(x for x in c["attributeler"] if x["ad"] == attr)
            voices = a.setdefault("sesli_adlar", {})
            old = voices.get(val, "")
        else:
            old = c.get("sesli_ad", "")
        parts = [x.strip() for x in old.split(",") if x.strip()]
        if heard not in parts:
            parts.append(heard)
        if attr:
            voices[val] = ", ".join(parts)
        else:
            c["sesli_ad"] = ", ".join(parts)
        self.project.save()
        self.apply_shortcuts()               # tanıyıcı kelime listesi + eşleştirme yenilensin
        self.statusBar().showMessage(f"🎤 Öğrenildi: “{heard}” → {label}", 4000)

    def _voice_device(self):
        name = self.settings.value("ses/cihaz", "")
        return next((i for i, n in voice.input_devices() if n == name), None) if name else None

    def set_voice_device(self, name):
        self.settings.setValue("ses/cihaz", name)
        if self.voice and self.voice.running:
            self._voice_stop()
            self._voice_start(ask=False)
        self.statusBar().showMessage(f"🎙 Mikrofon: {name or 'Varsayılan (Windows ayarı)'}", 3000)

    def refresh_voice_devices(self):
        """Sonradan takılan mikrofonlar görünsün; dinleme açıksa kısa süre kapatılıp yeniden açılır."""
        if not self.voice:
            return
        was_on = self.voice.running
        if was_on:
            self._voice_stop()
        ok = self.voice.refresh_devices()
        if was_on:
            self._voice_start(ask=False)
        n = len(voice.input_devices())
        self.statusBar().showMessage(f"🔄 Mikrofon listesi yenilendi: {n} mikrofon bulundu." if ok
                                     else "Mikrofon listesi şu an yenilenemedi, birazdan tekrar dene.", 3500)

    def set_voice_mode(self, mode):
        if mode not in dict(voice.MODES):
            mode = "baskonus"
        self.voice_mode = mode
        self.settings.setValue("ses/mod", mode)
        self.ptt_held = False
        self.voice_speaking = False
        if self.voice:
            self.voice.set_mode(mode)
        self._voice_update_button()

    def toggle_voice(self):
        if not self.voice:
            QMessageBox.information(self, "Sesle seçim",
                                    "Sesle seçim için şu kütüphaneler gerekli:\n\n"
                                    f"pip install {' '.join(self.voice_missing)}\n\n"
                                    "Kurduktan sonra programı yeniden açın.")
            return
        if self.voice.running:
            self._voice_stop()
            self.settings.setValue("ses/acik", False)
            self.statusBar().showMessage("🔇 Mikrofon kapatıldı.", 2500)
        else:
            self._voice_start(ask=True)

    def _voice_start(self, ask=True):
        if not self.voice or self.voice.running or self.downloader:
            return
        path = voice.find_model()
        if not path:
            if ask and QMessageBox.question(
                    self, "Ses modeli",
                    f"Sesle seçim için Türkçe konuşma modeli (~{voice.MODEL_SIZE_MB} MB) bir kere indirilecek.\n"
                    "İnternet sadece indirme için gerekir; tanıma bilgisayarında, internetsiz yapılır.\n\n"
                    "İndirilsin mi?") == QMessageBox.StandardButton.Yes:
                self._download_model()
            return
        self.voice_state = "yukleniyor"
        self.voice.set_mode(self.voice_mode)
        self.voice.set_phrases(self.voice_matcher.phrases() if self.voice_matcher else [])
        self.voice.start(path, self._voice_device())
        self.settings.setValue("ses/acik", True)
        self._voice_update_button()

    def _voice_stop(self):
        if self.voice:
            self.voice.stop()
        self.voice_state = "kapali"
        self.ptt_held = False
        self.voice_speaking = False
        self._voice_update_button()

    # ---------- model indirme ----------
    def _download_model(self):
        dlg = QProgressDialog("Türkçe ses modeli indiriliyor…", "İptal", 0, 0, self)
        dlg.setWindowTitle("Ses modeli")
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        d = voice.ModelDownloader()
        d.progress.connect(self._on_dl_progress)
        d.finished.connect(self._on_dl_done)
        d.failed.connect(self._on_dl_failed)
        dlg.canceled.connect(lambda: setattr(d, "cancelled", True))
        self.downloader, self.dl_dialog = d, dlg
        dlg.show()
        d.start()

    def _on_dl_progress(self, done, total):
        if self.dl_dialog:
            if total:
                self.dl_dialog.setMaximum(total)
                self.dl_dialog.setValue(done)
            self.dl_dialog.setLabelText(f"Türkçe ses modeli indiriliyor…  {done / 1e6:.1f}"
                                        + (f" / {total / 1e6:.1f} MB" if total else " MB"))

    def _close_download(self):
        self.downloader = None
        if self.dl_dialog:
            self.dl_dialog.canceled.disconnect()
            self.dl_dialog.close()
            self.dl_dialog = None

    def _on_dl_done(self, _path):
        self._close_download()
        self._voice_start(ask=False)

    def _on_dl_failed(self, msg):
        self._close_download()
        if msg:
            QMessageBox.warning(
                self, "İndirilemedi",
                f"Ses modeli indirilemedi:\n{msg}\n\nİstersen elle indir:\n{voice.MODEL_URL}\n\n"
                f"ve zip'i şu klasöre çıkar:\n{voice.user_model_dir()}")

    # ---------- tanıyıcıdan gelenler ----------
    def _on_voice_state(self, state):
        self.voice_state = state
        if state == "hazir" and self.voice_mode == "surekli":
            self.statusBar().showMessage("🎤 Dinliyor — sınıfı / seçeneği söyle (ör. \"mercimek çorbası\").", 4000)
        self._voice_update_button()

    def _on_voice_error(self, msg):
        self._voice_stop()
        self.settings.setValue("ses/acik", False)
        QMessageBox.warning(self, "Mikrofon", f"Mikrofon / ses tanıma başlatılamadı:\n\n{msg}\n\n"
                                              "Mikrofonun takılı olduğundan ve Windows'ta uygulamalara mikrofon "
                                              "izni verildiğinden emin ol. 🎤 okundan başka mikrofon da seçebilirsin.")

    def _on_voice_speaking(self, on):
        self.voice_speaking = on
        self._voice_update_button()

    def _on_voice_partial(self, text):
        if text:
            self.statusBar().showMessage(f"🎤 {text} …", 3000)

    def _on_voice_heard(self, text):
        if not self.project or not self.sel or not self.voice_matcher or QApplication.activeModalWidget():
            return
        if not text:
            self.statusBar().showMessage("🎤 Anlaşılamadı, tekrar dene.", 3000)
            return
        self.last_heard = text
        r = self.voice_matcher.resolve(text, self.sel.cls, self.sel.attrs)
        if r is None:
            self.statusBar().showMessage(f"🎤 \"{text}\" — eşleşen yok. Yanlış duyduysa 🎤 okundan "
                                         "'Son duyulanı öğret' ile doğru seçeneğe bağlayabilirsin.", 6000)
        elif r[0] == "?":
            self.statusBar().showMessage(f"🎤 \"{text}\" birden fazla sınıfta var ({', '.join(r[1])}) — "
                                         "sınıfı da söyle.", 5000)
        else:
            cls, attrs = r
            self.sel.set_class(cls, attrs)
            self._selection_changed()
            chosen = " → ".join([cls] + list(self.sel.attrs.values()))
            self.statusBar().showMessage(f"🎤 \"{text}\"  ✔ {chosen}", 4000)

    # ---------- bas-konuş tuşu ----------
    def _ptt_match(self, ev, release):
        if not self.ptt_key:
            return False
        comb = QKeySequence(self.ptt_key)[0]
        if ev.key() != _as_int(comb.key()):
            return False
        if release:
            return True
        mods = ev.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
        return _as_int(mods) == _as_int(comb.keyboardModifiers())

    def _ptt_context(self):
        """Bas-konuş tuşu şu an dinlenmeli mi (yazı kutusunda / pencere arkadayken değil)."""
        if self.voice_mode != "baskonus" or not self.project:
            return False
        if QApplication.activeWindow() is not self or QApplication.activeModalWidget():
            return False
        fw = QApplication.focusWidget()
        if isinstance(fw, QComboBox):
            return not fw.isEditable()
        return not isinstance(fw, (QLineEdit, QTextEdit, QPlainTextEdit, QKeySequenceEdit, QAbstractSpinBox))

    def eventFilter(self, obj, ev):
        t = ev.type()
        if obj is getattr(self, "search", None) and ev.type() in (QEvent.Type.ShortcutOverride,
                                                                   QEvent.Type.KeyPress) \
                and ev.key() == Qt.Key.Key_Escape:
            if t == QEvent.Type.ShortcutOverride:   # Esc "çizimi iptal et" kısayoluna gitmesin
                ev.accept()
                return True
            self.search.clear()
            self.canvas.setFocus()
            return True
        if t in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            release = t == QEvent.Type.KeyRelease
            if self.ptt_held and release and self._ptt_match(ev, True):
                if not ev.isAutoRepeat():
                    self._ptt_up()
                return True
            if not release and self._ptt_match(ev, False) and self._ptt_context():
                if ev.isAutoRepeat() or self.ptt_held:
                    return True
                if self.voice.running and self.voice_state == "hazir":
                    self._ptt_down()
                elif not self.voice.running:
                    mute_key = shortcuts.load_general(self.settings)["ses_ac_kapat"]
                    self.statusBar().showMessage(
                        "🔇 Mikrofon kapalı — açmak için 🎤 simgesine tıkla"
                        + (f" ya da {mute_key} tuşuna bas." if mute_key else "."), 3000)
                return True
        elif t in (QEvent.Type.ApplicationDeactivate, QEvent.Type.WindowDeactivate) and self.ptt_held:
            self._ptt_up()
        return super().eventFilter(obj, ev)

    def _ptt_down(self):
        self.ptt_held = True
        self.voice.ptt_press()
        self.statusBar().showMessage("🎤 Dinliyor…")
        self._voice_update_button()

    def _ptt_up(self):
        self.ptt_held = False
        self.voice.ptt_release()
        self._voice_update_button()

    def closeEvent(self, ev):
        if self.downloader:
            self.downloader.cancelled = True
        if self.voice:
            self.voice.stop()
        super().closeEvent(ev)

    # =================================================================
    #  Proje
    # =================================================================
    def choose_project(self):
        d = QFileDialog.getExistingDirectory(
            self, "Ortak proje klasörünü seçin (yoksa yeni klasör oluşturun)",
            self.settings.value("last_project", str(Path.home())))
        if d:
            self.open_project(d)

    def open_project(self, root):
        try:
            self.project = Project.open_or_create(root)
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "Hata", f"Proje açılamadı:\n{e}")
            return
        self.settings.setValue("last_project", str(root))
        self.setWindowTitle(f"Etiketleme — {self.project.name}  ({root})")
        self.undo_stack.clear()
        self.current = None
        self.current_image = None
        self.memory = {"attr": {}}
        self.browse = None
        self.zoom_key = None
        self.stats_open.clear()
        self.btn_browse.hide()
        self.sel = KeySelector(self.project)
        self._update_enabled()
        self._update_seg_project()
        self.apply_shortcuts()
        self.refresh_image_list()
        if self.plate_mode and not self._has_pending_plate():
            self._step_plate(1, pending=True)
        self.refresh_stats()
        self._update_active_label()
        if not self.project.classes:
            QMessageBox.information(self, "Hoş geldiniz",
                                    "Önce sınıfları tanımlayalım (ör. corba → tur → mercimek, ezogelin).\n\n"
                                    "Elinizde CVAT XML dosyası varsa üstteki 'İçe aktar' ile de doldurabilirsiniz.")
            self.open_setup()

    def reload_project(self):
        if self.project:
            cur = self.current
            self.project = Project.open_or_create(self.project.root)
            self.current_image = None
            self.sel.p = self.project
            self.sel.validate()
            self._update_seg_project()
            self.apply_shortcuts()
            self.refresh_image_list(select=cur)
            self._selection_changed()

    def open_setup(self):
        SetupDialog(self.project, self).exec()
        self.boxes = copy.deepcopy(self.project.get_boxes(self.current)) if self.current else []
        self.canvas.set_boxes(self.boxes)
        self.sel.validate()
        self.apply_shortcuts()
        self.refresh_box_list()
        self.refresh_image_list(select=self.current)
        self._selection_changed()

    def show_folder(self):
        os.startfile(self.project.root)

    # =================================================================
    #  Fotoğraf ekleme (buton + sürükle-bırak)
    # =================================================================
    def add_images(self):
        files, _ = QFileDialog.getOpenFileNames(
            self, "Fotoğraf seç", "", "Resimler (" + " ".join("*" + e for e in sorted(IMAGE_EXTS)) + ")")
        self._import_files(files)

    def add_image_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Fotoğraf klasörü seç")
        if d:
            self._import_files([str(p) for p in Path(d).rglob("*") if p.suffix.lower() in IMAGE_EXTS])

    def on_empty_list_click(self):
        if self.project:
            self.add_images()
        else:
            self.choose_project()

    def _import_files(self, files):
        files = self.project.importable(files)
        if not files:
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            finder = DuplicateFinder(self.project)
            pending = [finder.check(f) is not None for f in files]   # kaç çakışma var (ön sayım)
        finally:
            QApplication.restoreOverrideCursor()

        added, replaced, skipped = [], [], 0
        remembered = None            # "kalan hepsine uygula" seçilirse
        for i, src in enumerate(files):
            dup = finder.check(src)
            if dup is None:
                name = self.project.add_image(src)
                finder.added(name)
                added.append(name)
                continue
            kind, existing = dup
            choice = remembered
            if choice is None:
                remaining = sum(pending[i + 1:])
                dlg = DuplicateDialog(self.project, src, kind, existing, remaining, self)
                dlg.exec()
                choice = dlg.choice
                if dlg.apply_all:
                    remembered = choice
            if choice == "iptal":
                skipped += len(files) - i
                break
            if choice == "degistir" and kind != "icerik":
                name = self.project.add_image(src, replace=True)
                finder.added(name)
                replaced.append(name)
            elif choice == "ekle":
                name = self.project.add_image(src)
                finder.added(name)
                added.append(name)
            else:
                skipped += 1

        if self.current in replaced:
            self.current_image = None      # değişen fotoğrafı yeniden yükle
        self.refresh_image_list(select=self.current or (added[0] if added else None))
        parts = [f"{len(added)} fotoğraf eklendi"]
        if replaced:
            parts.append(f"{len(replaced)} değiştirildi")
        if skipped:
            parts.append(f"{skipped} atlandı")
        self.statusBar().showMessage(", ".join(parts) + ".", 6000)

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            self.image_list.set_drag_active(True)
            e.acceptProposedAction()

    def dragMoveEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dragLeaveEvent(self, e):
        self.image_list.set_drag_active(False)

    def dropEvent(self, e):
        self.image_list.set_drag_active(False)
        paths = [Path(u.toLocalFile()) for u in e.mimeData().urls() if u.isLocalFile()]
        if not paths:
            return
        e.acceptProposedAction()
        self.handle_drop(paths)

    def handle_drop(self, paths):
        if not self.project:
            QMessageBox.information(self, "Proje yok", "Önce bir proje klasörü açın.")
            return
        xmls = [p for p in paths if p.suffix.lower() == ".xml"]
        jsons = [p for p in paths if p.suffix.lower() == ".json"]
        files = []
        for p in paths:
            if p.is_dir():
                files += [str(f) for f in p.rglob("*") if f.suffix.lower() in IMAGE_EXTS]
            elif p.suffix.lower() in IMAGE_EXTS:
                files.append(str(p))
        self._import_files(files)
        for x in xmls:
            self.import_cvat(str(x))
        for j in jsons:
            self.import_segmentation(str(j))

    # =================================================================
    #  Fotoğraf listesi / gezinme
    # =================================================================
    def refresh_image_list(self, select=None):
        if not self.project:
            return
        select = select or self.current
        self.images = self.project.list_images()
        mode = self.filter.currentIndex()
        query = self._search_query()
        self.image_list.blockSignals(True)
        self.image_list.clear()
        labeled = 0
        for name in self.images:
            boxes = self.project.get_boxes(name)
            n = len(boxes)
            labeled += n > 0
            if (mode == 1 and not n) or (mode == 2 and n):
                continue
            if mode == 3 and not any(S.missing_poly(b, two_layers=self.seg_project) for b in boxes):
                continue
            if mode >= 4:
                want = {4: ("supheli",), 5: ("supheli", "bekliyor"), 6: ("kontrol",)}.get(mode, ())
                state = S.review_state(boxes)
                if mode in (5, 6) and any(S.missing_poly(b, two_layers=True) for b in boxes):
                    state = "bekliyor"
                if state not in want:
                    continue
            if query and query not in name.lower():
                continue
            it = QListWidgetItem(name)
            it.setData(Qt.ItemDataRole.UserRole, name)
            it.setData(ROLE_PATH, str(self.project.image_path(name)))
            it.setToolTip(name)
            it.setData(ROLE_COUNT, n)
            self.image_list.addItem(it)
        self.image_list.blockSignals(False)
        self._update_progress(labeled)
        self.photo_count.setText(f"{self.image_list.count()} / {len(self.images)}" if query else str(len(self.images)))
        empty = "Aramayla eşleşen fotoğraf yok" if query else "Bu filtrede fotoğraf yok"
        self.image_list.placeholder = "Fotoğraf ekle veya bırak" if not self.images else empty
        self.image_list.viewport().update()
        if self.images:
            self.canvas.set_empty(empty)
        else:
            self.canvas.set_empty("Henüz fotoğraf eklenmedi", "Fotoğraf ekle")

        row = next((i for i in range(self.image_list.count())
                    if self.image_list.item(i).data(Qt.ItemDataRole.UserRole) == select), None)
        if row is None and self.image_list.count():
            row = 0
        if row is not None:
            self.image_list.setCurrentRow(row)
        else:
            self.current = None
            self.current_image = None
            self.boxes = []
            self.canvas.set_image(None, [])
            self.title_label.setText("Fotoğraf yok" if not self.images else empty)
            self.btn_copy_name.setEnabled(False)
            self.pos_label.setText("")
            self.btn_prev.setEnabled(False)
            self.btn_next.setEnabled(False)
            self.refresh_box_list()
            self._update_review()

    def _update_progress(self, labeled=None):
        if self.plate_mode:
            total = completed = 0
            for name in self.images:
                boxes = self.project.get_boxes(name)
                if boxes:
                    total += 1
                    completed += all(S.plate_status(box) != "bekliyor" for box in boxes)
            self.progress_remaining.setText(f"{total - completed} fotoğraf kaldı")
        else:
            total = len(self.images)
            completed = labeled if labeled is not None else sum(bool(self.project.get_boxes(i)) for i in self.images)
        self.progress_label.setText(f"{completed} / {total}")
        self.progress_bar.setMaximum(max(1, total))
        self.progress_bar.setValue(completed)

    def _on_image_selected(self, item, _prev=None):
        if item is None:
            return
        name = item.data(Qt.ItemDataRole.UserRole)
        if name == self.current and self.current_image is not None:
            return
        img = load_image(self.project.image_path(name))
        if img.isNull():
            self.statusBar().showMessage(f"Fotoğraf açılamadı: {name}", 5000)
            return
        self.current = name
        self.current_image = img
        self.boxes = copy.deepcopy(self.project.get_boxes(name))
        self.canvas.set_image(img, self.boxes)
        self._apply_zoom()
        self.refresh_box_list()
        if self.plate_mode and self.boxes:
            self.box_list.setCurrentRow(next((i for i, box in enumerate(self.boxes)
                                              if S.plate_status(box) == "bekliyor"), 0))
        self._update_title()
        self._mark_current_photo()
        self.canvas.setFocus()

    def _update_title(self):
        name = self.current
        if not name:
            return
        fm = self.title_label.fontMetrics()
        self.title_label.setText(fm.elidedText(name, Qt.TextElideMode.ElideMiddle, 320))
        self.title_label.setToolTip(name)
        self.btn_copy_name.setEnabled(True)
        self._update_review()
        if self.plate_mode:
            self.pos_label.setText("")
            self.btn_prev.setEnabled(bool(self.image_list.count()))
            self.btn_next.setEnabled(bool(self.image_list.count()))
        elif self.browse:
            # etikete göre gezinme: sıra o etiketli fotoğraflar içinde
            names = [n for n, _ in self._photos_for(self.browse)]
            i = names.index(name) if name in names else -1
            self.pos_label.setText(f"{i + 1} / {len(names)}" if i >= 0 else f"– / {len(names)}")
            self.btn_browse.setText(f"{self._browse_label(self.browse)} filtresi")
            self.btn_prev.setEnabled(bool(names))
            self.btn_next.setEnabled(bool(names))
        else:
            row = self.image_list.currentRow()
            self.pos_label.setText(f"{row + 1} / {self.image_list.count()}")
            self.btn_prev.setEnabled(row > 0)
            self.btn_next.setEnabled(row < self.image_list.count() - 1)

    # ---------- fotoğraf adı: kopyala / ara ----------
    def _copy_text(self, text):
        QApplication.clipboard().setText(text)
        shown = text if "\n" not in text else f"{text.count(chr(10)) + 1} fotoğraf adı"
        self.statusBar().showMessage(f"Kopyalandı: {shown}", 3000)

    def copy_name(self):
        if self.current:
            self._copy_text(self.current)

    def _search_query(self):
        """Aranan metin (büyük / küçük harf fark etmez, kopyalarken gelen tırnak ve boşluklar atılır)."""
        return self.search.text().strip().strip("'\"").strip().lower()

    def focus_search(self):
        self.search.setFocus()
        self.search.selectAll()

    def _search_enter(self):
        if self.image_list.count():
            self.image_list.setCurrentRow(0)
            self.image_list.scrollToItem(self.image_list.item(0))
        self.canvas.setFocus()

    def step(self, d):
        if self.plate_mode:
            if not self._step_plate(d):
                self.statusBar().showMessage("Sırada bu yönde başka tabak yok.", 3000)
            return
        if self.browse:
            return self._browse_step(d)
        if not self.image_list.count():
            return
        row = self.image_list.currentRow() + d
        if 0 <= row < self.image_list.count():
            self.image_list.setCurrentRow(row)

    # =================================================================
    #  Fotoğraf silme
    # =================================================================
    def on_image_menu(self, pos):
        item = self.image_list.itemAt(pos)
        if item is None:
            return
        if not item.isSelected():
            self.image_list.setCurrentItem(item)
        names = self._selected_names()
        m = QMenu(self)
        a_copy = m.addAction("Adı kopyala" if len(names) == 1 else f"{len(names)} fotoğrafın adını kopyala")
        W.set_icon(a_copy, "copy")
        m.addSeparator()
        text = "🗑 Sil" if len(names) == 1 else f"🗑 Seçili {len(names)} fotoğrafı sil"
        a_del = m.addAction(text)
        chosen = m.exec(self.image_list.viewport().mapToGlobal(pos))
        if chosen == a_del:
            self.delete_images(names)
        elif chosen == a_copy:
            self._copy_text("\n".join(names))

    def _selected_names(self):
        names = [it.data(Qt.ItemDataRole.UserRole) for it in self.image_list.selectedItems()]
        return names or ([self.current] if self.current else [])

    def delete_images(self, names=None):
        if self.plate_mode:
            return
        names = names if isinstance(names, list) else self._selected_names()
        if not names:
            return
        n_boxes = sum(len(self.project.get_boxes(n)) for n in names)
        what = f"'{names[0]}' fotoğrafı" if len(names) == 1 else f"{len(names)} fotoğraf"
        msg = f"{what} silinsin mi?"
        if n_boxes:
            msg += f"\n\nİçindeki {n_boxes} etiket de silinecek."
        key = shortcuts.load_general(self.settings)["geri_al"]
        msg += f"\n\n(Yanlışlıkla silerseniz {key} ile geri alabilirsiniz.)"
        box = QMessageBox(QMessageBox.Icon.Question, "Silmek istediğinize emin misiniz?", msg, parent=self)
        yes = box.addButton("Evet, sil", QMessageBox.ButtonRole.YesRole)
        box.addButton("Vazgeç", QMessageBox.ButtonRole.NoRole)
        box.exec()
        if box.clickedButton() != yes:
            return

        # silindikten sonra hangi fotoğrafa geçilecek
        visible = [self.image_list.item(i).data(Qt.ItemDataRole.UserRole)
                   for i in range(self.image_list.count())]
        rows = [visible.index(n) for n in names if n in visible]
        rest = [n for n in visible if n not in names]
        nxt = None
        if rest:
            after = [n for n in visible[max(rows) + 1:] if n not in names] if rows else []
            nxt = after[0] if after else rest[-1]

        tokens = self.project.delete_images(names)
        self.undo_stack.append({"tip": "resim_sil", "tokens": tokens})
        if self.current in names:
            self.current = None
            self.current_image = None
        self.refresh_image_list(select=nxt)
        self.refresh_stats()
        self.statusBar().showMessage(f"{len(tokens)} fotoğraf silindi.  {key}: geri al", 6000)

    # =================================================================
    #  Kutular
    # =================================================================
    def _save(self, *, refresh_stats=True):
        """Aktif fotoğrafın kutularını diske yazar (otomatik kayıt)."""
        row = self.box_list.currentRow() if self.plate_mode else -1
        saved = False
        try:
            self.project.set_boxes(self.current, self.current_image.width(),
                                   self.current_image.height(), copy.deepcopy(self.boxes))
        except OSError as e:
            self._set_save_state(False, str(e))
            self.statusBar().showMessage(f"Kayıt başarısız: {e}", 8000)
        else:
            saved = True
            if not self.save_ok:
                self._set_save_state(True)
        self.canvas.set_boxes(self.boxes)
        self.refresh_box_list()
        if 0 <= row < len(self.boxes):
            self.box_list.setCurrentRow(row)
        self._refresh_current_list_item()
        if refresh_stats:
            self.refresh_stats()
        self._update_review()
        return saved

    def _push_box_undo(self):
        self.undo_stack.append({"tip": "kutu", "resim": self.current, "w": self.current_image.width(),
                                "h": self.current_image.height(), "kutular": copy.deepcopy(self.boxes),
                                "satir": self.box_list.currentRow()})
        del self.undo_stack[:-100]

    def undo(self):
        if not self.undo_stack:
            self.statusBar().showMessage("Geri alınacak bir şey yok.", 3000)
            return
        u = self.undo_stack.pop()
        if u["tip"] == "tabak_toplu":
            self._undo_plate_approvals(u)
            return
        if u["tip"] == "resim_sil":
            restored = self.project.restore_images(u["tokens"])
            self.current_image = None
            self.refresh_image_list(select=restored[0] if restored else self.current)
            self.refresh_stats()
            self.statusBar().showMessage(f"{len(restored)} fotoğraf geri getirildi.", 4000)
            return
        self.project.set_boxes(u["resim"], u["w"], u["h"], u["kutular"])
        if u["resim"] == self.current:
            row = u["satir"] if self.plate_mode else self.box_list.currentRow()
            self.boxes = copy.deepcopy(u["kutular"])
            self.canvas.set_boxes(self.boxes)
            self.refresh_box_list()
            if 0 <= row < len(self.boxes):
                self.box_list.setCurrentRow(row)     # seçim (fırçanın hedefi) kaybolmasın
            self._refresh_current_list_item()
            self._update_review()
        else:
            self.current_image = None
            self.refresh_image_list(select=u["resim"])
            if self.plate_mode and self.current == u["resim"] and 0 <= u["satir"] < len(self.boxes):
                self.box_list.setCurrentRow(u["satir"])
        self.refresh_stats()
        self.statusBar().showMessage("İşlem geri alındı.", 3000)

    def _ask_label(self, current=None):
        if not self.project.classes:
            QMessageBox.information(self, "Sınıf yok", "Önce sınıf tanımlamanız gerekiyor.")
            self.open_setup()
            if not self.project.classes:
                return None
        # tuşla seçim tamamsa (ör. 1 → 3 = corba / mantar) menü açmadan direkt etiketle
        if current is None and self.sel.complete():
            return self.sel.cls, dict(self.sel.attrs)
        # eksik seçim varsa menü o seçimle açılır (ör. sadece 1'e basıldıysa corba seçili gelir)
        dlg = LabelDialog(self.project, current=current, memory=self.memory,
                          selector=self.sel if current is None else None, parent=self)
        if dlg.exec() != LabelDialog.DialogCode.Accepted:
            return None
        cls, attrs = dlg.result_box()
        self.memory["sinif"] = cls
        self.memory["attr"].setdefault(cls, {}).update(attrs)
        if current is None and self.sel.cls:
            # yarım seçim menüde tamamlandı -> artık o seçim aktif (sonraki kutular sormadan)
            self.sel.set_class(cls, attrs)
            self._selection_changed()
        return cls, attrs

    def on_box_drawn(self, x1, y1, x2, y2):
        if self.current is None:
            return
        preview = {"sinif": "?", "x1": x1, "y1": y1, "x2": x2, "y2": y2, "attributeler": {}}
        self.canvas.set_boxes(self.boxes + [preview])
        res = self._ask_label()
        if res is None:
            self.canvas.set_boxes(self.boxes)
            return
        self._push_box_undo()
        cls, attrs = res
        self.boxes.append({"sinif": cls, "x1": round(x1, 2), "y1": round(y1, 2),
                           "x2": round(x2, 2), "y2": round(y2, 2), "attributeler": attrs})
        self._save()
        self.statusBar().showMessage(f"Kutu eklendi: {box_label(self.boxes[-1])}", 3000)

    def on_box_resized(self, i, x1, y1, x2, y2):
        """Kutunun kenarı / köşesi taşındı: etiketi aynı kalır, sadece yeri değişir."""
        if self.current is None or not (0 <= i < len(self.boxes)):
            return
        self._push_box_undo()
        b = self.boxes[i]
        b["x1"], b["y1"], b["x2"], b["y2"] = (round(v, 2) for v in (x1, y1, x2, y2))
        self._save()
        self.box_list.setCurrentRow(i)
        key = shortcuts.load_general(self.settings)["geri_al"]
        self.statusBar().showMessage(f"Kutu kenarı güncellendi: {box_label(b)}"
                                     + (f"  ({key}: geri al)" if key else ""), 3000)

    # ---------- poligon (segmentasyon) ----------
    def _start_point_mask(self):
        self.canvas.start_point_mask(self.box_list.currentRow())

    def _on_tool_changed(self, tool):
        text, icon_name, tip = {
            "kutu": ("Kutu çiz", "square-dashed", "İki tıkla kutu çiz: önce sol üst, sonra sağ alt köşe"),
            "poligon": ("Poligon çiz", "pentagon", "Poligon: nesnenin çevresine tıkla, ilk noktaya tıklayınca biter"),
            "firca": ("Fırça", "brush", "Fırça: sürükleyerek boya, düzenleme tuşu basılıyken sil. "
                                         "Seçili etiketi boyar; [ ] ile boyut"),
        }[tool]
        self.tool_btn.setText(text)
        W.set_icon(self.tool_btn, icon_name, "ink")
        g = shortcuts.load_general(self.settings)
        keys = " · ".join(f"{n}: {g[k]}" for k, n in (("arac", "kutu/poligon"), ("firca", "fırça")) if g.get(k))
        self.tool_btn.setToolTip(tip + "\nTıkla: kutu → poligon → fırça" + (f"\n{keys}" if keys else ""))
        self._update_ellipse_brush()

    def _update_ellipse_brush(self):
        self.ellipse_brush_btn.setVisible(self.seg_project and self.canvas.layer == "tabak"
                                         and self.canvas.tool == "firca")

    def _on_layer_changed(self, layer):
        self._show_layer(layer)
        if self.project:
            self.statusBar().showMessage(f"Düzenlenen katman: {S.LAYER_NAMES[layer]}", 2500)

    def _show_layer(self, layer):
        self._update_ellipse_brush()
        self.layer_buttons[layer].setChecked(True)
        key = shortcuts.load_general(self.settings).get("katman")
        for name, button in self.layer_buttons.items():
            label = S.LAYER_NAMES[name]
            tip = f"{label} katmanı düzenleniyor." if name == layer else f"{label} katmanını düzenle."
            button.setToolTip(tip + (f"  ({key}: katman değiştir)" if key else ""))

    def _update_seg_project(self):
        """Projede SAM3 çıktısı (iki katmanlı segmentasyon) var mı: katman düğmesi ve SAM3 filtreleri."""
        self.seg_project = self.project.has_sam3()
        if not self.seg_project:
            self.canvas.set_layer("yemek")
        for button in self.layer_buttons.values():
            button.setVisible(self.seg_project)
        self.reference_btn.setVisible(self.seg_project)
        self.plate_mode_btn.setVisible(self.seg_project)
        active = self.seg_project and self.settings.value("tabak_sirasi", False, type=bool)
        self.plate_mode_btn.blockSignals(True)
        self.plate_mode_btn.setChecked(active)
        self.plate_mode_btn.blockSignals(False)
        self._set_plate_mode(active)
        self.canvas.set_reference_boxes_visible(self.seg_project and self.reference_btn.isChecked())
        self._show_layer(self.canvas.layer)
        mode = self.filter.currentIndex()
        self.filter.blockSignals(True)
        while self.filter.count() > len(FILTERS):
            self.filter.removeItem(self.filter.count() - 1)
        if self.seg_project:
            self.filter.addItems(SAM_FILTERS)
        self.filter.setCurrentIndex(mode if mode < self.filter.count() else 0)
        self.filter.blockSignals(False)

    def _set_plate_mode(self, active):
        self.plate_mode = active
        self.canvas.set_plate_review(active)
        self.layer_buttons["yemek"].setVisible(self.seg_project and not active)
        self.btn_del_img.setEnabled(not active and self.project is not None)
        self.box_panel_title.setText("Bu fotoğraftaki tabaklar" if active else "Bu fotoğraftaki etiketler")
        self.food_stats.setVisible(not active)
        self.plate_panel.setVisible(active)
        self.progress_title.setText("Tamamlanan" if active else "Etiketlenen")
        self.progress_remaining.setVisible(active)
        self._update_active_label()
        self.btn_prev.setToolTip("Önceki etiket" if active else "Önceki fotoğraf")
        self.btn_next.setToolTip("Sonraki etiket" if active else "Sonraki fotoğraf")
        self.box_list.itemDelegate().mask_only = active
        self.box_list.viewport().update()

    def _toggle_plate_mode(self, active):
        row = self.box_list.currentRow()
        self.settings.setValue("tabak_sirasi", active)
        self._set_plate_mode(active)
        if active:
            if self.browse:
                self.end_browse()
            self.zoom_key = None
            self._apply_zoom()
            self.search.clear()
            self.filter.setCurrentIndex(0)
            self.refresh_box_list()
            self._step_plate(1, pending=True)
        else:
            self.refresh_box_list()
            if 0 <= row < len(self.boxes):
                self.box_list.setCurrentRow(row)
        self._update_progress()
        self._update_title()
        self._update_review()

    def _has_pending_plate(self):
        i = self.box_list.currentRow()
        return 0 <= i < len(self.boxes) and S.plate_status(self.boxes[i]) == "bekliyor"

    def _step_plate(self, direction, *, pending=False):
        """Listedeki fotoğrafların içindeki etiket sırasıyla gez."""
        here = self.image_list.currentRow(), self.box_list.currentRow()
        positions = []
        for row in range(self.image_list.count()):
            name = self.image_list.item(row).data(Qt.ItemDataRole.UserRole)
            boxes = self.boxes if name == self.current else self.project.get_boxes(name)
            for i, box in enumerate(boxes):
                state = S.plate_status(box)
                if state == "bekliyor" or (not pending and state == "kontrol"):
                    positions.append((row, i))
        if direction > 0:
            divide = bisect_right(positions, here)
            candidates = positions[divide:]
            if pending:
                candidates += positions[:divide]     # atlanan etiketler için sıranın başına dön
        else:
            candidates = reversed(positions[:bisect_left(positions, here)])
        for row, i in candidates:
            item = self.image_list.item(row)
            self.image_list.setCurrentRow(row)
            if self.current == item.data(Qt.ItemDataRole.UserRole):
                self.box_list.setCurrentRow(i)
                self.box_list.scrollToItem(self.box_list.item(i))
                self.canvas.setFocus()
                return True
        return False

    def _update_plate_review(self):
        i = self.box_list.currentRow()
        active = self.current is not None and 0 <= i < len(self.boxes)
        self.review_btn.setVisible(active)
        self.no_plate_btn.setVisible(active)
        self.approve_through_btn.setEnabled(active)
        if not active:
            return
        b = self.boxes[i]
        st = S.plate_status(b)
        self.no_plate_btn.setText("Tabak yok işaretini kaldır" if st == "yok" else "Tabak yok")
        if st == "kontrol":
            text, icon, tip = "Onaylı", "circle-check", "Tıkla: tabak onayını kaldır"
        elif st == "yok":
            text, icon, tip = "Tabak yok", "circle", "K: sıradaki bekleyen tabağa geç"
        elif S.rings_of(b, "tabak"):
            text, icon, tip = "Onayla ve ilerle", "circle-check", "K: bu tabağı onayla ve sıradaki etikete geç"
        else:
            text, icon, tip = "Maskeyi çiz", "pentagon", "K: mevcut etikete tabak poligonu çiz"
        self._display_review(st, f"Tabak {i + 1}/{len(self.boxes)} · {text}", icon, tip)

    def _approve_plates_through(self):
        item = self.image_list.currentItem()
        last_box = self.box_list.currentRow()
        if (not self.plate_mode or item is None or self.current is None
                or item.data(Qt.ItemDataRole.UserRole) != self.current or not 0 <= last_box < len(self.boxes)):
            return
        if self.canvas.draft is not None or self.canvas.vedit is not None or self.canvas.brush is not None:
            self.statusBar().showMessage("Önce açık çizimi bitir veya Esc ile iptal et.", 3000)
            return
        if self.boxes != self.project.get_boxes(self.current):
            self.statusBar().showMessage("Açık fotoğraftaki değişiklikler henüz diske kaydedilmedi.", 5000)
            return

        saved = []
        approved = missing = 0
        error = None
        last_photo = self.image_list.currentRow()
        for row in range(last_photo + 1):
            name = self.image_list.item(row).data(Qt.ItemDataRole.UserRole)
            previous = self.project.annotations.get(name)
            if previous is None:
                continue
            boxes = previous["kutular"]
            revised = list(boxes)
            count = 0
            limit = last_box + 1 if row == last_photo else len(boxes)
            for i, box in enumerate(boxes[:limit]):
                if S.plate_status(box) != "bekliyor":
                    continue
                if not S.rings_of(box, "tabak"):
                    missing += 1
                    continue
                seg = dict(S.seg_of(box), tabak_durumu="kontrol")
                revised[i] = {**box, S.SEG: seg}
                count += 1
            if not count:
                continue
            try:
                self.project.set_boxes(name, previous["genislik"], previous["yukseklik"], revised)
            except OSError as exc:
                error = f"{name}: {exc}"
                break
            saved.append(previous)
            approved += count

        if saved:
            self.undo_stack.append({"tip": "tabak_toplu", "kayitlar": saved})
            del self.undo_stack[:-100]
            self._refresh_plate_approvals({data["resim"] for data in saved})
        if error:
            self._set_save_state(False, error)
            self.statusBar().showMessage(f"{approved} tabak onaylandı. Kayıt durdu: {error}", 8000)
            return
        if saved and not self.save_ok:
            self._set_save_state(True)
        message = f"{approved} tabak onaylandı." if approved else "Bu aralıkta onaylanacak hazır maske yok."
        if missing:
            message += f" {missing} etiketin maskesi hâlâ eksik."
        key = shortcuts.load_general(self.settings)["geri_al"]
        self.statusBar().showMessage(message + (f"  ({key}: geri al)" if approved and key else ""), 6000)

    def _undo_plate_approvals(self, entry):
        records = entry["kayitlar"]
        restored = set()
        while records:
            data = records[-1]
            name = data["resim"]
            try:
                self.project.set_boxes(name, data["genislik"], data["yukseklik"], data["kutular"])
            except OSError as exc:
                self.undo_stack.append(entry)
                self._refresh_plate_approvals(restored)
                self._set_save_state(False, f"{name}: {exc}")
                self.statusBar().showMessage(f"Toplu onayın geri alınması durdu: {name}: {exc}", 8000)
                return
            records.pop()
            restored.add(name)
        self._refresh_plate_approvals(restored)
        if not self.save_ok:
            self._set_save_state(True)
        self.statusBar().showMessage("Toplu tabak onayı geri alındı.", 4000)

    def _refresh_plate_approvals(self, changed):
        if self.current in changed:
            row = self.box_list.currentRow()
            self.boxes = copy.deepcopy(self.project.get_boxes(self.current))
            self.canvas.set_boxes(self.boxes)
            self.refresh_box_list()
            self.box_list.setCurrentRow(row)
            self._update_review()
        self._update_progress()

    def _set_plate_status(self, state):
        i = self.box_list.currentRow()
        if not (self.current_image is not None and 0 <= i < len(self.boxes)):
            return False
        if self.canvas.draft is not None or self.canvas.vedit is not None or self.canvas.brush is not None:
            self.statusBar().showMessage("Önce açık çizimi bitir veya Esc ile iptal et.", 3000)
            return False
        old = copy.deepcopy(self.boxes[i])
        self._push_box_undo()
        b = self.boxes[i]
        if S.seg_of(b) is None:
            b[S.SEG] = S.new_seg("yemek", b.pop("poligonlar", []))
        seg = b[S.SEG]
        seg["tabak_durumu"] = state
        if state == "bekliyor":
            seg["kontrol_edildi"] = False
        if self._save(refresh_stats=False):
            return True
        self.boxes[i] = old
        self.undo_stack.pop()
        self.canvas.set_boxes(self.boxes)
        self.refresh_box_list()
        self.box_list.setCurrentRow(i)
        return False

    def _toggle_no_plate(self):
        i = self.box_list.currentRow()
        if not (self.plate_mode and 0 <= i < len(self.boxes)):
            return
        restore = S.plate_status(self.boxes[i]) == "yok"
        if self._set_plate_status("bekliyor" if restore else "yok") and not restore:
            self._advance_plate_review()

    def _advance_plate_review(self):
        if not self._step_plate(1, pending=True):
            self.statusBar().showMessage("Bu listede bekleyen tabak kalmadı.", 5000)

    def _mark_plate_reviewed(self):
        i = self.box_list.currentRow()
        if not self._has_pending_plate():
            self._advance_plate_review()
            return
        if not S.rings_of(self.boxes[i], "tabak"):
            if self.canvas.draft is None:
                self.canvas.start_polygon(i, "bastan")
        elif self._set_plate_status("kontrol"):
            self._advance_plate_review()

    def _update_review(self):
        """Üstteki SAM3 kontrol durumu düğmesini güncelle."""
        if self.plate_mode:
            self._update_plate_review()
            return
        self.no_plate_btn.hide()
        st = S.review_state(self.boxes) if self.current else None
        incomplete = sum(S.missing_poly(b, two_layers=True) for b in self.boxes) if self.current and self.seg_project else 0
        self.review_btn.setVisible(st is not None or incomplete > 0)
        if st is None and not incomplete:
            return
        if incomplete:
            st = "supheli"
            text, icon_name = f"Maskesi eksik: {incomplete} etiket", "triangle-alert"
            tip = "Tıkla: mevcut etikete eksik yemek veya tabak maskesini çiz"
        elif st == "kontrol":
            text, icon_name, tip = "Kontrol edildi", "circle-check", "Tıkla: işareti kaldır"
        else:
            sus = sorted({r for b in self.boxes for r in S.suspects(b)})
            text = "Şüpheli: " + ", ".join(sus) if st == "supheli" else "Kontrol bekliyor"
            icon_name = "triangle-alert" if st == "supheli" else "circle"
            tip = "Maskeler doğruysa (ya da düzelttiysen) tıkla: kontrol edildi, sonraki fotoğrafa geç"
        self._display_review(st, text, icon_name, tip)

    def _display_review(self, st, text, icon_name, tip):
        key = shortcuts.load_general(self.settings).get("kontrol")
        fm = self.review_btn.fontMetrics()
        self.review_btn.setText(fm.elidedText(text, Qt.TextElideMode.ElideRight, 320))
        self.review_btn.setToolTip(f"{text}\n{tip}" + (f"  ({key})" if key else ""))
        self.review_btn.setProperty("review", st)
        W.set_icon(self.review_btn, icon_name, {"kontrol": "good", "supheli": "warn"}.get(st, "ink"))
        theme.repolish(self.review_btn)

    def toggle_review(self):
        """Üstteki düğme: eksik maskeyi çiz, kontrolü tamamla veya işareti kaldır."""
        if self.plate_mode:
            i = self.box_list.currentRow()
            if 0 <= i < len(self.boxes) and S.plate_status(self.boxes[i]) == "kontrol":
                self._set_plate_status("bekliyor")
            else:
                self._mark_plate_reviewed()
            return
        if S.review_state(self.boxes) == "kontrol" and not any(S.missing_poly(b, two_layers=True) for b in self.boxes):
            self._set_reviewed(False)
        else:
            self.mark_reviewed()

    def _draw_missing_mask(self, indices):
        i = self.box_list.currentRow()
        if i not in indices:
            i = indices[0]
        layer = self.canvas.layer
        box = self.boxes[i]
        if layer == "tabak" and S.plate_status(box) == "yok":
            layer = "yemek"
        elif S.rings_of(box, layer):
            layer = "tabak" if layer == "yemek" else "yemek"
        self.canvas.set_layer(layer)
        self.box_list.setCurrentRow(i)
        self.canvas.start_polygon(i, "bastan")

    def mark_reviewed(self):
        """K: seçili inceleme akışında maskeyi çiz ya da onayla."""
        if self.canvas.draft and self.canvas.draft["mode"] == "sam":
            self.statusBar().showMessage("Maskeyi Enter ile kaydet veya Esc ile iptal et.", 3000)
            return
        if self.plate_mode:
            if self.current_image is not None:
                self._mark_plate_reviewed()
            return
        if self.current is None or self.current_image is None:
            return
        incomplete = []
        if self.seg_project:
            incomplete = [i for i, b in enumerate(self.boxes) if S.missing_poly(b, two_layers=True)]
        if incomplete:
            if self.canvas.draft is None:
                self._draw_missing_mask(incomplete)
            return
        if S.review_state(self.boxes) is None:
            self.statusBar().showMessage("Bu fotoğrafta SAM3 etiketi yok.", 3000)
            return
        if S.review_state(self.boxes) == "kontrol":
            self.statusBar().showMessage("Zaten kontrol edildi (işareti kaldırmak için üstteki düğmeye tıkla).", 3000)
            self.step(1)
            return
        visible = [self.image_list.item(k).data(Qt.ItemDataRole.UserRole) for k in range(self.image_list.count())]
        row = visible.index(self.current) if self.current in visible else -1
        nxt = visible[row + 1] if 0 <= row < len(visible) - 1 else None
        self._set_reviewed(True)
        if self.filter.currentIndex() in (3, 4, 5):
            # maskeleri tamamlanan ve kontrol edilen fotoğraf bu filtrelerden çıkar
            self.current_image = None
            self.refresh_image_list(select=nxt)
        elif nxt or self.browse:
            self.step(1)
        if nxt is None and not self.browse:
            self.statusBar().showMessage("Kontrol edildi · listedeki son fotoğraf.", 4000)

    def _set_reviewed(self, value):
        self._push_box_undo()
        for b in self.boxes:
            seg = S.seg_of(b)
            if seg is not None:
                seg["kontrol_edildi"] = value
                if value and seg.get("tabak_durumu") == "bekliyor" and S.rings_of(b, "tabak"):
                    seg["tabak_durumu"] = "kontrol"
        self._save()
        self.statusBar().showMessage("Kontrol edildi olarak işaretlendi." if value else "Kontrol işareti kaldırıldı.",
                                     3000)

    def on_polygon_drawn(self, rings):
        """Poligon aracıyla yeni nesne çizildi: kutu gibi etiket sorulur."""
        if self.current is None:
            return
        preview = S.apply_bbox({"sinif": "?", "attributeler": {}, "poligonlar": rings})
        self.canvas.set_boxes(self.boxes + [preview])
        res = self._ask_label()
        if res is None:
            self.canvas.set_boxes(self.boxes)
            return
        self._push_box_undo()
        cls, attrs = res
        box = S.apply_bbox({"sinif": cls, "x1": 0, "y1": 0, "x2": 0, "y2": 0,
                            "attributeler": attrs, "poligonlar": rings})
        if self.seg_project:
            # SAM3 projesinde yeni nesne de aynı biçimde (tabak / yemek) tutulur
            box.pop("poligonlar")
            box[S.SEG] = S.new_seg(self.canvas.layer, rings)
        self.boxes.append(box)
        self._save()
        if self.canvas.tool == "firca":
            self.box_list.setCurrentRow(len(self.boxes) - 1)   # sonraki darbeler aynı etikete eklensin
        self.statusBar().showMessage(f"Poligon eklendi: {box_label(self.boxes[-1])}", 3000)

    def on_polygon_changed(self, i, rings):
        """Poligon düzeltildi (nokta taşındı / eklendi / silindi, bölüm ya da baştan çizildi)."""
        if self.current is None or not (0 <= i < len(self.boxes)):
            return
        self._push_box_undo()
        b = self.boxes[i]
        layer = self.canvas.layer
        if self.seg_project and S.seg_of(b) is None:
            b[S.SEG] = S.new_seg("yemek", b.pop("poligonlar", []))
        S.set_rings(b, rings, layer)
        seg = S.seg_of(b)
        if seg is not None:
            seg["kontrol_edildi"] = False
        self._save()
        self.box_list.setCurrentRow(i)
        key = shortcuts.load_general(self.settings)["geri_al"]
        what = f"{S.LAYER_NAMES[layer]} poligonu" if S.seg_of(b) is not None else "Poligon"
        name = plate_label(i) if self.plate_mode else box_label(b)
        self.statusBar().showMessage(f"{what} güncellendi: {name}"
                                     + (f"  ({key}: geri al)" if key else ""), 3000)

    def remove_polygon(self, i):
        """Poligonu siler, etiket kutu olarak kalır."""
        if 0 <= i < len(self.boxes) and S.rings_of(self.boxes[i], self.canvas.layer):
            self.on_polygon_changed(i, [])

    def edit_box(self, i):
        if self.plate_mode or not (0 <= i < len(self.boxes)):
            return
        res = self._ask_label(current=self.boxes[i])
        if res is None:
            return
        self._push_box_undo()
        self.boxes[i]["sinif"], self.boxes[i]["attributeler"] = res
        self._save()
        self.box_list.setCurrentRow(i)

    def _edit_box_row(self, i):
        self.box_list.setCurrentRow(i)
        self.edit_box(i)

    def _delete_box_row(self, i):
        self.box_list.setCurrentRow(i)
        self.delete_box(i)

    def delete_box(self, i):
        if self.plate_mode or not (0 <= i < len(self.boxes)):
            return
        self._push_box_undo()
        del self.boxes[i]
        self._save()

    def delete_selected_box(self):
        if self.plate_mode:
            return
        if self.list_active:
            self.delete_images()      # onay penceresi delete_images içinde
            return
        self.delete_box(self.box_list.currentRow())

    def on_box_menu(self, i, pos):
        self.box_list.setCurrentRow(i)
        m = QMenu(self)
        a_edit = None
        if not self.plate_mode:
            a_edit = m.addAction("Etiketi düzenle")
            W.set_icon(a_edit, "pencil")
        mod = shortcuts.load_edit_modifier(self.settings)
        if not (0 <= i < len(self.boxes)):
            return
        layer = self.canvas.layer
        two_layers = self.seg_project or S.seg_of(self.boxes[i]) is not None
        poly = bool(S.rings_of(self.boxes[i], layer))
        name = f"{S.LAYER_NAMES[layer]} poligonu" if two_layers else "Poligon"
        acc = f"{S.LAYER_NAMES[layer]} poligonunu" if two_layers else "Poligonu"
        acts = {}

        def add(text, icon_name, fn):
            a = m.addAction(text)
            W.set_icon(a, icon_name)
            acts[a] = fn

        add("Noktayla maskele", "pentagon", self._start_point_mask)
        if poly:
            add(f"{acc} düzenle (noktalar)\t{mod} + sürükle", "pentagon", lambda: self.canvas.arm_edit(i))
            add("Bir kısmını yeniden çiz", "pencil", lambda: self.canvas.start_polygon(i, "bolum"))
            add("Parça ekle", "plus", lambda: self.canvas.start_polygon(i, "parca"))
            add(f"{acc} baştan çiz", "pentagon", lambda: self.canvas.start_polygon(i, "bastan"))
            add(f"{acc} sil" if two_layers else "Poligonu kaldır (kutu kalsın)", "x", lambda: self.remove_polygon(i))
        if not self.plate_mode and (not poly or two_layers):
            add("Kutuyu düzenle (kenar / köşe)" + ("" if two_layers else f"\t{mod} + sürükle"), "square-dashed",
                lambda: self.canvas.arm_edit(i, box=two_layers))
        if not poly:
            add(f"{name} çiz", "pentagon", lambda: self.canvas.start_polygon(i, "bastan"))
        if two_layers and not self.plate_mode:
            other = "tabak" if layer == "yemek" else "yemek"
            key = shortcuts.load_general(self.settings)["katman"]
            add(f"{S.LAYER_NAMES[other]} katmanına geç" + (f"\t{key}" if key else ""), "layers",
                lambda: self.canvas.set_layer(other))
        a_brush = m.addAction("Fırçayla düzelt (boya / sil)")
        W.set_icon(a_brush, "brush")
        acts[a_brush] = lambda: (self.canvas.set_tool("firca"), self.box_list.setCurrentRow(i))
        a_del = None
        if not self.plate_mode:
            m.addSeparator()
            a_del = m.addAction("Etiketi sil")
            W.set_icon(a_del, "trash-2")
        chosen = m.exec(pos)
        if chosen is None:
            return
        if chosen == a_edit:
            self.edit_box(i)
        elif chosen in acts:
            acts[chosen]()
        elif chosen == a_del:
            self.delete_box(i)

    def refresh_box_list(self):
        self.box_list.blockSignals(True)
        self.box_list.clear()
        boxes = self.boxes if self.project else []
        for i, b in enumerate(boxes):
            if self.plate_mode:
                title = plate_label(i)
                it = QListWidgetItem(title)
                it.setData(Qt.ItemDataRole.UserRole, b)
                it.setToolTip(f"{title} · {plate_note(b)}\nTıkla: tabağı seç")
                self.box_list.addItem(it)
                continue
            it = QListWidgetItem(box_label(b))
            it.setData(Qt.ItemDataRole.UserRole, b)
            tip = box_label(b)
            seg = S.seg_of(b)
            if seg is not None:
                sus = S.suspects(b)
                tip += ("\nSAM3: kontrol edildi" if seg.get("kontrol_edildi")
                        else "\nSAM3 şüpheli: " + ", ".join(sus) if sus else "\nSAM3: kontrol bekliyor")
            if self.seg_project or seg is not None:
                empty = [S.LAYER_NAMES[k].lower() for k in S.LAYERS if not S.rings_of(b, k)
                         and not (k == "tabak" and S.plate_status(b) == "yok")]
                if empty:
                    tip += f"\nPoligonu yok: {', '.join(empty)}"
            it.setToolTip(tip + "\nTıkla: seç · Çift tıkla: düzenle")
            self.box_list.addItem(it)
        self.box_list.blockSignals(False)
        self.canvas.set_selected(-1)
        self.point_mask_btn.setEnabled(False)
        n = self.box_list.count()
        # liste içeriği kadar uzasın (en fazla 5 satır), kalan yer istatistiğe kalsın
        self._size_box_list()
        self.box_count.setText(str(n) if self.current else "")
        self.box_count.setVisible(bool(self.current))
        self.box_list.setVisible(n > 0)
        self.box_empty.setVisible(n == 0)
        empty = "Bu fotoğrafta tabak etiketi yok." if self.plate_mode else "Bu fotoğrafta henüz etiket yok."
        self.box_empty.setText(empty if self.current else "Açık fotoğraf yok.")
        if self.plate_mode:
            states = [S.plate_status(b) for b in boxes]
            missing = sum(S.plate_mask_missing(b) for b in boxes)
            missing_note = f" · {missing} maske eksik" if missing else ""
            self.plate_summary.setText(f"{states.count('kontrol')} onaylı · "
                                       f"{states.count('bekliyor')} bekliyor · "
                                       f"{states.count('yok')} tabak yok{missing_note}" if states else "")
        self._update_box_buttons()

    def _update_box_buttons(self):
        self.box_list.viewport().update()

    def _size_box_list(self):
        """Etiket listesi içeriği kadar uzasın (en fazla 5 satır), kalan yer istatistiğe kalsın."""
        n = self.box_list.count()
        self.box_list.setFixedHeight(min(max(n, 1), 5) * self.box_list.itemDelegate().row_h + 2)
        self._fit_timer.start()

    # ---------- sağ panel: önce sığdır, sığmazsa seçili etikete kaydır ----------
    def _set_compact(self, on):
        if on == self.panel_compact:
            return
        self.panel_compact = on
        self.stats_delegate.compact = on
        self.box_list.itemDelegate().compact = on
        self.card_boxes.set_compact(on)
        self.card_photos.set_compact(on)
        self.stats_summary.setVisible(not on)
        n = self.box_list.count()
        self.box_list.setFixedHeight(min(max(n, 1), 5) * self.box_list.itemDelegate().row_h + 2)
        self.box_list.doItemsLayout()
        self.stats_tree.doItemsLayout()

    def _stats_need(self):
        """İstatistik ağacının kaydırmadan sığması için gereken yükseklik."""
        need = 0
        stack = [self.stats_tree.topLevelItem(i) for i in range(self.stats_tree.topLevelItemCount())]
        while stack:
            item = stack.pop()
            need += self.stats_delegate.row_height(item.data(0, W.ROLE_KIND))
            if item.isExpanded():
                stack.extend(item.child(i) for i in range(item.childCount()))
        return need + 4

    def _fit_panel(self):
        if not self.project:
            return
        if self.plate_mode:
            self._set_compact(False)
            return
        for compact in (False, True):
            self._set_compact(compact)
            self.right_panel.layout().activate()
            if self._stats_need() <= self.stats_tree.viewport().height():
                break
        if self._want_scroll:
            self._want_scroll = False
            self._scroll_to_active()
        self._sticky_timer.start()

    def _scroll_to_active(self):
        """Kısayolla / sesle seçilen etiket görünmüyorsa istatistik oraya kayar."""
        items = self._stats_items()
        target = next((i for i in items if i.data(0, W.ROLE_STATE) in ("active", "pending")), None)
        if target is None:
            return
        tree = self.stats_tree
        cls_item = target
        while cls_item.parent():
            cls_item = cls_item.parent()
        if target is cls_item and cls_item.isExpanded() and cls_item.childCount():
            # sınıf seçildi, seçenek bekleniyor: kartın tamamı görünsün (sığmıyorsa başlığı)
            last = cls_item.child(cls_item.childCount() - 1)
            tree.scrollToItem(last, QAbstractItemView.ScrollHint.EnsureVisible)
            tree.scrollToItem(cls_item, QAbstractItemView.ScrollHint.EnsureVisible)
        else:
            tree.scrollToItem(target, QAbstractItemView.ScrollHint.EnsureVisible)

    def _refresh_current_list_item(self):
        it = self.image_list.currentItem()
        if it:
            it.setData(ROLE_COUNT, len(self.boxes))
        self._update_progress()

    # =================================================================
    #  İstatistik
    # =================================================================
    def refresh_stats(self):
        scroll = self.stats_tree.verticalScrollBar().value()
        self.stats_tree.clear()
        if not self.project:
            return
        st = self.project.stats()
        self.card_boxes.set_value(st["toplam_kutu"])
        self.card_photos.set_value(st["etiketli_resim"])
        n_all = len(self.images)
        self.stats_summary.setText(f"{n_all} fotoğrafın {st['etiketli_resim']} tanesi etiketli · "
                                   "fotoğraflar tekil sayılır")
        sel = self.sel
        self.stats_delegate.set_names(
            list(st["siniflar"]), [v for i in st["siniflar"].values() for cnt in i["attr"].values() for v in cnt])
        big = max([1] + [i["toplam"] for i in st["siniflar"].values()])
        big_photo = max([1] + [i["foto"] for i in st["siniflar"].values()])
        self.stats_delegate.count_digits = len(str(big))
        self.stats_delegate.photo_digits = len(str(big_photo))

        def row(kind, text, data, count=None, key="", dot=None, state=None, photos=None):
            it = QTreeWidgetItem([text])
            it.setData(0, W.ROLE_PHOTOS, photos)
            it.setData(0, Qt.ItemDataRole.UserRole, data)
            it.setData(0, W.ROLE_KIND, kind)
            it.setData(0, W.ROLE_COUNT, count)
            it.setData(0, W.ROLE_KBD, key or "")
            it.setData(0, W.ROLE_DOT, dot)
            it.setData(0, W.ROLE_STATE, state)
            return it

        for cls, info in st["siniflar"].items():
            total = info["toplam"]
            c = self.project.get_class(cls) or {}
            on = bool(sel and sel.cls == cls)
            top = row("class", cls, (cls, None, None), info["toplam"], c.get("kisayol", ""),
                      self.project.color(cls), "active" if on and not sel.attrs else None,
                      photos=info["foto"])
            top.setToolTip(0, f"{cls}\n{info['toplam']} etiket · {info['foto']} fotoğraf\nTıkla: aktif etiket yap")
            top.setData(0, W.ROLE_EXPANDABLE, bool(info["attr"]))
            if not info["attr"]:                     # seçeneksiz sınıf: fotoğraflar doğrudan altında
                self._make_photo_owner(top, (cls, None, None), info["toplam"])
            flat = len(info["attr"]) == 1            # tek özellik: seçenekler doğrudan sınıfın altında
            for attr, counts in info["attr"].items():
                a_def = self.project.get_attr(cls, attr) or {}
                keys = a_def.get("kisayollar", {})
                waiting = on and sel.pending == attr
                parent = top
                if not flat:
                    parent = row("attr", attr + ("  · tuşla seç" if waiting else ""), (cls, None, None),
                                 state="pending" if waiting else None)
                    top.addChild(parent)
                for val, n in counts.items():
                    n_photo = info["attr_foto"].get(attr, {}).get(val, 0)
                    chosen = on and sel.attrs.get(attr) == val
                    # tam tuş sırası: önce sınıfın tuşu, sonra seçeneğin (ör. 1 sonra 2)
                    cls_key, opt_key = c.get("kisayol", ""), keys.get(val, "")
                    v_item = row("option", val, (cls, attr, val), n,
                                 f"{cls_key}\t{opt_key}" if cls_key and opt_key else "",
                                 state="active" if chosen else ("zero" if n == 0 else None), photos=n_photo)
                    v_item.setData(0, W.ROLE_SHARE, n / total if total else 0)
                    v_item.setToolTip(0, f"{cls} › {val}\n{n} etiket · {n_photo} fotoğraf\nTıkla: aktif etiket yap")
                    self._make_photo_owner(v_item, (cls, attr, val), n)
                    parent.addChild(v_item)
            self.stats_tree.addTopLevelItem(top)
            if info["attr"] and cls not in self.stats_closed:
                top.setExpanded(True)
                for i in range(top.childCount()):
                    if top.child(i).data(0, W.ROLE_KIND) == "attr":
                        top.child(i).setExpanded(True)
        # fotoğraf listesi açık olanları geri aç (açılınca doldurulur)
        for item in self._stats_items():
            if item.data(0, ROLE_KEY) in self.stats_open:
                item.setExpanded(True)
        self._mark_zoom()
        self._mark_current_photo(scroll=False)
        self.stats_tree.verticalScrollBar().setValue(scroll)
        if self.browse:
            self._update_title()
        self._fit_timer.start()

    def _on_stats_clicked(self, item, _col):
        kind = item.data(0, W.ROLE_KIND)
        if kind == "option" and item.data(0, W.ROLE_ZOOM) is not None and item.isExpanded():
            pos = self.stats_tree.viewport().mapFromGlobal(QCursor.pos())
            area = self.stats_delegate.zoom_rect(self.stats_tree.visualItemRect(item)).adjusted(-4, -4, 4, 4)
            if area.contains(pos.toPointF()):
                return self.toggle_zoom(item.data(0, ROLE_KEY))
        if item.data(0, W.ROLE_EXPANDABLE):
            pos = self.stats_tree.viewport().mapFromGlobal(QCursor.pos())
            area = self.stats_delegate.chevron_rect(kind, self.stats_tree.visualItemRect(item))
            if area.contains(pos.toPointF()):
                item.setExpanded(not item.isExpanded())
                return
        photo = item.data(0, ROLE_PHOTO)
        if photo:
            return self.start_browse(item.parent().data(0, ROLE_KEY), photo)
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if data:
            cls, attr, val = data
            if attr and self.project.get_attr(cls, attr) and val in self.project.get_attr(cls, attr)["secenekler"]:
                self.set_active(cls, attr, val)
            else:
                self.set_active(cls)

    # =================================================================
    #  Etikete göre gezinme (istatistikte seçeneğin solundaki ok)
    # =================================================================
    @staticmethod
    def _make_photo_owner(item, key, n):
        item.setData(0, ROLE_KEY, key)
        item.setData(0, W.ROLE_EXPANDABLE, bool(n))
        if n:
            item.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)
            item.setToolTip(0, "Soldaki oka tıkla: bu etiketli fotoğraflar.\n"
                               "Bir fotoğrafa tıklayınca A / D sadece bunlarda gezer.")

    def _stats_items(self):
        """İstatistik ağacındaki tüm satırlar (liste olarak, gezerken ağaç değişebilir)."""
        out, stack = [], [self.stats_tree.topLevelItem(i) for i in range(self.stats_tree.topLevelItemCount())]
        while stack:
            item = stack.pop(0)
            out.append(item)
            stack[:0] = [item.child(i) for i in range(item.childCount())]
        return out

    @staticmethod
    def _browse_label(key):
        cls, _attr, val = key
        return f"{cls} › {val}" if val else cls

    def _photos_for(self, key):
        """Bu etiketli kutusu olan fotoğraflar (liste sırasıyla): [(ad, kutu sayısı)]"""
        cls, attr, val = key
        out = []
        for name in self.images:
            n = sum(1 for b in self.project.get_boxes(name) if b["sinif"] == cls and (
                attr is None or (b.get("attributeler", {}).get(attr) or UNSET) == val))
            if n:
                out.append((name, n))
        return out

    def _on_stats_expanded(self, item):
        self._fit_timer.start()
        if item.data(0, W.ROLE_KIND) == "class":
            self.stats_closed.discard(item.text(0))
        key = item.data(0, ROLE_KEY)
        if not key or not self.project:
            return
        self.stats_open.add(key)
        if item.childCount():
            return
        photos = self._photos_for(key)
        for name, n in photos:
            p = QTreeWidgetItem([name])
            p.setData(0, W.ROLE_KIND, "photo")
            p.setData(0, W.ROLE_COUNT, n)
            p.setData(0, ROLE_PHOTO, name)
            p.setToolTip(0, f"{name}\nTıkla: aç — A / D ile '{self._browse_label(key)}' fotoğraflarında gezin")
            item.addChild(p)
        if not photos:
            item.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.DontShowIndicator)
        self._mark_current_photo(scroll=False)

    def _on_stats_collapsed(self, item):
        self._fit_timer.start()
        if item.data(0, W.ROLE_KIND) == "class" and not item.data(0, ROLE_KEY):
            self.stats_closed.add(item.text(0))
        key = item.data(0, ROLE_KEY)
        if key:
            self.stats_open.discard(key)
            if key == self.zoom_key:
                self.toggle_zoom(key)
            if key == self.browse:
                self.end_browse()

    def _mark_current_photo(self, scroll=True):
        """İstatistikteki fotoğraf satırlarında açık olanı vurgular."""
        target = None
        for item in self._stats_items():
            name = item.data(0, ROLE_PHOTO)
            if name:
                on = name == self.current
                in_browse = on and item.parent().data(0, ROLE_KEY) == self.browse
                item.setData(0, W.ROLE_STATE, "browse" if in_browse else ("current" if on else None))
                if in_browse:
                    target = item
        if scroll and target is not None:
            self.stats_tree.scrollToItem(target)

    def _show_image(self, name):
        """Fotoğrafı açar; soldaki filtre gizliyorsa filtreyi 'Tüm fotoğraflar' yapar."""
        def row_of():
            return next((i for i in range(self.image_list.count())
                         if self.image_list.item(i).data(Qt.ItemDataRole.UserRole) == name), None)
        row = row_of()
        if row is None and self.search.text():
            self.search.clear()
            row = row_of()
        if row is None and self.filter.currentIndex() != 0:
            self.filter.setCurrentIndex(0)
            row = row_of()
        if row is not None:
            self.image_list.setCurrentRow(row)
            self.image_list.scrollToItem(self.image_list.item(row))

    def start_browse(self, key, name):
        if not key:
            return
        self.browse = key
        self.btn_browse.show()
        if name == self.current:
            self._update_title()
            self._mark_current_photo()
        else:
            self._show_image(name)
        self.statusBar().showMessage(
            f"'{self._browse_label(key)}' fotoğraflarında geziniyorsunuz — A / D. "
            "Bitirmek için üstteki filtrenin × düğmesine basın ya da oku kapatın.", 6000)

    def end_browse(self):
        if not self.browse:
            return
        self.browse = None
        self.btn_browse.hide()
        if self.zoom_key:
            self.zoom_key = None
            self._mark_zoom()
            self._apply_zoom()
        self._mark_current_photo(scroll=False)
        self._update_title()
        self.statusBar().showMessage("Etikete göre gezinme bitti — A / D tüm fotoğraflarda gezer.", 3000)

    # ---------- yakın bakış (seçeneğin fotoğraf listesi açıkken okun yanındaki kutucuk) ----------
    def toggle_zoom(self, key):
        """Kutucuk: açıkken fotoğrafta sadece bu etiketin yeri (50 px payla) büyütülüp gösterilir.
        Açılınca o etiketin fotoğraflarında gezinme de başlar — A / D ile hızlıca kontrol edilir."""
        if not key:
            return
        if self.zoom_key == key:
            self.zoom_key = None
            self.statusBar().showMessage("Yakın bakış kapandı — fotoğrafın tamamı gösteriliyor.", 3000)
        else:
            self.zoom_key = key
            if self.browse != key:
                names = [n for n, _ in self._photos_for(key)]
                if names:
                    self.start_browse(key, self.current if self.current in names else names[0])
            self.statusBar().showMessage(
                f"Yakın bakış: '{self._browse_label(key)}' — sadece etiketin yeri gösteriliyor, "
                "A / D ile hızlıca geç.", 6000)
        self._mark_zoom()
        self._apply_zoom()

    def _mark_zoom(self):
        """İstatistikte fotoğraf listesi olan seçeneklere yakın bakış kutucuğu koyar / işaretler."""
        for item in self._stats_items():
            key = item.data(0, ROLE_KEY)
            if key and item.data(0, W.ROLE_KIND) == "option" and item.data(0, W.ROLE_EXPANDABLE):
                item.setData(0, W.ROLE_ZOOM, key == self.zoom_key)
        self.stats_sticky.update()

    def _update_sticky(self):
        """Ağacın tepesinde bir fotoğraf listesinin ortası varsa, o listenin seçenek satırını üste yapıştırır."""
        tree = self.stats_tree
        item = tree.itemAt(QPoint(20, 0))
        if item is not None and item.data(0, ROLE_PHOTO):
            owner = item.parent()
        elif item is not None and item.isExpanded() and item.childCount()                 and tree.visualItemRect(item).top() < 0:
            owner = item          # satırın üstü yukarı kaçmaya başladı: hemen yapışsın
        else:
            owner = None
        if owner is None or owner.data(0, W.ROLE_KIND) != "option" or not owner.isExpanded():
            self._sticky_item = None
            self.stats_sticky.show_for(None, 0)
            return
        # listenin sonu gelince alttaki satır yapışkanı yukarı itsin
        h = self.stats_delegate.row_height("option")
        bottom = tree.visualItemRect(owner.child(owner.childCount() - 1)).bottom() + 1
        self._sticky_item = owner
        self.stats_sticky.show_for(tree.indexFromItem(owner), min(0, bottom - h))

    def _on_sticky_clicked(self, area):
        owner = self._sticky_item
        if owner is None:
            return
        if area == "zoom":
            self.toggle_zoom(owner.data(0, ROLE_KEY))
        elif area == "chevron":
            owner.setExpanded(False)
            self.stats_tree.scrollToItem(owner)
        else:
            self.stats_tree.scrollToItem(owner, QAbstractItemView.ScrollHint.PositionAtTop)
        self._sticky_timer.start()

    def _zoom_rect(self, key, boxes):
        """Bu etiketli kutuları kapsayan alan, her yandan 50 px pay ile (resim koordinatı) ya da None."""
        cls, attr, val = key
        hits = [b for b in boxes if b["sinif"] == cls and (
            attr is None or (b.get("attributeler", {}).get(attr) or UNSET) == val)]
        if not hits:
            return None
        pad = 50
        return (min(min(b["x1"], b["x2"]) for b in hits) - pad, min(min(b["y1"], b["y2"]) for b in hits) - pad,
                max(max(b["x1"], b["x2"]) for b in hits) + pad, max(max(b["y1"], b["y2"]) for b in hits) + pad)

    def _apply_zoom(self):
        rect = self._zoom_rect(self.zoom_key, self.boxes) if self.zoom_key and self.current_image else None
        self.canvas.set_focus(rect, self._browse_label(self.zoom_key) if rect else "")

    def _browse_step(self, d):
        names = [n for n, _ in self._photos_for(self.browse)]
        label = self._browse_label(self.browse)
        if not names:
            self.end_browse()
            self.statusBar().showMessage(f"'{label}' etiketli fotoğraf kalmadı — gezinme bitti.", 4000)
            return
        if self.current in names:
            i = names.index(self.current) + d
        else:   # bu fotoğraftan etiket kaldırıldı: genel sıraya göre bir sonraki / önceki
            order = {n: k for k, n in enumerate(self.images)}
            cur = order.get(self.current, -1)
            after = [k for k, n in enumerate(names) if order[n] > cur]
            first_after = after[0] if after else len(names)
            i = first_after if d > 0 else first_after - 1
        if 0 <= i < len(names):
            self._show_image(names[i])
        else:
            edge = "Son" if d > 0 else "İlk"
            self.statusBar().showMessage(f"{edge} '{label}' fotoğrafı ({len(names)} fotoğraf).", 3000)

    def _on_list_pressed(self, item):
        self.list_active = True
        # soldan bu etikette olmayan bir fotoğraf seçildi -> normal gezinmeye dön
        if self.browse and item.data(Qt.ItemDataRole.UserRole) not in dict(self._photos_for(self.browse)):
            self.end_browse()

    # =================================================================
    #  İçe / Dışa aktar
    # =================================================================
    def import_cvat(self, path=None):
        if not path:
            path, _ = QFileDialog.getOpenFileName(self, "CVAT XML seç", "", "XML (*.xml)")
        if not path:
            return
        try:
            labels, images = read_cvat(path)
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "Hata", f"XML okunamadı:\n{e}")
            return
        existing = set(self.project.list_images())
        with_boxes = {k: v for k, v in images.items() if v["kutular"]}
        found = {k: v for k, v in with_boxes.items() if k in existing}
        missing = len(with_boxes) - len(found)
        n_boxes = sum(len(v["kutular"]) for v in found.values())
        msg = (f"{len(labels)} sınıf tanımı bulundu (eksik olanlar eklenecek).\n"
               f"{len(found)} fotoğrafta toplam {n_boxes} kutu içe aktarılacak.\n")
        if missing:
            msg += (f"\nUYARI: Kutusu olan {missing} fotoğraf proje klasöründe yok, atlanacak.\n"
                    "(Önce o fotoğrafları ekleyip tekrar deneyin.)\n")
        msg += "\nBu fotoğraflarda mevcut kutular XML'dekilerle DEĞİŞTİRİLECEK. Devam edilsin mi?"
        if QMessageBox.question(self, "CVAT içe aktar", msg) != QMessageBox.StandardButton.Yes:
            return
        merge_labels(self.project, labels)
        for name, data in found.items():
            self.project.set_boxes(name, data["genislik"], data["yukseklik"], data["kutular"])
        self.current_image = None
        self.apply_shortcuts()
        self.refresh_image_list(select=self.current)
        self.refresh_stats()
        QMessageBox.information(self, "Tamam", f"{n_boxes} kutu içe aktarıldı.")

    def import_segmentation(self, path=None, folder=False):
        """SAM vb. segmentasyon çıktısı: maskeler mevcut etiketlerle eşleştirilip poligon olarak eklenir."""
        if not self.project:
            return
        if not path:
            if folder:
                path = QFileDialog.getExistingDirectory(self, "Segmentasyon çıktısı klasörü seç")
            else:
                path, _ = QFileDialog.getOpenFileName(
                    self, "Segmentasyon çıktısı seç", "",
                    "Segmentasyon (*.json *.xml *.txt *.png *.bmp *.tif *.tiff);;Tüm dosyalar (*)")
        if not path:
            return

        def progress(text):
            self.statusBar().showMessage(text)
            QApplication.processEvents()

        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            src = seg_import.load(self.project, path, progress)
        except Exception as e:  # noqa: BLE001
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(self, "Hata", f"Okunamadı:\n{e}")
            return
        QApplication.restoreOverrideCursor()
        self.statusBar().clearMessage()
        if not src.count:
            text = "Bu kaynakta projedeki fotoğraflara ait maske / poligon bulunamadı."
            if src.orphans:
                text += (f"\n\n{len(src.orphans)} fotoğraf adı projede yok "
                         f"(ör. {', '.join(sorted(src.orphans)[:3])}).")
            if src.warnings:
                text += "\n\n" + "\n".join(src.warnings[:8])
            QMessageBox.information(self, "Segmentasyon içe aktar", text)
            return
        dlg = SegImportDialog(self.project, src, self)
        if dlg.exec() != SegImportDialog.DialogCode.Accepted:
            return
        result = dlg.result_plan()
        n = seg_import.apply(self.project, src, result)
        self.current_image = None
        self.sel.validate()
        self.apply_shortcuts()
        self.refresh_image_list(select=self.current)
        self.refresh_stats()
        QMessageBox.information(
            self, "Tamam",
            f"{n} fotoğraf güncellendi: {result['eslesen']} etikete poligon eklendi, "
            f"{result['yeni']} yeni etiket.\n\nYanlış olanları düzeltmek için soldaki filtreden "
            "fotoğrafları gez; poligona sağ tıklayıp düzenleyebilirsin.")

    def open_stats(self):
        if self.project:
            StatsDialog(self.project, self).exec()

    def export(self):
        dlg = ExportDialog(self.project, self)
        if dlg.exec() != ExportDialog.DialogCode.Accepted:
            return
        opts = dlg.options()
        out = opts.pop("out_dir")

        def progress(text):
            self.statusBar().showMessage(text)
            QApplication.processEvents()

        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            ex = Exporter(self.project, out, progress=progress, **opts)
            if not ex.images:
                QApplication.restoreOverrideCursor()
                QMessageBox.warning(self, "Uyarı", "Aktarılacak etiketli fotoğraf yok.")
                return
            warnings = ex.run(dlg.formats())
        except Exception as e:  # noqa: BLE001
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(self, "Hata", f"Dışa aktarma başarısız:\n{e}")
            return
        QApplication.restoreOverrideCursor()
        self.statusBar().showMessage("Dışa aktarma tamamlandı.", 5000)
        only_crops = dlg.formats() == ["kirp"]
        text = f"{len(ex.images)} fotoğraf işlendi." if only_crops \
            else f"{len(ex.images)} fotoğraf dışa aktarıldı:\n{out}"
        if ex.notes:
            text += "\n\n" + "\n".join(ex.notes)
        if warnings:
            text += "\n\n" + "\n".join(warnings)
        box = QMessageBox(QMessageBox.Icon.Information, "Tamam", text, parent=self)
        crop_btn = None
        if ex.crop_count:
            crop_btn = box.addButton("Yeni projeyi aç", QMessageBox.ButtonRole.ActionRole)
        open_btn = box.addButton("Klasörü Aç", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Kapat", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if crop_btn is not None and box.clickedButton() == crop_btn:
            self.open_project(opts["crop_project"])
        elif box.clickedButton() == open_btn:
            os.startfile(opts["crop_project"] if only_crops else out)
