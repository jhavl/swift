#!/usr/bin/env python
"""Generate the Swift logo: a snake-bodied robot arm in motion.

Writes ``swift_logo.svg`` next to this script, then renders ``swift_logo.png``
(200 px) and ``swift_logo@2x.png`` (400 px) with transparent corners.

Rendering uses ``rsvg-convert`` (``brew install librsvg``) if it is on the
PATH, otherwise ``cairosvg`` (``pip install cairosvg``).  If neither is
available only the SVG is written.

Style matches the Robotics Toolbox and Machine Vision Toolbox logos: black
roundel, teal-to-grey snake body, yellow eyes, magenta tongue.  Colors avoid
red/green contrast.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

NAME = "swift_logo"
SIZE = 200  # nominal size in px, the @2x PNG is double this

TEAL = "#2bb5a0"
GREY = "#6f7f7c"
YELLOW = "#f5d90a"
MAGENTA = "#d63ba8"


def snake_head(x: float, y: float, angle: float) -> str:
    """SVG for a snake head centred at (x, y), pointing at ``angle`` degrees (0 = +x)."""
    return (
        f'<g transform="translate({x},{y}) rotate({angle})">'
        f'<ellipse cx="0" cy="0" rx="14" ry="11" fill="{TEAL}"/>'
        f'<circle cx="3" cy="-5" r="3.8" fill="{YELLOW}"/>'
        f'<circle cx="3" cy="5" r="3.8" fill="{YELLOW}"/>'
        '<rect x="2" y="-6.5" width="3" height="3" fill="#000"/>'
        '<rect x="2" y="3.5" width="3" height="3" fill="#000"/>'
        f'<path d="M13,0 L20,0 M20,0 L25,-4 M20,0 L25,4" stroke="{MAGENTA}" '
        'stroke-width="2.2" stroke-linecap="round" fill="none"/>'
        "</g>"
    )


def make_svg() -> str:
    # arm poses, oldest (faintest) first; each is base, shoulder, elbow, wrist
    poses: list[tuple[str, float]] = [
        ("72,160 72,108 62,58 78,42", 0.2),
        ("72,160 72,108 96,62 120,54", 0.4),
    ]
    ghosts = "\n".join(
        f'<polyline points="{pts}" stroke="{TEAL}" stroke-opacity="{a}"/>'
        for pts, a in poses
    )
    return f"""\
<svg xmlns="http://www.w3.org/2000/svg" width="{SIZE}" height="{SIZE}" viewBox="0 0 200 200">
<defs><linearGradient id="body" x1="0" y1="0" x2="1" y2="1">
<stop offset="0" stop-color="{TEAL}"/><stop offset="1" stop-color="{GREY}"/>
</linearGradient></defs>
<circle cx="100" cy="100" r="98" fill="#000"/>
<path d="M82,32 Q150,28 172,92" fill="none" stroke="{YELLOW}" stroke-width="2.2" stroke-dasharray="5 4"/>
<rect x="44" y="160" width="56" height="12" rx="3" fill="{GREY}"/>
<g fill="none" stroke-width="11" stroke-linejoin="bevel" stroke-linecap="round">
{ghosts}
<polyline points="72,160 72,108 120,76 140,82" stroke="url(#body)"/>
</g>
<circle cx="84" cy="36" r="10" fill="{TEAL}" fill-opacity="0.2"/>
<circle cx="130" cy="52" r="10" fill="{TEAL}" fill-opacity="0.4"/>
{snake_head(151, 87, 22)}
</svg>
"""


def render(svg: Path, png: Path, px: int) -> bool:
    if shutil.which("rsvg-convert"):
        subprocess.run(
            ["rsvg-convert", "-w", str(px), "-h", str(px), str(svg), "-o", str(png)],
            check=True,
        )
        return True
    try:
        import cairosvg  # type: ignore[import-not-found]
    except ImportError:
        return False
    cairosvg.svg2png(url=str(svg), write_to=str(png), output_width=px, output_height=px)
    return True


def main() -> None:
    here = Path(__file__).resolve().parent
    svg = here / f"{NAME}.svg"
    svg.write_text(make_svg())
    print(f"wrote {svg}")
    for suffix, px in (("", SIZE), ("@2x", 2 * SIZE)):
        png = here / f"{NAME}{suffix}.png"
        if not render(svg, png, px):
            print("no SVG renderer found (rsvg-convert or cairosvg), PNGs not made")
            return
        print(f"wrote {png}")


if __name__ == "__main__":
    main()
