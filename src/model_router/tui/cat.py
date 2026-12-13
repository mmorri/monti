"""True-color half-block pixel-art red tabby cat sprite for Monti's right rail.

Each frame is a 22x12 RGB bitmap composited onto `#14171c` via Unicode upper
half-block (`▀`) cells (22 cols x 6 terminal rows), pre-rendered into Rich
`Text` objects so ticking the animation is O(1).
"""

from __future__ import annotations

from typing import Literal

from rich.style import Style
from rich.text import Text

CatState = Literal["standing", "thinking", "sleeping"]

CAT_SLEEP_AFTER_S = 45.0
CAT_WIDTH = 22
CAT_HEIGHT = 12  # 6 terminal rows via half-blocks

_PALETTE: dict[str, str] = {
    ".": "#14171c",  # right-rail background
    "O": "#e07b39",  # warm ginger tabby main fur
    "R": "#b84f1d",  # rich rust tabby stripes / tail rings
    "C": "#f4d7b0",  # soft cream muzzle / belly / paws
    "D": "#6e2e12",  # deep warm brown outline
    "P": "#f08c9a",  # pink inner ear / nose
    "E": "#5ec4b0",  # Monti teal eyes / yarn highlight
    "K": "#1a1412",  # pupil / closed eye
    "T": "#3d9e8c",  # teal collar / yarn mid
    "Y": "#26685d",  # yarn shadow
    "Z": "#8290a0",  # sleep Z bright
    "z": "#4e5866",  # sleep Z dim
}

_STANDING_GRID: tuple[str, ...] = (
    "......................",
    "......D......D........",
    ".....DPD....DPD.......",
    ".....DOOROROOOD.......",
    "....DOOKEOOKEOOD......",
    "....DOOCPPCCOOOD......",
    ".....DTTTTTTTTD....RO.",
    ".....DOOCCCCOOD....OR.",
    "....DOOCCCCCCOOOR.RO..",
    "....DOOCOCCCOOCORRO...",
    "....DOODCCCDCCCD......",
    ".....DDD.DDD.DDD......",
)


def _put(grid: list[list[str]], x: int, y: int, text: str) -> None:
    if 0 <= y < CAT_HEIGHT:
        for i, ch in enumerate(text):
            if ch != " " and 0 <= x + i < CAT_WIDTH:
                grid[y][x + i] = ch


def _build_play_frame(
    tail: list[tuple[int, int, str]],
    head_y: int,
    eye_mode: str,
    paw: str,
    ball_xy: tuple[int, int],
) -> tuple[str, ...]:
    g = [list("." * CAT_WIDTH) for _ in range(CAT_HEIGHT)]
    for tx, ty, ch in tail:
        if 0 <= ty < CAT_HEIGHT and 0 <= tx < CAT_WIDTH:
            g[ty][tx] = ch
    # Body behind head so the teal collar stays sharp on crouch frames.
    _put(g, 4, 7, "DOCCCCOOD")
    _put(g, 4, 8, "DRCCCCORD")
    _put(g, 4, 9, "DOOCCCOOD")
    _put(g, 4, 10, "DCC   CCD")
    # Front right paw batting the yarn ball.
    if paw == "low":
        _put(g, 12, 9, "OC")
        _put(g, 13, 10, "D")
    elif paw == "mid":
        _put(g, 12, 8, "OC")
        _put(g, 13, 7, "C")
    elif paw == "high":
        _put(g, 12, 7, "OC")
        _put(g, 13, 6, "OC")
    # Head with tabby forehead M-stripes and cream muzzle.
    _put(g, 4, head_y + 0, " D     D ")
    _put(g, 3, head_y + 1, " DPD   DPD")
    _put(g, 3, head_y + 2, " DOOROROOD")
    if eye_mode == "look_right":
        _put(g, 2, head_y + 3, " DOOEKOOEKOD")
    else:
        _put(g, 2, head_y + 3, " DOOKEOOKEOD")
    _put(g, 2, head_y + 4, " DOOCPPCCOOD")
    _put(g, 3, head_y + 5, " DTTTTTTTD")
    # Shaded teal yarn ball.
    bx, by = ball_xy
    _put(g, bx, by + 0, " ET ")
    _put(g, bx, by + 1, "ETTE")
    _put(g, bx, by + 2, " YY ")
    return tuple("".join(row) for row in g)


def _build_sleep_frame(
    inhale: bool,
    z_list: list[tuple[int, int, str]],
) -> tuple[str, ...]:
    g = [list("." * CAT_WIDTH) for _ in range(CAT_HEIGHT)]
    by = 5 if inhale else 6
    # Striped ginger back curled into a loaf.
    _put(g, 10, by + 0, "ORRO")
    _put(g, 9, by + 1, "ROOOOR")
    _put(g, 9, by + 2, "OORROOO")
    _put(g, 10, by + 3, "ROOOOR")
    _put(g, 13, 9, "ORRD")
    _put(g, 14, 10, "ORD")
    # Curled head with closed eyes, tabby forehead, cream cheeks & pink nose.
    _put(g, 3, 4, " D    D")
    _put(g, 2, 5, " DPD  DPD")
    _put(g, 2, 6, " DOOROROD")
    _put(g, 1, 7, " DOOKKOKKOODR")
    _put(g, 1, 8, " DOOCPPCCOOOR")
    _put(g, 2, 9, " DTTTTTTTTROOR")
    _put(g, 2, 10, "  DOOOCCCOOOORD")
    _put(g, 3, 11, "  DDDDDDDDDDD")
    # Crisp 3x4 pixel Z glyphs.
    for zx, zy, col in z_list:
        _put(g, zx, zy + 0, col * 3)
        _put(g, zx, zy + 1, "  " + col)
        _put(g, zx, zy + 2, " " + col + " ")
        _put(g, zx, zy + 3, col * 3)
    return tuple("".join(row) for row in g)


# Striped orange/rust swaying tail shapes on the left.
_TAIL_A = [(1, 5, "R"), (2, 5, "O"), (1, 6, "O"), (2, 6, "R"),
           (2, 7, "O"), (3, 8, "R"), (3, 9, "O")]
_TAIL_B = [(0, 6, "R"), (1, 6, "O"), (1, 7, "R"), (2, 7, "O"),
           (2, 8, "R"), (3, 8, "O"), (3, 9, "R")]
_TAIL_C = [(1, 7, "R"), (2, 7, "O"), (2, 8, "R"), (3, 8, "O"),
           (3, 9, "R"), (1, 6, "O")]
_TAIL_D = [(2, 5, "R"), (2, 6, "O"), (3, 6, "R"), (2, 7, "O"),
           (3, 7, "R"), (3, 8, "O"), (3, 9, "R")]

RAW_FRAMES: dict[CatState, tuple[tuple[str, ...], ...]] = {
    "standing": (_STANDING_GRID,),
    "thinking": (
        _build_play_frame(_TAIL_A, 1, "look_right", "rest", (15, 8)),
        _build_play_frame(_TAIL_B, 2, "look_right", "low", (14, 8)),
        _build_play_frame(_TAIL_C, 1, "look_right", "mid", (14, 7)),
        _build_play_frame(_TAIL_D, 1, "look_right", "high", (15, 4)),
        _build_play_frame(_TAIL_A, 1, "look_right", "mid", (17, 2)),
        _build_play_frame(_TAIL_B, 1, "look_right", "rest", (18, 3)),
        _build_play_frame(_TAIL_C, 1, "look_right", "rest", (18, 6)),
        _build_play_frame(_TAIL_D, 2, "look_right", "rest", (17, 8)),
        _build_play_frame(_TAIL_A, 1, "look_right", "rest", (16, 6)),
        _build_play_frame(_TAIL_B, 1, "center", "rest", (16, 8)),
    ),
    "sleeping": (
        _build_sleep_frame(False, [(13, 1, "z")]),
        _build_sleep_frame(False, [(14, 0, "Z")]),
        _build_sleep_frame(True, [(15, 0, "Z"), (11, 2, "z")]),
        _build_sleep_frame(True, [(16, 0, "z"), (12, 1, "Z")]),
        _build_sleep_frame(False, [(13, 1, "Z")]),
        _build_sleep_frame(False, [(14, 0, "z")]),
    ),
}


def _render_half_blocks(grid: tuple[str, ...]) -> Text:
    """Convert a 22x12 pixel grid into a 22x6 true-color half-block Rich Text."""
    out = Text(no_wrap=True)
    style_cache: dict[tuple[str, str], Style] = {}
    rows = len(grid)
    for y in range(0, rows, 2):
        top_row = grid[y]
        bot_row = grid[y + 1] if y + 1 < rows else "." * len(top_row)
        for top_ch, bot_ch in zip(top_row, bot_row):
            pair = (top_ch, bot_ch)
            style = style_cache.get(pair)
            if style is None:
                style = Style(color=_PALETTE[top_ch], bgcolor=_PALETTE[bot_ch])
                style_cache[pair] = style
            out.append("▀", style=style)
        if y + 2 < rows:
            out.append("\n")
    return out


_RENDERED: dict[CatState, tuple[Text, ...]] = {
    state: tuple(_render_half_blocks(grid) for grid in frames)
    for state, frames in RAW_FRAMES.items()
}


def cat_sprite(state: CatState, tick: int = 0) -> Text:
    """Return one pre-rendered true-color half-block sprite frame."""
    frames = _RENDERED.get(state) or _RENDERED["standing"]
    return frames[tick % len(frames)]


def cat_grid(state: CatState, tick: int = 0) -> tuple[str, ...]:
    """Return the raw pixel grid for unit tests."""
    frames = RAW_FRAMES.get(state) or RAW_FRAMES["standing"]
    return frames[tick % len(frames)]
