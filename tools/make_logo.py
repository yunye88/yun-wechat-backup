# -*- coding: utf-8 -*-
"""生成「雲·备份」深色版应用图标：圆角方形 + 雲字 + 版本号 + 作者。

输出（wxarchive/ui/web/assets/）：
  logo.png      1024×1024
  logo-512.png  512×512
  logo-128.png  128×128
  logo.ico      16/24/32/48/64/128/256 多尺寸
"""
import os
import numpy as np
from PIL import Image, ImageDraw, ImageFont

S = 1024
RADIUS = 232                     # 约 0.226 × 边长，贴近 iOS squircle 观感
TOP = np.array([50, 50, 57])     # 顶部：#323239
BOT = np.array([24, 24, 28])     # 底部：#18181c

OUT = r"E:\个人存储\微信备份项目\wxarchive\ui\web\assets"
FONT_BD = r"C:\Windows\Fonts\msyhbd.ttc"
FONT_RG = r"C:\Windows\Fonts\msyh.ttc"

VERSION = "v1.0.0"
AUTHOR = "雲晔"


def build() -> Image.Image:
    ys = np.linspace(0, 1, S).reshape(S, 1, 1)
    arr = (TOP[None, None, :] * (1 - ys) + BOT[None, None, :] * ys)
    arr = np.repeat(arr, S, axis=1).astype(np.uint8)
    base = Image.fromarray(arr, "RGB").convert("RGBA")

    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, S - 1, S - 1], radius=RADIUS, fill=255)

    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    img.paste(base, (0, 0), mask)

    d = ImageDraw.Draw(img)
    # 顶部一道内高光，做出玻璃质感而非平涂
    d.rounded_rectangle([3, 3, S - 4, S - 4], radius=RADIUS - 2,
                        outline=(255, 255, 255, 30), width=3)

    def center(txt, font, cy, fill):
        box = d.textbbox((0, 0), txt, font=font)
        w, h = box[2] - box[0], box[3] - box[1]
        d.text(((S - w) / 2 - box[0], cy - h / 2 - box[1]), txt, font=font, fill=fill)

    # 主字「雲」：按实际字框缩放到目标高度，避免汉字字框比字号大导致溢出
    probe = ImageFont.truetype(FONT_RG, 200)
    pb = d.textbbox((0, 0), "雲", font=probe)
    target_h = 430
    f_yun = ImageFont.truetype(FONT_RG, int(200 * target_h / (pb[3] - pb[1])))
    center("雲", f_yun, 400, (255, 255, 255, 255))

    # 底部署名：版本号 / 作者
    f_ver = ImageFont.truetype(FONT_BD, 62)
    f_aut = ImageFont.truetype(FONT_RG, 54)
    center(VERSION, f_ver, 692, (206, 206, 218, 255))
    center("雲 晔", f_aut, 784, (162, 162, 176, 255))

    return img


def main():
    os.makedirs(OUT, exist_ok=True)
    icon = build()
    icon.save(os.path.join(OUT, "logo.png"))
    icon.resize((512, 512), Image.LANCZOS).save(os.path.join(OUT, "logo-512.png"))
    icon.resize((128, 128), Image.LANCZOS).save(os.path.join(OUT, "logo-128.png"))
    icon.save(os.path.join(OUT, "logo.ico"),
              sizes=[(16, 16), (24, 24), (32, 32), (48, 48),
                     (64, 64), (128, 128), (256, 256)])
    for n in ("logo.png", "logo-512.png", "logo-128.png", "logo.ico"):
        p = os.path.join(OUT, n)
        print(f"{n:14s} {os.path.getsize(p) / 1024:8.1f} KB")


if __name__ == "__main__":
    main()