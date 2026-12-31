"""Draws design/themes/vegas/scene.svg, the Vegas theme's floor (SPEC-8 §15, D-303).

Original art: generic casino shapes, no real building, sign, name or logo.
The SVG is the source build_tokens.py reads; this script is only how it was
drawn, kept so the scene can be changed without hand-editing it. Deterministic
(no randomness), so a rerun gives the same file. After changing it:

    uv run python scripts/scene_vegas.py design/themes/vegas/scene.svg
    uv run python scripts/build_tokens.py

Buildings use the quiet roles (far, mid, near, feature); only the lit things use
the bright ones: light (gold bulbs), foam (magenta), star (cyan), detail
(violet), sun (searchlights and reels). Bulbs are gathered into one path per
group, so a whole string of them blinks as one element (rd-lit-1..3, theme.css).
"""
import math
import sys

out = []


def n(v):
    return f"{v:.1f}".rstrip("0").rstrip(".")


def shape(tag, attrs, role, cls="", opacity=None):
    extra = (f' class="{cls}"' if cls else "") + (f' opacity="{opacity}"' if opacity else "")
    out.append(f'<{tag} {attrs} style="fill:var(--rd-scene-{role})"{extra}/>')


def r(x, y, w, h, role, rx=0, **k):
    shape("rect", f'x="{n(x)}" y="{n(y)}" width="{n(w)}" height="{n(h)}"' + (f' rx="{n(rx)}"' if rx else ""), role, **k)


def c(x, y, rad, role, **k):
    shape("circle", f'cx="{n(x)}" cy="{n(y)}" r="{n(rad)}"', role, **k)


def e(x, y, rx, ry, role, **k):
    shape("ellipse", f'cx="{n(x)}" cy="{n(y)}" rx="{n(rx)}" ry="{n(ry)}"', role, **k)


def p(d, role, **k):
    shape("path", f'd="{d}"', role, **k)


def line(d, role, width=2, cls="", opacity=None):
    """A neon tube: an unfilled stroke."""
    extra = (f' class="{cls}"' if cls else "") + (f' opacity="{opacity}"' if opacity else "")
    out.append(f'<path d="{d}" fill="none" style="stroke:var(--rd-scene-{role})" '
               f'stroke-width="{n(width)}" stroke-linecap="round" stroke-linejoin="round"{extra}/>')


def poly(pts):
    return "M" + "L".join(f"{n(x)} {n(y)}" for x, y in pts) + "Z"


def loop(pts):
    """A closed outline for `line`: ends on its first point, because the PNG
    renderer strokes a subpath's points and doesn't draw Z's closing side."""
    pts = list(pts)
    return "M" + "L".join(f"{n(x)} {n(y)}" for x, y in pts + pts[:1])


def dot(x, y, s):
    """A bulb as a closed curve, so many fit in one path."""
    k = s * 0.55
    return (f"M{n(x - s)} {n(y)} C{n(x - s)} {n(y - k)} {n(x - k)} {n(y - s)} {n(x)} {n(y - s)} "
            f"C{n(x + k)} {n(y - s)} {n(x + s)} {n(y - k)} {n(x + s)} {n(y)} "
            f"C{n(x + s)} {n(y + k)} {n(x + k)} {n(y + s)} {n(x)} {n(y + s)} "
            f"C{n(x - k)} {n(y + s)} {n(x - s)} {n(y + k)} {n(x - s)} {n(y)} Z")


def spot(x, y):
    """A bulb as a zero-length stroke, which round caps draw as a dot: a tenth
    of `dot`'s size, and the whole scene is inline in every page."""
    return f"M{n(x)} {n(y)}H{n(x)}"


bulbs = {}


def chase(points, s=1.7):
    """A string of bulbs, dealt over the three blink groups so the light runs."""
    for i, (x, y) in enumerate(points):
        bulbs.setdefault((i % 3 + 1, s), []).append(spot(x, y))


def along(x0, y0, x1, y1, step=8):
    k = max(1, round(math.hypot(x1 - x0, y1 - y0) / step))
    return [(x0 + (x1 - x0) * i / k, y0 + (y1 - y0) * i / k) for i in range(k)]


def ring(cx, cy, rad, count, a0=0.0, a1=360.0):
    return [(cx + rad * math.cos(math.radians(a0 + (a1 - a0) * i / count)),
             cy + rad * math.sin(math.radians(a0 + (a1 - a0) * i / count))) for i in range(count)]


# ---- suits, centred on (x, y), about 2s tall
def heart(x, y, s):
    return (f"M{n(x)} {n(y + s)} C{n(x - 1.7 * s)} {n(y - .1 * s)} {n(x - .9 * s)} {n(y - 1.3 * s)} {n(x)} {n(y - .4 * s)} "
            f"C{n(x + .9 * s)} {n(y - 1.3 * s)} {n(x + 1.7 * s)} {n(y - .1 * s)} {n(x)} {n(y + s)} Z")


def diamond(x, y, s):
    return poly([(x, y - s), (x + .72 * s, y), (x, y + s), (x - .72 * s, y)])


def stem(x, y, s):
    return poly([(x, y + .1 * s), (x + .42 * s, y + s), (x - .42 * s, y + s)])


def spade(x, y, s):
    return (f"M{n(x)} {n(y - s)} C{n(x + 1.7 * s)} {n(y + .1 * s)} {n(x + .8 * s)} {n(y + 1.1 * s)} {n(x)} {n(y + .35 * s)} "
            f"C{n(x - .8 * s)} {n(y + 1.1 * s)} {n(x - 1.7 * s)} {n(y + .1 * s)} {n(x)} {n(y - s)} Z ") + stem(x, y, s)


def club(x, y, s):
    return " ".join([dot(x, y - .5 * s, .45 * s), dot(x - .5 * s, y + .22 * s, .45 * s),
                     dot(x + .5 * s, y + .22 * s, .45 * s), stem(x, y, s)])


# ------------------------------------------------------------- the sky
for x, y, s in [(40, 34, 1.4), (118, 78, 1), (300, 20, 1.2), (356, 60, 1), (520, 84, 1), (575, 22, 1.2),
                (880, 20, 1.2), (930, 70, 1), (1060, 30, 1.2), (1130, 88, 1), (1300, 22, 1.4), (1408, 70, 1)]:
    c(x, y, s, "sun")

# Searchlights, faint and crossing, from behind the tower and both ends.
for x0, x1, x2 in [(640, 440, 500), (690, 610, 650), (750, 790, 830), (800, 940, 1000),
                   (190, 60, 110), (210, 330, 380), (1240, 1060, 1110), (1262, 1350, 1400)]:
    p(poly([(x0 - 2, 228), (x1, 0), (x2, 0), (x0 + 2, 228)]), "sun", opacity="0.11")


def firework(cx, cy, rad, role, cls, rays=14):
    d = []
    for i in range(rays):
        a = 2 * math.pi * i / rays
        inner, outer = rad * .34, rad * (1 if i % 2 else .74)
        d.append(f"M{n(cx + inner * math.cos(a))} {n(cy + inner * math.sin(a))} "
                 f"L{n(cx + outer * math.cos(a))} {n(cy + outer * math.sin(a))}")
    line(" ".join(d), role, 1.8, cls)
    line("".join(spot(x, y) for x, y in ring(cx, cy, rad * 1.14, rays)), "light", 3.2, cls)


firework(268, 58, 36, "foam", "rd-burst-1")
firework(566, 46, 28, "star", "rd-burst-2")
firework(884, 48, 32, "detail", "rd-burst-3")
firework(1162, 54, 38, "foam", "rd-burst-2")
firework(72, 74, 24, "star", "rd-burst-3")
firework(1376, 66, 26, "star", "rd-burst-1")

# ------------------------------------------------------------- the strip
for x, w, top in [(-10, 74, 150), (60, 58, 172), (112, 80, 140), (188, 64, 164), (246, 90, 152), (330, 60, 176),
                  (384, 96, 160), (474, 70, 142), (540, 80, 168), (820, 84, 158), (900, 66, 138), (962, 90, 166),
                  (1046, 70, 148), (1112, 84, 170), (1190, 66, 144), (1250, 92, 162), (1336, 60, 150), (1390, 60, 170)]:
    r(x, top, w, 240 - top, "far")


def tower(x, w, top, role="mid", trim="star", cols=4):
    """A hotel slab: a neon outline, a roof string of bulbs and lit windows."""
    r(x, top, w, 240 - top, role)
    line(f"M{n(x)} 228 L{n(x)} {n(top)} L{n(x + w)} {n(top)} L{n(x + w)} 228", trim, 1.8)
    chase(along(x + 4, top + 5, x + w - 2, top + 5, 7), 1.4)
    win = []
    for ri, wy in enumerate(range(int(top) + 48, 216, 9)):
        for ci in range(cols):
            if (ci * 3 + ri * 5 + int(x)) % 4 == 0:
                continue
            wx = x + 7 + ci * (w - 18) / (cols - 1)
            win.append(f"M{n(wx)} {wy}H{n(wx + 4)}V{wy + 4}H{n(wx)}Z")
    p("".join(win), "light", opacity="0.75")


# Four towers, a suit in neon on each.
for x, w, top, trim, suit, role in [(140, 58, 96, "star", club, "star"), (500, 62, 86, "foam", heart, "foam"),
                                    (1002, 60, 82, "star", spade, "star"), (1206, 58, 98, "foam", diamond, "foam")]:
    tower(x, w, top, trim=trim)
    p(suit(x + w / 2, top + 27, 13), role)

# The big wheel, left of the tower.
wx, wy, wr = 396, 128, 72
line(f"M{wx} {wy} L{wx - 34} 228 M{wx} {wy} L{wx + 34} 228", "feature", 5)
spokes = " ".join(f"M{n(wx)} {n(wy)} L{n(x)} {n(y)}" for x, y in ring(wx, wy, wr, 16))
line(spokes, "detail", 1.2)
for rad, role, w in ((wr, "foam", 3), (wr - 9, "star", 1.4)):
    pts = ring(wx, wy, rad, 60)
    line(loop(pts), role, w)
for i, (x, y) in enumerate(ring(wx, wy, wr + 7, 16)):
    c(x, y, 4, ("light", "star", "foam", "detail")[i % 4])
c(wx, wy, 8, "light")
chase(ring(wx, wy, wr - 4.5, 36), 1.4)

# ---- The signature: a casino tower built as a slot machine, centred on x=720.
# Sunburst crown behind it.
for i in range(13):
    a = math.radians(180 + i * 15)
    x1, y1 = 720 + 82 * math.cos(a), 84 + 82 * math.sin(a)
    line(f"M{n(720 + 60 * math.cos(a))} {n(84 + 60 * math.sin(a))} L{n(x1)} {n(y1)}",
         ("light", "foam")[i % 2], 3, f"rd-lit-{i % 3 + 1}")
p("M610 240 L610 176 L640 160 L800 160 L830 176 L830 240 Z", "near")              # podium wings
p("M640 240 L640 82 C640 6 800 6 800 82 L800 240 Z", "feature")                     # the machine
line("M640 228 L640 82 C640 6 800 6 800 82 L800 228", "foam", 3.5)
# The arch's bulbs, then the sides.
arch = []
for i in range(23):
    t = i / 22
    arch.append(((1 - t) ** 3 * 648 + 3 * (1 - t) ** 2 * t * 648 + 3 * (1 - t) * t * t * 792 + t ** 3 * 792,
                 (1 - t) ** 3 * 82 + 3 * (1 - t) ** 2 * t * 15 + 3 * (1 - t) * t * t * 15 + t ** 3 * 82))
chase(along(648, 226, 648, 86) + arch + along(792, 90, 792, 230), 2)
# A star over the reels.
star = []
for i in range(10):
    a = math.radians(-90 + i * 36)
    rad = 19 if i % 2 == 0 else 8
    star.append((720 + rad * math.cos(a), 63 + rad * math.sin(a)))
p(poly(star), "light")
c(678, 70, 4.5, "star", cls="rd-lit-1")
c(762, 70, 4.5, "star", cls="rd-lit-2")
# Three reels: a win.
r(658, 90, 124, 54, "foam", rx=6)
r(661, 93, 118, 48, "mid", rx=4)
for x in (665, 703, 741):
    r(x, 97, 34, 40, "sun", rx=3)
    p(poly([(x + 6, 102), (x + 28, 102), (x + 28, 108), (x + 18, 132), (x + 10, 132), (x + 20, 109), (x + 6, 109)]), "foam")
# The lever.
r(800, 122, 14, 8, "near")
line("M814 126 L826 88", "detail", 4)
c(827, 84, 8, "foam")
# Paytable: the four suits, then the payout tray as the way in.
for x, suit, role in ((670, club, "star"), (703, heart, "foam"), (737, spade, "star"), (770, diamond, "foam")):
    p(suit(x, 161, 8), role)
r(664, 178, 112, 5, "light", rx=2.5)
p("M672 228 L672 204 C672 186 768 186 768 204 L768 228 Z", "near")
p("M686 228 L686 208 C686 196 754 196 754 208 L754 228 Z", "sun")
chase([(x, 193 + (x - 720) ** 2 / 300) for x in range(676, 768, 8)], 1.5)
# Coins spilling from the tray.
for x, y in [(700, 224), (709, 220), (718, 225), (727, 219), (736, 224), (745, 221), (713, 214), (731, 213)]:
    e(x, y, 4.5, 3, "light")
# Marquee wings either side of the machine.
for x0, x1 in ((614, 636), (804, 826)):
    line(f"M{x0} 184 L{x1} 184 M{x0} 194 L{x1} 194 M{x0} 204 L{x1} 204", "star", 2)

# Two giant dice, tumbled, on the right of the tower.
DIE = {5: [(-.5, -.5), (.5, -.5), (0, 0), (-.5, .5), (.5, .5)],
       6: [(-.5, -.55), (-.5, 0), (-.5, .55), (.5, -.55), (.5, 0), (.5, .55)]}


def die(cx, cy, half, turn, pips, body, trim):
    a = math.radians(turn)

    def at(u, v):
        return (cx + half * (u * math.cos(a) - v * math.sin(a)), cy + half * (u * math.sin(a) + v * math.cos(a)))
    corners = [at(-1, -1), at(1, -1), at(1, 1), at(-1, 1)]
    p(poly(corners), body)
    line(loop(corners), trim, 2.6)
    line("".join(spot(*at(u, v)) for u, v in DIE[pips]), "sun", half * .34)


die(880, 194, 26, -14, 6, "feature", "foam")
die(938, 201, 21, 17, 5, "feature", "star")

# Chips stacked by the wheel's foot.
for x, count, roles in ((470, 7, ("foam", "sun")), (494, 4, ("star", "sun"))):
    for i in range(count):
        y = 222 - i * 5.5
        r(x - 11, y, 22, 5, roles[0], rx=2.4)
        r(x - 6, y, 3, 5, roles[1])
        r(x + 3, y, 3, 5, roles[1])

# A cocktail in neon tube, on its own pole.
r(1106, 150, 5, 80, "near")
line("M1084 104 L1133 104 L1108.5 130 L1084 104 M1108.5 130 L1108.5 148 M1096 150 L1121 150", "foam", 3)
line("M1102 118 L1126 90", "star", 2)
c(1109, 111, 4.5, "light")

# A hand of cards at the right end, the middle one on top.
for turn, suit, role in ((-24, spade, "detail"), (24, club, "detail"), (0, heart, "foam")):
    a = math.radians(turn)

    def at(u, v, a=a):
        return (1316 + u * math.cos(a) - v * math.sin(a), 236 + u * math.sin(a) + v * math.cos(a))
    corners = [at(-19, -82), at(19, -82), at(19, -14), at(-19, -14)]
    p(poly(corners), "sun")
    line(loop(corners), "feature", 1.5)
    # The outer two wear theirs near the corner the middle card leaves showing.
    x, y = at(0, -50) if not turn else at(turn / 3.2, -68)
    p(suit(x, y, 13 if not turn else 7), role)


def palm(x, top, lean=0):
    """A palm with its trunk wrapped in lights."""
    line(f"M{x} 230 Q{x + lean} {(230 + top) / 2} {x + lean} {top}", "near", 4)
    for dx, dy in ((-24, 7), (-19, -7), (-7, -14), (7, -14), (19, -7), (24, 7)):
        line(f"M{x + lean} {top} Q{n(x + lean + dx * .6)} {n(top + dy - 7)} {x + lean + dx} {top + dy + 5}", "detail", 3)
    chase([(x + lean * (1 - (1 - t) ** 2), 228 + (top - 228) * t) for t in (.12, .28, .44, .6, .76, .92)], 1.5)


for x, top, lean in ((22, 172, 5), (112, 184, -4), (304, 180, 4), (590, 180, -5), (984, 178, 5),
                     (1080, 190, -3), (1184, 180, 4), (1386, 174, -5)):
    palm(x, top, lean)


# Dancing fountains in two pools.
def fountain(cx, half):
    e(cx, 229, half + 8, 5, "star", opacity="0.55")
    for i, (off, height) in enumerate(((-1, 26), (-.6, 40), (-.2, 56), (.2, 56), (.6, 40), (1, 26))):
        x = cx + off * half
        bend = 10 * (1 if off > 0 else -1)
        line(f"M{n(x)} 228 Q{n(x)} {n(228 - 1.7 * height)} {n(x + bend)} {n(228 - height * .45)}",
             "star", 2.2, f"rd-lit-{i % 3 + 1}")


fountain(246, 34)
fountain(1150, 26)

# ------------------------------------------------------------- the floor
# Casino carpet: a ground band of lozenges under a string of footlights.
r(0, 228, 1440, 12, "near")
p(" ".join(diamond(x, 235, 4.2) for x in range(12, 1440, 24)), "foam")
p(" ".join(diamond(x, 235, 2.4) for x in range(24, 1440, 24)), "light")
chase([(x, 228.6) for x in range(4, 1440, 9)], 1.6)

for (group, size), dots in bulbs.items():
    line("".join(dots), "light", size * 2, f"rd-lit-{group}")

svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1440 240" width="1440" height="240" '
       'preserveAspectRatio="xMidYMax slice"><title>Vegas floor: a slot-machine tower between neon signs, dice, '
       'a big wheel, fountains and fireworks</title>' + "".join(out) + "</svg>\n")
with open(sys.argv[1], "w") as f:
    f.write(svg)
print(len(out), "shapes")
