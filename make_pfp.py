#!/usr/bin/env python3
from PIL import Image, ImageDraw
import math, os

S = 1024
OUT = os.path.expanduser("~/projects/tg-roulette/pfp")
os.makedirs(OUT, exist_ok=True)

def gradient(c1, c2):
    img = Image.new("RGB", (S, S))
    px = img.load()
    for y in range(S):
        for x in range(S):
            t = (x + y) / (2 * S)
            px[x, y] = tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3))
    return img

def dots(d, cx, cy, r, color, n=3, gap=70):
    start = cx - (n - 1) * gap / 2
    for i in range(n):
        x = start + i * gap
        d.ellipse([x - r, cy - r, x + r, cy + r], fill=color)

# ---- Option 1: two chat bubbles (typing) ----
def opt_bubbles():
    img = gradient((42, 15, 74), (124, 58, 237))     # deep purple -> violet
    d = ImageDraw.Draw(img)
    # left bubble (stranger 1)
    d.rounded_rectangle([110, 300, 610, 560], 90, fill=(255, 255, 255))
    d.polygon([(230, 540), (330, 540), (250, 640)], fill=(255, 255, 255))
    dots(d, 230, 430, 26, (124, 58, 237))
    dots(d, 360, 430, 26, (124, 58, 237))
    dots(d, 490, 430, 26, (124, 58, 237))
    # right bubble (stranger 2)
    d.rounded_rectangle([430, 560, 920, 800], 90, fill=(255, 77, 141))
    d.polygon([(760, 780), (860, 780), (800, 900)], fill=(255, 77, 141))
    dots(d, 560, 680, 24, (255, 255, 255))
    dots(d, 675, 680, 24, (255, 255, 255))
    dots(d, 790, 680, 24, (255, 255, 255))
    img.save(f"{OUT}/pfp1.png")

# ---- Option 2: incognito (mask: hat + glasses) ----
def opt_mask():
    img = gradient((17, 24, 39), (109, 40, 217))
    d = ImageDraw.Draw(img)
    W = (255, 255, 255)
    # hat
    d.ellipse([300, 250, 724, 560], fill=W)              # crown
    d.rounded_rectangle([240, 470, 784, 540], 40, fill=W)  # brim
    # glasses
    d.rounded_rectangle([300, 600, 500, 720], 40, fill=None, outline=W, width=34)
    d.rounded_rectangle([524, 600, 724, 720], 40, fill=None, outline=W, width=34)
    d.line([500, 660, 524, 660], fill=W, width=34)
    img.save(f"{OUT}/pfp2.png")

# ---- Option 3: two people + heart ----
def opt_people():
    img = gradient((76, 5, 60), (219, 39, 119))         # plum -> pink
    d = ImageDraw.Draw(img)
    W = (255, 255, 255)
    d.ellipse([210, 300, 470, 560], fill=W)             # left head
    d.rounded_rectangle([130, 560, 550, 900], 120, fill=W)
    d.ellipse([554, 340, 814, 600], fill=(255, 214, 230))  # right head (tinted)
    d.rounded_rectangle([474, 600, 894, 940], 120, fill=(255, 214, 230))
    # heart
    d.ellipse([745, 250, 885, 390], fill=(255, 77, 141))
    d.ellipse([835, 250, 975, 390], fill=(255, 77, 141))
    d.polygon([(745, 320), (975, 320), (860, 480)], fill=(255, 77, 141))
    img.save(f"{OUT}/pfp3.png")

opt_bubbles(); opt_mask(); opt_people()
print("\n".join(f"{OUT}/{f}" for f in ["pfp1.png","pfp2.png","pfp3.png"]))
