"""LINE で使う画像を作る(本体仕様書 §15.1 の M12 の手順4)。

- ペルソナのアイコン: 背景が「好きな色」、絵が「好きな食べ物」。未設定(灰色、吹き出し)を含めて 17 × 17 通り。
- リッチメニュー: 「相手を選ぶ」と「Web を開く」。
- 絵は、このスクリプトの中の図形だけで描く(ほかの人の素材は使わない)。文字は BIZ UDゴシック(SIL OFL)。

Pillow が要る(プロジェクトの依存には入れていない)。絵を変えたときだけ実行し、できた画像をコミットする:

    python scripts/make_line_icons.py
    python scripts/make_line_icons.py --sheet 一覧.png   # 見た目の確認用の一覧も作る
"""

from __future__ import annotations

import argparse
import math
from collections.abc import Callable
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent.parent
ICONS = ROOT / "web" / "public" / "line-icons"
MENU = ROOT / "assets" / "line" / "richmenu.png"
FONT = "C:/Windows/Fonts/BIZ-UDGothicB.ttc"
SIZE = 200  # できあがりの大きさ
S = 800  # 描くときの大きさ(縮めて、なめらかにする)
INK = "#4a3328"  # 輪郭の色

COLORS = {
    "red": "#e5483f", "blue": "#3b74d6", "yellow": "#f7d038", "green": "#4caf62", "white": "#ffffff",
    "black": "#2b2b2f", "pink": "#f598b7", "purple": "#8e5cc4", "orange": "#f5923a", "light_blue": "#8fd3f2",
    "brown": "#93633f", "gray": "#9a9da3", "gold": "#cfa52f", "silver": "#c5cad1", "navy": "#243a6b",
    "yellow_green": "#a9d24a", "none": "#d9dbdf",
}  # fmt: skip

Draw = ImageDraw.ImageDraw


def leaf(d: Draw, x: int, y: int, w: int = 130, h: int = 70, angle: float = -30) -> None:
    points = []
    for i in range(41):
        t = i / 40 * 2 * math.pi
        px, py = math.cos(t) * w / 2, math.sin(t) * h / 2 * abs(math.sin(t)) ** 0.4
        a = math.radians(angle)
        points.append((x + px * math.cos(a) - py * math.sin(a), y + px * math.sin(a) + py * math.cos(a)))
    d.polygon(points, fill="#4c9a3f")


def apple(d: Draw) -> None:
    d.ellipse((190, 260, 440, 620), fill="#d8342c")
    d.ellipse((360, 260, 610, 620), fill="#d8342c")
    d.line((400, 310, 420, 190), fill="#6b4226", width=24)
    leaf(d, 490, 215)
    d.ellipse((240, 320, 300, 420), fill="#f0857c")


def mandarin(d: Draw) -> None:
    d.ellipse((180, 250, 620, 620), fill="#f58a1f")
    d.ellipse((240, 310, 320, 380), fill="#ffc37a")
    d.ellipse((382, 262, 418, 298), fill="#4c7a34")
    leaf(d, 470, 235)


def strawberry(d: Draw) -> None:
    d.polygon([(400, 640), (250, 500), (200, 360), (250, 290), (550, 290), (600, 360), (550, 500)], fill="#e23b4b")
    d.ellipse((195, 260, 400, 450), fill="#e23b4b")
    d.ellipse((400, 260, 605, 450), fill="#e23b4b")
    for x, y in ((300, 400), (400, 380), (500, 400), (345, 480), (455, 480), (400, 560)):
        d.ellipse((x - 10, y - 15, x + 10, y + 15), fill="#ffe08a")
    for angle in (-160, -125, -90, -55, -20):
        a = math.radians(angle)
        tip = (400 + 150 * math.cos(a), 285 + 90 * math.sin(a) + 25)
        d.polygon([(360, 295), tip, (440, 295)], fill="#4c9a3f")


def banana(d: Draw) -> None:
    outer = [(400 + 270 * math.cos(math.radians(a)), 300 + 290 * math.sin(math.radians(a))) for a in range(5, 166, 5)]
    inner = [(400 + 235 * math.cos(math.radians(a)), 250 + 175 * math.sin(math.radians(a))) for a in range(165, 4, -5)]
    d.polygon(outer + inner, fill="#f6cf3c")
    d.line((645, 300, 665, 215), fill="#7a5a24", width=34)
    d.ellipse((128, 340, 176, 388), fill="#7a5a24")


def chocolate(d: Draw) -> None:
    d.rounded_rectangle((220, 200, 580, 620), 24, fill="#5b3420")
    for row in range(3):
        for col in range(2):
            x, y = 245 + col * 160, 222 + row * 130
            d.rounded_rectangle((x, y, x + 150, y + 118), 14, fill="#7b4a2e")
            d.line((x + 18, y + 18, x + 100, y + 18), fill="#a06a48", width=10)
    d.polygon([(220, 470), (580, 420), (580, 640), (220, 640)], fill="#d8433d")


def cake(d: Draw) -> None:
    d.polygon([(170, 390), (560, 290), (640, 390)], fill="#fff6e8")
    d.rectangle((170, 390, 640, 620), fill="#f6d58b")
    d.rectangle((170, 390, 640, 440), fill="#fff6e8")
    d.rectangle((170, 505, 640, 545), fill="#fff6e8")
    for x in (260, 400, 540):
        d.ellipse((x - 22, 503, x + 22, 547), fill="#e23b4b")
    d.ellipse((420, 210, 540, 350), fill="#e23b4b")


def ice_cream(d: Draw) -> None:
    d.polygon([(265, 410), (535, 410), (400, 680)], fill="#dca45a")
    for k in range(-2, 3):
        d.line((400 + k * 60, 410, 400 + k * 10 + 40, 640 - abs(k) * 90), fill="#b87f38", width=9)
    d.ellipse((235, 190, 565, 460), fill="#fff0d2")
    for x in (270, 355, 440, 520):
        d.ellipse((x - 50, 375, x + 50, 465), fill="#fff0d2")
    d.ellipse((365, 130, 435, 200), fill="#e23b4b")


def bread(d: Draw) -> None:
    d.rounded_rectangle((220, 320, 580, 630), 30, fill="#b9763a")
    d.ellipse((180, 200, 430, 430), fill="#b9763a")
    d.ellipse((370, 200, 620, 430), fill="#b9763a")
    d.rounded_rectangle((258, 340, 542, 595), 20, fill="#fbe3b4")
    d.ellipse((218, 237, 430, 400), fill="#fbe3b4")
    d.ellipse((370, 237, 582, 400), fill="#fbe3b4")


def onigiri(d: Draw) -> None:
    d.polygon([(400, 190), (190, 590), (610, 590)], fill="#fffdf6")
    d.line((400, 220, 215, 575, 585, 575, 400, 220), fill="#fffdf6", width=90, joint="curve")
    for x, y in ((400, 220), (215, 575), (585, 575)):
        d.ellipse((x - 45, y - 45, x + 45, y + 45), fill="#fffdf6")
    d.rectangle((315, 440, 485, 620), fill="#24382c")


def bowl(d: Draw, color: str) -> None:
    d.pieslice((160, 180, 640, 660), 0, 180, fill=color)
    d.rectangle((320, 630, 480, 675), fill=color)


def ramen(d: Draw) -> None:
    for x in (520, 575):
        d.line((x - 110, 400, x + 40, 130), fill="#9a5b32", width=20)
    d.ellipse((160, 310, 640, 520), fill="#e9b04e")
    for k in range(4):
        d.arc((200 + k * 50, 330 + k * 8, 420 + k * 50, 450 + k * 8), 180, 360, fill="#fbe3a0", width=14)
    d.ellipse((215, 350, 335, 440), fill="#fffdf6")
    d.ellipse((245, 370, 305, 420), fill="#f59a2c")
    d.ellipse((440, 355, 560, 440), fill="#fffdf6")
    d.arc((470, 372, 530, 422), 0, 300, fill="#ee6f9a", width=13)
    bowl_mask = "#c8372f"
    d.pieslice((160, 190, 640, 660), 0, 180, fill=bowl_mask)
    d.rectangle((320, 635, 480, 675), fill=bowl_mask)


def curry(d: Draw) -> None:
    d.ellipse((120, 290, 680, 630), fill="#eef2f6")
    d.ellipse((165, 325, 635, 590), fill="#fffdf6")
    d.pieslice((165, 325, 635, 590), -80, 100, fill="#a9632a")
    d.ellipse((350, 350, 480, 560), fill="#a9632a")
    for x, y, color in ((470, 420, "#f08a2c"), (540, 480, "#f2d16b"), (450, 515, "#f2d16b"), (555, 400, "#f08a2c")):
        d.rounded_rectangle((x - 32, y - 26, x + 32, y + 26), 12, fill=color)
    for x, y in ((240, 440), (290, 400), (300, 490), (230, 490)):
        d.ellipse((x - 14, y - 8, x + 14, y + 8), fill="#dcd9cc")


def sushi(d: Draw) -> None:
    d.rounded_rectangle((190, 430, 610, 610), 80, fill="#fffdf6")
    d.rounded_rectangle((150, 290, 650, 480), 95, fill="#f2703f")
    for x in (250, 350, 450, 550):
        d.line((x - 25, 455, x + 35, 315), fill="#ffc2a0", width=18)
    d.rectangle((365, 285, 435, 612), fill="#24382c")


def fish(d: Draw) -> None:
    d.polygon([(560, 400), (700, 270), (700, 530)], fill="#5f8fae")
    d.ellipse((110, 250, 620, 550), fill="#7fb0cc")
    d.pieslice((110, 250, 620, 550), 20, 160, fill="#e6f1f6")
    d.polygon([(330, 262), (450, 180), (480, 285)], fill="#5f8fae")
    d.arc((190, 290, 330, 510), -70, 70, fill="#5f8fae", width=14)
    d.ellipse((185, 345, 235, 395), fill="#ffffff")
    d.ellipse((200, 358, 226, 384), fill="#22303a")


def natto(d: Draw) -> None:
    beans = [(x, y) for y, xs in ((300, (310, 400, 490)), (360, (250, 345, 450, 550))) for x in xs]
    for x, y in beans:
        d.ellipse((x - 62, y - 46, x + 62, y + 46), fill="#8a5a24")
        d.ellipse((x - 54, y - 40, x + 50, y + 34), fill="#c48a3c")
        d.ellipse((x - 34, y - 26, x - 8, y - 10), fill="#ecc98a")
    for x in (300, 380, 470):
        d.arc((x - 30, 130, x + 60, 300), 100, 250, fill="#f1e2bd", width=9)
    d.pieslice((160, 130, 640, 660), 0, 180, fill="#3f6f9e")
    d.rectangle((320, 635, 480, 675), fill="#3f6f9e")


def green_pepper(d: Draw) -> None:
    d.ellipse((200, 250, 400, 640), fill="#3f9a45")
    d.ellipse((400, 250, 600, 640), fill="#3f9a45")
    d.ellipse((295, 240, 505, 665), fill="#55b35a")
    d.line((400, 280, 400, 190, 450, 150), fill="#2f6f35", width=38, joint="curve")
    d.ellipse((232, 330, 268, 480), fill="#8fd08f")


def tomato(d: Draw) -> None:
    d.ellipse((165, 260, 635, 640), fill="#e2402f")
    d.ellipse((225, 330, 300, 400), fill="#f58d7f")
    for k in range(5):
        a = math.radians(-90 + k * 72)
        tip = (400 + 135 * math.cos(a), 300 + 85 * math.sin(a))
        side = (-math.sin(a) * 26, math.cos(a) * 26)
        d.polygon([(400 + side[0], 300 + side[1]), tip, (400 - side[0], 300 - side[1])], fill="#3f8f3c")
    d.line((400, 300, 410, 205), fill="#3f8f3c", width=22)


def bubble(d: Draw) -> None:
    d.rounded_rectangle((150, 210, 650, 540), 120, fill="#ffffff")
    d.polygon([(270, 520), (250, 660), (400, 530)], fill="#ffffff")
    for x in (290, 400, 510):
        d.ellipse((x - 30, 345, x + 30, 405), fill="#8b9099")


FOODS: dict[str, Callable[[Draw], None]] = {
    "apple": apple, "mandarin": mandarin, "strawberry": strawberry, "banana": banana, "chocolate": chocolate,
    "cake": cake, "ice_cream": ice_cream, "bread": bread, "onigiri": onigiri, "ramen": ramen, "curry": curry,
    "sushi": sushi, "fish": fish, "natto": natto, "green_pepper": green_pepper, "tomato": tomato, "none": bubble,
}  # fmt: skip


def grow(mask: Image.Image, radius: int) -> Image.Image:
    """形を、外側へ太らせる。"""
    return mask.filter(ImageFilter.GaussianBlur(radius / 2)).point(lambda v: 255 if v > 12 else 0)


def food_layer(draw_food: Callable[[Draw], None]) -> Image.Image:
    """絵に、輪郭と白いふちを付ける(背景と同じ色でも、溶けないように)。"""
    art = Image.new("RGBA", (S, S))
    draw_food(ImageDraw.Draw(art))
    shape = art.getchannel("A")
    ink, white = grow(shape, 10), grow(shape, 46)
    edge = grow(white, 6)  # 白い背景でも、ふちが見えるように
    layer = Image.new("RGBA", (S, S))
    for mask, color in ((edge, "#b9bcc2"), (white, "#ffffff"), (ImageChops.lighter(ink, shape), INK)):
        layer.paste(Image.new("RGBA", (S, S), color), (0, 0), mask)
    layer.alpha_composite(art)
    return layer


def make_icons() -> None:
    ICONS.mkdir(parents=True, exist_ok=True)
    for old in ICONS.glob("*.png"):
        old.unlink()
    for food, draw_food in FOODS.items():
        layer = food_layer(draw_food)
        for color, code in COLORS.items():
            image = Image.new("RGBA", (S, S), code)
            image.alpha_composite(layer)
            small = image.convert("RGB").resize((SIZE, SIZE), Image.Resampling.LANCZOS)
            small.quantize(64, dither=Image.Dither.NONE).save(ICONS / f"{color}-{food}.png", optimize=True)


def make_menu() -> None:
    width, height = 1200, 405
    image = Image.new("RGB", (width, height), "#fff8ef")
    d = ImageDraw.Draw(image)
    big, small = ImageFont.truetype(FONT, 58), ImageFont.truetype(FONT, 30)
    texts = (("相手を選ぶ", "話すペルソナを切り替えます"), ("Web を開く", "設定・記憶・連携の解除"))
    for index, (title, note) in enumerate(texts):
        left = index * width // 2
        box = (left + 20, 24, left + width // 2 - 20, height - 24)
        d.rounded_rectangle(box, 36, fill="#ffffff", outline="#e0a96d", width=5)
        center = left + width // 4
        d.text((center, 175), title, font=big, fill=INK, anchor="mm")
        d.text((center, 265), note, font=small, fill="#7a6253", anchor="mm")
    MENU.parent.mkdir(parents=True, exist_ok=True)
    image.save(MENU, optimize=True)


def make_sheet(path: str) -> None:
    """見た目の確認用: 縦に食べ物、横に色。"""
    cell = 84
    sheet = Image.new("RGB", (cell * len(COLORS), cell * len(FOODS)), "#777777")
    for row, food in enumerate(FOODS):
        for col, color in enumerate(COLORS):
            icon = Image.open(ICONS / f"{color}-{food}.png").convert("RGB").resize((cell - 4, cell - 4))
            sheet.paste(icon, (col * cell + 2, row * cell + 2))
    sheet.save(path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="LINE で使う画像を作る")
    parser.add_argument("--sheet", help="一覧の画像の保存先")
    args = parser.parse_args()
    make_icons()
    make_menu()
    if args.sheet:
        make_sheet(args.sheet)
    print(f"{len(list(ICONS.glob('*.png')))} 個のアイコンと、リッチメニューの画像を作りました")
