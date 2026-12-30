# -*- coding: utf-8 -*-
"""LitheScape 壁纸画廊原生窗口（PyQt5）。

由 Rust 主程序释放到 ~/.cache/lithescape/ 后以 python3 启动，常驻运行。
数据/图片/设壁纸/收藏等全部走本地 HTTP 后端（Rust 提供）；本脚本只负责 UI。
视觉样式对齐早期浏览器版（gallery.rs 内嵌 HTML/CSS），配色/圆角/阴影/对齐一致。

进程间通信：监听 127.0.0.1:<ctrl_port> 的 QTcpServer，Rust 点托盘时发一行命令：
    show\tall      显示并切到「每日壁纸」（必应壁纸）
    show\tfav      显示并切到「我的收藏」
    quit           退出进程
点击面板外即 hide()（保留图片在内存），再点托盘 show() 唤回，毫秒级；Windows 下单纯失焦（Alt+Tab / 通知）不关闭，与 Linux 对齐。
"""
import sys
import re
import json
import os
import socket
import time
import math
import random
import traceback
import functools
import base64
import ctypes
from collections import namedtuple
from datetime import date, datetime
from urllib.parse import quote
import urllib.request
import subprocess
from PyQt5.QtCore import (
    Qt, QTimer, QUrl, QRect, QRectF, QPoint, QPointF, QEvent, pyqtSignal, QProcess, QObject,
    QRunnable, QThreadPool, QSize,
)
from PyQt5.QtGui import (
    QPixmap, QImage, QColor, QDesktopServices, QIcon, QCursor, QPalette,
    QPainter, QPainterPath, QPen, QBrush, QFont, QFontMetrics, QFontMetricsF,
    QLinearGradient, QFontDatabase,
)
from PyQt5.QtWidgets import (
    QApplication, QWidget, QLabel, QPushButton, QHBoxLayout, QVBoxLayout,
    QScrollArea, QGraphicsDropShadowEffect, QComboBox, QFrame, QGridLayout,
    QLineEdit, QListWidget, QListWidgetItem, QSizePolicy, QSpacerItem,
    QStyledItemDelegate, QFileDialog, QDialog, QTextEdit,
)
from PyQt5.QtNetwork import QTcpServer, QHostAddress

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 0
CTRL_PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 28765
BASE = "http://127.0.0.1:%d" % PORT
# 平台与统一目录约定：
#   Linux  : /usr/share/lithescape（图标/字体/署名），~/.config/lithescape，
#            ~/.local/state/lithescape，~/.cache/lithescape
#   Windows : {app}（由 LITHESCAPE_APP_DIR 传入，含 icons/fonts/runtime），
#            %APPDATA%\LitheScape，%LOCALAPPDATA%\LitheScape
IS_WIN = (os.name == "nt")
# 画廊与天气卡片的默认字体：Linux 随包 Noto Sans CJK SC，Windows 显式用
# 系统自带的微软雅黑（Microsoft YaHei UI），避免写 Linux 字体名后静默回退
# 到不确定的系统默认字体。大号时间数字另用系统自带细体 Microsoft YaHei UI Light，
# 贴近 Linux Noto Sans CJK SC ExtraLight(200) 的细笔画。
DEFAULT_UI_FONT = "Microsoft YaHei UI" if IS_WIN else "Noto Sans CJK SC"
DEFAULT_TIME_FONT = "Microsoft YaHei UI Light" if IS_WIN else "Noto Sans CJK SC"


_APP_DIR = os.environ.get("LITHESCAPE_APP_DIR", "")
if IS_WIN:
    if not _APP_DIR:
        _APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(sys.executable)))
    _APP_DIR = os.path.abspath(_APP_DIR)
    _LOCAL_APPDATA = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
    _STATE_DIR = os.path.join(_LOCAL_APPDATA, "LitheScape")
    _CACHE_DIR = os.path.join(_STATE_DIR, "cache")
    _APPDATA = os.environ.get("APPDATA", os.path.expanduser("~"))
    _CONFIG_DIR = os.path.join(_APPDATA, "LitheScape")
else:
    _STATE_DIR = os.path.expanduser("~/.local/state/lithescape")
    _CACHE_DIR = os.path.expanduser("~/.cache/lithescape")
    _CONFIG_DIR = os.path.expanduser("~/.config/lithescape")

# Lucide 开源图标（ISC 许可），随 deb / 安装包安装；源脚本目录优先（便于本地调试）。
ICON_DIR = os.environ.get(
    "LITHESCAPE_ICONS",
    os.path.join(_APP_DIR, "icons") if IS_WIN else "/usr/share/lithescape/icons")
_ICON_CACHE = {}
def icon_pixmap(name, size, color=None, dy=0):
    """加载随包安装的 Lucide PNG 图标，带缓存；缺图时返回空图不崩溃。

    color 不为空时把墨迹染成指定颜色：图标源文件统一是 #707070，
    深色模式下放在 #202328 卡片上几乎看不见。缓存键带上颜色，
    深浅主题切换不会互相污染。

    dy≠0 时把墨迹在画布内整体下移 dy px（顶部留透明、底部裁掉），
    用于底部导航：12px CJK 文字墨迹中心比图标低约 1px，图标下移后真正对齐。
    """
    key = (name, size, color, dy)
    if key in _ICON_CACHE:
        return _ICON_CACHE[key]
    pm = QPixmap(os.path.join(ICON_DIR, name + ".png"))
    if pm.isNull():
        local = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons", name + ".png")
        pm = QPixmap(local)
    if not pm.isNull():
        pm = pm.scaled(size, size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        if color:
            pm = tint_pixmap(pm, color)
        if dy:
            shifted = QPixmap(pm.size())
            shifted.fill(Qt.transparent)
            p = QPainter(shifted)
            p.drawPixmap(0, dy, pm)
            p.end()
            pm = shifted
    _ICON_CACHE[key] = pm
    return pm


def tint_pixmap(pm, color):
    """保留 alpha 把图标墨迹染成 color（SourceIn，不改变透明度）。"""
    out = QPixmap(pm.size())
    out.fill(Qt.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.Antialiasing)
    p.drawPixmap(0, 0, pm)
    p.setCompositionMode(QPainter.CompositionMode_SourceIn)
    p.fillRect(out.rect(), QColor(color))
    p.end()
    return out


def apply_row_labels(row, c):
    """设置行标题/副标题的统一配色（字号固定，跟着主题文字色走）。"""
    lab_title = getattr(row, "lab_title", None)
    if lab_title is not None:
        lab_title.setStyleSheet(
            "QLabel#settitle { color:%s; background:transparent; font-size:12px; }" % c["text"])
    lab_sub = getattr(row, "lab_sub", None)
    if lab_sub is not None:
        lab_sub.setStyleSheet(
            "QLabel#setsub { color:%s; background:transparent; font-size:11px; }" % c["muted"])


def refresh_row_icon(row):
    """设置行图标按当前主题重染；set_icon 与 apply_colors 共用。"""
    name, lab = getattr(row, "_icon_name", None), getattr(row, "icon_lab", None)
    if not name or lab is None:
        return
    tint = (row.c or {}).get("muted")
    pm = icon_pixmap(name, 16, tint)
    if not pm.isNull():
        lab.setPixmap(pm)
        lab.show()


# 配色以 lithescape-design-contract.md 为准（2026-12-06 经 Qt QPalette 实测）。
# 强调色从旧的暗青 #2a7f9e 改为契约亮蓝 #308CC6：效果图的开关/选中态/按钮
# 全是这个亮蓝，旧值偏暗发灰是「实际效果和设计稿差很大」的主因之一。
LIGHT = {
    "bg": "#EFEFEF", "surface": "#ffffff", "text": "#1A1A1A",
    # 次要文字沿用 Linux 上游 #5A5A5A：启用 FreeType + 全 hinting 后，
    # 灰字在 Windows 分层窗口上同样清晰，无需再改黑补偿（保持跨端配色一致）。
    "muted": "#5A5A5A",
    "border": "#D6D6D6", "border_soft": "#E8E8E8", "border_strong": "#C9C9C9",
    "accent": "#308CC6", "accent2": "#60A8D8",
    "btn": "#f4f6f8", "btn_hover": "#e7ebef", "thumb": "#e8ecf0",
    "navbg": (255, 255, 255, 220),
    "shadow": (20, 30, 45, 42),
    # 设计稿 surface-alt：设置区浅灰底、分组标题条（契约 #F7F7F7）。
    "surface_alt": "#F2F2F2",
    # 导入卡虚线框 + 加号：比 muted 浅、偏冷灰蓝，与画廊主色更协调。
    "addcard": "#aeb9c4", "addcard_fill": "#f4f7f9",
}
# 0.2.99：主题颜色对齐 LitheTouch（取自 LitheZones 11 色 + 新增墨黑）。
# 色值来源：LitheTouch SettingsViewModel.IconToneOptions 与 AccentColorService.ToneColors，
# 深浅一对分别对应亮色底/暗色底上的强调色。列表即下拉顺序，名字即显示文案。
THEME_COLORS = (
    ("blue", "蔚蓝", "#2D7FF9", "#1B66D9"),
    ("green", "青绿", "#00A870", "#008F5F"),
    ("purple", "紫罗兰", "#8E5CF7", "#7645D8"),
    ("orange", "暖橙", "#F5A623", "#D88C12"),
    ("red", "朱红", "#E54545", "#C93636"),
    ("cyan", "青蓝", "#00A0B0", "#008A99"),
    ("indigo", "靛青", "#4457C9", "#3546A8"),
    ("pine", "松绿", "#2E7D5B", "#23674A"),
    ("rose", "玫红", "#D81B60", "#B81550"),
    ("amber", "琥珀", "#B7791F", "#9C6415"),
    ("slate", "石墨", "#5B6573", "#4A535F"),
    ("inkblack", "墨黑", "#2F353C", "#1E2228"),
)
THEME_COLOR_NAMES = {k: n for k, n, _a, _b in THEME_COLORS}
THEME_COLOR_PALETTE = {k: (a, b) for k, _n, a, b in THEME_COLORS}
# 旧配置键兼容：0.2.98 之前的 teal/violet 就是现在的青绿/紫罗兰，
# 不映射会让老用户下拉回退到第一项「蔚蓝」，看起来像主题色被重置。
THEME_COLOR_ALIAS = {"teal": "green", "violet": "purple"}

DARK = {
    "bg": "#14161A", "surface": "#202328", "text": "#F2F4F8",
    "muted": "#8A909C",
    "border": "#343840", "border_soft": "#2E323C", "border_strong": "#454B56",
    "accent": "#3B8AF5", "accent2": "#5CA5FA",
    "btn": "#262a31", "btn_hover": "#333842", "thumb": "#2a2e35",
    "navbg": (24, 26, 31, 210),
    "shadow": (0, 0, 0, 150),
    "surface_alt": "#262A31",
    "addcard": "#596672", "addcard_fill": "#22272e",
}

# Windows 侧「浅色 / 深色」采用 Windows 系统 Fluent 配色，与系统风格统一；
# Linux 侧继续沿用上游 LIGHT / DARK。浅色下默认强调色随系统 DWM AccentColor
# 动态读取（见 _win_system_accent），手选「主题颜色」仍可覆盖；深色下两端
# 均忽略主题颜色，统一中性灰白高亮（对齐 Linux 0.2.89）。
LIGHT_WIN = dict(LIGHT)
LIGHT_WIN.update({
    "bg": "#F3F3F3", "surface": "#FFFFFF", "text": "#1A1A1A",
    "muted": "#5C5C5C",
    "border": "#E5E5E5", "border_soft": "#F0F0F0", "border_strong": "#C9C9C9",
    "accent": "#0078D4", "accent2": "#4CC2FF",
    "btn": "#FFFFFF", "btn_hover": "#F3F3F3", "thumb": "#E8E8E8",
    "navbg": (243, 243, 243, 230),
    "shadow": (0, 0, 0, 36),
    "surface_alt": "#F9F9F9",
    "addcard": "#8A8A8A", "addcard_fill": "#FAFAFA",
})
DARK_WIN = dict(DARK)
DARK_WIN.update({
    "bg": "#202020", "surface": "#2B2B2B", "text": "#FFFFFF",
    "muted": "#A6A6A6",
    "border": "#3F3F3F", "border_soft": "#333333", "border_strong": "#5C5C5C",
    "accent": "#D8DCE3", "accent2": "#AEB4BF",
    "btn": "#333333", "btn_hover": "#404040", "thumb": "#3F3F3F",
    "navbg": (32, 32, 32, 225),
    "shadow": (0, 0, 0, 120),
    "surface_alt": "#262626",
    "addcard": "#767676", "addcard_fill": "#262626",
})

# 当前规格（0.2.89）：窗口 360×520，缩略图四列四行正好铺满。
# 标题栏 32 + 大图(stage 自适应) + 底部栏(缩略图/设置区)，三段导航 56px 内嵌在底部栏。
WIN_W, WIN_H = 360, 520
# 天气卡片时间字体（0.2.76）。用具名字段代替裸元组：此前按位置解包 5 字段时
# 一旦字段数变动就抛 ValueError 让 Qt 脚本退出（用户看到画廊和浮层一起消失）。
# 系统自带的「系统默认」不随包分发；其余 20 款随 deb 装到
# /usr/share/fonts/truetype/lithescape/。
TimeFont = namedtuple("TimeFont", "key label family weight bundled")
TIME_FONTS = [
    TimeFont("default",   "系统默认",   DEFAULT_TIME_FONT, 200, True),
    TimeFont("led",       "数码字体",   "LED",              400, False),
    TimeFont("orbitron",  "科幻机甲",   "Orbitron",         500, False),
    TimeFont("sharetech", "科技终端",   "Share Tech Mono",  400, False),
    TimeFont("oxanium",   "赛博电竞",   "Oxanium",          500, False),
    TimeFont("audiowide", "未来宽体",   "Audiowide",        400, False),
    TimeFont("rajdhani",  "工业细长",   "Rajdhani",         300, False),
    TimeFont("grotesk",   "现代几何",   "Space Grotesk",    400, False),
    TimeFont("wallpoet",  "霓虹灯管",   "Wallpoet",         400, False),
    TimeFont("monoton",   "霓虹条纹",   "Monoton",          400, False),
    TimeFont("tektur",    "可变科幻",   "Tektur",           400, False),
    TimeFont("chakrapetch", "棱角科技", "Chakra Petch",     400, False),
    TimeFont("quantico",  "战术科技",   "Quantico",         400, False),
    TimeFont("aldrich",   "工业方体",   "Aldrich",          400, False),
    TimeFont("electrolize", "荧光电极", "Electrolize",      400, False),
    TimeFont("blackops",  "军事模板",   "Black Ops One",    400, False),
    TimeFont("russo",     "重装方块",   "Russo One",        400, False),
    TimeFont("keania",    "粗犷标题",   "Keania One",       400, False),
    TimeFont("dseg7",     "老计算器",   "DSEG7 Classic",    400, False),
    TimeFont("sairastencil", "模板科技", "Saira Stencil One", 400, False),
    TimeFont("fugaz",     "霓虹厚体",   "Fugaz One",        400, False),
]
FONT_DIR = os.path.join(_APP_DIR, "fonts") if IS_WIN else "/usr/share/fonts/truetype/lithescape"
# 字号/位置的可调区间集中定义：下拉选项与渲染 clamp 共用同一份，
# 避免两处数字漂移（用户要求 80~120% / -15~15）。
TIME_SCALE_VALUES = (80, 90, 100, 110, 120)
TIME_OFFSET_VALUES = (-15, -10, -5, 0, 5, 10, 15)
TIME_SCALE_MIN, TIME_SCALE_MAX = TIME_SCALE_VALUES[0], TIME_SCALE_VALUES[-1]
TIME_OFFSET_MIN, TIME_OFFSET_MAX = TIME_OFFSET_VALUES[0], TIME_OFFSET_VALUES[-1]


def _clamp_int(value, default, lo, hi):
    """脏配置安全转 int 并钳制到 [lo, hi]；无效值回退 default。"""
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


def _time_style(cfg, key):
    """读某款字体的 (字号倍率, 位置偏移)，统一 clamp 到设置页同一份区间。"""
    cfg = cfg or {}
    scale = _clamp_int((cfg.get("time_font_scale") or {}).get(key, 100),
                       100, TIME_SCALE_MIN, TIME_SCALE_MAX)
    offset = _clamp_int((cfg.get("time_font_offset") or {}).get(key, 0),
                        0, TIME_OFFSET_MIN, TIME_OFFSET_MAX)
    return scale, offset


def _clamp_popup_x(x, popup_w, anchor):
    """把弹层横坐标夹在「宿主窗口 ∩ 屏幕」可用区内（左右各留 6px）。

    三个自绘下拉共用：宿主窗口右边缘和屏幕右边缘取较小者，避免弹层越界；
    可用区过窄时保持原值，不强行压缩到不可用位置。
    """
    win = anchor.window().frameGeometry()
    screen = QApplication.desktop().availableGeometry(anchor)
    margin = 6
    min_x = max(win.left(), screen.left()) + margin
    max_x = min(win.right(), screen.right()) - popup_w - margin
    return max(min_x, min(x, max_x)) if max_x >= min_x else x


def _is_descendant(parent, obj):
    """安全判断 obj 是否是 parent 的子控件：QWindow 等非 QWidget 会直接返回 False。

    Qt 的 isAncestorOf 只接受 QWidget；事件过滤器可能收到顶层 QWindow，
    直接传进去会抛 TypeError 打断事件处理（异常日志里出现过）。
    """
    if obj is parent:
        return True
    if not isinstance(obj, QWidget):
        return False
    try:
        return parent.isAncestorOf(obj)
    except Exception:
        return False


# Qt 脚本异常兜底：字体渲染/设置回调一旦抛 Python 异常，绝不让它带崩常驻画廊。
# 日志落盘便于事后定位，但用户侧表现为「字体没切成/回退默认」，而不是程序消失。
_EXCEPTION_LOG = os.path.join(_STATE_DIR, "qt-exceptions.log")
# 同一处异常 5 秒内只落盘一次：滚轮连续切字体时异常可能高频重复，
# 不节流的话日志会瞬间膨胀。日志只用于事后定位，重复条目没有价值。
_EXCEPTION_LAST = {}
_EXCEPTION_DEDUP_SEC = 5.0
# 日志上限 256KB，超过就只保留尾部：避免长期常驻时无限增长。
_EXCEPTION_LOG_MAX = 256 * 1024


def _write_exception(where, exc_type=None, exc=None, tb=None):
    try:
        now = time.time()
        last = _EXCEPTION_LAST.get(where, 0.0)
        if now - last < _EXCEPTION_DEDUP_SEC:
            return
        _EXCEPTION_LAST[where] = now
        os.makedirs(os.path.dirname(_EXCEPTION_LOG), exist_ok=True)
        if tb is not None:
            text = "".join(traceback.format_exception(exc_type, exc, tb))
        else:
            text = traceback.format_exc()
        entry = "\n=== %s %s ===\n%s" % (
            where, time.strftime("%Y-%m-%d %H:%M:%S"), text)
        # 超限则截断保留尾部（保留最近一次异常上下文）。
        try:
            if os.path.getsize(_EXCEPTION_LOG) > _EXCEPTION_LOG_MAX:
                with open(_EXCEPTION_LOG, "r", encoding="utf-8", errors="ignore") as fp:
                    tail = fp.read()[-_EXCEPTION_LOG_MAX // 2:]
                with open(_EXCEPTION_LOG, "w", encoding="utf-8") as fp:
                    fp.write(tail)
        except OSError:
            pass
        with open(_EXCEPTION_LOG, "a", encoding="utf-8") as fp:
            fp.write(entry)
    except Exception:
        pass


def _guard_slot(fn):
    """装饰字体相关槽函数：异常只记录，不向 Qt 事件循环冒泡。"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            _write_exception(fn.__name__)
            return None
    return wrapper


def _install_exception_guard():
    """兜底捕获漏网的 Python 异常（含 PyQt 槽函数），避免整窗异常退出。"""
    def hook(exc_type, exc, tb):
        _write_exception("qt-excepthook", exc_type, exc, tb)
    sys.excepthook = hook


# 字体元数据沿用 CSS 写法（200/300/400/500），但 QFont.setWeight 只接受
# 0~99。曾经直接 setWeight(500)，实测 PyQt 里会变成 116 这种非法字重，
# 长时间运行后切字体容易触发字体引擎异常。这里统一转换成合法 Qt 字重。
_QT_WEIGHT_MAP = {
    100: 0,    # Thin
    200: 20,   # ExtraLight
    300: 25,   # Light
    400: 50,   # Normal
    500: 57,   # Medium
    600: 63,   # DemiBold
    700: 75,   # Bold
    800: 81,   # ExtraBold
    900: 87,   # Black
}


def _qt_weight(weight):
    """CSS 数字字重 -> Qt 合法字重；已经是 0~99 的原样返回。"""
    try:
        w = int(weight)
    except (TypeError, ValueError):
        return 50
    if w in _QT_WEIGHT_MAP:
        return _QT_WEIGHT_MAP[w]
    if 0 <= w <= 99:
        return w
    if w >= 900:
        return 87
    if w >= 700:
        return 75
    if w >= 600:
        return 63
    if w >= 500:
        return 57
    if w >= 300:
        return 25
    if w >= 200:
        return 20
    return 50


def _widest_time_width(font):
    """HH:MM 在给定字体下可能占用的最大像素宽度。

    时间字体里 1 常远窄于 0（Orbitron 80px：11:11≈142px、00:00≈284px），
    若按当前时间文本测占位宽度，字号会定在 11:11 的窄尺寸上，等时间跳到
    10:08 就显示不全。这里取 0~9 中最宽的数字构造上界，保证任意时刻都放得下；
    宽度固定后，其它文字也不会随数字变化左右抖动。
    """
    try:
        fm = QFontMetricsF(font)
        digit = max(fm.width(str(d)) for d in range(10))
        return digit * 4 + fm.width(':')
    except Exception:
        return float(max(16, font.pixelSize())) * 3.2


def _fixed_digit_width(font, template):
    """按「最宽数字模板」测固定宽度，供温度/范围等数字 label 钉宽防跳动。

    模板里每个 '8' 代表一个数字位，按 0~9 中最宽的数字计宽，其余字符
    （负号 / ° / 月 / 日 / · 等）按字体实际宽度累加。这样温度从 9° 变
    10°、范围从 9°/3° 变 12°/8° 时，label 宽度恒定、卡片与相邻元素不移位。
    与 _widest_time_width 同理：某些字体 0 比 8 宽，取最宽数字才不会裁字。
    """
    try:
        fm = QFontMetricsF(font)
        digit = max(fm.width(str(d)) for d in range(10))
        return max(1, int(math.ceil(sum(digit if c == "8" else fm.width(c)
                                       for c in template))))
    except Exception:
        return float(max(12, font.pixelSize())) * 0.7 * len(template)


# 天气数字定宽模板：'8' 代表一个数字位，按 0~9 最宽数字计宽（见 _fixed_digit_width）。
# 温度覆盖 -99°~+99°，范围覆盖 -99°/-99°~+99°/+99°，极简日期行还含月/日。
_TEMP_W_TPL = "-88°"
_RANGE_W_TPL = "-88°/-88°"
_M3_DATE_W_TPL = "88月88日 · -88°/-88°"
# 岁序迁流：整行右对齐、按最宽数字模板钉宽，温度/日期位数变化时卡片宽度不跳。
_ALMANAC_DATE_W_TPL = "88月88日 星期四 · 农历 冬月十六"
_ALMANAC_WX_W_TPL = "当前 -88°C · 最高 -88°C 最低 -88°C"


def _fit_time_width(font):
    """时间数字间距微调：以 88:88 为宽度标准，温和收紧过松的字距。

    用户以 88:88 为视觉标准：holder 宽度按它定，右侧距离保持稳定。
    部分字体（老计算器/霓虹管）字形本身字距偏松，这里做小幅负字距收紧；
    幅度限制在 -3px 以内，避免 Audiowide 这类 0 比 8 宽很多的字体挤成一团。

    返回调整字距后的字体。
    """
    try:
        fm = QFontMetricsF(font)
        per_char = fm.width("8")
        # 目标：5 个字符的总字距收紧约 8px（每字符间隔约 -2px），封顶 -3px。
        tighten = -min(3.0, max(0.0, (per_char - 8.0) * 0.08))
        if tighten < -0.2:
            font.setLetterSpacing(QFont.AbsoluteSpacing, tighten)
        return font
    except Exception:
        return font


def time_ink_bias(font):
    """数字墨迹中心相对 QLabel 行框中心的垂直偏移（正数=墨迹偏下）。

    QLabel 的 AlignVCenter 居中「行框」(ascent+descent)，而数字墨迹
    (capHeight)在行框中并不居中：ascent/descent 不对称的字体默认就
    偏高/偏低。两种卡片风格都按本函数反向补偿时间 label 的 y，
    新增字体只要注册到 TIME_FONTS 即自动适用，无需为该字体手调位置。
    """
    try:
        fm = QFontMetricsF(font)
        cap = float(fm.capHeight())
        if cap <= 1:
            cap = float(fm.ascent()) * 0.72
        return (float(fm.ascent()) - float(fm.descent())) / 2.0 - cap / 2.0
    except Exception:
        return 0.0


def time_right_overflow_pad(font):
    """右对齐时间数字「字形右溢出 + 阴影」所需的最小右余量。

    QGraphicsDropShadowEffect 会把绘制裁到 label 自身矩形；QLabel 右对齐
    把文字 advance 右缘落在 contentsRect 右缘（label 右缘 - pad_right）。
    斜体/装饰字体的字形轮廓会越过 advance 右缘（实测 Fugaz One 小卡
    +11.7px、Black Ops One 小卡 +16.5px），pad_right 只留 14px 时末位
    数字右缘被垂直平切，而大卡同字号下溢出为 0 故完整——这正是「同字体
    大卡完整、小卡被切」的根因。

    按当前字体/字号实测最大右溢出 + 阴影余量（blurRadius=4 + offset=1
    + 抗锯齿与取整 5）自动计算，新字体与大小卡缩放都自动适用，无需逐款手调。
    """
    try:
        fm = QFontMetricsF(font)
        ov = 0.0
        for txt in ("88:88", "02:02", "15:40", "23:59", "00:00"):
            ov = max(ov, float(fm.boundingRect(txt).right()) - float(fm.width(txt)))
        return int(math.ceil(ov)) + 10
    except Exception:
        return 0


def _almanac_time_px(family, base_px, scale=100):
    """按 88:88 归一各字体视觉宽度后的岁序迁流时间字号（大/小卡与光栅化基准共用）。"""
    f = QFont(family)
    f.setPixelSize(base_px)
    f.setWeight(_qt_weight(700))
    try:
        w88 = QFontMetricsF(f).width("88:88")
        ratio = (base_px * (230.0 / 80.0) / w88) if w88 > 1 else 1.0
    except Exception:
        ratio = 1.0
    return max(16, int(round(base_px * scale / 100.0 * ratio)))


class _AlmanacTimeScaleFilter(QObject):
    """岁序迁流时间统一光栅化基准：以大卡字号光栅化再等比缩放到小卡。

    大小卡时间本应严格等比（小卡 = 大卡 × MINI_SMALL_SCALE），但同一字体的
    数字轮廓在 FreeType 不同像素字号下会被网格拟合得不同：Fugaz One 的「2」
    在 54~64px 右下斜脚被压成近垂直（看起来像被切），大卡 82px 则完整斜收。
    小卡直接以 59px 重新光栅化破坏了等比关系，造成「同字体大卡完整、小卡
    末位数字明显不同」的观感差异——此时 pad 已足够、并非 label 矩形裁切。

    该过滤器拦截 g_time 的绘制：enabled 时以大卡基准字号 base_px（当前字体、
    字重）光栅化到离屏 pixmap，再用 SmoothTransformation 等比缩放到显示字号
    绘制，使大小卡末位数字轮廓严格等比、观感一致。文字 advance 右缘按
    label 右缘 - pad 对齐（三行右缘保持齐平），阴影由 label 自带的
    QGraphicsDropShadowEffect 统一施加；新字体自动适用，不逐款手调、不换字体、
    不改显示尺寸与布局。
    """
    _MARGIN = 20

    def __init__(self, parent=None):
        super().__init__(parent)
        self.enabled = False
        self.base_px = 0
        self._cache = None

    def eventFilter(self, obj, ev):
        if not self.enabled or ev.type() != QEvent.Type.Paint:
            return False
        txt = obj.text()
        disp_px = obj.font().pixelSize()
        if not txt or self.base_px <= disp_px + 1:
            return False
        try:
            margin = self._MARGIN
            fb = QFont(obj.font())
            fb.setPixelSize(self.base_px)
            key = (txt, disp_px, self.base_px, fb.family(), fb.weight())
            if self._cache is None or self._cache[0] != key:
                pm = self._render(fb, txt, disp_px, margin)
                adv_in_pm = ((margin + float(QFontMetricsF(fb).width(txt))) *
                             (disp_px / float(self.base_px)))
                self._cache = (key, pm, adv_in_pm)
            _, pm, adv_in_pm = self._cache
            x = obj.width() - obj.contentsMargins().right() - adv_in_pm
            y = (obj.height() - pm.height()) // 2
            painter = QPainter(obj)
            painter.drawPixmap(int(round(x)), y, pm)
            painter.end()
            return True
        except Exception:
            _write_exception("_AlmanacTimeScaleFilter.eventFilter")
            return False

    def _render(self, fb, txt, disp_px, margin):
        fm = QFontMetricsF(fb)
        tw = int(math.ceil(fm.width(txt))) + 2 * margin
        th = int(math.ceil(fm.height())) + 2 * margin
        pm = QPixmap(tw, th)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setFont(fb)
        p.setPen(QColor(255, 255, 255))
        p.drawText(QRectF(margin, 0, tw - margin, th),
                   Qt.AlignLeft | Qt.AlignVCenter, txt)
        p.end()
        ratio = disp_px / float(self.base_px)
        return pm.scaled(int(round(tw * ratio)), int(round(th * ratio)),
                         Qt.KeepAspectRatio, Qt.SmoothTransformation)


def screen_margins(small):
    """墨迹到屏幕边缘统一 48px 时反推的窗口 margin（上/下/右）。

    两种卡片风格的几何计算共用同一组常量，避免两处漂移；数值与优化前一致。
    """
    return (26, 33, 31) if small else (24, 37, 32)


def paint_value_with_arrow(painter, rect, text, font, color, arrow_color=None,
                           arrow_gap=6, arrow_size=5, right_pad=1):
    """自绘「值文字 + 右箭头」：文字墨迹与箭头严格居中、整体贴右。

    为什么不用「›」字符 + QStyle 右对齐（0.2.89 反复返工的根源）：
      1) deepin QStyle 给 QLineEdit/QPushButton 的绘制区在 **绘制时** 才内缩
         一截（drop-down 残留 + frame + advance 空白），几何上量不到，
         所以按 le.x()/le.width() 算的补偿全部落空——实测下拉型留白 19~35px。
      2) 「›」在 CJK 字体里墨迹比数字/汉字低 1~2px，右对齐按 advance 算，
         箭头又自带右侧空白，视觉上既不贴右也不居中。
    自绘后：文字用 QPainter 直接画在算好的位置（不走 QStyle），箭头是折线，
    右缘 = rect.right() - right_pad，与字体/样式无关，两端机器表现一致。

    painter 需已 begin；调用方负责 setRenderHint(Antialiasing)。
    返回箭头左缘 x，供需要热区/调试的调用方使用。
    """
    # 0.2.89 重影真因：deepin/X11 下 QPainter.drawText 默认用 LCD 子像素抗锯齿，
    # 字边缘出现橙/蓝彩边，肉眼看就是「文字重影」。QLabel/QStyle 画的文字是
    # 灰度抗锯齿，所以别处都干净。这里复制一份字体关掉子像素（不影响其它文字），
    # 实测彩边像素 462→0。
    font = QFont(font)
    # Windows 走 FreeType 透明分层窗口本身就是灰度抗锯齿，
    # 不再额外改 styleStrategy，保持与左侧 QLabel 完全同一套字体属性。
    if not IS_WIN:
        font.setStyleStrategy(font.styleStrategy() | QFont.NoSubpixelAntialias)
    fm = QFontMetricsF(font)
    painter.setFont(font)
    text = text or ""
    tw = fm.width(text)
    # 箭头：一条 > 折线，高 arrow_size，宽 arrow_size*0.6。
    aw = max(3.0, arrow_size * 0.6)
    arrow_x = rect.right() - right_pad - aw
    text_right = arrow_x - arrow_gap
    # 垂直：实测文字墨迹中心（tightBoundingRect 相对基线的偏移），
    # 让文字墨迹与箭头共用一条中线。不能用 time_ink_bias——那是数字 capHeight
    # 补偿，套到 CJK 上方向反了（实测箭头/文字仍差 1.7~5px）。
    cy = rect.center().y()
    if text:
        tbr = fm.tightBoundingRect(text)
        ink_off = (tbr.top() + tbr.bottom()) / 2.0  # 墨迹中心相对基线（负值）
    else:
        ink_off = 0.0
    baseline_y = cy - ink_off
    painter.setPen(QPen(QColor(color)))
    if text:
        # 按基线定位：drawText(QPointF) 的 y 是基线，x 是文字左缘。
        painter.drawText(QPointF(text_right - tw, baseline_y), text)
    if arrow_color is not None:
        painter.setPen(QPen(QColor(arrow_color), 1.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.drawLine(QPointF(arrow_x, cy - arrow_size / 2.0),
                         QPointF(arrow_x + aw, cy))
        painter.drawLine(QPointF(arrow_x + aw, cy),
                         QPointF(arrow_x, cy + arrow_size / 2.0))
    return arrow_x


def register_time_fonts():
    """注册随包安装的时间字体。QFontDatabase 加载后按 family 名即可引用。
    系统自带字体无需注册；缺字体时静默跳过，QFont 自动回退默认字体。"""
    from PyQt5.QtGui import QFontDatabase
    try:
        names = sorted(os.listdir(FONT_DIR))
    except OSError:
        return
    for name in names:
        if name.lower().endswith(".ttf"):
            try:
                QFontDatabase.addApplicationFont(os.path.join(FONT_DIR, name))
            except Exception:
                pass


def time_font_meta(key):
    for font in TIME_FONTS:
        if font.key == key:
            return font
    return TIME_FONTS[0]

# 小窗左右留白。设计稿 440 宽窗口里大图/缩略图卡左右留白 14px。
GUTTER = 14
# 大图卡上下留白（设计稿：标题栏下沿约 4px、分组标题上方约 6px）。
# 与 GUTTER 分开：大图按宽度铺满 412，高度吃满 stage 剩余的约 212，
# 不能再四边同用 GUTTER=14，否则大图会缩到 412×194。
BIG_PAD_V = 5
# 缩略图网格：每行固定 4 张、固定显示 4 行（0.2.89 由 3 行增至 4 行）。
# 间距 8px：4 列平分可用宽后正好铺满（440 宽时 4×97+3×8=412，
# 360 宽时 4×77+3×8=332），左右留白严格相等，不再把取整余数堆到右侧。
THUMB_GAP = 8
THUMB_COLS = 4
THUMB_ROWS = 4
# 桌面天气卡片宽度：城市定位框与之同宽（用户要求右侧/上侧距离一致）
# 只给视口前后各一行预加载缩略图：收藏上百张时不再一次性读几百 MB 原图。
THUMB_BUFFER_ROWS = 1
THUMB_DISK_CACHE = os.path.join(_CACHE_DIR, "thumbs")
# 七日行自身左右内边距：对齐时间墨迹时要先扣掉它，否则星期列会多右移 4px。
DAY_ROW_GUTTER = 4


def _thumb_metrics(avail):
    """按可用宽算缩略图统一尺寸：(卡片宽, 卡片高, 四行内容高)。

    窗口固定尺寸、缩略图区左右各留 GUTTER，故 avail 恒为 WIN_W-2*GUTTER；
    几处布局/渲染共用这一个公式，避免任何一处漏改导致缩略图与设置区不等高。
    """
    tw = max(48, int((avail - (THUMB_COLS - 1) * THUMB_GAP) / THUMB_COLS))
    th = int(tw * 9 / 16)
    content_h = th * THUMB_ROWS + THUMB_GAP * (THUMB_ROWS - 1) + 6
    return tw, th, content_h


# 本机回环请求必须绕过系统/会话代理。deepin 会话里若设置了 http_proxy，
# urllib 会先把 127.0.0.1 的请求发给代理，代理返回 502 或超时；看门狗连续
# 3 次失败就会 app.quit()，表现为「改字体时天气卡片/整个画廊突然退出」。
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_get(path, timeout=6):
    with _LOCAL_OPENER.open(BASE + path, timeout=timeout) as r:
        return r.read()


def http_json(path, timeout=6):
    return json.loads(http_get(path, timeout).decode("utf-8"))


def wallpaper_date_text(d):
    """统一日期显示（月/日/年）：必应取 YYYYMMDD，本地图取保存时间戳。

    本地壁纸的 enddate 是 local_<毫秒>，旧代码按 YYYYMMDD 切片会得到
    「l_/20/loca」这类乱码；这里解析成真正的保存日期。
    """
    if not d:
        return ""
    if d.startswith("local_"):
        try:
            return time.strftime("%m/%d/%Y", time.localtime(int(d[6:]) / 1000.0))
        except Exception:
            return ""
    if len(d) >= 8 and d[:8].isdigit():
        return "%s/%s/%s" % (d[4:6], d[6:8], d[:4])
    return ""


def _thumb_cache_path(key):
    """缩略图磁盘缓存：按壁纸 id 命名，二次打开收藏夹无需重读大原图。"""
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", key)[:80]
    return os.path.join(THUMB_DISK_CACHE, "qt_%s.jpg" % safe)


def _is_popup_self(widget, obj):
    """弹层事件归属判定：兼容 X11 下事件目标是 QWindow 而非 QWidget 的情况。"""
    if widget is None or obj is None:
        return False
    if obj is widget or _is_descendant(widget, obj):
        return True
    try:
        handle = widget.windowHandle()
        return handle is not None and (obj is handle or
                                       (hasattr(obj, "handle") and obj.handle() is handle))
    except Exception:
        return False


@functools.lru_cache(maxsize=32)
def heart_shape(size):
    """把 SVG 心形路径按 size 缩放成 QPainterPath（24x24 viewBox）。

    缩略图每帧都要画心形，size 只有几个离散整数值，缓存避免反复建 8 段贝塞尔。
    """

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


def _win_reg_dword(subkey, value):
    """读取 HKCU 下 REG_DWORD，失败返回 None（仅 Windows 调用）。"""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as k:
            v, _ = winreg.QueryValueEx(k, value)
            return int(v)
    except Exception:
        return None


def _win_apps_dark():
    """Windows「界面模式 = 自动」跟随默认应用模式 AppsUseLightTheme（0=深色）。

    与 SystemUsesLightTheme（任务栏 / 开始菜单）区分开：用户希望在「自定义颜色模式」
    下画廊跟随应用外观，而不是任务栏外观。
    """
    v = _win_reg_dword(
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        "AppsUseLightTheme")
    return v == 0 if v is not None else False


def _win_system_accent(dark=False):
    """读取 Windows 系统强调色（DWM AccentColor，ABGR），返回 (accent, accent2)。

    按明暗做轻度对比度适配，对应 Windows 自己生成的浅/深强调色变体；
    注册表不可用时回退 Windows 默认蓝。
    """
    v = _win_reg_dword(r"Software\Microsoft\Windows\DWM", "AccentColor")
    if v is None:
        return ("#0078D4", "#4CC2FF") if not dark else ("#60CDFF", "#9BE2FF")
    rgb = (v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF)

    def _mix(target, ratio):
        return tuple(int(round(c * (1 - ratio) + t * ratio))
                     for c, t in zip(rgb, target))

    lum = 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]
    if dark:
        base = rgb if lum >= 130 else _mix((255, 255, 255), min(0.55, (130 - lum) / 220))
        second = tuple(int(round(c * 0.75 + 255 * 0.25)) for c in base)
    else:
        base = rgb if lum <= 175 else _mix((0, 0, 0), min(0.45, (lum - 175) / 180))
        second = tuple(int(round(c * 0.70 + 255 * 0.30)) for c in base)
    return ("#%02X%02X%02X" % base, "#%02X%02X%02X" % second)


def system_window_radius():
    """读取系统窗口圆角半径，异常回退 8。

    Windows 11 系统窗口圆角为 8px；deepin 控制中心把系统圆角存在
    org.deepin.xsettings dtk-window-radius（本机为 8）；不可用时回退 8。
    """
    if IS_WIN:
        return 8
    try:
        out = subprocess.check_output(
            ["gsettings", "get", "org.deepin.xsettings", "dtk-window-radius"],
            stderr=subprocess.DEVNULL, timeout=1).decode("utf-8", "ignore").strip()
        r = int(out)
        return r if 0 <= r <= 32 else 8
    except Exception:
        return 8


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
    """大图翻页箭头：只画 chevron，不加圆底；深色描边保证浅色壁纸仍可读。"""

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
        # 到头后箭头整体灰透，和旧版 .nav:disabled 一致。
        if not self.isEnabled():
            p.setOpacity(0.35)
        # 24x24 viewBox 的 chevron 缩放到 16x16；按钮仍用 36px 便于点击，
        # 但不再画圆形底/边框。墨迹中心落在按钮中心，便于在 _place_nav 里
        # 按底部文字边缘精确对齐。
        s = 16.0 / 24.0
        ox = oy = 10.0
        pts = ([QPointF(16, 5), QPointF(8, 12), QPointF(16, 19)] if self.left
               else [QPointF(8, 5), QPointF(16, 12), QPointF(8, 19)])
        path = QPainterPath()
        first = pts[0]
        path.moveTo(ox + first.x() * s, oy + first.y() * s)
        for q in pts[1:]:
            path.lineTo(ox + q.x() * s, oy + q.y() * s)
        p.setBrush(Qt.NoBrush)
        # 浅色壁纸上纯白箭头容易看不清：先描一圈半透明深色底，再压白箭头。
        p.setPen(QPen(QColor(0, 0, 0, 115), 4.2, Qt.SolidLine,
                      Qt.RoundCap, Qt.RoundJoin))
        p.drawPath(path)
        p.setPen(QPen(QColor("#ffffff"), 2.4 if self.hover else 2.0,
                      Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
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
        # 设计稿里心形与问号同为透明描边、视觉等大：问号圆外沿是 18px、
        # 描边 1.6px。心形路径在 24x24 viewBox 里只占 20 宽，按 hsize+1
        # 缩放后外沿约 17.4px，与问号圆一致；内部保持透明，不再用半透明
        # 白色填充（填充会让心形看起来比问号更满、更大）。
        shape = heart_shape(self.hsize + 1)
        p.translate(-0.5, -0.6)
        if self.on:
            p.setBrush(QBrush(QColor("#ffffff")))
        else:
            p.setBrush(Qt.NoBrush)
        pen = QPen(QColor("#ffffff"), max(1.6, self.hsize / 11.0))
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)
        p.drawPath(shape)


class StoryButton(QPushButton):
    """预览图右上角的图片故事入口：白色描边圆 + 问号，视觉与右下角收藏心形一致。"""

    def __init__(self, size, parent=None):
        super().__init__(parent)
        self.bsize = size
        self.setFixedSize(size, size)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("图片故事")
        self.setFlat(True)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        s = self.bsize
        lw = max(1.6, s / 11.0)
        # 圆心直接落在控件中心；旧版先 translate(1,1) 又用 (1,1) 起始的文字框，
        # 相当于把问号额外往右下挪了 1px，视觉上明显不在圈中央。
        p.setPen(QPen(QColor("#ffffff"), lw))
        # 设计稿是“白色描边圆 + 问号”，圆内完全透明，能看见底下的壁纸；
        # 旧版给圆填了 76/255 白色，放大后明显是一块发白的圆底。
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(QRectF(lw / 2, lw / 2, s - lw, s - lw))
        f = QFont("Noto Sans")
        f.setPixelSize(max(9, int(s * 0.68)))
        f.setBold(True)
        p.setFont(f)
        p.setPen(QColor("#ffffff"))
        # AlignCenter 对齐的是字符推进盒，"?" 的墨迹在盒里并不对称；
        # 按字形实际包围盒中心摆放，保证问号在圆内视觉居中。
        fm = QFontMetricsF(f)
        br = fm.boundingRect("?")
        p.drawText(QPointF(s / 2.0 - br.center().x(),
                           s / 2.0 - br.center().y()), "?")


class ThumbCard(QWidget):
    """缩略图卡片：16:9 cover 圆角、未选中半透明、选中蓝边、右上角心形。"""

    def __init__(self, pm, active, fav, c, on_click, on_fav, show_fav=True):
        super().__init__()
        self.pm = pm
        self.active = active
        self.fav = fav
        self.c = c
        self.on_click = on_click
        self.on_fav = on_fav
        # show_fav=False：不画心形角标，右上角点击也归入切图（视觉与交互一致）。
        # 每日壁纸只给已收藏的显示；我的收藏整页都不显示（全都是收藏，无需标记）。
        self.show_fav = show_fav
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
        r = self.c.get("radius_thumb", 5)
        path.addRoundedRect(QRectF(0, 0, w, h), r, r)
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
            # 选中框由 2px 直角描边改为 1px 圆角描边：沿图片自身的圆角路径，
            # 边框更细且与缩略图四角贴合，不再出现直角压圆角的突兀感。
            p.save()
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(self.c["accent"]), 1))
            p.drawPath(path)
            p.restore()
        # 右上角心形角标（设计稿：与大图右上角收藏心形同侧同处理）
        # 只在该卡允许显示时绘制：每日壁纸仅已收藏的显示，收藏库整页不显示。
        if self.show_fav:
            fs = max(10, min(14, int(w * 0.16)))
            geo = heart_shape(fs - 2)
            p.save()
            p.translate(w - fs - 2, 2)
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
        # 右上角心形区域点收藏，其余点切图；不显示心形时右上角也归入切图，
        # 避免收藏库里看不到图标却误触取消收藏。
        fs = max(10, min(14, int(self.width() * 0.16)))
        hx, hy = self.width() - fs - 2, 2
        if self.show_fav and hx <= pos.x() <= hx + fs and hy <= pos.y() <= hy + fs:
            self.on_fav()
        else:
            self.on_click()


class ThumbLoadSignals(QObject):
    """后台缩略图加载的信号载体（QRunnable 不是 QObject，需独立承载信号）。"""
    loaded = pyqtSignal(str, int, object)   # (key, gen, QImage)


class HttpJsonSignals(QObject):
    """后台 HTTP 请求的信号载体：done(request_id, ok, json_or_none)。"""
    done = pyqtSignal(int, bool, object)


class HttpJsonTask(QRunnable):
    """在线程池里发本地 HTTP 请求，避免耗时后端操作卡住 UI。

    切页/设壁纸时后端 set_wallpaper 会真的写桌面壁纸（下载、文件 IO、系统
    调用），原来在 QTimer(0) 里同步执行，"有时候切换会卡顿"就来自这里。
    后台线程只做 HTTP + JSON，主线程收到结果后再更新状态。
    """

    def __init__(self, path, req_id, signals, timeout=6):
        super().__init__()
        self.path = path
        self.req_id = req_id
        self.signals = signals
        self.timeout = timeout
        self.setAutoDelete(True)

    def run(self):
        try:
            data = http_json(self.path, self.timeout)
            self.signals.done.emit(self.req_id, bool(data.get("ok")), data)
        except Exception:
            self.signals.done.emit(self.req_id, False, None)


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
            # 缩略图先走 640x360 小图接口：下载量从 ~330KB 降到 ~40KB，
            # 解码也快得多。失败时回退 /img（可能是刚补下载的大图），避免空白。
            try:
                data = http_get("/thumb/%d.jpg" % self.idx, timeout=15)
            except Exception:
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


class MainImageSignals(QObject):
    """后台预取大图的信号载体：loaded(key, QImage)。"""
    loaded = pyqtSignal(str, object)


class MainImagePrefetchTask(QRunnable):
    """空闲时预取另一视图的当前大图，只入内存缓存、绝不改当前显示。

    切「每日壁纸/我的收藏」第一次进入某张图时，_load_main 原本在主线程
    同步 GET /img 再解码 4K 原图（实测约 190ms），这就是用户感知的卡顿。
    后台先把它取回来，切标签时直接命中 pix_cache，界面零阻塞。
    """
    def __init__(self, idx, key, signals):
        super().__init__()
        self.idx = idx
        self.key = key
        self.signals = signals
        self.setAutoDelete(True)

    def run(self):
        empty = QImage()
        try:
            data = http_get("/img/%d.jpg" % self.idx, timeout=15)
            img = QImage()
            if img.loadFromData(data):
                self.signals.loaded.emit(self.key, img)
                return
        except Exception:
            pass
        self.signals.loaded.emit(self.key, empty)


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
        if IS_WIN:
            # Windows 无 deepin DBus 文件对话框，直接用系统原生 QFileDialog。
            QTimer.singleShot(0, self._fallback_dialog)
            return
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
            self._fallback_dialog("创建原生对话框失败：%s" % err)
            return
        self.dialog_path = self._gv(out)
        # Qt QFileDialog::FileMode: ExistingFiles = 3（多选文件）
        self._call(self.dialog_path, self.DLG_IF + ".setFileMode", "3")
        # 必须显式 setAcceptMode(AcceptOpen=0)：deepin 的 statusbar 按钮栏
        # （确认/取消）由 setAcceptMode 触发 setMode(kOpen) 才渲染；
        # 只调 setFileMode 弹出来的是纯文件管理器窗口，底部没有确认按钮。
        self._call(self.dialog_path, "org.freedesktop.DBus.Properties.Set",
                   "'%s'" % self.DLG_IF, "'acceptMode'", "<0>")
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

    def _fallback_dialog(self, err=""):
        """deepin 原生对话框不可用时的兜底：Qt 标准 QFileDialog。

        原生对话框依赖文件管理器的私有 DBus 接口，系统大版本升级后可能改名或移除。
        标准对话框是 Qt 自带实现，不依赖 deepin 接口，外观朴素但选图功能不丢。
        """
        self._done = True
        self._cleanup()
        if err:
            print("[lithescape] %s；改用 Qt 标准文件对话框" % err,
                  file=sys.stderr, flush=True)
        parent = self.parent() if isinstance(self.parent(), QWidget) else None
        try:
            files, _ = QFileDialog.getOpenFileNames(
                parent, "选择本地壁纸（可多选）", "",
                "图片 (*.jpg *.jpeg *.png *.bmp *.webp)")
        except Exception as e:
            print("[lithescape] 标准文件对话框失败：%s" % e,
                  file=sys.stderr, flush=True)
            files = []
        self._finish(list(files) if files else None)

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

    def _scroll_by(self, delta, snap=True):
        bar = self.verticalScrollBar()
        if bar.maximum() <= 0:
            return
        step = getattr(self, "_snap_step", 0)
        # 缩略图区按整行滚动：视口高与内容高都对齐到行步进，滚轮/触摸
        # 无论滚多少像素，落点都吸附到整行，行间距在任何滚动位置都一致。
        # 拖动（snap=False）保持逐像素跟手，松手前不影响。
        if step and snap:
            rows = max(1, int(round(abs(delta) / float(step))))
            base = int(round(bar.value() / float(step))) * step
            # Qt 约定 delta>0 = 向上滚 = 看上面的内容 = 滚动条 value 减小，
            # 与下面 else 分支 value-delta 同向。原来写成 + 导致滚轮方向反了。
            target = base - (rows * step if delta > 0 else -rows * step)
            bar.setValue(max(0, min(int(target), bar.maximum())))
        else:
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
                    self._scroll_by(dy, snap=False)  # 拖动逐像素跟手，不做整行吸附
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


# ---------------- 桌面时间天气浮层 ----------------
# 透明无背景板，直接压在桌面壁纸上；固定在屏幕左上角，不可拖动。
# 白字 + 细描边保证任意壁纸可读。与画廊共用同一 Qt 进程与本地 HTTP 后端。

# 农历表与辅助闭包提到模块级：_lunar_info 由 1 秒定时器每秒调用，
# 之前每次都重建 201 元素表 + 5 个闭包。表模块级只建一次，结果按日期缓存。
_LUNAR_TABLE = [

        0x04bd8, 0x04ae0, 0x0a570, 0x054d5, 0x0d260, 0x0d950, 0x16554, 0x056a0, 0x09ad0, 0x055d2,
        0x04ae0, 0x0a5b6, 0x0a4d0, 0x0d250, 0x1d255, 0x0b540, 0x0d6a0, 0x0ada2, 0x095b0, 0x14977,
        0x04970, 0x0a4b0, 0x0b4b5, 0x06a50, 0x06d40, 0x1ab54, 0x02b60, 0x09570, 0x052f2, 0x04970,
        0x06566, 0x0d4a0, 0x0ea50, 0x06e95, 0x05ad0, 0x02b60, 0x186e3, 0x092e0, 0x1c8d7, 0x0c950,
        0x0d4a0, 0x1d8a6, 0x0b550, 0x056a0, 0x1a5b4, 0x025d0, 0x092d0, 0x0d2b2, 0x0a950, 0x0b557,
        0x06ca0, 0x0b550, 0x15355, 0x04da0, 0x0a5d0, 0x14573, 0x052b0, 0x0a9a8, 0x0e950, 0x06aa0,
        0x0aea6, 0x0ab50, 0x04b60, 0x0aae4, 0x0a570, 0x05260, 0x0f263, 0x0d950, 0x05b57, 0x056a0,
        0x096d0, 0x04dd5, 0x04ad0, 0x0a4d0, 0x0d4d4, 0x0d250, 0x0d558, 0x0b540, 0x0b6a0, 0x195a6,
        0x095b0, 0x049b0, 0x0a974, 0x0a4b0, 0x0b27a, 0x06a50, 0x06d40, 0x0af46, 0x0ab60, 0x09570,
        0x04af5, 0x04970, 0x064b0, 0x074a3, 0x0ea50, 0x06b58, 0x055c0, 0x0ab60, 0x096d5, 0x092e0,
        0x0c960, 0x0d954, 0x0d4a0, 0x0da50, 0x07552, 0x056a0, 0x0abb7, 0x025d0, 0x092d0, 0x0cab5,
        0x0a950, 0x0b4a0, 0x0baa4, 0x0ad50, 0x055d9, 0x04ba0, 0x0a5b0, 0x15176, 0x052b0, 0x0a930,
        0x07954, 0x06aa0, 0x0ad50, 0x05b52, 0x04b60, 0x0a6e6, 0x0a4e0, 0x0d260, 0x0ea65, 0x0d530,
        0x05aa0, 0x076a3, 0x096d0, 0x04afb, 0x04ad0, 0x0a4d0, 0x1d0b6, 0x0d250, 0x0d520, 0x0dd45,
        0x0b5a0, 0x056d0, 0x055b2, 0x049b0, 0x0a577, 0x0a4b0, 0x0aa50, 0x1b255, 0x06d20, 0x0ada0,
        0x14b63, 0x09370, 0x049f8, 0x04970, 0x064b0, 0x168a6, 0x0ea50, 0x06b20, 0x1a6c4, 0x0aae0,
        0x0a2e0, 0x0d2e3, 0x0c960, 0x0d557, 0x0d4a0, 0x0da50, 0x05d55, 0x056a0, 0x0a6d0, 0x055d4,
        0x052d0, 0x0a9b8, 0x0a950, 0x0b4a0, 0x0b6a6, 0x0ad50, 0x055a0, 0x0aba4, 0x0a5b0, 0x052b0,
        0x0b273, 0x06930, 0x07337, 0x06aa0, 0x0ad50, 0x14b55, 0x04b60, 0x0a570, 0x054e4, 0x0d160,
        0x0e968, 0x0d520, 0x0daa0, 0x16aa6, 0x056d0, 0x04ae0, 0x0a9d4, 0x0a2d0, 0x0d150, 0x0f252,
        0x0d520,
]

_CN_NUM = "零一二三四五六七八九十"
_LUNAR_MONTHS = ["正","二","三","四","五","六","七","八","九","十","冬","腊"]


def _lunar_leapmonth(y):
    return _LUNAR_TABLE[y-1900] & 0xf


def _lunar_leapdays(y):
    return (30 if (_LUNAR_TABLE[y-1900] & 0x10000) else 29) if _lunar_leapmonth(y) else 0


def _lunar_month_days(y, m):
    return 30 if (_LUNAR_TABLE[y-1900] & (0x10000 >> m)) else 29


def _lunar_year_days(y):
    return sum(_lunar_month_days(y, m) for m in range(1, 13)) + _lunar_leapdays(y)


def _lunar_months_of(y):
    leap = _lunar_leapmonth(y)
    seq = []
    for m in range(1, 13):
        seq.append((m, False, _lunar_month_days(y, m)))
        if m == leap:
            seq.append((m, True, _lunar_leapdays(y)))
    return seq


@functools.lru_cache(maxsize=16)
def _lunar_info_cached(dt):
    if dt.year < 1900 or dt.year > 2100:
        return ("", False)
    base = date(1900, 1, 31)
    offset = (dt - base).days
    y = 1900
    while y <= 2100:
        yd = _lunar_year_days(y)
        if offset < yd:
            break
        offset -= yd
        y += 1
    if y > 2100:
        return ("", False)
    is_leap = False
    m = 1
    for mm, lp, dm in _lunar_months_of(y):
        if offset < dm:
            m, is_leap = mm, lp
            break
        offset -= dm
    day = offset + 1
    cn_num = _CN_NUM
    day_cn = ("初" + cn_num[day] if day < 10 else
              "十" if day == 10 else
              "十" + cn_num[day-10] if day < 20 else
              "二十" if day == 20 else
              "二十" + cn_num[day-20] if day < 30 else "三十")
    return (("闰" if is_leap else "") + _LUNAR_MONTHS[m-1] + "月" + day_cn, is_leap)


def _lunar_info(dt):
    """返回 (农历中文, 是否闰月)。1900-2100 lunar info 表，纯内置无依赖。"""
    if type(dt) is not date:  # datetime 是 date 子类，需精确判断
        dt = dt.date()  # 兼容 datetime
    return _lunar_info_cached(dt)

# 天气图标：内嵌 Weather Iconic 开源 SVG（CC BY-SA 3.0）预渲染的透明 PNG。
# 注意：deepin 系统 python3(3.12) 的 PyQt5 不含 QtSvg 模块，运行时若用
# QSvgRenderer 会在 paintEvent 抛 ModuleNotFoundError → Qt fatal abort，
# 导致画廊+天气进程整个崩溃（表现为两个功能都无法显示）。因此开发期把
# SVG 渲染成 PNG 后 base64 内嵌，运行时仅用 QPixmap 绘制，零 QtSvg 依赖。
# 只保留天气本身图标，不再使用太阳/月亮昼夜图标。
_WX_KIND2SVG = {
    "cloud": "cloud", "rain": "rain", "snow": "snow", "fog": "fog",
}

# 开发期预渲染的透明 PNG（256x256，按本体边界裁剪；线条 3.4/64，比上一版略粗，
# 与温度文字笔画更接近；运行时 QPixmap 缩放绘制，零 QtSvg 依赖）。
_WX_PNG_B64 = {
    "cloud": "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",
    "rain": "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",
    "snow": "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",
    "fog": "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"
}
_WX_PIXMAP_CACHE = {}
_WX_SCALED_CACHE = {}


# 腾讯天气图标（134×134）实测：各图标内容最长边约占画布 94%、中心 (0.5, 0.5)，
# 即「逐张各自填满画布并居中」，而非整套统一缩放。所有其它来源都按同一口径
# 逐张裁掉透明留白、等比缩放居中，切换任意来源时大小与位置均与腾讯一致。
_WX_ICON_FILL = 0.94


def _wx_pixmap(name):
    """取缓存的透明 PNG QPixmap（懒解码；按腾讯口径逐张缩放居中一次）。"""
    pm = _WX_PIXMAP_CACHE.get(name)
    if pm is None:
        raw = base64.b64decode(_WX_PNG_B64[name])
        pm = QPixmap()
        pm.loadFromData(raw, "PNG")
        if not pm.isNull():
            pm = _wx_fit_content(pm.toImage(), pm.width())
        _WX_PIXMAP_CACHE[name] = pm
    return pm


def _weather_icon_painter(painter, kind, cx, cy, size, color):
    """用内嵌 PNG 绘制天气图标（零 QtSvg 依赖，兼容所有 PyQt5 版本）。"""
    name = _WX_KIND2SVG.get(kind, "cloud")
    pm = _wx_pixmap(name)
    if pm.isNull():
        return
    target = max(1, int(round(size)))
    ck = (name, target)
    scaled = _WX_SCALED_CACHE.get(ck)
    if scaled is None:
        scaled = pm.scaled(target, target, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        if len(_WX_SCALED_CACHE) > 64:
            _WX_SCALED_CACHE.clear()
        _WX_SCALED_CACHE[ck] = scaled
    painter.drawPixmap(int(round(cx - target / 2.0)), int(round(cy - target / 2.0)), scaled)


# 腾讯天气在线彩色图标（可选，不内置；初次运行后台全量缓存到状态目录，按需补齐）。
# 与 tianqi.qq.com 网页现用图标一致：currentweather/{day|night}/{原始码}.png，
# 42 个有效天气码 × 昼夜共 84 张，透明 PNG，单张约 2~5KB、合计约 200KB。
# 权威码表取自 tianqi.qq.com 主 JS 的 weaherTypeKeys（"99" 码 CDN 无图，已剔除）。
# 程序初次运行即由后台线程池一次性缓存到 _WX_ONLINE_DIR（仅用户状态目录，
# 不随包分发、不改版权署名），之后仅缺图时按需补下；全程不阻塞 GUI 线程。
_WX_ONLINE_BASE = "https://mat1.gtimg.com/pingjs/ext2020/weather/pc/icon/currentweather"
_WX_ONLINE_DIR = os.path.join(_STATE_DIR, "wx_icons")
_WX_ONLINE_CODES = (
    "00", "01", "02", "03", "04", "05", "06", "07", "08", "09",
    "10", "11", "12", "13", "14", "15", "16", "17", "18", "19",
    "20", "21", "22", "23", "24", "25", "26", "27", "28", "29",
    "30", "31", "32", "49", "53", "54", "55", "56", "57", "58",
    "301", "302",
)
# 内置开源天气图标包（随 deb / 安装包安装；署名见 CREDITS.txt）
_WX_PACK_DIR = os.path.join(_APP_DIR, "icons", "weather") if IS_WIN else "/usr/share/lithescape/icons/weather"
_WX_PACK_SRC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons", "weather")
_WX_PACK_SOURCES = (
    "meteocons_fill", "meteocons_flat", "meteocons_line", "meteocons_mono",
    "qweather_fill", "weathericons",
)
# 与 Rust config.rs WEATHER_ICON_SOURCES 严格同序同名（gallery.rs 断言锁定）
_WX_ICON_OPTS = [
    ("builtin", "轻格白描"),
    ("tencent", "腾讯天气"),
    ("meteocons_fill", "Meteocons fill"),
    ("meteocons_flat", "Meteocons flat"),
    ("meteocons_line", "Meteocons line"),
    ("meteocons_mono", "Meteocons mono"),
    ("qweather_fill", "和风天气 · 填充"),
    ("weathericons", "Weather Icons"),
]
# 彩色/原色套系用轻描边；白描与白色单色套系用与白色文字一致的黑色柔光
_WX_SOFT_SHADOW_SOURCES = ("tencent", "meteocons_fill", "meteocons_flat", "meteocons_line")
_WX_ICON_SOURCE = "builtin"          # builtin / tencent / _WX_PACK_SOURCES，默认 builtin
_WX_ONLINE_CACHE = {}                # (period, code) -> QPixmap
_WX_ONLINE_SCALED = {}               # (period, code, target) -> QPixmap
_WX_PACK_CACHE = {}                  # (source, period, phenomenon) -> QPixmap
_WX_PACK_SCALED = {}                 # (source, period, phenomenon, target) -> QPixmap
_WX_ONLINE_FAIL = set()              # 下载失败的 (period, code)，本次进程内不再重试
_WX_ONLINE_INFLIGHT = set()          # 正在下载的 (period, code)
_WX_ICON_INSTANCES = []              # 所有 WeatherIcon 实例，切换来源/下载完成时统一重绘


def _wx_period():
    """按本地时间近似白天/夜间（与腾讯天气网页图标口径一致）。"""
    return "day" if 6 <= datetime.now().hour < 18 else "night"


class WxIconSignals(QObject):
    """在线图标下载完成的信号载体（QRunnable 不是 QObject）。"""
    loaded = pyqtSignal(str, bool)    # (key="day_01", ok)
    prefetched = pyqtSignal(int)      # 初次运行全量预取完成，参数为本次新下载张数


def _wx_download_one(period, code, skip_existing=False):
    """下载单张腾讯在线图标到磁盘缓存；返回 (key, ok, downloaded)。

    skip_existing=True：已存在且非空则直接跳过（初次运行全量预取用，避免重复联网）。
    """
    key = "%s_%s" % (period, code)
    ok = False
    downloaded = False
    try:
        os.makedirs(_WX_ONLINE_DIR, exist_ok=True)
        dest = os.path.join(_WX_ONLINE_DIR, key + ".png")
        if skip_existing and os.path.isfile(dest) and os.path.getsize(dest) >= 100:
            return key, True, False
        url = "%s/%s/%s.png" % (_WX_ONLINE_BASE, period, code)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = r.read()
        if len(data) < 100:
            raise ValueError("empty icon")
        # 预取与按需下载可能并发写同一图标，用不同临时名避免互相覆盖
        tmp = dest + (".pf.tmp" if skip_existing else ".tmp")
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
        ok, downloaded = True, True
    except Exception:
        pass
    return key, ok, downloaded


class WxIconLoadTask(QRunnable):
    """后台下载单张腾讯在线图标到磁盘缓存，不碰 QPixmap（GUI 线程专属）。"""

    def __init__(self, period, code, signals):
        super().__init__()
        self.period = period
        self.code = code
        self.signals = signals
        self.setAutoDelete(True)

    def run(self):
        key, ok, _ = _wx_download_one(self.period, self.code)
        self.signals.loaded.emit(key, ok)


class WxIconPrefetchTask(QRunnable):
    """初次运行后台全量预缓存：42 码 × 昼夜 = 84 张，已缓存的跳过，不阻塞 GUI。"""

    def __init__(self, signals):
        super().__init__()
        self.signals = signals
        self.setAutoDelete(True)

    def run(self):
        n = 0
        for period in ("day", "night"):
            for code in _WX_ONLINE_CODES:
                _, _, downloaded = _wx_download_one(period, code, skip_existing=True)
                if downloaded:
                    n += 1
        self.signals.prefetched.emit(n)


_WX_ICON_SIGNALS = WxIconSignals()
_WX_ICON_POOL = QThreadPool()
_WX_ICON_POOL.setMaxThreadCount(4)


def _wx_live_icons():
    """清理已 deleteLater 的图标控件，避免七日行反复重建导致实例列表无限增长。"""
    alive = []
    for w in _WX_ICON_INSTANCES:
        try:
            w.objectName()   # 已销毁的 C++ 对象会抛 RuntimeError
            alive.append(w)
        except RuntimeError:
            pass
    _WX_ICON_INSTANCES[:] = alive
    return alive


def _wx_online_load_done(key, ok):
    """后台下载结束（GUI 线程）：填入缓存并触发所有图标重绘。"""
    if key:
        try:
            period, code = key.split("_", 1)
            ck = (period, code)
            if ok:
                pm = QPixmap(os.path.join(_WX_ONLINE_DIR, key + ".png"))
                if not pm.isNull():
                    _WX_ONLINE_CACHE[ck] = pm
                else:
                    _WX_ONLINE_FAIL.add(ck)
            else:
                _WX_ONLINE_FAIL.add(ck)
            _WX_ONLINE_INFLIGHT.discard(ck)
        except Exception:
            pass
    for w in _wx_live_icons():
        try:
            w.update()
        except Exception:
            pass


_WX_ICON_SIGNALS.loaded.connect(_wx_online_load_done)


def _wx_prefetch_done(n):
    """初次运行全量预取结束（GUI 线程）：有新增就触发所有图标重绘一次。"""
    if n > 0:
        for w in _wx_live_icons():
            try:
                w.update()
            except Exception:
                pass


_WX_ICON_SIGNALS.prefetched.connect(_wx_prefetch_done)


def _wx_prefetch_start():
    """启动后台全量预缓存（仅用户状态目录，不随包分发）。每次启动调一次，
    已缓存的图标自动跳过，故只有初次运行真正联网；成本仅为 84 次 stat。"""
    try:
        _WX_ICON_POOL.start(WxIconPrefetchTask(_WX_ICON_SIGNALS))
    except Exception:
        pass


def _wx_norm_code(raw_code):
    """把腾讯原始天气码规范为两位串（如 "7" → "07"），非法码返回空串。"""
    code = str(raw_code or "").strip()
    return "%02d" % int(code) if code.isdigit() else ""


def _wx_online_pixmap(raw_code):
    """按腾讯原始码取在线图标；未就绪则触发异步下载，返回 None 时回退内嵌白描。"""
    code = _wx_norm_code(raw_code)
    if not code:
        return None
    period = _wx_period()
    ck = (period, code)
    pm = _WX_ONLINE_CACHE.get(ck)
    if pm is not None:
        return pm
    if ck in _WX_ONLINE_FAIL or ck in _WX_ONLINE_INFLIGHT:
        return None
    try:
        path = os.path.join(_WX_ONLINE_DIR, "%s_%s.png" % ck)
        if os.path.isfile(path):
            pm = QPixmap(path)
            if not pm.isNull():
                _WX_ONLINE_CACHE[ck] = pm
                return pm
    except Exception:
        pass
    _WX_ONLINE_INFLIGHT.add(ck)
    _WX_ICON_POOL.start(WxIconLoadTask(period, code, _WX_ICON_SIGNALS))
    return None


def _wx_phenomenon(desc="", kind="cloud"):
    """把天气描述归一为 7 类现象（clear/partly-cloudy/cloudy/rain/thunder/snow/fog），
    供内置开源图标包按统一现象名取图。腾讯主源始终带中文 desc，按名字判断最可靠；
    无 desc 时按 4 类 kind 兜底。"""
    d = str(desc or "")
    if d:
        if "雷" in d:
            return "thunder"
        if "雪" in d or "冰雹" in d or "霰" in d:
            return "snow"
        if "雨" in d:
            return "rain"
        if any(k in d for k in ("雾", "霾", "沙", "尘")):
            return "fog"
        if "阴" in d:
            return "cloudy"
        if any(k in d for k in ("多云", "少云", "晴间", "间多云")):
            return "partly-cloudy"
        if "晴" in d:
            return "clear"
        if "云" in d:
            return "cloudy"
    return {"rain": "rain", "snow": "snow", "fog": "fog"}.get(kind, "cloudy")


def _wx_pack_base():
    """内置图标包目录：优先系统安装位置，开发期回退到源码目录。"""
    return _WX_PACK_DIR if os.path.isdir(_WX_PACK_DIR) else _WX_PACK_SRC_DIR


def _wx_alpha_bbox(qimg):
    """返回 QImage 的非透明像素包围盒 (x0,y0,x1,y1)；全透明返回 None。"""
    im = qimg.convertToFormat(QImage.Format_Alpha8)
    w, h, bpl = im.width(), im.height(), im.bytesPerLine()
    ptr = im.constBits()
    ptr.setsize(bpl * h)
    data = bytes(ptr)
    x0, y0, x1, y1 = w, h, 0, 0
    for y in range(h):
        row = data[y * bpl:y * bpl + w]
        left = len(row) - len(row.lstrip(b"\x00"))
        if left == w:
            continue
        right = len(row.rstrip(b"\x00"))
        x0 = min(x0, left)
        x1 = max(x1, right)
        y0 = min(y0, y)
        y1 = max(y1, y + 1)
    return (x0, y0, x1, y1) if x1 > x0 else None


def _wx_fit_content(src_img, side=None, fill=_WX_ICON_FILL):
    """按单张图标的非透明内容包围盒等比缩放并居中，对齐腾讯天气图标口径。

    腾讯图标逐张把内容铺满画布（最长边约占 94%、中心 (0.5, 0.5)），
    因此这里对每张图标单独裁掉留白、按最长边缩放到 side*fill 并居中，
    不逐张拉伸变形；内置白描与 6 套开源包共用本函数，保证与腾讯大小/位置一致。
    """
    if src_img.isNull():
        return None
    side = side or max(src_img.width(), src_img.height())
    box = _wx_alpha_bbox(src_img)
    if not box:
        return QPixmap.fromImage(src_img)
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    scale = (side * fill) / float(max(w, h))
    tw, th = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    dx, dy = (side - tw) // 2, (side - th) // 2
    out = QImage(side, side, QImage.Format_ARGB32)
    out.fill(Qt.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    p.drawImage(QRect(dx, dy, tw, th), src_img, QRect(x0, y0, w, h))
    p.end()
    return QPixmap.fromImage(out)


def _wx_pack_pixmap(source, raw_code="", desc="", kind="cloud", period=None):
    """按来源 + 昼夜 + 天气现象取内置开源图标；找不到返回 None 回退轻格白描。"""
    if source not in _WX_PACK_SOURCES:
        return None
    per = period if period in ("day", "night") else _wx_period()
    phenom = _wx_phenomenon(desc, kind)
    ck = (source, per, phenom)
    if ck in _WX_PACK_CACHE:
        pm = _WX_PACK_CACHE[ck]
        return pm if pm is not None and not pm.isNull() else None
    path = os.path.join(_wx_pack_base(), source, "%s_%s.png" % (per, phenom))
    pm = None
    if os.path.isfile(path):
        img = QImage(path)
        if not img.isNull():
            pm = _wx_fit_content(img, max(img.width(), img.height()))
    _WX_PACK_CACHE[ck] = pm
    return pm


def set_wx_icon_source(source):
    """切换全局天气图标来源（builtin / tencent / 6 套内置开源包），即时刷新所有图标。"""
    global _WX_ICON_SOURCE
    src = source if (source == "builtin" or source == "tencent"
                     or source in _WX_PACK_SOURCES) else "builtin"
    if src == _WX_ICON_SOURCE:
        return
    _WX_ICON_SOURCE = src
    for w in _wx_live_icons():
        try:
            w._apply_shadow()
            w.update()
        except Exception:
            pass


class WeatherIcon(QLabel):
    """天气图标：内嵌「轻格白描」为默认，另可选腾讯在线图标与 6 套内置开源图标包。

    所有来源都走 QPixmap 绘制，无 QtSvg 依赖；腾讯模式按原始天气码与昼夜从
    腾讯 CDN 异步加载，开源包按「天气现象 × 昼夜」从随包 PNG 读取，
    未就绪或取图失败自动回退内嵌白描，并加柔光描边保证浅色壁纸可读性。
    """
    def __init__(self, kind="sun", size=46, parent=None, raw_code="",
                 desc="", period=None):
        super().__init__(parent)
        self.kind = kind
        self.raw_code = str(raw_code or "")
        self.desc = str(desc or "")
        self.period = period
        self.isize = size
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.eff = QGraphicsDropShadowEffect(self)
        self._apply_shadow()
        self.setGraphicsEffect(self.eff)
        _WX_ICON_INSTANCES.append(self)
        if len(_WX_ICON_INSTANCES) > 80:
            _wx_live_icons()

    def _apply_shadow(self):
        # 白色线条（内嵌白描 / 白色单色开源包）需要与白色文字一致的黑色柔光
        # （offset 0,1 / blur 4）；彩色图标自带明暗层次，只加一层很轻描边折中。
        soft = _WX_ICON_SOURCE in _WX_SOFT_SHADOW_SOURCES
        self.eff.setColor(QColor(0, 0, 0, 110 if soft else 200))
        self.eff.setOffset(0, 1)
        self.eff.setBlurRadius(2 if soft else 4)

    def set_kind(self, kind, raw_code=None, desc=None, period=None):
        self.kind = kind
        if raw_code is not None:
            self.raw_code = str(raw_code or "")
        if desc is not None:
            self.desc = str(desc or "")
        if period is not None:
            self.period = period
        self.update()

    def set_size(self, size):
        self.isize = size
        self.setFixedSize(size, size)

    def paintEvent(self, e):
        p = QPainter(self)
        target = max(1, int(round(self.isize)))
        pm = None
        src = _WX_ICON_SOURCE
        if src == "tencent":
            pm = _wx_online_pixmap(self.raw_code)
            ck = (src, _wx_norm_code(self.raw_code), _wx_period(), target)
            scaled_cache = _WX_ONLINE_SCALED
        elif src in _WX_PACK_SOURCES:
            pm = _wx_pack_pixmap(src, self.raw_code, self.desc, self.kind, self.period)
            per = self.period if self.period in ("day", "night") else _wx_period()
            ck = (src, per, _wx_phenomenon(self.desc, self.kind), target)
            scaled_cache = _WX_PACK_SCALED
        else:
            ck, scaled_cache = None, None
        if pm is not None and not pm.isNull():
            scaled = scaled_cache.get(ck)
            if scaled is None:
                scaled = pm.scaled(target, target, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                if len(scaled_cache) > 64:
                    scaled_cache.clear()
                scaled_cache[ck] = scaled
            p.drawPixmap(int(round(self.width()/2.0 - scaled.width()/2.0)),
                         int(round(self.height()/2.0 - scaled.height()/2.0)), scaled)
        else:
            _weather_icon_painter(p, self.kind, self.width()/2.0, self.height()/2.0,
                                  self.isize, "#ffffff")
        p.end()



def wx_row_font_px(small=False):
    """七日行统一字号：大卡 12px、小卡 11px；两种卡片风格共用同一基准。

    0.2.97：此前时段格固定 11px、日期/高低温列固定 13px，浮光掠影与极致
    简约看起来字号忽大忽小。统一由本函数给出，避免两套样式各自漂移。
    """
    return 11 if small else 12


class WeatherHourCell(QWidget):
    """七日展开区中列的「固定时段」天气：时段名 + 小图标 + 温度。

    0.2.95 用户定稿：不再显示 3时/4时 这类逐小时具体时刻（看着像时间列、
    且各时段挤在左侧一小块），改成「早晨/中午/夜间」等固定时段，横向
    均匀铺满日期列与高低温列之间的空白，体现这一天的天气变化趋势。
    卡片宽度与行高不变；时段数按卡片宽度取（宽卡 3 个、窄卡 2 个）。
    """
    def __init__(self, slot_name, kind, temp, small=False, parent=None, raw_code="",
                 desc="", period=None):
        super().__init__(parent)
        self.setFixedHeight(30)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        # 0.2.97：字号与日期/高低温列统一（wx_row_font_px），间距按字号走，
        # 不再让时段格 11px、日期列 13px 两种字号混排；小卡整体同比缩小。
        font_px = wx_row_font_px(small)
        lay.setSpacing(3 if small else 4)
        slot = QLabel(slot_name or "--")
        # 0.2.98「同类型左对齐」：时段名/温度都左对齐，格子被拉伸时内容贴左，
        # 同一列（早/午/晚）在各行的墨迹左边缘才不会随文字宽度漂移。
        slot.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        icon = WeatherIcon(kind, 11 if small else 13, raw_code=raw_code,
                           desc=desc, period=period)
        temp_lab = QLabel("%d°" % round(temp or 0))
        temp_lab.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        for w in (slot, temp_lab):
            w.setAttribute(Qt.WA_TranslucentBackground, True)
            WeatherOverlay._white(w, font_px)
        lay.addWidget(slot)
        lay.addWidget(icon)
        lay.addWidget(temp_lab)
        lay.setAlignment(Qt.AlignLeft)


class WeatherDayRow(QWidget):
    """七天预报里的一行：可点击跳腾讯天气。"""
    def __init__(self, label, date_str, kind, hi, lo, on_click, hour=None,
                 slots=None, small=False, parent=None, raw_code="",
                 desc="", period=None):
        super().__init__(parent)
        self.setFixedHeight(30)
        self.setCursor(QCursor(Qt.PointingHandCursor))
        # 0.2.97：字号统一走 wx_row_font_px，日期/时段/高低温三列完全同基准；
        # 间距按字号缩放，两种风格、大小卡观感一致。
        font_px = wx_row_font_px(small)
        lay = QHBoxLayout(self)
        # 左右边距收 0：七日天气行与预警详情共用同一条左右缘（左缩进由
        # week_lay.left 统一给出，右缘与 alert_box 右边距一致），不再各自
        # 内缩 DAY_ROW_GUTTER 造成与上方文字/详情差几像素。
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(3 if small else 4)
        lab = QLabel(label)
        lab.setFixedWidth(36 if small else 40)
        dt = QLabel(date_str)
        # 0.2.96「根据内容控制间距」：日期列改为按文字实际宽度，不再固定 64px。
        # 固定宽在浮光掠影窄卡里和时段格、右侧温度列一挤，就把最右列推出卡片
        # 被裁（用户截图红框：12°/8° 只剩「1」）。按内容取宽后各列都完整。
        # 0.2.98「同类型左对齐」：日期列同样左对齐，避免日期文字在格内居中
        # 造成同一列左右漂移。
        dt.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        icon = WeatherIcon(kind, 16 if small else 18, raw_code=raw_code,
                           desc=desc, period=period)
        temp = QLabel("%d°/%d°" % (round(hi), round(lo)))
        # 高低温列改为左对齐：原来 AlignRight 让 12°/8° 与 15°/7° 左边缘错开。
        temp.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        # 温度列也不固定宽：保证 12°/8° 这类最宽文本完整显示，不被裁。
        # 七天行文字统一白色 + 阴影描边，与设计图一致（不能是黑字）
        for w in (lab, dt, temp):
            w.setAttribute(Qt.WA_TranslucentBackground, True)
            WeatherOverlay._white(w, font_px)
        # 图标紧贴温度左侧，作为一个整体靠右对齐；日期列固定宽，
        # 不再让 stretch 把图标推到中间形成散乱的独立竖排。
        right = QWidget()
        rl = QHBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(3 if small else 4)
        rl.addWidget(icon)
        rl.addWidget(temp)
        # 0.2.98：暴露各列控件，_load_weather 统一按全周最大宽度钉宽，
        # 保证「同类型」在各行左边缘一致，又不牺牲最宽文本完整性。
        self.dt_label = dt
        self.temp_label = temp
        self.right_widget = right
        self.hour_cells = []
        self._on_click = on_click
        lay.addWidget(lab)
        lay.addWidget(dt)
        # 0.2.95：固定时段天气（早/午/晚）横向铺满中列空白。
        # 用 addStretch 分布在每个时段格之间，时段数少时也均匀散开，
        # 而不是全挤在日期列右边一小撮（用户截图红叉标注的问题）。
        cells = slots if slots is not None else (
            [hour] if hour is not None else [])
        if cells:
            lay.addStretch(1)
            for h in cells:
                if not isinstance(h, (tuple, list)) or len(h) < 3:
                    continue
                cell = WeatherHourCell(h[0], h[1], h[2], small=small,
                                       raw_code=h[3] if len(h) > 3 else "",
                                       desc=h[4] if len(h) > 4 else "",
                                       period=h[5] if len(h) > 5 else None)
                cell.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
                cell.setCursor(QCursor(Qt.PointingHandCursor))
                cell.mouseReleaseEvent = lambda e: self._on_click()
                self.hour_cells.append(cell)
                lay.addWidget(cell, 1)
                lay.addStretch(1)
        else:
            lay.addStretch(1)
        lay.addWidget(right)

    def mouseReleaseEvent(self, e):
        if self._on_click:
            self._on_click()


class AlertPill(QLabel):
    """预警级别胶囊：自绘圆角实底 + 文字。

    不用 QSS 的 background + border-radius：透明父 widget 上 QSS 实底在
    deepin X11 会溢出绘制、整行变黄块并盖住正文（实测踩坑）。自绘只画
    自身 rect，跨版本稳定，文字用级别前景色（黄色级别为深色字）。
    """

    def __init__(self, text, fg, bg, size, parent=None):
        super().__init__(text, parent)
        self._fg = QColor(fg)
        self._bg = QColor(bg)
        f = QFont(self.font())
        f.setPixelSize(max(1, size))
        # 不加粗：普通字重在黄底上更清晰，粗体糊成一团（用户反馈）。
        try:
            f.setWeight(_qt_weight(400))
        except Exception:
            pass
        self.setFont(f)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        fm = QFontMetricsF(f)
        # 饱满胶囊：左右留白略宽于上下，高度按行高 + 8px 撑出圆润弧度。
        w = int(math.ceil(fm.width(text))) + 20
        h = int(math.ceil(fm.height())) + 8
        self.setFixedSize(w, h)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        # 无描边：深灰黑边在浅色壁纸上显脏（用户反馈），纯色胶囊更干净。
        r = self.rect()
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(self._bg))
        p.drawRoundedRect(r, r.height() / 2.0, r.height() / 2.0)
        p.setPen(QPen(self._fg))
        p.drawText(self.rect(), Qt.AlignCenter, self.text())


class AlertDetailLabel(QLabel):
    """预警详情正文：两端对齐逐字换行，每行左右缘严格齐平。

    QLabel.setWordWrap(True) 是左对齐离散换行：Windows 字体度量下长行右缘
    相对上方文字「不是短了就是超出了」（用户 2026-12-27 21:00 反馈）。
    按字宽显式切行、把行尾不足一个字宽的余量均分到字间隙（通常 <1px/字），
    除末行外每行左右缘都精确落在同一条线上，与上方文字和七日天气齐平；
    末行自然左对齐（与 Linux 参考图一致）。仍复用 _white 的描边阴影。
    """

    TEXT_COLOR = "#ffffff"

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setWordWrap(False)

    def layout_lines(self, width):
        """按可用宽度切行，返回 ([(chars, extra)], QFontMetricsF)。"""
        fm = QFontMetricsF(self.font())
        w = max(1.0, float(width))
        lines = []
        cur = []
        cur_w = 0.0
        for ch in self.text():
            cw = float(fm.width(ch))
            if cur and cur_w + cw > w:
                lines.append((cur, max(0.0, w - cur_w)))
                cur = []
                cur_w = 0.0
            cur.append(ch)
            cur_w += cw
        if cur:
            lines.append((cur, 0.0))
        return lines, fm

    def paintEvent(self, event):
        cm = self.contentsMargins()
        lines, fm = self.layout_lines(self.width() - cm.left() - cm.right())
        if not lines:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(QColor(self.TEXT_COLOR))
        p.setFont(self.font())
        y = float(cm.top()) + float(fm.ascent())
        lead = float(fm.height())
        last = len(lines) - 1
        for idx, (chars, extra) in enumerate(lines):
            # 每行字符宽度只量一次，绘制时直接复用，避免逐字重复查询字体度量。
            widths = [float(fm.width(ch)) for ch in chars]
            gaps = max(1, len(chars) - 1)
            spacing = (extra / gaps) if (idx < last and len(chars) > 1) else 0.0
            x = float(cm.left())
            for ch, cw in zip(chars, widths):
                p.drawText(QPointF(x, y), ch)
                x += cw + spacing
            y += lead


class WeatherOverlay(QWidget):
    """桌面时间天气透明浮层：固定左上角、只在桌面层、不可拖动。"""
    # 极致简约：小图 = 大图等比缩放（与浮光掠影 230/320 相同的比例）。
    # 时间/温度/日期/图标/竖线/间距/边距统一乘这个系数，观感完全一致，
    # 只有整体尺寸不同；用户的时间字号倍率/位置偏移在此基础上再叠加。
    MINI_SMALL_SCALE = 230.0 / 320.0
    # 预警区统一间距：日期/农历行→胶囊、胶囊→正文都用这一个值，视觉一致才和谐。
    ALERT_GAP = 6
    # 时间墨迹底 → 下方首行（极简为预警胶囊、岁序为日期行）的统一呼吸间距，
    # 大卡 17px、小卡按 MINI_SMALL_SCALE 同比缩放。取极致简约实测观感为基准，
    # 岁序迁流按它反推 time_gap，保证各风格时间下方文字间距一致、不空一大截。
    TIME_FOLLOW_GAP = 17

    @staticmethod
    def _time_left_bearing(label):
        """时间文本在 label 内的可见墨迹左偏移（含对齐方式与字体 bearing）。

        预警胶囊/正文要对齐的是数字墨迹，不是 label 矩形。极致简约时间是
        AlignRight，label 比文本宽时墨迹会被推到右侧；只看字体 bearing 会
        把预警算得偏左（用户截图反馈的「胶囊超出一些」）。这里先用
        QFontMetrics.boundingRect(label.rect(), alignment, text) 求文本布局
        起点，再叠加字体自身的左侧 bearing，两种方式都得到真实墨迹左缘。
        新增字体也自动适用，无需逐款手调偏移。
        """
        try:
            fm = QFontMetricsF(label.font())
            layout = fm.boundingRect(
                QRectF(0, 0, max(1, label.width()), max(1, label.height())),
                label.alignment(), label.text())
            ink = float(layout.x()) + float(fm.boundingRect(label.text()).x())
            return max(0, int(round(ink)))
        except Exception:
            return 0

    def _label_ink_right(self, label):
        """label 实际文字墨迹右缘（相对浮层窗口左缘）。

        用 QFontMetricsF.boundingRect(带 label 自身 alignment) 得到真实绘制
        边界，已包含对齐方式、contentsMargins 与字体左右 bearing；与
        _time_left_bearing 同一口径，不依赖 QLabel.sizeHint()。
        """
        try:
            if label is None or not label.text():
                return None
            fm = QFontMetricsF(label.font())
            cm = label.contentsMargins()
            r = QRectF(cm.left(), cm.top(),
                       max(1, label.width() - cm.left() - cm.right()),
                       max(1, label.height() - cm.top() - cm.bottom()))
            # 布局起点用带 alignment 的 boundingRect（含钉宽/居中/右对齐偏移），
            # 再加文本自身墨迹右缘 boundingRect(text).right()：不能用
            # boundingRect(r, ...).right() 或 fm.width()，它们返回 advance 宽度，
            # 比真实字形墨迹宽 9~22px（如 34px 的「--°」advance 68、墨迹 46），
            # 会让详情右缘比上方文字超出一截。与 _time_left_bearing 完全对称。
            layout = fm.boundingRect(r, label.alignment(), label.text())
            ink = float(layout.x()) + float(fm.boundingRect(label.text()).right())
            return float(label.mapTo(self, QPoint(0, 0)).x()) + ink
        except Exception:
            return None

    def _label_ink_left(self, label):
        """label 实际文字墨迹左缘（相对浮层窗口左缘），与 _label_ink_right 对称。

        用于右对齐钉宽 label 求可见文字最左缘：布局起点 + 文本自身墨迹左
        bearing，不依赖 QLabel.sizeHint() 或 advance 宽度，也不受钉宽左侧
        空白影响。
        """
        try:
            if label is None or not label.text():
                return None
            fm = QFontMetricsF(label.font())
            cm = label.contentsMargins()
            r = QRectF(cm.left(), cm.top(),
                       max(1, label.width() - cm.left() - cm.right()),
                       max(1, label.height() - cm.top() - cm.bottom()))
            layout = fm.boundingRect(r, label.alignment(), label.text())
            ink = float(layout.x()) + float(fm.boundingRect(label.text()).left())
            return float(label.mapTo(self, QPoint(0, 0)).x()) + ink
        except Exception:
            return None

    def _top_ink_right(self):
        """上方右侧天气/日期文字的实际墨迹右缘（相对浮层窗口左缘）。

        预警详情与七日天气必须对齐到这里，而不是卡片右缘：三种风格上方
        右侧文字的对齐/钉宽方式不同（classic 钉宽居中、minimal 钉宽左对齐、
        almanac 右对齐），实际墨迹右缘距卡片右缘 1~47px 不等。详情用
        AlertDetailLabel 两端对齐到该线，避免长行「超出」或「短了」
        （用户 2026-12-27 21:00 反馈）。
        """
        labels = {
            "classic": (self.lbl_temp, self.lbl_range),
            "minimal": (self.m3_temp, self.m3_date),
            "almanac": (self.g_date, self.g_wx, self.g_time),
        }.get(self._style_key(), ())
        return max((v for lab in labels
                    for v in (self._label_ink_right(lab),) if v is not None),
                   default=float(self.width() - 1))

    def _almanac_weather_left_indent(self):
        """岁序迁流：上方日期/天气行可见内容的最左缘（相对内容区左缘）。

        三行统一右对齐锚上方文字墨迹右缘，日期行「图标+日期·星期·农历」与
        天气行「城市 当前·最高·最低」的可见左缘取决于实际内容宽度。预警胶囊/
        详情与七日天气要对齐到最左的那一缘（用户 2026-12-24 定稿），而非贴
        内容区左缘。

        2026-12-27 修复：日期 label 按最宽数字模板钉宽、右对齐，月亮图标紧贴
        钉宽日期左侧；此前用 fm_d.width(当前日期文本) 估算图标左缘，Windows
        字体下钉宽比当前文本宽约 9px，把图标左缘估得偏右，导致预警/详情主线
        锚到天气行、漏掉凸出的月亮图标（用户反馈「岁序迁流左侧稍微差点意思」）。
        改为直接量真实几何：图标用 mapTo 左缘、天气用墨迹左缘，取两者最左，
        字体无关，随钉宽/文本/城市变化由 _tick 缩进检测触发重排。
        """
        try:
            sm = self.stack.contentsMargins().left()
            icon_x = float(self.g_icon.mapTo(self, QPoint(0, 0)).x()) - sm
            wx_x = self._label_ink_left(self.g_wx)
            wx_x = (wx_x - sm) if wx_x is not None else icon_x
            return max(0, int(round(min(icon_x, wx_x))))
        except Exception:
            return 0

    def _alert_time_indent_target(self, label=None, label_x=None):
        """预警/七日区左缘相对卡片内容区左边缘的目标位置（应对齐到这里）。

        label / label_x 由 _align_alert_to_time 传入以复用同一口径；
        _tick 无参调用时用当前风格的时间 label 与默认位移。
        """
        if self._style_key() == "almanac":
            return self._almanac_weather_left_indent()
        if self._style_key() == "minimal":
            return self._time_left_bearing(self.m3_time)
        show_weather = bool((self.cfg or {}).get("show_weather", True))
        tx = 0 if show_weather else max(0, self.left.width() - self.lbl_time.width())
        if label is None:
            label = self.lbl_time
        if label_x is None:
            label_x = tx
        left = max(0, int(label_x) + self._time_left_bearing(label))
        return left

    def _align_alert_to_time(self, label, label_x=0, card_w=None):
        """把预警区与七日区左右缘对齐上方内容的可见墨迹左右缘。

        label_x 是时间 label 相对卡片内容区左边缘的 x（天气隐藏时经典风格
        会把时间右移）。预警正文在基准宽度内换行，七日行的中间 stretch 吸收
        收窄的宽度，卡片宽度不变。

        右缘锚定 _top_ink_right（上方右侧天气/日期文字实际墨迹右缘），而非
        卡片右缘：三风格上方右列钉宽/对齐方式不同，墨迹右缘距卡片右缘不同，
        把详情贴到卡片右缘就会出现「相对上方不是短了就是超出了」。预警详情
        与七日天气共用该右缘，长行文字换行右边界与上方文字严格齐平。
        """
        try:
            lay = self.alert_box.layout()
            cm = lay.contentsMargins()
            left = self._alert_time_indent_target(label, label_x)
            self._alert_time_bearing = left
            sm = self.stack.contentsMargins()
            cw = self.width() if card_w is None else card_w
            top_r = self._top_ink_right()
            self._alert_top_right = top_r
            # 详情用 AlertDetailLabel 两端对齐，每行右缘严格贴到 top_r，
            # 七日天气右缘也严格落在 top_r，两者与上方文字右缘齐平。
            right = max(0, int(round(cw - sm.right() - top_r)))
            week_right = right
            if cm.left() != left or cm.right() != right:
                lay.setContentsMargins(left, cm.top(), right, cm.bottom())
            # 七日天气同样跟时间墨迹/预警左对齐：用户 0.2.99 反馈极简大卡里
            # 「今天/明天」比胶囊更靠左。与预警共用同一个缩进值，换字体、
            # 整点首位数字变化后一起重排，无需逐款手调。
            wlay = self.week.layout()
            wcm = wlay.contentsMargins()
            # 七日天气与预警胶囊/详情共用同一条左缘，右缘严格落在上方文字
            # 墨迹右缘 top_r（不叠加换行离散补偿）。WeatherDayRow 自身左右
            # 边距为 0，故这里就是最终可见左右缘。
            week_left = max(0, left)
            if wcm.left() != week_left or wcm.right() != week_right:
                wlay.setContentsMargins(week_left, wcm.top(), week_right, wcm.bottom())
        except Exception:
            _write_exception("_align_alert_to_time")

    @staticmethod
    def _white(w, size, weight=400, pad_top=0, pad_bottom=0, pad_right=0):
        """统一白色文字 + 黑色柔光描边（Qt 不支持 text-shadow，
        必须用 QGraphicsDropShadowEffect，否则整条样式失效变黑字）。
        pad_top/pad_bottom 用于时间字体的上下位置微调（按字体单独记忆）；
        pad_right 给右对齐文字留出描边余量——QGraphicsDropShadowEffect
        会把绘制裁到 label 自身矩形，文字贴右缘时末位数字右侧会被平切。
        注意：必须用 setContentsMargins 留右余量，不能用 QSS padding-right！
        Qt 的 QSS padding-right 配合 AlignRight 会把整串右对齐文字异常左移
        约 20px 并裁掉左侧首位数字（实测 padding-right=4 → 右缘退 21px、
        左端裁 7px），导致时间相对下方日期/天气行缩进、三行不对齐；
        setContentsMargins(0,0,pad,0) 只让文字右缘内收 pad、不裁字、三行齐平。"""
        style = ("color:#ffffff; background:transparent; font-size:%dpx;"
                 "padding-top:%dpx; padding-bottom:%dpx;"
                 % (size, pad_top, pad_bottom))
        if pad_right:
            w.setContentsMargins(0, 0, pad_right, 0)
        # 字重只通过 QFont 设置：QSS 的 font-weight 数字在 Qt 里基本被忽略，
        # 而 QFont.setWeight 收到的必须是 0~99，非法值（如 500→116）会让字体
        # 引擎进入异常状态。先设 QFont 再设不含 font-weight 的 QSS，字号一致。
        try:
            f = QFont(w.font())
            f.setPixelSize(max(1, size))
            f.setWeight(_qt_weight(weight))
            w.setFont(f)
        except Exception:
            _write_exception("_white.setFont")
        # 大小卡切换会反复调用本方法；样式没变就别再 setStyleSheet，
        # 否则每次都触发样式重算+整棵控件树重绘，X11 下肉眼可见卡顿。
        if getattr(w, "_wx_style", None) != style:
            w.setStyleSheet(style)
            w._wx_style = style
        # 复用阴影对象：大卡/小卡切换会反复调用本方法，
        # 每次新建 QGraphicsDropShadowEffect 会触发整棵控件树重绘造成卡顿。
        eff = w.graphicsEffect()
        if not isinstance(eff, QGraphicsDropShadowEffect):
            eff = QGraphicsDropShadowEffect(w)
            w.setGraphicsEffect(eff)
        # 浅色壁纸上纯白文字对比度很低：与导航箭头一致，用更重的环绕深色柔光
        # 描边（offset=0 让四边均匀、blur=5 覆盖字形边缘），不改卡片通透背景。
        eff.setColor(QColor(0, 0, 0, 235))
        eff.setOffset(0, 0)
        eff.setBlurRadius(5)

    def __init__(self, app, port):
        super().__init__()
        self.app = app
        self.size_mode = "big"
        self.position = "top-right"
        self.expanded = False
        self.cfg = {}
        self.snap = {}
        self._alerts = []  # 气象灾害预警（腾讯 alarm），无预警为空
        self._rows = []  # 七天行必须先初始化：展开时按实际行数算高度
        # 卡片宽度不变（310/220）。大小卡内容保持一致（用户要求）：都显示
        # 时间/日期/农历 + 天气图标/温度/温度范围，只是字号按比例缩小，
        # 排版结构相同，观感一致。
        # 高度：大卡 156、小卡 120。实测 86px 时间字必须框高≥80px 才不切底
        # （72px 时墨迹底紧贴框底被裁）；48px 小卡时间需≥50px。为此卡片各加高
        # 10/12px，保证时间框 + 日期/农历 + gap 完整容纳且四边留白仍约 15px。
        # 时间/日期间距 gap 保持 13/9px：桌面 X11 字体下降部低，间隔需≥8px。
        # 右列温度块整体上移：底部对齐农历底部（见 _apply_geometry），
        # 解决实测「右侧温度偏下」+「温度底部要跟农历底部齐平」。
        self.big_w, self.big_h = 320, 156
        self.small_w, self.small_h = 230, 120
        self.row_h = 30
        # 无框 + 工具窗（不进任务栏）+ 置底（桌面之上、应用窗口之下）。
        # 切勿改用 _NET_WM_WINDOW_TYPE_DESKTOP：deepin X11 下点击浮层会被压到
        # 壁纸以下「消失」，且置底 ARGB 透明被合成器丢弃变成黑底（0.2.59 实测）。
        # Windows 靠 WorkerW 层级保证「壁纸之上、应用之下」，不需要置底 hint；
        # Linux 保留 WindowStaysOnBottomHint + EWMH BELOW（0.2.59 实测方案）。
        if IS_WIN:
            self.setWindowFlags(Qt.FramelessWindowHint | Qt.Tool)
        else:
            self.setWindowFlags(Qt.FramelessWindowHint | Qt.Tool | Qt.WindowStaysOnBottomHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        # X11 句柄供置底/最小化守护使用（_win_wm_state / _set_below）。
        # 0.2.93：取消「点击浮层外自动收起七天」——现在七天只由再点天气关闭，
        # 因此不再建 X11 鼠标轮询定时器。
        self._x11 = None
        self._build()

    def _build(self):
        self.stack = QVBoxLayout(self)
        # 卡片四周墨迹严格 10px（用户要求）。四边距按字体 bearing 补偿，
        # 具体值在 _apply_geometry 按大/小卡设置（左右不等，因字形左右内缩不同）。
        self.stack.setContentsMargins(10, 10, 10, 10)
        self.stack.setSpacing(0)

        # 顶部行：左侧时间/日期/农历保持紧凑 QVBoxLayout（0.2.49 之前的
        # 版式，用户确认没问题）；右侧天气单独一列，只调它的图标大小和对齐。
        # 不再用网格行高把时间/日期撑开。
        self.top = QWidget()
        self.top.setObjectName("wxtop")
        # 固定高度：展开七天时窗口变高，若 top 不固定，QVBoxLayout 会把增量
        # 分给 top，造成「点天气后时间整体向下移动」。固定后 top 始终贴顶。
        self.top.setFixedHeight(140)
        top_lay = QHBoxLayout(self.top)
        top_lay.setContentsMargins(0, 0, 0, 0)
        top_lay.setSpacing(0)
        # 两个弹簧：天气可见时「左内容 | 弹簧 | 天气」；天气隐藏时改成
        # 「弹簧 | 左内容」，让剩余内容仍贴卡片右边缘（屏幕右边距不变）。
        self._pre_stretch = QSpacerItem(0, 0, QSizePolicy.Ignored, QSizePolicy.Minimum)
        self._mid_stretch = QSpacerItem(0, 0, QSizePolicy.Expanding, QSizePolicy.Minimum)

        self.left = QWidget()
        left_lay = QVBoxLayout(self.left)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(0)
        self.lbl_time = QLabel("--:--")
        self.lbl_time.setObjectName("wxtime")
        self.lbl_date = QLabel("")
        self.lbl_date.setObjectName("wxdate")
        self.lbl_lunar = QLabel("")
        self.lbl_lunar.setObjectName("wxlunar")
        for w in (self.lbl_time, self.lbl_date, self.lbl_lunar):
            w.setAttribute(Qt.WA_TranslucentBackground, True)
        # 时间/日期区域不响应点击（用户要求去掉跳日历，避免误点）。
        # 时间/日期之间的间距用 spacer（_apply_geometry 设高度），不用 margin-top
        # ——QLabel 的 margin-top 在 QVBoxLayout 里会被吃掉，实测无效。
        self.date_spacer = QWidget()
        self.date_spacer.setAttribute(Qt.WA_TranslucentBackground, True)
        # 时间 label 用绝对定位（不进布局）：上下位置只平移它自己，
        # 日期/农历/天气列的位置完全不受影响。占位 widget 在布局里占原高度。
        self.time_holder = QWidget()
        self.time_holder.setAttribute(Qt.WA_TranslucentBackground, True)
        self.lbl_time.setParent(self.left)
        left_lay.addWidget(self.time_holder)
        left_lay.addWidget(self.date_spacer)
        left_lay.addWidget(self.lbl_date)
        left_lay.addWidget(self.lbl_lunar)

        # 天气列：图标放到一个只占一行的容器里，容器内边距/上下间距在
        # _apply_geometry 按大卡/小卡精确设置，使图标顶对齐时间墨迹、
        # 温度对齐日期、温度范围对齐农历。
        self.right = QWidget()
        right_lay = QVBoxLayout(self.right)
        right_lay.setContentsMargins(0, 0, 0, 0)
        right_lay.setSpacing(0)
        right_lay.setAlignment(Qt.AlignTop)
        self.icon_cell = QWidget()
        cell_lay = QVBoxLayout(self.icon_cell)
        cell_lay.setContentsMargins(0, 0, 0, 0)
        cell_lay.setSpacing(0)
        cell_lay.setAlignment(Qt.AlignTop)
        self.wx_icon = WeatherIcon("cloud", 30)
        cell_lay.addWidget(self.wx_icon, 0, Qt.AlignHCenter | Qt.AlignTop)
        self.lbl_temp = QLabel("--°")
        self.lbl_temp.setObjectName("wxtemp")
        self.lbl_range = QLabel("")
        self.lbl_range.setObjectName("wxrange")
        self.lbl_range.setAttribute(Qt.WA_TranslucentBackground, True)
        right_lay.addWidget(self.icon_cell, 0, Qt.AlignHCenter)
        right_lay.addWidget(self.lbl_temp, 0, Qt.AlignHCenter)
        right_lay.addWidget(self.lbl_range, 0, Qt.AlignHCenter)
        for w in (self.icon_cell, self.lbl_temp, self.lbl_range):
            w.setCursor(QCursor(Qt.PointingHandCursor))
            w.mouseReleaseEvent = lambda e: self._weather_clicked()

        # stretch 放在 left 与 right 之间：让天气列紧贴卡片右边缘，
        # 右侧留白与 stack 的 10px 一致（此前 stretch 在末尾，天气列被
        # 推到中间，小卡右侧留白高达 27px）。
        top_lay.addItem(self._pre_stretch)
        top_lay.addWidget(self.left)
        top_lay.addItem(self._mid_stretch)
        top_lay.addWidget(self.right)
        self.stack.addWidget(self.top)

        # 极致简约：时间 | 竖细线 | 天气（横向一字排开），无底色。
        self.min_panel = QWidget()
        self.min_panel.setAttribute(Qt.WA_TranslucentBackground, True)
        mp = QHBoxLayout(self.min_panel)
        mp.setContentsMargins(0, 0, 0, 0)
        mp.setSpacing(0)
        mp.setAlignment(Qt.AlignVCenter)
        self.m3_time = QLabel("--:--")
        # 水平右对齐：holder 按 88:88 定宽（防 0 分裁切），文本贴 holder 右端，
        # 末位到竖线的间距恒为 m3_gap_a（= 0.2.92 原间距）。0.2.97 曾改左对齐，
        # 宽 holder 多出的空白全堆在时间和竖线之间（用户截图红框），故改回右对齐。
        self.m3_time.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        # 同经典浮字：时间 label 绝对定位，布局里只留占位 widget，
        # 上下位置只平移时间本身，竖线与天气块不跟着动。
        self.m3_time_holder = QWidget()
        self.m3_time_holder.setAttribute(Qt.WA_TranslucentBackground, True)
        # 时间挂在 holder 内，用相对坐标定位；holder 随布局移动时时间自动跟随，
        # 避免首次布局未稳定时读到错误的 x，导致时间横向错位压到天气。
        self.m3_time.setParent(self.m3_time_holder)
        self.m3_sep = QWidget()
        self.m3_sep.setFixedSize(1, 34)
        self.m3_sep.setStyleSheet("background:rgba(255,255,255,120);")
        self.m3_right = QWidget()
        mr = QVBoxLayout(self.m3_right)
        mr.setContentsMargins(0, 0, 0, 0)
        mr.setSpacing(0)
        self.m3_top = QWidget()
        mt = QHBoxLayout(self.m3_top)
        mt.setContentsMargins(0, 0, 0, 0)
        mt.setSpacing(4)  # 实际值由 _apply_alt_geometry 按大/小图比例设置
        mt.setAlignment(Qt.AlignLeft)
        self.m3_icon = WeatherIcon("cloud", 18)
        self.m3_temp = QLabel("--°")
        mt.addWidget(self.m3_icon, 0, Qt.AlignVCenter)
        mt.addWidget(self.m3_temp, 0, Qt.AlignVCenter)
        self.m3_date = QLabel("")
        self.m3_date.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        mr.addWidget(self.m3_top, 0, Qt.AlignLeft)
        mr.addWidget(self.m3_date, 0, Qt.AlignLeft)
        # 布局：holder(时间) | gap | 竖线 | gap | 天气。
        # 不加大范围 stretch：竖线/天气靠卡片右边缘固定，时间宽度变化时
        # 只把 holder 向左撑开卡片，右侧三块位置不动。
        mp.addWidget(self.m3_time_holder, 0, Qt.AlignVCenter)
        # 横排间距用显式 spacer，便于按大/小图比例同步缩放（不能写死 14px）。
        self.m3_gap_a = QSpacerItem(14, 0, QSizePolicy.Fixed, QSizePolicy.Minimum)
        self.m3_gap_b = QSpacerItem(14, 0, QSizePolicy.Fixed, QSizePolicy.Minimum)
        mp.addItem(self.m3_gap_a)
        mp.addWidget(self.m3_sep, 0, Qt.AlignVCenter)
        mp.addItem(self.m3_gap_b)
        # 0.2.93 对齐修正：右列垂直居中，与左侧时间以中间竖线为参照居中对齐。
        # 上一轮改成 AlignBottom 贴底虽让日期行贴近预警区，却使天气块中心比
        # 时间中心低约 27px（用户实测「时间跟天气日期没对齐」）。改回居中，
        # 日期行下方多出的空白改由收紧 min_panel 高度解决（见几何计算）。
        mp.addWidget(self.m3_right, 0, Qt.AlignVCenter)
        # 极致简约天气侧（图标/温度/日期范围）点击统一跳腾讯天气；
        # 时间侧不响应点击。浮光掠影大图仍保持点击天气展开七天的原行为。
        for w in (self.m3_top, self.m3_icon, self.m3_temp, self.m3_date, self.m3_right):
            w.setCursor(QCursor(Qt.PointingHandCursor))
            w.mouseReleaseEvent = lambda e: self._weather_clicked()
        self.stack.addWidget(self.min_panel)
        self.min_panel.hide()

        # 岁序迁流（almanac）：参考桌面大字卡片——
        #   大号粗体时间（右对齐）/ 天气图标+日期·星期·农历 / 城市+当前+最高最低，
        #   三行统一右对齐锚卡片右缘；下方预警胶囊与详情仍左对齐。
        # 用户 2026-12-24 定稿：天气状态图标在上排日期左边，红框内两行靠右对齐。
        # 独立面板，不复用 classic/minimal 的 label，避免 reparent 打乱已验证布局。
        # 大/小图共用 MINI_SMALL_SCALE 等比缩放，时间沿用统一墨迹中心补偿。
        self.almanac_panel = QWidget()
        self.almanac_panel.setAttribute(Qt.WA_TranslucentBackground, True)
        gp = QVBoxLayout(self.almanac_panel)
        gp.setContentsMargins(0, 0, 0, 0)
        gp.setSpacing(0)
        gp.setAlignment(Qt.AlignRight)
        self.g_time = QLabel("--:--")
        self.g_time.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        # 时间绝对定位在顶层窗口：holder 只作布局占位（高度 th），而时间 label
        # 需放大到「墨迹 + 阴影」(label_h > th) 并叠加用户 ±15px 位置偏移，
        # 一旦挂在 holder 里，Qt 默认把子控件裁到父矩形，就会在偏移/换字体时
        # 把时间数字上缘或下缘平切（2026-12-25 实测 fugaz 小卡下缘被切 13px、
        # default 右缘被切 3px）。挂到顶层窗口并按窗口绝对坐标定位，即可彻底
        # 消除父控件级裁切；显隐由 _stage_style 与 almanac_panel 同步。
        self.g_time_holder = QWidget()
        self.g_time_holder.setAttribute(Qt.WA_TranslucentBackground, True)
        self.g_time.setParent(self)
        # 大小卡末位数字统一光栅化基准（见 _AlmanacTimeScaleFilter）：
        # 小卡以大卡字号光栅化再等比缩放，消除 FreeType 小字号网格拟合造成的
        # 「同字体大卡完整、小卡像被切」观感差异；不换字体、不改显示尺寸与布局。
        self.g_time_scale_filter = _AlmanacTimeScaleFilter(self)
        self.g_time.installEventFilter(self.g_time_scale_filter)
        # 时间→日期行的独立呼吸间距（参考浮光掠影 13px 时间/日期间距），
        # 与「日期行↔天气行」的紧凑间距分开控制，互不影响。
        self.g_time_spacer = QWidget()
        self.g_time_spacer.setAttribute(Qt.WA_TranslucentBackground, True)
        # 上排：天气图标 + 日期·星期·农历，右对齐（图标贴日期左侧）。
        self.g_date_row = QWidget()
        self.g_date_row.setAttribute(Qt.WA_TranslucentBackground, True)
        gd = QHBoxLayout(self.g_date_row)
        gd.setContentsMargins(0, 0, 0, 0)
        gd.setSpacing(6)
        gd.setAlignment(Qt.AlignRight)
        self.g_icon = WeatherIcon("cloud", 22)
        self.g_date = QLabel("")
        self.g_date.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.g_date.setAttribute(Qt.WA_TranslucentBackground, True)
        gd.addWidget(self.g_icon, 0, Qt.AlignVCenter)
        gd.addWidget(self.g_date, 0, Qt.AlignVCenter)
        # 下排：城市 + 当前/最高/最低温度，右对齐。
        self.g_wx_row = QWidget()
        self.g_wx_row.setAttribute(Qt.WA_TranslucentBackground, True)
        gw = QHBoxLayout(self.g_wx_row)
        gw.setContentsMargins(0, 0, 0, 0)
        gw.setSpacing(0)
        gw.setAlignment(Qt.AlignRight)
        self.g_wx = QLabel("当前 --°C")
        self.g_wx.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.g_wx.setAttribute(Qt.WA_TranslucentBackground, True)
        gw.addWidget(self.g_wx, 0, Qt.AlignVCenter)
        gp.addWidget(self.g_time_holder, 0, Qt.AlignRight)
        gp.addWidget(self.g_time_spacer, 0, Qt.AlignRight)
        gp.addWidget(self.g_date_row, 0, Qt.AlignRight)
        gp.addWidget(self.g_wx_row, 0, Qt.AlignRight)
        for w in (self.g_date_row, self.g_wx_row, self.g_icon, self.g_wx):
            w.setCursor(QCursor(Qt.PointingHandCursor))
            w.mouseReleaseEvent = lambda e: self._weather_clicked()
        self.stack.addWidget(self.almanac_panel)
        self.almanac_panel.hide()
        self.g_time.hide()

        # 气象预警常驻区：大卡/小卡只要有预警，就直接在时间/天气行下方
        # 完整显示「类型·级别 + 详情正文」（正文自动换行），无需点击展开。
        # 宽度按卡片内容宽度自适应，保证预警信息不被裁切。
        self.alert_box = QWidget()
        self.alert_box.setObjectName("wxAlertBox")
        self.alert_box.setAttribute(Qt.WA_TranslucentBackground, True)
        alert_box_lay = QVBoxLayout(self.alert_box)
        # 0.2.93 定稿：预警区上间距与「胶囊→正文」间距统一为 ALERT_GAP，
        # 两处呼吸一致才和谐（用户四张截图红框标出两处间距一大一小）。
        # 之前上间距写死 2px、内部 spacing 5px，视觉上日期/农历行到胶囊
        # 明显比胶囊到正文紧，故统一。见 _rebuild_alert_rows 的同行常量。
        alert_box_lay.setContentsMargins(0, self.ALERT_GAP, 0, 0)
        # 多条预警之间的间距同样用 ALERT_GAP，避免两条预警贴成一团。
        alert_box_lay.setSpacing(self.ALERT_GAP)
        self.alert_box.hide()
        self.stack.addWidget(self.alert_box)
        self._alert_rows = []  # 预警详情行 widget 列表（重建时先清掉）

        # 七天区：大卡点天气才显示，位置在预警常驻区下方（无预警则紧随顶部行）。
        self.week = QWidget()
        self.week_lay = QVBoxLayout(self.week)
        self.week_lay.setContentsMargins(0, 6, 0, 0)
        self.week_lay.setSpacing(0)
        self.week.hide()
        self.stack.addWidget(self.week)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(1000)
        # 首帧几何必须现在就算好：此前只靠 _tick 里 minimal 且 isVisible() 才重算，
        # 而构造期窗口还没 show、且尚未读到磁盘配置 → 时间/日期/天气全堆在 (0,0)，
        # 表现为「刚开机天气没拿到时，时间压到右侧日期上」。天气到达常伴随配置刷新
        # 顺带修好几何，所以只在天气未获取的窗口期重叠。这里在启动定时器前：
        #   1) 先直读磁盘配置（唯一真实来源，零网络依赖）灌入 cfg/size_mode/position；
        #   2) 先填真实时间/日期/农历文本（不能用 --:-- 占位：它比真实时间窄最多 58px，
        #      按它定宽后真实时间仍会右溢出压到日期）；
        #   3) 再算一次几何，让首帧四个控件就各就各位。
        # 之后 _tick 每秒照常刷新；这样即便天气服务一直没起也不会重叠。
        try:
            _boot_cfg = self._read_weather_cfg_file()
            if _boot_cfg:
                self.cfg = _boot_cfg
                self.size_mode = _boot_cfg.get("size", self.size_mode)
                self.position = _boot_cfg.get("position", self.position)
            _now = datetime.now()
            self.lbl_time.setText(_now.strftime("%H:%M"))
            self.lbl_date.setText("%d月%d日 %s" % (
                _now.month, _now.day, "周" + "一二三四五六日"[_now.weekday()]))
            _lunar, _ = _lunar_info(_now)
            self.lbl_lunar.setText("农历" + _lunar if _lunar else "")
            self._sync_alt_panels()
            self._sync_almanac_panels()
            self._apply_geometry()
        except Exception:
            _write_exception("_build.first_frame_geometry")
        self._tick()

    @staticmethod
    def _read_weather_cfg_file():
        """直读磁盘天气配置（不依赖 Rust HTTP 服务，开机时序无竞态）。"""
        try:
            p = os.path.join(_STATE_DIR, "weather.json")
            with open(p, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            # 0.3.1：第三种风格内部 key 由 glance 改为 almanac，旧配置与
            # styles 快照一并迁移，避免设置页/浮层读到旧 key 回退经典。
            if isinstance(cfg, dict):
                if cfg.get("style") == "glance":
                    cfg["style"] = "almanac"
                styles = cfg.get("styles")
                if isinstance(styles, dict) and "glance" in styles:
                    snap = styles.pop("glance")
                    styles.setdefault("almanac", snap)
            return cfg
        except Exception:
            return None

    def reload_cfg(self):
        # 优先读磁盘配置：开机早期 Rust HTTP 服务可能未就绪，http_json 会失败
        # 返回空配置 → enabled 默认 True 但 size/position 丢失、或干脆不显示。
        # 磁盘是配置的唯一真实来源，直读可彻底避开启动时序竞态。
        cfg = self._read_weather_cfg_file()
        if cfg is None:
            try:
                cfg = http_json("/weathercfg") or {}
            except Exception:
                cfg = {}
        old = self.cfg or {}
        # 时间字体/字号/位置是纯样式变更：只要「开关/大小/位置/风格/城市」没变，
        # 就只更新配置并重排时间框，不走 show/hide + _load_weather。
        # 风格必须算基础项：切换会重建面板与常驻预警区，若走短路，预警区可能
        # 沿用旧风格的固定高度/可见性，表现为「切风格后预警不显示，点天气才出」。
        # 这样既覆盖设置页直接 apply_time_style() 后的 Rust 回显，
        # 也覆盖 auto_located 等附属字段被顺带改写的情况，避免卡片重启。
        basic_keys = ("enabled", "size", "position", "style", "city", "lat", "lon")
        basic_same = bool(old) and all(old.get(k) == cfg.get(k) for k in basic_keys)
        want_visible = bool(cfg.get("enabled", True))
        self.cfg = cfg
        # 天气图标来源（轻格白描 / 腾讯天气 / 6 套内置开源包）是纯图标样式变更，不重建浮层，
        # 即时刷新三卡与七日/时段所有图标；开机首次读取也在这里生效。
        set_wx_icon_source(cfg.get("icon_source", "builtin"))
        # 即使走短路，也要把 size/position 同步到实例字段：风格切换时
        # apply_style 可能改了快照里的 size 而 basic_keys 恰好未变，
        # 旧实现只调 _apply_geometry() 不改 size_mode，浮层按旧尺寸渲染。
        self.size_mode = cfg.get("size", "big")
        self.position = cfg.get("position", "top-right")
        if basic_same and self.isVisible() == want_visible:
            self._apply_geometry()
            return
        enabled = bool(self.cfg.get("enabled", True))
        # 大卡展开七天后切到小卡：必须收起 week，否则 week 仍 visible 但
        # 高度按小卡算，七天行会和顶部时间/天气挤在一起重叠。
        if self.size_mode == "small":
            self.expanded = False
            self.week.hide()
        self._apply_geometry()
        if enabled:
            self.show()
            # 浮层停在桌面之上、普通应用窗口之下：不再调用 lower()。
            # 此前 lower() 把窗口压到桌面壁纸以下，导致「开关开着但看不见」。
            # 关键：hide()/show() 后 KWin 会丢 BELOW，必须重发 EWMH 状态，
            # 否则在别的窗口开着时重新打开桌面天气，卡片会盖到窗口之上。
            self._reassert_below()
        else:
            self.hide()
        self._load_weather()

    @_guard_slot
    def apply_time_style(self, key, scale=None, offset=None):
        """设置页改动字体/字号/位置后立刻增量应用到浮层，不重建、不重新联网。"""
        cfg = dict(self.cfg or {})
        cfg["time_font"] = key or "default"
        sm = dict(cfg.get("time_font_scale") or {})
        om = dict(cfg.get("time_font_offset") or {})
        if scale is not None:
            sm[cfg["time_font"]] = int(scale)
        if offset is not None:
            om[cfg["time_font"]] = int(offset)
        cfg["time_font_scale"] = sm
        cfg["time_font_offset"] = om
        self.cfg = cfg
        try:
            self._apply_geometry()
        except Exception:
            # 布局阶段任何异常都不允许冒泡到 Qt；退回系统默认字体保住卡片。
            _write_exception("apply_time_style._apply_geometry")
            self._fallback_time_font()

    @_guard_slot
    def apply_content_flags(self, show_date=None, show_weather=None, show_alerts=None):
        """设置页切换「隐藏日期/隐藏天气/预警信息」后立即重排浮层。

        以前只靠后端回发 weathercfg 命令间接刷新；若命令丢失或 Qt 正忙，
        开关看着变了但卡片内容不变。这里直接改内存配置并重排，不联网、不重建。
        """
        cfg = dict(self.cfg or {})
        if show_date is not None:
            cfg["show_date"] = bool(show_date)
        if show_weather is not None:
            cfg["show_weather"] = bool(show_weather)
        if show_alerts is not None:
            cfg["show_alerts"] = bool(show_alerts)
        self.cfg = cfg
        self._apply_geometry()

    # 三种卡片风格。classic 沿用 0.2.77 原布局（零回归）；minimal 用独立
    # 面板按示意图排版，不复用 classic 的 label，避免 reparent 打乱已验证
    # 的经典布局；almanac（岁序迁流）按时间/日期/温度统一右对齐、预警左对齐排版。
    # 三种风格统一无底色（透明浮字）。
    # 温度焦点（temp）已按用户要求移除，旧配置会回退 classic。
    _STYLE_METRICS = {
        "classic": dict(time=1.0, temp=1.0, icon=1.0, lunar=True, range=True,
                        panel="top"),
        "minimal": dict(time=0.68, temp=0.82, icon=0.82, lunar=False, range=False,
                        panel="min_panel"),
        "almanac": dict(time=1.0, temp=1.0, icon=1.0, lunar=True, range=True,
                       panel="almanac_panel"),
    }

    def _style_key(self):
        key = (self.cfg or {}).get("style", "classic") or "classic"
        # 兼容旧配置文件里残留的 glance key（外部回显路径未经过磁盘直读时）。
        if key == "glance":
            key = "almanac"
        return key if key in self._STYLE_METRICS else "classic"

    def _style_metrics(self):
        return self._STYLE_METRICS[self._style_key()]

    def _stage_style(self, met):
        """把非当前风格的面板隐藏，并清掉旧版本残留的背板样式。

        0.2.78 早期版本给 glass/temp 加过背板底色；这里对所有风格统一清空，
        保证旧配置也不会残留背板。仅风格变化时动，避免闪烁。
        """
        key = self._style_key()
        if getattr(self, "_staged_style", None) != key:
            self.top.setStyleSheet("")
            for name in ("top", "min_panel", "almanac_panel"):
                w = getattr(self, name, None)
                if w is not None:
                    w.setVisible(name == met["panel"])
            # 时间 label 挂在顶层窗口（见构造处），需随岁序迁流面板同步显隐。
            if hasattr(self, "g_time"):
                self.g_time.setVisible(key == "almanac")
            # 切风格时收起七天展开，避免 week 高度按旧面板计算造成重叠。
            if self.expanded:
                self.expanded = False
                self.week.hide()
            self._staged_style = key

    def _fallback_time_font(self):
        """字体相关异常后的最后兜底：用系统默认字体重画时间，不再碰字体族。"""
        try:
            small = self.size_mode == "small"
            f = QFont()
            f.setPixelSize(48 if small else 86)
            f.setWeight(_qt_weight(400))
            self.lbl_time.setFont(f)
            self._time_px = f.pixelSize()
            self._time_offset = 0
            self._white(self.lbl_time, self._time_px, 400)
        except Exception:
            _write_exception("_fallback_time_font")

    def _apply_visibility(self):
        """按「显示日期 / 显示天气」开关只隐藏内容，不重建窗口。

        时间始终显示。天气隐藏时把左列推到卡片右侧，保证剩余内容的
        屏幕上/右边缘距离与原来一致；日期隐藏时只收起日期/农历两行。
        """
        cfg = self.cfg or {}
        show_date = bool(cfg.get("show_date", True))
        show_weather = bool(cfg.get("show_weather", True))
        show_alerts = bool(cfg.get("show_alerts", True))
        met = self._style_metrics()
        self.lbl_date.setVisible(show_date)
        # 农历除受「显示日期」开关控制外，还受风格参数约束（极致简约不显示农历）。
        self.lbl_lunar.setVisible(show_date and met["lunar"])
        # 温度范围同样受「显示天气」开关 + 风格参数约束（极致简约不显示范围）。
        self.lbl_range.setVisible(show_weather and met["range"])
        self.date_spacer.setVisible(show_date)
        self.right.setVisible(show_weather)
        if not show_weather and self.expanded:
            self.expanded = False
        # 七天区：大卡点天气才展开；预警常驻区由「预警信息」开关独立控制。
        self.week.setVisible(self.expanded and self.size_mode != "small")
        self.alert_box.setVisible(show_alerts and bool(getattr(self, "_alerts", None)))
        # 弹簧互换：天气在时左内容贴左、天气贴右；天气隐藏时左内容贴右。
        self._pre_stretch.changeSize(
            0, 0,
            QSizePolicy.Ignored if show_weather else QSizePolicy.Expanding,
            QSizePolicy.Minimum)
        self._mid_stretch.changeSize(
            0, 0,
            QSizePolicy.Expanding if show_weather else QSizePolicy.Ignored,
            QSizePolicy.Minimum)

    def _sync_alt_panels(self):
        """把 classic 面板的数据同步到 minimal 面板（共用同一份快照）。"""
        raw = self.lbl_date.text() or ""
        parts = raw.split()
        dtxt = parts[0] if parts else raw
        rng = self.lbl_range.text() or ""
        self.m3_time.setText(self.lbl_time.text() or "--:--")
        self.m3_temp.setText(self.lbl_temp.text() or "--°")
        self.m3_date.setText(("%s · %s" % (dtxt, rng)) if rng else dtxt)

    def _sync_almanac_panels(self):
        """把时间与天气数据同步到岁序迁流面板（时间右对齐，其余左对齐）。"""
        now = datetime.now()
        self.g_time.setText(self.lbl_time.text() or "--:--")
        wk = "星期" + "一二三四五六日"[now.weekday()]
        lunar, _ = _lunar_info(now)
        d = "%d月%d日 %s" % (now.month, now.day, wk)
        if lunar:
            d += " · 农历 " + lunar
        self.g_date.setText(d)
        snap = self.snap or {}
        city = snap.get("city", "") or (self.cfg or {}).get("city", "")
        days = snap.get("days") or []
        temp = snap.get("temp")
        cur = ("%d°C" % round(float(temp))) if temp is not None else "--°C"
        if days:
            hi = round(float(days[0].get("max", 0) or 0))
            lo = round(float(days[0].get("min", 0) or 0))
            wx = "%s 当前 %s · 最高 %d°C 最低 %d°C" % (city, cur, hi, lo)
        else:
            wx = "%s 当前 %s" % (city, cur)
        self.g_wx.setText(wx.strip())

    def _alt_time_font(self, label, px, scale=100):
        """极致简约时间字体：以 88:88 为宽度标准统一各字体的视觉宽度。

        旧实现用固定字号，各字体的 88:88 实际宽度从 150px 到 287px 不等，
        卡片宽度固定 ⇒ 时间到竖线的空白在 52~155px 之间乱跳（细体字尤其空）。
        这里按「88:88 统一到 px(230)」双向调整字号：窄体字放大、宽体字缩小，
        用户字号倍率 scale 在此基准之上继续生效（80/100/120% 仍可辨）。
        """
        cfg = self.cfg or {}
        key = cfg.get("time_font", "") or "default"
        final = max(16, int(round(px * scale / 100.0)))
        try:
            meta = time_font_meta(key)
            f = QFont(meta.family)
            # 基准字号（不含用户倍率）下测 88:88，算一次缩放比后固定：
            # 避免用最终字号量完又回缩、把 scale 抵消掉。
            f.setPixelSize(px)
            f.setWeight(_qt_weight(meta.weight))
            # 不用 letterSpacing 收紧字距：_white() 重设 QSS 会冲掉字距，
            # 测量字体与实际绘制字体不一致，短文本墨迹右移贴到竖线。
            # 宽窄差异已由按 88:88 反向缩放字号消化。
            w88 = QFontMetricsF(f).width("88:88")
            target = px * (230.0 / 80.0)
            ratio = target / w88 if w88 > 1 else 1.0
            final = max(16, int(round(px * scale / 100.0 * ratio)))
            f.setPixelSize(final)
            label.setFont(f)
        except Exception:
            _write_exception("_alt_time_font: %s" % key)
        # 位置偏移不再用 padding（会撑大面板、把竖线和天气块一起推走），
        # 由 _apply_alt_geometry 在布局结束后单独 move 时间 label。
        self._white(label, final, 400)
        return final

    def _apply_alt_geometry(self, small):
        """极致简约：小图是大图的等比缩小版，观感一致、只是尺寸不同。"""
        cfg = self.cfg or {}
        # 极致简约固定显示日期与天气：设置页的「显示日期/显示天气」两个开关
        # 对该风格隐藏且不生效，不管旧配置里存的是 true/false 都完整展示。
        self._sync_alt_panels()
        self.m3_sep.setVisible(True)
        self.m3_right.setVisible(True)
        # 小图/大图统一缩放系数（230/320≈0.719，与浮光掠影的小/大比例一致）。
        # 时间、温度、日期、图标、竖线、横排间距、卡片边距全部由它推导，
        # 避免以前「时间缩到 0.56、图标/天气只缩到 0.75」的观感割裂。
        k = self.MINI_SMALL_SCALE if small else 1.0

        def px(v):
            return max(1, int(round(v * k)))

        base_time_px = px(80)
        key = cfg.get("time_font", "") or "default"
        scale, offset = _time_style(cfg, key)
        time_px = self._alt_time_font(self.m3_time, base_time_px, scale)
        self._time_offset = offset
        # 位置偏移不参与布局高度：面板高度固定，竖线与天气块不会跟着移动。
        temp_px = px(34)
        date_px = px(21)
        base_sep_h = px(68)
        icon_sz = px(38)
        # 0.2.93 收紧面板：panel 高度不再被时间字体行框撑开。旧写法
        # `max(116, time_px+40)` 让 default 92px 字把 panel 撑到 132px，
        # 但天气块只有 82px、垂直居中后底部空 25px——正是用户实测「居中对齐」
        # 与「日期紧贴胶囊」冲突的根源。改为按「天气块实际高度」与「数字墨迹
        # 高度」二者取大：两者都围绕 panel 中心对齐，日期自然贴近预警区。
        # 时间 holder 仍保持完整字体行框（下一步的 th），墨迹中心由 ink_bias
        # 补偿落在 panel 中心，所以收紧 panel 不裁字（墨迹高度远小于行框）。
        self._white(self.m3_temp, temp_px, 300)
        self._white(self.m3_date, date_px)
        # 温度/日期行按最宽数字模板钉宽：数值或位数变化时，m3_right 宽度、
        # 卡片宽度与竖线位置都不动，数字不再左右跳动（文本左对齐、左缘固定）。
        self.m3_temp.setFixedWidth(_fixed_digit_width(self.m3_temp.font(), _TEMP_W_TPL))
        self.m3_date.setFixedWidth(_fixed_digit_width(self.m3_date.font(), _M3_DATE_W_TPL))
        self.m3_icon.set_size(icon_sz)
        # 天气块右列实际高度（图标温度行 + 日期行），是 panel 的高度基准之一。
        weather_h = int(math.ceil(self.m3_right.sizeHint().height()))
        # 数字墨迹高度（capHeight）作为下限保护：极端字体 capHeight 接近行框时
        # 也不能被 panel 裁掉。加 px(8) 上下呼吸。
        # 三处字体度量都用同一字体，复用一个 QFontMetricsF 避免重复构造。
        fm_t = QFontMetricsF(self.m3_time.font())
        cap_h = fm_t.capHeight()
        if cap_h <= 1:
            cap_h = fm_t.ascent() * 0.72
        ink_min = int(math.ceil(cap_h)) + px(8)
        top_h = max(weather_h + px(8), ink_min, px(84))
        sep_h = min(top_h - px(8), int(round(base_sep_h * time_px / base_time_px)))
        self.m3_sep.setFixedSize(1, sep_h)
        self.min_panel.setFixedHeight(top_h)
        # 右侧内边距收 0：上方天气行、预警详情、七日天气与卡片右缘严格齐平，
        # 消除文字右侧那一截透明空白带（用户 2026-12-27 20:34 反馈「没有整体感」）。
        m = (px(11), px(11), 0, px(10))
        self.stack.setContentsMargins(*m)
        # 横排两块间距 / 图标与温度间距同比缩放，保证小图就是大图的缩小版。
        gap = px(14)
        self.m3_gap_a.changeSize(gap, 0, QSizePolicy.Fixed, QSizePolicy.Minimum)
        self.m3_gap_b.changeSize(gap, 0, QSizePolicy.Fixed, QSizePolicy.Minimum)
        self.m3_top.layout().setSpacing(px(4))
        # 时间占位按当前文本实际宽度定宽：时间紧贴竖线（固定间距），
        # 字符变宽时卡片左边缘向左扩展、右侧竖线/天气位置不动。
        # 分钟跳变时 _tick 会重算几何，宽度随时更新。
        # 0.2.97：同样给极致简约留 6px 安全余量，避免「0」字形比数字模板宽
        # 时末位被竖线/天气列裁掉。
        tw = max(1, int(round(max(fm_t.width("88:88"),
                                 fm_t.width(self.m3_time.text()) + 6))))
        self._m3_time_w = tw
        # 必须先定宽再算预警左缩进：_alert_time_indent_target(minimal) 读
        # m3_time 宽度与 AlignRight 求时间墨迹左缘；若留到后面才定宽，
        # _align_alert_to_time 会按 Qt 默认 640px 算出 425/482 的巨值，把
        # 预警区挤出卡片右缘（大小卡都受影响，且随 _tick 重排次数漂移）。
        self.m3_time.setFixedWidth(tw)
        # 时间 label 高度按字体完整行框(ascent+descent)定，绝不被收紧后的
        # panel 高度钳制——否则大字体（default 92px 行框 134px）的墨迹会被裁。
        # holder 用完整行框、绝对定位的时间 label 溢出 panel 上下是允许的：
        # 墨迹中心经 ink_bias 补偿后落在 panel 中心（= 竖线/天气块中心），
        # 视觉上不裁字、不越出窗口（窗口高度另按墨迹+预警区计算）。
        line_h = int(math.ceil(fm_t.height()))
        th = max(1, max(time_px + px(16), line_h))
        # 墨迹中心补偿：把偏差反向补到 label 的 y，使所有字体（含以后新增的）
        # 数字墨迹中心都落在 holder 中心（= 竖线/天气块中心）。算法集中在
        # time_ink_bias()，新字体注册到 TIME_FONTS 即自动适用。
        self._m3_ink_bias = time_ink_bias(self.m3_time.font())
        self.m3_time_holder.setFixedSize(tw, th)
        self.min_panel.layout().activate()
        # 卡片宽度动态：竖线右侧（天气）尺寸与到屏幕右边缘距离都固定，
        # 时间变宽时只把卡片左边缘往左推，时间到竖线的间距始终为 gap。
        right_w = int(math.ceil(self.m3_right.sizeHint().width()))
        need_w = tw + gap * 2 + 1 + right_w + m[0] + m[2]
        base_w = int(math.ceil(need_w))
        # 卡片样式与大小是独立设置：预警常驻区不改变卡片宽度，正文在基准
        # 宽度内按两端对齐切行。先把预警区宽度钉到内容区宽度并激活布局，
        # 再取高度，否则按「不换行自然宽度」算出的行数偏少、文字溢出堆叠。
        # 0.2.95「参考浮光掠影调整间距」：极简日期行只有一行、行框比墨迹高，
        # 实测日期->胶囊 10px，而浮光掠影农历->胶囊 6px。极简把预警区上边距
        # 收 4px 对齐浮光掠影；胶囊->正文仍是 ALERT_GAP，两处呼吸一致。
        self.alert_box.layout().setContentsMargins(0, max(0, self.ALERT_GAP - 4), 0, 0)
        # 用户 0.2.99 反馈：预警胶囊/正文要与上方时间数字左对齐。按当前字体
        # 的左侧 bearing 动态缩进，换字体/大小卡都自动生效，卡片宽度不变。
        self._align_alert_to_time(self.m3_time, 0, card_w=base_w)
        show_alerts = bool((self.cfg or {}).get("show_alerts", True))
        alert_h = (self._alert_box_height(max(1, base_w - m[0] - m[2]))
                   if show_alerts else 0)
        if show_alerts and getattr(self, "_alerts", None):
            # 显式钉高：QVBoxLayout 只按 setFixedSize 分配，避免它把多余空间
            # 塞给预警区、把整块顶到日期/农历行上造成重叠（用户截图红框）。
            self.alert_box.setFixedHeight(alert_h)
        h = m[1] + top_h + alert_h + m[3]
        # 七天预报在预警常驻区下方展开：按实际行数撑开。
        if self.expanded and not small:
            h += self.row_h * len(getattr(self, "_rows", [])) + 6
        self.setFixedSize(base_w, h)
        self.min_panel.layout().activate()
        # 与 classic 一致：上/右墨迹到屏幕边缘固定，右下角时卡片贴底。
        m_top, m_bottom, m_right = screen_margins(small)
        scr = QApplication.desktop().availableGeometry(self)
        x = scr.right() - base_w - m_right
        y = scr.bottom() - h - m_bottom if self.position == "bottom-right" else scr.top() + m_top
        self.move(x, y)
        # 时间 label 绝对定位到占位 widget 的位置 + 偏移：占位参与布局，
        # 所以竖线/天气块位置固定；时间可正负移动且不被布局 clamp。
        # 占位块尺寸变化后必须再激活一次布局：否则横排仍用旧几何，
        # 大字号/大偏移时时间 label 会被裁在窗口外。
        self.min_panel.layout().activate()
        # label 与 holder 同宽（holder 已按最宽数字定宽），x 恒为 0：
        # 时间右边缘到竖线恒为 gap；时间变宽时卡片左边缘左移，右侧三块不动。
        self.m3_time.setFixedWidth(tw)
        # 0.2.94 对齐修正：之前按「holder 中心」放时间，但大字体行框 th 比收紧后的
        # panel 高，Qt 的 AlignVCenter 在子控件大于单元格时会钳到顶（不允许负 y），
        # 于是 holder 中心比 panel 中心低约 11px —— 用户截图里时间明显低于右侧
        # 日期/温度块。改为直接对齐 panel 中心：先量 holder 在 panel 内的实际 y，
        # 再把数字墨迹中心（th/2 + ink_bias）移到 panel 中心，用户偏移最后叠加。
        holder_y = self.m3_time_holder.mapTo(self.min_panel, QPoint(0, 0)).y()
        ink_in_label = th / 2.0 + getattr(self, "_m3_ink_bias", 0.0)
        ink_y = int(round(self.min_panel.height() / 2.0 - holder_y - ink_in_label))
        # 时间可正负移动且不被布局 clamp；竖线/天气块位置完全不受影响。
        self.m3_time.setGeometry(0, ink_y + offset, tw, th)

    def _almanac_time_font(self, label, base_px, scale=100, pad_right=0):
        """岁序迁流时间字体：按 88:88 归一各字体视觉宽度，粗体贴合参考图。

        返回刚构造的 QFont 供度量使用——Qt 在 setStyleSheet 后会缓存字体，
        label.font().pixelSize() 在大小卡切换时可能停在旧字号（实测踩坑），
        直接拿它算 tw/th/墨迹补偿会导致小卡时间被裁或偏移。
        """
        cfg = self.cfg or {}
        key = cfg.get("time_font", "") or "default"
        meta = time_font_meta(key)
        try:
            final = _almanac_time_px(meta.family, base_px, scale)
        except Exception:
            _write_exception("_almanac_time_font: %s" % key)
            final = max(16, int(round(base_px * scale / 100.0)))
        f = QFont(meta.family)
        f.setPixelSize(final)
        f.setWeight(_qt_weight(700))
        label.setFont(f)
        self._white(label, final, 700, pad_right=pad_right)
        return f

    def _almanac_text_width_key(self, k=None, fm_t=None):
        """岁序迁流三行文字可见宽度的最大值，供几何与 _tick 变化检测共用。

        跨天换星期/农历、城市切换、小时位数变化都会改变预警/七日区应对齐的
        左缘，因此两处必须共用同一测量口径：时间按当前字体/字号，日期行按
        「图标 + px(6) + 日期文本」，天气行按文本。传入 k/fm_t 可复用几何
        计算已得的值，避免重复构造 QFont。
        """
        if k is None:
            k = self.MINI_SMALL_SCALE if self.size_mode == "small" else 1.0
        if fm_t is None:
            meta = time_font_meta((self.cfg or {}).get("time_font", "") or "default")
            ft = QFont(meta.family)
            # setStyleSheet 后 label.font() 的字号缓存可能陈旧，用已记录的字号。
            ft.setPixelSize(max(16, getattr(self, "_g_time_px", 80)))
            ft.setWeight(_qt_weight(700))
            fm_t = QFontMetricsF(ft)
        gap_icon = max(1, int(round(6 * k)))
        return int(round(max(
            fm_t.width(self.g_time.text()),
            self.g_icon.width() + gap_icon +
            QFontMetricsF(self.g_date.font()).width(self.g_date.text()),
            QFontMetricsF(self.g_wx.font()).width(self.g_wx.text()))))

    def _apply_almanac_geometry(self, small):
        """岁序迁流：大粗体时间 / 图标+日期·星期·农历 / 城市+当前+高低温（统一右对齐）。

        小图 = 大图 × MINI_SMALL_SCALE 等比缩放；时间沿用统一墨迹中心补偿
        time_ink_bias()，新字体注册到 TIME_FONTS 即自动适用；日期与天气整行
        按最宽数字模板钉宽，温度/日期位数变化时卡片与相邻元素不再跳动。
        预警胶囊与详情仍左对齐。
        """
        cfg = self.cfg or {}
        self._sync_almanac_panels()
        k = self.MINI_SMALL_SCALE if small else 1.0

        def px(v):
            return max(1, int(round(v * k)))

        # 右对齐三行统一预留描边余量：_white 挂的 QGraphicsDropShadowEffect
        # 会把绘制裁到 label 自身矩形；QLabel 右对齐把文字 advance 右缘落在
        # contentsRect 右缘（label 右缘 - pad），而斜体/装饰字形的轮廓会越过
        # advance 右缘（如 Fugaz One 小卡 +11.7px），pad 不足时末位数字被平切。
        # 先按当前字号定时间字体，再用 time_right_overflow_pad 实测字形右溢出
        # + 阴影余量定 pad，三行共用一个 pad 故严格齐平；不逐款手调、不整体
        # 移动卡片，新字体与大小卡缩放自动适用。
        base_pad = max(px(6), 14)
        # 右侧内边距收 0：日期/天气行、预警详情、七日天气与卡片右缘严格齐平；
        # 时间行的描边余量 pad 只把 g_time 自身矩形向右扩出，不占内容区右缘。
        m = (px(11), px(10), 0, px(10))
        self.stack.setContentsMargins(*m)
        # 时间字号按 88:88 归一（各字体视觉宽度一致），用户倍率叠加其上；
        # 岁序迁流用粗体贴合参考图的大字重数字。
        base_time_px = px(80)
        key = cfg.get("time_font", "") or "default"
        scale, offset = _time_style(cfg, key)
        f_time = self._almanac_time_font(self.g_time, base_time_px, scale,
                                         pad_right=base_pad)
        pad = max(base_pad, time_right_overflow_pad(f_time))
        self._almanac_right_pad = pad
        if pad != base_pad:
            self.g_time.setContentsMargins(0, 0, pad, 0)
        time_px = f_time.pixelSize()
        self._g_time_px = time_px
        self._time_offset = offset
        # 大小卡统一光栅化基准：以「大卡字号」(k=1.0 时的归一字号) 光栅化后
        # 等比缩放到 time_px，使小卡末位数字轮廓与大卡严格等比、不再像被切。
        # 大卡自身 time_px == big_px，过滤器自动跳过（走原生 QLabel 绘制）。
        if small:
            big_time_px = _almanac_time_px(time_font_meta(key).family, 80, scale)
            self.g_time_scale_filter.base_px = max(big_time_px, time_px + 1)
            self.g_time_scale_filter.enabled = True
        else:
            self.g_time_scale_filter.enabled = False
        date_px = px(19)
        wx_px = px(19)
        icon_sz = px(22)
        # 日期/天气行右缘贴卡片右缘：不再预留 pad（否则三行右侧空一截）；
        # 只有时间行需要 pad 防斜体字形/阴影被裁，由下面 place_g_time 右扩消化。
        self._white(self.g_date, date_px)
        self._white(self.g_wx, wx_px, 500)
        self.g_icon.set_size(icon_sz)
        # 按最宽数字模板钉宽：数值/位数变化时卡片宽度恒定、不跳动。
        self.g_date.setFixedWidth(_fixed_digit_width(
            self.g_date.font(), _ALMANAC_DATE_W_TPL))
        city = (self.snap or {}).get("city", "") or cfg.get("city", "")
        wx_tpl = (city + " " if city else "") + _ALMANAC_WX_W_TPL
        self.g_wx.setFixedWidth(_fixed_digit_width(self.g_wx.font(), wx_tpl))
        date_h = max(icon_sz + px(4), px(24),
                     int(math.ceil(QFontMetricsF(self.g_date.font()).height())))
        wx_h = max(px(24), int(math.ceil(QFontMetricsF(self.g_wx.font()).height())))
        self.g_date_row.setFixedHeight(date_h)
        self.g_date.setFixedHeight(date_h)
        self.g_wx.setFixedHeight(wx_h)
        self.g_wx_row.setFixedHeight(wx_h)
        fm_t = QFontMetricsF(f_time)
        # 时间占位宽度不含 pad；g_time 自身多出 pad 用于右对齐防裁，
        # 其可见文字右缘与日期/天气/预警/七日共用卡片右缘。
        tw = max(1, int(round(max(fm_t.width("88:88"),
                                  fm_t.width(self.g_time.text())))))
        # 竖排三行：时间占位高度按「数字墨迹高度 + 少量呼吸」定，不用完整
        # 字体行框（如 default 80px 行框 117px、墨迹仅 59px，行框会向下
        # 多顶出 ~29px 空白，加上行间距后时间→日期视觉间距过大，实测踩坑）。
        # 时间 label 绝对定位且透明、不裁剪，墨迹中心经 ink_bias 补偿后仍
        # 落在 holder 中心，行框上下溢出不影响相邻行、不裁字。
        cap_h = fm_t.capHeight()
        if cap_h <= 1:
            cap_h = fm_t.ascent() * 0.72
        th = max(1, int(math.ceil(cap_h)) + px(10))
        # 0.3.2「时间下方被切」：time label 挂了 QGraphicsDropShadowEffect，
        # 绘制被裁到 label 自身矩形；而 th 只有 capHeight+10，墨迹底可能贴到
        # label 底缘，叠加阴影（blurRadius=4 + offset=1）后被平切。
        # 只把 label 放大到「刚好容纳墨迹 + 阴影余量」，不要放大到完整字体行框：
        # 墨迹中心经 ink_bias 补偿后落在 holder 中心，墨迹底相对 holder 顶
        # = th/2 + cap_h/2（与 bias 无关），要求 label 底 >= 墨迹底 + 6px 阴影，
        # 即 th/2 + label_h/2 - ink_bias >= th/2 + cap_h/2 + 8
        # => label_h >= cap_h + 16 + 2*ink_bias（余量 16 覆盖 blurRadius=4 且
        # 兼容 monoton 等字形溢出 capHeight 的字体，全矩阵上/下余量 >= 4px）。
        # 若像初版那样把 label_h 取成完整行框（default 80px 时 125px），label
        # 顶部会向上溢出窗口约 7px，带阴影的越界控件在切换风格时触发 X11 合成
        # 右侧闪黑块（2026-12-25 实测）。按上式 default 仅需 91px，label 顶端
        # 仍在窗口内，既不裁字也不越界；holder 高度 th 保持日期/天气列布局基准。
        self._g_ink_bias = time_ink_bias(f_time)
        ink_bias = self._g_ink_bias
        label_h = max(th, int(math.ceil(cap_h + 16 + 2 * abs(ink_bias))))
        label_pad = (label_h - th) / 2.0
        self._g_text_w = self._almanac_text_width_key(k, fm_t)
        self.g_time_holder.setFixedSize(tw, th)
        self.g_time.setFixedWidth(tw + pad)
        self.g_time.setFixedHeight(label_h)
        # 日期行↔天气行保持紧凑（2px）；时间→日期行用独立 spacer 撑开。
        # 0.3.2 间距一致性：以「时间墨迹底 → 下方首行」的统一呼吸
        # TIME_FOLLOW_GAP（对齐极致简约时间→预警胶囊 17px，小卡同比）反推 spacer
        # 高度，使换字体/大小卡自动保持同一观感；不再写死 13px 导致岁序迁流
        # 时间下方空一大截（用户 2026-12-25 反馈「时间与日期间距太大」）。
        gap = px(2)
        holder_ink_pad = max(0.0, (th - cap_h) / 2.0 - offset)
        time_gap = max(px(2), int(round(px(self.TIME_FOLLOW_GAP) - holder_ink_pad - 2 * gap)))
        self.g_time_spacer.setFixedHeight(time_gap)
        gp = self.almanac_panel.layout()
        gp.setSpacing(gap)
        self.g_date_row.layout().setSpacing(px(6))
        # 高度按三行实际高度 + spacer + 各处间距显式求和：隐藏面板的 sizeHint()
        # 会带入 QLabel 默认 480px 高度，导致卡片被撑成异常高（实测踩坑）。
        panel_h = th + gap + time_gap + gap + date_h + gap + wx_h
        self.almanac_panel.setFixedHeight(panel_h)
        # 时间、日期行（图标+日期）、温度行统一右对齐锚卡片右缘；卡片宽度
        # 取所有行最大值（并留足七日行/预警空间），覆盖各右对齐行的左缘。
        content_w = max(tw,
                        icon_sz + px(6) + self.g_date.width(),
                        self.g_wx.width(),
                        int(round(360 * k)))
        content_w = max(1, int(math.ceil(content_w)))
        self.almanac_panel.setFixedWidth(content_w)
        gp.activate()
        # 时间墨迹中心补偿：把偏差反向补到 label 的 y，所有字体（含新增的）
        # 数字墨迹中心都落在 holder 中心；用户位置偏移最后叠加。
        ink_y = int(round(-self._g_ink_bias))
        # label 放大后对半上移，抵消多出的高度，墨迹中心仍落在 th 中心。
        # 时间 label 挂在顶层窗口（不裁剪子控件），故按窗口绝对坐标定位：
        # holder 只提供布局占位与基准原点，label 上下超出 holder 也不会被平切；
        # 再钳制 label 顶端不越过窗口上缘，避免带阴影的越界控件触发 X11 黑块。
        def place_g_time():
            gy = int(round(ink_y + offset - label_pad))
            hp = self.g_time_holder.mapTo(self, QPoint(0, 0))
            gy = max(gy, -(hp.y() - 2))
            self.g_time.setGeometry(hp.x(), hp.y() + gy, tw + pad, label_h)
        place_g_time()
        # 预警常驻区：上方三行右对齐，预警胶囊/正文与七日天气左缘对齐上方天气行
        # 可见左缘（_align_alert_to_time → _almanac_weather_left_indent），不贴卡片左缘。
        # 右缘经 _align_alert_to_time 锚到上方三行文字墨迹右缘，不留随风格/
        # 字体变化的空白带；时间行的描边余量由 g_time 向右扩 pad 单独消化。
        # 天气行到预警胶囊留出明显呼吸（ALERT_GAP+4），与参考图一致。
        self.alert_box.layout().setContentsMargins(
            0, max(0, self.ALERT_GAP + 4), 0, 0)
        w = m[0] + content_w + m[2]
        self._align_alert_to_time(self.g_time, 0, card_w=w)
        show_alerts = bool(cfg.get("show_alerts", True))
        alert_h = self._alert_box_height(max(1, content_w)) if show_alerts else 0
        if show_alerts and getattr(self, "_alerts", None):
            self.alert_box.setFixedHeight(alert_h)
        h = m[1] + panel_h + alert_h + m[3]
        if self.expanded and not small:
            h += self.row_h * len(getattr(self, "_rows", [])) + 6
        self.setFixedSize(w, h)
        # setFixedSize 后布局可能重排 holder 原点，再按最终坐标对齐一次时间/预警。
        gp.activate()
        place_g_time()
        self._align_alert_to_time(self.g_time, 0, card_w=w)
        scr = QApplication.desktop().availableGeometry(self)
        m_top, m_bottom, m_right = screen_margins(small)
        x = scr.right() - w - m_right
        y = scr.bottom() - h - m_bottom if self.position == "bottom-right" else scr.top() + m_top
        self.move(x, y)

    def _reassert_below(self):
        """show() 后重发 EWMH BELOW：KWin 重新 map 会丢置底状态。"""
        self._set_below(True)
        QTimer.singleShot(80, lambda: self._set_below(True))

    @_guard_slot
    def _apply_time_font(self):
        """按配置的时间字体渲染 lbl_time：字体族 + 字号倍率 + 上下位置。
        字号与位置按字体 key 单独记忆；宽体字按实测字宽等比缩到可用宽内，
        避免数字被天气列挤掉或裁切。"""
        small = self.size_mode == "small"
        cfg = self.cfg or {}
        key = cfg.get("time_font", "") or "default"
        font = time_font_meta(key)
        family, weight = font.family, font.weight
        # 每款字体各自的倍率/位置；同一份区间常量也用于生成设置页下拉。
        scale, offset = _time_style(cfg, key)
        # 0.2.93：浮光掠影小卡改为「大卡 × MINI_SMALL_SCALE」整体等比缩，
        # 与极致简约同一比例。旧实现小卡时间写死 48（48/86=0.558，过度缩小），
        # 而日期/温度只缩到 0.8 左右 → 时间相对其它文字明显偏小、不协调。
        # 统一 0.719 后：86→62，与其余元素同比缩放，观感和极致简约小卡一致。
        k = self.MINI_SMALL_SCALE if small else 1.0
        base_ref = max(16, int(round(86 * k)))
        limit_ref = max(1, int(round(230 * k)))
        # 上下位置不再走 QSS padding：padding 会撑大 label 的 sizeHint，
        # 布局随之重排，把日期/农历/天气整列一起推走。这里只记录偏移量，
        # 等布局结束后用 move() 平移时间 label 本身，其它文字保持原位。
        try:
            f = QFont(family)
            f.setPixelSize(base_ref)
            f.setWeight(_qt_weight(weight))
            # 压缩比必须按「参考字号」量一次后固定下来。旧写法用当前 base 量宽
            # 再按 base*limit/w 回缩：w 与 base 成正比，scale 被完全抵消，
            # 导致 orbitron/wallpoet/monoton/audiowide 等宽体字 80/100/120%
            # 最终都是同一个字号，用户设置字号看起来毫无反应。
            ratio = 1.0
            try:
                # 以 88:88 为视觉标准定字号；0 比 8 宽的字体不靠压字号解决，
                # 而由 _fit_time_width 收紧字间距，避免这类字体被压得过小。
                w_ref = QFontMetricsF(f).width("88:88")
                if w_ref > limit_ref:
                    ratio = limit_ref / w_ref
            except Exception:
                pass
            f.setPixelSize(max(16, int(round(base_ref * scale / 100.0 * ratio))))
            f = _fit_time_width(f)
            self.lbl_time.setFont(f)
            # Qt 在 setStyleSheet 后会缓存字体：label.font().pixelSize() 一直是
            # 首次设进去的值（实测三档字号下始终返回 51px），不能拿它算框高。
            # 显式记录本次最终字号，供 _apply_geometry 联动撑开时间框。
            self._time_px = f.pixelSize()
            self._white(self.lbl_time, self._time_px, weight)
        except Exception:
            # 个别字体在特定渲染后端可能抛异常；回退系统默认字体，
            # 避免一次字体切换把整张天气卡片带崩。记录一次便于事后定位
            # 是哪款字体/渲染后端出问题（节流由 _write_exception 负责）。
            _write_exception("_apply_time_font: %s" % key)
            f = QFont()
            f.setPixelSize(48 if small else 86)
            f.setWeight(_qt_weight(400))
            self.lbl_time.setFont(f)
            self._time_px = f.pixelSize()
            self._white(self.lbl_time, self._time_px, 400)
        self._time_offset = offset

    @_guard_slot
    def _apply_geometry(self):
        """布局异常时只回退字体，不让异常冒泡到 Qt 事件循环。"""
        try:
            self._apply_geometry_impl()
            # 切风格/大小卡会 setFixedSize 改变窗口尺寸；X11 ARGB 透明窗口
            # resize 后右侧新暴露区域若等异步重绘，会短暂露出黑色底块
            # （2026-12-25 实测：单窗口抓取 72 帧里偶发右侧 31px 全高黑块）。
            # 同步重绘一次，确保新尺寸的完整透明背景立即提交给合成器。
            self.repaint()
        except Exception:
            _write_exception("_apply_geometry")
            self._fallback_time_font()

    def _apply_geometry_impl(self):
        small = self.size_mode == "small"
        met = self._style_metrics()
        # 风格外壳（面板显隐）只在切换风格时重排，避免频繁闪烁。
        self._stage_style(met)
        # 两套风格都必须先刷新可见性，尤其是常驻预警区：
        # 0.2.93 的 minimal 分支直接 return，漏掉 _apply_visibility，切风格后
        # 预警区沿用旧的隐藏/固定高度状态，用户要等点一下天气才重新排出来。
        self._apply_visibility()
        if self._style_key() == "minimal":
            self._apply_alt_geometry(small)
            return
        if self._style_key() == "almanac":
            self._apply_almanac_geometry(small)
            return
        # 经典风格继续按「显示日期 / 显示天气」更新左右弹簧。
        show_weather = bool((self.cfg or {}).get("show_weather", True))
        show_date = bool((self.cfg or {}).get("show_date", True))
        # 设计图：时间大且细、日期/农历白色、竖线右侧白色天气。
        # 全部用 _white 统一设白色 + Qt 阴影描边（text-shadow 在 Qt 无效会变黑字）。
        self._apply_time_font()
        # 浮光掠影小卡：所有文字与元素统一按 MINI_SMALL_SCALE 从大卡等比缩，
        # 与极致简约一致（原来日期/农历/温度/范围只缩到 0.8 左右，时间却缩到
        # 0.56，比例失衡 → 小卡文字大小观感割裂）。k 大卡为 1.0 不变。
        k = self.MINI_SMALL_SCALE if small else 1.0
        def fpx(v):
            return max(1, int(round(v * k)))
        self._white(self.lbl_date, fpx(14))
        self._white(self.lbl_lunar, fpx(13))
        self._white(self.lbl_temp, fpx(34) if met["temp"] == 1.0
                    else int(round(fpx(34) * met["temp"])), 300)
        self._white(self.lbl_range, fpx(14))
        # 温度/范围按最宽数字模板钉宽：数值或位数变化时右列宽度、
        # 卡片宽度与竖线位置都不动，数字不再左右跳动（文本左对齐、左缘固定）。
        self.lbl_temp.setFixedWidth(_fixed_digit_width(self.lbl_temp.font(), _TEMP_W_TPL))
        self.lbl_range.setFixedWidth(_fixed_digit_width(self.lbl_range.font(), _RANGE_W_TPL))
        # 日期/农历墨迹左缘对齐时间数字墨迹左缘，与预警胶囊同一口径
        # （_time_left_bearing）。旧写法写死 indent=6，只对 Noto Sans 等
        # bearing≈6 的字体成立；dseg7 等字形左留白大的字体时间墨迹左缘达 29px，
        # 日期/农历仍缩进 6px 就会比时间/胶囊明显偏左（用户 2026-12-25
        # 红框反馈「浮光掠影排版错乱」）。统一按字体实测 bearing 自动补偿，
        # 新增字体也自动适用，无需逐款手调。
        date_indent = self._time_left_bearing(self.lbl_time)
        self.lbl_date.setIndent(date_indent)
        self.lbl_lunar.setIndent(date_indent)
        # 农历/温度范围是否显示由 _apply_visibility() 按开关决定，
        # 不再在这里无条件 setVisible(True) 覆盖用户设置。
        # 时间框高只按字号联动，不再计入上下位置偏移：偏移若参与高度计算，
        # date_y/time_h 会连带把日期、农历和天气列一起推走。位置改由布局
        # 结束后的 move() 单独平移时间 label，其它文字保持原位。
        time_px = getattr(self, "_time_px", None) or fpx(86)
        base_px = fpx(86)
        time_h = max(fpx(80), int(round(time_px / base_px * fpx(80))))
        date_h = fpx(22)
        lunar_h = fpx(20)
        # classic 风格农历与范围行始终显示；minimal 走 _apply_alt_geometry 提前返回。
        range_h = lunar_h
        # 时间/日期间距：桌面 X11 下 86px 数字下降部低，gap 需≥8px 才不压日期。
        gap = fpx(13)
        # 左侧结构：时间 + spacer(gap) + 日期 + 农历（日期农历紧凑，只有一个 spacer）。
        # top 高度 = time_h + gap + date_h + lunar_h。历史 bug 曾写成 gap*2，
        # 导致 top 被撑大溢出内容区、范围行贴卡片底被挤——此处修正为单 gap。
        left_h = time_h + (gap + date_h + lunar_h if show_date else 0)
        # 天气列的三行仍按原日期/农历行区间定位，所以隐藏日期但保留天气时，
        # top 高度不能跟着塌掉；天气整体隐藏时才按剩余内容收紧卡片高度。
        weather_h = time_h + gap + date_h + lunar_h
        top_h = max(left_h, weather_h) if show_weather else left_h
        # 四边距：内容区高度必须 == top 高度(top_h)，否则 QVBoxLayout 压缩浮层。
        # 大卡 156-(上11+下10)=135=top_h；小卡 120-(上13+下14)=93=top_h。
        # 左侧 bearing 补偿不变（大卡 11、小卡 13）；右侧内边距收 0，
        # 由 _align_alert_to_time 把详情/七日右缘锚到上方文字墨迹右缘。
        m = (13, 13, 0, 14) if small else (11, 11, 0, 10)
        self.stack.setContentsMargins(*m)
        self.top.setFixedHeight(top_h)
        self.right.setFixedHeight(top_h)
        # 占位必须继承时间文字宽度：否则空 widget 的 sizeHint 宽度为 0，
        # left 列被日期文字撑窄，时间 label 跟着变窄，11:04 会被裁成 11。
        # 0.2.97「0 分时略微显示不全」：宽度同时取 88:88、最宽数字与当前文本，
        # 再留 4px 余量。某些字体「0」比「8」宽，单靠 88:88 定宽会让 10:00
        # 的末位挤进竖线/天气列被裁；holder 加宽后卡片左边缘相应左移，右侧
        # 天气与屏幕右边距保持不变。
        fm_tw = QFontMetricsF(self.lbl_time.font())
        time_w = max(1, int(round(max(
            fm_tw.width("88:88"),
            _widest_time_width(self.lbl_time.font()),
            fm_tw.width(self.lbl_time.text()) + 4))))
        # 同一字体，下面算行框高度复用这个度量对象。
        self.time_holder.setFixedSize(time_w, time_h)
        self.lbl_time.setFixedWidth(time_w)
        # 0.2.96「显示不全」：时间 label 高度必须容得下当前字体的完整行框，
        # 否则大字号（小卡 62px 字体行框 90px）被 58px 的 time_h 裁掉上下笔画。
        # 只放大绝对定位的 label 自身，time_holder/日期/天气列的布局基准不变；
        # 后面 setGeometry 时把多出的高度对半上移，墨迹中心仍落在原 time_h 中心。
        label_h = max(time_h, int(math.ceil(fm_tw.height())))
        self._time_label_h = label_h
        self._time_label_pad = (label_h - time_h) / 2.0
        self.lbl_time.setFixedHeight(label_h)
        # 时间/日期间距用 spacer 撑开（QLabel 的 margin-top 在垂直布局里被吃掉）
        self.date_spacer.setFixedHeight(gap)
        # 日期/农历保持紧凑行高
        self.lbl_date.setFixedHeight(date_h)
        self.lbl_lunar.setFixedHeight(lunar_h)
        # left 内容总高小于 top 时，QVBoxLayout 会把多余空间分给各 label，
        # 把时间整体往下推（顶部留白变大）。贴顶对齐消除它。
        self.left.layout().setAlignment(Qt.AlignTop)
        self.top.layout().activate()
        self.left.layout().activate()
        # 天气图标：大卡 46、小卡 32。图标在 cell 内下移 13/10px（用户实测
        # 16/12px 略低，按比例各回收 3/2px；与温度墨迹仍有充足净空）。
        icon_sz = int(round(fpx(46) * met["icon"]))
        icon_down = fpx(13)
        self.wx_icon.setFixedSize(icon_sz, icon_sz)
        self.wx_icon.isize = icon_sz
        # 关键修复「温度跟左侧日历没对齐」：不再让右列靠固定高度累加堆叠，
        # 而是让温度行与左列日期行、范围行与左列农历行占用完全相同的 y 区间
        # （QLabel 默认垂直居中，同 y 同高 ⇒ 墨迹中心严格同行）。
        # 用 setGeometry 在 self.right 内绝对定位三行；right 本身高度=left_h，
        # 由上面的 top_lay 贴顶，故 right 内坐标与 left 内坐标一一对应。
        # 温度框高度：字号 34px（小卡 26px）需要足够行高，否则墨迹溢出框被挤到
        # 下面的范围行。给足 42/30px 容纳完整字形，彻底消除挤压。
        # 定位（用户要求）：温度块整体上移，其「底部与左侧农历底部对齐」
        #   temp_y + temp_h + range_h == lunar_y + lunar_h
        # 即温度+范围两行占满日期+农历两行的 y 区间，右列与左列视觉齐平。
        # 大小卡用同一套相对定位，观感一致、只是字号按比例缩放。
        temp_h = fpx(42)
        date_y = time_h + gap          # 日期行在 left 内的 y
        lunar_y = date_y + date_h      # 农历行在 left 内的 y
        temp_y = lunar_y + lunar_h - temp_h - range_h   # 温度块底部 = 农历底部
        self.lbl_temp.setFixedHeight(temp_h)
        self.lbl_range.setFixedHeight(range_h)
        # 图标格占据时间行高度（含时间/日期间距），图标在其中下移 icon_down。
        icon_h = date_y
        self.icon_cell.setFixedHeight(icon_h)
        self.icon_cell.layout().setContentsMargins(0, icon_down, 0, 0)
        self.icon_cell.layout().setAlignment(Qt.AlignTop)
        # 绝对定位：温度底部对齐日期底部、范围与农历同 y 同高。
        self.lbl_temp.setGeometry(0, temp_y, self.lbl_temp.width(), temp_h)
        self.lbl_range.setGeometry(0, lunar_y, self.lbl_range.width(), range_h)
        self.right.layout().setContentsMargins(0, 0, 0, 0)
        self.right.layout().setSpacing(0)
        # 大卡图标水平方向略微左移，让它对齐温度墨迹左缘。
        self.right.layout().setAlignment(self.icon_cell, Qt.AlignLeft)
        base_w, _ = (self.small_w, self.small_h) if small else (self.big_w, self.big_h)
        # 高度 = 上边距 + 实际内容高度 + 下边距。隐藏内容后卡片会收紧，
        # 但上/右距离仍由下面的固定 margin 保证；放大字号时同样自动撑高。
        # 宽度兜底：时间占位已按 0~9 最宽数字定宽，极端字号（如 120% 宽体字）
        # 下可能超过基准卡片宽度，此时自动加宽，避免天气列被挤出/时间被遮挡。
        need_w = self.time_holder.width() + self.right.sizeHint().width() + m[0] + m[2]
        w = max(base_w, int(math.ceil(need_w)))
        # 预警常驻区不改变卡片宽度（样式/大小独立设置）：正文在固定宽度内
        # 换行。先钉宽度、激活布局再取高度，否则自然宽度算出的高度偏小会堆叠。
        # 切回浮光掠影时恢复标准上边距（极简分支曾按 ALERT_GAP-4 收紧过）。
        # 0.2.96「胶囊略微向下移动」：浮光掠影小卡农历行到胶囊贴太紧、胶囊到
        # 正文偏空（用户红框标注），上边距 +4 让胶囊下移，与下方呼吸更均衡。
        self.alert_box.layout().setContentsMargins(0, self.ALERT_GAP + 4, 0, 0)
        # 与极致简约一致：胶囊/正文对齐时间墨迹左缘。天气隐藏时时间会被
        # 弹簧推到右侧，用同一套 label_x 计算即可让预警跟着时间移动。
        alert_tx = 0 if show_weather else max(0, self.left.width() - self.lbl_time.width())
        self._align_alert_to_time(self.lbl_time, alert_tx, card_w=w)
        show_alerts = bool((self.cfg or {}).get("show_alerts", True))
        alert_h = (self._alert_box_height(max(1, w - m[0] - m[2]))
                   if show_alerts else 0)
        if show_alerts and getattr(self, "_alerts", None):
            # 钉住预警区高度：防止 QVBoxLayout 把它顶到日期行造成文字重叠。
            self.alert_box.setFixedHeight(alert_h)
        h = m[1] + top_h + alert_h + m[3]
        if self.expanded and not small:
            h += self.row_h * len(getattr(self, "_rows", [])) + 6
        self.setFixedSize(w, h)
        # 卡片位置：右上 / 右下。七天区恒定在预警常驻区下方（_build 中 week
        # 最后入栈），右下角时卡片整体向上扩展（y 按总高反推），底部仍贴屏幕。
        bottom = self.position == "bottom-right"
        # 定位到屏幕对应角落：按「墨迹到屏幕边缘统一 48px」反推窗口 margin。
        # 墨迹到卡片边缘实测：大卡 上24/下11/右15，小卡 上22/下15/右16；
        # 故 margin = 48 - 该方向留白（右侧含 1px 像素坐标修正）。
        # 结果：大卡 上24/下37/右32，小卡 上26/下33/右31。不可拖动。
        scr = QApplication.desktop().availableGeometry(self)
        m_top, m_bottom, m_right = screen_margins(small)
        x = scr.right() - w - m_right
        y = scr.bottom() - h - m_bottom if bottom else scr.top() + m_top
        self.move(x, y)
        # 时间上下位置：时间 label 是 left 的绝对定位子控件，不参与布局，
        # 所以正负偏移都能生效且日期/农历/天气列保持原位（负坐标不被布局 clamp）。
        off = getattr(self, "_time_offset", 0) or 0
        # 墨迹中心补偿：只平移时间 label 的 y。time_h 是日期/农历/天气列的布局基准，
        # 绝不能动，否则整列会被一起推走（与极致简约原则一致）。
        # 算法集中在 time_ink_bias()，新字体注册到 TIME_FONTS 即自动适用。
        ink_y = int(round(-time_ink_bias(self.lbl_time.font())))
        # 0.2.93：浮光掠影时间整体下移一点（用户实测「视觉偏高」）。墨迹补偿只
        # 解决字体行框不对称，但 default 等字体补偿后仍贴时间框顶、显得偏高。
        # 叠加固定下移（大卡 8px、小卡同比 6px），只动 label 的 y，不影响布局基准。
        ink_y += fpx(8)
        # 天气隐藏时左列被弹簧推到卡片右侧，时间需贴左列右缘：label 绝对定位
        # 不参与布局，x 固定 0 会随 left 宽度（随字体 161~216px）漂移，屏幕
        # 右边距在 -38~13px 间乱跳。右对齐后所有字体的右边距恒为 stack 右边距。
        tx = 0 if show_weather else max(0, self.left.width() - self.lbl_time.width())
        # 时间框高度已按字体完整行框放大（label_h ≥ time_h），把多出的高度
        # 对半上移，墨迹中心仍落在原 time_h 的中心 —— 既不裁字、也不改变
        # 与日期/天气列的既有对齐关系。
        label_h = getattr(self, "_time_label_h", time_h)
        pad = getattr(self, "_time_label_pad", 0.0)
        self.lbl_time.setGeometry(tx, int(round(off + ink_y - pad)),
                                  self.lbl_time.width(), label_h)

    def _tick(self):
        # 启动兜底（磁盘直读，零 HTTP 依赖）：Qt 进程刚起时 HTTP 服务可能未就绪、
        # Rust 启动命令也可能在 TCP listen 前丢失，导致「开关开着但浮层不显示」。
        # 每 3 秒直读磁盘配置核对一次：enabled=true 但没显示就补显示；
        # enabled=false 但还显示着就隐藏（尊重功能设置里的开关）。最多延迟 3 秒。
        self._cfg_tick = getattr(self, "_cfg_tick", 0) + 1
        if self._cfg_tick % 3 == 0:
            cfg = self._read_weather_cfg_file()
            if cfg is not None:
                want = bool(cfg.get("enabled", True))
                if want != self.isVisible():
                    self.reload_cfg()
                elif want:
                    # 已显示但规格/位置可能被别的路径改过，顺带对齐。
                    if (self.size_mode != cfg.get("size", "big") or
                            self.position != cfg.get("position", "top-right") or
                            self._style_key() != (cfg.get("style", "classic") or "classic")):
                        self.reload_cfg()
        # 显示桌面交互守护：点显示桌面时卡片消失可接受；随后点桌面/其它窗口
        # 时主动退出显示桌面，让 KWin 原生恢复卡片（详见方法注释）。
        self._guard_show_desktop_click()
        now = datetime.now()
        self.lbl_time.setText(now.strftime("%H:%M"))
        self.lbl_date.setText("%d月%d日 %s" % (
            now.month, now.day, "周" + "一二三四五六日"[now.weekday()]))
        lunar, _ = _lunar_info(now)
        self.lbl_lunar.setText("农历" + lunar if lunar else "")
        # 三种风格用独立面板，需同步时间与日期文本。
        self._sync_alt_panels()
        self._sync_almanac_panels()
        # 极致简约：时间占位按当前文本宽度贴竖线，分钟变化时字宽可能不同
        # （如 11:11→10:08），仅当宽度确实变化才重算，避免无谓闪烁。
        if self._style_key() == "minimal" and self.isVisible():
            try:
                w_need = int(round(QFontMetricsF(self.m3_time.font()).width(
                    self.m3_time.text())))
                if w_need != getattr(self, "_m3_time_w", None):
                    self._apply_geometry()
            except Exception:
                pass
        # 岁序迁流：日期行随跨天变化（星期/农历），按当前文本宽度变化时重算，
        # 与极致简约同理，避免每分钟无谓重排。
        if self._style_key() == "almanac" and self.isVisible():
            try:
                w_need = self._almanac_text_width_key()
                if w_need != getattr(self, "_g_text_w", None):
                    self._g_text_w = w_need
                    self._apply_geometry()
            except Exception:
                pass
        # 时间首位数字的左侧 bearing 会随小时变化（如 11→12），上方天气/日期
        # 的墨迹右缘也可能随温度变化；预警和七日行的左右对齐都要跟着重排，
        # 只在左右缘真变化时才算，避免每分钟刷新。
        # 无预警但展开七日时同样需要重排，不能只按 show_alerts 判断。
        _need_indent = bool(
            (getattr(self, "_alerts", None) and
             bool((self.cfg or {}).get("show_alerts", True))) or
            getattr(self, "expanded", False))
        if self.isVisible() and _need_indent:
            try:
                if (self._alert_time_indent_target() != getattr(
                        self, "_alert_time_bearing", None) or
                        self._top_ink_right() != getattr(
                            self, "_alert_top_right", None)):
                    self._apply_geometry()
            except Exception:
                pass
        # 每 10 分钟刷新一次天气数据
        t = time.time()
        if not hasattr(self, "_last_wx") or t - self._last_wx > 600:
            self._last_wx = t
            self._load_weather()

    @staticmethod
    def _hour_number(raw):
        """从腾讯 20261219030000 / Open-Meteo 2026-12-19T03:00 取小时数 0~23。"""
        s = str(raw or "")
        h = ""
        if "T" in s and len(s) >= 13:
            h = s[11:13]
        elif len(s) >= 10:
            h = s[8:10]
        return int(h) if h.isdigit() and 0 <= int(h) <= 23 else -1

    # 七日行中列的固定时段：早/午/晚，各取一个代表小时。
    # 不显示具体时刻（用户 0.2.95 定稿）：时段名一致，横向填满空白，
    # 体现当天天气变化趋势即可；浮光掠影窄卡只显示早/晚两段。
    SLOT_DEFS = (("早", 8), ("午", 14), ("晚", 20))
    SLOT_DEFS_NARROW = (("早", 8), ("晚", 20))

    def _day_slots(self, d, hours, day_date, style=None):
        """为某一天生成固定时段 [(时段名, 天气类型, 温度), ...]。

        后端给了未来 48 小时的 forecast_1h；按目标小时（8/14/20）取当天
        最接近的一条，避免每行显示不同具体时刻、看着像时间列。没有小时
        数据的日子（第 3~7 天）用当天日报的天气和温度兜底，保证每行都有
        时段、横向填满是「当天变化」而不是空白。
        """
        # 窄卡只显示早/晚两段：浮光掠影风格整卡比极致简约窄一截（大卡
        # 320px vs 463px），用户截图里浮光掠影红叉标出三段挤在日期/温度之间；
        # 极致简约小卡同样窄，也按两段。cfg 是配置唯一真实来源，size_mode
        # 在刷新时序里可能尚未同步，两者取其一即按窄卡处理。
        cfg = self.cfg or {}
        # 风格由调用方按当前配置显式传入（构造期 cfg 可能尚未就绪）。
        # 浮光掠影整卡更窄 → 只显示早/晚两段；极致简约大卡显示早/午/晚三段；
        # 任意风格的小卡都按两段处理，避免挤在日期/温度之间。
        key = style or self._style_key()
        narrow = (key != "minimal" or self.size_mode == "small" or
                  str(cfg.get("size", "")) == "small")
        defs = self.SLOT_DEFS_NARROW if narrow else self.SLOT_DEFS
        base_kind = self._wx_kind(d.get("code", 0), d.get("desc", ""))
        hi = float(d.get("max", 0) or 0)
        lo = float(d.get("min", 0) or 0)
        slots = []
        for name, target in defs:
            best = None
            best_diff = 99
            prefix = str(day_date or "").replace("-", "")[:8]
            for h in hours:
                if not isinstance(h, dict):
                    continue
                raw = str(h.get("time", ""))
                if prefix and raw[:8] != prefix and raw[:10].replace("-", "") != prefix:
                    continue
                hh = self._hour_number(raw)
                if hh < 0:
                    continue
                diff = abs(hh - target)
                if diff < best_diff:
                    best_diff, best = diff, h
            if best is not None and best_diff <= 4:
                kind = self._wx_kind(best.get("code", 0), best.get("desc", ""))
                raw_code = best.get("raw_code", "")
                desc = best.get("desc", "")
                temp = best.get("temp", 0)
            else:
                kind = base_kind
                raw_code = d.get("raw_code", "")
                desc = d.get("desc", "")
                # 早/晚偏凉、午间接近高温，用高低温插出「当天变化」的温度趋势。
                temp = lo + (hi - lo) * (0.35 if target == 8 else
                                         0.95 if target == 14 else 0.5)
            per = "night" if (target < 6 or target >= 18) else "day"
            slots.append((name, kind, temp, raw_code, desc, per))
        return slots

    def _wx_kind(self, code, desc=""):
        # 只按天气现象选图标，不按昼夜显示太阳/月亮；顶部与七日列表共用该映射。
        # 主源腾讯天气直接给中文天气名（desc），按名字判断最可靠；
        # desc 为空时（Open-Meteo 兜底）按 WMO code 映射。
        d = str(desc or "")
        if d:
            if "雪" in d:
                return "snow"
            if "雨" in d:
                return "rain"
            if "雾" in d or "霾" in d or "沙" in d:
                return "fog"
            if "阴" in d:
                return "cloud"
            if "多云" in d or "云" in d or "晴" in d:
                return "cloud"
            return "cloud"
        c = int(code or 0)
        # 无 desc 只可能是 Open-Meteo 兜底，按 WMO 码映射。
        # （腾讯主源始终带 desc，不会走到这里。）
        if c in (45, 48):
            return "fog"
        if c in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82):
            return "rain"
        if c in (71, 73, 75, 77, 85, 86):
            return "snow"
        if c in (95, 96, 99):
            return "rain"
        return "cloud"

    def _load_weather(self):
        try:
            self.snap = http_json("/weather") or {}
        except Exception:
            return
        cfg = self.cfg or {}
        code = self.snap.get("code", 0)
        days = self.snap.get("days") or []
        # 逐小时预报（腾讯 forecast_1h / Open-Meteo hourly），填七日展开区中列。
        hours = self.snap.get("hours") or []
        # 气象灾害预警（腾讯 alarm 源；无预警为空数组）。
        self._alerts = [a for a in (self.snap.get("alerts") or [])
                        if isinstance(a, dict)]
        # 预警常驻区：每次天气刷新都重建（预警数据/级别色/大小卡字号都可能变）。
        # 通常为空或 1~2 条，开销可忽略。
        self._rebuild_alert_rows()
        # 0.2.93 修复「切换卡片位置后预警正文末行被裁」：_rebuild_alert_rows 每次
        # 都新建 detail QLabel（wordWrap 的 sizeHint 用旧宽度缓存），而钉宽/钉高
        # 只在 _apply_geometry 里做。切换位置走 reload_cfg → _load_weather，若
        # alert_key/geo_key 恰好没变，末尾短路会跳过重排 → 新行未钉高、正文被裁。
        # 预警行重建后无条件重排一次（仅预警时触发，开销可忽略），彻底消除该竞态。
        if getattr(self, "_alerts", None):
            self._apply_geometry()
        # 三种卡片顶部图标统一跟随实时实况（observe），与腾讯天气网页的实时状态一致。
        # 0.2.94 曾改为跟随「今天」日报码，理由是「夜间月亮 vs 列表雨云」；但 _wx_kind
        # 早已不区分昼夜（只按天气现象选 cloud/rain/snow/fog），该冲突不再存在。
        # 实况与白天预报不同时（如实时下雨、今日预报多云），旧口径会让卡片停在日报
        # 天气、与网页实时图标不符；这里三种风格共用同一个 live_kind，杜绝口径漂移。
        live_desc = self.snap.get("desc", "")
        live_kind = self._wx_kind(code, live_desc)
        live_raw = self.snap.get("raw_code", "")
        self.wx_icon.set_kind(live_kind, live_raw, live_desc)
        self.lbl_temp.setText("%d°" % round(self.snap.get("temp", 0)))
        if days:
            hi, lo = days[0].get("max", 0), days[0].get("min", 0)
            self.lbl_range.setText("%d°/%d°" % (round(hi), round(lo)))
        else:
            self.lbl_range.setText("")
        # 新风格面板的天气行同步（图标/天气描述/温度/温度范围）。
        self.m3_icon.set_kind(live_kind, live_raw, live_desc)
        self._sync_alt_panels()
        self.g_icon.set_kind(live_kind, live_raw, live_desc)
        self._sync_almanac_panels()
        # 七天数据没变就别重建行。切大小卡/位置都要走 reload_cfg → _load_weather，
        # 反复 deleteLater + 新建 7 行是切换卡顿的来源之一。
        # 大小卡切换要重建行：窄卡只显示早/晚两段、宽卡早午晚三段，
        # 只按天气数据做 key 会沿用旧段数（切到浮光掠影小卡仍显示三段、
        # 与日期/温度挤在一起）。size 进 key 保证切卡即按新宽度重排。
        # 0.2.96：style 也必须进 key。极致简约大卡显示早/午/晚三段、浮光掠影
        # 只显示早/晚两段；只按 size 做 key 时，切风格但大小不变（如浮光掠影
        # 大卡→极致简约大卡）会沿用旧的两段，用户截图红框标出「午」是空白。
        row_key = json.dumps({"days": days, "hours": hours, "alerts": self._alerts,
                              "size": self.size_mode, "style": self._style_key()},
                             sort_keys=True, ensure_ascii=False)
        if row_key != getattr(self, "_row_key", None):
            self._row_key = row_key
            while self.week_lay.count():
                it = self.week_lay.takeAt(0)
                w = it.widget()
                if w:
                    # 同预警行：先隐藏，避免 deleteLater 销毁前与新建行叠绘。
                    w.hide()
                    w.deleteLater()
            self._rows = []
            week_cn = ["一", "二", "三", "四", "五", "六", "日"]
            today = date.today()
            for i, d in enumerate(days[:7]):
                lab = "今天" if i == 0 else ("明天" if i == 1 else "周" + week_cn[(today.weekday()+i) % 7])
                ds = str(d.get("date", ""))[5:].replace("-", "/")
                # 固定时段（早/午/晚）横向铺满中列；窄卡自动减为早/晚两段。
                slots = self._day_slots(d, hours, d.get("date", ""),
                                        (self.cfg or {}).get("style"))
                row = WeatherDayRow(
                    lab, ds, self._wx_kind(d.get("code", 0), d.get("desc", "")),
                    d.get("max", 0), d.get("min", 0),
                    lambda: self._open_tencent(), slots=slots,
                    small=(self.size_mode == "small" or
                           str(cfg.get("size", "")) == "small"),
                    raw_code=d.get("raw_code", ""),
                    desc=d.get("desc", ""), period="day")
                self.week_lay.addWidget(row)
                self._rows.append(row)
            # 0.2.98「同类型左对齐」：日期列与右侧高低温列取全周最大宽度钉住，
            # 各行的同类文本左边缘才会落在同一 x；时段格内部已左对齐，
            # 边界由这里固定的两列决定，不再随个别文字宽度漂移。
            if self._rows:
                dt_w = max(r.dt_label.sizeHint().width() for r in self._rows)
                temp_w = max(r.temp_label.sizeHint().width() for r in self._rows)
                right_w = max(r.right_widget.sizeHint().width() for r in self._rows)
                # 时段格同样按「同一时段」全周最大宽度钉宽：否则 8° 与 14°
                # 的字宽差会让早/午/晚各列起点逐行漂移。
                slot_count = max(len(r.hour_cells) for r in self._rows)
                slot_ws = []
                for idx in range(slot_count):
                    slot_ws.append(max(r.hour_cells[idx].sizeHint().width()
                                       for r in self._rows if len(r.hour_cells) > idx))
                for r in self._rows:
                    r.dt_label.setFixedWidth(dt_w)
                    r.temp_label.setFixedWidth(temp_w)
                    r.right_widget.setFixedWidth(right_w)
                    for idx, cell in enumerate(r.hour_cells):
                        cell.setFixedWidth(slot_ws[idx])
                    # 改完固定宽度必须重新激活行布局，否则子控件仍按上一轮
                    # 的可用高度（整块 week 的高度）排版，小卡会把列撑出卡片。
                    r.layout().activate()
        # 天气数据到达会改写右侧 m3_date（"日期 · 温度范围"，比只有日期时更宽）。
        # 此前仅 expanded 才重算几何 → 未展开时天气晚到会一直沿用窄卡片，
        # 日期文字溢出卡片右缘。只要右侧文本相对上次真的变了就重排；每 10 分钟
        # 刷新但数据未变时文本相同，跳过以免无谓 move 窗口。
        geo_key = (self.m3_date.text(), self.lbl_temp.text(),
                   self.g_date.text(), self.g_wx.text())
        # 预警出现/消失也要重排：大图要加/收预警行高度，小图要贴/收角标；
        # 天气文本没变时单靠 geo_key 会漏掉这一步。
        alert_key = tuple(
            (a.get("type_name", ""), a.get("level_name", ""), a.get("detail", ""))
            for a in self._alerts)
        if (self.expanded or geo_key != getattr(self, "_prev_geo_key", None)
                or alert_key != getattr(self, "_prev_alert_key", None)):
            self._apply_geometry()
        self._prev_geo_key = geo_key
        self._prev_alert_key = alert_key

    @staticmethod
    def _alert_color(level_code, level_name):
        """按预警级别返回 (前景, 背景)。腾讯 level_code：00红/01橙/02黄/03蓝；
        北京等源只给中文名时按名字兜底。无匹配按黄色。"""
        c = (level_code or "").strip()
        n = level_name or ""
        if c == "00" or "红色" in n:
            return ("#FFFFFF", "#C0392B")
        if c == "01" or "橙色" in n:
            return ("#FFFFFF", "#D35400")
        if c == "03" or "蓝色" in n:
            return ("#FFFFFF", "#2471A3")
        return ("#3A2A00", "#E8B400")  # 黄（含 c==02 / 橙色以下兜底）

    def _rebuild_alert_rows(self):
        """重建预警常驻区：类型·级别徽标 + 正文（两端对齐），大小卡都显示。

        0.2.93 用户定稿：预警不再靠点击展开，也不再有「小卡圆点角标」；
        只要后端给了预警，就直接在时间/天气行下方完整铺开，宽度跟随卡片
        内容宽度，正文按实际行数撑开卡片，保证信息不被裁。
        """
        for w in getattr(self, "_alert_rows", []):
            try:
                # 先 hide 再 deleteLater：deleteLater 要等事件循环才真正销毁，
                # 期间旧行仍作为子控件被绘制，和新行叠在一起看着像文字重叠。
                w.hide()
                self.alert_box.layout().removeWidget(w)
                w.deleteLater()
            except Exception:
                pass
        self._alert_rows = []
        alerts = getattr(self, "_alerts", []) or []
        if not alerts or not bool((self.cfg or {}).get("show_alerts", True)):
            self.alert_box.hide()
            return
        # 先把容器显示出来：新建的子 widget 只有在父容器 show 之后才会
        # isVisible()=True，QLayout.sizeHint() 会忽略尚未显示的行，
        # 这正是切风格后预警高度只剩 6px（上边距）的真正原因。
        self.alert_box.show()
        small = self.size_mode == "small"
        for a in alerts:
            level = a.get("level_name", "") or ""
            typ = a.get("type_name", "") or "气象预警"
            fg, bg = self._alert_color(a.get("level_code", ""), level)
            row = QWidget()
            row.setAttribute(Qt.WA_TranslucentBackground, True)
            box = QVBoxLayout(row)
            box.setContentsMargins(0, 0, 0, self.ALERT_GAP)
            # 胶囊与正文间距 = 预警区上间距（ALERT_GAP），两处呼吸一致更和谐。
            # 太紧会让胶囊底边看着压住正文首行。
            box.setSpacing(self.ALERT_GAP)
            # 徽标：级别色实底胶囊 + 深色前景字（截图的黄底黑字效果）。
            # 不带下拉箭头：预警详情已在胶囊下方常驻全量显示，箭头会误导用户
            # 以为可点开（用户实测反馈「下箭头没用，可以去掉」）。
            # 用自绘 AlertPill 而非 QSS：透明父 widget 上 QSS 实底在 deepin
            # X11 会溢出绘制、盖住正文（实测踩坑）。
            head = AlertPill("%s%s预警" % (typ, level), fg, bg,
                             12 if small else 14)
            # 0.2.97：点击胶囊跳中国天气网「全国预警监测」详情筛选页。
            # 胶囊颜色按级别自动变色（红/橙/黄/蓝），点击时无需再解释级别。
            head.setCursor(QCursor(Qt.PointingHandCursor))
            head.setToolTip("查看预警详情")
            head.mouseReleaseEvent = lambda e, al=a: self._open_alert_detail(al)
            # 预警正文用两端对齐自绘标签：每行左右缘严格落在上方文字与胶囊
            # 的左右缘，不再因 Windows 字体度量出现「不是短了就是超出了」。
            detail = AlertDetailLabel(a.get("detail", "") or "")
            # 预警正文统一白色 + 柔光描边（与天气文字一致），不用级别色，
            # 深色/浅色壁纸上都清晰，字号随大小卡缩放。
            WeatherOverlay._white(detail, 11 if small else 13)
            # 所有风格（含岁序迁流）的预警胶囊与正文统一左对齐。
            a_align = Qt.AlignLeft
            detail.setAlignment(a_align)
            # 胶囊按自身宽度左对齐；详情由 layout_lines 按可用宽度切行并
            # 两端对齐绘制，Expanding 只保证其布局矩形不依赖字体 sizeHint 宽度。
            detail.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            box.addWidget(head, 0, a_align)
            box.addWidget(detail, 0)
            self.alert_box.layout().addWidget(row)
            row.show()
            self._alert_rows.append(row)

    def _alert_box_height(self, content_w=None):
        """预警常驻区的实际高度（含上方间距），无预警为 0。

        0.2.93 踩坑：QLabel.setWordWrap(True) 的 sizeHint().height() 用的是
        「上一次布局宽度」而非当前内容宽度；刚把 alert_box 钉成内容宽后
        QVBoxLayout.activate() 不会重算 heightForWidth 缓存，卡片按矮高度算
        → 正文堆叠/底部被裁。现由 AlertDetailLabel.layout_lines() 按当前宽度
        显式切行并 setFixedHeight（与绘制同一套换行口径），行数与宽度一致。
        高度逐行取行布局的 sizeHint 再补外层边距/间距：alert_box 被
        setFixedHeight 后 QWidget.sizeHint() 返回旧固定高度，lay.sizeHint()
        也会随父高度压缩，只有行布局的 sizeHint 反映真实内容高度。
        content_w 传入当前卡片内容区宽度（三套几何各自算好后传入）。
        """
        if not getattr(self, "_alerts", None) or not self._alert_rows:
            return 0
        try:
            lay = self.alert_box.layout()
            cm = lay.contentsMargins()
            if content_w is not None:
                w = max(1, int(content_w) - cm.left() - cm.right())
                self.alert_box.setFixedWidth(max(1, int(content_w)))
                for row in self._alert_rows:
                    rl = row.layout()
                    rcm = rl.contentsMargins()
                    inner_w = max(1, w - rcm.left() - rcm.right())
                    for i in range(rl.count()):
                        itw = rl.itemAt(i).widget()
                        if isinstance(itw, AlertDetailLabel):
                            lines, fm = itw.layout_lines(
                                inner_w - itw.contentsMargins().left()
                                - itw.contentsMargins().right())
                            itw.setFixedHeight(int(math.ceil(
                                max(1, len(lines)) * fm.height())))
            # 关键：alert_box 上一轮已被 setFixedHeight(old_h)，QWidget.sizeHint()
            # 会直接返回这个固定高度（切到 minimal 后实测只剩 6px 上边距，
            # 胶囊/正文全不见了）。布局自己的 sizeHint 才反映真实内容高度。
            lay.invalidate()
            lay.activate()
            # 仍不能直接用 lay.sizeHint()：行 widget 被当前父高度压到 81px 时，
            # 布局 sizeHint 会跟着缩成 87（少 19px，正文末行被裁）。逐行取
            # 行布局的 sizeHint（100px）才是内容真实需要，再补外层边距/间距。
            total = cm.top() + cm.bottom()
            n = lay.count()
            for i in range(n):
                item = lay.itemAt(i)
                row_w = item.widget()
                if row_w is not None and row_w.layout() is not None:
                    h = row_w.layout().sizeHint().height()
                else:
                    h = item.sizeHint().height()
                total += h
                if i < n - 1:
                    total += lay.spacing()
            return int(math.ceil(total))
        except Exception:
            _write_exception("_alert_box_height")
            return 0

    def _weather_clicked(self):
        """点天气区域：大卡 toggle 七天预报（预警常驻区在其上方，不受影响）；
        小卡与极致简约仍跳腾讯天气页。七天只由再点天气关闭，不响应外部点击。"""
        if self.size_mode == "big":
            self._toggle_expand()
            return
        try:
            self._open_tencent()
        except Exception:
            _write_exception("_weather_clicked")

    def _toggle_expand(self):
        if self.size_mode == "small":
            return
        self.expanded = not self.expanded
        self.week.setVisible(self.expanded)
        self._apply_geometry()

    def _init_x11(self):
        """加载 libX11，准备全局鼠标位置/按键查询（只做一次）。Windows 下恒为 None。"""
        if IS_WIN:
            return None
        if self._x11 is not None:
            return self._x11
        try:
            lib = ctypes.CDLL("libX11.so.6")
            lib.XOpenDisplay.restype = ctypes.c_void_p
            lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
            lib.XDefaultRootWindow.restype = ctypes.c_ulong
            lib.XQueryPointer.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong,
                ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_uint)]
            # WM_STATE 读取用（_win_wm_state 内部会按需配置 XGetWindowProperty）。
            lib.XInternAtom.restype = ctypes.c_ulong
            lib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
            dpy = lib.XOpenDisplay(None)
            if not dpy:
                return None
            self._x11 = (lib, dpy, lib.XDefaultRootWindow(dpy))
        except Exception:
            self._x11 = False
        return self._x11

    def _win_wm_state(self):
        """读浮层自身的 WM_STATE（X11 ICCCM）。返回 1=Normal、3=Iconic、None=无属性。

        这是判断「窗口是否被 WM 最小化」的权威来源。关键实测：deepin/KWin
        在用户点「显示桌面」再点其它窗口后，会把本 Qt.Tool 浮层置为 Iconic，
        但此时 _NET_SHOWING_DESKTOP 已是 0、map_state 仍是 IsViewable（Qt 的
        isVisible() 也为 True）——所以基于显示桌面属性边沿或 isVisible() 的
        判断全都失效，只有直接读 WM_STATE 才能察觉。
        """
        x = self._init_x11()
        if not x:
            return None
        lib, dpy, _root = x
        try:
            if not getattr(lib, "_wmstate_ready", False):
                lib.XInternAtom.restype = ctypes.c_ulong
                lib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
                lib.XGetWindowProperty.argtypes = [
                    ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
                    ctypes.c_long, ctypes.c_long, ctypes.c_int, ctypes.c_ulong,
                    ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
                    ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
                    ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte))]
                lib.XGetWindowProperty.restype = ctypes.c_int
                lib.XFree.argtypes = [ctypes.c_void_p]
                lib._wmstate_atom = lib.XInternAtom(dpy, b"WM_STATE", 0)
                lib._wmstate_ready = True
            at = ctypes.c_ulong(); af = ctypes.c_int()
            ni = ctypes.c_ulong(); ba = ctypes.c_ulong()
            data = ctypes.POINTER(ctypes.c_ubyte)()
            r = lib.XGetWindowProperty(
                dpy, int(self.winId()), lib._wmstate_atom, 0, 2, 0, ctypes.c_ulong(0),
                ctypes.byref(at), ctypes.byref(af), ctypes.byref(ni),
                ctypes.byref(ba), ctypes.byref(data))
            if r != 0 or ni.value < 1 or not data:
                return None
            val = ctypes.cast(data, ctypes.POINTER(ctypes.c_ulong))[0]
            lib.XFree(data)
            return val
        except Exception:
            return None

    def _win_apply_desktop_zorder(self):
        """Windows：把天气浮层放在「桌面之上、普通应用窗口之下」。

        不能跨进程 SetParent 到 Explorer 的 Progman/WorkerW：Qt 的
        WA_TranslucentBackground 在 Windows 上是 WS_EX_LAYERED 分层窗口，
        跨进程挂成子窗口后 DWM 不再合成其内容，卡片整块透明（右上角只剩空白，
        实测 Progman 与 WorkerW 两种宿主都如此）。

        改为保持顶层窗口 + WS_EX_TOOLWINDOW|WS_EX_NOACTIVATE，再用 SetWindowPos
        把自己插到 Progman 之上：仍在桌面层之上（显示桌面时可见），而普通应用
        窗口位于其上方。每秒重发可对抗 Explorer 重排桌面层级。
        """
        if not IS_WIN:
            return False
        try:
            u32 = ctypes.windll.user32
            u32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
            u32.FindWindowW.restype = ctypes.c_void_p
            u32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
            u32.SetWindowLongPtrW.restype = ctypes.c_void_p
            u32.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
            u32.GetWindowLongPtrW.restype = ctypes.c_void_p
            u32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                         ctypes.c_int, ctypes.c_int,
                                         ctypes.c_int, ctypes.c_int, ctypes.c_uint]
            u32.SetWindowPos.restype = ctypes.c_bool

            progman = u32.FindWindowW("Progman", None)
            if not progman:
                return False
            hwnd = ctypes.c_void_p(int(self.winId()))
            GWL_EXSTYLE = -20
            WS_EX_TOOLWINDOW = 0x00000080
            WS_EX_APPWINDOW = 0x00040000
            WS_EX_NOACTIVATE = 0x08000000
            style = int(u32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE) or 0)
            new_style = (style & ~WS_EX_APPWINDOW) | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
            if new_style != style:
                u32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, ctypes.c_void_p(new_style))
            # SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER
            ok = u32.SetWindowPos(hwnd, ctypes.c_void_p(progman),
                                  0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0040)
            if ok:
                self._workerw_done = True
                return True
        except Exception:
            _write_exception("_win_apply_desktop_zorder")
        return False

    def _set_below(self, on):
        """用 EWMH ClientMessage 给浮层加/去 _NET_WM_STATE_BELOW。

        关键实测：hide()+show() 强制重新 map 后，KWin 不会重建 BELOW 状态，
        浮层就从「应用之下」变成「应用之上」盖住窗口。Qt 的 setWindowFlags
        重设也无效；只有直接发 EWMH ClientMessage（等价于 wmctrl -b add,below）
        才能可靠恢复。on=True 加 BELOW，on=False 去 BELOW。
        Windows 下改为把顶层窗口插到 Progman 之上（详见 _win_apply_desktop_zorder）。
        """
        if IS_WIN:
            self._win_apply_desktop_zorder()
            return
        x = self._init_x11()
        if not x:
            return
        lib, dpy, root = x
        try:
            if not getattr(lib, "_below_ready", False):
                lib.XSendEvent.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int,
                                           ctypes.c_long, ctypes.c_void_p]
                lib.XFlush.argtypes = [ctypes.c_void_p]
                lib.XInternAtom.restype = ctypes.c_ulong
                lib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
                lib._below_ready = True

            class _ClientMsg(ctypes.Structure):
                _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong),
                            ("send_event", ctypes.c_int), ("display", ctypes.c_void_p),
                            ("window", ctypes.c_ulong), ("message_type", ctypes.c_ulong),
                            ("format", ctypes.c_int), ("data", ctypes.c_long * 5)]

            act = lib.XInternAtom(dpy, b"_NET_WM_STATE", 0)
            prop = lib.XInternAtom(dpy, b"_NET_WM_STATE_BELOW", 0)
            msg = _ClientMsg(33, 0, 1, dpy, int(self.winId()), act, 32,
                             (ctypes.c_long * 5)(1 if on else 0, prop, 0, 0, 0))
            # SubstructureRedirect|SubstructureNotify = 0x400000|0x200000
            lib.XSendEvent(dpy, root, 0, 0x600000,
                           ctypes.cast(ctypes.byref(msg), ctypes.c_void_p))
            lib.XFlush(dpy)
        except Exception:
            pass

    def _guard_show_desktop_click(self):
        """显示桌面后天气卡片恢复守护（0.2.65 根治，直读 WM_STATE）。

        历史失效原因：0.2.63/0.2.64 都基于「点其它窗口 → 退出显示桌面」的
        按键/_NET_SHOWING_DESKTOP 边沿去 reload_cfg/show。实测 deepin/KWin
        的真实行为是：点显示桌面后再点其它窗口，浮层被置 WM_STATE=Iconic
        （最小化），而 _NET_SHOWING_DESKTOP 已经是 0、map_state=IsViewable、
        Qt.isVisible() 仍为 True。于是边沿早过、isVisible 兜底察觉不到，
        reload_cfg 里的 show() 因 Qt 认为已 visible 是空操作 —— 卡片再也回不来，
        只能重开开关（hide+show 强制重新 map）。

        根治：每秒直读浮层 WM_STATE，只要「处于 Iconic 且配置 enabled」，
        就 hide()+show() 强制重新 map，随后重发 EWMH BELOW 恢复「应用之下」
        层级（0.2.66：KWin 在重新 map 时会丢 BELOW，否则卡片盖住应用）。
        已实测连续 3 次稳定恢复。Windows 下 WorkerW 子窗口不会被显示桌面最小化，
        无需此守护。
        """
        if IS_WIN:
            # 每秒重发「桌面之上、应用之下」的 Z 序，对抗 Explorer 桌面层重排。
            self._win_apply_desktop_zorder()
            return
        # 配置关闭时不去打扰（用户主动隐藏，尊重设置）。
        try:
            cfg = self._read_weather_cfg_file()
            if cfg is not None and not bool(cfg.get("enabled", True)):
                return
        except Exception:
            pass
        try:
            if self._win_wm_state() == 3:  # IconicState = 被 WM 最小化
                self.hide()
                self.show()
                # 0.2.66：hide()+show() 重新 map 后 KWin 会丢掉 BELOW 状态，
                # 浮层从「应用之下」变成盖住应用。延迟重发 EWMH BELOW 恢复层级。
                QTimer.singleShot(80, lambda: self._set_below(True))
        except Exception:
            pass

    def _open_alert_detail(self, alert=None):
        """点击预警胶囊：打开国家应急广播（cneb.gov.cn）当前城市的预警页。

        该站搜索页 `?keyword=城市` 会列出该城市发布的预警信息（含详情链接），
        比全国列表更贴合当前定位。腾讯 alarm 数据没有逐条详情 URL，因此用
        城市名站内搜索作为「对应城市的预警页面」。无城市时退到预警信息栏目。
        """
        cfg = getattr(self, "cfg", {}) or {}
        snap = getattr(self, "snap", {}) or {}
        city = str(snap.get("city") or cfg.get("city") or "").strip()
        if city:
            url = ("https://www.cneb.gov.cn/tyl/search/?keyword="
                   + quote(city, safe=""))
        else:
            url = "https://www.cneb.gov.cn/yjxx/"
        try:
            QDesktopServices.openUrl(QUrl(url))
        except Exception:
            _write_exception("_open_alert_detail")

    def _open_tencent(self):
        """点七日天气任意一行：打开当前定位城市的腾讯天气网页。

        腾讯天气官网脚本读 URL 的 province/city/district 参数定位城市
        （https://tianqi.qq.com/?province=广东&city=东莞&district=），
        不需要额外城市 ID；城市优先取实时天气快照，兜底取天气配置。
        """
        cfg = getattr(self, "cfg", {}) or {}
        snap = getattr(self, "snap", {}) or {}
        admin = str(snap.get("admin") or cfg.get("admin") or "").strip()
        city = str(snap.get("city") or cfg.get("city") or "").strip()
        if not city:
            # 没有配置城市时让腾讯天气自己按 IP 定位，仍落在腾讯天气页。
            QDesktopServices.openUrl(QUrl("https://tianqi.qq.com/"))
            return
        if not admin:
            admin = city
        url = ("https://tianqi.qq.com/?province=%s&city=%s&district="
               % (quote(admin, safe=""), quote(city, safe="")))
        QDesktopServices.openUrl(QUrl(url))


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


# 0.2.99「关于」板块：版本号单一来源为 Cargo.toml；这里是 HTTP 不可用时的兜底，
# gallery.rs 有断言锁定该常量与 Cargo.toml 版本一致，避免升版本漏改。
APP_VERSION = "0.3.3"


class SettingsAbout(QWidget):
    """功能设置「关于」板块：软件自身信息 + 可点击的项目主页/源码仓库链接。"""

    def __init__(self, version, c, parent=None):
        super().__init__(parent)
        self._ver = version or APP_VERSION
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 7, 10, 8)
        lay.setSpacing(3)
        self.lab_title = QLabel("轻格壁纸 LitheScape")
        self.lab_title.setObjectName("settitle")
        self.lab_body = QLabel()
        self.lab_body.setTextFormat(Qt.RichText)
        self.lab_body.setWordWrap(True)
        # 只走 linkActivated 回调统一打开：若同时开 setOpenExternalLinks(True)，
        # Qt 会自动开一次浏览器、回调再开一次，重复启动。
        self.lab_body.linkActivated.connect(self._on_link)
        lay.addWidget(self.lab_title)
        lay.addWidget(self.lab_body)
        self.apply_colors(c)

    def _body_html(self, accent):
        """富文本链接样式必须内联：QSS 的 `QLabel a` 选择器不作用于富文本文档，
        链接会退回默认蓝色带下划线。这里把当前主题强调色写进内联 style，
        切主题色时 apply_colors 重新生成，链接颜色始终跟随主题颜色、且无下划线。"""
        link = "style=\"color:%s; text-decoration:none;\" " % accent
        return (
            "版本：v%s<br>"
            "版权 © 2026 LitheSoft<br>"
            "作者：LEARCAT<br>"
            "项目主页：<a href=\"https://www.lithesoft.com/\" %s>"
            "https://www.lithesoft.com/</a><br>"
            "源码仓库：<br>"
            "&nbsp;&nbsp;Gitee：<a href=\"https://gitee.com/learcat/lithescape\" %s>"
            "gitee.com/learcat/lithescape</a><br>"
            "&nbsp;&nbsp;GitHub：<a href=\"https://github.com/learcat/lithescape\" %s>"
            "github.com/learcat/lithescape</a><br>"
            "许可证：GPL-3.0-or-later<br>"
            "天气图标署名：<a href=\"credits://weather-icons\" %s>"
            "Meteocons / 和风天气 / Weather Icons</a><br>"
            "本程序基于 Rust、Qt 开发。<br>"
            "开源免费，欢迎自由使用、学习与分发。<br>"
            "本软件不提供任何担保，使用风险由使用者自行承担。" %
            (self._ver, link, link, link, link))

    def set_icon(self, name):
        # 关于卡片通栏，不占图标位（分组循环统一调用）。
        pass

    def _on_link(self, url):
        if str(url).startswith("credits://"):
            self._show_credits()
            return
        try:
            QDesktopServices.openUrl(QUrl(url))
        except Exception:
            _write_exception("_on_link")

    def _show_credits(self):
        """直接展开全文的署名与许可弹窗（与 deb 内文档同源，无需点 Show Details）。"""
        text = ""
        candidates = ["/usr/share/doc/lithescape/weather-icon-credits.txt",
                      os.path.join(_WX_PACK_SRC_DIR, "CREDITS.txt")]
        if IS_WIN:
            # Windows 安装包把署名放到 {app}\CREDITS-weather-icons.txt
            candidates.insert(0, os.path.join(_APP_DIR, "CREDITS-weather-icons.txt"))
            candidates.append(os.path.join(_WX_PACK_DIR, "CREDITS.txt"))
        for p in candidates:
            try:
                if os.path.isfile(p):
                    with open(p, "r", encoding="utf-8") as f:
                        text = f.read()
                    break
            except Exception:
                pass
        if not text:
            text = "未找到天气图标署名文件（CREDITS.txt）。"

        c = getattr(self, "c", LIGHT)
        dlg = QDialog(self)
        dlg.setWindowTitle("天气图标署名与许可")
        dlg.setStyleSheet("""
            QDialog { background:%(bg)s; color:%(text)s; }
            QLabel#credits_title { color:%(text)s; font-size:14px; font-weight:600; }
            QTextEdit#credits_body {
                background:%(surface)s; color:%(text)s;
                border:1px solid %(border)s; border-radius:8px; padding:10px;
            }
            QPushButton#credits_close {
                background:%(btn)s; color:%(text)s;
                border:1px solid %(border)s; border-radius:6px;
                padding:6px 24px; font-size:12px;
            }
            QPushButton#credits_close:hover { background:%(btn_hover)s; }
        """ % c)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)
        title = QLabel("天气图标署名与许可说明", dlg)
        title.setObjectName("credits_title")
        lay.addWidget(title)

        view = QTextEdit(dlg)
        view.setObjectName("credits_body")
        view.setReadOnly(True)
        view.setLineWrapMode(QTextEdit.NoWrap)
        view.setPlainText(text)
        f = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        f.setPointSize(10)
        view.setFont(f)
        lay.addWidget(view, 1)

        row = QHBoxLayout()
        row.addStretch(1)
        close_btn = QPushButton("关闭", dlg)
        close_btn.setObjectName("credits_close")
        close_btn.clicked.connect(dlg.accept)
        row.addWidget(close_btn)
        lay.addLayout(row)

        scr = QApplication.primaryScreen().availableGeometry()
        dlg.resize(min(900, max(680, int(scr.width() * 0.58))),
                   min(700, max(500, int(scr.height() * 0.72))))
        dlg.exec_()

    def apply_colors(self, c):
        self.setStyleSheet(
            "QLabel#settitle { color:%s; background:transparent; "
            "font-size:12px; font-weight:600; }" % c["text"])
        # 正文走 QSS；链接颜色/下划线必须写进 HTML 内联 style（见 _body_html）。
        self.lab_body.setStyleSheet(
            "QLabel { color:%s; background:transparent; font-size:11px; "
            "line-height:130%%; }" % c["text"])
        self.lab_body.setText(self._body_html(c["accent"]))


class SettingsSection(QLabel):
    """功能设置分组标题（0.2.81 设计稿）：小号次要文字，上下留白，无边框。"""

    def __init__(self, title, c, parent=None):
        super().__init__(title, parent)
        self.setObjectName("setsection")
        # 分组标题控件 16px：配合标题前 2px 留白，文字墨迹位置不变，
        # 但下方第一行整体上提 4px，与设计稿的行位置对齐。
        self.setFixedHeight(16)
        self.apply_colors(c)

    def apply_colors(self, c):
        self.setStyleSheet(
            "QLabel#setsection { color:%s; background:transparent; "
            "font-size:11px; font-weight:600; padding-left:4px; }" % c["muted"])


class SettingsToggle(QWidget):
    """功能设置里的开关行：标题 + 副标题 + 右侧拨动开关。"""
    toggled = pyqtSignal(bool)

    def __init__(self, title, subtitle, on, c, parent=None):
        super().__init__(parent)
        # 0.2.81 设计稿：设置行单行（标签 + 右侧开关），副标题隐藏，行高压到 40px。
        # 用户要求所有设置卡等高且更饱满：统一 38px（此前 34px 偏扁、40px 偏稀）。
        self.setFixedHeight(36)
        self.on = bool(on)
        self.c = c
        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(6)
        self.icon_lab = QLabel(self)
        self.icon_lab.setFixedSize(16, 16)
        self.icon_lab.hide()
        lay.addWidget(self.icon_lab)
        left = QVBoxLayout()
        left.setSpacing(1)
        self.lab_title = QLabel(title)
        self.lab_title.setObjectName("settitle")
        self.lab_sub = QLabel(subtitle)
        self.lab_sub.setObjectName("setsub")
        self.lab_sub.hide()  # 设计稿单行密度：副标题不占行
        left.addWidget(self.lab_title)
        left.addWidget(self.lab_sub)
        self.sw = SwitchWidget(self.on, 22, self)
        self.sw.clicked.connect(self._click)
        lay.addLayout(left, 1)
        lay.addWidget(self.sw)
        self.setCursor(QCursor(Qt.PointingHandCursor))

    def set_icon(self, name):
        self._icon_name = name
        refresh_row_icon(self)

    def _click(self):
        self.on = not self.on
        self.sw.set_on(self.on)
        self.toggled.emit(self.on)

    def set_on(self, on):
        self.on = bool(on)
        self.sw.set_on(self.on)

    def apply_colors(self, c):
        self.c = c
        apply_row_labels(self, c)
        self.sw.set_colors(c)
        refresh_row_icon(self)
        self.update()


class SwitchWidget(QWidget):
    """拨动开关：胶囊高度参考设置行左侧图标高度（16px），不再扁成 12px。"""
    clicked = pyqtSignal()

    def __init__(self, on, size, parent=None):
        super().__init__(parent)
        self.on = bool(on)
        self.w = 34
        # 用户要求胶囊不要太扁、参考卡片图标高度：设置行图标为 16px，
        # 胶囊控件回到 16px 高（12px 过扁）。
        self.setFixedSize(self.w, 16)
        self.c = LIGHT
        self.setCursor(QCursor(Qt.PointingHandCursor))

    def set_colors(self, c):
        self.c = c
        self.update()

    def set_on(self, on):
        self.on = bool(on)
        self.update()

    def mouseReleaseEvent(self, e):
        self.clicked.emit()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        accent = QColor(self.c["accent"])
        track = accent if self.on else QColor(self.c["border"])
        p.setPen(Qt.NoPen)
        p.setBrush(track)
        # 胶囊画满 16px 控件，与设置行左侧 16px 图标同高（此前 12px 太扁）。
        p.drawRoundedRect(QRectF(0.5, 0.5, self.w - 1, 15), 7.5, 7.5)
        p.setBrush(QColor("#ffffff"))
        # 滑块 11px，上下各留 2px；中心与轨道对齐：on 中心 23、off 中心 10。
        x = self.w - 16 if self.on else 4
        p.drawEllipse(QRectF(x, 2.5, 11, 11))
        p.end()


class ValueArrowButton(QPushButton):
    """设置行的「值 ›」按钮：文字与箭头自绘，贴右且垂直居中。

    与 RoundedCombo 共用 paint_value_with_arrow，避免 QStyle 在 deepin 下
    绘制期内缩导致的值不贴右、箭头偏低（0.2.89 反复返工的根源）。
    """

    def __init__(self, c, parent=None):
        super().__init__(parent)
        self._c = c
        self._value_text = ""

    def set_value_text(self, text, font=None):
        old = self.geometry()
        self._value_text = text or ""
        self.setText("")  # 不让 QStyle 画文字，全部交给 paintEvent
        fm = QFontMetricsF(font or self.font())
        w = int(fm.width(self._value_text)) + 6 + 3 + 2 + 8
        self.setFixedSize(max(40, w), 26)
        # 值变短时按钮会缩窄，旧文字落在按钮新范围之外；透明背景不会
        # 触发父卡重绘那块区域，旧字就留下来变成重影。显式把新旧区域都刷掉。
        parent = self.parentWidget()
        if parent is not None and old != self.geometry():
            parent.update(old.united(self.geometry()).adjusted(-2, -2, 2, 2))

    def paintEvent(self, e):
        c = getattr(self.window(), "c", getattr(self, "_c", {}))
        if not isinstance(c, dict):
            c = {}
        # 右侧值与设计稿一致用次要灰（FreeType 下 Windows 也清晰）
        default_val = "muted"
        color = c.get("accent", "#308CC6") if self.underMouse() else c.get(default_val, "#707070")
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        # QSS 里 segvalue 是 background:transparent，Qt 重绘前不会擦掉旧像素；
        # 值一改就出现两层字/箭头重影。先铺卡片底色，再画新值。
        # 此按钮只在设置白卡内使用，surface 与卡片底色完全一致，看不出色块。
        p.fillRect(self.rect(), QColor(c.get("surface", "#ffffff")))
        paint_value_with_arrow(p, self.rect(), self._value_text, self.font(), color,
                               arrow_color=color, arrow_gap=6, arrow_size=5,
                               right_pad=2)
        p.end()


class SettingsSegment(QWidget):
    """两段选择行：标题 + 两个分段按钮（如大图/小图）。"""
    changed = pyqtSignal(str)

    def __init__(self, title, subtitle, options, current, c, parent=None):
        super().__init__(parent)
        # 用户要求所有设置卡等高且更饱满：统一 38px（此前 34px 偏扁、40px 偏稀）。
        self.setFixedHeight(36)
        self.c = c
        self.value = current
        self.options = options
        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(6)
        self.icon_lab = QLabel(self)
        self.icon_lab.setFixedSize(16, 16)
        self.icon_lab.hide()
        lay.addWidget(self.icon_lab)
        left = QVBoxLayout()
        left.setSpacing(1)
        self.lab_title = QLabel(title)
        self.lab_title.setObjectName("settitle")
        self.lab_sub = QLabel(subtitle)
        self.lab_sub.setObjectName("setsub")
        self.lab_sub.hide()
        left.addWidget(self.lab_title)
        left.addWidget(self.lab_sub)
        lay.insertLayout(1, left, 1)
        # 0.2.81 设计稿：右侧统一「值文字 + › 箭头」，点击弹出选项菜单，
        # 与其它下拉行视觉一致；交互仍是一键选择，回调接口（value/changed）不变。
        self.options = options
        self.value_btn = ValueArrowButton(c)
        self.value_btn.setObjectName("segvalue")
        # 「值 ›」作为整体贴右：按钮宽度只包住文字+箭头，放在行末即贴右。
        # 之前固定 110px + QSS text-align:right 在 deepin 下不生效，
        # 反而让文字停在按钮左侧、箭头孤零零靠右，中间空一大块。
        self.value_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.value_btn.setCursor(QCursor(Qt.PointingHandCursor))
        self.value_btn.clicked.connect(self._show_menu)
        lay.addWidget(self.value_btn)
        self._sync_value_btn()
        self.apply_colors(c)

    def set_icon(self, name):
        self._icon_name = name
        refresh_row_icon(self)

    def _sync_value_btn(self):
        text = next((t for v, t in self.options if v == self.value), "")
        self.value_btn.set_value_text(text)

    def _show_menu(self):
        """设置行下拉：统一复用圆角自绘弹层，不再用原生 QMenu。

        deepin 下 QMenu 是方角白块，且 exec_() 的模态循环常把本次点击的
        release 当成「点菜单外」，表现为一点就关、根本选不到项。
        """
        c = getattr(self.window(), "c", self.c)
        if getattr(self, "_popup", None) is None:
            self._popup = CityListPopup(c)
            self._popup.set_owner(self.value_btn)
            # 卡片大小/位置、壁纸仓库、更换方式等分段下拉也支持弹层内滚轮。
            self._popup.wheel_select = self._popup.wheel_pick
            self._popup.itemClicked.connect(self._on_pick)
        self._popup.setColors(c)
        self._popup.clear()
        for val, text in self.options:
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, val)
            self._popup.addItem(item)
        cur = next((i for i, (v, _) in enumerate(self.options) if v == self.value), 0)
        self._popup.setCurrentRow(cur)
        row_h = max([self._popup.inner.sizeHintForRow(i) for i in range(len(self.options))]
                    + [26])
        self._popup.setFixedSize(max(self.value_btn.width(), 96),
                                 row_h * len(self.options) + 10)
        pos = self.value_btn.mapToGlobal(QPoint(0, self.height() + 3))
        x = _clamp_popup_x(pos.x(), self._popup.width(), self)
        screen = QApplication.desktop().availableGeometry(self)
        margin = 6
        y = pos.y()
        if y + self._popup.height() > screen.bottom() - margin:
            y = self.value_btn.mapToGlobal(QPoint(0, 0)).y() - self._popup.height() - 3
        self._popup.move(x, max(screen.top() + margin, y))
        if self._popup.isVisible():
            self._popup.hide()
        else:
            self._popup.raise_()
            self._popup.show()

    def _on_pick(self, item):
        if not getattr(self._popup, "_wheeling", False):
            self._popup.hide()
        val = item.data(Qt.UserRole)
        self._pick(val, item.text())

    def hideEvent(self, e):
        # 切页/隐藏设置区时不留悬浮弹层。
        p = getattr(self, "_popup", None)
        if p is not None:
            try:
                p.hide()
            except RuntimeError:
                # 顶层弹层可能已被 Qt 回收；隐藏宿主时不能再碰它。
                self._popup = None
        super().hideEvent(e)

    def _pick(self, val, text=None):
        self.value = val
        self._sync_value_btn()
        self.changed.emit(val)

    def set_value(self, val):
        """静默同步选中项，不触发 changed（切换风格后回显用）。"""
        self.value = val
        self._sync_value_btn()

    def apply_colors(self, c):
        self.c = c
        apply_row_labels(self, c)
        val_color = c["muted"]
        self.value_btn.setStyleSheet(
            "QPushButton#segvalue { background:transparent; border:0; "
            "color:%s; font-size:12px; padding:4px 2px; text-align:right; }"
            "QPushButton#segvalue:hover { color:%s; }" % (val_color, c["accent"]))
        # QSS 字体生效后按最终字号重算按钮宽度，避免首帧量小了裁字。
        self.value_btn.set_value_text(self.value_btn._value_text)
        refresh_row_icon(self)
        p = getattr(self, "_popup", None)
        if p is not None:
            p.setColors(c)


class CityListPopup(QWidget):
    """城市候选弹层：自绘圆角背景的透明顶层窗口。

    deepin/KWin 对 Qt.Popup 窗口会画方角阴影，setMask 也偶有残留（实测
    四角出现矩形白块）。改用普通 QWidget + WA_TranslucentBackground +
    paintEvent 自绘圆角，四角完全透明，不依赖系统阴影/遮罩行为。
    """

    def __init__(self, c):
        super().__init__()
        self._c = c
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        # 全局事件过滤：点击/滚轮落在弹层和宿主控件之外就自动收起。
        # Qt.Popup 原生就有这个行为；自绘的普通 QWidget 必须自己补上，
        # 否则城市候选和时间字号列表会一直悬浮在界面上。
        self.owner = None
        # 通用滚轮选择回调：设置页所有下拉共用自绘弹层，没有 on_wheel 的
        # 风格/位置/更换频率等行也必须在弹层内滚轮切换并立即生效；城市搜索
        # 候选保留 None，交给 QListWidget 原生滚动。
        self.wheel_select = None
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
        # 170px 能完整显示「东莞 · 广东」这类名称+行政区；132px 容纳 3 行候选。
        self.setFixedSize(170, 132)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(0)
        self.inner = QListWidget()
        self.inner.setObjectName("citylist")
        lay.addWidget(self.inner)
        # 代理 CitySetting 用到的 QListWidget 接口，保持调用点不变。
        self.itemClicked = self.inner.itemClicked
        self.addItem = self.inner.addItem
        self.clear = self.inner.clear
        self.currentRow = self.inner.currentRow
        # 时间下拉展开时要按当前选项高亮列表行；此前漏代理 setCurrentRow，
        # 一点「30分钟」就抛 AttributeError，Qt 进程随之退出（表现为软件重启）。
        self.setCurrentRow = self.inner.setCurrentRow

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        path = QPainterPath()
        r = self._c.get("radius_popup", 10)
        path.addRoundedRect(QRectF(1, 1, self.width() - 2, self.height() - 2), r, r)
        p.fillPath(path, QBrush(QColor(self._c["surface"])))
        p.setPen(QPen(QColor(self._c["border"]), 1))
        p.drawPath(path)
        p.end()

    def setColors(self, c):
        """只设置内部列表的文字/hover；背景保持透明，避免盖住自绘圆角。"""
        self._c = c
        self.inner.setStyleSheet(
            "QListWidget#citylist { background:transparent; border:0; outline:0; "
            "color:%s; font-size:12px; }"
            "QListWidget#citylist::item { padding:5px 8px; border-radius:6px; }"
            "QListWidget#citylist::item:hover { background:%s; }"
            # 0.2.78：自绘弹层此前没设选中态，deepin 浅色主题下选中项文字
            # 继承系统高亮变白、背景却是弹层白底，卡片风格当前项几乎看不见。
            # 显式给选中项 accent 蓝底白字，与原生下拉一致。
            "QListWidget#citylist::item:selected { background:%s; color:#ffffff; }" %
            (c["text"], c["btn"], c["accent"]))
        self.update()

    def set_owner(self, w):
        """宿主控件：点它本身不收起（交给它自己的 toggle 逻辑），点别处收起。"""
        self.owner = w

    def wheel_pick(self, delta):
        """没有专用 on_wheel 的设置行共用：弹层内滚轮切换并确认高亮项。

        SettingsSegment（卡片大小/位置/壁纸仓库等）和风格、更换频率等下拉
        没有自定义滚轮方向，上滚到上一项、下滚到下一项即可。发 itemClicked
        让宿主既更新显示值又走 changed 回调，行为与鼠标点选完全一致。
        """
        if not delta or self.inner.count() <= 1:
            return
        step = -1 if delta > 0 else 1
        row = self.inner.currentRow()
        if row < 0:
            row = 0 if step > 0 else self.inner.count() - 1
        target = max(0, min(self.inner.count() - 1, row + step))
        if target == row:
            return
        item = self.inner.item(target)
        if item is None:
            return
        self.inner.setCurrentRow(target)
        self.inner.scrollToItem(item)
        # 标记「本次确认来自滚轮」：宿主仍更新值/发 changed，但不收起弹层，
        # 这样用户可以连续滚动选择（鼠标点选时照常收起）。
        self._wheeling = True
        try:
            self.inner.itemClicked.emit(item)
        finally:
            self._wheeling = False

    def eventFilter(self, obj, e):
        if not self.isVisible():
            return False
        t = e.type()
        if t == QEvent.Wheel:
            # 0.2.93 滚轮选择：弹层展开、鼠标在列表内时，滚轮切换选中项并
            # 同步高亮行（此前只切 combo index、高亮不动，看着像滚轮没用）。
            # 落在弹层显示框/列表外的滚轮不切值，避免面板滚动时误改选项。
            owner = getattr(self, "owner", None)
            if _is_popup_self(self, obj):
                delta = e.angleDelta().y()
                if delta == 0:
                    try:
                        delta = -e.pixelDelta().y()
                    except Exception:
                        delta = 0
                cb = getattr(owner, "on_wheel", None) if owner is not None else None
                if cb is not None:
                    try:
                        cb(delta)
                    except Exception:
                        pass
                    # 高亮跟随 combo 当前 index，并滚动到可见。
                    try:
                        idx = owner.currentIndex()
                        self.inner.setCurrentRow(idx)
                        self.inner.scrollToItem(self.inner.item(idx))
                    except Exception:
                        pass
                    return True  # 已消费，阻止 QListWidget 自己滚动
                # 0.2.94：其它设置下拉（壁纸仓库/更换方式/卡片大小/位置/风格/
                # 主题色/界面模式/更换频率）没有 on_wheel，但同样要支持在弹层
                # 内滚轮选择，不能只是滚列表或误改面板。
                picker = getattr(self, "wheel_select", None)
                if picker is not None:
                    try:
                        picker(delta)
                    except Exception:
                        _write_exception("CityListPopup.wheel_pick")
                    return True
                return False  # 城市候选列表：交回 QListWidget 自己滚
            if owner is not None and _is_popup_self(owner, obj):
                return False
            self.hide()
        elif t == QEvent.MouseButtonPress:
            # 只在「按下」时判断点外面；早期版本连 release 一起判断，X11 下
            # 列表项 press 在弹层内、release 偶发落到别的窗口，导致一点就关。
            # 弹层内部（含 QListWidget viewport）与宿主控件本身都不拦截。
            # deepin/X11 下事件目标有时是本地 QWindow 而非 QWidget，
            # 只靠 isAncestorOf 会误判成外部点击，必须把 windowHandle 算进来。
            if _is_popup_self(self, obj):
                return False
            owner = getattr(self, "owner", None)
            if owner is not None and _is_popup_self(owner, obj):
                return False
            self.hide()
        elif t == getattr(QEvent, "ApplicationDeactivate", -1):
            # 点桌面或其它程序时 Qt 应用收不到鼠标事件，靠应用失活兜底收起；
            # 但光标还停在弹层里说明只是 WM 瞬时状态，不要误关。
            if not _is_popup_self(self, obj) and not self.rect().adjusted(
                    -8, -8, 8, 8).contains(self.mapFromGlobal(QCursor.pos())):
                self.hide()
        return False


class _NoPaintLineEdit(QLineEdit):
    """只保存当前文本供 QComboBox 逻辑用，不自己画任何东西。

    0.2.89 实测：给 lineEdit 设 `color:transparent` 会被外层
    `QComboBox#setcombo QLineEdit { color:... }` 样式覆盖，原生文字照画，
    和 paint_value_with_arrow 的自绘文字叠成「两个字」。直接空 paintEvent
    最彻底，控件背景由父 combo 的不透明 QSS 绘制。
    """

    def paintEvent(self, e):
        pass


class RoundedCombo(QComboBox):
    """时间下拉：复用 CityListPopup 自绘圆角弹层替代 QComboBox 原生 Qt.Popup 下拉。

    deepin/KWin 给原生 Qt.Popup 下拉画方角白块，QSS 的 border-radius 盖不住
    （与城市搜索弹窗此前遇到的问题一致）。显示框仍走 QSS、对外保持 QComboBox
    接口不变，只把「展开选项」换成自绘圆角的 CityListPopup。
    """

    def __init__(self, c, parent=None):
        super().__init__(parent)
        self._c = c
        # 显示框当前值要贴右：QSS text-align 与 itemDelegate 都只管弹层项，
        # 对 QComboBox 自身显示无效。改为只读右对齐的 QLineEdit 显示，
        # 外观仍由 QSS 控制成扁平文本，宽度 110px 与点击弹层行为不变。
        self.setEditable(True)
        # 0.2.89 根治文字重复：原生 lineEdit 不允许绘制（透明色会被外层 QSS 覆盖），
        # 只保留它存 currentText 供逻辑使用；显示值全由 paintEvent 自绘。
        _le = _NoPaintLineEdit(self)
        self.setLineEdit(_le)
        _le.setReadOnly(True)
        _le.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        _le.setFocusPolicy(Qt.NoFocus)
        _le.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        # 兼容旧标记；真正的保证是 _NoPaintLineEdit.paintEvent 不画任何东西。
        _le.setStyleSheet("QLineEdit { color:transparent; }")
        self._popup = CityListPopup(c)
        self._popup.set_owner(self)
        # 风格/主题色/界面模式/更换频率等下拉没有专用 on_wheel，
        # 弹层内滚轮走通用 wheel_pick；字体/字号/位置仍由 on_wheel 接管。
        self._popup.wheel_select = self._popup.wheel_pick
        self._popup.itemClicked.connect(self._on_pick)

    def fit_value_width(self, pad=30):
        """把控件宽度收成「当前值 ›」的实际像素宽，使值紧凑贴右。

        参考 SettingsSegment 的 value_btn：按钮宽度自适应文字，放在行末即贴右。
        Combo 此前固定 110px，QLineEdit 右对齐后字形右侧仍留约 12px 空白，
        看起来没靠右。这里按实际文字量宽，右边缘自然贴到行末 6px margin。

        0.2.87 实测修正：构造期调用时 QSS 尚未把字体设成 12px，用 self.font()
        量出的宽度偏小，套上样式后文字变宽却被 setFixedSize 钉死，右对齐就会
        裁掉左侧（「30 分钟」只剩「分钟」）。改为优先用 lineEdit 的实际字体，
        并留出足够内边距；配色函数套完 QSS 后会再调一次，确保宽度按最终字体算。
        pad 放大到 30：deepin 实机 CJK 字体比离屏渲染宽，10px 余量会把
        「30 分钟」「跟随系统」左侧裁掉 2~3 字。多行右对齐布局里 combo 贴行末，
        多出的余量落在 combo 左侧，箭头仍贴卡片右缘，不会回退成留白。
        """
        text = self.currentText()
        if text.endswith(" ›"):
            text = text[:-2]
        le = self.lineEdit()
        fm = QFontMetricsF(le.font() if le is not None else self.font())
        # 自绘布局：文字宽 + 文字/箭头间距 6 + 箭头宽 3 + 右内边距 2 + 左侧余量。
        # 不再依赖 QStyle 右对齐的绘制期内缩（那正是反复调不拢的原因）。
        w = int(fm.width(text)) + 6 + 3 + 2 + 8
        old = self.geometry()
        self.setFixedSize(max(48, w), 28)
        # 与 ValueArrowButton 同理：值变短时旧文字落在控件新范围之外，
        # 父卡必须重绘新旧并集，否则残留成重影。
        parent = self.parentWidget()
        if parent is not None and old != self.geometry():
            parent.update(old.united(self.geometry()).adjusted(-2, -2, 2, 2))

    def paintEvent(self, e):
        """值文字与箭头完全自绘，右缘、垂直中心都由代码定死。"""
        super().paintEvent(e)
        text = self.currentText()
        if text.endswith(" ›"):
            text = text[:-2]
        le = self.lineEdit()
        font = le.font() if le is not None else self.font()
        c = getattr(self.window(), "c", getattr(self, "_c", {}))
        default_val = "muted"
        color = c.get(default_val, "#707070") if isinstance(c, dict) else "#707070"
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        paint_value_with_arrow(p, self.rect(), text, font, color,
                               arrow_color=color, arrow_gap=6, arrow_size=5,
                               right_pad=2)
        p.end()

    def _on_pick(self, item):
        if not getattr(self._popup, "_wheeling", False):
            self._popup.hide()
        idx = self._popup.inner.row(item)
        if idx >= 0:
            self.setCurrentIndex(idx)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._toggle_popup()
            e.accept()
            return
        super().mousePressEvent(e)

    def wheelEvent(self, e):
        """设置行上滚轮一律不改选项，交回父级滚动区。

        0.2.93 用户反馈：面板未展开下拉时，鼠标停在「时间字体/时间字号」
        行上滚一下就误改了值（红框标出的两行）。字体/字号 combo 此前挂了
        on_wheel，combo 自身的 wheelEvent 会直接调它——即使弹层根本没打开。
        滚轮选择只在「弹层展开且鼠标在弹层列表内」时生效（见
        CityListPopup.eventFilter）；combo 显示框上收到滚轮一律忽略，
        让设置面板正常滚动。
        """
        e.ignore()

    def _toggle_popup(self):
        if self._popup.isVisible():
            self._popup.hide()
            return
        # 主题可能已切换，弹层取当前窗口色板刷新，避免沿用构造时的旧色。
        c = getattr(self.window(), "c", self._c)
        self._popup.setColors(c)
        self._popup.clear()
        for i in range(self.count()):
            # item 文本末尾带「 ›」供显示框紧凑贴右；弹层里去掉箭头，保持纯选项名。
            label = self.itemText(i)
            if label.endswith(" ›"):
                label = label[:-2]
            self._popup.addItem(QListWidgetItem(label))
        self._popup.setCurrentRow(self.currentIndex())
        # 9 个预设必须一次显示完整：写死 26px/行在 deepin 下会被 QSS padding
        # 撑高，底部「30分钟/1小时」被滚动区截断。按真实 sizeHint 算总高，
        # 并关闭滚动条，避免出现上一条截图中「30分…」的观感。
        self._popup.inner.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        row_h = max([self._popup.inner.sizeHintForRow(i) for i in range(self.count())] + [0])
        if row_h < 20:
            row_h = 26
        # 弹层宽度贴合最长选项文字（而非固定 180px）：选项名长短不一
        # （「轻格白描」到「Meteocons mono」），按实际字宽 + 左右内边距取宽。
        # +44：item 左右各 8px padding + 弹层左右各 4px 边距 + 实机 CJK 字体
        # 比离屏略宽的余量，避免「和风天气 · 填充」「Meteocons mono」被裁。
        fm = QFontMetricsF(self._popup.inner.font())
        text_w = max([fm.width(self._popup.inner.item(i).text())
                      for i in range(self.count())] + [0])
        popup_w = max(self.width(), int(math.ceil(text_w)) + 44)
        self._popup.setFixedSize(popup_w, row_h * self.count() + 10)
        pos = self.mapToGlobal(QPoint(0, self.height() + 3))
        x = _clamp_popup_x(pos.x(), self._popup.width(), self)
        screen = QApplication.desktop().availableGeometry(self)
        margin = 6
        y = pos.y()
        # 下方空间不够则向上弹，与城市弹窗策略一致。
        if y + self._popup.height() > screen.bottom() - margin:
            y = self.mapToGlobal(QPoint(0, 0)).y() - self._popup.height() - 3
        self._popup.move(x, max(screen.top() + margin, y))
        self._popup.raise_()
        self._popup.show()

    def hideEvent(self, e):
        # 取消勾选 / 切标签时显示框隐藏，弹层跟着收起，避免悬浮残留。
        try:
            self._popup.hide()
        except RuntimeError:
            self._popup = None
        super().hideEvent(e)

    def setColors(self, c):
        self._c = c
        self._popup.setColors(c)


class RightAlignDelegate(QStyledItemDelegate):
    """QComboBox 当前值与弹层项统一右对齐（QSS text-align 对 QComboBox 不可靠）。"""

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        option.displayAlignment = Qt.AlignRight | Qt.AlignVCenter


def _apply_settings_combo_colors(row, c):
    """字体行/字号行/位置行共用的标签与下拉配色。"""
    row.c = c
    refresh_row_icon(row)
    apply_row_labels(row, c)
    # 0.2.81 设计稿：设置区下拉统一「值 ›」扁平外观（无边框），与分段值行一致。
    row.combo.setObjectName("setcombo")
    if not isinstance(row.combo.itemDelegate(), RightAlignDelegate):
        row.combo.setItemDelegate(RightAlignDelegate(row.combo))
    row.combo.setColors(c)
    # 设计稿：右侧值用次要文字灰（#707070），不是强调蓝、也不是主文字黑。
    # QComboBox 的显示文字由 item 委托按 palette 绘制，QSS color 不一定生效，
    # 故显式改 palette 的 WindowText/ButtonText，确保值稳定为灰色。
    _val_color = c["muted"]
    _pal = row.combo.palette()
    _pal.setColor(QPalette.WindowText, QColor(_val_color))
    _pal.setColor(QPalette.ButtonText, QColor(_val_color))
    row.combo.setPalette(_pal)
    # 0.2.87：值统一「文字 ›」紧凑贴右，与 SettingsSegment 的壁纸仓库行一致。
    # 原生 drop-down 占 14px 会让值文字离右边缘一截；箭头已并入 lineEdit 文本，
    # 这里把下拉区收成 0，文字即可贴到 combo 右边缘。
    # 0.2.89 重影修复：原来 combo/lineEdit 都是 background:transparent，
    # Qt 重绘前不擦旧像素，换值后旧文字留在卡片上形成重影。
    # 用卡片底色 surface 作不透明背景（颜色与父卡一致，视觉上仍是扁平文字），
    # 让 Qt 每次重绘自动清屏；lineEdit 自身文字仍由构造期的 transparent 隐藏。
    row.combo.setStyleSheet(
        "QComboBox#setcombo { background:%s; border:0; "
        "color:%s; font-size:12px; padding:4px 2px 4px 2px; }"
        "QComboBox#setcombo QLineEdit { background:%s; border:0; "
        "color:%s; font-size:12px; padding:0; }"
        "QComboBox#setcombo::drop-down { subcontrol-origin:padding; "
        "subcontrol-position:right center; width:0px; border:0; }"
        "QComboBox#setcombo::down-arrow { image:none; width:0px; height:0px; }"
        % (c["surface"], _val_color, c["surface"], _val_color))
    # QSS 已把 lineEdit 字体设为 12px，构造期按默认字体算的宽度偏小，
    # 这里按最终字体重算，避免右对齐时左侧文字被裁（「30 分钟」只剩「分钟」）。
    row.combo.fit_value_width()


class SettingsFontRow(QWidget):
    """时间字体选择行：左侧标题，右侧圆角下拉（复用 RoundedCombo 自绘弹层）。"""
    changed = pyqtSignal(str)

    def __init__(self, current, c, parent=None):
        super().__init__(parent)
        # 用户要求所有设置卡等高且更饱满：统一 38px（此前 34px 偏扁、40px 偏稀）。
        self.setFixedHeight(36)
        self.c = c
        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(6)
        self.icon_lab = QLabel(self)
        self.icon_lab.setFixedSize(16, 16)
        self.icon_lab.hide()
        lay.addWidget(self.icon_lab)
        left = QVBoxLayout()
        left.setSpacing(1)
        self.lab_title = QLabel("时间字体")
        self.lab_title.setObjectName("settitle")
        self.lab_sub = QLabel("天气卡片数字样式")
        self.lab_sub.setObjectName("setsub")
        self.lab_sub.hide()
        left.addWidget(self.lab_title)
        left.addWidget(self.lab_sub)
        lay.addLayout(left, 1)
        self.combo = RoundedCombo(c)
        self.combo.setObjectName("fovpreset")
        for font in TIME_FONTS:
            # 0.2.87：显示值统一「文字 ›」紧凑贴右；弹层里由 RoundedCombo 去掉箭头。
            self.combo.addItem("%s ›" % font.label, font.key)
        idx = next((i for i, f in enumerate(TIME_FONTS) if f.key == current), 0)
        self.combo.setCurrentIndex(idx)
        # 0.2.87：宽度按「当前值 ›」自适应，右边缘贴到行末，与壁纸仓库行一致。
        self.combo.fit_value_width()
        self.combo.currentIndexChanged.connect(self._on_change)
        self.combo.currentIndexChanged.connect(lambda *_: self.combo.fit_value_width())
        # 0.2.77：字体下拉也支持滚轮；CityListPopup 会把弹层里的滚轮转给这里。
        self.combo.on_wheel = self._on_wheel
        lay.addWidget(self.combo)
        self.apply_colors(c)

    def set_icon(self, name):
        self._icon_name = name
        refresh_row_icon(self)

    def _on_wheel(self, delta):
        """上滚切上一款字体、下滚切下一款，弹层自身不滚动。"""
        if not delta:
            return
        step = -1 if delta > 0 else 1
        idx = max(0, min(self.combo.count() - 1, self.combo.currentIndex() + step))
        if idx != self.combo.currentIndex():
            self.combo.setCurrentIndex(idx)

    def _on_change(self, i):
        self.changed.emit(self.combo.itemData(i))

    def set_value(self, val):
        """静默同步字体下拉，不触发 changed（切换风格后回显用）。"""
        idx = next((i for i, f in enumerate(TIME_FONTS) if f.key == val), 0)
        self.combo.setCurrentIndex(idx)

    def apply_colors(self, c):
        _apply_settings_combo_colors(self, c)


class SettingsComboRow(QWidget):
    """通用设置下拉行：标题 + 副标题 + 圆角下拉。用于时间字号/位置。

    字号/位置的 itemData 是 int，不能像字体 key 那样用 pyqtSignal(str)：
    PyQt 会在 emit 时抛 TypeError，回调根本不执行（用户看到「改了没反应」）。
    """
    changed = pyqtSignal(object)

    def __init__(self, title, subtitle, options, current, c, parent=None,
                 wheel=False, wheel_step=1):
        super().__init__(parent)
        # 用户要求所有设置卡等高且更饱满：统一 38px（此前 34px 偏扁、40px 偏稀）。
        self.setFixedHeight(36)
        self.c = c
        self.options = options
        self._wheel_enabled = wheel
        # 字号列表升序：上滚=+1（加大）；上下位置列表上方是“+”：上滚=-1（上移）。
        self._wheel_step = wheel_step
        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(6)
        self.icon_lab = QLabel(self)
        self.icon_lab.setFixedSize(16, 16)
        self.icon_lab.hide()
        lay.addWidget(self.icon_lab)
        left = QVBoxLayout()
        left.setSpacing(1)
        self.lab_title = QLabel(title)
        self.lab_title.setObjectName("settitle")
        self.lab_sub = QLabel(subtitle)
        self.lab_sub.setObjectName("setsub")
        self.lab_sub.hide()
        left.addWidget(self.lab_title)
        left.addWidget(self.lab_sub)
        lay.addLayout(left, 1)
        self.combo = RoundedCombo(c)
        self.combo.setObjectName("fovpreset")
        for val, label in options:
            # 0.2.87：显示值统一「文字 ›」紧凑贴右；弹层里由 RoundedCombo 去掉箭头。
            self.combo.addItem("%s ›" % label, val)
        idx = next((i for i, (v, _l) in enumerate(options) if str(v) == str(current)), 0)
        self.combo.setCurrentIndex(idx)
        # 0.2.87：宽度按「当前值 ›」自适应，右边缘贴到行末，与壁纸仓库行一致。
        self.combo.fit_value_width()
        self.combo.currentIndexChanged.connect(self._on_change)
        self.combo.currentIndexChanged.connect(lambda *_: self.combo.fit_value_width())
        if wheel:
            # 由 RoundedCombo.wheelEvent 统一处理：QComboBox 默认 wheelEvent
            # 会同时改选项并让弹层菜单滚动，必须彻底拦掉。
            self.combo.on_wheel = self._on_wheel
        lay.addWidget(self.combo)
        self.apply_colors(c)

    def set_icon(self, name):
        self._icon_name = name
        refresh_row_icon(self)

    def _on_wheel(self, delta):
        """时间字号：上滚加大、下滚减小（位置下拉不挂这个回调）。"""
        if not self._wheel_enabled or not delta:
            return
        step = self._wheel_step if delta > 0 else -self._wheel_step
        idx = max(0, min(self.combo.count() - 1, self.combo.currentIndex() + step))
        if idx != self.combo.currentIndex():
            self.combo.setCurrentIndex(idx)

    def set_value(self, val):
        """不触发 changed 地更新显示（切换字体/风格时同步记忆值）。

        0.2.78：卡片风格下拉复用本类，itemData 是 'classic'/'minimal' 字符串。
        旧实现无条件 int(val)，切风格回显时抛 ValueError，异常从
        _sync_style_controls 冒泡，导致 set_size/reload_cfg 全被跳过——
        表现为「切到浮光掠影显示小图」。先按 itemData 字符串精确匹配，
        命中即用；数值档位（字号/位置）仍走原来的钳位逻辑。
        """
        # 字符串 itemData 优先：风格 key 这类值不能被 int() 强转。
        if isinstance(val, str):
            for i, (v, _l) in enumerate(self.options):
                if str(v) == val:
                    self.combo.blockSignals(True)
                    self.combo.setCurrentIndex(i)
                    self.combo.blockSignals(False)
                    return
        try:
            v = int(val)
        except (TypeError, ValueError):
            v = int(self.options[0][0])
        vals = [int(o[0]) for o in self.options]
        v = min(vals, key=lambda x: abs(x - v))
        idx = vals.index(v)
        self.combo.blockSignals(True)
        self.combo.setCurrentIndex(idx)
        self.combo.blockSignals(False)

    def _on_change(self, i):
        self.changed.emit(self.combo.itemData(i))

    def apply_colors(self, c):
        _apply_settings_combo_colors(self, c)


class CitySetting(QWidget):
    """城市定位行：标签 + 搜索框同一行，框内直接显示当前城市。"""
    picked = pyqtSignal(str, str, float, float)

    def __init__(self, city, c, parent=None):
        super().__init__(parent)
        self.c = c
        # 不再固定成天气卡片宽度：与其它设置行一样铺满设置区，
        # 才能让标签左边缘和输入框右边缘与上面各行对齐。
        self.setFixedHeight(36)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 4, 6, 4)  # 与其它设置行完全一致，卡片等高 38px
        lay.setSpacing(8)
        self.icon_lab = QLabel(self)
        self.icon_lab.setFixedSize(16, 16)
        self.icon_lab.hide()
        lay.addWidget(self.icon_lab)
        self.lab_title = QLabel("城市定位")
        self.lab_title.setObjectName("settitle")
        self.input = QLineEdit()
        self.input.setObjectName("cityinput")
        # 默认直接显示当前城市（自动定位结果），点击即可编辑搜索。
        self.input.setText(city or "自动定位中")
        self.input.setPlaceholderText("输入城市名搜索")
        self.input.setFixedHeight(28)
        # 0.2.83：收窄到 82px，与时间下拉（82×28）、上下设置行的值区宽度一致，
        # 避免这一行输入框明显比相邻控件宽一截。
        self.input.setFixedWidth(82)
        self.input.textChanged.connect(self._search)
        lay.addWidget(self.lab_title)
        lay.addStretch(1)
        lay.addWidget(self.input)
        # 候选列表用独立顶层窗口：此前是 CitySetting(仅 34px 高)的子控件，
        # 移到输入框下方后被设置区滚动 viewport 裁掉，用户看不到任何候选。
        # 用户要求下方空间有限，改为在输入框「上方」弹出，顶层窗口不受父容器裁剪。
        # 用自绘圆角的 CityListPopup：deepin 对 Popup 窗口画的方角阴影/
        # setMask 残留会露出矩形白角，自绘方案四角完全透明、不依赖 WM 行为。
        self.list = CityListPopup(c)
        self.list.set_owner(self.input)
        self.list.hide()
        self.list.itemClicked.connect(self._choose)
        self._results = []
        self._city = city or ""
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._do_search)
        # 首次点击输入框：清掉当前城市名，直接进入搜索输入。
        self.input.installEventFilter(self)
        self.apply_colors(c)

    def eventFilter(self, obj, e):
        if obj is self.input and e.type() == QEvent.MouseButtonPress:
            if self.input.text() == (self._city or "自动定位中"):
                self.input.clear()
        return super().eventFilter(obj, e)

    def set_icon(self, name):
        self._icon_name = name
        refresh_row_icon(self)

    def set_city(self, city):
        # 静默回填，避免触发 _search 自动弹候选。
        self._city = city or ""
        self.input.blockSignals(True)
        self.input.setText(city or "自动定位中")
        self.input.blockSignals(False)

    def _search(self, text):
        self._timer.stop()
        if len(text.strip()) >= 1:
            self._timer.start(350)

    def _do_search(self):
        q = self.input.text().strip()
        if not q:
            self.list.hide()
            return
        try:
            res = http_json("/citysearch?q=" + quote(q, safe=""))
        except Exception:
            res = []
        self.list.clear()
        self._results = res or []
        for r in self._results:
            label = r.get("name", "")
            if r.get("admin"):
                label += " · " + r["admin"]
            self.list.addItem(QListWidgetItem(label))
        if self._results:
            # 弹到输入框正上方：用全局坐标定位（Popup 是顶层窗口，坐标相对屏幕）。
            # 列表底边贴输入框顶边、留 3px 间隙；水平方向以输入框中心对齐居中，
            # 不再左边缘对齐（截图里弹窗偏左、未居中）。下方空间有限时上方展开不被裁。
            pos = self.input.mapToGlobal(QPoint(0, 0))
            x = pos.x() + (self.input.width() - self.list.width()) // 2
            # 弹窗比输入框宽，输入框又靠近设置窗口右边缘；直接居中会越界。
            # 先限制在设置窗口 + 屏幕可用区内，在不越界前提下尽量对输入框居中。
            x = _clamp_popup_x(x, self.list.width(), self.input)
            self.list.move(x, pos.y() - self.list.height() - 3)
            self.list.raise_()
            self.list.show()
        else:
            self.list.hide()

    def _choose(self, item):
        i = self.list.currentRow()
        if 0 <= i < len(self._results):
            r = self._results[i]
            self.set_city(r.get("name", ""))
            self.list.hide()
            self.picked.emit(r.get("name", ""), r.get("admin", ""),
                             r.get("lat", 0), r.get("lon", 0))

    def apply_colors(self, c):
        self.c = c
        self.lab_title.setStyleSheet(
            "QLabel#settitle { color:%s; background:transparent; font-size:12px; }" % c["text"])
        self.input.setStyleSheet(
            "QLineEdit#cityinput { background:%s; color:%s; border:1px solid %s; "
            "border-radius:6px; padding:2px 8px 2px 6px; font-size:12px; }" %
            (c["btn"], c["text"], c["border"]))
        # 圆角背景与边框由 CityListPopup.paintEvent 自绘（不依赖 WM 阴影/遮罩）；
        # 这里只同步内部列表的文字色与 hover 色，保持深浅主题一致。
        refresh_row_icon(self)
        self.list.setColors(c)


class Gallery(QWidget):
    def __init__(self, app):
        super().__init__()
        self.app = app
        self.items = []          # 全部壁纸，按最旧→今天
        self._visible_cache = None  # visible() 结果缓存，items/view/fav 变化时失效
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
        # 常驻 Qt 进程可能由天气浮层在开机时自动拉起（Windows 开机自启），
        # 此时并未收到托盘 show_gallery 命令；首帧 _render 触发的 apply_current
        # 不得用默认 view="all" 把桌面壁纸覆盖成每日壁纸。首次 apply_current
        # 消费该标志后即恢复正常的切图逻辑。
        self._suppress_apply = True
        self._boot_view_synced = False
        self.applying = False
        self.fatal_ticks = 0
        self.win_id = 0
        self._data_ready = False
        self._loading = False
        self._data_ts = 0.0
        self._focus_grace_until = 0.0
        self.c = LIGHT
        # 0.2.81：记录系统主题/强调色，供「自动」模式使用。
        # Windows 下以注册表 AppsUseLightTheme / DWM AccentColor 为准，避免
        # Qt5 经典调色板不随系统深浅色变化导致首帧配色闪错。
        try:
            if IS_WIN:
                self._system_accent = _win_system_accent(False)[0]
                self._system_dark = _win_apps_dark()
            else:
                pal = QApplication.instance().palette()
                hc = pal.color(QPalette.Highlight)
                self._system_accent = hc.name()
                self._system_dark = (pal.color(QPalette.Window).lightness() < 128)
        except Exception:
            self._system_accent = "#0078D4" if IS_WIN else "#308CC6"
            self._system_dark = False
        self.thumb_cards = []
        self.thumb_w = 92
        self.thumb_h = 52          # 当前行高，滚动时按它换算可见行
        self._listen_tries = 0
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
        # 另一视图大图预取：只填 pix_cache，不改显示，切标签不再同步读 4K 原图。
        self._main_signals = MainImageSignals()
        self._main_signals.loaded.connect(self._on_main_prefetched)
        self._main_prefetch_inflight = set()
        # 0.2.87：设壁纸 /set 走后台线程，切页不再等后端写桌面那一下。
        self._http_pool = QThreadPool(self)
        self._http_pool.setMaxThreadCount(2)
        self._http_signals = HttpJsonSignals()
        self._http_signals.done.connect(self._on_set_wall_done)
        self._set_req_id = 0
        self._thumb_gen = 0           # 视图代数：切视图后旧任务结果作废
        self._thumb_inflight = set()  # 在途 key，防止重复提交同一张
        self.thumb_load_w = 192        # 设置页可能先于缩略图区请求同一份缓存
        self._cwc_key = None
        self._cwc_item = None
        self.server = QTcpServer(self)
        self._build_ui()
        self.weather = WeatherOverlay(app, PORT)
        self._load_data()
        self._setup_server()
        self._setup_keepalive()
        # 若后端已开启天气浮层，进程启动时就显示（Rust 启动时也会再发一次命令）。
        # 直读磁盘而非 http_json：开机早期 HTTP 未就绪时后者会失败导致浮层不显示。
        wc = self.weather._read_weather_cfg_file()
        if wc and wc.get("enabled"):
            self.weather.reload_cfg()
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
        # 0.2.81 设计稿：标题区 = 页面标题 + 副标题两行，约 46px。
        self.titlebar.setFixedHeight(46)
        self.titlebar.installEventFilter(self)
        # 页面名（每日壁纸/我的收藏/功能设置），左上主标题。
        self.title_lbl = QLabel("每日壁纸", self.titlebar)
        self.title_lbl.setObjectName("wintitle")
        self.title_lbl.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.title_lbl.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        # 设计契约页面标题为 17px/600：原 14px 明显偏小且整体偏上，
        # 下移 5px 后与副标题形成设计稿的两行节奏。
        self.title_lbl.setGeometry(0, 7, WIN_W, 24)
        # 副标题：日期 · 跨天自动更换，紧贴主标题下方一行小字。
        self.subtitle_lbl = QLabel("跨天自动更换", self.titlebar)
        self.subtitle_lbl.setObjectName("winsubtitle")
        self.subtitle_lbl.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.subtitle_lbl.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        # 副标题下移 2px、加高 1px：17px 大标题在真实桌面字体下会与 10px 副标题
        # 贴得太近，视觉上像叠字；同时把左右内缩补 2px，抵消小字号字形的左侧
        # 负 bearing，让两行墨迹左边缘真正对齐。
        self.subtitle_lbl.setGeometry(0, 27, WIN_W, 19)
        self.win_min = WinButton("min", self.titlebar)
        self.win_close = WinButton("close", self.titlebar)
        # 设计稿顶部没有窗口按钮：默认隐藏，鼠标移到标题栏才显出，
        # 移开自动收起——静态界面与设计稿一致，又不丢最小化/关闭入口。
        self.win_min.hide()
        self.win_close.hide()
        self._title_btn_timer = QTimer(self)
        self._title_btn_timer.setSingleShot(True)
        self._title_btn_timer.timeout.connect(self._maybe_hide_title_buttons)
        # 窗口按钮在 46px 标题栏内垂直居中：y=(46-26)/2=10。
        self.win_min.setGeometry(WIN_W - 70, 10, 26, 26)
        self.win_close.setGeometry(WIN_W - 38, 10, 26, 26)
        # 最小化与关闭统一：deepin 对无框 Tool 窗口的系统最小化动画会往左上角缩，
        # 方向不符预期；这里直接隐藏，与关闭一致（再点托盘可唤回）。
        self.win_min.clicked.connect(self.hide)
        self.win_close.clicked.connect(self.hide)
        # 旧浏览器版 CSS 用 px，Qt 默认点大小会偏大；统一按像素字号。
        font = QFont(DEFAULT_UI_FONT)
        font.setPixelSize(12)
        if IS_WIN:
            # 配合 runtime/qt.conf 的 FreeType 引擎，中文小字启用全 hinting。
            font.setHintingPreference(QFont.PreferFullHinting)
        self.setFont(font)
        self.app.setFont(font)

        # stage：大图 + 覆盖其上的箭头/收藏（阴影由 QGraphicsDropShadowEffect 提供）
        self.stage = QWidget()
        self.stage.setObjectName("stage")
        self.photo = QLabel(self.stage)
        self.photo.setAlignment(Qt.AlignCenter)
        self.photo.setMinimumSize(1, 1)
        # 预览图不要投影：旧版给 photo 挂了 QGraphicsDropShadowEffect，
        # 深灰阴影落在图片下沿形成一条明显黑带（用户反馈「下方阴影」），
        # 而设计稿的大图卡是干净的圆角图，直接不设 graphicsEffect。
        self.prev = NavButton(True, self.stage)
        self.next = NavButton(False, self.stage)
        self.prev.setObjectName("nav")
        self.next.setObjectName("nav")
        self.prev.clicked.connect(lambda: self.go(-1))
        self.next.clicked.connect(lambda: self.go(1))
        self.photo_fav_size = 18  # 与左下角日期文字（11px）视觉匹配
        self.photo_fav = HeartButton(self.photo_fav_size, self.stage)
        self.photo_fav.clicked.connect(lambda: self.toggle_fav(self.current_item()))
        # 图片故事入口改为预览图右上角问号：与右下角收藏心形同尺寸、同内缩，
        # 底部信息行不再放「图片故事」文字按钮。
        self.photo_story = StoryButton(self.photo_fav_size, self.stage)
        self.photo_story.clicked.connect(self.open_story)
        # 0.2.81 设计稿：大图底部「渐变叠字」——壁纸名（大号粗体）左下，
        # 副信息（拍摄地 · 日期）紧贴其下，分辨率右下。三层都压在底部渐变上。
        self.photo_name = QLabel(self.stage)
        self.photo_name.setObjectName("phototitle")
        self.photo_name.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        self.photo_name.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.photo_name.setFixedHeight(24)
        # 副信息：拍摄地 · 日期，位于壁纸名下方一行（11px 半透明白）。
        self.photo_date = QLabel(self.stage)
        self.photo_date.setObjectName("photodate")
        self.photo_date.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        self.photo_date.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.photo_date.setFixedHeight(16)
        # 分辨率：右下角，与副信息同一水平线（10px 半透明白）。
        self.photo_res = QLabel(self.stage)
        self.photo_res.setObjectName("photores")
        self.photo_res.setAlignment(Qt.AlignVCenter | Qt.AlignRight)
        self.photo_res.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.photo_res.setFixedHeight(16)
        # 版权行走马灯：中文（含 © 前的描述）保持静止，只滚动后面的英文署名。
        self._sub_prefix = ""
        self._sub_tail = ""
        self._sub_offset = 0
        self._sub_avail = 0
        self._sub_timer = QTimer(self)
        self._sub_timer.setInterval(200)  # 每 200ms 走一个字符，长英文也能读完
        self._sub_timer.timeout.connect(self._tick_sub_marquee)
        self.photo_name.hide()
        self.prev.hide()
        self.next.hide()
        self.photo_fav.hide()
        self.photo_story.hide()
        self.photo_date.hide()
        self.photo_res.hide()

        # bar：标签 / 信息 / 缩略图
        self.tab_all = QPushButton("每日壁纸")
        self.tab_fav = QPushButton("我的收藏")
        self.tab_set = QPushButton("功能设置")
        for t, ic, ic_on in (
            (self.tab_all, "nav_daily_off", "nav_daily_on"),
            (self.tab_fav, "nav_fav_off", "nav_fav_on"),
            (self.tab_set, "nav_set_off", "nav_set_on"),
        ):
            t.setObjectName("tab")
            t.setFixedHeight(31)
            t.setCheckable(True)
            # 重复点已选中的 tab 必须保持选中：否则 Qt 会取消 checked，
            # 文字退回 #tab 默认 muted 色（发黑）而图标还停在选中色。
            t.setAutoExclusive(True)
            # 切页后 Qt 会在最后点击的 tab 上留一圈蓝色焦点矩形；
            # 导航用鼠标/触摸即可，取消焦点策略彻底去掉这个残留框。
            t.setFocusPolicy(Qt.NoFocus)
            # setIcon 需要 QIcon，icon_pixmap 返回 QPixmap，必须包装一层。
            t._icon_name = ic
            t._icon_on_name = ic_on
            # 导航图标 18→20：用户实测反馈字体和图标都偏小，略微放大一档。
            # dy=1：12px 文字墨迹中心比图标低约 1px，图标下移 1px 让两者对齐。
            t._icon_off = QIcon(icon_pixmap(ic, 20, dy=1))
            t._icon_on = QIcon(icon_pixmap(ic_on, 20, dy=1))
            t.setIcon(t._icon_off)
            t.setIconSize(QSize(20, 20))
            # 0.2.89：hover 时图标跟文字一起响应（文字变 text 色，图标也要变）。
            # QSS 的 #tab:hover 只改 color，QIcon 不会跟着变色，必须事件里换图。
            t._hovered = False
            t.installEventFilter(self)
        self.tab_all.clicked.connect(lambda: self.switch_view("all"))
        self.tab_fav.clicked.connect(lambda: self.switch_view("fav"))
        self.tab_set.clicked.connect(lambda: self.switch_view("settings"))
        tabs = QHBoxLayout()
        tabs.setContentsMargins(0, 0, 0, 0)
        # 间距 5→3：腾出 8px 给右侧时间下拉，从 64px 加宽到 82px，
        # 让「10分钟/15分钟/30分钟」在收起态与展开列表都完整显示（实测 82px 起不截字）。
        tabs.setSpacing(3)
        # 0.2.81 设计稿：底部三段导航，三个 tab 等宽均分整行。
        for t in (self.tab_all, self.tab_fav, self.tab_set):
            t.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            tabs.addWidget(t)

        self.title = QLabel("加载中…")
        self.title.setObjectName("title")
        self.title.setFixedHeight(30)
        self.date = QLabel("")
        self.date.setObjectName("date")
        self.date.setFixedHeight(30)
        # 日期已移到预览图左下角；信息行只在空收藏时用它显示引导文字。
        self.date.hide()

        # 0.2.81：收藏自动更换已全部收进「功能设置」，画廊信息行不再放勾选框。
        info = QHBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(9)
        info.addWidget(self.title, 1)
        info.addWidget(self.date)

        self.thumb_area = ThumbScrollArea()
        self.thumb_area.setObjectName("thumbs")
        self.thumb_area.setWidgetResizable(True)
        self.thumb_host = QWidget()
        self.thumb_host.setObjectName("thumbhost")
        self.thumb_host.setAttribute(Qt.WA_StyledBackground, True)
        # 缩略图改为两排网格：每排固定 4 张，纵向滚动（滚轮/拖动/触摸均已改纵向）。
        # 底部留 6px：让内容高 = 行数×行步进 + 6，配合视口 4 行高，滚动条
        # maximum 恒为行步进的整数倍，滚轮整行吸附后任意位置行间距都一致。
        self.thumb_layout = QGridLayout(self.thumb_host)
        self.thumb_layout.setContentsMargins(0, 0, 0, 6)
        self.thumb_layout.setSpacing(THUMB_GAP)
        self.thumb_area.setWidget(self.thumb_host)
        # 初始就固定高度，与设置区一致：否则首次 _render 在 show() 之前跑，
        # viewport 还没布局，thumb_area 会被压到 69px，bar 高度跳变、stage 忽大忽小。
        _tw, self._init_th, self.bar_content_h = _thumb_metrics(WIN_W - 2 * GUTTER)
        self.thumb_area.setFixedHeight(self.bar_content_h)
        # 滚轮按整行吸附的步进（= 卡片高 + 行间距）；拖动仍走逐像素跟手。
        self.thumb_area._snap_step = self._init_th + THUMB_GAP
        # 滚动到新行时再提交那一行的加载任务，避免收藏多时一次性压满磁盘。
        self.thumb_area.verticalScrollBar().valueChanged.connect(self._ensure_thumb_tasks)

        # 功能设置区：与缩略图区互斥显示，复用可滚动容器（滚轮/拖动/触摸全支持）
        self.settings_area = ThumbScrollArea()
        self.settings_area.setObjectName("settings")
        self.settings_area.setWidgetResizable(True)
        self.settings_host = QWidget()
        self.settings_host.setObjectName("settingshost")
        self.settings_host.setAttribute(Qt.WA_StyledBackground, True)
        self.settings_layout = QVBoxLayout(self.settings_host)
        # 设置区左右不再额外内缩 2px：与上方当前壁纸卡共用同一 GUTTER，
        # 让设置行白卡左右边缘与上方卡片严格对齐（行自身 1px 边框可忽略）。
        self.settings_layout.setContentsMargins(0, 0, 0, 2)
        self.settings_layout.setSpacing(2)
        self.settings_area.setWidget(self.settings_host)
        # 与缩略图区严格同高：两者共用 bar 里同一行，高度必须一致，
        # 否则切到设置页时 bar 变高、stage 被压扁（预览图变小/只剩一条），
        # 切回时布局残留又让 stage 高度乱跳（大图空白）。
        # 与缩略图区共用 _thumb_metrics，保证两者严格同高。
        _, _, self.bar_content_h = _thumb_metrics(WIN_W - 2 * GUTTER)
        self.settings_area.setFixedHeight(self.bar_content_h)
        self.settings_area.hide()
        self._build_settings()

        # 0.2.81 设计稿：设置页顶部是一张紧凑「当前壁纸卡」（左缩略图 + 右壁纸名/信息），
        # 而不是占半屏的大图。这样设置项能一屏显示多行。仅设置页显示，其它页隐藏。
        self.cur_wall_card = QWidget()
        self.cur_wall_card.setObjectName("curwallcard")
        # 设计稿当前壁纸卡外框约 72px（原 76 让第一组标题整体低 6px）。
        self.cur_wall_card.setFixedHeight(72)
        cwl = QHBoxLayout(self.cur_wall_card)
        cwl.setContentsMargins(10, 8, 10, 8)
        cwl.setSpacing(12)
        self.cwc_thumb = QLabel(self.cur_wall_card)
        # 设计稿：当前壁纸卡左侧缩略图约 82×50（实测缩略图墨迹 x26–108、y60–109），
        # 旧版 70×50 偏小（用户反馈"预览图加大"）。壁纸完整显示、不裁切。
        self.cwc_thumb.setFixedSize(82, 50)
        cwl.addWidget(self.cwc_thumb)
        # 右侧文字靠左、相对缩略图上下垂直居中（去掉原来的底部 stretch，
        # 它把两行文字顶到卡片上沿，下方留大片空白）。
        ctext = QVBoxLayout()
        ctext.setSpacing(4)
        self.cwc_name = QLabel("")
        self.cwc_name.setObjectName("cwcname")
        # 横向占满文字列，宽度不随名字长短变化；长名靠缩小字号完整显示。
        self.cwc_name.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.cwc_meta = QLabel("")
        self.cwc_meta.setObjectName("cwcmeta")
        ctext.addWidget(self.cwc_name)
        ctext.addWidget(self.cwc_meta)
        ctext.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        cwl.addLayout(ctext, 1)
        self.cur_wall_card.hide()

        self.bar = QWidget()
        self.bar.setObjectName("bar")
        bl = QVBoxLayout(self.bar)
        bl.setContentsMargins(GUTTER, 4, GUTTER, 6)
        bl.setSpacing(4)
        # 紧凑壁纸卡（仅设置页）+ 信息行 + 缩略图/设置区。
        # 底部导航移到根布局，三页共用同一条固定底栏，切页时绝不上下跳动。
        bl.addWidget(self.cur_wall_card)
        bl.addLayout(info)
        # 0.2.89：缩略图上下留白均分。原来只有底部一个 stretch，剩余高度全堆在
        # 缩略图与横线之间（下方 ~18px、上方 ~9px）；改成上下两个等权 spacer
        # 平分余量，两处间距趋于一致。设置页把上方 spacer 收成 Fixed(0)，
        # 紧凑卡仍紧贴顶部，不被推下去。
        self._top_bar_spacer = QSpacerItem(0, 0, QSizePolicy.Minimum, QSizePolicy.Expanding)
        bl.addItem(self._top_bar_spacer)
        bl.addWidget(self.thumb_area)
        bl.addWidget(self.settings_area)
        self._bot_bar_spacer = QSpacerItem(0, 0, QSizePolicy.Minimum, QSizePolicy.Expanding)
        bl.addItem(self._bot_bar_spacer)
        # 设计稿在缩略图/设置区与底部导航之间有一条细分隔线（三页都有）。
        self.nav_sep = QWidget()
        self.nav_sep.setObjectName("navsep")
        self.nav_sep.setFixedHeight(1)

        # 大图舞台固定高度：以前它跟 bar 抢 stretch，切页瞬间会被压到 59px，
        # 造成大图塌成细带 + 叠字越界；固定后任何时刻 _set_photo 都拿到正确尺寸。
        # 0.2.89：大图改为 16:9 完整显示（KeepAspectRatio），stage 227→197，
        # 卡片框 332×187 正好贴合 16:9 图片，上下不再留白；省出的 30px 给缩略图第 4 行。
        self.stage.setFixedHeight(197)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self.titlebar)
        root.addWidget(self.stage)
        root.addWidget(self.bar, 1)
        # 分隔线两端与上方卡片/缩略图对齐：用带 GUTTER 的横向布局包一层，
        # 不要直接 addWidget（那样横线会顶满窗口左右边缘）。
        sep_row = QHBoxLayout()
        sep_row.setContentsMargins(GUTTER, 0, GUTTER, 0)
        sep_row.addWidget(self.nav_sep)
        root.addLayout(sep_row)
        root.addLayout(tabs)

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

    def apply_theme(self, dark, accent_override=None):
        if IS_WIN:
            c = dict(DARK_WIN if dark else LIGHT_WIN)
            # 与 Linux 0.2.89 一致：深色面板走中性灰白，主题颜色在深色下无效；
            # 浅色下「主题颜色 = 自动」读 DWM 系统强调色，手选 12 色可覆盖。
            if dark:
                c["accent"] = "#D8DCE3"
                c["accent2"] = "#AEB4BF"
            elif accent_override:
                c["accent"], c["accent2"] = accent_override
            else:
                c["accent"], c["accent2"] = _win_system_accent(False)
        else:
            c = dict(DARK if dark else LIGHT)
            # 0.2.89：Linux 深色面板走纯黑白灰，主题颜色设置在深色下无效。
            # 之前 DARK 板 accent 是蓝色 #3B8AF5，且主题色偏好会继续覆盖，
            # 与「深色=黑白质感」冲突。深色统一用中性灰白高亮。
            if dark:
                c["accent"] = "#D8DCE3"
                c["accent2"] = "#AEB4BF"
            elif accent_override:
                # 0.2.81：浅色下主题颜色可覆盖强调色。
                c["accent"] = accent_override[0]
                c["accent2"] = accent_override[1]
        # 0.2.87：视觉圆角按区域固定，不再随「窗口圆角」选项漂移：
        #   面板四角   = 系统窗口圆角（dtk-window-radius，deepin 默认 8px）
        #   壁纸页内部 = 柔和档：大图 10px / 缩略图 4px
        #   设置页内部 = 跟随系统档：卡片 9px / 控件 6px / 弹层 10px
        # 设置项仍保存并显示用户选择，但只作为偏好记录，不再改变这三处视觉。
        for key, val in (("radius", system_window_radius()),
                         ("radius_photo", 10), ("radius_thumb", 4),
                         ("radius_card", 9), ("radius_ctrl", 6),
                         ("radius_popup", 10)):
            c[key] = val
        self.c = c
        # 0.2.89：面板四角改用系统圆角 + 抗锯齿自绘，不再用 setMask。
        # setMask 走 1bit QBitmap 二值遮罩：圆弧边缘被量化成 0/1，放大后
        # 四角呈阶梯毛刺，且大半径毛刺更明显。改为窗口整体透明 +
        # paintEvent 里用 QPainter(Antialiasing) 画真实圆角底，边缘带 alpha
        # 过渡；弹层 CityListPopup 早已用同一方案，deepin 下无白角残留。
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        # 底部导航在根布局里（三页共用一条固定栏），不属于 bar，样式必须挂在
        # 窗口级才能命中 #tab；否则会退回 Qt 默认灰底方按钮。
        self.setObjectName("gallery")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet("""
            /* 0.2.89：根背景透明，四角主题色底由 paintEvent 抗锯齿自绘；
               若在此画矩形 bg，会盖住圆角外透明区、又露出方角。 */
            QWidget#gallery { background:transparent; }
            QPushButton#tab {
                background:transparent; color:%s; border:1px solid transparent;
                border-radius:%dpx; padding:0px 10px 10px 10px; font-size:12px;
                min-height:31px;
            }
            QPushButton#tab:hover { color:%s; }
            QPushButton#tab:checked { color:%s; font-weight:500; }
            /* 横线在根布局里、是 #bar 的兄弟节点，挂在 #bar 上永远不命中。
               必须放在窗口级样式表，浅/深主题都能看到。 */
            QWidget#navsep { background:%s; }
        """ % (c["muted"], c["radius_ctrl"], c["text"], c["accent"],
               c.get("border_strong", c["border"])))
        self.titlebar.setStyleSheet("""
            QWidget#titlebar {{
                background:transparent; border-bottom:0;
            }}
            QLabel#wintitle {{
                color:{text}; font-size:17px; font-weight:600;
                background:transparent; padding-left:14px;
            }}
            QLabel#winsubtitle {{
                color:{muted}; font-size:11px;
                background:transparent; padding-left:16px;
            }}
        """.format(**c))
        self.win_min.set_colors(c)
        self.win_close.set_colors(c)
        # 图片上的日期与壁纸名称：与右下角收藏心形同色（纯白），不加背景。
        # 注意：样式必须挂在父容器 stage 上。此前挂在 photo_date 上，
        # 而 photo_name 是它的兄弟节点、不在其子树内，Qt 选择器匹配不到，
        # 导致壁纸名称一直是默认黑字（改了几次都没生效的真正原因）。
        self.stage.setStyleSheet("""
            QWidget#stage { background:%s; }
            QLabel#phototitle {
                color:#ffffff; background:transparent; border:0;
                padding:0; font-size:18px; font-weight:700;
            }
            QLabel#photodate, QLabel#photores {
                color:rgba(255,255,255,210); background:transparent; border:0;
                padding:0; font-size:10px;
            }
        """ % c["bg"])
        self.bar.setStyleSheet("""
            QWidget#bar {{ background:{bg}; border-top:0; }}
            QLabel#title {{ color:{muted}; font-size:11px; font-weight:600; padding-top:4px; }}
            QLabel#date {{ color:{muted}; font-size:11px; }}
            /* 底部导航在根布局，#tab 样式由窗口级 setStyleSheet 统一提供。 */
            QPushButton#btn {{
                background:{btn}; color:{text}; border:1px solid {border};
                border-radius:{radius_ctrl}px; padding:6px 10px; font-size:12px;
            }}
            QPushButton#btn:hover {{ background:{btn_hover}; }}
            QPushButton#btn:checked {{ background:{accent}; border-color:{accent}; color:#ffffff; }}
            QComboBox#fovpreset {{
                background:{btn}; color:{text}; border:1px solid {border};
                border-radius:{radius_ctrl}px; padding:2px 6px; font-size:12px;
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
                min-height:26px; padding:4px 10px; border-radius:{radius_ctrl}px;
                color:{text}; font-size:12px;
            }}
            QComboBox#fovpreset QAbstractItemView::item:hover {{ background:{btn_hover}; }}
            QComboBox#fovpreset QAbstractItemView::item:selected {{
                background:{accent}; color:#ffffff;
            }}
            QScrollArea#thumbs {{ background:{bg}; border:0; }}
            /* 设置页顶部紧凑壁纸卡：白底圆角，壁纸名强调色粗体，副信息次要灰 */
            QWidget#curwallcard {{ background:{surface}; border:1px solid {border_soft};
                border-radius:{radius_card}px; }}
            QLabel#cwcname {{ color:{text}; font-size:13px; font-weight:600;
                background:transparent; }}
            QLabel#cwcmeta {{ color:{muted}; font-size:10px; background:transparent; }}
        """.format(**c))
        # 深色模式下旧版固定浅灰底+深字会变成一块刺眼的亮板，跟随主题配色。
        self.toast_lbl.setStyleSheet("""
            QFrame#toast {{
                background:{surface_alt}; border:1px solid {border};
                border-radius:{radius_ctrl}px;
            }}
            QLabel#toasttext {{ color:{text}; background:transparent; font-size:13px; }}
        """.format(**c))
        self.prev.set_colors(c)
        self.next.set_colors(c)
        self.photo_fav.update()
        for card in getattr(self, "thumb_cards", []):
            it = card.property("it")
            card.apply(it.get("pm"), it.get("active"), it.get("fav"), c)
        self.tab_all.setChecked(self.view == "all")
        self.tab_fav.setChecked(self.view == "fav")
        self._sync_tab_icons()
        # 统一遍历设置区所有控件（含分组标题），新增设置行无需再改这里。
        for w in getattr(self, "_settings_rows", ()):
            try:
                w.apply_colors(c)
            except Exception:
                pass
        self.settings_area.setStyleSheet(
            "QScrollArea#settings { background:%s; border:0; }" % c["bg"])
        # QSS 挂在 QScrollArea 上不会自动染到 viewport：浅色主题恰好和默认灰
        # 一样所以看不出来，深色下会露出一条亮灰底。显式给 viewport 上色。
        for area in (self.thumb_area, self.settings_area):
            vp = area.viewport()
            vp.setAttribute(Qt.WA_StyledBackground, True)
            vp.setStyleSheet("QWidget#qt_scrollarea_viewport { background:%s; }" % c["bg"])
        self._apply_settings_row_style(c)
        # 圆角偏好变了要重裁大图；键包含圆角，未变时 _reapply_photo_size 会短路。
        if getattr(self, "_data_ready", False):
            QTimer.singleShot(0, self._reapply_photo_size)

    def _apply_settings_row_style(self, c):
        """设计稿设置行：浅灰底上浮一张白卡（圆角9、行间细线）。

        由 apply_theme 调用；集中在这里避免散落到各行 apply_colors。
        """
        ss = (
            "QWidget#settingshost {{ background:{bg}; }}"
            "QWidget#setrow {{ background:{surface}; border:1px solid {bsoft}; "
            "border-radius:{radius}px; }}"
        ).format(bg=c["bg"], surface=c["surface"],
                 bsoft=c.get("border_soft", c["border"]), radius=c["radius_card"])
        self.settings_host.setStyleSheet(ss)
        # 缩略图区同理：深色模式下未铺卡片的位置不能露出默认浅灰。
        self.thumb_host.setStyleSheet(
            "QWidget#thumbhost { background:%s; }" % c["bg"])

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
        self._visible_cache = None
        # 开机自动拉起的常驻进程首次加载：按后端当前壁纸来源对齐视图与选中项，
        # 并让 last_applied 对准当前壁纸，避免首帧 _render 把壁纸改成每日那张。
        if not self._boot_view_synced:
            self._boot_view_synced = True
            wv = data.get("wallpaper_view") or ""
            wm = data.get("wallpaper_mode") or ""
            if wv in ("all", "fav"):
                self.view = wv
            elif wm == "favorite":
                self.view = "fav"
            cur_idx = data.get("current_index", -1)
            if isinstance(cur_idx, int) and cur_idx >= 0:
                self.last_applied = cur_idx
                self.cur_id[self.view] = cur_idx
        theme = data.get("theme", "light")
        # 0.2.89：后端 theme 是系统 gtk 主题，只作为「跟随系统」模式的依据，
        # 不能再直接 apply_theme 覆盖用户设定的 ui_mode。否则数据每 60s 过期
        # 重载一次，就会把用户设的「深色」打回系统浅色——表现为「多次打开面板
        # 深色失效」。统一走 _apply_theme_prefs 按偏好决定。
        self._system_dark = (theme == "dark")
        self._apply_theme_prefs()
        if not self.items:
            self.title.setText("壁纸列表加载中，几秒后自动刷新…")
            self.title.setFixedHeight(30)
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
        self._render()

    def visible(self):
        # 单次渲染链路里会有十几处查询；items/view/fav 变化时才失效，
        # 避免每次都对几百张做一遍列表推导（收藏多时是主要卡顿来源）。
        if self._visible_cache is None:
            if self.view == "fav":
                self._visible_cache = [x for x in self.items if x.get("f")]
            else:
                # 「每日壁纸」只显示必应壁纸；本地壁纸仅出现在「我的收藏」。
                self._visible_cache = [x for x in self.items
                                       if not x.get("d", "").startswith("local_")]
        return self._visible_cache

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
    def _build_settings(self):
        c = self.c
        # 读取当前配置
        try:
            wx = http_json("/weathercfg") or {}
        except Exception:
            wx = {}
        try:
            sp = http_json("/smartpause") or {}
        except Exception:
            sp = {}
        # Linux deepin 专属：同步锁屏壁纸开关（默认开启，跟随桌面壁纸）
        lock_sync = {}
        if not IS_WIN:
            try:
                lock_sync = http_json("/locksync") or {}
            except Exception:
                lock_sync = {}
        try:
            prefs = http_json("/prefs") or {}
        except Exception:
            prefs = {}
        try:
            favcfg = http_json("/favcfg") or {}
        except Exception:
            favcfg = {}
        # Windows 专属：开机启动（HKCU\...\Run），Linux 版不显示此项。
        autostart = {}
        if IS_WIN:
            try:
                autostart = http_json("/autostart") or {}
            except Exception:
                autostart = {}
        try:
            ver = (http_json("/version") or {}).get("version", APP_VERSION)
        except Exception:
            ver = APP_VERSION
        self._prefs = prefs
        self.set_source = SettingsSegment(
            "壁纸图库", "每日壁纸 / 我的收藏",
            [("daily", "每日壁纸"), ("favorite", "我的收藏")],
            prefs.get("wallpaper_source", "daily"), c)
        self.set_source.changed.connect(self._on_source_change)
        self.set_mode = SettingsSegment(
            "更换方式", "收藏壁纸的更换方式",
            [("order", "顺序"), ("random", "随机"), ("keep", "保持不变")],
            prefs.get("fav_mode", "order"), c)
        self.set_mode.changed.connect(self._on_fav_mode_change)
        freq_opts = [(v, t) for v, t in (
            (15, "15 分钟"), (30, "30 分钟"), (60, "1 小时"), (180, "3 小时"),
            (360, "6 小时"), (720, "12 小时"), (1440, "1 天"))]
        cur_freq = int(favcfg.get("interval", 30) or 30)
        # 单位不是分钟时按秒数就近折算显示，保证回显不空白。
        unit = favcfg.get("unit", "min")
        if unit == "hour":
            cur_freq *= 60
        elif unit == "day":
            cur_freq *= 1440
        elif unit == "sec":
            cur_freq = max(30, cur_freq // 60)
        if cur_freq not in {v for v, _ in freq_opts}:
            cur_freq = 30
        self.set_freq = SettingsComboRow(
            "更换频率", "收藏壁纸的更换间隔", freq_opts, cur_freq, c)
        self.set_freq.changed.connect(self._on_fav_freq_change)
        self.set_pause = SettingsToggle(
            "智能暂停", "窗口最大化时暂停壁纸轮换", sp.get("enabled", False), c)
        self.set_pause.toggled.connect(self._on_smart_pause_toggle)
        # 同步锁屏壁纸：独立开关，默认开启（跟随桌面壁纸），仅 deepin 显示。
        if not IS_WIN:
            self.set_lock_sync = SettingsToggle(
                "同步锁屏", "锁屏壁纸跟随桌面壁纸", lock_sync.get("enabled", True), c)
            self.set_lock_sync.toggled.connect(self._on_lock_sync_toggle)
        if IS_WIN:
            self.set_autostart = SettingsToggle(
                "开机启动", "登录后自动运行轻格壁纸", autostart.get("enabled", True), c)
            self.set_autostart.toggled.connect(self._on_autostart_toggle)
        self.set_weather = SettingsToggle(
            "时钟天气", "桌面壁纸显示时间及天气", wx.get("enabled", True), c)
        self.set_weather.toggled.connect(self._on_weather_toggle)
        # 天气图标：默认「轻格白描」（内嵌白色线描），可选「腾讯天气」（在线彩色图标，
        # 不内置）及 6 套内置开源图标包（署名见「关于」板块）。全局字段，不进风格快照。
        icon_opts = _WX_ICON_OPTS
        cur_icon = wx.get("icon_source", "builtin") or "builtin"
        if cur_icon not in {k for k, _ in icon_opts}:
            cur_icon = "builtin"
        self.set_icon_source = SettingsComboRow(
            "天气图标", "白描 / 开源图标 / 腾讯天气", icon_opts, cur_icon, c)
        self.set_icon_source.changed.connect(self._on_icon_source_change)
        # 0.2.97：文案改成「隐藏**」并反相——开关开=隐藏，配置 show_* 存 false。
        self.set_show_date = SettingsToggle(
            "隐藏日期", "隐藏天气卡片的日期和农历", not wx.get("show_date", True), c)
        self.set_show_date.toggled.connect(self._on_show_date_toggle)
        self.set_show_weather = SettingsToggle(
            "隐藏天气", "隐藏天气卡片的图标和温度", not wx.get("show_weather", True), c)
        self.set_show_weather.toggled.connect(self._on_show_weather_toggle)
        self.set_show_alerts = SettingsToggle(
            "预警信息", "天气卡片显示气象灾害预警", wx.get("show_alerts", True), c)
        self.set_show_alerts.toggled.connect(self._on_show_alerts_toggle)
        # 卡片风格：三种不同设计风格，切换后 7 项设置各自独立保存。
        style_opts = [("classic", "浮光掠影"), ("minimal", "极致简约"),
                      ("almanac", "岁序迁流")]
        cur_style = wx.get("style", "classic") or "classic"
        if cur_style not in {k for k, _ in style_opts}:
            cur_style = "classic"
        self.set_style = SettingsComboRow(
            "卡片风格", "不同设计风格", style_opts, cur_style, c)
        self.set_style.changed.connect(self._on_style_change)
        self.set_size = SettingsSegment(
            "卡片大小", "大卡片或小卡片", [("big", "大卡片"), ("small", "小卡片")],
            wx.get("size", "big"), c)
        self.set_size.changed.connect(self._on_size_change)
        self.set_pos = SettingsSegment(
            "卡片位置", "右上角或右下角", [("top-right", "右上"), ("bottom-right", "右下")],
            wx.get("position", "top-right"), c)
        self.set_pos.changed.connect(self._on_pos_change)
        self._wx_cfg = wx
        self._font_key = wx.get("time_font", "") or "default"
        # 0.2.76 曾可选的「思源宋体」已移除；老配置里残留的 song 统一回退默认，
        # 避免下拉显示「系统默认」但配置仍是已下架字体。
        if self._font_key not in {f.key for f in TIME_FONTS}:
            self._font_key = "default"
            wx["time_font"] = "default"
            try:
                http_json("/weathercfg/set?time_font=default")
            except Exception:
                pass
        self.set_time_font = SettingsFontRow(self._font_key, c)
        self.set_time_font.changed.connect(self._on_time_font_change)
        # 字号/位置按字体各自记忆；下拉选项与渲染 clamp 共用同一份区间常量。
        scale_opts = [(v, "%d%%" % v) for v in TIME_SCALE_VALUES]
        # 界面按用户要求：上为正、下为负（+5 表示上移，-5 表示下移）。
        pos_opts = [(v, ("+%d" % -v) if v < 0 else ("-%d" % v) if v > 0 else "适中")
                    for v in TIME_OFFSET_VALUES]
        cur_scale, cur_offset = _time_style(wx, self._font_key)
        # 0.2.94 用户实测「滚轮方向反了」：原先字号上滚加大（wheel_step=1），
        # 与字体/位置/其它下拉「上滚选列表上一项」相反。统一为 wheel_step=-1：
        # 弹层里上滚选上方较小的字号、下滚选下方较大的字号，与列表滚动方向一致。
        self.set_font_scale = SettingsComboRow(
            "时间字号", "当前字体的数字大小", scale_opts, cur_scale, c,
            wheel=True, wheel_step=-1)
        self.set_font_scale.changed.connect(self._on_font_scale_change)
        self.set_font_pos = SettingsComboRow(
            "时间位置", "时间在卡片中的高低", pos_opts, cur_offset, c,
            wheel=True, wheel_step=-1)
        self.set_font_pos.changed.connect(self._on_font_pos_change)
        self.set_city = CitySetting(wx.get("city", ""), c)
        self.set_city.picked.connect(self._on_city_picked)
        # 城市定位开关：开启=自动定位，关闭=手动搜索。
        # 0.2.87：文案改为「自动定位」；自动定位行排在手动选城市行之前，
        # 两行分别用 set_city（定位针）与 set_city_map（地图定位针）区分。
        self.set_city_auto = SettingsToggle(
            "自动定位", "开启自动定位，关闭后手动搜索", prefs.get("city_auto", True), c)
        self.set_city_auto.toggled.connect(self._on_city_auto_toggle)
        # 0.2.99：主题颜色对齐 LitheTouch —— 在 LitheZones 11 色基础上加墨黑。
        # 保留首项「自动」跟随系统（LitheScape 原有行为），用户也可任意选 12 色。
        theme_opts = [("system", "自动")] + [
            (k, n) for k, n, _a, _b in THEME_COLORS]
        cur_theme = prefs.get("theme_color", "system")
        cur_theme = THEME_COLOR_ALIAS.get(cur_theme, cur_theme)
        self.set_theme_color = SettingsComboRow(
            "主题颜色", "界面强调色", theme_opts, cur_theme, c)
        self.set_theme_color.changed.connect(self._on_theme_color_change)
        self.set_ui_mode = SettingsComboRow(
            "界面模式", "浅色 / 深色 / 自动", [
                ("system", "自动"), ("light", "浅色"), ("dark", "深色")],
            prefs.get("ui_mode", "system"), c)
        self.set_ui_mode.changed.connect(self._on_ui_mode_change)
        # 0.2.99「关于」板块：版本/版权/作者/主页/仓库/许可证/免责声明。
        self.set_about = SettingsAbout(ver, c)
        # 0.2.87：窗口圆角 / 更新通知 / 壁纸通知三个选项已从界面移除。
        # 圆角按区域固定（见 apply_theme），通知沿用配置里的值，不再提供开关。

        # 设计稿（0.2.81）：5 组分区 + 全部设置行左侧 Lucide 线性图标。
        # 每行：(控件, 图标名)；分组标题单独插入，主题色跟随文字色。
        groups = [
            ("壁纸设置", [
                (self.set_source, "set_wallpaper"),
                (self.set_mode, "set_shuffle"),
                (self.set_freq, "set_clock"),
                (self.set_pause, "set_pause"),
            ] + ([(self.set_lock_sync, "set_lock_sync")] if not IS_WIN else [])
              + ([(self.set_autostart, "set_autostart")] if IS_WIN else [])),
            ("时钟天气", [
                (self.set_weather, "set_weather"),
                (self.set_icon_source, "set_showweather"),
                (self.set_style, "set_style"),
                (self.set_size, "set_size"),
                (self.set_pos, "set_position"),
                (self.set_time_font, "set_font"),
                (self.set_font_scale, "set_fontsize"),
                (self.set_font_pos, "set_timepos"),
                (self.set_show_date, "set_date"),
                (self.set_show_weather, "set_showweather"),
                (self.set_show_alerts, "set_alerts"),  # 与设置行同款 Lucide 线性图标
                # 0.2.87：自动定位（开关）排在手动选城市行之前；
                # 自动定位用 set_city（定位针），手动城市行用 set_city_map（地图定位针）。
                (self.set_city_auto, "set_city"),
                (self.set_city, "set_city_map"),
            ]),
            ("外观", [
                (self.set_theme_color, "set_theme"),
                (self.set_ui_mode, "set_mode"),
            ]),
            ("关于", [
                (self.set_about, ""),
            ]),
        ]
        self._settings_rows = []
        self._group_headers = []
        for title, rows in groups:
            # 标题前固定 2px 留白：控件高度从 20 收到 16 后，文字墨迹位置不变，
            # 但下方第一行整体上提 4px，与设计稿行位置对齐。
            # 组间再多 8px，保持设计稿的分组留白。
            self.settings_layout.addSpacing(2)
            if self._group_headers:
                self.settings_layout.addSpacing(10)
            head = SettingsSection(title, c)
            self._group_headers.append(head)
            self._settings_rows.append(head)
            self.settings_layout.addWidget(head)
            for w, ic in rows:
                w.set_icon(ic)
                # 设计稿：每行一张白卡（圆角9、行间细线），分组标题通栏浅灰。
                w.setObjectName("setrow")
                # 自定义 QWidget 默认不吃 QSS 背景，必须开 StyledBackground。
                w.setAttribute(Qt.WA_StyledBackground, True)
                self._settings_rows.append(w)
                self.settings_layout.addWidget(w)
        self.settings_layout.addStretch(1)
        self._sync_weather_settings_visibility()
        self._sync_wallpaper_settings_visibility()

    # ---------- 0.2.81 新增设置项回调 ----------
    def _save_pref(self, key, value):
        """写一个界面偏好字段，布尔值转 1/0。"""
        v = ("1" if value else "0") if isinstance(value, bool) else str(value)
        try:
            http_json("/prefs/set?%s=%s" % (key, urllib.parse.quote(str(v))))
        except Exception:
            pass
        if hasattr(self, "_prefs"):
            self._prefs[key] = value

    def _effective_source(self):
        """当前生效的壁纸模式，以底部 tab 的实际视图为准。

        底部「每日壁纸 / 我的收藏」与设置页「壁纸仓库」是同一模式的两个入口。
        在设置页时(self.view=='settings')尚未离开画廊，用进入前的视图判断；
        否则用户只是在画廊切了 tab，进设置页却按旧偏好显示，表现为
        「更换方式/更换频率偶尔出现、偶尔不显示」。
        """
        v = getattr(self, "view", "all")
        if v == "settings":
            v = getattr(self, "_view_before_settings", "all")
        return "favorite" if v == "fav" else "daily"

    def _sync_wallpaper_settings_visibility(self, source=None):
        """按当前生效模式显示/隐藏更换方式、更换频率。

        每日壁纸只有每天换最新一张这一个模式 → 隐藏这两项；
        我的收藏才需要轮播方式/频率 → 显示。
        下拉回显与显隐同源，避免两个入口各自记忆导致不同步。
        source 显式传入时以它为准（设置页点「壁纸仓库」下拉的场景）。
        """
        src = source or self._effective_source()
        fav = src == "favorite"
        if getattr(self.set_source, "value", None) != src:
            self.set_source.set_value(src)
        for w in (self.set_mode, self.set_freq):
            w.setVisible(fav)
        for head in getattr(self, "_group_headers", ()):
            if head.text() == "壁纸设置":
                head.setVisible(True)
                break

    def _on_source_change(self, val):
        # 0.2.95 用户反馈「图库修改了，壁纸应该跟着发生变化」：
        # 设置页切换壁纸图库后，立即按目标视图记忆的壁纸换桌面（与点底部
        # 标签一致），但仍留在设置页、不跳转栏目。
        # 换壁纸走线程池，避免下载/写桌面时卡住设置面板。
        self._save_pref("wallpaper_source", val)
        self._sync_wallpaper_settings_visibility(val)
        view = "fav" if val == "favorite" else "all"
        # 每日/收藏的自动切换不能两套同时跑：切到收藏关每日、切回每日恢复。
        try:
            http_json("/dailymode/leave-fav" if view == "fav" else "/dailymode/restore")
        except Exception:
            pass
        pick = -1
        try:
            picks = http_json("/viewpick") or {}
            pick = int(picks.get("fav" if view == "fav" else "daily", -1))
        except Exception:
            pass
        if pick >= 0:
            self._set_req_id += 1
            rid = self._set_req_id
            self._last_set_req_idx = pick
            self._http_pool.start(HttpJsonTask(
                "/set/%d?quiet=1&view=%s" % (pick, view), rid, self._http_signals))
        self.toast("壁纸图库已设为%s，壁纸已同步" %
                   ("我的收藏" if val == "favorite" else "每日壁纸"))

    def _on_fav_mode_change(self, val):
        self._save_pref("fav_mode", val)
        # 模式一变，箭头可用状态立刻跟着变，不必等下次渲染。
        self._update_nav_enabled()
        self.toast("更换方式已设为「%s」" % {"order": "顺序", "random": "随机",
                                       "keep": "保持不变"}.get(val, val))

    def _on_fav_freq_change(self, val):
        try:
            http_json("/favcfg/set?enabled=1&interval=%d&unit=min" % int(val))
        except Exception:
            pass
        self.toast("更换频率已设为 %d 分钟" % int(val))

    def _on_city_auto_toggle(self, on):
        self._save_pref("city_auto", on)
        self.set_city.setEnabled(not on)
        if on:
            # 重新走 IP 自动定位：清空坐标并保持 auto_located，后端启动时会回填。
            try:
                http_json("/weathercfg/set?city=&admin=&lat=0&lon=0&auto_located=1")
            except Exception:
                pass
            self.toast("已开启自动定位")
        else:
            self.toast("已切换为手动搜索，点击城市框输入")

    def _on_theme_color_change(self, val):
        self._save_pref("theme_color", val)
        self._apply_theme_prefs()
        names = dict(THEME_COLOR_NAMES)
        names["system"] = "自动"
        self.toast("主题颜色已设为「%s」" % names.get(val, val))

    def _on_ui_mode_change(self, val):
        self._save_pref("ui_mode", val)
        self._apply_theme_prefs()
        self.toast("界面模式已设为「%s」" %
                   {"system": "自动", "light": "浅色", "dark": "深色"}.get(val, val))

    def _apply_theme_prefs(self):
        """按界面模式 / 主题颜色 / 圆角重新应用配色（不重启、不重排布局）。"""
        prefs = getattr(self, "_prefs", {}) or {}
        mode = prefs.get("ui_mode", "system")
        if mode == "dark":
            dark = True
        elif mode == "light":
            dark = False
        else:
            dark = getattr(self, "_system_dark", False)
        # 主题颜色覆盖强调色（浅色板为基础，深色板用对应深色变体）。
        # 0.2.99：色板对齐 LitheTouch 的 12 色；旧键 teal/violet 先归一化。
        palette = dict(THEME_COLOR_PALETTE)
        color = prefs.get("theme_color", "system")
        color = THEME_COLOR_ALIAS.get(color, color)
        if IS_WIN:
            # Windows 浅/深背景用系统 Fluent 色板；浅色下「主题颜色 = 自动」读
            # DWM 系统强调色，手选 12 色可覆盖；深色下按 Linux 0.2.89 规则忽略
            # 主题颜色，统一中性灰白高亮。
            accent = (_win_system_accent(False) if color == "system"
                      else palette.get(color))
        else:
            if color == "system":
                sysc = getattr(self, "_system_accent", "#308CC6") or "#308CC6"
                accent = (sysc, sysc)
            else:
                accent = palette.get(color)
        # 深色下主题色无效：accent 传 None，apply_theme 用中性灰白高亮。
        key = (dark, None if dark else accent)
        arg = None if dark else accent
        if getattr(self, "_theme_key", None) == key:
            return
        self._theme_key = key
        try:
            self.apply_theme(dark, arg)
        except Exception:
            pass

    def _on_smart_pause_toggle(self, on):
        try:
            http_json("/smartpause/set?enabled=%d" % (1 if on else 0))
        except Exception:
            pass
        self.toast("智能暂停已开启" if on else "智能暂停已关闭")

    def _on_lock_sync_toggle(self, on):
        """同步锁屏壁纸：开启后桌面壁纸变化时跟随更新锁屏壁纸（deepin 专属）。"""
        try:
            http_json("/locksync/set?enabled=%d" % (1 if on else 0))
        except Exception:
            pass
        self.toast("同步锁屏已开启" if on else "同步锁屏已关闭")

    def _on_autostart_toggle(self, on):
        """Windows 开机启动：写 HKCU\\...\\Run，失败时回弹开关并提示。"""
        ok = False
        try:
            res = http_json("/autostart/set?enabled=%d" % (1 if on else 0)) or {}
            ok = bool(res.get("ok", False))
        except Exception:
            pass
        if not ok:
            self.set_autostart.set_on(not on)
            self.toast("开机启动设置失败")
        else:
            self.toast("开机启动已开启" if on else "开机启动已关闭")

    def _on_weather_toggle(self, on):
        try:
            http_json("/weathercfg/set?enabled=%d" % (1 if on else 0))
        except Exception:
            pass
        self._sync_weather_settings_visibility()

    def _on_icon_source_change(self, val):
        """天气图标来源：轻格白描 / 腾讯在线 / 6 套内置开源包，即时生效。"""
        self._settings_busy_until = time.time() + 20
        try:
            http_json("/weathercfg/set?icon_source=" + val)
        except Exception:
            pass
        if getattr(self, "_wx_cfg", None) is not None:
            self._wx_cfg["icon_source"] = val
        # 不依赖后端回发命令：立刻切换全局图标来源并刷新所有已创建图标。
        set_wx_icon_source(val)
        label = dict(_WX_ICON_OPTS).get(val, val)
        self.toast("已切换为「%s」图标" % label)

    def _on_show_date_toggle(self, on):
        """开关开=隐藏日期；后端 show_date 存反相值（false=隐藏）。"""
        self._settings_busy_until = time.time() + 20
        show = not on
        try:
            http_json("/weathercfg/set?show_date=%d" % (1 if show else 0))
        except Exception:
            pass
        if getattr(self, "_wx_cfg", None) is not None:
            self._wx_cfg["show_date"] = bool(show)
        # 不依赖后端回发命令：立刻重排浮层，开关一开就看不到日期/农历。
        self.weather.apply_content_flags(show_date=show)

    def _on_show_weather_toggle(self, on):
        """开关开=隐藏天气；后端 show_weather 存反相值（false=隐藏）。"""
        self._settings_busy_until = time.time() + 20
        show = not on
        try:
            http_json("/weathercfg/set?show_weather=%d" % (1 if show else 0))
        except Exception:
            pass
        if getattr(self, "_wx_cfg", None) is not None:
            self._wx_cfg["show_weather"] = bool(show)
        # 同上：开关一开就隐藏图标/温度/温度范围，剩余内容仍贴原上/右边缘。
        self.weather.apply_content_flags(show_weather=show)

    def _on_show_alerts_toggle(self, on):
        """预警信息：开=显示（默认开）；关掉后胶囊与预警正文一起收起。"""
        self._settings_busy_until = time.time() + 20
        try:
            http_json("/weathercfg/set?show_alerts=%d" % (1 if on else 0))
        except Exception:
            pass
        if getattr(self, "_wx_cfg", None) is not None:
            self._wx_cfg["show_alerts"] = bool(on)
        self.weather.apply_content_flags(show_alerts=on)

    def _sync_weather_settings_visibility(self):
        """桌面天气关闭时隐藏全部子设置；极致简约再隐藏两个内容开关。

        极致简约固定显示日期与天气，这两个开关对该风格不展示也不生效；
        「预警信息」两种风格都保留，可独立关闭预警胶囊与正文。
        """
        on = getattr(self, "set_weather", None) is not None and self.set_weather.on
        for w in (self.set_show_date, self.set_show_weather,
                  self.set_show_alerts, self.set_icon_source,
                  self.set_style, self.set_size, self.set_pos,
                  self.set_time_font, self.set_font_scale,
                  self.set_font_pos, self.set_city):
            w.setVisible(on)
        style = (getattr(self, "_wx_cfg", None) or {}).get("style", "classic")
        try:
            style = self.set_style.combo.currentData() or style
        except Exception:
            pass
        if style in ("minimal", "almanac"):
            self.set_show_date.setVisible(False)
            self.set_show_weather.setVisible(False)

    def _on_style_change(self, val):
        self._settings_busy_until = time.time() + 20
        # 切风格时用户鼠标常在下拉弹层上，弹层关闭瞬间焦点变化易被
        # _check_focus 误判失焦而隐藏设置面板。给一段宽限，保住面板可见。
        self._defer_focus_hide(1.5)
        try:
            http_json("/weathercfg/set?style=" + val)
        except Exception:
            pass
        # 切换风格后其它 7 项配置可能随之改变（每套风格独立保存），
        # 同步设置页各控件显示，并把新配置立即应用到浮层。
        try:
            wx = http_json("/weathercfg") or {}
        except Exception:
            wx = {}
        self._wx_cfg = wx
        key = wx.get("time_font", "") or "default"
        if key not in {f.key for f in TIME_FONTS}:
            key = "default"
        self._font_key = key
        # 0.2.78：任何单个控件同步异常都不能打断后面的 reload_cfg，
        # 否则面板停在旧值、浮层按新快照渲染，出现「切风格大小图错乱」。
        try:
            self._sync_style_controls(wx, key)
        except Exception:
            _write_exception("_sync_style_controls")
        # 新风格不支持字体/字号/位置，按当前风格重算设置项显隐。
        try:
            self._sync_weather_settings_visibility()
        except Exception:
            _write_exception("_sync_weather_settings_visibility")
        # 不预设 cfg：让 reload_cfg 自己读磁盘并与旧值比较，才能正确识别
        # size/position 是否随风格改变，决定走完整重载还是仅重排。
        if self.weather is not None:
            try:
                self.weather.reload_cfg()
            except Exception:
                _write_exception("reload_cfg after style change")
        self.toast("已切换到「%s」" % {
            "classic": "浮光掠影", "minimal": "极致简约",
            "almanac": "岁序迁流"}.get(val, val))

    def _sync_style_controls(self, wx, key):
        """切换风格后把设置页各控件同步到新风格保存的值。"""
        def set_val(widget, value):
            try:
                widget.blockSignals(True)
                widget.set_value(value)
            finally:
                widget.blockSignals(False)
        set_val(self.set_style, wx.get("style", "classic")
                if wx.get("style", "classic") in ("classic", "minimal", "almanac")
                else "classic")
        set_val(self.set_icon_source, wx.get("icon_source", "builtin")
                if wx.get("icon_source", "builtin") in dict(_WX_ICON_OPTS)
                else "builtin")
        set_val(self.set_size, wx.get("size", "big"))
        set_val(self.set_pos, wx.get("position", "top-right"))
        set_val(self.set_time_font, key)
        sm, om = _time_style(wx, key)
        set_val(self.set_font_scale, sm)
        set_val(self.set_font_pos, om)
        # 开关类用 setOn 同步
        for w, v in ((self.set_show_date, not wx.get("show_date", True)),
                     (self.set_show_weather, not wx.get("show_weather", True)),
                     (self.set_show_alerts, wx.get("show_alerts", True))):
            try:
                w.blockSignals(True)
                w.set_on(bool(v))
            finally:
                w.blockSignals(False)

    def _on_size_change(self, val):
        try:
            http_json("/weathercfg/set?size=" + val)
        except Exception:
            pass

    def _on_pos_change(self, val):
        try:
            http_json("/weathercfg/set?position=" + val)
        except Exception:
            pass

    @_guard_slot
    def _on_time_font_change(self, key):
        self._settings_busy_until = time.time() + 20
        try:
            http_json("/weathercfg/set?time_font=" + key)
        except Exception:
            pass
        self._font_key = key
        # 切字体后，字号/位置下拉同步显示这款字体各自记忆的值
        wx = self._wx_cfg if getattr(self, "_wx_cfg", None) else {}
        self.set_font_scale.set_value(_clamp_int(
            (wx.get("time_font_scale") or {}).get(key, 100),
            100, TIME_SCALE_MIN, TIME_SCALE_MAX))
        self.set_font_pos.set_value(_clamp_int(
            (wx.get("time_font_offset") or {}).get(key, 0),
            0, TIME_OFFSET_MIN, TIME_OFFSET_MAX))
        # 立即应用到浮层：只重排时间框，不走 reload_cfg 的 show/hide + 天气请求。
        self.weather.apply_time_style(key)
        self.toast("时间字体已切换为「%s」" % time_font_meta(key).label)

    @_guard_slot
    def _on_font_scale_change(self, val):
        self._settings_busy_until = time.time() + 20
        key = getattr(self, "_font_key", "default") or "default"
        try:
            http_json("/weathercfg/set?fontkey=%s&fontscale=%s" % (key, val))
        except Exception:
            pass
        if getattr(self, "_wx_cfg", None) is not None:
            self._wx_cfg.setdefault("time_font_scale", {})[key] = int(val)
        self.weather.apply_time_style(key, scale=val)
        self.toast("当前字体字号已设为 %s%%" % val)

    @_guard_slot
    def _on_font_pos_change(self, val):
        self._settings_busy_until = time.time() + 20
        key = getattr(self, "_font_key", "default") or "default"
        try:
            http_json("/weathercfg/set?fontkey=%s&fontoffset=%s" % (key, val))
        except Exception:
            pass
        if getattr(self, "_wx_cfg", None) is not None:
            self._wx_cfg.setdefault("time_font_offset", {})[key] = int(val)
        self.weather.apply_time_style(key, offset=val)
        label = "适中" if int(val) == 0 else ("+%d" % -int(val) if int(val) < 0 else "-%d" % int(val))
        self.toast("当前字体位置：%s" % label)

    def _on_city_picked(self, name, admin, lat, lon):
        qs = "city=%s&admin=%s&lat=%s&lon=%s" % (
            quote(name, safe=""), quote(admin, safe=""), lat, lon)
        try:
            http_json("/weathercfg/set?" + qs)
        except Exception:
            pass
        self.toast("城市已设为 " + name)

    def _settings_tall_h(self):
        """设置页：大图收起后，设置区撑满剩余高度（标题栏 + 卡 + 导航 + 留白）。"""
        # 标题栏 + 紧凑卡 + 导航分隔线 + 导航 + bar 内边距 + 一处行间距
        used = 46 + 72 + 1 + 38 + 10 + 4
        return max(180, WIN_H - used)

    def _set_cwc_thumb(self, it, pm=None):
        """设置页紧凑卡复用壁纸库缩略图：命中缓存直接画，否则提交同一后台任务。

        旧实现只读缓存，当前壁纸不在缩略图视口附近时后台任务不会提交，
        于是偶发空白。这里在缺失时主动复用 ThumbLoadTask，回填后由
        _on_thumb_loaded 再调本方法补画。
        """
        key = (it or {}).get("d", "")
        self._cwc_key = key
        self._cwc_item = it
        pm = pm or self.thumb_cache.get(key) or self.pix_cache.get(key)
        # 同步兜底：磁盘缩略图缓存就在本地，先直接读，避免后台任务未回来
        # （或下载失败）时紧凑卡左侧一直空白。
        if (pm is None or pm.isNull()) and key:
            try:
                cached = QImage(_thumb_cache_path(key))
                if not cached.isNull() and cached.width() >= 48:
                    pm = QPixmap.fromImage(cached)
            except Exception:
                pass
        if pm is None or pm.isNull():
            self.cwc_thumb.clear()
            if key and key not in self._thumb_inflight:
                self._thumb_inflight.add(key)
                task = ThumbLoadTask(it.get("i", 0), key, self._thumb_gen,
                                     self.thumb_load_w, self._thumb_signals)
                self._thumb_pool.start(task)
            return
        # 完整显示整幅壁纸：等比缩放不裁切，再给图片本身裁圆角后居中。
        _fit = pm.scaled(82, 50, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        _fit = rounded_pixmap(_fit, 6)
        _canvas = QPixmap(82, 50)
        _canvas.fill(Qt.transparent)
        _tp = QPainter(_canvas)
        _tp.setRenderHint(QPainter.Antialiasing)
        _tp.drawPixmap((82 - _fit.width()) // 2, (50 - _fit.height()) // 2, _fit)
        _tp.end()
        self.cwc_thumb.setPixmap(_canvas)

    def _render_settings(self):
        """功能设置页：紧凑壁纸卡 + 可滚动设置区 + 底部导航（设计稿 0.2.81）。"""
        self.title_lbl.setText("功能设置")
        self.subtitle_lbl.setText("壁纸自动更换 · 上次更换 26 分钟前")
        # 设置页收起大图舞台，显示紧凑壁纸卡；设置区占满剩余高度，一屏可见更多项。
        self.stage.hide()
        # 设置页没有标题行，上方留白 spacer 收起，紧凑卡紧贴顶部。
        self._top_bar_spacer.changeSize(0, 0, QSizePolicy.Minimum, QSizePolicy.Fixed)
        self.cur_wall_card.show()
        self.settings_area.setFixedHeight(self._settings_tall_h())
        self.tab_all.setChecked(False)
        self.tab_fav.setChecked(False)
        self.tab_set.setChecked(True)
        self._sync_tab_icons()
        self.thumb_area.hide()
        self.settings_area.show()
        # 去掉「功能设置」标题行：三页面统一把 title 压到 0，
        # 否则设置页 title 占 30px 会挤压 stage 高度导致大图变小、版式不一致。
        self.title.setText("")
        self.title.setFixedHeight(0)
        self.date.hide()
        # 进入设置前的视图（all/fav）就是大图应显示的视图：
        # 之前是每日壁纸就显示每日壁纸那张，是收藏就显示收藏那张。
        prev = getattr(self, "_view_before_settings", "all")
        if prev not in ("all", "fav"):
            prev = "all"
        # 用该视图的列表 + 记忆 id 定位壁纸，不改动原视图的 cur 记忆。
        pv = [x for x in self.items
              if (x.get("f") if prev == "fav" else not x.get("d", "").startswith("local_"))]
        vid = self.cur_id.get(prev)
        it = next((x for x in pv if x.get("i") == vid), None) or (pv[-1] if pv else None)
        if it:
            self.photo_name.setText(it.get("t", ""))
            d = it.get("d", "")
            is_local = d.startswith("local_")
            place = (it.get("c", "") or "").strip()
            date_s = wallpaper_date_text(d)
            # 本地图没有拍摄地描述：左侧只显示图片保存日期。
            sub = date_s if is_local else " · ".join(x for x in (place, date_s) if x)
            self._set_sub_text(sub or "本地壁纸")
            self.photo_res.setText("" if is_local else "3840 × 2160")
            self.photo_fav.set_on(bool(it.get("f")))
            self._set_photo_from_item(it)
            # 紧凑壁纸卡：左侧缩略图 + 右侧壁纸名（强调色）/ 更换信息 · 分辨率。
            # 名称过长时缩字号完整显示，不做走马灯；下一轮布局后按实际宽度校准。
            self.cwc_name.setText(it.get("t", ""))
            QTimer.singleShot(0, self._fit_cwc_name)
            # 卡片副信息不需要具体日期：本地壁纸 d 是 local_<毫秒>，
            # 早期按 YYYYMMDD 切片会抛 ValueError 中断整段渲染（缩略图空白），
            # 这里直接按 is_local 分支，不再解析日期。
            self.cwc_meta.setText("今日 00:00 更换 · 3840 × 2160" if not is_local else "本地壁纸")
            # 复用壁纸库同一份缩略图缓存；缺失时由后台任务补加载。
            self._set_cwc_thumb(it)
        # 大图保持完整预览样式：壁纸名/日期/收藏与之前视图一致，不隐藏叠层。
        # 只把左右翻页箭头收起（设置页不翻图），其余完全保持。
        self.prev.hide()
        self.next.hide()
        self.photo_story.hide()
        # 同步一次配置显示（用户可能在别处改过）
        try:
            wx = http_json("/weathercfg") or {}
            self._wx_cfg = wx
            self.set_weather.set_on(wx.get("enabled", True))
            self.set_show_date.set_on(not wx.get("show_date", True))
            self.set_show_weather.set_on(not wx.get("show_weather", True))
            self.set_show_alerts.set_on(wx.get("show_alerts", True))
            self._sync_weather_settings_visibility()
            self.set_size.set_value(wx.get("size", "big"))
            self.set_pos.set_value(wx.get("position", "top-right"))
            self.set_city.set_city(wx.get("city", ""))
            sp = http_json("/smartpause") or {}
            self.set_pause.set_on(sp.get("enabled", False))
            if not IS_WIN:
                ls = http_json("/locksync") or {}
                self.set_lock_sync.set_on(ls.get("enabled", True))
            # 0.2.81 新增偏好回填
            prefs = http_json("/prefs") or {}
            self._prefs = prefs
            for w, key in ((self.set_source, "wallpaper_source"),
                           (self.set_mode, "fav_mode"),
                           (self.set_theme_color, "theme_color"),
                           (self.set_ui_mode, "ui_mode")):
                w.set_value(prefs.get(key, w.value))
            self.set_city_auto.set_on(prefs.get("city_auto", True))
            self.set_city.setEnabled(not self.set_city_auto.on)
            # 显隐以实际视图为准，不用 /prefs 回填值（后者可能滞后于底部 tab）。
            self._sync_wallpaper_settings_visibility()
        except Exception:
            pass

    def _set_photo_from_item(self, it):
        """按壁纸项加载大图预览（与收藏/问号操作无关，仅展示）。"""
        key = it.get("d", "")
        pm = self.pix_cache.get(key)
        if pm is None:
            self._load_main()
            return
        self._set_photo(pm, key)

    def _subtitle_text(self):
        """标题栏副标题：每日壁纸显示日期+更换方式，收藏页按设计稿显示数量+排序。"""
        if self.view == "fav":
            return "共 %d 张 · 按收藏时间倒序" % len(self.visible())
        it = self.current_item()
        d = (it or {}).get("d", "")
        date_s = ""
        if len(d) >= 8 and d[:8].isdigit():
            try:
                date_s = "%d月%d日" % (int(d[4:6]), int(d[6:8]))
            except ValueError:
                date_s = ""
        mode = "收藏轮播" if self.view == "fav" else "跨天自动更换"
        return (date_s + " · " + mode) if date_s else mode

    def _render(self):
        if self.view == "settings":
            self._render_settings()
            return
        self.title_lbl.setText("每日壁纸" if self.view == "all" else "我的收藏")
        self.subtitle_lbl.setText(self._subtitle_text())
        # 从设置页切回：恢复大图舞台、隐藏紧凑卡、设置区恢复固定高度。
        self.stage.show()
        # 壁纸/收藏页恢复上方 spacer，与底部 spacer 均分缩略图上下留白。
        self._top_bar_spacer.changeSize(0, 0, QSizePolicy.Minimum, QSizePolicy.Expanding)
        self.cur_wall_card.hide()
        self.settings_area.setFixedHeight(getattr(self, "bar_content_h", 170))
        v = self.visible()
        self.tab_all.setChecked(self.view == "all")
        self.tab_fav.setChecked(self.view == "fav")
        self.tab_set.setChecked(False)
        self._sync_tab_icons()
        self.thumb_area.show()
        self.settings_area.hide()
        if not v:
            self.title.setText("还没有收藏壁纸")
            self.title.setFixedHeight(30)
            self.date.setText("在「每日壁纸」中点「收藏」按钮")
            self.date.show()
            self.photo.clear()
            self.photo_fav.hide()
            self.photo_story.hide()
            self.photo_date.hide()
            self.photo_name.hide()
            self.photo_res.hide()
            self.prev.setEnabled(False)
            self.next.setEnabled(False)
            self._clear_thumbs()
            return
        if self.cur >= len(v):
            self.cur = len(v) - 1
        # 收藏增删等导致列表变化时，同步记住当前项，保证视图记忆不漂移。
        self._remember_cur()
        it = v[self.cur]
        d = it.get("d", "")
        is_local = d.startswith("local_")
        # 壁纸名称移到大图预览底部居中显示（时间与收藏按钮之间），
        # 只显示名称本身，不再带「N 天前 / 收藏 / 本地」等前缀。
        # 0.2.81 设计稿：缩略图区上方显示「壁纸库 N 张 / 收藏库 N 张」，
        # 「壁纸库」用主文字色 12px 粗体、数量用次要文字色 10px 常规，
        # 与设计稿的两级文字一致（此前整行同色同号，读起来像一句普通说明）。
        head = "壁纸库" if self.view == "all" else "收藏库"
        _tc = getattr(self, "c", LIGHT)
        # 两段之间留出清晰间距：rich text 里一个 &nbsp; 仅约 3px 且会被字距吃掉，
        # 用两个不换行空格把「壁纸库」和「24 张」分开，避免挤在一起。
        self.title.setText(
            '<span style="color:%s;font-size:12px;font-weight:700;">%s</span>'
            '<span style="color:%s;font-size:10px;font-weight:400;">&nbsp;&nbsp;%d 张</span>'
            % (_tc["text"], head, _tc["muted"], len(v)))
        # 标题文字下移 4px：给 QLabel 加顶部 padding，同时把控件高度 18→22，
        # 只挪文字墨迹，不影响下方缩略图网格的布局与固定高度。
        self.title.setFixedHeight(22)
        self.date.hide()
        self.photo_name.setText(it.get("t", ""))
        # 副信息：拍摄地（copyright）· 日期，设计稿是一行小字。
        place = (it.get("c", "") or "").strip()
        date_s = wallpaper_date_text(d)
        # 本地图没有拍摄地描述：左侧只显示保存日期；右侧显示实际分辨率。
        sub = date_s if is_local else " · ".join(x for x in (place, date_s) if x)
        self._set_sub_text(sub or "本地壁纸")
        pm0 = self.pix_cache.get(d) if is_local else None
        self.photo_res.setText(
            ("%d × %d" % (pm0.width(), pm0.height())) if pm0 else
            ("" if is_local else "3840 × 2160"))
        self.photo_fav.set_on(bool(it.get("f")))
        self.photo_fav.show()
        # 到头灰透；收藏随机模式下两侧都可用（顺序/保持不变仍按顺序）。
        self._update_nav_enabled()
        # 问号只在有故事链接的必应图上出现；本地导入图没有故事，直接隐藏。
        self.photo_story.setVisible(bool(it.get("s")) and not is_local)
        # 批量刷新缩略图网格：先关更新，整批卡片建好后再一次性重绘，
        # 避免逐张 addWidget 触发中间绘制造成切标签时顿一下。
        self.setUpdatesEnabled(False)
        try:
            self._render_thumbs()
        finally:
            self.setUpdatesEnabled(True)
        self._load_main()
        QTimer.singleShot(0, self.apply_current)
        # 布局在事件循环里才稳定：延迟重算大图尺寸并重新摆放叠层，
        # 避免切视图瞬间 stage 尺寸不对导致大图缩成小图/叠层错位。
        QTimer.singleShot(0, self._reapply_photo_size)
        QTimer.singleShot(0, self._place_nav)
        # 从功能设置切回时 stage 刚 show()，第一轮 0ms 仍可能拿到设置页压缩后的
        # 59px；等布局真正稳定后再补一次，否则大图会永久停在细带状态。
        QTimer.singleShot(150, self._reapply_photo_size)
        QTimer.singleShot(150, self._place_nav)
        # 空闲预取另一视图的当前大图：第一次切标签时不再同步下载/解码 4K 原图。
        QTimer.singleShot(0, self._prefetch_other_view_main)

    def _prefetch_other_view_main(self):
        """后台预取另一标签当前壁纸原图，只入缓存不改显示。

        目标按该视图记忆的壁纸 id 定位（与 _restore_cur 一致），没记忆就取
        最后一张；已在缓存或在途的直接跳过，避免重复下载。
        """
        if self.view not in ("all", "fav"):
            return
        other = "fav" if self.view == "all" else "all"
        v = [x for x in self.items
             if (bool(x.get("f")) if other == "fav"
                 else not str(x.get("d", "")).startswith("local_"))]
        if not v:
            return
        target = self.cur_id.get(other)
        it = next((x for x in v if x.get("i") == target), None) or v[-1]
        key, idx = it.get("d", ""), it.get("i", 0)
        if not key or key in self.pix_cache or key in self._main_prefetch_inflight:
            return
        self._main_prefetch_inflight.add(key)
        self._thumb_pool.start(MainImagePrefetchTask(idx, key, self._main_signals))

    def _on_main_prefetched(self, key, qimage):
        """预取完成（主线程）：仅入缓存，当前显示的图绝不被换掉。"""
        self._main_prefetch_inflight.discard(key)
        if qimage.isNull():
            return
        pm = QPixmap.fromImage(qimage)
        if not pm.isNull():
            self.pix_cache[key] = pm

    def _clear_thumbs(self):
        while self.thumb_layout.count():
            item = self.thumb_layout.takeAt(0)
            w = item.widget()
            if w:
                w.setParent(None)
                w.deleteLater()
        self.thumb_cards = []
        self._card_by_key = {}

    def _thumb_avail_width(self):
        """缩略图区可用宽度的稳定来源。

        窗口是 setFixedSize(WIN_W, WIN_H)，bar 左右各留 GUTTER，且缩略图
        滚动条策略为 AlwaysOff，故宽度恒为 WIN_W - 2*GUTTER。
        不能用 thumb_area.viewport().width()：首次 _render 发生在 show() 之前，
        那时 viewport 还没布局，实测返回 638 而不是真实的 380，卡片会按错误
        宽度排列；而唯一能纠正宽度的 _relayout_thumbs 挂在 _place_nav 末尾，
        大图没加载完时 _place_nav 提前 return，导致首次打开一直错位、
        重新打开才正常（并伴随二次重排的卡顿）。
        """
        return WIN_W - 2 * GUTTER

    def _render_thumbs(self):
        self._clear_thumbs()
        v = self.visible()
        # 每行固定 4 张，宽度按 4 列平分可用宽度；缩略图固定四行，纵向滚动。
        # 宽度用稳定常量，不用未布局的 viewport（见 _thumb_avail_width）。
        tw, th, content_h = _thumb_metrics(self._thumb_avail_width())
        self.thumb_w = tw
        self.thumb_h = th
        self.thumb_load_w = max(96, tw * 2)   # 后台按 2 倍分辨率加载，视觉无损
        # 四行内容固定高，与设置区严格一致；内容超出时纵向滚动。
        self.thumb_area.setFixedHeight(getattr(self, "bar_content_h", content_h))
        cards = []
        # 弹窗只建占位卡片（pm=None 画底色）。每次重绘递增 gen，
        # 切视图后旧任务的结果一律丢弃，避免回填到错卡片。
        self._thumb_gen += 1
        gen = self._thumb_gen
        # 代数切换：旧任务结果作废，必须先清空在途标记。否则上一轮 render
        # 提交的 key 仍占着 _thumb_inflight，新一轮 _ensure_thumb_tasks 会跳过
        # 它们；旧任务回来又因 gen 不匹配被丢弃 —— 卡片永久空白，直到关闭
        # 面板重开才重新加载（收藏库旧壁纸偶发空白的根因）。
        self._thumb_inflight.clear()
        for k, it in enumerate(v):
            key = it.get("d", "")
            pm = self.thumb_cache.get(key)
            fav = bool(it.get("f"))
            # 心形角标：每日壁纸只给已收藏的显示（点它可取消收藏）；
            # 我的收藏整页不显示（列表本身就是收藏，无需再标记）。
            show_fav = (self.view == "all" and fav)
            card = ThumbCard(pm, k == self.cur, fav, self.c,
                             lambda kk=k: self._on_thumb_click(kk),
                             lambda ii=it.get("i"): self.toggle_fav_by_index(ii),
                             show_fav=show_fav)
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
        # 后台结果按 key 回填：索引化后从 O(n²) 线性扫描降为 O(1) 定位。
        self._card_by_key = {
            c.property("it").get("key", ""): c
            for c in self.thumb_cards if c.property("it").get("key", "")
        }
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
        if gen != self._thumb_gen:
            # 视图已切换，丢弃旧结果；不动在途标记——新一轮渲染已清空整集，
            # 此处若 discard 会误删同 key 的新任务标记，导致重复提交。
            return
        self._thumb_inflight.discard(key)
        pm = QPixmap.fromImage(qimage)
        if pm.isNull():
            return
        self.thumb_cache[key] = pm
        card = self._card_by_key.get(key)
        if card is not None:
            it = card.property("it") or {}
            it["pm"] = pm
            card.setProperty("it", it)
            card.apply(pm, it.get("active", False), it.get("fav", False), self.c)
        # 设置页紧凑卡与壁纸库共用同一份缩略图缓存；回填后补齐那张卡。
        if (getattr(self, "view", None) == "settings"
                and getattr(self, "_cwc_key", None) == key
                and getattr(self, "_cwc_item", None) is not None):
            self._set_cwc_thumb(self._cwc_item, pm)

    def _scroll_cur_thumb(self):
        """让当前壁纸所在行进入视口：已可见就不动，否则按整行最小滚动。

        0.2.89：原来每次重绘都把当前行滚到视口正中；点缩略图设壁纸时
        那张卡本来就在眼前，却会突然跳一下。现在先判断是否完整可见——
        点击场景必然可见，直接 return；只有切标签/翻页导致当前行跑出
        视口时才滚动，且滚动量恒为行高整数倍，不会露出被切掉半行的卡。
        """
        bar = self.thumb_area.verticalScrollBar()
        # 以「当前显示的壁纸」为准定位：收藏页常常只收藏、没在收藏视图里
        # 点过「设为壁纸」，后端 fav_pick 仍是 -1；旧逻辑据此把它当成未设置，
        # 缩略图永远跳回顶部，而每日壁纸有 daily_pick 所以正常。
        # 只有确实没有可定位的当前项（空列表/越界）才回到头部。
        if not (0 <= self.cur < len(self.thumb_cards)):
            bar.setValue(0)
            return
        row_h = max(1, self.thumb_h + THUMB_GAP)
        row = self.cur // THUMB_COLS
        first = int(bar.value() // row_h)
        # 视口高度不是行高整数倍（底部留了 6px），用 ceil 才是能完整
        # 看到的行数：4 行内容 196px < 视口 202px，末行不会被切掉。
        view_h = self.thumb_area.viewport().height()
        rows_in_view = max(1, (view_h + row_h - 1) // row_h)
        if first <= row < first + rows_in_view:
            self._scroll_retry = 0
            return   # 已经能看到：保持原位，点缩略图设壁纸不跳动
        # 只滚到「刚好能看到」：在上方就让它当第一行，在下方就当最后一行。
        target = row if row < first else row - rows_in_view + 1
        bar.setValue(max(0, min(int(target * row_h), bar.maximum())))
        # 0.2.90：切标签后首次 _render 走 QTimer(0)，此时 thumb_layout 尚未完成
        # 布局，bar.maximum() 还停留在上一视图的小值（甚至 0）。收藏上百张时
        # 目标行被 clamp 到顶部，缩略图定位不到当前壁纸；每日壁纸只有几行看不出。
        # 布局稳定后 maximum 才反映真实内容高度，延迟重试直到目标行真正可见。
        now_first = int(bar.value() // row_h)
        if not (now_first <= row < now_first + rows_in_view):
            tries = getattr(self, "_scroll_retry", 0)
            if tries < 12:
                self._scroll_retry = tries + 1
                QTimer.singleShot(60, self._scroll_cur_thumb)

    def _on_thumb_click(self, k):
        if 0 <= k < len(self.visible()):
            self.cur = k
            self._remember_cur()
            self._render()

    def _import_local(self):
        """从「我的收藏」末尾的 + 框调用 deepin 系统原生文件管理器一次多选导入。"""
        def do_import(paths):
            try:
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
            # 本地壁纸分辨率按真实图片尺寸回显（缓存命中时这里也能补上）。
            if key.startswith("local_"):
                self.photo_res.setText("%d × %d" % (pm.width(), pm.height()))
                QTimer.singleShot(0, self._place_nav)
            self._set_photo(pm, key)
        elif retry:
            # 和浏览器版一致：图片加载失败稍后重试，避免永久空白
            QTimer.singleShot(1200, lambda: self._load_main(False))

    def _set_photo(self, pm, key=None):
        # 关键：切视图时 QStackedWidget/show-hide 后布局尚未重排，此时 stage.size()
        # 可能还是旧值（实测 fav 切换瞬间只有 56px，导致大图被缩成 26x36，
        # 且 _photo_render_key 记住错尺寸后永久不再重算 = 用户看到的「小图」）。
        # 先强制根布局生效，确保拿到最终尺寸。
        if self.layout() is not None:
            self.layout().activate()
        if self.stage.layout() is not None:
            self.stage.layout().activate()
        st = self.stage.size()
        # 省掉重复缩放：图和 stage 尺寸都没变时直接跳过（_render 多次调用同一张图
        # 时不必反复做 SmoothTransformation + 渐变 + 圆角这类 CPU 密集操作）。
        # 必须与 _reapply_photo_size 用同一套「宽高同时达标」判断：切视图瞬间
        # layout 未按最终尺寸重排时，旧代码用 or 会让大图永久卡成细带。
        iw0, ih0 = getattr(self, "_img_rect", (0, 0))
        expect_w0 = max(1, st.width() - 2 * GUTTER)
        expect_h0 = max(1, st.height() - 2 * BIG_PAD_V)
        if (getattr(self, "_photo_render_key", None) == (key, st.width(), st.height(),
                self.c.get("radius_photo", 14)) and iw0 >= expect_w0 * 0.9
                and ih0 >= expect_h0 * 0.9 and self.photo.pixmap() is not None):
            QTimer.singleShot(0, self._place_nav)
            return
        # 0.2.89：大图改为 16:9 完整显示（不再裁切源图）。卡片框 332×187，
        # 16:9 源图按宽度铺满 → 332×187（332×9/16=186.75→187），正好贴满无留白；
        # _place_nav 会把图片在 stage 里居中。
        target_w = max(1, st.width() - 2 * GUTTER)
        target_h = max(1, st.height() - 2 * BIG_PAD_V)
        scaled = pm.scaled(target_w, target_h,
                           Qt.KeepAspectRatio, Qt.SmoothTransformation)
        # 0.2.81 设计稿：大图卡圆角 14 + 底部约 76px 轻黑渐变，用于托住白色叠字。
        # 顺序必须是「先渐变、后圆角」：早期先 rounded_pixmap 再在原图上 fillRect，
        # 渐变会把四角刚刚裁掉的透明区重新填成半透明黑，左下/右下出现方块缺口。
        fade_h = min(84, max(1, int(scaled.height() * 0.42)))
        grad = QLinearGradient(0, scaled.height() - fade_h, 0, scaled.height())
        grad.setColorAt(0.0, QColor(0, 0, 0, 0))
        grad.setColorAt(1.0, QColor(0, 0, 0, 165))
        g = QPainter(scaled)
        g.setRenderHint(QPainter.Antialiasing)
        g.fillRect(QRectF(0, scaled.height() - fade_h, scaled.width(), fade_h), grad)
        g.end()
        decorated = rounded_pixmap(scaled, self.c.get("radius_photo", 14))
        self.photo.setPixmap(decorated)
        self._img_rect = (scaled.width(), scaled.height())
        # 记录本次渲染的图与尺寸，供 _reapply_photo_size 幂等短路：
        # 缩放 + 圆角是 CPU 密集操作，窗口固定尺寸时重复做纯属浪费。
        self._photo_render_key = (key, st.width(), st.height(),
                                  self.c.get("radius_photo", 14))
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
        # 0.2.83：箭头墨迹左右边缘与底部壁纸名/分辨率的左右边缘对齐。
        # 36px 按钮内箭头墨迹约居中，左右各留 ~14px；所以按钮贴图片边缘即可。
        inset = 0
        prev_x = left + inset
        next_x = left + iw - inset - self.next.width()
        self.prev.move(prev_x, cy - half)
        self.next.move(next_x, cy - half)
        fs = self.photo_fav_size
        # 设计稿：顶部左右对称，左上壁纸故事问号、右上收藏心形（不再放右下）。
        # 两者同一水平线、等距内缩，尺寸一致。
        self.photo_story.move(left + 10, top + 10)
        self.photo_fav.move(left + iw - fs - 10, top + 10)
        # 底部渐变叠字：壁纸名（大号）在左下，副信息紧贴其下，分辨率右下。
        # 设计稿实测：文字左边缘距图边 15-16px、副信息字底距图边约 17px；
        # 旧版横向 12px、纵向 12px，导致整体偏左、偏下 10px 左右。
        pad_x = 14
        pad_bottom = 22
        name_h, sub_h = 24, 16
        sub_y = top + ih - pad_bottom - sub_h
        # 壁纸名与副信息分别对齐设计稿墨迹（实测标题 y211-228、副信息 y236-244）；
        # 18px 粗体的字盒留白比 10px 副信息大，不能共用同一个 +N 偏移。
        name_y = sub_y - name_h
        text_w = iw - pad_x * 2
        self.photo_name.setFixedWidth(text_w)
        self.photo_name.move(left + pad_x, name_y)
        # 分辨率独占右侧宽度，版权行只占剩余空间：长版权不会再压到 3840×2160。
        res_text = self.photo_res.text()
        res_w = self.photo_res.fontMetrics().width(res_text) if res_text else 0
        sub_gap = 8 if res_w else 0
        sub_w = max(40, text_w - res_w - sub_gap)
        self.photo_date.setFixedWidth(sub_w)
        self.photo_date.move(left + pad_x, sub_y)
        self.photo_res.setFixedWidth(max(1, res_w))
        self.photo_res.move(left + iw - pad_x - res_w, sub_y)
        self._sub_avail = sub_w
        self._refresh_sub_text()
        self.prev.raise_()
        self.next.raise_()
        self.photo_fav.raise_()
        self.photo_story.raise_()
        self.photo_name.raise_()
        self.photo_date.raise_()
        self.photo_res.raise_()
        # 0.2.82：大图左右翻页箭头回归（每日壁纸 / 我的收藏）。
        # 按钮落在图片内部、垂直居中；设置页 stage 隐藏时自然不带箭头。
        show_nav = self.view in ("all", "fav") and bool(self.current_item())
        self.prev.setVisible(show_nav)
        self.next.setVisible(show_nav)
        if self.current_item() or self.view == "settings":
            self.photo_fav.show()
            if self.photo_name.text():
                self.photo_name.show()
            if self.photo_date.text():
                self.photo_date.show()
            if self.photo_res.text():
                self.photo_res.show()
        # 下方栏保持与旧版一致的固定 10px 左右留白：不再跟着大图边缘漂移，
        # 否则图片高度受限时文字和缩略图两侧会多出几十像素空白。
        # 需要先让布局生效，再按实际视口宽度校准缩略图张数。
        self._relayout_thumbs()

    # ---------- 版权行走马灯 ----------
    def _set_sub_text(self, text):
        """设置大图副信息，并拆出「中文静态前缀 + 英文滚动尾巴」。"""
        text = text or ""
        m = re.search(r"[A-Za-z]", text)
        if m and m.start() > 0:
            cut = m.start()
            # © 是英文署名的起始标记，跟着英文一起滚，避免首段留下「©  」空档。
            cpos = text.rfind("©", 0, cut)
            if cpos >= 0:
                cut = cpos
            self._sub_prefix, self._sub_tail = text[:cut], text[cut:]
        else:
            self._sub_prefix, self._sub_tail = "", text
        self._sub_offset = 0
        self._refresh_sub_text()

    def _refresh_sub_text(self):
        """按当前可用宽度渲染副信息：英文过长时逐字滚动，中文始终不动。"""
        if self.stage.isHidden() and self._sub_timer.isActive():
            self._sub_timer.stop()
        fm = self.photo_date.fontMetrics()
        avail = max(40, getattr(self, "_sub_avail", 0) or self.photo_date.width())
        prefix, tail = self._sub_prefix, self._sub_tail
        prefix_w = fm.width(prefix)
        if prefix_w > avail - 16:
            prefix = fm.elidedText(prefix, Qt.ElideRight, max(16, avail - 16))
            prefix_w = fm.width(prefix)
        room = max(1, avail - prefix_w)
        if not tail or fm.width(tail) <= room:
            self.photo_date.setText(prefix + tail)
            if self._sub_timer.isActive():
                self._sub_timer.stop()
            return
        # 尾巴循环滚动：取 tail + 空格后从头截取，保证首尾衔接不跳字。
        # 原实现每次截 1 字符都重测一次整串宽度（O(n²) 次 QFontMetrics.width），
        # 200ms 定时器下长英文署名会连续测量几十次。改为二分找最大可显示前缀：
        # 仍用 fm.width(整串前缀) 测量，行为与原版完全一致，测量次数降到 O(log n)。
        loop = tail + "    "
        start = self._sub_offset % len(tail)
        shown = (loop + loop)[start:start + len(loop)]
        lo, hi = 0, len(shown)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if fm.width(shown[:mid]) <= room:
                lo = mid
            else:
                hi = mid - 1
        shown = shown[:lo] or shown[:1]
        self.photo_date.setText(prefix + (shown or tail[0]))
        if not self.stage.isHidden() and not self._sub_timer.isActive():
            self._sub_timer.start()

    def _tick_sub_marquee(self):
        if self.isHidden() or self.stage.isHidden():
            self._sub_timer.stop()
            return
        self._sub_offset += 1
        self._refresh_sub_text()

    # ---------- 设置页紧凑卡名称字体自适应 ----------
    def _fit_cwc_name(self):
        """长名称逐级缩小字号，保证在卡片宽度内完整显示（不裁切、不滚动）。

        QSS 基准 13px（见 QLabel#cwcname）；内联样式只覆盖 font-size，
        颜色/字重仍走主题样式。label 横向已设 Expanding，宽度恒定，
        缩字号不会反过来把文字列压窄。
        """
        self.cwc_name.setStyleSheet("")
        text = self.cwc_name.text()
        if not text:
            return
        avail = max(24, self.cwc_name.width())
        base = 13   # 与 QSS 的 QLabel#cwcname font-size 保持一致
        for size in range(base, 9, -1):
            f = QFont(self.cwc_name.font())
            f.setPixelSize(size)
            if QFontMetricsF(f).width(text) <= avail:
                if size != base:
                    self.cwc_name.setStyleSheet("font-size:%dpx;" % size)
                return
        # 极端长名兜底：9px 也不能保证全放下，但不让它无限缩到看不清。
        self.cwc_name.setStyleSheet("font-size:9px;")

    def _relayout_thumbs(self):
        v = self.visible()
        if not v or not self.thumb_cards:
            return
        # 与 _render_thumbs 用同一个稳定宽度：首次渲染已按真实宽度建卡，
        # 这里算出的 tw 必然相同，直接短路返回，不再二次重排/缩放图片造成卡顿。
        tw, th, content_h = _thumb_metrics(self._thumb_avail_width())
        if tw == self.thumb_w:
            return
        self.thumb_w = tw
        self.thumb_area.setFixedHeight(getattr(self, "bar_content_h", content_h))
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
            key_same = getattr(self, "_photo_render_key", None) == (
                key, st.width(), st.height(), self.c.get("radius_photo", 14))
            # 即便 key 相同，也要核对实际渲染尺寸：切视图瞬间 layout 未生效时
            # _set_photo 曾按错误的 56px 高度缩放，key 却记成当时的 stage 尺寸，
            # 之后 stage 恢复但 key 一致导致短路，大图卡成小图。这里按当前 stage
            # 应有尺寸反算，发现不符就强制重算。
            iw, ih = getattr(self, "_img_rect", (0, 0))
            expect_w = max(1, st.width() - 2 * GUTTER)
            expect_h = max(1, st.height() - 2 * BIG_PAD_V)
            # 宽高必须「同时」达标：从功能设置切回时 stage 先被隐藏再显示，
            # 首次 _set_photo 可能按压缩后的 49px 高度缩放，而宽度 412px 正常；
            # 旧写法用 or，宽度达标就短路，大图永远卡成一条细带、叠字跑出画面。
            size_ok = (iw >= expect_w * 0.9 and ih >= expect_h * 0.9)
            if key_same and size_ok:
                return  # 图和尺寸都没变，跳过重复缩放
            self._set_photo(cached, key)
        elif self.photo.pixmap() is not None and not self.photo.pixmap().isNull():
            # 缓存里没有当前视图的图（如从设置页切回收藏），但上一视图的图仍在
            # label 上：stage 尺寸刚恢复，按新尺寸重新摆放，避免大图空白/错位。
            pm = self.photo.pixmap()
            self._set_photo(pm, None)

    def paintEvent(self, e):
        """自绘窗口四角圆角底：抗锯齿边缘，替代 setMask 二值遮罩的毛刺。

        只画根背景（主题色 bg），子控件各自透明叠在上面；四角超出圆角的
        区域保持透明，窗口形状由系统按透明像素呈现，边缘平滑无阶梯。
        """
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        path = QPainterPath()
        r = self.c.get("radius", 8)
        path.addRoundedRect(QRectF(0, 0, self.width(), self.height()), r, r)
        p.fillPath(path, QBrush(QColor(self.c["bg"])))
        p.end()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._reapply_photo_size()

    # ---------- 交互 ----------
    def _nav_target(self, step, n):
        """箭头目标序号：每日壁纸永远顺序前后；我的收藏服从「更换方式」。

        顺序 / 保持不变都按前后顺序走；随机则左右箭头都换一张不同的壁纸。
        """
        if n <= 1:
            return self.cur if 0 <= self.cur < n else None
        if self.view == "fav" and getattr(self.set_mode, "value", "order") == "random":
            # 均匀落在除当前项之外的 n-1 张上，不重复抽到当前这张。
            i = random.randrange(n - 1)
            return i if i < self.cur else i + 1
        return self.cur + step

    def _update_nav_enabled(self):
        """顺序模式到头灰透；随机模式只要不止一张就双侧可用。"""
        n = len(self.visible())
        rnd = (self.view == "fav" and n > 1 and
               getattr(self.set_mode, "value", "order") == "random")
        self.prev.setEnabled(n > 1 and (rnd or self.cur > 0))
        self.next.setEnabled(n > 1 and (rnd or self.cur < n - 1))

    def go(self, step):
        v = self.visible()
        if not v:
            return
        nxt = self._nav_target(step, len(v))
        if nxt is not None and nxt != self.cur:
            self.cur = nxt
            self._remember_cur()
            self._render()
            QTimer.singleShot(0, self._scroll_cur_thumb)

    def _sync_tab_icons(self):
        """三段导航：选中图标与文字同用主题强调色，未选中用次要色，hover 用文字色。"""
        tint = self.c.get("muted")
        # 0.2.89：选中图标源 PNG 是写死的 #308CC6，主题换成紫/青绿后
        # 会出现「蓝图标 + 紫文字」。按当前 accent 重染，和 #tab:checked 一致。
        accent = self.c.get("accent")
        # hover 时文字走 QSS 的 text 色（#tab:hover { color:text }），
        # 图标也要用同色重染，否则只有文字亮、图标不变。
        hover_color = self.c.get("text")
        # 0.2.99：窗口级 #tab:checked 的 color 只在样式表首次 polish 时定下。
        # 启动时 apply_theme 连跑两次（先默认蓝、后偏好主题色），第二次的
        # :checked 文字色被 Qt 丢弃 → 图标已是主题色、文字仍停在蓝色。
        # 这里把三态文字色直接钉在每个 tab 上，和图标同一次刷新，保证
        # 「图标 + 字体颜色」始终跟随主题色一起变化。
        tab_ss = (
            "QPushButton#tab { color:%s; }"
            "QPushButton#tab:hover { color:%s; }"
            "QPushButton#tab:checked { color:%s; font-weight:500; }"
            % (tint, hover_color, accent))
        for tab in (self.tab_all, self.tab_fav, self.tab_set):
            name = getattr(tab, "_icon_name", None)
            if not name:
                continue
            tab.setStyleSheet(tab_ss)
            # 主题切换时复用缓存里的染色图，避免在 paint 路径里反复合成。
            off = QIcon(icon_pixmap(name, 18, tint, dy=1))
            on_name = getattr(tab, "_icon_on_name", name)
            on = QIcon(icon_pixmap(on_name, 18, accent, dy=1))
            hov = QIcon(icon_pixmap(name, 18, hover_color, dy=1))
            tab._icon_off = off
            tab._icon_on = on
            tab._icon_hover = hov
            tab.setIcon(self._tab_icon_for(tab))

    def _tab_icon_for(self, tab):
        """按 checked / hover 状态选图标：选中>hover>默认。"""
        if tab.isChecked():
            return tab._icon_on
        if getattr(tab, "_hovered", False):
            return getattr(tab, "_icon_hover", None) or tab._icon_off
        return tab._icon_off

    def switch_view(self, v):
        # 重复点已选中的 tab：先强制同步选中态和图标。
        # 之前只靠 clicked 连接的 _do_switch_view 在 v==self.view 时提前 return，
        # 图标不会重染；而 checkable 按钮被再次点击会 uncheck，文字发黑、图标不变。
        for tab, key in ((self.tab_all, "all"), (self.tab_fav, "fav"),
                         (self.tab_set, "settings")):
            tab.setChecked(key == v)
        self._sync_tab_icons()
        # 0.2.87：快速连点多个 tab 时，只让最后一次真正渲染。
        # 之前每次点击都同步跑 _render（重建缩略图 + 缩放大图），连点会卡住 UI。
        # 用单一 timer + restart：连点的中间目标直接丢弃，16ms 静默后才执行。
        if not hasattr(self, "_switch_timer"):
            self._switch_timer = QTimer(self)
            self._switch_timer.setSingleShot(True)
            self._switch_timer.timeout.connect(self._do_switch_view)
        self._switch_target = v
        self._switch_timer.start(16)

    def _do_switch_view(self):
        v = getattr(self, "_switch_target", None)
        if not v or v == self.view:
            return
        if self.view != "settings":
            self._remember_cur()
            # 记住进入设置前的视图：设置页大图沿用该视图的预览图与样式，
            # 用户「之前设置的是每日壁纸就显示每日壁纸、是收藏就显示收藏」。
            self._view_before_settings = self.view
        self.view = v
        self._visible_cache = None
        # 底部 tab 切「每日壁纸/我的收藏」后，立即按目标视图刷新功能设置页的
        # 更换方式/更换频率显隐；否则显隐停留在上次 /prefs 回填的旧值，
        # 出现「切到每日壁纸却仍显示轮播设置 / 切到收藏却不显示」的偶发错位。
        if v in ("all", "fav"):
            self._sync_wallpaper_settings_visibility()
        # 设置视图不动壁纸选中项、不改桌面壁纸；返回时恢复原视图的选中项与样式。
        if v != "settings":
            self._restore_cur()
        # 点「每日壁纸/我的收藏」标签时恢复该模式上次设的壁纸：
        # 后端记住了每个标签各自「设为壁纸」的 index（重启后仍保留）。
        # 有记忆 → 定位到那张并触发 /set 真的换桌面壁纸；
        # 没记忆 → 只切画廊，不换壁纸（抑制这次 _render 触发的 apply_current）。
        if v in ("all", "fav"):
            self._switch_restore_wallpaper(v)
        self._render()

    def _switch_restore_wallpaper(self, view):
        """切标签 = 恢复到该标签之前的设置（壁纸 + 每日开关状态）。

        本质（用户定义）：每个标签记住自己的完整设置。收藏模式下每日壁纸不生效，
        所以切到收藏联动关闭每日开关；切回每日则恢复离开前的开关状态。
        开关联动与「有无壁纸记忆」无关，切标签必做。返回是否恢复了壁纸。
        """
        # 1) 每日开关状态联动（必做，与壁纸记忆无关）
        try:
            if view == "fav":
                # 切到收藏：先备份当前每日开关状态，再关闭（不动壁纸本体）。
                http_json("/dailymode/leave-fav")
            else:
                # 切回每日：静默恢复离开前的开关状态（不触发换当日壁纸）。
                # 壁纸本体由下面的 apply_current 用 daily_pick 恢复。
                http_json("/dailymode/restore")
        except Exception:
            pass

        # 2) 壁纸恢复：读该标签记忆的 index
        pick = -1
        try:
            picks = http_json("/viewpick") or {}
            pick = int(picks.get("fav" if view == "fav" else "daily", -1))
        except Exception:
            pass
        if pick is None or pick < 0:
            # 该标签从没设过壁纸：只切画廊，不换壁纸。
            self._suppress_apply = True
            return False
        # 在目标视图的可见列表里定位这张记忆壁纸。
        v_items = self.visible()
        pos = next((k for k, x in enumerate(v_items) if x.get("i") == pick), -1)
        if pos < 0:
            # 记忆的壁纸已不在该视图（如取消收藏/被删）：只切画廊。
            self._suppress_apply = True
            return False
        self.cur = pos
        self._remember_cur()
        # 强制 apply_current 真的执行：即使这张恰好是 last_applied，也重设一次，
        # 确保桌面壁纸与标签一致（/set 带 view=view 会同步 pick）。
        self.last_applied = -1
        return True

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
        self._visible_cache = None
        # 收藏增删会改变收藏视图的成员，按 id 重新定位，避免位置对不上壁纸。
        self._restore_cur()
        self._render()
        self.toast("已保存到收藏夹" if fav else "已取消收藏")

    def open_story(self):
        it = self.current_item()
        if it and it.get("s"):
            QDesktopServices.openUrl(QUrl(it["s"]))

    def apply_current(self):
        # 切标签但目标模式没有记忆时，只切画廊不换壁纸：消费掉抑制标志。
        if getattr(self, "_suppress_apply", False):
            self._suppress_apply = False
            return
        v = self.visible()
        if not v or self.applying:
            return
        it = v[self.cur] if 0 <= self.cur < len(v) else None
        if not it or it.get("i") == self.last_applied:
            return
        self.applying = True
        # 0.2.87：后端 set_wallpaper 会写桌面壁纸（下载/文件 IO/系统调用），
        # 放到线程池执行，切页/滚轮切换不再卡 UI；结果回主线程再更新状态。
        self._set_req_id += 1
        rid = self._set_req_id
        self._last_set_req_idx = it.get("i")
        self._http_pool.start(HttpJsonTask(
            "/set/%d?quiet=1&view=%s" % (it.get("i"), self.view),
            rid, self._http_signals))

    def _on_set_wall_done(self, req_id, ok, data):
        # 丢弃过期请求：用户快速切换时只有最后一次的结果该生效。
        if req_id != self._set_req_id:
            return
        self.applying = False
        if ok:
            v = self.visible()
            now = v[self.cur] if 0 <= self.cur < len(v) else None
            # 记住实际提交的那张（请求发出时的目标），不是回调时的当前项；
            # 期间用户又切了的话 apply_current 已带新 req_id 在途，旧结果只是丢弃。
            self.last_applied = getattr(self, "_last_set_req_idx", -1)
            if now and now.get("i") != self.last_applied:
                QTimer.singleShot(0, self.apply_current)
        else:
            QTimer.singleShot(900, self.apply_current)

    def toast(self, msg):
        self.toast_text.setText(msg)
        self.toast_lbl.adjustSize()
        # 0.2.81：底部导航高 38px，toast 抬到导航上方避免遮挡。
        self.toast_lbl.move((self.width() - self.toast_lbl.width()) // 2,
                            self.height() - self.toast_lbl.height() - 52)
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
        if IS_WIN:
            # Windows 下 Qt 的 availableGeometry 已排除任务栏，无需 fork xprop/wmctrl。
            bottom = self.app.primaryScreen().availableGeometry().bottom() + 1
            self._workarea_bottom = (bottom, now)
            return bottom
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
                    _, y0, w0, h0 = map(int, parts[2:6])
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
            if self.view != "settings":
                self._remember_cur()
            self.view = view
            self._visible_cache = None
            if view != "settings":
                self._restore_cur()
            # 与底部 tab 切换一致：视图变了就同步设置页显隐/下拉回显。
            if view in ("all", "fav") and hasattr(self, "set_source"):
                self._sync_wallpaper_settings_visibility()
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
        if cur_wall_id >= 0 and view != "settings":
            self._focus_wallpaper(cur_wall_id)
        if view in ("all", "fav"):
            QTimer.singleShot(0, self._scroll_cur_thumb)
        # 直接定位 + 显示，不再用 60ms 延迟等 WM：无框窗口 frame 偏移固定，
        # 进程启动时已采样工作区，定位无需 fork；下一次事件循环再校准一次即可。
        self._place_window()
        self.show()
        self.raise_()
        self.activateWindow()
        # 天气浮层带 WindowStaysOnBottomHint，画廊 raise_() 后自然盖在它之上，
        # 无需再 lower()（lower 会把天气压到桌面壁纸以下导致看不见）。
        QTimer.singleShot(0, self._place_window)
        # show 后 stage 才完成最终布局；补一次按真实尺寸重设大图，避免刚启动时大小不对。
        QTimer.singleShot(0, self._reapply_photo_size)
        # 工具窗口不进任务栏：窗口 ID 不变，skip_taskbar 属性只设一次，
        # 避免每次弹出都 fork wmctrl 拖慢速度。
        if not IS_WIN and not self._taskbar_set:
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
        # 给 600ms 宽限；之后唤回很快，用 60ms 保持点外部关闭跟手。
        grace = 0.6 if not self._ever_shown else 0.06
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
            return False
        if idx == self.cur:
            # 已经对准当前壁纸：只需同步记忆，不必重复渲染
            self._remember_cur()
            return True
        self.cur = idx
        self._remember_cur()
        self._render_thumbs()
        self._load_main()
        self._scroll_cur_thumb()
        # 让 last_applied 与当前壁纸对齐：目标就是当前壁纸，重设也是同一张，
        # 桌面视觉不变；同时避免下次切到别张时被误判成「刚应用过」。
        QTimer.singleShot(0, self.apply_current)
        return True

    def _own_popup_active(self, aw=None):
        """时间/城市弹层是独立 Qt.Tool 顶层窗口，需视为主窗口的一部分。

        点开后 activeWindow 会变成弹层、鼠标也落在主窗口之外；旧逻辑据此
        判定「主窗口失焦」并 hide()，表现为一点时间下拉软件就消失。
        """
        # QMenu.exec_() 打开的选项菜单是模态顶层窗口；它一出现主窗口就失焦，
        # 旧逻辑 150ms 后 hide() 主窗口，菜单跟着一起消失，根本点不到选项。
        if QApplication.activeModalWidget() is not None:
            return True
        cursor = QCursor.pos()
        # 所有自绘圆角下拉（更新频率/卡片风格/时间字体/字号/时间位置/收藏时间）
        # 都要算进「自己人」；原来只认 fovpreset 和城市列表，其余一展开就被关。
        # 统一收拢：RoundedCombo 的时间/字体/字号/位置下拉、SettingsSegment
        # 的壁纸仓库/更换方式等下拉都带 _popup；少一类就会一展开就被误关。
        popups = [getattr(w, "_popup", None) for w in self.findChildren(QWidget)]
        # CityListPopup 是无父对象的顶层 Qt.Tool 窗口，findChildren 找不到它。
        # 只扫描子控件会漏掉所有展开中的下拉，主窗口随后被误判失焦而 hide()，
        # 表现为「一点开菜单，整个菜单和界面一起消失」。
        popups.extend(w for w in QApplication.topLevelWidgets()
                      if isinstance(w, CityListPopup))
        popups.append(getattr(getattr(self, "set_city", None), "list", None))
        for p in popups:
            try:
                if p is None or not p.isVisible():
                    continue
                if aw is not None and _is_descendant(p, aw):
                    return True
                if p.rect().adjusted(-6, -6, 6, 6).contains(p.mapFromGlobal(cursor)):
                    return True
            except RuntimeError:
                # 弹层可能已被 Qt 回收，不能让失焦判定把整个画廊带崩。
                continue
            except Exception:
                continue
        return False

    def _win_cursor_on_own_window(self):
        """Windows：鼠标所在点的顶层窗口是否属于画廊或其自绘弹层。

        WA_TranslucentBackground 在 Windows 上是 WS_EX_LAYERED 分层窗口，
        圆角外/透明区域点击会穿透到桌面；仅用 mapFromGlobal + rect 判断会把
        穿透点击误当作「仍在画廊内」，从而不触发点外部关闭。
        """
        try:
            class _POINT(ctypes.Structure):
                _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

            u32 = ctypes.windll.user32
            pt = _POINT()
            u32.GetCursorPos(ctypes.byref(pt))
            child = int(u32.WindowFromPoint(pt))
            if not child:
                return False
            root = int(u32.GetAncestor(child, 2) or child)  # GA_ROOT
            own = {self.win_id}
            popups = [getattr(w, "_popup", None) for w in self.findChildren(QWidget)]
            popups.extend(w for w in QApplication.topLevelWidgets()
                          if isinstance(w, CityListPopup))
            popups.append(getattr(getattr(self, "set_city", None), "list", None))
            for p in popups:
                if p is None or not p.isVisible():
                    continue
                try:
                    own.add(int(p.winId()))
                except Exception:
                    continue
            return root in own or child in own
        except Exception:
            return True

    def _win_poll_outside_click(self):
        """Windows：检测「点击面板之外」，与 Linux 的点击外部关闭对齐。

        失焦（Alt+Tab、通知、其他窗口激活）不等于点击外部，不能让画廊直接消失；
        仅在真正按下鼠标且落点不在画廊/自绘弹层上时才标记待关闭。
        GetAsyncKeyState 同时看按键沿与低位的「自上次调用以来按下过」，
        避免 50ms 轮询漏掉快速点击。
        """
        try:
            u32 = ctypes.windll.user32
            u32.GetAsyncKeyState.restype = ctypes.c_short
            downs = getattr(self, "_win_mouse_down", {})
            pressed = False
            for vk in (0x0001, 0x0002):  # VK_LBUTTON, VK_RBUTTON
                st = int(u32.GetAsyncKeyState(vk)) & 0xFFFF
                down = bool(st & 0x8000)
                if (st & 0x0001) or (down and not downs.get(vk, False)):
                    pressed = True
                downs[vk] = down
            self._win_mouse_down = downs
            if pressed and not self._win_cursor_on_own_window():
                self._win_outside_click_pending = True
        except Exception:
            pass

    def _is_active(self):
        # 鼠标停在画廊窗口内 = 用户正在操作：绝不判定为失焦。
        # activateWindow() 对 Qt.Tool 窗口不总生效，仅靠 activeWindow 会在
        # deepin 首次弹出时误判失焦，导致刚打开就被 hide。
        try:
            pos = self.mapFromGlobal(QCursor.pos())
            if self.rect().adjusted(-6, -6, 6, 6).contains(pos):
                # Windows 分层窗口透明区域点击会穿透到桌面，须核实命中窗口
                if not IS_WIN or self._win_cursor_on_own_window():
                    return True
        except Exception:
            pass
        aw = QApplication.activeWindow()
        if self._own_popup_active(aw):
            return True
        if IS_WIN:
            # 实测：点桌面空白处后 GetForegroundWindow() 已是 Progman，但
            # Qt.Tool 窗口的 QApplication.activeWindow() 仍滞留在画廊自身，
            # 旧逻辑据此恒判「未失焦」，画廊偶尔不自动关闭。Windows 一律以
            # Win32 前台窗口为准，并用 WindowFromPoint 复核鼠标是否落在
            # 画廊/自绘弹层上（透明圆角点击穿透时前台窗口可能尚未切换）。
            # 注意：前台窗口变化本身只作「点击面板外」的辅助判据，单纯失焦
            # 由 _check_focus 的 _win_outside_click_pending 放行，不直接关闭。
            try:
                if int(ctypes.windll.user32.GetForegroundWindow()) == self.win_id:
                    return self._win_cursor_on_own_window()
                return False
            except Exception:
                return True
        if aw is not None and _is_descendant(self, aw):
            return True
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
            if IS_WIN:
                self._win_outside_click_pending = False
            return
        if IS_WIN:
            self._win_poll_outside_click()
        now = time.monotonic()
        if now < self._focus_grace_until:
            return
        if self._is_active():
            self._blur_since = 0.0
            if IS_WIN:
                self._win_outside_click_pending = False
            return
        if IS_WIN and not getattr(self, "_win_outside_click_pending", False):
            # 与 Linux 对齐：仅在点击面板外时关闭；Alt+Tab / 通知等单纯失焦
            # 会让 GetForegroundWindow() 改变，但不应把画廊收起。
            self._blur_since = 0.0
            return
        # 0.2.87：失焦确认从 150ms 收到 80ms，点外部关闭更跟手。
        # 单次采样仍可能撞上 WM 激活的瞬时状态，故保留「持续一段时间」判定；
        # 下拉弹层由 _own_popup_active 守卫，不会因为变快而被误关。
        if self._blur_since == 0.0:
            self._blur_since = now
            return
        if now - self._blur_since < 0.08:
            return
        self.hide()
        self.focus_timer.stop()
        self._blur_since = 0.0
        if IS_WIN:
            self._win_outside_click_pending = False

    def _defer_focus_hide(self, seconds):
        """把「失焦自动隐藏」推迟一段时间（托盘唤起 / 切风格等操作期间用）。

        画廊是 Qt.Tool 窗口，不抢焦点。托盘左键唤起面板后，鼠标仍停在托盘
        或桌面天气卡片上（面板外）；旧逻辑非首次只给 60ms 宽限，再叠加
        _check_focus 的 80ms 确认，约 220ms 就把面板秒关。用户从托盘移到
        面板往往要 300ms 以上，于是表现为「改风格/点托盘没反应、面板和卡片
        都不显示、要多点几次托盘才行」。

        这里在托盘 show/toggle 打开面板、以及切卡片风格后延长宽限，给用户
        足够时间把鼠标移进面板；一旦鼠标进入，_is_active() 仍会正常保活。
        """
        try:
            self._focus_grace_until = max(
                getattr(self, "_focus_grace_until", 0.0),
                time.monotonic() + seconds)
            self._blur_since = 0.0
        except Exception:
            pass

    def _maybe_hide_title_buttons(self):
        """鼠标离开标题栏后收起窗口按钮，让静态界面与设计稿一致。"""
        try:
            if self.titlebar.rect().contains(self.titlebar.mapFromGlobal(QCursor.pos())):
                return
        except Exception:
            pass
        self.win_min.hide()
        self.win_close.hide()

    def eventFilter(self, obj, e):
        # 0.2.89：导航 hover 时图标跟文字一起响应。QSS 的 #tab:hover 只改
        # 文字颜色，QIcon 不会变色，这里在 Enter/Leave 时换上同色重染的图标。
        # 构造期 titlebar 装了事件过滤器后、tab 尚未创建时就会收到事件，
        # 此时直接访问 self.tab_all 会抛 AttributeError 并把 PyQt 事件循环打崩
        # （面板进程 core dump，表现为点托盘打不开面板）。先判存在再比较。
        _tabs = (getattr(self, "tab_all", None), getattr(self, "tab_fav", None),
                 getattr(self, "tab_set", None))
        if None not in _tabs and obj in _tabs:
            if e.type() == QEvent.Enter:
                obj._hovered = True
                if not obj.isChecked():
                    obj.setIcon(self._tab_icon_for(obj))
            elif e.type() == QEvent.Leave:
                obj._hovered = False
                if not obj.isChecked():
                    obj.setIcon(self._tab_icon_for(obj))
        if obj is self.titlebar:
            # 构造期：titlebar 装了过滤器后、窗口按钮/定时器尚未创建，
            # 此时事件进来访问 win_min 等会 AttributeError 打崩事件循环。
            if not hasattr(self, "_title_btn_timer"):
                return super().eventFilter(obj, e)
            # 鼠标在标题栏：显出窗口按钮并重启收起定时器。
            if e.type() in (QEvent.MouseMove, QEvent.Enter):
                self.win_min.show()
                self.win_close.show()
                self._title_btn_timer.start(400)
            if e.type() == QEvent.Leave:
                self._title_btn_timer.start(0)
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

    @staticmethod
    def _parent_alive():
        """Rust 父进程还在就不允许看门狗自杀（改字体时后端线程忙不算死）。"""
        try:
            ppid = os.getppid()
            return ppid > 1 and os.path.exists("/proc/%d" % ppid)
        except Exception:
            return False

    def _check_parent(self):
        # 改字体/字号/位置会同步写后端配置并触发天气刷新；后端线程忙时
        # TCP 探测也可能瞬时失败。给 20 秒静默期 + 连续 8 次（40 秒）失败才
        # 退出；更关键的是先看父进程：只要 Rust 主程序还活着就绝不自杀。
        if time.time() < getattr(self, "_settings_busy_until", 0):
            self.fatal_ticks = 0
            return
        if self._parent_alive():
            self.fatal_ticks = 0
            return
        try:
            # 只看后端 TCP 端口是否还在监听，不再用 HTTP 响应判定父进程存活：
            # 代理、502、HTTP 层瞬时抖动都不该让常驻画廊自杀。
            s = socket.create_connection(("127.0.0.1", PORT), timeout=2)
            s.close()
            self.fatal_ticks = 0
        except Exception:
            self.fatal_ticks += 1
            if self.fatal_ticks >= 8:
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
                # 托盘/菜单唤起：必须在 show_gallery 之后设宽限，
                # 因为 show_gallery 内部会把 grace 重设成 0.06s。
                self.show_gallery(view, cur_id)
                self._defer_focus_hide(0.9)
            elif parts[0] == "toggle":
                # 左键点托盘：面板已开则收起，否则按目标视图打开。
                if self.isVisible():
                    self.hide()
                    self.focus_timer.stop()
                    self._blur_since = 0.0
                else:
                    view = parts[1] if len(parts) > 1 else "all"
                    try:
                        cur_id = int(parts[2]) if len(parts) > 2 else -1
                    except ValueError:
                        cur_id = -1
                    # 同上：必须在 show_gallery 之后设宽限（内部会重置 grace）。
                    self.show_gallery(view, cur_id)
                    self._defer_focus_hide(0.9)
            elif parts[0] == "weather":
                # 显示/隐藏桌面天气浮层，规格 big/small
                try:
                    # Rust 端 format!("{}", bool) 发的是 "true"/"false"，而旧代码
                    # 只认 "1" → 启动命令永远把 enabled 判成 false，浮层不显示。
                    # 只更新启动命令带的基础字段，不能覆盖磁盘配置里的字体/
                    # 字号/位置；否则软件重启后浮层回退默认字体（0.2.77 修复）。
                    cfg = dict(getattr(self.weather, "cfg", None) or {})
                    cfg.update({
                        "enabled": len(parts) > 1 and parts[1] in ("1", "true", "True"),
                        "size": parts[2] if len(parts) > 2 else "big",
                        "position": parts[3] if len(parts) > 3 else "top-right",
                    })
                    self.weather.cfg = cfg
                    self.weather.size_mode = cfg["size"]
                    self.weather.position = cfg["position"]
                    if self.weather.size_mode == "small":
                        self.weather.expanded = False
                        self.weather.week.hide()
                    enabled = cfg["enabled"]
                    self.weather._apply_geometry()
                    if enabled:
                        self.weather.show()
                        # 重新 map 后必须重发 BELOW，避免盖住已打开的窗口。
                        self.weather._reassert_below()
                        self.weather._load_weather()
                    else:
                        self.weather.hide()
                except Exception:
                    pass
            elif parts[0] == "weathercfg":
                QTimer.singleShot(0, self.weather.reload_cfg)
            elif parts[0] == "quit":
                QTimer.singleShot(0, self.app.quit)


def main():
    _install_exception_guard()
    if IS_WIN:
        # Qt5 默认 GDI 字体引擎在 WA_TranslucentBackground 分层窗口上只能做灰度
        # 抗锯齿，12px 中文发虚；runtime/qt.conf 启用 FreeType 引擎后与 Linux 同源。
        # 字号与配色全部沿用 Linux 上游（不再 +1px 或改黑补偿），仅保留字体族
        # （Microsoft YaHei UI / Light）与全 hinting 改善 Windows 小字清晰度。

        # 全画廊所有 QFont 统一走全 hinting：FreeType 引擎下默认 hinting 为
        # 「系统设置」（偏 light），各处 QFont(family) 新建的字体都会丢掉
        # app.setFont 的 PreferFullHinting。这里在设置字号时统一补齐，Linux 不受影响。
        _orig_setPixelSize = QFont.setPixelSize
        _orig_setPointSize = QFont.setPointSize

        def _win_setPixelSize(self, px):
            _orig_setPixelSize(self, px)
            self.setHintingPreference(QFont.PreferFullHinting)

        def _win_setPointSize(self, pt):
            _orig_setPointSize(self, pt)
            self.setHintingPreference(QFont.PreferFullHinting)

        QFont.setPixelSize = _win_setPixelSize
        QFont.setPointSize = _win_setPointSize
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    register_time_fonts()
    # 初次运行后台一次性把 84 张腾讯天气图标缓存到用户状态目录（不阻塞首帧）
    QTimer.singleShot(0, _wx_prefetch_start)
    g = Gallery(app)
    g.server.newConnection.connect(g.on_new_connection)
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
