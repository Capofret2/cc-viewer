"""开源版不含「吃什么」（一小圈人分享吃过的店：店铺、点评、照片、评论）。这里只留其余代码要用的名字，一律按「没开」走：
FILE 是空的，网页接口回 404，账号页没有开关、侧边栏没有入口；会话里的 cceat 走到这里也只回一句没开。"""

FILE = None
HERE = ""
CENTER = None
MAX_IMG_BYTES = 0


class Bad(Exception):
    pass


def _off(*args, **kw):
    raise Bad("开源版不含「吃什么」")


version = view = author = save_image = add_place = edit_place = drop_place = _off
add_post = edit_post = drop_post = add_comment = drop_comment = like = handle = wx_send = _off


def img_path(name, thumb=False):
    return None


def av_path(name):
    return None
