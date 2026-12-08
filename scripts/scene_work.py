"""Draws design/themes/work/scene.svg, the Work theme's floor (SPEC-8 §15, D-260).

The SVG is the source build_tokens.py reads; this script is only how it was
drawn, kept so the scene can be changed without hand-editing ~200 shapes.
Deterministic (no randomness), so a rerun gives the same file. After changing it:

    uv run python scripts/scene_work.py design/themes/work/scene.svg
    uv run python scripts/build_tokens.py
"""
import sys

out = []


def r(x, y, w, h, role):
    out.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" style="fill:var(--rd-scene-{role})"/>')


def c(cx, cy, rad, role):
    out.append(f'<circle cx="{cx}" cy="{cy}" r="{rad}" style="fill:var(--rd-scene-{role})"/>')


def e(cx, cy, rx, ry, role):
    out.append(f'<ellipse cx="{cx}" cy="{cy}" rx="{rx}" ry="{ry}" style="fill:var(--rd-scene-{role})"/>')


def p(d, role):
    out.append(f'<path d="{d}" style="fill:var(--rd-scene-{role})"/>')


# Stars, clear of the tower (x 640-800).
for x, y, s in [(96, 30, 1), (212, 52, 1.5), (318, 22, 1.5), (402, 61, 1), (488, 34, 1.5),
                (566, 18, 1), (872, 26, 1.5), (944, 58, 1), (1036, 20, 1.5), (1262, 64, 1),
                (1344, 28, 1.5), (1408, 48, 1)]:
    c(x, y, s, "star")
c(1180, 46, 18, "sun")

# Far: a low band of distant mid-rises, background haze rather than a skyline.
x = -10
far = [(64, 184), (88, 174), (52, 190), (104, 178), (70, 186), (96, 172), (58, 192), (110, 180),
       (76, 188), (92, 176), (60, 182), (100, 190), (84, 174), (66, 186), (108, 180), (72, 192),
       (90, 176), (56, 184), (98, 188), (80, 178)]
for w, top in far:
    if x > 1450:
        break
    r(x, top, w, 240 - top, "far")
    x += w - 2

# The tower: generic stepped supertall, centred on x=720.
blocks = [(678, 92, 84, 148), (688, 58, 64, 34), (697, 32, 46, 26), (705, 16, 30, 16)]
r(718, 2, 4, 14, "feature")                      # mast
for bx, by, bw, bh in blocks:
    r(bx, by, bw, bh, "feature")

# Bands: each setback line, and every 28px down the base block.
bands = {32: (697, 46), 58: (688, 64), 92: (678, 84)}
for y in (120, 148, 176, 204):
    bands[y] = (678, 84)
for y, (bx, bw) in sorted(bands.items()):
    r(bx, y, bw, 2, "detail")

# Lit windows: a grid inside each block, about half lit, never over a band.
band_ys = set(bands)
for bi, (bx, by, bw, bh) in enumerate(blocks):
    bottom = 218 if bi == 0 else by + bh
    cols = range(bx + 5, bx + bw - 5 - 3, 9)
    for ci, wx in enumerate(cols):
        for ri, wy in enumerate(range(by + 5, bottom - 5, 9)):
            if wy < 24:
                continue
            if any(b - 5 <= wy <= b + 2 for b in band_ys):
                continue
            if (ci * 3 + ri * 7 + bi) % 5 < 2:
                continue
            r(wx, wy, 4, 5, "light")
r(704, 222, 32, 4, "feature")                    # entrance canopy

# Ground, then the path and pond (detail: foam is kept for the door crowd).
r(0, 228, 1440, 12, "near")
p("M 420 240 C 520 238 620 232 700 228 L 740 228 C 820 232 920 238 1020 240 Z", "detail")
e(560, 233, 30, 4, "detail")

# Park trees: trunks first, then canopies.
trees = [(160, 206, 20, 16), (236, 200, 26, 20), (318, 208, 18, 14), (392, 202, 24, 18),
         (486, 198, 28, 22), (540, 206, 20, 16), (604, 200, 26, 20),
         (836, 200, 26, 20), (898, 206, 20, 16), (956, 198, 28, 22),
         (1046, 204, 22, 17), (1124, 200, 26, 20), (1206, 208, 18, 14), (1282, 202, 24, 18)]
for cx, cy, rx, ry in trees:
    r(cx - 2, cy, 4, 228 - cy, "detail")
for cx, cy, rx, ry in trees:
    e(cx, cy, rx, ry, "mid")

# Low hedges on the ground line.
for cx, rx in [(80, 40), (450, 30), (1000, 30), (1380, 44)]:
    e(cx, 228, rx, 5, "near")

# Lamps along the path.
for lx in (470, 560, 640, 800, 880, 970):
    r(lx - 1, 206, 2, 22, "detail")
    c(lx, 205, 3, "light")


# People, a dog and a cat (owner, 2026-12-07). One file draws day and night, so
# "fewer at night" is done with colour: the door crowd is in foam, which at
# night is exactly the tower's feature colour (theme.json), so they vanish into
# it; the walkers out on the path are in detail and stay after dark.
def person(x, role, stride=1):
    """A 10px figure whose feet end on the ground line (y=228), so nothing of a
    door-crowd figure shows against the ground strip at night: head, torso,
    two legs (walking when stride)."""
    c(x, 218.6, 1.5, role)
    r(x - 1.3, 220.4, 2.6, 4.2, role)
    if stride:
        p(f"M {x - 1.3} 224.4 L {x - 0.3} 224.4 L {x - 1.6} 228 L {x - 2.8} 228 Z", role)
        p(f"M {x + 0.3} 224.4 L {x + 1.3} 224.4 L {x + 2.8} 228 L {x + 1.6} 228 Z", role)
    else:
        r(x - 1.3, 224.4, 1, 3.6, role)
        r(x + 0.3, 224.4, 1, 3.6, role)


def dog(x, role):
    """A small dog facing left, feet on y=229."""
    e(x, 225.2, 3.4, 1.6, role)                        # body
    c(x - 3.6, 223.6, 1.3, role)                       # head
    r(x - 5.6, 223.6, 1.6, 0.9, role)                  # snout
    for lx in (x - 2.4, x - 1.2, x + 1.2, x + 2.4):
        r(lx - 0.4, 225.8, 0.8, 3.2, role)
    p(f"M {x + 3} 224.6 L {x + 5.4} 222.4 L {x + 5.8} 222.8 L {x + 3.4} 225.4 Z", role)   # tail


def cat(x, y, role):
    """A cat sitting on y, seen from the side, tail curled round."""
    e(x, y - 2.4, 1.9, 2.4, role)                      # body
    c(x - 0.4, y - 5.6, 1.4, role)                     # head
    p(f"M {x - 1.7} {y - 6.2} L {x - 1.3} {y - 8} L {x - 0.6} {y - 6.8} Z", role)        # ears
    p(f"M {x - 0.2} {y - 6.8} L {x + 0.6} {y - 8} L {x + 0.9} {y - 6.2} Z", role)
    p(f"M {x + 1.4} {y - 0.6} C {x + 4} {y - 0.2} {x + 4.4} {y - 3.6} {x + 3} {y - 4.6} "
      f"L {x + 2.6} {y - 4} C {x + 3.4} {y - 3} {x + 3} {y - 1} {x + 1.2} {y - 1.4} Z", role)

# Day only: the door crowd, in front of the tower (feature behind them).
for x, stride in ((690, 1), (697, 0), (713, 1), (727, 1), (744, 0), (752, 1)):
    person(x, "foam", stride)
# Day and night: walkers on the path, a dog on its walk, a cat on a hedge.
person(612, "detail")
# Night shift: two going in and out just outside the tower's silhouette, where
# the night backdrop is the far band, so they still read after dark.
person(671, "detail")
person(770, "detail")
dog(599, "detail")
person(818, "detail")
person(905, "detail", 0)
cat(452, 223.4, "detail")

svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1440 240" width="1440" height="240" '
       'preserveAspectRatio="xMidYMax slice"><title>Work floor: an office supertall beside a park '
       'with trees, a path and lamps</title>' + "".join(out) + "</svg>\n")
open(sys.argv[1], "w").write(svg)
print(len(out), "shapes")
