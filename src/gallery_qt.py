# -*- coding: utf-8 -*-
"""LitheScape 壁纸画廊原生窗口（PyQt5）。

由 Rust 主程序释放到 ~/.cache/lithescape/ 后以 python3 启动，常驻运行。
数据/图片/设壁纸/收藏等全部走本地 HTTP 后端（Rust 提供）；本脚本只负责 UI。
视觉样式对齐早期浏览器版（gallery.rs 内嵌 HTML/CSS），配色/圆角/阴影/对齐一致。

进程间通信：监听 127.0.0.1:<ctrl_port> 的 QTcpServer，Rust 点托盘时发一行命令：
    show\tall      显示并切到「每日壁纸」（必应壁纸）
    show\tfav      显示并切到「我的收藏」
    quit           退出进程
窗口失焦即 hide()（保留图片在内存），再点托盘 show() 唤回，毫秒级。
"""
import sys
import re
import json
import os
import time
from datetime import date
import urllib.request
import subprocess
from PyQt5.QtCore import (
    Qt, QTimer, QUrl, QRect, QRectF, QPoint, QPointF, QEvent, pyqtSignal, QProcess, QObject,
    QRunnable, QThreadPool,
)
from PyQt5.QtGui import (
    QPixmap, QImage, QColor, QDesktopServices, QIcon, QCursor,
    QPainter, QPainterPath, QPen, QBrush, QFont,
)
from PyQt5.QtWidgets import (
    QApplication, QWidget, QLabel, QPushButton, QHBoxLayout, QVBoxLayout,
    QScrollArea, QGraphicsDropShadowEffect, QComboBox, QFrame, QGridLayout,
)
from PyQt5.QtNetwork import QTcpServer, QHostAddress

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 0
CTRL_PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 28765
BASE = "http://127.0.0.1:%d" % PORT

LIGHT = {
    "bg": "#eef1f4", "surface": "#ffffff", "text": "#1f2328", "muted": "#6b7280",
    "border": "#dfe3e8", "accent": "#2a7f9e", "accent2": "#1a8fb0",
    "btn": "#f4f6f8", "btn_hover": "#e7ebef", "thumb": "#e8ecf0",
    "navbg": (255, 255, 255, 220),
    "shadow": (20, 30, 45, 42),
    # 导入卡虚线框 + 加号：比 muted 浅、偏冷灰蓝，与画廊主色更协调。
    "addcard": "#aeb9c4", "addcard_fill": "#f4f7f9",
}
DARK = {
    "bg": "#111318", "surface": "#1b1e24", "text": "#e8eaed", "muted": "#9aa0a8",
    "border": "#2e323a", "accent": "#107c9e", "accent2": "#1a8fb0",
    "btn": "#262a31", "btn_hover": "#333842", "thumb": "#2a2e35",
    "navbg": (24, 26, 31, 210),
    "shadow": (0, 0, 0, 150),
    "addcard": "#596672", "addcard_fill": "#22272e",
}

# 窗口宽度 400；缩略图三行、每行 4 张。
# 高度按内容收紧：标题栏 32 + 大图(16:9 按宽 380 → 约 213，四边各留 GUTTER)
# + 底部栏 262 ≈ 527，避免大图上下空出大片留白。
WIN_W, WIN_H = 400, 527
# 小窗左右留白。
GUTTER = 10
# 缩略图网格：每行固定 4 张、固定显示 3 行，间距 10px。
THUMB_GAP = 10
THUMB_COLS = 4
THUMB_ROWS = 3
# 只给视口前后各一行预加载缩略图：收藏上百张时不再一次性读几百 MB 原图。
THUMB_BUFFER_ROWS = 1
THUMB_DISK_CACHE = os.path.expanduser("~/.cache/lithescape/thumbs")
# 自动更换：勾选框单独控制开关，下拉只保留时间预设，不再塞「从不」。
# (显示文字, 间隔, 单位)
FOV_PRESETS = [
    ("30秒", 30, "sec"),
    ("1分钟", 1, "min"),
    ("5分钟", 5, "min"),
    ("10分钟", 10, "min"),
    ("15分钟", 15, "min"),
    ("30分钟", 30, "min"),
    ("1小时", 1, "hour"),
    ("登录时", 0, "login"),
    ("唤醒时", 0, "wake"),
]
def http_get(path, timeout=6):
    with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
        return r.read()


def http_json(path, timeout=6):
    return json.loads(http_get(path, timeout).decode("utf-8"))


def _thumb_cache_path(key):
    """缩略图磁盘缓存：按壁纸 id 命名，二次打开收藏夹无需重读大原图。"""
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", key)[:80]
    return os.path.join(THUMB_DISK_CACHE, "qt_%s.jpg" % safe)


def heart_shape(size):
    """把 SVG 心形路径按 size 缩放成 QPainterPath（24x24 viewBox）。"""
    s = size / 24.0
    p = QPainterPath()
    p.moveTo(12 * s, 21.35 * s)
    p.lineTo(10.55 * s, 20.03 * s)
    p.cubicTo(5.4 * s, 15.36 * s, 2 * s, 12.28 * s, 2 * s, 8.5 * s)
    p.cubicTo(2 * s, 5.42 * s, 4.42 * s, 3 * s, 7.5 * s, 3 * s)
    p.cubicTo(9.24 * s, 3 * s, 10.91 * s, 3.81 * s, 12 * s, 5.09 * s)
    p.cubicTo(13.09 * s, 3.81 * s, 14.76 * s, 3 * s, 16.5 * s, 3 * s)
    p.cubicTo(19.58 * s, 3 * s, 22 * s, 5.42 * s, 22 * s, 8.5 * s)
    p.cubicTo(22 * s, 12.28 * s, 18.6 * s, 15.36 * s, 13.45 * s, 20.03 * s)
    p.lineTo(12 * s, 21.35 * s)
    p.closeSubpath()
    return p


def rounded_pixmap(pm, radius):
    """生成带透明圆角的 QPixmap（供 QGraphicsDropShadowEffect 按 alpha 投影）。"""
    out = QPixmap(pm.size())
    out.fill(Qt.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.Antialiasing)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, pm.width(), pm.height()), radius, radius)
    p.setClipPath(path)
    p.drawPixmap(0, 0, pm)
    p.end()
    return out


class NavButton(QPushButton):
    """紧凑圆形箭头：36px 半透明圆 + 16px SVG chevron，边界处整体灰透。"""

    def __init__(self, left, parent=None):
        super().__init__(parent)
        self.left = left
        self.hover = False
        self.setFixedSize(36, 36)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("上一张" if left else "下一张")
        self._c = LIGHT

    def set_colors(self, c):
        self._c = c
        self.update()

    def enterEvent(self, e):
        self.hover = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self.hover = False
        self.update()
        super().leaveEvent(e)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        # 和旧版浏览器 .nav:disabled 一致：到头后整个按钮（圆 + 箭头）一起灰透。
        if not self.isEnabled():
            p.setOpacity(0.25)
        circle = QRectF(0.5, 0.5, 35.0, 35.0)
        if self.hover and self.isEnabled():
            p.setBrush(QColor(self._c["btn_hover"]))
        else:
            p.setBrush(QColor(*self._c["navbg"]))
        p.setPen(QPen(QColor(self._c["border"]), 1))
        p.drawEllipse(circle)
        # 24x24 viewBox 的 SVG 缩放到 16x16，居中在 36px 圆内。
        s = 16.0 / 24.0
        ox = oy = 10.0
        pts = ([QPointF(16, 5), QPointF(8, 12), QPointF(16, 19)] if self.left
               else [QPointF(8, 5), QPointF(16, 12), QPointF(8, 19)])
        path = QPainterPath()
        first = pts[0]
        path.moveTo(ox + first.x() * s, oy + first.y() * s)
        for q in pts[1:]:
            path.lineTo(ox + q.x() * s, oy + q.y() * s)
        p.setPen(QPen(QColor(self._c["text"]), 1.8, Qt.SolidLine,
                      Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)


class HeartButton(QPushButton):
    """描边心形：未收藏半透明白填充+白描边，已收藏实心白，带投影。"""

    def __init__(self, size, parent=None, on=False):
        super().__init__(parent)
        self.hsize = size
        self.on = on
        self.setFixedSize(size, size)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("收藏 / 取消收藏")
        self.setFlat(True)

    def set_on(self, on):
        self.on = on
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        shape = heart_shape(self.hsize - 2)
        p.translate(1, 1)
        if self.on:
            p.setBrush(QBrush(QColor("#ffffff")))
        else:
            p.setBrush(QBrush(QColor(255, 255, 255, 76)))
        pen = QPen(QColor("#ffffff"), max(1.2, self.hsize / 13.0))
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)
        p.drawPath(shape)


class ThumbCard(QWidget):
    """缩略图卡片：16:9 cover 圆角、未选中半透明、选中蓝边、右下描边心形。"""

    def __init__(self, pm, active, fav, c, on_click, on_fav):
        super().__init__()
        self.pm = pm
        self.active = active
        self.fav = fav
        self.c = c
        self.on_click = on_click
        self.on_fav = on_fav
        # 缩略图保持系统默认箭头，不改成手型（用户要求鼠标样式不变化）

    def apply(self, pm, active, fav, c):
        self.pm, self.active, self.fav, self.c = pm, active, fav, c
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        w, h = self.width(), self.height()
        path = QPainterPath()
        path.addRoundedRect(QRectF(0, 0, w, h), 5, 5)
        if self.pm and not self.pm.isNull():
            # cover：按 16:9 容器比例裁剪居中
            pm = self.pm
            ratio = max(w / pm.width(), h / pm.height())
            src = QRect(int((pm.width() - w / ratio) / 2), int((pm.height() - h / ratio) / 2),
                        int(w / ratio), int(h / ratio))
            p.save()
            p.setClipPath(path)
            if not self.active:
                p.setOpacity(0.55)
            p.drawPixmap(QRect(0, 0, w, h), pm, src)
            p.restore()
        else:
            p.setClipPath(path)
            p.fillRect(self.rect(), QColor(self.c["thumb"]))
        if self.active:
            p.setClipPath(path)
            pen = QPen(QColor(self.c["accent"]), 2)
            p.setPen(pen)
            p.drawRect(QRect(1, 1, w - 2, h - 2))
        # 右下角心形角标（直接绘制，不创建子控件）
        fs = max(10, min(14, int(w * 0.16)))
        geo = heart_shape(fs - 2)
        p.save()
        p.translate(w - fs - 2, h - fs - 2)
        if self.fav:
            p.setBrush(QBrush(QColor("#ffffff")))
        else:
            p.setBrush(QBrush(QColor(255, 255, 255, 76)))
        p.setPen(QPen(QColor("#ffffff"), max(1.1, fs / 13.0)))
        p.drawPath(geo)
        p.restore()

    def mousePressEvent(self, e):
        # 先记下位置，松开时再判定点击，避免横向拖动时误切图/误收藏。
        self._press_pos = e.pos()

    def mouseReleaseEvent(self, e):
        pos = getattr(self, "_press_pos", None)
        self._press_pos = None
        if pos is None or (e.pos() - pos).manhattanLength() > 6:
            return
        # 右下角心形区域点收藏，其余点切图
        fs = max(10, min(14, int(self.width() * 0.16)))
        hx, hy = self.width() - fs - 2, self.height() - fs - 2
        if hx <= pos.x() <= hx + fs and hy <= pos.y() <= hy + fs:
            self.on_fav()
        else:
            self.on_click()


class ThumbLoadSignals(QObject):
    """后台缩略图加载的信号载体（QRunnable 不是 QObject，需独立承载信号）。"""
    loaded = pyqtSignal(str, int, object)   # (key, gen, QImage)


class ThumbLoadTask(QRunnable):
    """在线程池里下载并解码缩略图，产出小 QImage，通过信号回传主线程。

    QPixmap 只能在 GUI 线程使用，所以后台只做 HTTP + QImage 解码/缩放，
    主线程收到 QImage 后再转 QPixmap 填充卡片。这样大量图片时主线程零阻塞。
    """

    def __init__(self, idx, key, gen, tw, signals):
        super().__init__()
        self.idx = idx
        self.key = key
        self.gen = gen
        self.tw = tw
        self.signals = signals
        self.setAutoDelete(True)

    def run(self):
        empty = QImage()
        cache_path = _thumb_cache_path(self.key)
        # 命中磁盘缓存时直接回填，不再读几百 MB 的原图。
        try:
            cached = QImage(cache_path)
            if not cached.isNull() and cached.width() >= 48:
                self.signals.loaded.emit(self.key, self.gen, cached)
                return
        except Exception:
            pass
        try:
            data = http_get("/img/%d.jpg" % self.idx, timeout=15)
            img = QImage()
            if not img.loadFromData(data):
                self.signals.loaded.emit(self.key, self.gen, empty)
                return
            th = max(1, int(self.tw * 9 / 16))
            small = img.scaled(self.tw, th, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            # 缓存缩略图本身（约几 KB），下次启动/切视图无需重读原图。
            try:
                os.makedirs(THUMB_DISK_CACHE, exist_ok=True)
                tmp = cache_path + ".tmp"
                if small.save(tmp, "JPEG", 85):
                    os.replace(tmp, cache_path)
            except Exception:
                pass
            self.signals.loaded.emit(self.key, self.gen, small)
        except Exception:
            # 失败也要发信号，让主线程清掉 in-flight 标记，下次弹窗可重试。
            self.signals.loaded.emit(self.key, self.gen, empty)


class NativeFileDialog(QObject):
    """调用 deepin 系统原生文件对话框（dde-file-dialog）一次多选。

    本机 dxcb 平台插件与 PyQt5 内置 Qt 库版本不匹配，QFileDialog 的原生通道失效，
    弹出的会是 Qt 自绘对话框。deepin 文件管理器提供 DBus 原生对话框接口，
    这里直接走该接口，弹的是真正的系统文件管理器窗口（带左侧目录树）。
    用 QProcess 异步跑 gdbus monitor 监听 finished 信号，不阻塞 Qt 事件循环。
    """
    filesSelected = pyqtSignal(list)
    cancelled = pyqtSignal()

    DEST = "com.deepin.filemanager.filedialog"
    MGR = "/com/deepin/filemanager/filedialogmanager"
    MGR_IF = "com.deepin.filemanager.filedialogmanager"
    DLG_IF = "com.deepin.filemanager.filedialog"

    def __init__(self, parent=None):
        super().__init__(parent)
        self.monitor = None
        self.dialog_path = None
        self.key = None
        self._done = False

    @staticmethod
    def _call(path, method, *args, timeout=8):
        cmd = ["gdbus", "call", "--session", "--dest", NativeFileDialog.DEST,
               "--object-path", path, "--method", method] + list(args)
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            return r.stdout.strip(), r.stderr.strip()
        except Exception as e:
            return "", str(e)

    @staticmethod
    def _gv(s):
        # gdbus 返回形如 (objectpath '/com/...',)，取出路径
        m = re.search(r"objectpath '([^']+)'", s)
        return m.group(1) if m else s.strip("'() ")

    def open(self, title="选择本地壁纸（可多选）", directory=""):
        import re as _re
        self._done = False
        self._sigbuf = ""
        self.key = "lithescape_%d" % (int(time.time() * 1000) % 100000000)
        self.monitor = QProcess(self)
        self.monitor.setProcessChannelMode(QProcess.MergedChannels)
        self.monitor.readyRead.connect(self._on_signal)
        self.monitor.start("gdbus", ["monitor", "--session", "--dest", self.DEST])
        # 监听进程起来后再建对话框
        QTimer.singleShot(300, self._create_and_show)

    def _create_and_show(self):
        out, err = self._call(self.MGR, self.MGR_IF + ".createDialog", "'%s'" % self.key)
        if not out:
            self._finish(None, "创建原生对话框失败：%s" % err)
            return
        self.dialog_path = self._gv(out)
        # Qt QFileDialog::FileMode: ExistingFiles = 3（多选文件）
        self._call(self.dialog_path, self.DLG_IF + ".setFileMode", "3")
        self._call(self.dialog_path, self.DLG_IF + ".setWindowTitle", "'%s'" % "选择本地壁纸（可多选）")
        self._call(self.dialog_path, self.DLG_IF + ".setAllowMixedSelection", "false")
        # 设置文件类型过滤（nameFilters 是 DBus property）
        try:
            filters = "['*.jpg','*.jpeg','*.png','*.bmp','*.webp']"
            self._call(self.dialog_path, "org.freedesktop.DBus.Properties.Set",
                       "'%s'" % self.DLG_IF, "'nameFilters'", filters)
        except Exception:
            pass
        self._call(self.dialog_path, self.DLG_IF + ".show")

    def _on_signal(self):
        if self._done or self.monitor is None:
            return
        data = self._sigbuf + bytes(self.monitor.readAll()).decode("utf-8", "ignore")
        self._sigbuf = data
        if "finished" not in data and "accepted" not in data and "rejected" not in data:
            return
        # accepted() 信号是 accept 的可靠标志；finished(1) 也可，但多读几行更稳
        flat = data.replace(" ", "")
        accepted = (".accepted()" in flat) or ("finished(1," in flat)
        self._done = True
        if accepted and self.dialog_path:
            out, _ = self._call(self.dialog_path, self.DLG_IF + ".selectedFiles")
            paths = self._parse_string_list(out)
            if paths:
                self.filesSelected.emit(paths)
            else:
                self.cancelled.emit()
        else:
            self.cancelled.emit()
        self._cleanup()

    @staticmethod
    def _parse_string_list(out):
        # gdbus 返回 (['/path/a.jpg', '/path/b.png'],)
        m = re.search(r"\[(.*)\]", out, re.S)
        if not m:
            return []
        return re.findall(r"'([^']*)'", m.group(1))

    def _finish(self, paths, err=""):
        self._done = True
        if paths:
            self.filesSelected.emit(paths)
        else:
            self.cancelled.emit()
        self._cleanup()

    def _cleanup(self):
        if self.dialog_path:
            self._call(self.MGR, self.MGR_IF + ".destroyDialog", "'%s'" % self.dialog_path)
        if self.monitor is not None:
            try:
                self.monitor.kill()
            except Exception:
                pass
            self.monitor = None
        self.dialog_path = None


class AddThumbCard(QWidget):
    """收藏页末尾的导入卡：虚线图片框 + 中央 + 号，点击导入本地壁纸。"""

    def __init__(self, c, on_click):
        super().__init__()
        self.c = c
        self.on_click = on_click
        self._press_pos = None

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        path = QPainterPath()
        path.addRoundedRect(QRectF(0.5, 0.5, w - 1, h - 1), 5, 5)
        p.fillPath(path, QBrush(QColor(self.c["addcard_fill"])))
        pen = QPen(QColor(self.c["addcard"]), 1.3, Qt.DashLine)
        p.setPen(pen)
        p.drawPath(path)
        # 中央 + 号
        cx, cy = w / 2.0, h / 2.0
        arm = max(8, int(min(w, h) * 0.22))
        p.setPen(QPen(QColor(self.c["addcard"]), 2.0, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(cx - arm, cy), QPointF(cx + arm, cy))
        p.drawLine(QPointF(cx, cy - arm), QPointF(cx, cy + arm))

    def mousePressEvent(self, e):
        self._press_pos = e.pos()

    def mouseReleaseEvent(self, e):
        pos = getattr(self, "_press_pos", None)
        self._press_pos = None
        if pos is None or (e.pos() - pos).manhattanLength() > 6:
            return
        self.on_click()


class ThumbScrollArea(QScrollArea):
    """缩略图纵向滚动：缩略图改为两排网格后，滚轮/拖动/触摸均沿纵向切换。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._press_pos = None
        self._dragging = False
        self._touch_y = None
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.viewport().setAttribute(Qt.WA_AcceptTouchEvents, True)
        self.viewport().installEventFilter(self)

    def _map_pos(self, obj, pos):
        if obj is self.viewport():
            return QPoint(int(pos.x()), int(pos.y()))
        return obj.mapTo(self.viewport(), QPoint(int(pos.x()), int(pos.y())))

    def _scroll_by(self, delta):
        bar = self.verticalScrollBar()
        if bar.maximum() > 0:
            bar.setValue(bar.value() - int(delta))

    @staticmethod
    def _wheel_delta(e):
        """鼠标滚轮/触摸板统一取纵向位移：优先像素位移的 y，其次角度位移的 y。"""
        pixel = e.pixelDelta()
        if pixel.y():
            return pixel.y()
        return e.angleDelta().y()

    def wheelEvent(self, e):
        delta = self._wheel_delta(e)
        if delta:
            self._scroll_by(delta)
            e.accept()
        else:
            super().wheelEvent(e)

    def eventFilter(self, obj, e):
        # 关键：鼠标/触摸事件通常发给缩略图卡片，不再只监听 viewport，
        # 否则卡片吃掉了事件，拖动和滚轮看起来就像没实现。
        if obj is self.viewport() or isinstance(obj, ThumbCard) or isinstance(obj, AddThumbCard):
            t = e.type()
            if t == QEvent.Wheel:
                delta = self._wheel_delta(e)
                if delta:
                    self._scroll_by(delta)
                    return True
            if t == QEvent.MouseButtonPress and e.button() == Qt.LeftButton:
                self._press_pos = self._map_pos(obj, e.pos())
                self._dragging = False
                return False  # 让卡片仍能收到按下，用于后续点击判定
            if t == QEvent.MouseMove and self._press_pos is not None:
                pos = self._map_pos(obj, e.pos())
                dy = pos.y() - self._press_pos.y()
                if abs(dy) > 3:
                    self._dragging = True
                if self._dragging:
                    self._scroll_by(dy)
                    self._press_pos = pos
                    return True  # 拖动中不再传给卡片
            if t == QEvent.MouseButtonRelease and self._press_pos is not None:
                was_dragging = self._dragging
                self._press_pos = None
                self._dragging = False
                return was_dragging  # 拖动过则吞掉 release，避免误切图/误收藏
            if t in (QEvent.TouchBegin, QEvent.TouchUpdate, QEvent.TouchEnd):
                pts = e.touches()
                y = self._map_pos(obj, pts[0].pos()).y() if pts else None
                if t == QEvent.TouchBegin:
                    self._touch_y = y
                    return True
                if t == QEvent.TouchUpdate and y is not None and self._touch_y is not None:
                    self._scroll_by(y - self._touch_y)
                    self._touch_y = y
                    return True
                if t == QEvent.TouchEnd:
                    self._touch_y = None
                    return True
        return super().eventFilter(obj, e)


class WinButton(QPushButton):
    """自绘标题栏按钮：默认 26px 命中区，与 32px 标题栏垂直居中对齐。"""

    def __init__(self, kind, parent=None, size=26):
        super().__init__(parent)
        self.kind = kind
        self.c = LIGHT
        self.setFixedSize(size, size)
        self.setCursor(Qt.ArrowCursor)
        self.setToolTip("最小化" if kind == "min" else "关闭")

    def set_colors(self, c):
        self.c = c
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        if self.underMouse() and self.isEnabled():
            p.setBrush(QColor(self.c["btn_hover"]))
            p.setPen(Qt.NoPen)
            p.drawRoundedRect(r, 5, 5)
        col = QColor(self.c["text"])
        p.setPen(QPen(col, 1.4, Qt.SolidLine, Qt.RoundCap))
        cx, cy = self.width() / 2.0, self.height() / 2.0
        if self.kind == "min":
            p.drawLine(QPointF(cx - 5, cy), QPointF(cx + 5, cy))
        else:
            p.drawLine(QPointF(cx - 5, cy - 5), QPointF(cx + 5, cy + 5))
            p.drawLine(QPointF(cx + 5, cy - 5), QPointF(cx - 5, cy + 5))


class FovCheck(QWidget):
    """自绘「自动更换」勾选框：勾严格画在方框内，避免系统主题把 ✓ 画出边界。"""

    toggled = pyqtSignal(bool)

    def __init__(self, text, c, parent=None):
        super().__init__(parent)
        self.text = text
        self.c = c
        self.checked = False
        self.setFixedHeight(30)
        self.setCursor(Qt.PointingHandCursor)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, False)

    def isChecked(self):
        return self.checked

    def setChecked(self, v):
        v = bool(v)
        if v == self.checked:
            return
        self.checked = v
        self.update()
        self.toggled.emit(v)

    def set_colors(self, c):
        self.c = c
        self.update()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self.rect().contains(e.pos()):
            self.setChecked(not self.checked)
        super().mouseReleaseEvent(e)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        h = self.height()
        box = QRectF(0.5, (h - 14) / 2.0 + 0.5, 13.0, 13.0)
        p.setBrush(QBrush(QColor(self.c["accent"]) if self.checked else QColor(self.c["surface"])))
        p.setPen(QPen(QColor(self.c["accent"]) if self.checked else QColor(self.c["border"]), 1.2))
        p.drawRoundedRect(box, 3, 3)
        if self.checked:
            # 对勾整体内缩在 13x13 方框内（x 3~10、y 4~9），不会越界。
            pen = QPen(QColor("#ffffff"), 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
            p.setPen(pen)
            path = QPainterPath()
            path.moveTo(box.left() + 3.2, box.top() + 6.8)
            path.lineTo(box.left() + 5.6, box.top() + 9.0)
            path.lineTo(box.left() + 10.0, box.top() + 4.0)
            p.drawPath(path)
        p.setPen(QColor(self.c["muted"]))
        font = self.font()
        font.setPixelSize(12)
        p.setFont(font)
        p.drawText(QRectF(19, 0, max(1, self.width() - 19), h),
                   Qt.AlignVCenter | Qt.AlignLeft, self.text)


class CheckIcon(QWidget):
    """收藏提示图标：绿色实心圆 + 白色粗对勾，按参考图自绘，比字体 ✓ 更饱满。"""

    def __init__(self, size=22, parent=None):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        # 绿色实心圆，留 0.5px 给抗锯齿，边缘更干净
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(QColor("#2e9e3f")))
        p.drawEllipse(QRectF(0.5, 0.5, w - 1.0, h - 1.0))
        # 白色对勾：两笔圆头线条，粗度随图标尺寸缩放
        pen = QPen(QColor("#ffffff"), max(2.2, w * 0.15),
                   Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen)
        path = QPainterPath()
        path.moveTo(w * 0.27, h * 0.53)
        path.lineTo(w * 0.45, h * 0.70)
        path.lineTo(w * 0.74, h * 0.33)
        p.drawPath(path)


class Gallery(QWidget):
    def __init__(self, app):
        super().__init__()
        self.app = app
        self.items = []          # 全部壁纸，按最旧→今天
        self.view = "all"
        self.cur = 0
        # 每个视图各自记住选中的「壁纸 id」（不是列表位置）。
        # 全部壁纸与我的收藏是两个不同的列表，共用同一个 cur 位置会在切标签时
        # 指到另一张壁纸，导致预览与桌面壁纸乱跳。
        self.cur_id = {"all": None, "fav": None}
        # 缓存键用稳定的壁纸 id（enddate / local_xxx），不用列表序号 i：
        # 新壁纸插到最前会让所有 i 平移，用 i 作键每次刷新都得全清缓存。
        self.pix_cache = {}      # enddate -> QPixmap（大图原图）
        self.thumb_cache = {}    # enddate -> QPixmap（缩略图小图，只存缩放后尺寸）
        self.last_applied = -1
        self.applying = False
        self.dark = False
        self.fatal_ticks = 0
        self.win_id = 0
        self._data_ready = False
        self._loading = False
        self._data_ts = 0.0
        self._focus_grace_until = 0.0
        self.c = LIGHT
        self.thumb_cards = []
        self.thumb_w = 92
        self.thumb_h = 52          # 当前行高，滚动时按它换算可见行
        self.thumb_load_w = 184    # 后台按 2 倍宽度加载缩略图
        self._listen_tries = 0
        self._fov_loaded = False
        self._ever_shown = False       # 首次显示走更长焦点宽限，避免刚打开就被误关
        self._blur_since = 0.0         # 首次判定失焦的时刻，需持续一段时间才 hide
        self._workarea_bottom = None   # (bottom, 采样时刻)，避免每次弹出都 fork xprop/wmctrl
        self._taskbar_set = False      # skip_taskbar 属性只需设置一次
        self.focus_timer = QTimer(self)
        self.focus_timer.timeout.connect(self._check_focus)
        # 缩略图后台加载：弹窗只建占位卡片，下载/解码在线程池里做，
        # 主线程只做图片显示，导入几百张也不卡界面。
        self._thumb_pool = QThreadPool(self)
        self._thumb_pool.setMaxThreadCount(4)
        self._thumb_signals = ThumbLoadSignals()
        self._thumb_signals.loaded.connect(self._on_thumb_loaded)
        self._thumb_gen = 0           # 视图代数：切视图后旧任务结果作废
        self._thumb_inflight = set()  # 在途 key，防止重复提交同一张
        self.server = QTcpServer(self)
        self._build_ui()
        self._load_data()
        self._setup_server()
        self._setup_keepalive()
        # 进程在软件启动时后台预热，这里提前采样一次工作区，首次弹出也免 fork。
        self._workarea_bottom_sample()

    # ---------- UI ----------
    def _build_ui(self):
        # 用户指定标题：与旧版同名窗口区分，避免窗口管理器追加 <2>。
        self.setWindowTitle("LitheScape 壁纸画廊")
        # 自绘标题栏：deepin 原生按钮尺寸无法由 Qt 控制，改用无框窗口自定义
        # 26px 按钮 + 32px 标题栏，比例更和谐；仍保持不进任务栏、固定尺寸、无最大化。
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Tool | Qt.WindowStaysOnTopHint)
        self.setFixedSize(WIN_W, WIN_H)
        self._set_window_icon()
        self._drag_pos = None
        self.titlebar = QWidget(self)
        self.titlebar.setObjectName("titlebar")
        self.titlebar.setFixedHeight(32)
        self.titlebar.installEventFilter(self)
        self.title_lbl = QLabel("LitheScape 壁纸画廊", self.titlebar)
        self.title_lbl.setObjectName("wintitle")
        self.title_lbl.setAlignment(Qt.AlignCenter)
        self.title_lbl.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.title_lbl.setGeometry(0, 0, WIN_W, 32)
        self.win_min = WinButton("min", self.titlebar)
        self.win_close = WinButton("close", self.titlebar)
        # 标题栏 32px、按钮 26px，y=(32-26)/2=3 与标题文字垂直居中对齐。
        self.win_min.setGeometry(WIN_W - 70, 3, 26, 26)
        self.win_close.setGeometry(WIN_W - 38, 3, 26, 26)
        # 最小化与关闭统一：deepin 对无框 Tool 窗口的系统最小化动画会往左上角缩，
        # 方向不符预期；这里直接隐藏，与关闭一致（再点托盘可唤回）。
        self.win_min.clicked.connect(self.hide)
        self.win_close.clicked.connect(self.hide)
        # 旧浏览器版 CSS 用 px，Qt 默认点大小会偏大；统一按像素字号。
        font = QFont("Noto Sans CJK SC")
        font.setPixelSize(12)
        self.setFont(font)
        self.app.setFont(font)

        # stage：大图 + 覆盖其上的箭头/收藏（阴影由 QGraphicsDropShadowEffect 提供）
        self.stage = QWidget()
        self.stage.setObjectName("stage")
        self.photo = QLabel(self.stage)
        self.photo.setAlignment(Qt.AlignCenter)
        self.photo.setMinimumSize(1, 1)
        shadow = QGraphicsDropShadowEffect(self.photo)
        shadow.setBlurRadius(14)
        shadow.setOffset(0, 5)
        shadow.setColor(QColor(*self.c["shadow"]))
        self.photo.setGraphicsEffect(shadow)
        self.prev = NavButton(True, self.stage)
        self.next = NavButton(False, self.stage)
        self.prev.setObjectName("nav")
        self.next.setObjectName("nav")
        self.prev.clicked.connect(lambda: self.go(-1))
        self.next.clicked.connect(lambda: self.go(1))
        self.photo_fav_size = 18  # 与左下角日期文字（11px）视觉匹配
        self.photo_fav = HeartButton(self.photo_fav_size, self.stage)
        self.photo_fav.clicked.connect(lambda: self.toggle_fav(self.current_item()))
        # 日期放在预览图左下角，与右下角收藏图标同高（两者中心对齐）。
        self.photo_date = QLabel(self.stage)
        self.photo_date.setObjectName("photodate")
        self.photo_date.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        self.photo_date.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.photo_date.setFixedHeight(24)
        self.prev.hide()
        self.next.hide()
        self.photo_fav.hide()
        self.photo_date.hide()

        # bar：标签 / 信息 / 缩略图
        self.tab_all = QPushButton("每日壁纸")
        self.tab_fav = QPushButton("我的收藏")
        self.tab_all.setObjectName("tab")
        self.tab_fav.setObjectName("tab")
        self.tab_all.setFixedHeight(28)
        self.tab_fav.setFixedHeight(28)
        self.tab_all.setCheckable(True)
        self.tab_fav.setCheckable(True)
        self.tab_all.clicked.connect(lambda: self.switch_view("all"))
        self.tab_fav.clicked.connect(lambda: self.switch_view("fav"))
        tabs = QHBoxLayout()
        tabs.setContentsMargins(0, 0, 0, 0)
        tabs.setSpacing(5)
        tabs.addWidget(self.tab_all)
        tabs.addWidget(self.tab_fav)
        tabs.addStretch(1)

        self.title = QLabel("加载中…")
        self.title.setObjectName("title")
        self.title.setFixedHeight(30)
        self.date = QLabel("")
        self.date.setObjectName("date")
        self.date.setFixedHeight(30)
        # 日期已移到预览图左下角；信息行只在空收藏时用它显示引导文字。
        self.date.hide()
        self.story = QPushButton("图片故事")
        self.story.setObjectName("btn")
        self.story.setFixedHeight(30)
        self.story.clicked.connect(self.open_story)

        # 收藏自动更换：恢复旧版勾选框开关 + 紧凑时间下拉，选择即保存。
        # 勾选框与时间框放在固定高度容器里，切换标签时信息行高度绝不变化。
        self.fov_wrap = QWidget()
        self.fov_wrap.setFixedHeight(30)
        hl = QHBoxLayout(self.fov_wrap)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(5)
        self.fov_check = FovCheck("自动更换", self.c, self.fov_wrap)
        self.fov_check.setObjectName("fovcheck")
        self.fov_check.setFixedWidth(70)
        self.fovpreset = QComboBox()
        self.fovpreset.setObjectName("fovpreset")
        for text, interval, unit in FOV_PRESETS:
            self.fovpreset.addItem(text, (interval, unit))
        self.fovpreset.setFixedSize(70, 28)
        self.fovpreset.hide()  # 默认未勾选，时间框隐藏
        self._apply_fov_visibility(False)
        self.fov_check.toggled.connect(self._save_fov)
        self.fovpreset.currentIndexChanged.connect(self._save_fov)
        hl.addWidget(self.fov_check)
        hl.addWidget(self.fovpreset)

        info = QHBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(9)
        info.addWidget(self.title, 1)
        info.addWidget(self.date)
        info.addWidget(self.fov_wrap)
        info.addWidget(self.story)

        self.thumb_area = ThumbScrollArea()
        self.thumb_area.setObjectName("thumbs")
        self.thumb_area.setWidgetResizable(True)
        self.thumb_host = QWidget()
        # 缩略图改为两排网格：每排固定 4 张，纵向滚动（滚轮/拖动/触摸均已改纵向）。
        self.thumb_layout = QGridLayout(self.thumb_host)
        self.thumb_layout.setContentsMargins(0, 0, 0, 0)
        self.thumb_layout.setSpacing(THUMB_GAP)
        self.thumb_area.setWidget(self.thumb_host)
        # 滚动到新行时再提交那一行的加载任务，避免收藏多时一次性压满磁盘。
        self.thumb_area.verticalScrollBar().valueChanged.connect(self._ensure_thumb_tasks)

        self.bar = QWidget()
        self.bar.setObjectName("bar")
        bl = QVBoxLayout(self.bar)
        bl.setContentsMargins(GUTTER, 9, GUTTER, 11)
        bl.setSpacing(7)
        bl.addLayout(tabs)
        bl.addLayout(info)
        bl.addWidget(self.thumb_area)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self.titlebar)
        root.addWidget(self.stage, 1)
        root.addWidget(self.bar)

        # 保存提醒：浅灰圆角条 + 绿色圆形白勾 + 深色文字（对齐用户参考图）
        self.toast_lbl = QFrame(self)
        self.toast_lbl.setObjectName("toast")
        toast_layout = QHBoxLayout(self.toast_lbl)
        toast_layout.setContentsMargins(10, 8, 14, 8)
        toast_layout.setSpacing(9)
        self.toast_icon = CheckIcon(22, self.toast_lbl)
        self.toast_icon.setObjectName("toasticon")
        self.toast_text = QLabel("")
        self.toast_text.setObjectName("toasttext")
        toast_layout.addWidget(self.toast_icon)
        toast_layout.addWidget(self.toast_text)
        self.toast_lbl.hide()
        self.toast_timer = QTimer(self)
        self.toast_timer.setSingleShot(True)
        self.toast_timer.timeout.connect(lambda: self.toast_lbl.hide())

        self.apply_theme(False)

    def _set_window_icon(self):
        """用软件自身图标，避免 dock 显示变形的默认图标。"""
        try:
            data = http_get("/favicon.png", timeout=2)
            pm = QPixmap()
            if pm.loadFromData(data) and not pm.isNull():
                icon = QIcon(pm)
                self.setWindowIcon(icon)
                self.app.setWindowIcon(icon)
        except Exception:
            pass

    def apply_theme(self, dark):
        self.dark = dark
        c = DARK if dark else LIGHT
        self.c = c
        self.titlebar.setStyleSheet("""
            QWidget#titlebar {{
                background:{surface}; border-bottom:1px solid {border};
            }}
            QLabel#wintitle {{
                color:{text}; font-size:13px; font-weight:500;
                background:transparent;
            }}
        """.format(**c))
        self.win_min.set_colors(c)
        self.win_close.set_colors(c)
        if hasattr(self, "fov_check"):
            self.fov_check.set_colors(c)
        self.stage.setStyleSheet("QWidget#stage { background:%s; }" % c["bg"])
        # 图片上的日期：与右下角收藏心形同色（纯白），不加背景。
        self.photo_date.setStyleSheet("""
            QLabel#photodate {
                color:#ffffff; background:transparent; border:0;
                padding:0; font-size:11px;
            }
        """)
        self.bar.setStyleSheet("""
            QWidget#bar {{ background:{surface}; border-top:1px solid {border}; }}
            QLabel#title {{ color:{text}; font-size:13px; font-weight:500; }}
            QLabel#date {{ color:{muted}; font-size:11px; }}
            QPushButton#tab {{
                background:transparent; color:{muted}; border:1px solid transparent;
                border-radius:5px; padding:5px 12px; font-size:12px;
            }}
            QPushButton#tab:hover {{ color:{text}; }}
            QPushButton#tab:checked {{ background:{accent}; border-color:{accent}; color:#ffffff; }}
            QPushButton#btn {{
                background:{btn}; color:{text}; border:1px solid {border};
                border-radius:6px; padding:6px 10px; font-size:12px;
            }}
            QPushButton#btn:hover {{ background:{btn_hover}; }}
            QPushButton#btn:checked {{ background:{accent}; border-color:{accent}; color:#ffffff; }}
            QComboBox#fovpreset {{
                background:{btn}; color:{text}; border:1px solid {border};
                border-radius:6px; padding:2px 6px; font-size:12px;
                /* 不设 min-height：28px 固定高度里 padding+border+文字已占满，
                   再加 min-height 会把下边框挤出可视区（显示不全）。 */
            }}
            /* 勾选自动更换后显示的时间框：边框与主色一致，呼应左侧勾选框 */
            QComboBox#fovpreset[on="true"] {{ border:1px solid {accent}; }}
            QComboBox#fovpreset:disabled {{ color:{muted}; background:{surface}; }}
            QComboBox#fovpreset::drop-down {{ width:14px; border:0; }}
            QComboBox#fovpreset QAbstractItemView {{
                background:{surface}; border:1px solid {border};
                border-radius:8px; padding:4px; outline:0;
            }}
            QComboBox#fovpreset QAbstractItemView::item {{
                min-height:26px; padding:4px 10px; border-radius:6px;
                color:{text}; font-size:12px;
            }}
            QComboBox#fovpreset QAbstractItemView::item:hover {{ background:{btn_hover}; }}
            QComboBox#fovpreset QAbstractItemView::item:selected {{
                background:{accent}; color:#ffffff;
            }}
            QScrollArea#thumbs {{ background:{surface}; border:0; }}
        """.format(**c))
        self.toast_lbl.setStyleSheet("""
            QFrame#toast {
                background:#f7f7f7; border:1px solid #e2e2e2;
                border-radius:11px;
            }
            QLabel#toasttext {
                color:#333333; background:transparent; font-size:13px;
            }
        """)
        self.prev.set_colors(c)
        self.next.set_colors(c)
        self.photo_fav.update()
        if hasattr(self, "photo") and self.photo.pixmap():
            eff = self.photo.graphicsEffect()
            if eff:
                eff.setColor(QColor(*c["shadow"]))
        for card in getattr(self, "thumb_cards", []):
            it = card.property("it")
            card.apply(it.get("pm"), it.get("active"), it.get("fav"), c)
        self.tab_all.setChecked(self.view == "all")
        self.tab_fav.setChecked(self.view == "fav")

    # ---------- 数据 ----------
    def _load_data(self):
        if self._loading:
            return
        self._loading = True
        try:
            data = http_json("/data?view=" + self.view)
        except Exception:
            self._loading = False
            QTimer.singleShot(1500, self._load_data)
            return
        self.items = data.get("items", [])
        theme = data.get("theme", "light")
        if (theme == "dark") != self.dark:
            self.apply_theme(theme == "dark")
        if not self.items:
            self.title.setText("壁纸列表加载中，几秒后自动刷新…")
            self._loading = False
            QTimer.singleShot(3000, self._load_data)
            return
        # 各视图按壁纸 id 恢复自己的选中项，不再粗暴重置到列表末尾。
        self._restore_cur()
        # 缓存按稳定 id 键控：只淘汰已不在归档里的壁纸，不再全清。
        # 旧实现每次刷新（数据超 60s 就会刷新）都全清，用户离开一会儿再点
        # 托盘就得把上百张图重新下载解码一遍，是首屏卡顿的主因。
        live = {x.get("d", "") for x in self.items}
        for cache in (self.pix_cache, self.thumb_cache):
            for k in [k for k in cache if k not in live]:
                del cache[k]
        self._loading = False
        self._data_ready = True
        self._data_ts = time.monotonic()
        # 配置只在数据就绪时读一次；反复弹窗/切标签不再回填，
        # 否则用户刚勾选的状态会被上一次的 HTTP 结果覆盖，看起来像勾选框消失。
        if not self._fov_loaded:
            self._fov_loaded = True
            self._load_fov()
        self._render()

    def visible(self):
        if self.view == "fav":
            return [x for x in self.items if x.get("f")]
        # 「每日壁纸」只显示必应壁纸；用户导入的本地壁纸仅出现在「我的收藏」。
        return [x for x in self.items if not x.get("d", "").startswith("local_")]

    def current_item(self):
        v = self.visible()
        if 0 <= self.cur < len(v):
            return v[self.cur]
        return None

    def _remember_cur(self):
        """按壁纸 id 记住当前视图的选中项（列表位置在两个视图间不通用）。"""
        v = self.visible()
        if 0 <= self.cur < len(v):
            self.cur_id[self.view] = v[self.cur].get("i")

    def _restore_cur(self):
        """切视图时按记住的壁纸 id 恢复选中项；该视图还没选过则落到最后一张（今天）。"""
        v = self.visible()
        if not v:
            self.cur = 0
            return
        target = self.cur_id.get(self.view)
        if target is not None:
            idx = next((k for k, x in enumerate(v) if x.get("i") == target), -1)
            if idx >= 0:
                self.cur = idx
                return
        # 没有记录（首次进入该视图）或壁纸已不在该视图：默认最后一张。
        self.cur = len(v) - 1
        self.cur_id[self.view] = v[self.cur].get("i")

    # ---------- 渲染 ----------
    @staticmethod
    def _days_ago_prefix(enddate):
        """按壁纸真实日期算「今天/N 天前」前缀；日期无效时回退为空天数。"""
        try:
            if len(enddate) < 8:
                return ""
            y, m, d = int(enddate[:4]), int(enddate[4:6]), int(enddate[6:8])
            days = (date.today() - date(y, m, d)).days
        except (ValueError, TypeError):
            return ""
        if days <= 0:
            return "今天 · "
        if days == 1:
            return "1 天前 · "
        return "%d 天前 · " % days

    def _render(self):
        v = self.visible()
        self.fov_wrap.setVisible(self.view == "fav")
        self.tab_all.setChecked(self.view == "all")
        self.tab_fav.setChecked(self.view == "fav")
        if not v:
            self.title.setText("还没有收藏壁纸")
            self.date.setText("在「每日壁纸」中点「收藏」按钮")
            self.date.show()
            self.photo.clear()
            self.photo_fav.hide()
            self.photo_date.hide()
            self.prev.setEnabled(False)
            self.next.setEnabled(False)
            self.story.setEnabled(False)
            self._clear_thumbs()
            return
        if self.cur >= len(v):
            self.cur = len(v) - 1
        # 收藏增删等导致列表变化时，同步记住当前项，保证视图记忆不漂移。
        self._remember_cur()
        it = v[self.cur]
        d = it.get("d", "")
        is_local = d.startswith("local_")
        if is_local:
            prefix = "本地 · "
        elif self.view == "fav":
            prefix = "收藏 · "
        else:
            # 天数按壁纸真实日期（enddate）与今天之差算，不能用列表序号：
            # 序号 1 的壁纸可能就是今天发布的，用序号会错显成「1 天前」。
            prefix = self._days_ago_prefix(d)
        self.title.setText(prefix + it.get("t", ""))
        self.date.hide()
        self.photo_date.setText("本地壁纸" if is_local else
                                ("%s-%s-%s" % (d[:4], d[4:6], d[6:8]) if len(d) >= 8 else ""))
        self.photo_date.adjustSize()
        self.photo_fav.set_on(bool(it.get("f")))
        self.photo_fav.show()
        # 旧版浏览器行为：到头后该方向按钮整体灰透，且点击无效。
        self.prev.setEnabled(self.cur > 0)
        self.next.setEnabled(self.cur < len(v) - 1)
        self.story.setEnabled(bool(it.get("s")))
        self._render_thumbs()
        self._load_main()
        QTimer.singleShot(0, self.apply_current)

    def _clear_thumbs(self):
        while self.thumb_layout.count():
            item = self.thumb_layout.takeAt(0)
            w = item.widget()
            if w:
                w.setParent(None)
                w.deleteLater()
        self.thumb_cards = []

    def _render_thumbs(self):
        self._clear_thumbs()
        v = self.visible()
        # 每行固定 4 张，宽度按 4 列平分可用宽度；缩略图固定三行，纵向滚动。
        avail = self.thumb_area.viewport().width()
        tw = max(48, int((avail - (THUMB_COLS - 1) * THUMB_GAP) / THUMB_COLS))
        th = int(tw * 9 / 16)
        self.thumb_w = tw
        self.thumb_h = th
        self.thumb_load_w = max(96, tw * 2)   # 后台按 2 倍分辨率加载，视觉无损
        # 视口高度按三行内容固定（与行数无关，始终留出 3 行）；内容超出时纵向滚动。
        self.thumb_area.setFixedHeight(th * THUMB_ROWS + THUMB_GAP * (THUMB_ROWS - 1) + 6)
        cards = []
        # 弹窗只建占位卡片（pm=None 画底色）。每次重绘递增 gen，
        # 切视图后旧任务的结果一律丢弃，避免回填到错卡片。
        self._thumb_gen += 1
        gen = self._thumb_gen
        for k, it in enumerate(v):
            key = it.get("d", "")
            pm = self.thumb_cache.get(key)
            fav = bool(it.get("f"))
            card = ThumbCard(pm, k == self.cur, fav, self.c,
                             lambda kk=k: self._on_thumb_click(kk),
                             lambda ii=it.get("i"): self.toggle_fav_by_index(ii))
            card.setFixedSize(tw, th)
            # it 里带上 key / idx / gen，供后台结果回填时定位与校验。
            card.setProperty("it", {"pm": pm, "active": k == self.cur, "fav": fav,
                                     "key": key, "idx": it.get("i", 0), "gen": gen})
            card.installEventFilter(self.thumb_area)
            cards.append(card)
        # 「我的收藏」末尾追加导入卡（+ 号图片框），点击导入本地壁纸。
        if self.view == "fav":
            add = AddThumbCard(self.c, self._import_local)
            add.setFixedSize(tw, th)
            add.installEventFilter(self.thumb_area)
            cards.append(add)
        for k, card in enumerate(cards):
            self.thumb_layout.addWidget(card, k // THUMB_COLS, k % THUMB_COLS)
        self.thumb_cards = [c for c in cards if isinstance(c, ThumbCard)]
        # 只提交视口附近的加载任务，收藏上百张也不会一次性读几百 MB 原图。
        self._ensure_thumb_tasks()
        QTimer.singleShot(0, self._scroll_cur_thumb)

    def _ensure_thumb_tasks(self, *_):
        """仅给当前视口前后各一行的缩略图提交后台加载任务。

        滚动条变化（含 _scroll_cur_thumb 的定位）都会调用这里。
        任务仍走线程池；主线程只负责收 QImage 后回填，不会阻塞。
        """
        v = self.visible()
        if not v or not self.thumb_cards:
            return
        row_h = max(1, self.thumb_h + THUMB_GAP)
        bar = self.thumb_area.verticalScrollBar()
        first_row = max(0, bar.value() // row_h - THUMB_BUFFER_ROWS)
        last_row = ((bar.value() + self.thumb_area.viewport().height()) // row_h
                    + THUMB_BUFFER_ROWS)
        start = first_row * THUMB_COLS
        end = min(len(v), (last_row + 1) * THUMB_COLS)
        gen = self._thumb_gen
        for k in range(start, end):
            if k >= len(self.thumb_cards):
                break
            it = self.thumb_cards[k].property("it") or {}
            key = it.get("key", "")
            pm = it.get("pm") or self.thumb_cache.get(key)
            if pm is None and key and key not in self._thumb_inflight:
                self._thumb_inflight.add(key)
                task = ThumbLoadTask(it.get("idx", 0), key, gen,
                                     self.thumb_load_w, self._thumb_signals)
                self._thumb_pool.start(task)

    def _on_thumb_loaded(self, key, gen, qimage):
        """后台加载完成（主线程执行）：转 QPixmap、入缓存、填充对应卡片。"""
        self._thumb_inflight.discard(key)
        if gen != self._thumb_gen:
            return   # 视图已切换，丢弃旧结果
        pm = QPixmap.fromImage(qimage)
        if pm.isNull():
            return
        self.thumb_cache[key] = pm
        for card in self.thumb_cards:
            it = card.property("it") or {}
            if it.get("key") == key:
                it["pm"] = pm
                card.setProperty("it", it)
                card.apply(pm, it.get("active", False), it.get("fav", False), self.c)
                break

    def _scroll_cur_thumb(self):
        if 0 <= self.cur < len(self.thumb_cards):
            self.thumb_area.ensureWidgetVisible(self.thumb_cards[self.cur])

    def _on_thumb_click(self, k):
        if 0 <= k < len(self.visible()):
            self.cur = k
            self._remember_cur()
            self._render()

    def _import_local(self):
        """从「我的收藏」末尾的 + 框调用 deepin 系统原生文件管理器一次多选导入。"""
        def do_import(paths):
            try:
                from urllib.parse import quote
                qs = "&".join("path=" + quote(p, safe="") for p in paths)
                with urllib.request.urlopen(BASE + "/import?" + qs, timeout=60) as r:
                    res = json.loads(r.read().decode("utf-8"))
            except Exception as e:
                self.toast("导入失败：%s" % e)
                return
            if not res.get("ok"):
                self.toast(res.get("msg", "导入失败"))
                return
            indexes = res.get("indexes", [])
            self._load_data()
            if indexes:
                def focus_new():
                    for k, it in enumerate(self.visible()):
                        if it.get("i") == indexes[-1]:
                            self.cur = k
                            self._remember_cur()
                            self._render()
                            break
                QTimer.singleShot(0, focus_new)
            self.toast(res.get("msg", "已导入本地壁纸"))

        dlg = NativeFileDialog(self)
        dlg.filesSelected.connect(do_import)
        dlg.open()
        # 保持引用，防止被 GC 回收导致信号失效
        self._active_native_dialog = dlg

    def _img_pix(self, idx, cache, key):
        """按稳定 id 缓存原图；idx 是后端 /img 的序号，key 是缓存键（enddate）。"""
        if key in cache:
            return cache[key]
        try:
            data = http_get("/img/%d.jpg" % idx, timeout=10)
            pm = QPixmap()
            pm.loadFromData(data)
            if not pm.isNull():
                cache[key] = pm
                return pm
        except Exception:
            pass
        return None

    def _load_main(self, retry=True):
        it = self.current_item()
        if not it:
            return
        key = it.get("d", "")
        pm = self._img_pix(it.get("i", 0), self.pix_cache, key)
        if pm:
            self._set_photo(pm, key)
        elif retry:
            # 和浏览器版一致：图片加载失败稍后重试，避免永久空白
            QTimer.singleShot(1200, lambda: self._load_main(False))

    def _set_photo(self, pm, key=None):
        st = self.stage.size()
        # 四边统一留 GUTTER：左右与上下留白一致，contain 缩放
        scaled = pm.scaled(max(1, st.width() - 2 * GUTTER), max(1, st.height() - 2 * GUTTER),
                           Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.photo.setPixmap(rounded_pixmap(scaled, 8))
        self._img_rect = (scaled.width(), scaled.height())
        # 记录本次渲染的图与尺寸，供 _reapply_photo_size 幂等短路：
        # 缩放 + 圆角是 CPU 密集操作，窗口固定尺寸时重复做纯属浪费。
        self._photo_render_key = (key, st.width(), st.height())
        QTimer.singleShot(0, self._place_nav)

    def _place_nav(self):
        sw, sh = self.stage.width(), self.stage.height()
        iw, ih = getattr(self, "_img_rect", (0, 0))
        if not iw or not ih:
            return
        left = (sw - iw) // 2
        top = (sh - ih) // 2
        # QLabel 是 stage 的子控件但没有布局，必须显式摆到居中位置；
        # 之前它在 (0,0) 不动，导致大图贴左贴顶、右侧和下方留出大块空白。
        self.photo.setGeometry(left, top, iw, ih)
        cy = top + ih // 2
        half = self.prev.width() // 2
        # 按钮完整落在图片内部，左右各内缩 6px，不再压到图片外的灰色区域。
        inset = 6
        prev_x = left + inset
        next_x = left + iw - inset - self.next.width()
        self.prev.move(prev_x, cy - half)
        self.next.move(next_x, cy - half)
        fs = self.photo_fav_size
        date_h = 24
        # 日期与收藏图标底边都内缩 8px；让两者垂直中心对齐（尺寸不同时补偿高度差）。
        fav_y = top + ih - 8 - fs - (date_h - fs) // 2
        self.photo_fav.move(left + iw - fs - 8, fav_y)
        self.photo_date.move(left + 8, top + ih - date_h - 8)
        self.prev.raise_()
        self.next.raise_()
        self.photo_fav.raise_()
        self.photo_date.raise_()
        self.prev.show()
        self.next.show()
        if self.current_item():
            self.photo_fav.show()
            if self.photo_date.text():
                self.photo_date.show()
        # 下方栏保持与旧版一致的固定 10px 左右留白：不再跟着大图边缘漂移，
        # 否则图片高度受限时文字和缩略图两侧会多出几十像素空白。
        # 需要先让布局生效，再按实际视口宽度校准缩略图张数。
        self._relayout_thumbs()

    def _relayout_thumbs(self):
        v = self.visible()
        if not v or not self.thumb_cards:
            return
        avail = self.thumb_area.viewport().width()
        tw = max(48, int((avail - (THUMB_COLS - 1) * THUMB_GAP) / THUMB_COLS))
        th = int(tw * 9 / 16)
        if tw == self.thumb_w:
            return
        self.thumb_w = tw
        self.thumb_area.setFixedHeight(th * THUMB_ROWS + THUMB_GAP * (THUMB_ROWS - 1) + 6)
        for k, card in enumerate(self.thumb_cards):
            it = v[k] if k < len(v) else {}
            # 只重缩放已缓存的图，不触发下载（尺寸变化走轻量路径，避免卡顿）。
            old = card.property("it") or {}
            pm = old.get("pm") or self.thumb_cache.get(it.get("d", ""))
            if pm is not None and not pm.isNull():
                small = pm.scaled(max(96, tw * 2), int(max(96, tw * 2) * 9 / 16),
                                  Qt.KeepAspectRatio, Qt.SmoothTransformation)
                self.thumb_cache[it.get("d", "")] = small
                pm = small
            card.setFixedSize(tw, th)
            # 保留 key/idx/gen，避免后台结果回填时定位不到这张卡片。
            old["pm"], old["active"], old["fav"] = pm, k == self.cur, bool(it.get("f"))
            card.setProperty("it", old)
            card.apply(pm, k == self.cur, bool(it.get("f")), self.c)

    def _reapply_photo_size(self):
        """窗口 show 后按最终布局尺寸重设大图。

        首次启动时 _load_main 在 show() 之前就按未布局完成的 stage 尺寸缩放了图片，
        而窗口是 setFixedSize、show 前后尺寸不变未必触发 resizeEvent，导致刚弹出
        时大图大小不对。这里在事件循环里补一次重算，保证按真实 stage 尺寸显示。
        """
        it = self.current_item()
        if it:
            key = it.get("d", "")
            cached = self.pix_cache.get(key)
            if cached is None:
                return
            st = self.stage.size()
            if getattr(self, "_photo_render_key", None) == (key, st.width(), st.height()):
                return  # 图和尺寸都没变，跳过重复缩放
            self._set_photo(cached, key)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._reapply_photo_size()

    # ---------- 交互 ----------
    def go(self, step):
        v = self.visible()
        nxt = self.cur + step
        if 0 <= nxt < len(v):
            self.cur = nxt
            self._remember_cur()
            self._render()

    def switch_view(self, v):
        if v == self.view:
            return
        # 数据里已包含全部/收藏两套视图，切标签只用内存数据重绘，
        # 不重新 HTTP 拉取、不清空缓存，避免「加载中」闪一下导致页面跳动。
        # 先记住旧视图选中的壁纸，再按 id 恢复新视图上次选中的那张。
        self._remember_cur()
        self.view = v
        self._restore_cur()
        self._render()

    def toggle_fav(self, it):
        if it:
            self.toggle_fav_by_index(it.get("i"))

    def toggle_fav_by_index(self, idx):
        if idx is None:
            return
        try:
            j = http_json("/fav/%d" % idx)
        except Exception:
            return
        if not j.get("ok"):
            return
        fav = bool(j.get("fav"))
        for x in self.items:
            if x.get("i") == idx:
                x["f"] = fav
        # 收藏增删会改变收藏视图的成员，按 id 重新定位，避免位置对不上壁纸。
        self._restore_cur()
        self._render()
        self.toast("已保存到收藏夹" if fav else "已取消收藏")

    def open_story(self):
        it = self.current_item()
        if it and it.get("s"):
            QDesktopServices.openUrl(QUrl(it["s"]))

    def _apply_fov_visibility(self, enabled):
        """勾选自动更换后才显示时间框；边框随勾选态切换以呼应左侧勾选框。"""
        self.fovpreset.setVisible(enabled)
        self.fovpreset.setProperty("on", "true" if enabled else "false")
        self.fovpreset.style().unpolish(self.fovpreset)
        self.fovpreset.style().polish(self.fovpreset)

    def _save_fov(self, *_):
        """勾选框控制开关、下拉只选时间；任一变化都立即落盘，无「保存」按钮。"""
        enabled = self.fov_check.isChecked()
        self._apply_fov_visibility(enabled)
        data = self.fovpreset.currentData()
        interval, unit = data if data else (30, "min")
        try:
            http_json("/favcfg/set?enabled=%d&interval=%d&unit=%s" %
                      (1 if enabled else 0, interval, unit))
        except Exception:
            pass

    def _load_fov(self):
        try:
            cfg = http_json("/favcfg")
        except Exception:
            return
        unit = cfg.get("unit", "min")
        interval = int(cfg.get("interval", 0) or 0)
        if unit == "day":
            # 兼容旧「天」配置：折算成小时后归入系统预设（1小时）
            unit, interval = "hour", 1
        key = (0, unit) if unit in ("login", "wake") else (interval, unit)
        idx = next((i for i, p in enumerate(FOV_PRESETS) if p[1:] == key), -1)
        if idx < 0:
            idx = 5  # 30分钟
        # 先断开两个信号，避免加载配置时误写回后端
        try:
            self.fov_check.toggled.disconnect(self._save_fov)
            self.fovpreset.currentIndexChanged.disconnect(self._save_fov)
        except TypeError:
            pass
        self.fovpreset.setCurrentIndex(idx)
        self.fov_check.setChecked(bool(cfg.get("enabled")))
        self._apply_fov_visibility(bool(cfg.get("enabled")))
        self.fov_check.toggled.connect(self._save_fov)
        self.fovpreset.currentIndexChanged.connect(self._save_fov)

    def apply_current(self):
        v = self.visible()
        if not v or self.applying:
            return
        it = v[self.cur] if 0 <= self.cur < len(v) else None
        if not it or it.get("i") == self.last_applied:
            return
        self.applying = True
        ok = False
        try:
            # 带上当前视图，主程序据此记住壁纸是在「全部」还是「收藏」设的，
            # 托盘左键点击时就能打开对应视图。
            j = http_json("/set/%d?quiet=1&view=%s" % (it.get("i"), self.view))
            ok = bool(j.get("ok"))
            if ok:
                self.last_applied = it.get("i")
        except Exception:
            pass
        self.applying = False
        if not ok:
            QTimer.singleShot(900, self.apply_current)
        else:
            v2 = self.visible()
            now = v2[self.cur] if 0 <= self.cur < len(v2) else None
            if now and now.get("i") != self.last_applied:
                QTimer.singleShot(0, self.apply_current)

    def toast(self, msg):
        self.toast_text.setText(msg)
        self.toast_lbl.adjustSize()
        self.toast_lbl.move((self.width() - self.toast_lbl.width()) // 2,
                            self.height() - self.toast_lbl.height() - 18)
        self.toast_lbl.show()
        self.toast_lbl.raise_()
        self.toast_timer.start(1000)

    # ---------- 窗口显隐 ----------
    def _workarea_bottom_sample(self):
        """采样一次工作区底边（排除 dock/taskbar）并缓存。

        这是弹出链路里最大的延迟源：原实现每次 show 都 fork xprop/wmctrl 子进程。
        dock 位置在会话内几乎不变，进程启动时采样一次即可，后续直接复用。
        每 30 秒最多重采一次，兼顾 dock 自动隐藏/分辨率变化。
        """
        now = time.monotonic()
        if self._workarea_bottom and now - self._workarea_bottom[1] < 30:
            return self._workarea_bottom[0]
        scr = self.app.primaryScreen().geometry()
        bottom = None
        # 首选 EWMH 工作区：deepin 下 _NET_WORKAREA 精确排除 dock/taskbar。
        try:
            out = subprocess.check_output(["xprop", "-root", "_NET_WORKAREA"], timeout=1)
            nums = [int(v.strip()) for v in out.decode("utf-8", "ignore")
                    .split("=", 1)[1].split(",")]
            if len(nums) == 4:
                bottom = nums[1] + nums[3]
        except Exception:
            pass
        # 兜底：从 wmctrl 找 dock 窗口顶边
        if bottom is None:
            try:
                out = subprocess.check_output(["wmctrl", "-lG"], timeout=1)
                for line in out.decode("utf-8", "ignore").splitlines():
                    parts = line.split(None, 7)
                    if len(parts) < 7:
                        continue
                    low = line.lower()
                    if "dock" not in low and "taskbar" not in low:
                        continue
                    x0, y0, w0, h0 = map(int, parts[2:6])
                    if w0 >= scr.width() // 2 and h0 <= 120 and y0 >= scr.height() // 2:
                        bottom = y0
                        break
            except Exception:
                pass
        if bottom is None:
            bottom = self.app.primaryScreen().availableGeometry().bottom() + 1
        self._workarea_bottom = (bottom, now)
        return bottom

    def _place_window(self):
        """右下角定位：以真实 dock 顶边为基准，四边留白一致且不触发窗口吸附。"""
        scr = self.app.primaryScreen().geometry()
        # 按用户截图：右侧与底部到任务栏都留约 10px，既不贴死也不抬高。
        gap = 10
        bottom = self._workarea_bottom_sample()
        # show() 后 WM 会加标题栏，frameGeometry 比客户区高；
        # move() 定位的是窗口框原点，所以要把这部分高度扣掉，客户区底边才真正留 gap。
        frame_top = max(0, self.frameGeometry().height() - self.height())
        # QRect.right() 是最后一个像素坐标（含端点），用它算会多留 1px；
        # 这里用 x + width 取真正的右边界，保证右边距恰好是 gap。
        x = max(gap, scr.x() + scr.width() - self.width() - gap)
        y = max(gap, bottom - self.height() - gap - frame_top)
        self.move(x, y)

    def show_gallery(self, view, cur_wall_id=-1):
        # 先处理视图切换（按壁纸 id 记住旧视图、恢复新视图选中项），
        # 让后续刷新与渲染都基于目标视图，避免先闪到旧壁纸再切回来。
        view_changed = view != self.view
        if view_changed:
            self._remember_cur()
            self.view = view
            self._restore_cur()
        # 数据里已同时包含全部/收藏，切标签不需要重新 HTTP 拉取或清空图片缓存。
        # 只有数据过期（>60s）或尚未就绪才刷新，减少首次弹出的等待。
        stale = not self._data_ready or (time.monotonic() - self._data_ts > 60)
        if stale:
            self._load_data()
        elif view_changed:
            self._render()
        else:
            # 内容没变：只把当前缩略图滚进视野，不再重建控件/重载图片。
            self._scroll_cur_thumb()
        # 托盘唤起时把选中项对准当前桌面壁纸；这样 _render 触发的 apply_current
        # 不会把壁纸改成「该视图上次选中的那张」。仅当目标视图包含这张壁纸时
        # 才定位（收藏视图里没有它时保持视图自己的记忆项，不乱跳）。
        if cur_wall_id >= 0:
            self._focus_wallpaper(cur_wall_id)
        # 直接定位 + 显示，不再用 60ms 延迟等 WM：无框窗口 frame 偏移固定，
        # 进程启动时已采样工作区，定位无需 fork；下一次事件循环再校准一次即可。
        self._place_window()
        self.show()
        self.raise_()
        self.activateWindow()
        QTimer.singleShot(0, self._place_window)
        # show 后 stage 才完成最终布局；补一次按真实尺寸重设大图，避免刚启动时大小不对。
        QTimer.singleShot(0, self._reapply_photo_size)
        # 工具窗口不进任务栏：窗口 ID 不变，skip_taskbar 属性只设一次，
        # 避免每次弹出都 fork wmctrl 拖慢速度。
        if not self._taskbar_set:
            self._taskbar_set = True
            try:
                subprocess.run(["wmctrl", "-i", "-r", hex(int(self.winId())),
                                "-b", "add,skip_taskbar,skip_pager"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1)
            except Exception:
                pass
        # 失焦监控：Qt focusOut 立即触发 + 低频兜底轮询，关闭更快且不卡界面。
        self.win_id = int(self.winId())
        # 首次显示时 WM 尚未稳定激活窗口（Qt.Tool 不抢焦点，deepin 下尤其慢），
        # 给 600ms 宽限；之后唤回很快，用 120ms 保持点外部关闭跟手。
        grace = 0.6 if not self._ever_shown else 0.12
        self._ever_shown = True
        self._focus_grace_until = time.monotonic() + grace
        self._blur_since = 0.0
        if not self.focus_timer.isActive():
            self.focus_timer.start(50)

    def _focus_wallpaper(self, wall_id):
        """把当前视图的选中项对准指定壁纸 id（若在该视图内），并同步记忆。"""
        v = self.visible()
        idx = next((k for k, x in enumerate(v) if x.get("i") == wall_id), -1)
        if idx < 0:
            return
        if idx == self.cur:
            # 已经对准当前壁纸：只需同步记忆，不必重复渲染
            self._remember_cur()
            return
        self.cur = idx
        self._remember_cur()
        self._render_thumbs()
        self._load_main()
        self._scroll_cur_thumb()
        # 让 last_applied 与当前壁纸对齐：目标就是当前壁纸，重设也是同一张，
        # 桌面视觉不变；同时避免下次切到别张时被误判成「刚应用过」。
        QTimer.singleShot(0, self.apply_current)

    def _is_active(self):
        # 鼠标停在画廊窗口内 = 用户正在操作：绝不判定为失焦。
        # activateWindow() 对 Qt.Tool 窗口不总生效，仅靠 activeWindow 会在
        # deepin 首次弹出时误判失焦，导致刚打开就被 hide。
        try:
            pos = self.mapFromGlobal(QCursor.pos())
            if self.rect().adjusted(-6, -6, 6, 6).contains(pos):
                return True
        except Exception:
            pass
        aw = QApplication.activeWindow()
        if aw is not None:
            return aw is self or self.isAncestorOf(aw)
        try:
            out = subprocess.check_output(["xdotool", "getactivewindow"], timeout=0.3)
            return int(out.decode().strip()) == self.win_id
        except Exception:
            return True

    def focusOutEvent(self, e):
        super().focusOutEvent(e)
        if self.isVisible():
            # 立即复查一次；20ms 后再兜一次，兼顾点外部秒关与下拉弹层不误关。
            self._check_focus()
            QTimer.singleShot(20, self._check_focus)

    def _check_focus(self):
        if not self.isVisible():
            self.focus_timer.stop()
            self._blur_since = 0.0
            return
        now = time.monotonic()
        if now < self._focus_grace_until:
            return
        if self._is_active():
            self._blur_since = 0.0
            return
        # 失焦需持续 150ms 才 hide：单次采样可能撞上 WM 激活的瞬时状态，
        # 旧实现 focusOut 立刻 + 20ms 两次就能凑够，刚打开就被误关。
        if self._blur_since == 0.0:
            self._blur_since = now
            return
        if now - self._blur_since < 0.15:
            return
        self.hide()
        self.focus_timer.stop()
        self._blur_since = 0.0

    def eventFilter(self, obj, e):
        if obj is self.titlebar:
            if e.type() == QEvent.MouseButtonPress and e.button() == Qt.LeftButton:
                self._drag_pos = e.globalPos() - self.frameGeometry().topLeft()
                return True
            if e.type() == QEvent.MouseMove and self._drag_pos is not None:
                self.move(e.globalPos() - self._drag_pos)
                return True
            if e.type() == QEvent.MouseButtonRelease:
                self._drag_pos = None
                return True
        return super().eventFilter(obj, e)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Right:
            self.go(1)
        elif e.key() == Qt.Key_Left:
            self.go(-1)
        elif e.key() == Qt.Key_Escape:
            self.hide()
        else:
            super().keyPressEvent(e)

    # ---------- 控制通道 ----------
    def _setup_server(self):
        self._listen_tries = 0
        self._retry_listen()

    def _retry_listen(self):
        if self.server.isListening():
            return
        self._listen_tries += 1
        if self.server.listen(QHostAddress("127.0.0.1"), CTRL_PORT):
            return
        # 已有画廊进程占用控制端口时，新进程直接退出，避免出现第二个同名窗口。
        if self._listen_tries >= 3:
            QTimer.singleShot(0, self.app.quit)
            return
        QTimer.singleShot(400, self._retry_listen)

    def _setup_keepalive(self):
        self.ka = QTimer(self)
        self.ka.timeout.connect(self._check_parent)
        self.ka.start(5000)

    def _check_parent(self):
        try:
            http_get("/favicon.png", timeout=2)
            self.fatal_ticks = 0
        except Exception:
            self.fatal_ticks += 1
            if self.fatal_ticks >= 3:
                QTimer.singleShot(0, self.app.quit)

    def on_new_connection(self):
        while self.server.hasPendingConnections():
            sock = self.server.nextPendingConnection()
            sock.readyRead.connect(lambda s=sock: self._read_cmd(s))

    def _read_cmd(self, sock):
        try:
            raw = bytes(sock.readAll()).decode("utf-8", "ignore").strip()
        except Exception:
            return
        sock.disconnectFromHost()
        for line in raw.splitlines():
            parts = line.split("\t")
            if parts[0] == "show":
                view = parts[1] if len(parts) > 1 else "all"
                cur_id = -1
                if len(parts) > 2:
                    try:
                        cur_id = int(parts[2])
                    except ValueError:
                        pass
                self.show_gallery(view, cur_id)
            elif parts[0] == "quit":
                QTimer.singleShot(0, self.app.quit)


def main():
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    g = Gallery(app)
    g.server.newConnection.connect(g.on_new_connection)
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
