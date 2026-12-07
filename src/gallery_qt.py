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
import socket
import time
import math
import random
import traceback
import functools
from collections import namedtuple
from datetime import date
import urllib.request
import subprocess
from PyQt5.QtCore import (
    Qt, QTimer, QUrl, QRect, QRectF, QPoint, QPointF, QEvent, pyqtSignal, QProcess, QObject,
    QRunnable, QThreadPool, QSize,
)
from PyQt5.QtGui import (
    QPixmap, QBitmap, QImage, QColor, QDesktopServices, QIcon, QCursor, QPalette,
    QPainter, QPainterPath, QRegion, QPen, QBrush, QFont, QFontMetricsF,
    QLinearGradient,
)
from PyQt5.QtWidgets import (
    QApplication, QWidget, QLabel, QPushButton, QHBoxLayout, QVBoxLayout,
    QScrollArea, QGraphicsDropShadowEffect, QComboBox, QFrame, QGridLayout,
    QLineEdit, QListWidget, QListWidgetItem, QSizePolicy, QSpacerItem,
    QStyledItemDelegate,
)
from PyQt5.QtNetwork import QTcpServer, QHostAddress

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 0
CTRL_PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 28765
BASE = "http://127.0.0.1:%d" % PORT
# Lucide 开源图标（ISC 许可），随 deb 安装；源脚本目录优先（便于本地调试）。
ICON_DIR = os.environ.get("LITHESCAPE_ICONS", "/usr/share/lithescape/icons")
_ICON_CACHE = {}
def icon_pixmap(name, size, color=None):
    """加载随包安装的 Lucide PNG 图标，带缓存；缺图时返回空图不崩溃。

    color 不为空时把墨迹染成指定颜色：图标源文件统一是 #707070，
    深色模式下放在 #202328 卡片上几乎看不见。缓存键带上颜色，
    深浅主题切换不会互相污染。
    """
    key = (name, size, color)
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


def white_icon_pixmap(pm):
    """把图标墨迹统一染白：选中态蓝底上原强调蓝图标会糊成一片。"""
    return tint_pixmap(pm, "#ffffff")

# 配色以 lithescape-design-contract.md 为准（2026-12-06 经 Qt QPalette 实测）。
# 强调色从旧的暗青 #2a7f9e 改为契约亮蓝 #308CC6：效果图的开关/选中态/按钮
# 全是这个亮蓝，旧值偏暗发灰是「实际效果和设计稿差很大」的主因之一。
LIGHT = {
    "bg": "#EFEFEF", "surface": "#ffffff", "text": "#1A1A1A", "muted": "#707070",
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
DARK = {
    "bg": "#14161A", "surface": "#202328", "text": "#F2F4F8", "muted": "#8A909C",
    "border": "#343840", "border_soft": "#2E323C", "border_strong": "#454B56",
    "accent": "#3B8AF5", "accent2": "#5CA5FA",
    "btn": "#262a31", "btn_hover": "#333842", "thumb": "#2a2e35",
    "navbg": (24, 26, 31, 210),
    "shadow": (0, 0, 0, 150),
    "surface_alt": "#262A31",
    "addcard": "#596672", "addcard_fill": "#22272e",
}

# 当前规格（0.2.89）：窗口 360×525，缩略图四列四行正好铺满。
# 标题栏 32 + 大图(stage 自适应) + 底部栏(缩略图/设置区)，三段导航 56px 内嵌在底部栏。
WIN_W, WIN_H = 360, 525
NAV_H = 56
# 天气卡片时间字体（0.2.76）。用具名字段代替裸元组：此前按位置解包 5 字段时
# 一旦字段数变动就抛 ValueError 让 Qt 脚本退出（用户看到画廊和浮层一起消失）。
# 系统自带的「系统默认」不随包分发；其余 20 款随 deb 装到
# /usr/share/fonts/truetype/lithescape/。
TimeFont = namedtuple("TimeFont", "key label family weight bundled")
TIME_FONTS = [
    TimeFont("default",   "系统默认",   "Noto Sans CJK SC", 200, True),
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
FONT_DIR = "/usr/share/fonts/truetype/lithescape"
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
_EXCEPTION_LOG = os.path.expanduser("~/.local/state/lithescape/qt-exceptions.log")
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


def _fit_time_width(font):
    """时间数字间距微调：以 88:88 为宽度标准，温和收紧过松的字距。

    用户以 88:88 为视觉标准：holder 宽度按它定，右侧距离保持稳定。
    部分字体（老计算器/霓虹管）字形本身字距偏松，这里做小幅负字距收紧；
    幅度限制在 -3px 以内，避免 Audiowide 这类 0 比 8 宽很多的字体挤成一团。

    返回 (最终字体, 用于占位的 88:88 宽度)。
    """
    try:
        fm = QFontMetricsF(font)
        w88 = fm.width("88:88")
        per_char = fm.width("8")
        # 目标：5 个字符的总字距收紧约 8px（每字符间隔约 -2px），封顶 -3px。
        tighten = -min(3.0, max(0.0, (per_char - 8.0) * 0.08))
        if tighten < -0.2:
            font.setLetterSpacing(QFont.AbsoluteSpacing, tighten)
            fm = QFontMetricsF(font)
            w88 = fm.width("88:88")
        return font, w88
    except Exception:
        return font, float(max(16, font.pixelSize())) * 2.6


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
WX_CARD_W = 310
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


def system_window_radius():
    """读取 deepin 系统窗口圆角半径（dtk-window-radius），异常回退 8。

    0.2.89：用户要求面板四角「用系统本身的圆角」。deepin 控制中心把系统
    窗口圆角存在 org.deepin.xsettings dtk-window-radius（本机为 8）；非 deepin
    环境或 gsettings 不可用时回退 8，保持与系统观感一致。
    """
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
        # 右上角心形区域点收藏，其余点切图
        fs = max(10, min(14, int(self.width() * 0.16)))
        hx, hy = self.width() - fs - 2, 2
        if hx <= pos.x() <= hx + fs and hy <= pos.y() <= hy + fs:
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
            target = base + (rows * step if delta > 0 else -rows * step)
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

def _lunar_info(dt):
    """返回 (农历中文, 是否闰月)。1900-2100  lunar info 表，纯内置无依赖。"""
    if type(dt) is not date:  # datetime 是 date 子类，需精确判断
        dt = dt.date()  # 兼容 datetime
    # 1900-2100 农历年信息表：bit16=闰月天数, bit15..4=12月大小, bit3..0=闰月月份
    lunar = [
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
    cn_num = "零一二三四五六七八九十"
    months = ["正","二","三","四","五","六","七","八","九","十","冬","腊"]
    def leapmonth(y):
        return lunar[y-1900] & 0xf
    def leapdays(y):
        return (30 if (lunar[y-1900] & 0x10000) else 29) if leapmonth(y) else 0
    def month_days(y, m):
        return 30 if (lunar[y-1900] & (0x10000 >> m)) else 29
    def year_days(y):
        return sum(month_days(y, m) for m in range(1, 13)) + leapdays(y)
    def months_of(y):
        leap = leapmonth(y)
        seq = []
        for m in range(1, 13):
            seq.append((m, False, month_days(y, m)))
            if m == leap:
                seq.append((m, True, leapdays(y)))
        return seq
    if dt.year < 1900 or dt.year > 2100:
        return ("", False)
    base = date(1900, 1, 31)
    offset = (dt - base).days
    y = 1900
    while y <= 2100:
        yd = year_days(y)
        if offset < yd:
            break
        offset -= yd
        y += 1
    if y > 2100:
        return ("", False)
    is_leap = False
    m = 1
    for mm, lp, dm in months_of(y):
        if offset < dm:
            m, is_leap = mm, lp
            break
        offset -= dm
    day = offset + 1
    day_cn = ("初" + cn_num[day] if day < 10 else
              "十" if day == 10 else
              "十" + cn_num[day-10] if day < 20 else
              "二十" if day == 20 else
              "二十" + cn_num[day-20] if day < 30 else "三十")
    return (("闰" if is_leap else "") + months[m-1] + "月" + day_cn, is_leap)


# 天气图标：内嵌 Weather Iconic 开源 SVG（CC BY-SA 3.0）预渲染的透明 PNG。
# 注意：deepin 系统 python3(3.12) 的 PyQt5 不含 QtSvg 模块，运行时若用
# QSvgRenderer 会在 paintEvent 抛 ModuleNotFoundError → Qt fatal abort，
# 导致画廊+天气进程整个崩溃（表现为两个功能都无法显示）。因此开发期把
# SVG 渲染成 PNG 后 base64 内嵌，运行时仅用 QPixmap 绘制，零 QtSvg 依赖。
# 只保留天气本身图标，不再使用太阳/月亮昼夜图标。
_WX_KIND2SVG = {
    "cloud": "cloud", "rain": "rain", "snow": "snow", "fog": "fog",
    "storm": "rain", "showers": "rain", "partly": "cloud", "night-rain": "rain",
}

# 开发期预渲染的透明 PNG（256x256，按本体边界裁剪；线条 3.4/64，比上一版略粗，
# 与温度文字笔画更接近；运行时 QPixmap 缩放绘制，零 QtSvg 依赖）。
_WX_PNG_B64 = {
    "moon": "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",
    "sun": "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",
    "cloud": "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",
    "moon-cloud": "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",
    "sun-cloud": "iVBORw0KGgoAAAANSUhEUgAAAQAAAAEACAYAAABccqhmAAA6sklEQVR4nO2dd3xUxfr/n1O2Jtn0BkkIEgKETigBBMGAhGr5UgVUREEueAWvioqdq1e9oKAIWBAQsYD+sKAU6SBdWgiRhNBSCKGkZ8sp8/sjPOGQm0D27G52N5n365WXkuw5O+fMPJ955pmZZwAoFAqFQqFQKBQKhUKhUCgUCoVCoVAoFAqFQqFQKBQKhUKhUCgUCoVCoVAoFAqFQqFQKBQKhUKhUCgUCoVCobgfxt0FaEzwPA9BQUFsTEyMQZIkOTs721pUVCSLoujuolEoFGfDMJX6ajKZmCeffLJ1amrqOqJAlmXp6NGj302YMKG50Wi85RoKheLFoCG3bdtWd/jw4VWEECJJkiDLsqT8kSRJIISQLVu2/Ldly5YaAACWZd1adgqF4gBo/AkJCbqLFy/uJ4QQURStpBZsNls5IYQcOHDgy/j4eC0AFQEKxStB4/f392c2btz4tizLkiAI5tqMH7FaraWEELJy5copBoPhlntRKBQvgmEYGDp0aJjSsOsCegnDhw8PBwDgOM7dj0Jp4FA/0wUYDAaYOHHiOFmWRZ7n9XW9TpIkmyzLYt++fbvxPA+SJFEvgOJSqAA4ETRWo9HIJiUljWZZlmcYps7vmOM4LcuyfKdOnfo0adKEV96TQnEFVABcAMdxEB4eniDLsqoJ/pCQkGYGg4HWDcXl0EbmIjiO0xJCZJXXamjPT6kPqABQKI0YKgAUSiOGCgCF0oihAkChNGKoAFAojRgqABRKI4YKAIXSiOHdXQC14G45QggQQtxcmsYBwzBVKxNlWdUSB4qH4VUCwLIs8DwPhBAQBKHqd1qtFiRJAkmSqBg4GYZhgOd5YBgGBEGoMnytVguEEJAkiYqBF+M1AqDRaEAQBLDZbAAA4OPjA0ajkS0sLJStVisAVC7BJYTQBukk8H2i2Go0GggMDGTLysrkioqKqs/xPA80rZl34hUCoNVqwWazQZMmTbiJEyd269WrV3JgYGCkRqPRmc3m0uzs7L83bty46dtvv70AUNlwJUlyd7G9GhRcjUYDEydObJGSkjIkIiLiLoPBYLJareVXr17N3r1795bly5cfKy4uJlQEKC5Bo9EAAMCjjz7a4q+//lpdW3KNa9eunVm/fv3rbdq00QG4Zy89jo/Dw8NZm81WLoqiVZZlyd58ACdOnPixdevWbssMpNPpAACgd+/eps2bN79bVFR0sabyms3mwgMHDnz50EMPNQGg+QsoTobnKx2UmTNndi4sLDyvNBTlD+bVI4SQtLS0X7p37+6jvL6+aAgCoNVqAQDg/vvvj8jMzNxS2ztXpji7fPly2hNPPNEKgIoAxUloNBpgGAZGjhwZhT3Q7QxKmWAzIyNjsztEwNsFQGn82dnZB7FMSoGt7Z0XFBSkJyUl+XIcR3MYUBwDp5tMJhOzbdu2DwghpC559bBREkJIZmbmFhSB+uqVvFkA0PiHDx8ejsZfm+HX9s63b9/+IUD9e16UBgY2oNGjR0ej61/Xxqj8bGZm5pZu3brVmyfgrQKAcZbhw4eH5+TkHLb3fSMlJSV5SUlJvgzD0KzGXoJH1hL22L179+4WEBDQTJZlkWXZOlswy7I8IUSOi4tLXr169bru3bv7iKJIe6YawGj/sGHDwpcsWfJb06ZNEwkhsj3vG9Hr9f7JyckdCSFUALwEj6wlcmMxT0RERAwAgJrUWgzDsIQQuWXLlgNXr179c7du3XxEUaRBKgVo/EOHDg1bunTpb02bNk2UZVm0J49htfsZ77rrrnhnl5PiOjxSABCWZR2yVhQB9AS6devmI0mSy0VAlmUoKyu7rKYXBQAoLy+/LgiCS5c08jwPgiBASkpKyKeffvo7Gr/aMiMcVVivwiMFAMfSV69ezQOodOkduBcry7LYsmXLgV9//fX/c6UIoOdis9lIenr6ZhSgul6Pnk5WVtaR69evi8p7OhOO40AURRg0aFDIF198sdFZxi+KoiUnJ+e8k4pJaaxgUGrKlCltysrKLhNyM9KsFgxqnT59ehMGBl3VWXEcB7Nnz04ipO6zF4TcPERk6tSpCQCuCQDiM993333BjgT8aqKkpCRv8ODBoa4qO6WRgI0nIiKCPXTo0FeE3P5svbqCDT09Pf23rl27ukQE0Htp3rw5X1xcnENI3cQLn+/YsWNrcDWjs40I7zdgwIAgZxs/IZWLsADoNCDFCaAXMGvWrC7YMzrqBRBSswi4qreaMGFCc6vVWnon8cIFNVartXTMmDExrigTClNycnJQbm7uEeW7cAbl5eVXRo4cGeWKslMaIbgNFQBg6dKl453VUAm52dueOnVqvTNEoKaVbwzDgMFggDfeeKOfJElCbUMBNH5JkoQXXnihR20r6RxZXYfX3nvvvYGuMH5JkoT3339/KABdCkxxIkoR+OKLLx51VoMl5KYIpKWl/aJmOFCTQep0OggICGA6dOigf+aZZzp9+eWXj+/du/ezK1eunCakZg8Gf5efn5+6c+fOj7744otHp02b1jYhIUHn7+/P4MacO333ncrZv39/lxn/hx9++AAA7fkpLqA+RCA1NXVdly5djAB3FoHqxqfX66FJkybcmDFjYpYtWzbp4sWL+51VvqysrB1LliwZN2LEiIjIyEi2uhjcSQjQIPv06eOfl5d3lBDnG/8HH3xwf13eG4WiGqUILFu2bJKzGjAhhNhstnJCCPnzzz+XxsTE8AA192TVjS04OJjp3bu3afHixWNxpgIRBMGMbr09cQscDoiiaK0+ZLhy5crpBQsWPNitWzefoKAg5nZlU/4uPj5ee+rUqfWyLEvOCKQioihaac9PqTcYhqkKDH755ZePO6shE3JTBP7zn/8M4nn+lt6s+rr28PBwdtSoUVF79+79DK/HMb69Bn8nUBAEQTAr77t9+/YPhwwZEhoSEsIqy4lGj//V6XSwcOHChwi5OcXoaHkIudX4ac9PqTeUIuBMTwB761OnTq3v3LmzAaCyYSsNPzQ0lB01alTU/v37l+F1ajb8qAV7cBQrQgjZunXrvGHDhoUrPQKWZasEoG3btrqSkpI8Z5RRafzU7ae4DVeIgNI9Hj9+fCzAzaw4Go0GevXq5bdhw4a5+HmbzVbuzLG0vUiSJCiFYO3atf9KTEw04jtCERg7dmwMIY73/krjnz9//ggAavwUN+KKmIDFYinGqTjlYp433nijH47HrVZrqTsNvzqiKFrRuMvLy688++yziVFRURxA5f7+N998s78sy5I9qxGrozT+efPmDQegxk/xELAh4uyAI26uxWIpJoSQ559/vjsAQL9+/QIOHDjwJSE3x/hq7+1qMP5ASOWwAGc03n333cH4dzX3xXtKkiT897//HaZ85xSK22EYpqpBfv75548Qol4E0KV+6aWXet5///0RmIbMYrEU18cY31FkWZbwGS5dunR83LhxzV544YUehNx8Nnugxk/xCpQi8Nlnn01UNl57jIcQQsrKyi7v27fv84qKimtqDcfdYCxDEATz+vXrX8ehjT33wNmM6iv8aK4/ikeCU3UMw8Cnn346ARtxXRu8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",
    "rain": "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",
    "snow": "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",
    "fog": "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"
}
_WX_PIXMAP_CACHE = {}


def _wx_pixmap(name):
    """取缓存的透明 PNG QPixmap（懒解码，避免每次 paint 都 base64 解码）。"""
    pm = _WX_PIXMAP_CACHE.get(name)
    if pm is None:
        import base64
        from PyQt5.QtGui import QPixmap
        raw = base64.b64decode(_WX_PNG_B64[name])
        pm = QPixmap()
        pm.loadFromData(raw, "PNG")
        _WX_PIXMAP_CACHE[name] = pm
    return pm


def _weather_icon_painter(painter, kind, cx, cy, size, color):
    """用内嵌 PNG 绘制天气图标（零 QtSvg 依赖，兼容所有 PyQt5 版本）。"""
    from PyQt5.QtCore import Qt as _Qt
    name = _WX_KIND2SVG.get(kind, "cloud")
    pm = _wx_pixmap(name)
    if pm.isNull():
        return
    target = max(1, int(round(size)))
    scaled = pm.scaled(target, target, _Qt.KeepAspectRatio, _Qt.SmoothTransformation)
    painter.drawPixmap(int(round(cx - target / 2.0)), int(round(cy - target / 2.0)), scaled)

class WeatherIcon(QLabel):
    """天气图标：内嵌高分辨率 PNG 绘制，白色，无 QtSvg 依赖。"""
    def __init__(self, kind="sun", size=46, parent=None):
        super().__init__(parent)
        self.kind = kind
        self.isize = size
        self.setFixedSize(size, size)
        # 与白色文字一致的黑色柔光描边：图标原本是纯白线条，浅色壁纸上
        # 会和文字脱节、显得发飘。参数同 _white（offset 0,1 / blur 4）。
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        eff = QGraphicsDropShadowEffect(self)
        eff.setColor(QColor(0, 0, 0, 200))
        eff.setOffset(0, 1)
        eff.setBlurRadius(4)
        self.setGraphicsEffect(eff)

    def set_kind(self, kind):
        self.kind = kind
        self.update()

    def set_size(self, size):
        self.isize = size
        self.setFixedSize(size, size)

    def paintEvent(self, e):
        p = QPainter(self)
        _weather_icon_painter(p, self.kind, self.width()/2.0, self.height()/2.0,
                              self.isize, "#ffffff")
        p.end()



class WeatherDayRow(QWidget):
    """七天预报里的一行：可点击跳 MSN 天气。"""
    def __init__(self, label, date_str, kind, hi, lo, on_click, parent=None):
        super().__init__(parent)
        self.setFixedHeight(30)
        self.setCursor(QCursor(Qt.PointingHandCursor))
        lay = QHBoxLayout(self)
        lay.setContentsMargins(4, 0, 4, 0)
        lay.setSpacing(4)
        lab = QLabel(label)
        lab.setFixedWidth(40)
        dt = QLabel(date_str)
        # 日期列与右侧温度列等宽（用户截图红框标注：两列间隔宽度要一致）。
        # 居中让日期文字占满这一列，不再显得比右侧温度列窄一截。
        dt.setFixedWidth(64)
        dt.setAlignment(Qt.AlignHCenter | Qt.AlignVCenter)
        icon = WeatherIcon(kind, 18)
        temp = QLabel("%d°/%d°" % (round(hi), round(lo)))
        temp.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        temp.setFixedWidth(64)
        # 七天行文字统一白色 + 阴影描边，与设计图一致（不能是黑字）
        for w in (lab, dt, temp):
            w.setAttribute(Qt.WA_TranslucentBackground, True)
            WeatherOverlay._white(w, 13)
        # 图标紧贴温度左侧，作为一个整体靠右对齐；日期列固定宽，
        # 不再让 stretch 把图标推到中间形成散乱的独立竖排。
        right = QWidget()
        rl = QHBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(4)
        rl.addWidget(icon)
        rl.addWidget(temp)
        lay.addWidget(lab)
        lay.addWidget(dt)
        lay.addStretch(1)
        lay.addWidget(right)
        self._on_click = on_click

    def mouseReleaseEvent(self, e):
        if self._on_click:
            self._on_click()


class WeatherOverlay(QWidget):
    """桌面时间天气透明浮层：固定左上角、只在桌面层、不可拖动。"""
    # 极致简约：小图 = 大图等比缩放（与浮光掠影 230/320 相同的比例）。
    # 时间/温度/日期/图标/竖线/间距/边距统一乘这个系数，观感完全一致，
    # 只有整体尺寸不同；用户的时间字号倍率/位置偏移在此基础上再叠加。
    MINI_SMALL_SCALE = 230.0 / 320.0
    @staticmethod
    def _white(w, size, weight=400, pad_top=0, pad_bottom=0):
        """统一白色文字 + 黑色柔光描边（Qt 不支持 text-shadow，
        必须用 QGraphicsDropShadowEffect，否则整条样式失效变黑字）。
        pad_top/pad_bottom 用于时间字体的上下位置微调（按字体单独记忆）。"""
        style = ("color:#ffffff; background:transparent; font-size:%dpx;"
                 "padding-top:%dpx; padding-bottom:%dpx;"
                 % (size, pad_top, pad_bottom))
        # 字重只通过 QFont 设置：QSS 的 font-weight 数字在 Qt 里基本被忽略，
        # 而 QFont.setWeight 收到的必须是 0~99，非法值（如 500→116）会让字体
        # 引擎进入异常状态。先设 QFont 再设不含 font-weight 的 QSS，字号一致。
        try:
            f = QFont(w.font())
            f.setPixelSize(max(1, int(size)))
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
            eff.setColor(QColor(0, 0, 0, 200))
            eff.setOffset(0, 1)
            eff.setBlurRadius(4)
            w.setGraphicsEffect(eff)

    def __init__(self, app, port):
        super().__init__()
        self.app = app
        self.size_mode = "big"
        self.position = "top-right"
        self.expanded = False
        self.cfg = {}
        self.snap = {}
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
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Tool | Qt.WindowStaysOnBottomHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        # 七天展开时用 X11 全局鼠标轮询收起：桌面空白处点击发不到 Qt 事件循环
        # （桌面是另一个进程），app 级 eventFilter 收不到，必须用 XQueryPointer。
        self._x11 = None
        self._x11_last_pressed = False
        self._collapse_timer = QTimer(self)
        self._collapse_timer.timeout.connect(self._poll_outside_click)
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
        # 水平左对齐：holder 按最宽数字定宽后，时间从 holder 左边缘起画，
        # 右边缘恒在 holder 右端（= 竖线左侧固定间距），不会居中导致短文本贴竖线。
        self.m3_time.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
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
        mp.addWidget(self.m3_right, 0, Qt.AlignVCenter)
        # 极致简约天气侧（图标/温度/日期范围）点击统一跳腾讯天气；
        # 时间侧不响应点击。浮光掠影大图仍保持点击天气展开七天的原行为。
        for w in (self.m3_top, self.m3_icon, self.m3_temp, self.m3_date, self.m3_right):
            w.setCursor(QCursor(Qt.PointingHandCursor))
            w.mouseReleaseEvent = lambda e: self._weather_clicked()
        self.stack.addWidget(self.min_panel)
        self.min_panel.hide()

        # 七天区（展开才显示）
        self.week = QWidget()
        self.week_lay = QVBoxLayout(self.week)
        self.week_lay.setContentsMargins(0, 6, 0, 0)
        self.week_lay.setSpacing(0)
        self.week.hide()
        self.stack.addWidget(self.week)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(1000)
        self._tick()

    @staticmethod
    def _read_weather_cfg_file():
        """直读磁盘天气配置（不依赖 Rust HTTP 服务，开机时序无竞态）。"""
        try:
            p = os.path.expanduser("~/.local/state/lithescape/weather.json")
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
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
        # 时间字体/字号/位置是纯样式变更：只要「开关/大小/位置/城市」没变，
        # 就只更新配置并重排时间框，不走 show/hide + _load_weather。
        # 这样既覆盖设置页直接 apply_time_style() 后的 Rust 回显，
        # 也覆盖 auto_located 等附属字段被顺带改写的情况，避免卡片重启。
        basic_keys = ("enabled", "size", "position", "city", "lat", "lon")
        basic_same = bool(old) and all(old.get(k) == cfg.get(k) for k in basic_keys)
        want_visible = bool(cfg.get("enabled", True))
        self.cfg = cfg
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
            self._collapse_timer.stop()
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
    def apply_content_flags(self, show_date=None, show_weather=None):
        """设置页切换「显示日期/显示天气」后立即重排浮层。

        以前只靠后端回发 weathercfg 命令间接刷新；若命令丢失或 Qt 正忙，
        开关看着变了但卡片内容不变。这里直接改内存配置并重排，不联网、不重建。
        """
        cfg = dict(self.cfg or {})
        if show_date is not None:
            cfg["show_date"] = bool(show_date)
        if show_weather is not None:
            cfg["show_weather"] = bool(show_weather)
        self.cfg = cfg
        self._apply_geometry()

    # 两种卡片风格。classic 沿用 0.2.77 原布局（零回归）；minimal 用独立
    # 面板按示意图排版，不复用 classic 的 label，避免 reparent 打乱已验证
    # 的经典布局。两种风格统一无底色（透明浮字）。
    # 温度焦点（temp）已按用户要求移除，旧配置会回退 classic。
    _STYLE_METRICS = {
        "classic": dict(time=1.0, temp=1.0, icon=1.0, lunar=True, range=True,
                        panel="top"),
        "minimal": dict(time=0.68, temp=0.82, icon=0.82, lunar=False, range=False,
                        panel="min_panel"),
    }

    def _style_key(self):
        key = (self.cfg or {}).get("style", "classic") or "classic"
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
            for name in ("top", "min_panel"):
                w = getattr(self, name, None)
                if w is not None:
                    w.setVisible(name == met["panel"])
            # 切风格时收起七天展开，避免 week 高度按旧面板计算造成重叠。
            if self.expanded:
                self.expanded = False
                self._collapse_timer.stop()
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
            self._collapse_timer.stop()
        self.week.setVisible(show_weather and self.expanded and self.size_mode != "small")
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

    def _alt_time_font(self, label, px, scale=100, offset=0):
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
        scale = _clamp_int((cfg.get("time_font_scale") or {}).get(key, 100),
                           100, TIME_SCALE_MIN, TIME_SCALE_MAX)
        offset = _clamp_int((cfg.get("time_font_offset") or {}).get(key, 0),
                            0, TIME_OFFSET_MIN, TIME_OFFSET_MAX)
        time_px = self._alt_time_font(self.m3_time, base_time_px, scale, offset)
        self._time_offset = offset
        # 位置偏移不参与布局高度：面板高度固定，竖线与天气块不会跟着移动。
        temp_px = px(34)
        date_px = px(21)
        base_sep_h = px(68)
        icon_sz = px(38)
        base_top_h = px(116)
        # 字号/位置放大后按实际占用高度撑开；小图仍按同比例留余量，不裁字。
        top_h = max(base_top_h, time_px + px(40))
        sep_h = min(top_h - px(8), int(round(base_sep_h * time_px / base_time_px)))
        self._white(self.m3_temp, temp_px, 300)
        self._white(self.m3_date, date_px)
        self.m3_icon.set_size(icon_sz)
        self.m3_sep.setFixedSize(1, sep_h)
        self.min_panel.setFixedHeight(top_h)
        m = (px(11), px(11), px(13), px(10))
        self.stack.setContentsMargins(*m)
        # 横排两块间距 / 图标与温度间距同比缩放，保证小图就是大图的缩小版。
        gap = px(14)
        self.m3_gap_a.changeSize(gap, 0, QSizePolicy.Fixed, QSizePolicy.Minimum)
        self.m3_gap_b.changeSize(gap, 0, QSizePolicy.Fixed, QSizePolicy.Minimum)
        self.m3_top.layout().setSpacing(px(4))
        # 时间占位按当前文本实际宽度定宽：时间紧贴竖线（固定间距），
        # 字符变宽时卡片左边缘向左扩展、右侧竖线/天气位置不动。
        # 分钟跳变时 _tick 会重算几何，宽度随时更新。
        tw = max(1, int(round(QFontMetricsF(self.m3_time.font()).width(self.m3_time.text()))))
        self._m3_time_w = tw
        # 时间 label 高度按字体实际行框(ascent+descent)定，旧的 time_px+16
        # 对大字体的行框（系统默认 92px 字号行框 134px）偏小，QLabel 居中时
        # 墨迹会顶出 label。钳制在面板可用高度内，卡片尺寸与竖线位置保持不变。
        fm_time = QFontMetricsF(self.m3_time.font())
        line_h = int(math.ceil(fm_time.height()))
        th = max(1, min(max(time_px + px(16), line_h), top_h - px(8)))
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
        h = m[1] + top_h + m[3]
        self.setFixedSize(base_w, h)
        # 与 classic 一致：上/右墨迹到屏幕边缘固定，右下角时卡片贴底。
        if small:
            m_top, m_bottom, m_right = 26, 33, 31
        else:
            m_top, m_bottom, m_right = 24, 37, 32
        from PyQt5.QtWidgets import QApplication as _QA
        scr = _QA.desktop().availableGeometry(self)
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
        # 相对 holder 定位：x 恒为 0，y 叠加用户偏移并抵消字体墨迹偏差；
        # holder 本身参与布局，所以竖线/天气块位置固定，时间可正负移动且不被布局 clamp。
        ink_y = int(round(-getattr(self, "_m3_ink_bias", 0.0)))
        self.m3_time.setGeometry(0, offset + ink_y, tw, th)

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
        scale = _clamp_int((cfg.get("time_font_scale") or {}).get(key, 100),
                           100, TIME_SCALE_MIN, TIME_SCALE_MAX)
        offset = _clamp_int((cfg.get("time_font_offset") or {}).get(key, 0),
                            0, TIME_OFFSET_MIN, TIME_OFFSET_MAX)
        base_ref = 48 if small else 86
        limit_ref = 150 if small else 230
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
            f, _ = _fit_time_width(f)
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
        except Exception:
            _write_exception("_apply_geometry")
            self._fallback_time_font()

    def _apply_geometry_impl(self):
        small = self.size_mode == "small"
        met = self._style_metrics()
        # 风格外壳（面板显隐）只在切换风格时重排，避免频繁闪烁。
        self._stage_style(met)
        if self._style_key() == "minimal":
            self._apply_alt_geometry(small)
            return
        # 先按「显示日期 / 显示天气」更新子控件可见性和左右弹簧。
        self._apply_visibility()
        show_weather = bool((self.cfg or {}).get("show_weather", True))
        show_date = bool((self.cfg or {}).get("show_date", True))
        # 设计图：时间大且细、日期/农历白色、竖线右侧白色天气。
        # 全部用 _white 统一设白色 + Qt 阴影描边（text-shadow 在 Qt 无效会变黑字）。
        self._apply_time_font()
        # 各风格的时间字号倍率：在 _apply_time_font 已算好的字号上再按比例缩放。
        if met["time"] != 1.0:
            tp = max(16, int(round((getattr(self, "_time_px", 0) or (48 if small else 86))
                                   * met["time"])))
            f = QFont(self.lbl_time.font())
            f.setPixelSize(tp)
            self.lbl_time.setFont(f)
            self._white(self.lbl_time, tp, 400)
            self._time_px = tp
        self._white(self.lbl_date, 12 if small else 14)
        self._white(self.lbl_lunar, 11 if small else 13)
        self._white(self.lbl_temp,
                    int(round((26 if small else 34) * met["temp"])), 300)
        self._white(self.lbl_range, 11 if small else 14)
        # 日期/农历首字的字形左留白比大号时间数字小，视觉上会比时间靠左；
        # 缩进 6px 让三者墨迹左边缘对齐（时间数字"1"底部横画在 x≈24）。
        self.lbl_date.setIndent(6)
        self.lbl_lunar.setIndent(6)
        # 农历/温度范围是否显示由 _apply_visibility() 按开关决定，
        # 不再在这里无条件 setVisible(True) 覆盖用户设置。
        # 时间框高只按字号联动，不再计入上下位置偏移：偏移若参与高度计算，
        # date_y/time_h 会连带把日期、农历和天气列一起推走。位置改由布局
        # 结束后的 move() 单独平移时间 label，其它文字保持原位。
        time_px = getattr(self, "_time_px", None) or (48 if small else 86)
        base_px = 48 if small else 86
        time_h = max(50 if small else 80, int(round(time_px / base_px * (50 if small else 80))))
        date_h = 18 if small else 22
        lunar_h = 16 if small else 20
        # 风格隐藏农历时把行高回收为 0，卡片不留白；range 隐藏同理。
        if not met["lunar"]:
            lunar_h = 0
        range_h = lunar_h if met["range"] else 0
        # 时间/日期间距：桌面 X11 下 86px 数字下降部低，gap 需≥8px 才不压日期。
        gap = 9 if small else 13
        # 左侧结构：时间 + spacer(gap) + 日期 + 农历（日期农历紧凑，只有一个 spacer）。
        # top 高度 = time_h + gap + date_h + lunar_h。历史 bug 曾写成 gap*2，
        # 导致 top 被撑大溢出内容区、范围行贴卡片底被挤——此处修正为单 gap。
        left_h = time_h + (gap + date_h + lunar_h if show_date else 0)
        # 天气列的三行仍按原日期/农历行区间定位，所以隐藏日期但保留天气时，
        # top 高度不能跟着塌掉；天气整体隐藏时才按剩余内容收紧卡片高度。
        weather_h = time_h + gap + date_h + lunar_h
        # 温度焦点风格放大温度后，温度块高度可能超过「日期+农历」区间，
        # 天气列需要额外高度容纳，否则温度/范围行溢出卡片被裁切。
        if met["temp"] > 1.0:
            temp_h_calc = max(30 if small else 42,
                              int(round((30 if small else 42) * met["temp"])))
            weather_h = max(weather_h, time_h + gap + temp_h_calc + range_h)
        top_h = max(left_h, weather_h) if show_weather else left_h
        # 四边距：内容区高度必须 == top 高度(top_h)，否则 QVBoxLayout 压缩浮层。
        # 大卡 156-(上11+下10)=135=top_h；小卡 120-(上13+下14)=93=top_h。
        # 左右 bearing 补偿不变（大卡 11/13、小卡 13/14）。
        m = (13, 13, 14, 14) if small else (11, 11, 13, 10)
        self.stack.setContentsMargins(*m)
        self.top.setFixedHeight(top_h)
        self.right.setFixedHeight(top_h)
        # 占位必须继承时间文字宽度：否则空 widget 的 sizeHint 宽度为 0，
        # left 列被日期文字撑窄，时间 label 跟着变窄，11:04 会被裁成 11。
        self.time_holder.setFixedSize(
            max(1, int(round(QFontMetricsF(self.lbl_time.font()).width("88:88")))), time_h)
        # holder 按 88:88 定宽稳定右侧距离；label 自身按最宽数字定宽，
        # 00:00 比 88:88 宽时仍完整绘制，不因 holder 窄被裁。
        self.lbl_time.setFixedWidth(max(self.time_holder.width(),
                                        int(round(_widest_time_width(self.lbl_time.font())))))
        self.lbl_time.setFixedHeight(time_h)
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
        icon_sz = int(round((32 if small else 46) * met["icon"]))
        icon_down = 10 if small else 13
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
        temp_h = 30 if small else 42
        # 温度焦点风格把温度字号放大约 1.38 倍，框高同步撑开，避免字形被裁。
        if met["temp"] > 1.0:
            temp_h = max(temp_h, int(round(temp_h * met["temp"])))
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
        base_w, base_h = (self.small_w, self.small_h) if small else (self.big_w, self.big_h)
        # 高度 = 上边距 + 实际内容高度 + 下边距。隐藏内容后卡片会收紧，
        # 但上/右距离仍由下面的固定 margin 保证；放大字号时同样自动撑高。
        h = m[1] + top_h + m[3]
        # 宽度兜底：时间占位已按 0~9 最宽数字定宽，极端字号（如 120% 宽体字）
        # 下可能超过基准卡片宽度，此时自动加宽，避免天气列被挤出/时间被遮挡。
        need_w = self.time_holder.width() + self.right.sizeHint().width() + m[0] + m[2]
        w = max(base_w, int(math.ceil(need_w)))
        if self.expanded and not small:
            h += self.row_h * len(getattr(self, "_rows", [])) + 6
        self.setFixedSize(w, h)
        # 卡片位置：右上 / 右下；右下角时七天预报向上展开（week 区放到顶部行之上）
        bottom = self.position == "bottom-right"
        if bottom:
            self.stack.insertWidget(0, self.week)
        else:
            if self.stack.indexOf(self.week) >= 0:
                self.stack.removeWidget(self.week)
            self.stack.addWidget(self.week)
        # 定位到屏幕对应角落：按「墨迹到屏幕边缘统一 48px」反推窗口 margin。
        # 墨迹到卡片边缘实测：大卡 上24/下11/右15，小卡 上22/下15/右16；
        # 故 margin = 48 - 该方向留白（右侧含 1px 像素坐标修正）。
        # 结果：大卡 上24/下37/右32，小卡 上26/下33/右31。不可拖动。
        from PyQt5.QtWidgets import QApplication as _QA
        scr = _QA.desktop().availableGeometry(self)
        if small:
            m_top, m_bottom, m_right = 26, 33, 31
        else:
            m_top, m_bottom, m_right = 24, 37, 32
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
        # 天气隐藏时左列被弹簧推到卡片右侧，时间需贴左列右缘：label 绝对定位
        # 不参与布局，x 固定 0 会随 left 宽度（随字体 161~216px）漂移，屏幕
        # 右边距在 -38~13px 间乱跳。右对齐后所有字体的右边距恒为 stack 右边距。
        tx = 0 if show_weather else max(0, self.left.width() - self.lbl_time.width())
        self.lbl_time.setGeometry(tx, off + ink_y, self.lbl_time.width(), time_h)

    def _tick(self):
        from datetime import datetime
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
        # 两种新风格用独立面板，需同步时间与日期文本。
        self._sync_alt_panels()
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
        # 每 10 分钟刷新一次天气数据
        t = time.time()
        if not hasattr(self, "_last_wx") or t - self._last_wx > 600:
            self._last_wx = t
            self._load_weather()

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
        code = self.snap.get("code", 0)
        days = self.snap.get("days") or []
        # 顶部图标跟随「今天」的日报码，与七日列表今天这一行始终一致。
        # 原先用实时 code + is_day，夜间会出现月亮而列表显示雨云，用户看着像两个天气。
        top_code = days[0].get("code", code) if days else code
        top_desc = days[0].get("desc", "") if days else self.snap.get("desc", "")
        self.wx_icon.set_kind(self._wx_kind(top_code, top_desc))
        self.lbl_temp.setText("%d°" % round(self.snap.get("temp", 0)))
        if days:
            hi, lo = days[0].get("max", 0), days[0].get("min", 0)
            self.lbl_range.setText("%d°/%d°" % (round(hi), round(lo)))
        else:
            self.lbl_range.setText("")
        # 新风格面板的天气行同步（图标/天气描述/温度/温度范围）。
        self._wx_desc = top_desc or ""
        self.m3_icon.set_kind(self._wx_kind(top_code, top_desc))
        self._sync_alt_panels()
        # 七天数据没变就别重建行。切大小卡/位置都要走 reload_cfg → _load_weather，
        # 反复 deleteLater + 新建 7 行是切换卡顿的来源之一。
        row_key = json.dumps(days, sort_keys=True, ensure_ascii=False)
        if row_key != getattr(self, "_row_key", None):
            self._row_key = row_key
            while self.week_lay.count():
                it = self.week_lay.takeAt(0)
                w = it.widget()
                if w:
                    w.deleteLater()
            self._rows = []
            week_cn = ["一", "二", "三", "四", "五", "六", "日"]
            from datetime import date as _date
            today = _date.today()
            for i, d in enumerate(days[:7]):
                lab = "今天" if i == 0 else ("明天" if i == 1 else "周" + week_cn[(today.weekday()+i) % 7])
                ds = str(d.get("date", ""))[5:].replace("-", "/")
                row = WeatherDayRow(
                    lab, ds, self._wx_kind(d.get("code", 0), d.get("desc", "")),
                    d.get("max", 0), d.get("min", 0),
                    lambda: self._open_tencent())
                self.week_lay.addWidget(row)
                self._rows.append(row)
        if self.expanded:
            self._apply_geometry()

    def _weather_clicked(self):
        """点天气区域的分流：浮光掠影大图保持展开/收起七天不变；
        极致简约（大图/小图）与浮光掠影小图都打开当前城市的腾讯天气页。"""
        if self._style_key() == "classic" and self.size_mode == "big":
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
        # 展开后启动 X11 轮询收起；收起后停止，不常驻耗电。
        if self.expanded:
            self._x11_last_pressed = False
            self._collapse_timer.start(40)
        else:
            self._collapse_timer.stop()

    def _init_x11(self):
        """加载 libX11，准备全局鼠标位置/按键查询（只做一次）。"""
        if self._x11 is not None:
            return self._x11
        try:
            import ctypes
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
            import ctypes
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

    def _set_below(self, on):
        """用 EWMH ClientMessage 给浮层加/去 _NET_WM_STATE_BELOW。

        关键实测：hide()+show() 强制重新 map 后，KWin 不会重建 BELOW 状态，
        浮层就从「应用之下」变成「应用之上」盖住窗口。Qt 的 setWindowFlags
        重设也无效；只有直接发 EWMH ClientMessage（等价于 wmctrl -b add,below）
        才能可靠恢复。on=True 加 BELOW，on=False 去 BELOW。
        """
        x = self._init_x11()
        if not x:
            return
        lib, dpy, root = x
        try:
            import ctypes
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
        已实测连续 3 次稳定恢复。
        """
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

    def _poll_outside_click(self):
        """点浮层外（含桌面空白处）：左键按下沿触发即收起；再点天气区由
        right 的 _weather_clicked 处理，这里靠 mouse 位置排除，避免重复收起。"""
        x = self._init_x11()
        if not x:
            return
        lib, dpy, root = x
        import ctypes
        rr = ctypes.c_ulong(); cr = ctypes.c_ulong()
        rx = ctypes.c_int(); ry = ctypes.c_int()
        wx = ctypes.c_int(); wy = ctypes.c_int()
        mask = ctypes.c_uint()
        ok = lib.XQueryPointer(dpy, root, ctypes.byref(rr), ctypes.byref(cr),
                               ctypes.byref(rx), ctypes.byref(ry),
                               ctypes.byref(wx), ctypes.byref(wy), ctypes.byref(mask))
        if not ok:
            return
        pressed = bool(mask.value & 256)  # Button1Mask
        if pressed and not self._x11_last_pressed:
            g = self.geometry()
            inside = (g.x() <= rx.value <= g.x() + g.width() and
                      g.y() <= ry.value <= g.y() + g.height())
            # 再点天气列：交给 right 的 mouseReleaseEvent 去 toggle，这里只处理
            # 浮层外的点击，避免「按下沿收起 + 释放又展开」互相打架。
            if not inside:
                self._collapse()
        self._x11_last_pressed = pressed

    def _collapse(self):
        if not self.expanded:
            return
        self.expanded = False
        self.week.hide()
        self._collapse_timer.stop()
        self._apply_geometry()


    def _open_tencent(self):
        """点七日天气任意一行：打开当前定位城市的腾讯天气网页。

        腾讯天气官网脚本读 URL 的 province/city/district 参数定位城市
        （https://tianqi.qq.com/?province=广东&city=东莞&district=），
        不需要额外城市 ID；城市优先取实时天气快照，兜底取天气配置。
        """
        from urllib.parse import quote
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


class FovCheck(QWidget):
    """自绘「自动更换」勾选框：勾严格画在方框内，避免系统主题把 ✓ 画出边界。"""

    toggled = pyqtSignal(bool)

    def __init__(self, text, c, parent=None):
        super().__init__(parent)
        self.text = text
        self.c = c
        self.checked = False
        self.setFixedHeight(28)  # 与 tab 行同高，保持三页面版式一致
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
        font.setPixelSize(11)
        p.setFont(font)
        # 起点 17px（框 13 + 4 间隙），给 62px 宽的控件留出 45px 文字区，
        # 「自动更换」四字 11px 正好放下不截字。
        p.drawText(QRectF(17, 0, max(1, self.width() - 17), h),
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
        self.lab_title.setStyleSheet(
            "QLabel#settitle { color:%s; background:transparent; font-size:12px; }" % c["text"])
        self.lab_sub.setStyleSheet(
            "QLabel#setsub { color:%s; background:transparent; font-size:11px; }" % c["muted"])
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
        self.value_btn = QPushButton()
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
        self.value_btn.setText("%s ›" % text)

    def _show_menu(self):
        """设置行下拉：统一复用圆角自绘弹层，不再用原生 QMenu。

        deepin 下 QMenu 是方角白块，且 exec_() 的模态循环常把本次点击的
        release 当成「点菜单外」，表现为一点就关、根本选不到项。
        """
        c = getattr(self.window(), "c", self.c)
        if getattr(self, "_popup", None) is None:
            self._popup = CityListPopup(c)
            self._popup.set_owner(self.value_btn)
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
        win = self.window().frameGeometry()
        screen = QApplication.desktop().availableGeometry(self)
        margin = 6
        min_x = max(win.left(), screen.left()) + margin
        max_x = min(win.right(), screen.right()) - self._popup.width() - margin
        x = max(min_x, min(pos.x(), max_x)) if max_x >= min_x else pos.x()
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
        self.lab_title.setStyleSheet(
            "QLabel#settitle { color:%s; background:transparent; font-size:12px; }" % c["text"])
        self.lab_sub.setStyleSheet(
            "QLabel#setsub { color:%s; background:transparent; font-size:11px; }" % c["muted"])
        self.value_btn.setStyleSheet(
            "QPushButton#segvalue { background:transparent; border:0; "
            "color:%s; font-size:12px; padding:4px 2px; text-align:right; }"
            "QPushButton#segvalue:hover { color:%s; }" % (c["muted"], c["accent"]))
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

    def eventFilter(self, obj, e):
        if not self.isVisible():
            return False
        t = e.type()
        if t == QEvent.Wheel:
            # 字号下拉：滚轮事件落在弹层列表里时也要调字号，而不是让菜单滚起来。
            owner = getattr(self, "owner", None)
            cb = getattr(owner, "on_wheel", None) if owner is not None else None
            if cb is not None and _is_descendant(self, obj):
                try:
                    cb(e.angleDelta().y())
                except Exception:
                    pass
                return True  # 已消费，阻止 QListWidget 自己滚动
            if _is_descendant(self, obj):
                return False
            owner = getattr(self, "owner", None)
            if owner is not None and _is_descendant(owner, obj):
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
        _le = self.lineEdit()
        _le.setReadOnly(True)
        _le.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        _le.setFocusPolicy(Qt.NoFocus)
        _le.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._popup = CityListPopup(c)
        self._popup.set_owner(self)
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
        le = self.lineEdit()
        fm = QFontMetricsF(le.font() if le is not None else self.font())
        w = int(fm.width(text)) + pad
        self.setFixedSize(max(48, w), 28)

    def _on_pick(self, item):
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
        """滚轮只调字号，不让 QComboBox 自己改选项/弹层菜单跟着滚。"""
        cb = getattr(self, "on_wheel", None)
        if cb is not None:
            delta = e.angleDelta().y()
            if delta == 0:
                try:
                    delta = -e.pixelDelta().y()
                except Exception:
                    delta = 0
            try:
                cb(delta)
            except Exception:
                pass
            e.accept()
            return
        # 字体/位置下拉不响应滚轮，交回父级滚动区，避免误改选项。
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
        self._popup.setFixedSize(max(self.width(), 96), row_h * self.count() + 10)
        pos = self.mapToGlobal(QPoint(0, self.height() + 3))
        win = self.window().frameGeometry()
        screen = QApplication.desktop().availableGeometry(self)
        margin = 6
        min_x = max(win.left(), screen.left()) + margin
        max_x = min(win.right(), screen.right()) - self._popup.width() - margin
        x = max(min_x, min(pos.x(), max_x)) if max_x >= min_x else pos.x()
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
    row.lab_title.setStyleSheet(
        "QLabel#settitle { color:%s; background:transparent; font-size:12px; }" % c["text"])
    row.lab_sub.setStyleSheet(
        "QLabel#setsub { color:%s; background:transparent; font-size:11px; }" % c["muted"])
    # 0.2.81 设计稿：设置区下拉统一「值 ›」扁平外观（无边框），与分段值行一致。
    row.combo.setObjectName("setcombo")
    if not isinstance(row.combo.itemDelegate(), RightAlignDelegate):
        row.combo.setItemDelegate(RightAlignDelegate(row.combo))
    row.combo.setColors(c)
    # 设计稿：右侧值用次要文字灰（#707070），不是强调蓝、也不是主文字黑。
    # QComboBox 的显示文字由 item 委托按 palette 绘制，QSS color 不一定生效，
    # 故显式改 palette 的 WindowText/ButtonText，确保值稳定为灰色。
    _pal = row.combo.palette()
    _pal.setColor(QPalette.WindowText, QColor(c["muted"]))
    _pal.setColor(QPalette.ButtonText, QColor(c["muted"]))
    row.combo.setPalette(_pal)
    # 0.2.87：值统一「文字 ›」紧凑贴右，与 SettingsSegment 的壁纸仓库行一致。
    # 原生 drop-down 占 14px 会让值文字离右边缘一截；箭头已并入 lineEdit 文本，
    # 这里把下拉区收成 0，文字即可贴到 combo 右边缘。
    row.combo.setStyleSheet(
        "QComboBox#setcombo { background:transparent; border:0; "
        "color:%s; font-size:12px; padding:4px 2px 4px 2px; }"
        "QComboBox#setcombo QLineEdit { background:transparent; border:0; "
        "color:%s; font-size:12px; padding:0; }"
        "QComboBox#setcombo::drop-down { subcontrol-origin:padding; "
        "subcontrol-position:right center; width:0px; border:0; }"
        "QComboBox#setcombo::down-arrow { image:none; width:0px; height:0px; }"
        % (c["muted"], c["muted"]))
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
            from urllib.parse import quote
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
            win = self.input.window().frameGeometry()
            screen = QApplication.desktop().availableGeometry(self.input)
            margin = 6
            min_x = max(win.left(), screen.left()) + margin
            max_x = min(win.right(), screen.right()) - self.list.width() - margin
            if max_x >= min_x:
                x = max(min_x, min(x, max_x))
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
        self.view = "all"
        self.cur = 0
        # 每个视图各自记住选中的「壁纸 id」（不是列表位置）。
        # 全部壁纸与我的收藏是两个不同的列表，共用同一个 cur 位置会在切标签时
        # 指到另一张壁纸，导致预览与桌面壁纸乱跳。
        self.cur_id = {"all": None, "fav": None}
        # 各视图是否有「已设置壁纸」记忆：切标签时缩略图定位到当前图还是回到顶部。
        self._view_pick_found = {"all": False, "fav": False}
        # 缓存键用稳定的壁纸 id（enddate / local_xxx），不用列表序号 i：
        # 新壁纸插到最前会让所有 i 平移，用 i 作键每次刷新都得全清缓存。
        self.pix_cache = {}      # enddate -> QPixmap（大图原图）
        self.thumb_cache = {}    # enddate -> QPixmap（缩略图小图，只存缩放后尺寸）
        self.last_applied = -1
        self._suppress_apply = False
        self.applying = False
        self.dark = False
        self.fatal_ticks = 0
        self.win_id = 0
        self._data_ready = False
        self._loading = False
        self._data_ts = 0.0
        self._focus_grace_until = 0.0
        self.c = LIGHT
        # 0.2.81：记录系统主题/强调色，供「跟随系统」模式使用。
        try:
            pal = QApplication.instance().palette()
            hc = pal.color(QPalette.Highlight)
            self._system_accent = hc.name()
            self._system_dark = (pal.color(QPalette.Window).lightness() < 128)
        except Exception:
            self._system_accent = "#308CC6"
            self._system_dark = False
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
        # 0.2.87：设壁纸 /set 走后台线程，切页不再等后端写桌面那一下。
        self._http_pool = QThreadPool(self)
        self._http_pool.setMaxThreadCount(2)
        self._http_signals = HttpJsonSignals()
        self._http_signals.done.connect(self._on_set_wall_done)
        self._set_req_id = 0
        self._set_inflight = False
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
            # 切页后 Qt 会在最后点击的 tab 上留一圈蓝色焦点矩形；
            # 导航用鼠标/触摸即可，取消焦点策略彻底去掉这个残留框。
            t.setFocusPolicy(Qt.NoFocus)
            # setIcon 需要 QIcon，icon_pixmap 返回 QPixmap，必须包装一层。
            t._icon_name = ic
            # 导航图标 18→20：用户实测反馈字体和图标都偏小，略微放大一档。
            t._icon_off = QIcon(icon_pixmap(ic, 20))
            t._icon_on = QIcon(icon_pixmap(ic_on, 20))
            t.setIcon(t._icon_off)
            t.setIconSize(QSize(20, 20))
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

        # 收藏自动更换：恢复旧版勾选框开关 + 紧凑时间下拉，选择即保存。
        # 勾选框与时间框放在固定高度容器里，切换标签时信息行高度绝不变化。
        self.fov_wrap = QWidget()
        # 与 tab 按钮同高 28px：tab 行高取三者最大值，若勾选框 30px 会把
        # 收藏页 tab 行撑高 2px、挤压 stage，导致三页面版式不一致。
        self.fov_wrap.setFixedHeight(28)
        hl = QHBoxLayout(self.fov_wrap)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(3)  # 与 tab 行一致，间距收窄腾给时间下拉加宽
        self.fov_check = FovCheck("自动更换", self.c, self.fov_wrap)
        self.fov_check.setObjectName("fovcheck")
        # 收窄到 62px：三个 tab 按钮 + stretch + 自动更换(62) + 下拉(82) 必须
        # 塞进 380px 可用宽；间距已由 5 收到 3 腾出 8px，刚好放得下 82px 下拉。
        self.fov_check.setFixedWidth(62)
        self.fovpreset = RoundedCombo(self.c)
        self.fovpreset.setObjectName("fovpreset")
        for text, interval, unit in FOV_PRESETS:
            self.fovpreset.addItem(text, (interval, unit))
        # 82px：实测「30分钟」在 12px 字体下 sizeHint 需 82px，64px 会把
        # 收起态与展开列表截成「3…钟」（用户截图反馈）。
        self.fovpreset.setFixedSize(82, 28)
        self.fovpreset.hide()  # 默认未勾选，时间框隐藏
        self._apply_fov_visibility(False)
        # 0.2.81 最终版：收藏自动更换已全部收进「功能设置」，画廊信息行不再显示。
        self.fov_wrap.hide()
        self.fov_check.toggled.connect(self._save_fov)
        self.fovpreset.currentIndexChanged.connect(self._save_fov)
        hl.addWidget(self.fov_check)
        hl.addWidget(self.fovpreset)

        # 0.2.81：导航已移到底部，「自动更换」改挂信息行右侧（缩略图上方）。
        info = QHBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(9)
        info.addWidget(self.title, 1)
        info.addWidget(self.date)
        info.addWidget(self.fov_wrap)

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
        _avail = WIN_W - 2 * GUTTER
        _tw = max(48, int((_avail - (THUMB_COLS - 1) * THUMB_GAP) / THUMB_COLS))
        self._init_th = int(_tw * 9 / 16)
        self.bar_content_h = self._init_th * THUMB_ROWS + THUMB_GAP * (THUMB_ROWS - 1) + 6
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
        # 缩略图区高度 = th*3 + 间距 + 6，th 由视口宽按 16:9 算，固定值见下。
        _avail = WIN_W - 2 * GUTTER
        _tw = max(48, int((_avail - (THUMB_COLS - 1) * THUMB_GAP) / THUMB_COLS))
        _th = int(_tw * 9 / 16)
        self.bar_content_h = _th * THUMB_ROWS + THUMB_GAP * (THUMB_ROWS - 1) + 6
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
        bl.addWidget(self.thumb_area)
        bl.addWidget(self.settings_area)
        # 多余空间全部落在设置区之后：窗口高度/底栏高度变化时缩略图不跟着漂，
        # 横线到上方内容的距离才能稳定等于标题到缩略图的距离。
        bl.addStretch(1)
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
        self.dark = dark
        c = dict(DARK if dark else LIGHT)
        # 0.2.81：主题颜色可覆盖强调色；圆角偏好影响卡片/控件圆角基准。
        if accent_override:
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
                border-radius:%dpx; padding:0px 10px 10px 10px; font-size:13px;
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
        if hasattr(self, "fov_check"):
            self.fov_check.set_colors(c)
        if hasattr(self, "fovpreset"):
            self.fovpreset.setColors(c)  # 时间下拉自绘弹层随主题换色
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
        theme = data.get("theme", "light")
        if (theme == "dark") != self.dark:
            self.apply_theme(theme == "dark")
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

    def _build_settings(self):
        c = self.c
        # 读取当前配置
        try:
            daily = http_json("/dailymode") or {}
        except Exception:
            daily = {}
        try:
            wx = http_json("/weathercfg") or {}
        except Exception:
            wx = {}
        try:
            sp = http_json("/smartpause") or {}
        except Exception:
            sp = {}
        try:
            prefs = http_json("/prefs") or {}
        except Exception:
            prefs = {}
        try:
            favcfg = http_json("/favcfg") or {}
        except Exception:
            favcfg = {}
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
            (30, "30 分钟"), (60, "1 小时"), (180, "3 小时"), (360, "6 小时"),
            (720, "12 小时"), (1440, "1 天"))]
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
        self.set_daily = SettingsToggle(
            "每日壁纸", "每天自动换成必应当天壁纸", daily.get("enabled", True), c)
        self.set_daily.toggled.connect(self._on_daily_toggle)
        self.set_pause = SettingsToggle(
            "智能暂停", "窗口最大化时暂停壁纸轮换", sp.get("enabled", False), c)
        self.set_pause.toggled.connect(self._on_smart_pause_toggle)
        self.set_weather = SettingsToggle(
            "时钟天气", "桌面壁纸显示时间及天气", wx.get("enabled", True), c)
        self.set_weather.toggled.connect(self._on_weather_toggle)
        self.set_show_date = SettingsToggle(
            "显示日期", "天气卡片显示日期和农历", wx.get("show_date", True), c)
        self.set_show_date.toggled.connect(self._on_show_date_toggle)
        self.set_show_weather = SettingsToggle(
            "显示天气", "天气卡片显示图标和温度", wx.get("show_weather", True), c)
        self.set_show_weather.toggled.connect(self._on_show_weather_toggle)
        # 卡片风格：两种不同设计风格，切换后 7 项设置各自独立保存。
        style_opts = [("classic", "浮光掠影"), ("minimal", "极致简约")]
        cur_style = wx.get("style", "classic") or "classic"
        if cur_style not in {k for k, _ in style_opts}:
            cur_style = "classic"
        self.set_style = SettingsComboRow(
            "卡片风格", "不同设计风格", style_opts, cur_style, c)
        self.set_style.changed.connect(self._on_style_change)
        self.set_size = SettingsSegment(
            "卡片大小", "大图或小图", [("big", "大图"), ("small", "小图")],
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
        cur_scale = _clamp_int((wx.get("time_font_scale") or {}).get(self._font_key, 100),
                               100, TIME_SCALE_MIN, TIME_SCALE_MAX)
        cur_offset = _clamp_int((wx.get("time_font_offset") or {}).get(self._font_key, 0),
                                0, TIME_OFFSET_MIN, TIME_OFFSET_MAX)
        self.set_font_scale = SettingsComboRow(
            "时间字号", "当前字体的数字大小", scale_opts, cur_scale, c, wheel=True)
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
        self.set_theme_color = SettingsComboRow(
            "主题颜色", "界面强调色", [
                ("system", "跟随系统"), ("blue", "系统蓝"), ("teal", "青绿"),
                ("violet", "紫罗兰"), ("amber", "琥珀"), ("rose", "玫瑰"),
                ("slate", "石板灰")],
            prefs.get("theme_color", "system"), c)
        self.set_theme_color.changed.connect(self._on_theme_color_change)
        self.set_ui_mode = SettingsComboRow(
            "界面模式", "浅色 / 深色 / 跟随系统", [
                ("system", "跟随系统"), ("light", "浅色"), ("dark", "深色")],
            prefs.get("ui_mode", "system"), c)
        self.set_ui_mode.changed.connect(self._on_ui_mode_change)
        # 0.2.87：窗口圆角 / 更新通知 / 壁纸通知三个选项已从界面移除。
        # 圆角按区域固定（见 apply_theme），通知沿用配置里的值，不再提供开关。

        # 设计稿（0.2.81）：5 组分区 + 全部设置行左侧 Lucide 线性图标。
        # 每行：(控件, 图标名)；分组标题单独插入，主题色跟随文字色。
        groups = [
            ("壁纸设置", [
                (self.set_source, "set_wallpaper"),
                (self.set_mode, "set_shuffle"),
                (self.set_freq, "set_clock"),
                (self.set_daily, "set_wallpaper"),
                (self.set_pause, "set_pause"),
            ]),
            ("时钟天气", [
                (self.set_weather, "set_weather"),
                (self.set_style, "set_style"),
                (self.set_size, "set_size"),
                (self.set_pos, "set_position"),
                (self.set_time_font, "set_font"),
                (self.set_font_scale, "set_fontsize"),
                (self.set_font_pos, "set_timepos"),
                (self.set_show_date, "set_date"),
                (self.set_show_weather, "set_showweather"),
                # 0.2.87：自动定位（开关）排在手动选城市行之前；
                # 自动定位用 set_city（定位针），手动城市行用 set_city_map（地图定位针）。
                (self.set_city_auto, "set_city"),
                (self.set_city, "set_city_map"),
            ]),
            ("外观", [
                (self.set_theme_color, "set_theme"),
                (self.set_ui_mode, "set_mode"),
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

    def _sync_wallpaper_settings_visibility(self):
        """壁纸仓库=每日壁纸时隐藏更换方式/更换频率/每日壁纸开关。

        每日壁纸即每日自动换；更换方式与更换频率只对「我的收藏」轮播生效。
        """
        src = getattr(self.set_source, "value", "daily") or "daily"
        fav = src == "favorite"
        for w in (self.set_mode, self.set_freq, self.set_daily):
            w.setVisible(fav)
        for head in getattr(self, "_group_headers", ()):
            if head.text() == "壁纸设置":
                head.setVisible(True)
                break

    def _on_source_change(self, val):
        self._save_pref("wallpaper_source", val)
        self._sync_wallpaper_settings_visibility()
        # 等同于点底部「每日壁纸 / 我的收藏」：切到对应视图、恢复该视图记忆的
        # 壁纸与每日开关状态。旧实现只存偏好不切图，用户看到的还是另一仓库的图。
        target = "fav" if val == "favorite" else "all"
        if self.view != target:
            self.switch_view(target)
        self.toast("已切换到%s" % ("我的收藏" if val == "favorite" else "每日壁纸"))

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
        names = {"system": "跟随系统", "blue": "系统蓝", "teal": "青绿",
                 "violet": "紫罗兰", "amber": "琥珀", "rose": "玫瑰", "slate": "石板灰"}
        self.toast("主题颜色已设为「%s」" % names.get(val, val))

    def _on_ui_mode_change(self, val):
        self._save_pref("ui_mode", val)
        self._apply_theme_prefs()
        self.toast("界面模式已设为「%s」" %
                   {"system": "跟随系统", "light": "浅色", "dark": "深色"}.get(val, val))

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
        palette = {
            "blue": ("#2f7fc1", "#4a9bd8"), "teal": ("#2a8f8a", "#3fb3ac"),
            "violet": ("#7256b5", "#9279d4"), "amber": ("#a56f1e", "#c99036"),
            "rose": ("#b05272", "#d07294"), "slate": ("#5b6775", "#7b8899"),
        }
        color = prefs.get("theme_color", "system")
        if color == "system":
            sysc = getattr(self, "_system_accent", "#308CC6") or "#308CC6"
            accent = (sysc, sysc)
        else:
            accent = palette.get(color)
        try:
            self.apply_theme(dark, accent)
        except Exception:
            pass

    def _on_daily_toggle(self, on):
        try:
            http_json("/dailymode/set?enabled=%d" % (1 if on else 0))
        except Exception:
            pass
        # 开启会立即切当日壁纸（后台线程），关闭只保持当前壁纸不动。
        self.toast("正在切换到当日壁纸" if on else "每日壁纸已关闭，保持当前壁纸")

    def _on_smart_pause_toggle(self, on):
        try:
            http_json("/smartpause/set?enabled=%d" % (1 if on else 0))
        except Exception:
            pass
        self.toast("智能暂停已开启" if on else "智能暂停已关闭")

    def _on_weather_toggle(self, on):
        try:
            http_json("/weathercfg/set?enabled=%d" % (1 if on else 0))
        except Exception:
            pass
        self._sync_weather_settings_visibility()

    def _on_show_date_toggle(self, on):
        self._settings_busy_until = time.time() + 20
        try:
            http_json("/weathercfg/set?show_date=%d" % (1 if on else 0))
        except Exception:
            pass
        if getattr(self, "_wx_cfg", None) is not None:
            self._wx_cfg["show_date"] = bool(on)
        # 不依赖后端回发命令：立刻重排浮层，关掉就马上看不到日期/农历。
        self.weather.apply_content_flags(show_date=on)

    def _on_show_weather_toggle(self, on):
        self._settings_busy_until = time.time() + 20
        try:
            http_json("/weathercfg/set?show_weather=%d" % (1 if on else 0))
        except Exception:
            pass
        if getattr(self, "_wx_cfg", None) is not None:
            self._wx_cfg["show_weather"] = bool(on)
        # 同上：图标/温度/温度范围立刻隐藏，剩余内容仍贴原上/右边缘。
        self.weather.apply_content_flags(show_weather=on)

    def _sync_weather_settings_visibility(self):
        """桌面天气关闭时隐藏全部子设置；极致简约再隐藏两个内容开关。

        极致简约固定显示日期与天气，这两个开关对该风格不展示也不生效；
        两种风格都支持时间字体/字号/时间位置，只是缩放基准不同。
        """
        on = getattr(self, "set_weather", None) is not None and self.set_weather.on
        for w in (self.set_show_date, self.set_show_weather,
                  self.set_style, self.set_size, self.set_pos,
                  self.set_time_font, self.set_font_scale,
                  self.set_font_pos, self.set_city):
            w.setVisible(on)
        style = (getattr(self, "_wx_cfg", None) or {}).get("style", "classic")
        try:
            style = self.set_style.combo.currentData() or style
        except Exception:
            pass
        if style == "minimal":
            self.set_show_date.setVisible(False)
            self.set_show_weather.setVisible(False)

    def _on_style_change(self, val):
        self._settings_busy_until = time.time() + 20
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
            "classic": "浮光掠影", "minimal": "极致简约"}.get(val, val))

    def _sync_style_controls(self, wx, key):
        """切换风格后把设置页各控件同步到新风格保存的值。"""
        def set_val(widget, value):
            try:
                widget.blockSignals(True)
                widget.set_value(value)
            finally:
                widget.blockSignals(False)
        set_val(self.set_style, wx.get("style", "classic")
                if wx.get("style", "classic") in ("classic", "minimal")
                else "classic")
        set_val(self.set_size, wx.get("size", "big"))
        set_val(self.set_pos, wx.get("position", "top-right"))
        set_val(self.set_time_font, key)
        sm = _clamp_int((wx.get("time_font_scale") or {}).get(key, 100),
                        100, TIME_SCALE_MIN, TIME_SCALE_MAX)
        om = _clamp_int((wx.get("time_font_offset") or {}).get(key, 0),
                        0, TIME_OFFSET_MIN, TIME_OFFSET_MAX)
        set_val(self.set_font_scale, sm)
        set_val(self.set_font_pos, om)
        # 开关类用 setOn 同步
        for w, v in ((self.set_show_date, wx.get("show_date", True)),
                     (self.set_show_weather, wx.get("show_weather", True))):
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
        from urllib.parse import quote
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
        self.cur_wall_card.show()
        self.settings_area.setFixedHeight(self._settings_tall_h())
        self.tab_all.setChecked(False)
        self.tab_fav.setChecked(False)
        self.tab_set.setChecked(True)
        self._sync_tab_icons()
        self.fov_wrap.hide()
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
            self.set_show_date.set_on(wx.get("show_date", True))
            self.set_show_weather.set_on(wx.get("show_weather", True))
            self._sync_weather_settings_visibility()
            self.set_size.set_value(wx.get("size", "big"))
            self.set_pos.set_value(wx.get("position", "top-right"))
            self.set_city.set_city(wx.get("city", ""))
            daily = http_json("/dailymode") or {}
            self.set_daily.set_on(daily.get("enabled", True))
            sp = http_json("/smartpause") or {}
            self.set_pause.set_on(sp.get("enabled", False))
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
        self.cur_wall_card.hide()
        self.settings_area.setFixedHeight(getattr(self, "bar_content_h", 170))
        v = self.visible()
        # 收藏自动更换的设置项已在功能设置页，画廊不再显示「自动更换 + 时间」。
        self.fov_wrap.hide()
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
        self._render_thumbs()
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

    def _clear_thumbs(self):
        while self.thumb_layout.count():
            item = self.thumb_layout.takeAt(0)
            w = item.widget()
            if w:
                w.setParent(None)
                w.deleteLater()
        self.thumb_cards = []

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
        avail = self._thumb_avail_width()
        tw = max(48, int((avail - (THUMB_COLS - 1) * THUMB_GAP) / THUMB_COLS))
        th = int(tw * 9 / 16)
        self.thumb_w = tw
        self.thumb_h = th
        self.thumb_load_w = max(96, tw * 2)   # 后台按 2 倍分辨率加载，视觉无损
        # 四行内容固定高，与设置区严格一致；内容超出时纵向滚动。
        self.thumb_area.setFixedHeight(getattr(self, "bar_content_h",
                                                th * THUMB_ROWS + THUMB_GAP * (THUMB_ROWS - 1) + 6))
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
            return   # 已经能看到：保持原位，点缩略图设壁纸不跳动
        # 只滚到「刚好能看到」：在上方就让它当第一行，在下方就当最后一行。
        target = row if row < first else row - rows_in_view + 1
        bar.setValue(max(0, min(int(target * row_h), bar.maximum())))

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
        loop = tail + "    "
        start = self._sub_offset % len(tail)
        shown = (loop + loop)[start:start + len(loop)]
        while shown and fm.width(shown) > room:
            shown = shown[:-1]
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
        avail = self._thumb_avail_width()
        tw = max(48, int((avail - (THUMB_COLS - 1) * THUMB_GAP) / THUMB_COLS))
        th = int(tw * 9 / 16)
        if tw == self.thumb_w:
            return
        self.thumb_w = tw
        self.thumb_area.setFixedHeight(getattr(self, "bar_content_h",
                                                th * THUMB_ROWS + THUMB_GAP * (THUMB_ROWS - 1) + 6))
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
            # 用箭头主动选图后，缩略图应跟随当前壁纸居中。
            self._view_pick_found[self.view] = True
            self._render()
            QTimer.singleShot(0, self._scroll_cur_thumb)

    def _sync_tab_icons(self):
        """三段导航：选中态高亮图标，未选中按主题重染的次要色图标。"""
        tint = self.c.get("muted")
        for tab in (self.tab_all, self.tab_fav, self.tab_set):
            name = getattr(tab, "_icon_name", None)
            if not name:
                continue
            # 主题切换时复用缓存里的染色图，避免在 paint 路径里反复合成。
            off = QIcon(icon_pixmap(name, 18, tint))
            tab._icon_off = off
            tab.setIcon(tab._icon_on if tab.isChecked() else off)

    def switch_view(self, v):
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
        # 设置视图不动壁纸选中项、不改桌面壁纸；返回时恢复原视图的选中项与样式。
        if v != "settings":
            self._restore_cur()
        # 点「每日壁纸/我的收藏」标签时恢复该模式上次设的壁纸：
        # 后端记住了每个标签各自「设为壁纸」的 index（重启后仍保留）。
        # 有记忆 → 定位到那张并触发 /set 真的换桌面壁纸；
        # 没记忆 → 只切画廊，不换壁纸（抑制这次 _render 触发的 apply_current）。
        if v in ("all", "fav"):
            self._view_pick_found[v] = bool(self._switch_restore_wallpaper(v))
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
        self._set_inflight = True
        self._last_set_req_idx = it.get("i")
        self._http_pool.start(HttpJsonTask(
            "/set/%d?quiet=1&view=%s" % (it.get("i"), self.view),
            rid, self._http_signals))

    def _on_set_wall_done(self, req_id, ok, data):
        # 丢弃过期请求：用户快速切换时只有最后一次的结果该生效。
        if req_id != self._set_req_id:
            return
        self.applying = False
        self._set_inflight = False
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
            if self.view != "settings":
                self._remember_cur()
            self.view = view
            if view != "settings":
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
        if view in ("all", "fav"):
            # 首次打开（不是点标签切过来）也要知道该视图是否设过壁纸。
            try:
                picks = http_json("/viewpick") or {}
                key = "fav" if view == "fav" else "daily"
                self._view_pick_found[view] = int(picks.get(key, -1)) >= 0
            except Exception:
                pass
        if cur_wall_id >= 0 and view != "settings":
            self._view_pick_found[view] = (bool(self._focus_wallpaper(cur_wall_id))
                                           or self._view_pick_found.get(view, False))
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
        if self._own_popup_active(aw):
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
            return
        now = time.monotonic()
        if now < self._focus_grace_until:
            return
        if self._is_active():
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
        if obj is self.titlebar:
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
                self.show_gallery(view, cur_id)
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
                    self.show_gallery(view, cur_id)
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
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    register_time_fonts()
    g = Gallery(app)
    g.server.newConnection.connect(g.on_new_connection)
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
