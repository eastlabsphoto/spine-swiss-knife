"""Size Analyzer tab — measure how large every image is really drawn and
downscale the oversized ones (logic in ``size_core``)."""

from __future__ import annotations

import os

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QPushButton, QLabel,
    QTabWidget, QTreeWidget, QTreeWidgetItem, QHeaderView, QMessageBox,
    QSpinBox, QDoubleSpinBox, QCheckBox, QSplitter, QApplication, QComboBox,
)

from .i18n import tr, language_changed
from .spine_json import load_spine_json
from .size_core import (
    DEFAULTS, analyze_sizes, apply_size_plan, build_size_plan, summarize,
)
from . import spine_runtime

_BACKENDS = ("auto", "runtime", "python")

COL_IMAGE, COL_SIZE, COL_SCALE, COL_PCT, COL_NEW, COL_WHERE = range(6)


class _NumItem(QTreeWidgetItem):
    """Sorts numerically by the value stored in UserRole."""

    def __lt__(self, other):
        col = self.treeWidget().sortColumn() if self.treeWidget() else 0
        a = self.data(col, Qt.UserRole)
        b = other.data(col, Qt.UserRole)
        if a is not None and b is not None:
            return a < b
        return self.text(col).lower() < other.text(col).lower()


class SizeAnalyzerTab:
    def __init__(self, tabs: QTabWidget, get_config, on_modified=None):
        self._get_config = get_config
        self._on_modified = on_modified
        self._tabs = tabs
        self._rows: list = []
        self._filling = False

        self._page = QWidget()
        tabs.addTab(self._page, tr("size.tab"))
        layout = QVBoxLayout(self._page)
        layout.setContentsMargins(5, 5, 5, 5)

        self._info = QLabel(tr("size.info"))
        self._info.setWordWrap(True)
        layout.addWidget(self._info)

        grid = QGridLayout()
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
        self._skip_invisible = QCheckBox(tr("size.skip_invisible"))
        self._skip_invisible.setChecked(DEFAULTS["skip_invisible"])
        grid.addWidget(self._skip_invisible, 0, 6)
        self._backend = QComboBox()
        self._fill_backends()
        add(2, 0, "size.backend", self._backend)
        self._runtime_label = QLabel("")
        self._runtime_label.setWordWrap(True)
        grid.addWidget(self._runtime_label, 2, 2, 1, 4)
        self._install_btn = QPushButton(tr("size.install_runtime"))
        self._install_btn.clicked.connect(self._install_runtime)
        grid.addWidget(self._install_btn, 2, 6)
        grid.setColumnStretch(7, 1)
        layout.addLayout(grid)
        self._refresh_runtime()

        btn_row = QHBoxLayout()
        self._analyze_btn = QPushButton(tr("size.analyze_btn"))
        self._analyze_btn.clicked.connect(self._analyze)
        btn_row.addWidget(self._analyze_btn)
        self._apply_btn = QPushButton(tr("size.apply_btn"))
        self._apply_btn.setEnabled(False)
        self._apply_btn.clicked.connect(self._apply)
        btn_row.addWidget(self._apply_btn)
        self._select_all_btn = QPushButton(tr("size.select_all"))
        self._select_all_btn.clicked.connect(lambda: self._set_all(Qt.Checked))
        btn_row.addWidget(self._select_all_btn)
        self._unselect_all_btn = QPushButton(tr("size.unselect_all"))
        self._unselect_all_btn.clicked.connect(lambda: self._set_all(Qt.Unchecked))
        btn_row.addWidget(self._unselect_all_btn)
        btn_row.addStretch()
        layout.addLayout(btn_row)

        self._stats = QLabel(tr("size.default_stats"))
        self._stats.setStyleSheet("font-weight: bold; color: #6ec072;")
        self._stats.setWordWrap(True)
        layout.addWidget(self._stats)
        self._warn = QLabel("")
        self._warn.setStyleSheet("color: #e0a050;")
        self._warn.setWordWrap(True)
        self._warn.setVisible(False)
        layout.addWidget(self._warn)

        splitter = QSplitter(Qt.Vertical)
        self._tree = QTreeWidget()
        self._tree.setHeaderLabels(self._headers())
        self._tree.setSortingEnabled(True)
        self._tree.header().setSectionResizeMode(QHeaderView.Interactive)
        self._tree.header().setStretchLastSection(True)
        self._tree.setColumnWidth(COL_IMAGE, 260)
        self._tree.itemChanged.connect(self._item_changed)
        self._tree.itemDoubleClicked.connect(self._edit_item)
        self._tree.currentItemChanged.connect(self._show_breakdown)
        splitter.addWidget(self._tree)
        self._detail = QTreeWidget()
        self._detail.setHeaderLabels([tr("size.detail.animation"),
                                      tr("size.detail.scale")])
        self._detail.setSortingEnabled(True)
        self._detail.header().setSectionResizeMode(QHeaderView.Stretch)
        splitter.addWidget(self._detail)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)
        layout.addWidget(splitter, 1)

        language_changed.connect(self._retranslate)

    # ── texts ──

    @staticmethod
    def _headers():
        return [tr("size.tree.image"), tr("size.tree.size"), tr("size.tree.scale"),
                tr("size.tree.percent"), tr("size.tree.new_size"),
                tr("size.tree.where")]

    def _retranslate(self):
        idx = self._tabs.indexOf(self._page)
        if idx >= 0:
            self._tabs.setTabText(idx, tr("size.tab"))
        self._info.setText(tr("size.info"))
        for key, lbl in self._labels.items():
            lbl.setText(tr(key))
        self._skip_invisible.setText(tr("size.skip_invisible"))
        self._fill_backends()
        self._install_btn.setText(tr("size.install_runtime"))
        self._refresh_runtime()
        self._analyze_btn.setText(tr("size.analyze_btn"))
        self._apply_btn.setText(tr("size.apply_btn"))
        self._select_all_btn.setText(tr("size.select_all"))
        self._unselect_all_btn.setText(tr("size.unselect_all"))
        self._tree.setHeaderLabels(self._headers())
        self._detail.setHeaderLabels([tr("size.detail.animation"),
                                      tr("size.detail.scale")])
        if not self._rows:
            self._stats.setText(tr("size.default_stats"))

    # ── runtime backend ──

    def _fill_backends(self):
        idx = max(0, self._backend.currentIndex())
        self._backend.clear()
        for b in _BACKENDS:
            self._backend.addItem(tr("size.backend." + b), b)
        self._backend.setCurrentIndex(idx)

    def _refresh_runtime(self):
        st = spine_runtime.status()
        if st["ok"]:
            self._runtime_label.setText(tr("size.runtime.ok", versions=", ".join(st["versions"])))
            self._runtime_label.setStyleSheet("color: #6ec072;")
        else:
            self._runtime_label.setText(tr("size.runtime.missing", reason=st["reason"]))
            self._runtime_label.setStyleSheet("color: #e0a050;")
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
            self._stats.setText(tr("size.progress", done=done, total=total))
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
            self._stats.setText(tr("size.default_stats"))
            return
        finally:
            QApplication.restoreOverrideCursor()
            self._analyze_btn.setEnabled(True)

        self._rows = res["images"]
        self._images_dir = images_dir
        self._fill_tree()
        warnings = list(res["warnings"])
        if not images_dir:
            warnings.insert(0, tr("size.warn.no_images"))
        self._warn.setText("\n".join("• " + w for w in warnings))
        self._warn.setVisible(bool(warnings))
        self._backend_used = res["settings"].get("backend", "python")
        self._update_stats(res["frames"])

    def _fill_tree(self):
        self._filling = True
        self._tree.setSortingEnabled(False)
        self._tree.clear()
        self._detail.clear()
        for r in self._rows:
            item = _NumItem(self._tree)
            item.setData(0, Qt.UserRole + 1, r["image"])
            item.setText(COL_IMAGE, r["image"])
            item.setData(COL_IMAGE, Qt.UserRole, r["image"].lower())
            item.setText(COL_SIZE, "%d × %d" % (r["width"], r["height"]))
            item.setData(COL_SIZE, Qt.UserRole, r["width"] * r["height"])
            if r["visible"] or r.get("hidden_at_setup"):
                item.setText(COL_SCALE, "%.3f" % r["scale"])
                item.setData(COL_SCALE, Qt.UserRole, r["scale"])
                w = r["where"] or {}
                anim = w.get("animation") or tr("size.setup_pose")
                where = "%s @ %.2fs" % (anim, w.get("time", 0))
                if w.get("skin") and w["skin"] != "default":
                    where += "  [%s]" % w["skin"]
                where += "  (%s)" % w.get("slot", "")
                if not r["visible"]:
                    where = tr("size.hidden_at_setup") + "  " + where
                    item.setToolTip(COL_WHERE, tr("size.tip.hidden_at_setup"))
                item.setText(COL_WHERE, where)
                if r["scale"] > 1.0:
                    item.setToolTip(COL_SCALE, tr("size.tip.upscaled"))
                    item.setForeground(COL_SCALE, QBrush(QColor("#e0c050")))
            else:
                item.setText(COL_SCALE, "—")
                item.setData(COL_SCALE, Qt.UserRole, -1.0)
                item.setText(COL_WHERE, tr("size.never_visible"))
            self._set_percent(item, r)
            can = bool(r["visible"] and r["percent"] and r["percent"] < 100)
            item.setCheckState(COL_IMAGE, Qt.Checked if can else Qt.Unchecked)
        self._tree.setSortingEnabled(True)
        self._tree.sortItems(COL_PCT, Qt.AscendingOrder)
        self._filling = False

    def _set_percent(self, item, r):
        pct = r.get("percent")
        if pct is None:
            item.setText(COL_PCT, "—")
            item.setData(COL_PCT, Qt.UserRole, 101)
            item.setText(COL_NEW, "")
            item.setData(COL_NEW, Qt.UserRole, 0)
            return
        item.setText(COL_PCT, "%d %%" % pct)
        item.setData(COL_PCT, Qt.UserRole, pct)
        item.setText(COL_NEW, "%d × %d" % (r["new_w"], r["new_h"]))
        item.setData(COL_NEW, Qt.UserRole, r["new_w"] * r["new_h"])

    def _row_for(self, item):
        key = item.data(0, Qt.UserRole + 1)
        return next((r for r in self._rows if r["image"] == key), None)

    def _edit_item(self, item, column):
        if column != COL_PCT:
            return
        r = self._row_for(item)
        if r is None:
            return
        from PySide6.QtWidgets import QInputDialog
        val, ok = QInputDialog.getInt(
            None, tr("size.edit.title"), tr("size.edit.label", image=r["image"]),
            int(r["percent"] or 100), 1, 100)
        if not ok:
            return
        r["percent"] = val
        r["new_w"] = max(1, round(r["width"] * val / 100))
        r["new_h"] = max(1, round(r["height"] * val / 100))
        r["manual"] = True
        self._filling = True
        self._set_percent(item, r)
        item.setCheckState(COL_IMAGE, Qt.Checked if val < 100 else Qt.Unchecked)
        self._filling = False
        self._update_stats()

    def _show_breakdown(self, current, _previous):
        self._detail.setSortingEnabled(False)
        self._detail.clear()
        r = self._row_for(current) if current else None
        if r:
            for anim, scale in r.get("per_animation", {}).items():
                it = _NumItem(self._detail)
                it.setText(0, anim)
                it.setData(0, Qt.UserRole, anim.lower())
                it.setText(1, "%.3f" % scale)
                it.setData(1, Qt.UserRole, scale)
        self._detail.setSortingEnabled(True)
        self._detail.sortItems(1, Qt.DescendingOrder)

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
            self._stats.setText(tr("size.default_stats"))
            self._apply_btn.setEnabled(False)
            return
        sel = self._selected_rows()
        s = summarize(self._rows)
        before = s["pixels_before"]
        after = before - sum(r["width"] * r["height"] - r["new_w"] * r["new_h"] for r in sel)
        saving = (1 - after / before) * 100 if before else 0.0
        upscaled = sum(1 for r in self._rows if r["scale"] > 1.0)
        self._stats.setText(tr(
            "size.stats", images=len(self._rows), selected=len(sel),
            never=s["never_visible"], upscaled=upscaled,
            saving="%.1f" % saving, frames=getattr(self, "_frames", 0),
            backend=tr("size.backend." + getattr(self, "_backend_used", "python"))))
        self._apply_btn.setEnabled(bool(sel) and bool(getattr(self, "_images_dir", None)))

    # ── apply ──

    def _apply(self):
        sel = self._selected_rows()
        images_dir = getattr(self, "_images_dir", None)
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
        self._detail.clear()
        self._update_stats()
        if self._on_modified:
            self._on_modified()
