"""图片转码：把手机相机直出的 HEIC / HEIF 等浏览器画不出、Claude 也不收的格式转成 JPEG。
输入框里贴的图（js/chat.js 的 addImages）浏览器自己转不了时交给 /api/img/jpeg；「吃什么」存图（tools/eat.py）也走这里，
顺带按照片里记的方向摆正、读出拍摄地点，存下来的 JPEG 不带 EXIF（定位只当新建店铺时的建议，不跟着图片发出去）。
HEIC 靠 pillow-heif（装在两个实例共用的 miniconda 里）注册进 Pillow；没装时 HEIF 是 False，碰到 HEIC 说清楚缺什么，不当成坏图。"""
import io
from datetime import datetime

from PIL import Image, ImageOps

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
    HEIF = True
except ImportError:
    HEIF = False

# 手机照片大的也就五千万像素上下；再大多半是解压炸弹，Pillow 默认只警告，这里直接拒
Image.MAX_IMAGE_PIXELS = 120_000_000
# Claude 看图只收这几种（官方 vision 文档），别的都要转
CLAUDE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}


class Bad(Exception):
    pass


def open_image(data: bytes) -> Image.Image:
    """读成 Pillow 图片（只取第一帧）。认不出来就抛 Bad，写明原因"""
    head = data[:32]
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
        return im
    except Image.DecompressionBombError:
        raise Bad("图片像素太多（超过 1.2 亿），不像是照片") from None
    except Exception as e:
        if not HEIF and b"ftyp" in head and any(k in head for k in (b"heic", b"heix", b"mif1", b"msf1", b"heif")):
            raise Bad("这是 HEIC 照片，但服务器上缺少解码库 pillow-heif，请联系管理员安装") from None
        raise Bad(f"认不出这张图片（{type(e).__name__}）") from None


def _deg(v) -> float:
    d, m, s = (float(x) for x in v)
    return d + m / 60 + s / 3600


def gps_of(im: Image.Image) -> tuple[float, float] | None:
    """照片里记的拍摄地点（WGS-84 的纬度、经度），没有、记坏了就是 None"""
    try:
        g = im.getexif().get_ifd(0x8825)
        lat, lng = _deg(g[2]), _deg(g[4])
        if g.get(1) in ("S", b"S"):
            lat = -lat
        if g.get(3) in ("W", b"W"):
            lng = -lng
    except Exception:   # 没有 GPS 这一块、格式不对：都当没记
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180) or (lat == 0 and lng == 0):
        return None
    return lat, lng


def taken_of(im: Image.Image) -> float | None:
    """拍摄时刻（照片里记的本地时间，按服务器时区读成时间戳；只用来在界面上提一句，不进账）"""
    try:
        exif = im.getexif()
        raw = exif.get_ifd(0x8769).get(0x9003) or exif.get(0x0132)
        return datetime.strptime(str(raw).strip("\x00 "), "%Y:%m:%d %H:%M:%S").timestamp() if raw else None
    except Exception:
        return None


def rgb(im: Image.Image) -> Image.Image:
    """摆正方向、去掉透明（铺白底），转成 JPEG 能存的 RGB"""
    im = ImageOps.exif_transpose(im)
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.getchannel("A"))
        return bg
    return im.convert("RGB") if im.mode != "RGB" else im


def jpeg(im: Image.Image, side: int | None = None, box: tuple[int, int] | None = None, quality: int = 86) -> tuple[bytes, int, int]:
    """存成 JPEG（不带 EXIF），side 是长边上限、box 是宽高上限（都只缩不放）。返回 (字节, 宽, 高)"""
    if side and max(im.size) > side:
        im = im.copy()
        im.thumbnail((side, side), Image.LANCZOS)
    if box and (im.width > box[0] or im.height > box[1]):
        im = im.copy()
        im.thumbnail(box, Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality, optimize=True, progressive=True)
    return buf.getvalue(), im.width, im.height


def to_jpeg(data: bytes, side: int = 2000) -> bytes:
    """输入框贴图用：转成长边不超过 side 的 JPEG（Claude 看图本来也用不到更大）"""
    return jpeg(rgb(open_image(data)), side=side, quality=85)[0]
