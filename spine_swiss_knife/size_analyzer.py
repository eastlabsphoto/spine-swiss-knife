"""Size Analyzer tab — how large is every image really drawn, and how much
can it shrink?  (logic in ``size_core``)

Layout: summary cards, a list with thumbnails on the left, and for the
selected image an Original | Optimized preview, a size slider and the
per-animation breakdown on the right.
"""

from __future__ import annotations

import os

from PySide6.QtCore import Qt, QSize
from PySide6.QtGui import QBrush, QColor, QIcon, QPixmap, QPainter
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QPushButton, QLabel,
    QTabWidget, QTreeWidget, QTreeWidgetItem, QHeaderView, QMessageBox,
    QSpinBox, QDoubleSpinBox, QCheckBox, QSplitter, QApplication, QComboBox,
    QFrame, QLineEdit, QSlider, QTableWidget, QTableWidgetItem, QProgressBar,
    QScrollArea, QToolButton,
)

from .i18n import tr, language_changed
from .spine_json import load_spine_json
from .size_core import (
    DEFAULTS, analyze_sizes, apply_size_plan, build_size_plan, summarize,
)
from . import spine_runtime
from .style import SURFACE0, SUBTEXT, TEXT, GREEN, RED, YELLOW, PEACH, CANVAS_BG

_BACKENDS = ("auto", "runtime", "python")
_FILTERS = ("all", "shrink", "upscaled", "hidden")
COL_IMAGE, COL_SIZE, COL_SCALE, COL_PCT, COL_NEW, COL_SAVING = range(6)
THUMB = 36
PREVIEW = 200


def _mb(pixels: int) -> str:
    return "%.1f MB" % (pixels * 4 / (1024 * 1024))


class _NumItem(QTreeWidgetItem):
    """Sorts numerically by the value stored in UserRole."""

    def __lt__(self, other):
        col = self.treeWidget().sortColumn() if self.treeWidget() else 0
        a = self.data(col, Qt.UserRole)
        b = other.data(col, Qt.UserRole)
        if a is not None and b is not None:
            return a < b
        return self.text(col).lower() < other.text(col).lower()


class _Card(QFrame):
    def __init__(self):
        super().__init__()
        self.setStyleSheet("QFrame { background: %s; border-radius: 6px; }" % SURFACE0)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(0)
        self.title = QLabel("")
        self.title.setStyleSheet("color: %s; font-size: 11px; background: transparent;" % SUBTEXT)
        self.value = QLabel("—")
        self.sub = QLabel("")
        self.sub.setStyleSheet("color: %s; font-size: 11px; background: transparent;" % SUBTEXT)
        for w in (self.title, self.value, self.sub):
            lay.addWidget(w)
        self.set("", "—")

    def set(self, title, value, sub="", color=TEXT):
        self.title.setText(title)
        self.value.setText(value)
        self.value.setStyleSheet(
            "color: %s; font-size: 18px; font-weight: bold; background: transparent;" % color)
        self.sub.setText(sub)


class _Preview(QLabel):
    def __init__(self):
        super().__init__()
        self.setAlignment(Qt.AlignCenter)
        self.setMinimumSize(PREVIEW, PREVIEW)
        self.setStyleSheet("background: %s; border-radius: 4px; color: %s;" % (CANVAS_BG, SUBTEXT))


class SizeAnalyzerTab:
    def __init__(self, tabs: QTabWidget, get_config, on_modified=None):
        self._get_config = get_config
        self._on_modified = on_modified
        self._tabs = tabs
        self._rows: list = []
        self._frames = 0
        self._images_dir = None
        self._backend_used = "python"
        self._filling = False
        self._pixmaps: dict = {}
        self._atlas_textures = None
        self._current = None

        self._page = QWidget()
        tabs.addTab(self._page, tr("size.tab"))
        layout = QVBoxLayout(self._page)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        self._info = QLabel(tr("size.info"))
        self._info.setWordWrap(True)
        self._info.setStyleSheet("color: %s;" % SUBTEXT)
        layout.addWidget(self._info)

        # ── toolbar ──
        bar = QHBoxLayout()
        self._analyze_btn = QPushButton(tr("size.analyze_btn"))
        self._analyze_btn.setProperty("role", "primary")
        self._analyze_btn.clicked.connect(self._analyze)
        bar.addWidget(self._analyze_btn)
        self._settings_btn = QToolButton()
        self._settings_btn.setCheckable(True)
        self._settings_btn.setText(tr("size.settings"))
        self._settings_btn.toggled.connect(self._toggle_settings)
        bar.addWidget(self._settings_btn)
        bar.addSpacing(12)
        self._filter = QComboBox()
        self._fill_filters()
        self._filter.currentIndexChanged.connect(self._apply_filter)
        bar.addWidget(self._filter)
        self._search = QLineEdit()
        self._search.setPlaceholderText(tr("size.search"))
        self._search.setClearButtonEnabled(True)
        self._search.textChanged.connect(self._apply_filter)
        self._search.setMaximumWidth(220)
        bar.addWidget(self._search)
        bar.addStretch()
        self._engine_label = QLabel("")
        self._engine_label.setStyleSheet("color: %s; font-size: 11px;" % SUBTEXT)
        bar.addWidget(self._engine_label)
        layout.addLayout(bar)

        # ── settings (collapsed) ──
        self._settings = QFrame()
        self._settings.setObjectName("sizeSettings")
        self._settings.setStyleSheet(
            "QFrame#sizeSettings { background: %s; border-radius: 6px; }" % SURFACE0)
        grid = QGridLayout(self._settings)
        grid.setContentsMargins(10, 8, 10, 8)
        self._labels = {}

        def add(row, col, key, widget):
            lbl = QLabel(tr(key))
            self._labels[key] = lbl
            grid.addWidget(lbl, row, col * 2)
            grid.addWidget(widget, row, col * 2 + 1)

        self._fps = QSpinBox()
        self._fps.setRange(1, 240)
        self._fps.setValue(int(DEFAULTS["fps"]))
        add(0, 0, "size.fps", self._fps)
        self._margin = QSpinBox()
        self._margin.setRange(0, 100)
        self._margin.setSuffix(" %")
        self._margin.setValue(int(DEFAULTS["margin"] * 100))
        add(0, 1, "size.margin", self._margin)
        self._step = QSpinBox()
        self._step.setRange(1, 50)
        self._step.setValue(DEFAULTS["step"])
        add(0, 2, "size.step", self._step)
        self._min_pct = QSpinBox()
        self._min_pct.setRange(1, 100)
        self._min_pct.setSuffix(" %")
        self._min_pct.setValue(DEFAULTS["min_percent"])
        add(1, 0, "size.min_pct", self._min_pct)
        self._skel_scale = QDoubleSpinBox()
        self._skel_scale.setRange(0.01, 10.0)
        self._skel_scale.setSingleStep(0.05)
        self._skel_scale.setDecimals(3)
        self._skel_scale.setValue(DEFAULTS["skeleton_scale"])
        add(1, 1, "size.skel_scale", self._skel_scale)
        self._mesh_pct = QSpinBox()
        self._mesh_pct.setRange(50, 100)
        self._mesh_pct.setValue(int(DEFAULTS["mesh_percentile"]))
        add(1, 2, "size.mesh_pct", self._mesh_pct)
        self._backend = QComboBox()
        self._fill_backends()
        add(2, 0, "size.backend", self._backend)
        self._skip_invisible = QCheckBox(tr("size.skip_invisible"))
        self._skip_invisible.setChecked(DEFAULTS["skip_invisible"])
        grid.addWidget(self._skip_invisible, 2, 2, 1, 2)
        self._install_btn = QPushButton(tr("size.install_runtime"))
        self._install_btn.clicked.connect(self._install_runtime)
        grid.addWidget(self._install_btn, 2, 4, 1, 2)
        self._runtime_label = QLabel("")
        self._runtime_label.setWordWrap(True)
        grid.addWidget(self._runtime_label, 3, 0, 1, 6)
        self._settings.setVisible(False)
        layout.addWidget(self._settings)

        # ── summary cards ──
        cards = QHBoxLayout()
        self._card_images, self._card_shrink, self._card_memory, self._card_warn = (
            _Card(), _Card(), _Card(), _Card())
        for c in (self._card_images, self._card_shrink, self._card_memory, self._card_warn):
            cards.addWidget(c, 1)
        layout.addLayout(cards)

        self._warn = QLabel("")
        self._warn.setStyleSheet("color: %s;" % YELLOW)
        self._warn.setWordWrap(True)
        self._warn.setVisible(False)
        layout.addWidget(self._warn)

        # ── list | detail ──
        split = QSplitter(Qt.Horizontal)
        self._tree = QTreeWidget()
        self._tree.setHeaderLabels(self._headers())
        self._tree.setRootIsDecorated(False)
        self._tree.setIconSize(QSize(THUMB, THUMB))
        self._tree.setSortingEnabled(True)
        self._tree.setUniformRowHeights(True)
        hdr = self._tree.header()
        hdr.setSectionResizeMode(QHeaderView.Interactive)
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(COL_IMAGE, QHeaderView.Stretch)
        for col in (COL_SIZE, COL_SCALE, COL_PCT, COL_NEW, COL_SAVING):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        self._tree.itemChanged.connect(self._item_changed)
        self._tree.currentItemChanged.connect(self._show_detail)
        split.addWidget(self._tree)

        detail = QWidget()
        dl = QVBoxLayout(detail)
        dl.setContentsMargins(8, 0, 0, 0)
        self._d_title = QLabel(tr("size.detail.empty"))
        self._d_title.setStyleSheet("font-size: 14px; font-weight: bold;")
        self._d_title.setWordWrap(True)
        dl.addWidget(self._d_title)
        self._d_where = QLabel("")
        self._d_where.setWordWrap(True)
        self._d_where.setStyleSheet("color: %s;" % SUBTEXT)
        dl.addWidget(self._d_where)

        mode_row = QHBoxLayout()
        self._mode = QComboBox()
        self._fill_modes()
        self._mode.currentIndexChanged.connect(self._refresh_preview)
        mode_row.addWidget(self._mode)
        mode_row.addStretch()
        dl.addLayout(mode_row)

        prev = QHBoxLayout()
        self._p_orig, self._p_opt = _Preview(), _Preview()
        self._p_orig_cap, self._p_opt_cap = QLabel(""), QLabel("")
        for pv, cap in ((self._p_orig, self._p_orig_cap), (self._p_opt, self._p_opt_cap)):
            col = QVBoxLayout()
            cap.setAlignment(Qt.AlignCenter)
            cap.setStyleSheet("color: %s;" % SUBTEXT)
            col.addWidget(pv, 1)
            col.addWidget(cap)
            prev.addLayout(col)
        dl.addLayout(prev, 1)

        size_row = QHBoxLayout()
        self._size_label = QLabel(tr("size.detail.export_size"))
        size_row.addWidget(self._size_label)
        self._size_slider = QSlider(Qt.Horizontal)
        self._size_slider.setRange(1, 100)
        self._size_slider.valueChanged.connect(self._slider_changed)
        size_row.addWidget(self._size_slider, 1)
        self._size_spin = QSpinBox()
        self._size_spin.setRange(1, 100)
        self._size_spin.setSuffix(" %")
        self._size_spin.valueChanged.connect(self._size_slider.setValue)
        size_row.addWidget(self._size_spin)
        self._reset_btn = QPushButton(tr("size.detail.reset"))
        self._reset_btn.clicked.connect(self._reset_percent)
        size_row.addWidget(self._reset_btn)
        dl.addLayout(size_row)

        self._bd_title = QLabel(tr("size.detail.breakdown"))
        self._bd_title.setStyleSheet("font-weight: bold;")
        dl.addWidget(self._bd_title)
        self._breakdown = QTableWidget(0, 2)
        self._breakdown.setHorizontalHeaderLabels(
            [tr("size.detail.animation"), tr("size.detail.scale")])
        self._breakdown.verticalHeader().setVisible(False)
        self._breakdown.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self._breakdown.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self._breakdown.setEditTriggers(QTableWidget.NoEditTriggers)
        self._breakdown.setSelectionMode(QTableWidget.NoSelection)
        dl.addWidget(self._breakdown, 1)
        self._detail_widgets = (self._mode, self._size_slider, self._size_spin, self._reset_btn)
        for w in self._detail_widgets:
            w.setEnabled(False)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(detail)
        split.addWidget(scroll)
        split.setStretchFactor(0, 1)
        split.setStretchFactor(1, 1)
        split.setSizes([640, 560])
        layout.addWidget(split, 1)

        # ── apply bar ──
        apply_row = QHBoxLayout()
        self._select_all_btn = QPushButton(tr("size.select_all"))
        self._select_all_btn.clicked.connect(lambda: self._set_all(Qt.Checked))
        apply_row.addWidget(self._select_all_btn)
        self._unselect_all_btn = QPushButton(tr("size.unselect_all"))
        self._unselect_all_btn.clicked.connect(lambda: self._set_all(Qt.Unchecked))
        apply_row.addWidget(self._unselect_all_btn)
        apply_row.addStretch()
        self._apply_btn = QPushButton(tr("size.apply_btn"))
        self._apply_btn.setProperty("role", "primary")
        self._apply_btn.setEnabled(False)
        self._apply_btn.clicked.connect(self._apply)
        apply_row.addWidget(self._apply_btn)
        layout.addLayout(apply_row)

        self._refresh_runtime()
        self._update_stats()
        language_changed.connect(self._retranslate)

    # ── texts ──

    @staticmethod
    def _headers():
        return [tr("size.tree.image"), tr("size.tree.size"), tr("size.tree.scale"),
                tr("size.tree.percent"), tr("size.tree.new_size"), tr("size.tree.saving")]

    def _fill_backends(self):
        idx = max(0, self._backend.currentIndex())
        self._backend.clear()
        for b in _BACKENDS:
            self._backend.addItem(tr("size.backend." + b), b)
        self._backend.setCurrentIndex(idx)

    def _fill_filters(self):
        idx = max(0, self._filter.currentIndex())
        self._filter.blockSignals(True)
        self._filter.clear()
        for f in _FILTERS:
            self._filter.addItem(tr("size.filter." + f), f)
        self._filter.setCurrentIndex(idx)
        self._filter.blockSignals(False)

    def _fill_modes(self):
        idx = max(0, self._mode.currentIndex())
        self._mode.blockSignals(True)
        self._mode.clear()
        self._mode.addItem(tr("size.mode.screen"), "screen")
        self._mode.addItem(tr("size.mode.pixels"), "pixels")
        self._mode.setCurrentIndex(idx)
        self._mode.blockSignals(False)

    def _retranslate(self):
        idx = self._tabs.indexOf(self._page)
        if idx >= 0:
            self._tabs.setTabText(idx, tr("size.tab"))
        self._info.setText(tr("size.info"))
        for key, lbl in self._labels.items():
            lbl.setText(tr(key))
        self._analyze_btn.setText(tr("size.analyze_btn"))
        self._settings_btn.setText(tr("size.settings"))
        self._search.setPlaceholderText(tr("size.search"))
        self._skip_invisible.setText(tr("size.skip_invisible"))
        self._install_btn.setText(tr("size.install_runtime"))
        self._select_all_btn.setText(tr("size.select_all"))
        self._unselect_all_btn.setText(tr("size.unselect_all"))
        self._size_label.setText(tr("size.detail.export_size"))
        self._reset_btn.setText(tr("size.detail.reset"))
        self._bd_title.setText(tr("size.detail.breakdown"))
        self._breakdown.setHorizontalHeaderLabels(
            [tr("size.detail.animation"), tr("size.detail.scale")])
        self._tree.setHeaderLabels(self._headers())
        self._fill_backends()
        self._fill_filters()
        self._fill_modes()
        self._refresh_runtime()
        self._update_stats()
        self._show_detail(self._tree.currentItem(), None)

    def _toggle_settings(self, on):
        self._settings.setVisible(on)

    # ── runtime ──

    def _refresh_runtime(self):
        st = spine_runtime.status()
        if st["ok"]:
            self._runtime_label.setText(tr("size.runtime.ok", versions=", ".join(st["versions"])))
            self._runtime_label.setStyleSheet("color: %s;" % GREEN)
            self._engine_label.setText(tr("size.engine.runtime"))
        else:
            self._runtime_label.setText(tr("size.runtime.missing", reason=st["reason"]))
            self._runtime_label.setStyleSheet("color: %s;" % YELLOW)
            self._engine_label.setText(tr("size.engine.python"))
        self._install_btn.setVisible(not st["ok"] and bool(st["node"]))

    def _install_runtime(self):
        if QMessageBox.question(
            None, tr("confirm.title"),
            tr("size.runtime.confirm", dir=str(spine_runtime.runtime_dir())),
        ) != QMessageBox.Yes:
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            spine_runtime.install_runtime()
        except Exception as e:
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(None, tr("err.title"), str(e))
            self._refresh_runtime()
            return
        QApplication.restoreOverrideCursor()
        self._refresh_runtime()

    # ── images ──

    def _pixmap(self, row):
        key = row["image"]
        if key in self._pixmaps:
            return self._pixmaps[key]
        pm = None
        if row.get("file") and os.path.isfile(row["file"]):
            pm = QPixmap(row["file"])
        else:
            if self._atlas_textures is None:
                self._atlas_textures = {}
                atlas = self._get_config("atlas")
                if atlas and os.path.isfile(atlas):
                    try:
                        from .spine_viewer_animation import load_atlas_textures
                        self._atlas_textures = load_atlas_textures(atlas)
                    except Exception:
                        self._atlas_textures = {}
            pm = self._atlas_textures.get(key)
        if pm is not None and pm.isNull():
            pm = None
        self._pixmaps[key] = pm
        return pm

    def _thumb(self, row):
        pm = self._pixmap(row)
        canvas = QPixmap(THUMB, THUMB)
        canvas.fill(QColor(CANVAS_BG))
        if pm is not None:
            s = pm.scaled(THUMB, THUMB, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            p = QPainter(canvas)
            p.drawPixmap((THUMB - s.width()) // 2, (THUMB - s.height()) // 2, s)
            p.end()
        return QIcon(canvas)

    # ── analysis ──

    def _analyze(self):
        json_path = self._get_config("json")
        if not json_path or not os.path.isfile(json_path):
            QMessageBox.critical(None, tr("err.title"), tr("err.no_json"))
            return
        images_dir = self._get_config("images")
        if images_dir and not os.path.isdir(images_dir):
            images_dir = None
        try:
            spine_data = load_spine_json(json_path)
        except Exception as e:
            QMessageBox.critical(None, tr("err.title"), tr("err.parse_json", error=e))
            return

        def progress(done, total):
            self._card_images.set(tr("size.card.images"), "%d / %d" % (done, total),
                                  tr("size.progress"))
            QApplication.processEvents()

        self._analyze_btn.setEnabled(False)
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            res = analyze_sizes(
                spine_data, images_dir,
                fps=self._fps.value(), margin=self._margin.value() / 100.0,
                step=self._step.value(), min_percent=self._min_pct.value(),
                skeleton_scale=self._skel_scale.value(),
                mesh_percentile=float(self._mesh_pct.value()),
                skip_invisible=self._skip_invisible.isChecked(),
                progress=progress,
                backend=self._backend.currentData() or "auto")
        except Exception as e:
            QMessageBox.critical(None, tr("err.title"), str(e))
            self._update_stats()
            return
        finally:
            QApplication.restoreOverrideCursor()
            self._analyze_btn.setEnabled(True)

        self._rows = res["images"]
        for r in self._rows:
            r["suggested"] = r.get("percent")
        self._images_dir = images_dir
        self._frames = res["frames"]
        self._backend_used = res["settings"].get("backend", "python")
        self._pixmaps = {}
        self._atlas_textures = None
        warnings = list(res["warnings"])
        if not images_dir:
            warnings.insert(0, tr("size.warn.no_images"))
        self._warn.setText("\n".join("• " + w for w in warnings))
        self._warn.setVisible(bool(warnings))
        self._fill_tree()
        self._update_stats()
        if self._tree.topLevelItemCount():
            self._tree.setCurrentItem(self._tree.topLevelItem(0))

    def _fill_tree(self):
        self._filling = True
        self._tree.setSortingEnabled(False)
        self._tree.clear()
        for r in self._rows:
            item = _NumItem(self._tree)
            item.setData(0, Qt.UserRole + 1, r["image"])
            item.setText(COL_IMAGE, r["image"])
            item.setIcon(COL_IMAGE, self._thumb(r))
            item.setData(COL_IMAGE, Qt.UserRole, r["image"].lower())
            item.setText(COL_SIZE, "%d × %d" % (r["width"], r["height"]))
            item.setData(COL_SIZE, Qt.UserRole, r["width"] * r["height"])
            if r["visible"] or r.get("hidden_at_setup"):
                item.setText(COL_SCALE, "%.2f×" % r["scale"])
                item.setData(COL_SCALE, Qt.UserRole, r["scale"])
                if r["scale"] > 1.0:
                    item.setForeground(COL_SCALE, QBrush(QColor(YELLOW)))
                    item.setToolTip(COL_SCALE, tr("size.tip.upscaled"))
            else:
                item.setText(COL_SCALE, "—")
                item.setData(COL_SCALE, Qt.UserRole, -1.0)
            if not r["visible"]:
                item.setForeground(COL_IMAGE, QBrush(QColor(SUBTEXT)))
                item.setToolTip(COL_IMAGE, tr("size.tip.hidden_at_setup")
                                if r.get("hidden_at_setup") else tr("size.never_visible"))
            self._set_percent(item, r)
            can = bool(r["visible"] and r["percent"] and r["percent"] < 100)
            item.setCheckState(COL_IMAGE, Qt.Checked if can else Qt.Unchecked)
        self._tree.setSortingEnabled(True)
        self._tree.sortItems(COL_SAVING, Qt.DescendingOrder)
        self._filling = False
        self._apply_filter()

    def _set_percent(self, item, r):
        pct = r.get("percent")
        if pct is None:
            item.setText(COL_PCT, "—")
            item.setText(COL_NEW, "")
            item.setText(COL_SAVING, "")
            item.setData(COL_PCT, Qt.UserRole, 101)
            item.setData(COL_NEW, Qt.UserRole, 0)
            item.setData(COL_SAVING, Qt.UserRole, -1.0)
            return
        item.setText(COL_PCT, "%d %%" % pct)
        item.setData(COL_PCT, Qt.UserRole, pct)
        item.setText(COL_NEW, "%d × %d" % (r["new_w"], r["new_h"]))
        item.setData(COL_NEW, Qt.UserRole, r["new_w"] * r["new_h"])
        before = r["width"] * r["height"]
        saving = 1 - (r["new_w"] * r["new_h"]) / before if before and pct < 100 else 0.0
        item.setText(COL_SAVING, "−%d %%" % round(saving * 100) if saving > 0 else "")
        item.setData(COL_SAVING, Qt.UserRole, saving)
        color = GREEN if saving >= 0.5 else (PEACH if saving > 0 else SUBTEXT)
        item.setForeground(COL_SAVING, QBrush(QColor(color)))

    def _row_for(self, item):
        if item is None:
            return None
        key = item.data(0, Qt.UserRole + 1)
        return next((r for r in self._rows if r["image"] == key), None)

    def _apply_filter(self, *_):
        mode = self._filter.currentData() or "all"
        text = self._search.text().strip().lower()
        for i in range(self._tree.topLevelItemCount()):
            item = self._tree.topLevelItem(i)
            r = self._row_for(item)
            show = r is not None
            if show and mode == "shrink":
                show = bool(r["visible"] and r.get("percent") and r["percent"] < 100)
            elif show and mode == "upscaled":
                show = r["scale"] > 1.0
            elif show and mode == "hidden":
                show = not r["visible"]
            if show and text:
                show = text in r["image"].lower()
            item.setHidden(not show)

    # ── detail ──

    def _show_detail(self, current, _previous):
        r = self._row_for(current)
        self._current = r
        self._breakdown.setRowCount(0)
        if r is None:
            self._d_title.setText(tr("size.detail.empty"))
            self._d_where.setText("")
            for w in self._detail_widgets:
                w.setEnabled(False)
            for pv, cap in ((self._p_orig, self._p_orig_cap), (self._p_opt, self._p_opt_cap)):
                pv.clear()
                cap.setText("")
            return
        self._d_title.setText(r["image"])
        w = r.get("where") or {}
        if r["visible"]:
            anim = w.get("animation") or tr("size.setup_pose")
            where = tr("size.detail.where", scale="%.2f" % r["scale"], anim=anim,
                       time="%.2f" % (w.get("time") or 0), slot=w.get("slot") or "",
                       skin=w.get("skin") or "default")
        elif r.get("hidden_at_setup"):
            where = tr("size.tip.hidden_at_setup")
        else:
            where = tr("size.never_visible")
        if r["scale"] > 1.0:
            where += "\n" + tr("size.tip.upscaled")
        self._d_where.setText(where)
        has_pct = r.get("percent") is not None
        for wdg in self._detail_widgets:
            wdg.setEnabled(has_pct or wdg is self._mode)
        for wdg in (self._size_slider, self._size_spin):
            wdg.blockSignals(True)
            wdg.setValue(int(r.get("percent") or 100))
            wdg.blockSignals(False)
        self._fill_breakdown(r)
        self._refresh_preview()

    def _fill_breakdown(self, r):
        items = sorted(r.get("per_animation", {}).items(), key=lambda kv: -kv[1])
        top = max((v for _k, v in items), default=0) or 1.0
        self._breakdown.setRowCount(len(items))
        for i, (anim, scale) in enumerate(items):
            name = tr("size.setup_pose") if anim == "(setup)" else anim
            self._breakdown.setItem(i, 0, QTableWidgetItem(name))
            bar = QProgressBar()
            bar.setRange(0, 1000)
            bar.setValue(int(1000 * scale / top))
            bar.setFormat("%.2f×" % scale)
            bar.setTextVisible(True)
            bar.setStyleSheet(
                "QProgressBar { background: %s; border: none; border-radius: 3px; color: %s;"
                " text-align: center; } QProgressBar::chunk { background: %s; border-radius: 3px; }"
                % (SURFACE0, TEXT, RED if scale > 1.0 else "#2f6f3a"))
            self._breakdown.setCellWidget(i, 1, bar)

    def _refresh_preview(self, *_):
        r = self._current
        if r is None:
            return
        pm = self._pixmap(r)
        pct = int(r.get("percent") or 100)
        new_w = max(1, round(r["width"] * pct / 100))
        new_h = max(1, round(r["height"] * pct / 100))
        self._p_orig_cap.setText(tr("size.detail.original", w=r["width"], h=r["height"]))
        self._p_opt_cap.setText(tr("size.detail.optimized", w=new_w, h=new_h, pct=pct))
        if pm is None:
            self._p_orig.setText(tr("size.detail.no_image"))
            self._p_opt.setText(tr("size.detail.no_image"))
            return
        mode = self._mode.currentData() or "screen"
        avail = max(PREVIEW, min(self._p_orig.width(), self._p_orig.height()) - 8)
        small = pm.scaled(new_w, new_h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        if mode == "screen" and r["scale"] > 0:
            # what the player sees at the largest drawn size, magnified
            disp_w = max(1, round(r["width"] * r["scale"]))
            disp_h = max(1, round(r["height"] * r["scale"]))
            orig_s = pm.scaled(disp_w, disp_h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            opt_s = small.scaled(disp_w, disp_h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            f = avail / max(disp_w, disp_h)
            out_w, out_h = max(1, round(disp_w * f)), max(1, round(disp_h * f))
            orig = orig_s.scaled(out_w, out_h, Qt.IgnoreAspectRatio, Qt.FastTransformation)
            opt = opt_s.scaled(out_w, out_h, Qt.IgnoreAspectRatio, Qt.FastTransformation)
        else:
            # file pixels: the optimized image blown back up to the original size
            f = min(1.0, avail / max(r["width"], r["height"])) if mode == "pixels" else \
                avail / max(r["width"], r["height"])
            out_w = max(1, round(r["width"] * f))
            out_h = max(1, round(r["height"] * f))
            orig = pm.scaled(out_w, out_h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            opt = small.scaled(r["width"], r["height"], Qt.IgnoreAspectRatio,
                               Qt.SmoothTransformation).scaled(
                out_w, out_h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        self._p_orig.setPixmap(orig)
        self._p_opt.setPixmap(opt)

    def _slider_changed(self, val):
        self._size_spin.blockSignals(True)
        self._size_spin.setValue(val)
        self._size_spin.blockSignals(False)
        r = self._current
        if r is None or r.get("percent") is None:
            return
        self._set_row_percent(r, val)

    def _reset_percent(self):
        r = self._current
        if r is not None and r.get("suggested") is not None:
            self._size_slider.setValue(int(r["suggested"]))

    def _set_row_percent(self, r, val):
        r["percent"] = val
        r["new_w"] = max(1, round(r["width"] * val / 100))
        r["new_h"] = max(1, round(r["height"] * val / 100))
        r["manual"] = val != r.get("suggested")
        item = self._tree.currentItem()
        self._filling = True
        if item is not None and self._row_for(item) is r:
            self._set_percent(item, r)
            item.setCheckState(COL_IMAGE, Qt.Checked if val < 100 and r["visible"]
                               else Qt.Unchecked)
        self._filling = False
        self._refresh_preview()
        self._update_stats()

    # ── selection / stats ──

    def _item_changed(self, _item, column):
        if not self._filling and column == COL_IMAGE:
            self._update_stats()

    def _set_all(self, state):
        self._filling = True
        for i in range(self._tree.topLevelItemCount()):
            item = self._tree.topLevelItem(i)
            r = self._row_for(item)
            if state == Qt.Checked and not (r and r.get("percent") and r["percent"] < 100):
                continue
            item.setCheckState(COL_IMAGE, state)
        self._filling = False
        self._update_stats()

    def _selected_rows(self) -> list:
        out = []
        for i in range(self._tree.topLevelItemCount()):
            item = self._tree.topLevelItem(i)
            if item.checkState(COL_IMAGE) == Qt.Checked:
                r = self._row_for(item)
                if r and r.get("percent") and r["percent"] < 100:
                    out.append(r)
        return out

    def _update_stats(self, frames=None):
        if frames is not None:
            self._frames = frames
        if not self._rows:
            self._card_images.set(tr("size.card.images"), "—", tr("size.default_stats"))
            self._card_shrink.set(tr("size.card.shrink"), "—")
            self._card_memory.set(tr("size.card.memory"), "—")
            self._card_warn.set(tr("size.card.warnings"), "—")
            self._apply_btn.setEnabled(False)
            self._apply_btn.setText(tr("size.apply_btn"))
            return
        sel = self._selected_rows()
        s = summarize(self._rows)
        before = s["pixels_before"]
        after = before - sum(r["width"] * r["height"] - r["new_w"] * r["new_h"] for r in sel)
        saving = (1 - after / before) * 100 if before else 0.0
        upscaled = sum(1 for r in self._rows if r["scale"] > 1.0)
        never = s["never_visible"]
        self._card_images.set(tr("size.card.images"), str(len(self._rows)),
                              tr("size.card.images_sub", frames=self._frames,
                                 engine=tr("size.backend." + self._backend_used)))
        shrinkable = sum(1 for r in self._rows
                         if r["visible"] and r.get("percent") and r["percent"] < 100)
        self._card_shrink.set(tr("size.card.shrink"), str(shrinkable),
                              tr("size.card.shrink_sub", selected=len(sel)),
                              GREEN if shrinkable else TEXT)
        self._card_memory.set(tr("size.card.memory"), "%s → %s" % (_mb(before), _mb(after)),
                              tr("size.card.memory_sub", saving="%.0f" % saving),
                              GREEN if saving > 0 else TEXT)
        warn_n = upscaled + never
        self._card_warn.set(tr("size.card.warnings"), str(warn_n),
                            tr("size.card.warnings_sub", upscaled=upscaled, never=never),
                            YELLOW if warn_n else TEXT)
        self._apply_btn.setText(tr("size.apply_count", count=len(sel), saving="%.0f" % saving)
                                if sel else tr("size.apply_btn"))
        self._apply_btn.setEnabled(bool(sel) and bool(self._images_dir))

    # ── apply ──

    def _apply(self):
        sel = self._selected_rows()
        images_dir = self._images_dir
        json_path = self._get_config("json")
        if not sel or not images_dir:
            return
        plan = build_size_plan(sel, images_dir)
        if not plan:
            QMessageBox.information(None, tr("size.tab"), tr("size.no_files"))
            return
        if QMessageBox.question(
            None, tr("confirm.title"),
            tr("size.confirm", count=len(plan),
               originals=os.path.join(images_dir, "_ORIGINALS")),
        ) != QMessageBox.Yes:
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            res = apply_size_plan(json_path, images_dir, plan)
        finally:
            QApplication.restoreOverrideCursor()
        if not res["json_saved"]:
            QMessageBox.critical(None, tr("err.title"), tr(
                "size.failed", error=res["save_error"] or "\n".join(res["errors"][:5])))
            return
        msg = tr("size.done", resized=res["resized"], json_updated=res["json_updated"],
                 backup=res["backup"] or "")
        if res["errors"]:
            msg += "\n\n" + "\n".join(res["errors"][:10])
        QMessageBox.information(None, tr("done.title"), msg)
        self._rows = []
        self._tree.clear()
        self._show_detail(None, None)
        self._update_stats()
        if self._on_modified:
            self._on_modified()
