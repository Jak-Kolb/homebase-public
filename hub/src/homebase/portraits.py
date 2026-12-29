"""The default picture of each bot: an animal of the same crew, in the same sweater, on the bot's own colour.

Original drawings in one style: paper, two greys and ink on a plain studio backdrop, lit from the left. The backdrop
and the sweater take the bot's colour (its slot in bot_talk.js), so a picture always matches the bot's name beside it.
"""

from __future__ import annotations

# One backdrop per colour slot of bot_talk.js: the slot's hue at one lightness, so paper and ink both stand out on it.
BACKDROPS = ("#5b97e8", "#4aa978", "#a37fd8", "#d3923f", "#dc7196", "#2fa39a",
             "#dc7a58", "#8290e6", "#79a648", "#c878bd", "#48a7ca", "#bfa03c")

PAPER, LIGHT, GREY, DARK, INK = "#f6f1e7", "#d9d2c5", "#8f8a85", "#4a474c", "#201f26"


def _both(inner: str) -> str:
    """The left half and its mirror image."""
    return f'{inner}<g transform="matrix(-1 0 0 1 96 0)">{inner}</g>'


def _p(fill: str, d: str) -> str:
    return f'<path fill="{fill}" d="{d}"/>'


def _line(d: str, width: float = 2, color: str = INK) -> str:
    return f'<path fill="none" stroke="{color}" stroke-width="{width}" stroke-linecap="round" stroke-linejoin="round" d="{d}"/>'


def _dot(x: float, y: float, r: float, fill: str = INK) -> str:
    return f'<circle cx="{x}" cy="{y}" r="{r}" fill="{fill}"/>'


def _oval(x: float, y: float, rx: float, ry: float, fill: str, turn: float = 0) -> str:
    turned = f' transform="rotate({turn} {x} {y})"' if turn else ""
    return f'<ellipse cx="{x}" cy="{y}" rx="{rx}" ry="{ry}" fill="{fill}"{turned}/>'


def _eye(x: float, y: float, r: float = 3.6, white: bool = False) -> str:
    """An eye with its light on the left; a pair is two calls, so both lights fall the same way."""
    ring = _dot(x, y, r + 2.2, PAPER) if white else ""
    return ring + _dot(x, y, r) + _dot(x - r * .35, y - r * .4, r * .34, PAPER)


def _eyes(x: float, y: float, r: float = 3.6, white: bool = False) -> str:
    return _eye(x, y, r, white) + _eye(96 - x, y, r, white)


# Each entry: (behind the sweater's collar, the head's outline, drawn over the head). The outline is also the shape of the shade.
_FOX = (_both(_p(DARK, "M17 8C13 22 14 36 20 46L42 30C36 20 27 11 17 8Z") + _p(LIGHT, "M20 16C18 25 19 33 22 39L34 30C31 24 26 19 20 16Z")),
        "M48 24C33 24 19 32 15 47C22 52 30 62 38 72C42 77 45 79 48 79C51 79 54 77 58 72C66 62 74 52 81 47C77 32 63 24 48 24Z", GREY,
        _both(_p(PAPER, "M15 47C24 46 34 49 40 56C43 60 45 65 48 66V79C45 79 42 77 38 72C30 62 22 52 15 47Z"))
        + _eyes(35, 46, 3.4) + _p(INK, "M42.5 70C42.5 67 53.5 67 53.5 70C53.5 74 50 77 48 77C46 77 42.5 74 42.5 70Z"))
_OWL = (_both(_p(DARK, "M14 10C14 24 18 32 26 38L46 24C36 22 24 18 14 10Z")),
        "M48 20C28 20 15 32 15 51C15 69 29 81 48 81C67 81 81 69 81 51C81 32 67 20 48 20Z", GREY,
        _both(_dot(33, 47, 17, PAPER) + _dot(33, 47, 12.5, LIGHT)) + _eyes(33, 47, 8.4)
        + _p(INK, "M48 49C52 53 53 59 48 67C43 59 44 53 48 49Z") + _both(_p(DARK, "M48 24C44 30 38 32 30 31C36 27 42 24 48 24Z")))
_OCTOPUS = (_both(_line("M34 66C28 80 14 82 9 74C6 68 13 63 17 68", 9, PAPER)),
            "M48 9C27 9 17 23 19 39C20 48 26 54 26 62C26 73 36 79 48 79C60 79 70 73 70 62C70 54 76 48 77 39C79 23 69 9 48 9Z", PAPER,
            _both(_oval(37, 54, 7.4, 8.6, INK) + _dot(30, 22, 3, LIGHT) + _dot(40, 17, 2, LIGHT) + _dot(27, 33, 2.2, LIGHT))
            + '<rect x="32.5" y="52.4" width="9" height="3.2" rx="1.6" fill="#f6f1e7"/><rect x="54.5" y="52.4" width="9" height="3.2" rx="1.6" fill="#f6f1e7"/>'
            + _line("M43 69C46 71 50 71 53 69"))
_PENGUIN = ("", "M48 13C28 13 18 28 18 47C18 66 28 82 48 82C68 82 78 66 78 47C78 28 68 13 48 13Z", INK,
            _both(_p(PAPER, "M47 45C44 30 33 25 27 34C20 45 23 66 34 76C40 81 48 81 48 81V58C48 54 47.6 49 47 45Z"))
            + _eyes(35, 44, 4) + _p(DARK, "M38 54C42 49 54 49 58 54C55 62 51 66 48 66C45 66 41 62 38 54Z") + _line("M39 55C45 58 51 58 57 55", 1.6, PAPER))
_BEAR = (_both(_dot(22, 24, 12, DARK) + _dot(22, 24, 6, GREY)),
         "M48 17C27 17 14 31 14 50C14 69 28 81 48 81C68 81 82 69 82 50C82 31 68 17 48 17Z", DARK,
         _oval(48, 62, 18, 14.5, LIGHT) + _eyes(32, 45, 3.6, True) + _p(INK, "M39 55C39 50 57 50 57 55C57 60 51 63 48 63C45 63 39 60 39 55Z")
         + _line("M48 62V67M41 69C44 72 52 72 55 69"))
_HARE = (_both(_p(PAPER, "M40 38C28 34 21 18 24 3C35 5 44 20 45 36Z") + _p(LIGHT, "M38 31C31 25 28 17 28 10C34 14 39 22 41 31Z")),
         "M48 32C33 32 22 42 22 56C22 71 33 81 48 81C63 81 74 71 74 56C74 42 63 32 48 32Z", PAPER,
         _eyes(33.5, 54, 4.4) + _p(INK, "M43 62H53C53 66 50 67.6 48 67.6C46 67.6 43 66 43 62Z") + _line("M48 67V71M48 71C46 74 42 74 41 72M48 71C50 74 54 74 55 72", 1.8)
         + '<rect x="44.6" y="74.4" width="6.8" height="6" rx="1" fill="#d9d2c5"/>')
_MOTH = (_both(_p(INK, "M39 31C33 20 24 10 8 5C6 20 18 33 36 35Z") + _line("M37 32C30 23 22 15 12 10M31 27L30 17M25 21L23 12M29 30L18 27M23 24L12 19", 1.8, GREY)
               + _oval(23, 77, 17, 11, PAPER, -14) + _oval(35, 82, 16, 10, LIGHT, -6)),
         "M48 25C33 25 25 35 25 49C25 65 35 77 48 77C61 77 71 65 71 49C71 35 61 25 48 25Z", LIGHT,
         _both(_oval(33, 50, 11.5, 14.5, INK, 12) + _p(PAPER, "M48 25C42 26 37 29 34 33C40 36 45 36 48 34Z")) + _oval(29.6, 44, 2.6, 4, GREY, 12) + _oval(59.4, 44, 2.6, 4, GREY, 12)
         + _line("M44 68C46 71 50 71 52 68", 2))
_WALRUS = ("", "M48 14C28 14 16 28 16 47C16 66 28 80 48 80C68 80 80 66 80 47C80 28 68 14 48 14Z", GREY,
           _p(PAPER, "M35 62H43L41 90C38 90 35 78 35 62Z") + _p(PAPER, "M61 62H53L55 90C58 90 61 78 61 62Z")
           + _both(_oval(37, 58, 14.5, 11.5, LIGHT) + _dot(30, 56, 1.3) + _dot(35, 60, 1.3) + _dot(29, 62, 1.3) + _dot(36, 54, 1.3))
           + _eyes(31, 37, 3.5) + _oval(48, 49, 7.4, 5, INK) + _both(_line("M24 30C28 27 33 27 36 29", 2.2, DARK)))
_FROG = (_both(_dot(27, 28, 15, LIGHT)),
         "M48 28C24 28 9 42 9 58C9 72 25 81 48 81C71 81 87 72 87 58C87 42 72 28 48 28Z", LIGHT,
         _both(_dot(27, 28, 10.4, PAPER)) + '<rect x="18.5" y="25" width="17" height="6.6" rx="3.3" fill="#201f26"/><rect x="60.5" y="25" width="17" height="6.6" rx="3.3" fill="#201f26"/>'
         + _line("M17 59C29 71 67 71 79 59", 2.8) + _both(_dot(43, 48, 1.5)) + _both(_dot(18, 47, 2.4, GREY) + _dot(25, 52, 1.7, GREY)))
_RAVEN = ("", "M43 13C24 14 15 28 16 47C17 62 14 72 8 82H70C67 74 66 68 67 61C80 60 90 58 94 53C86 44 77 36 67 32C62 20 54 13 43 13Z", INK,
          _p(GREY, "M64 33C76 36 87 44 94 53C84 53 74 52 65 50C61 44 61 37 64 33Z") + _p(DARK, "M65 52C74 54 84 55 94 53C88 58 78 60 67 61C64 58 64 55 65 52Z")
          + _dot(51, 34, 7, PAPER) + _dot(52, 34, 4) + _dot(50.4, 32.4, 1.3, PAPER)
          + _line("M24 46C28 52 28 58 25 64M34 50C38 56 38 63 35 70M45 56C48 62 48 68 45 74", 2, DARK))
_RAM = (_both(_line("M37 25C20 14 4 28 9 45C13 58 28 56 27 45C26 38 18 38 18 44", 10, LIGHT) + _line("M23 19L25 27M11 25L18 31M5 38L13 39M9 52L15 47M22 55L22 49", 1.8, GREY)),
        "M48 20C36 20 29 27 30 40C31 56 36 79 48 79C60 79 65 56 66 40C67 27 60 20 48 20Z", DARK,
        _both(_p(PAPER, "M48 14C41 12 34 16 33 23C31 28 35 32 39 30C41 34 46 34 48 31Z")) + _eyes(38.4, 45, 2.7, True)
        + _p(INK, "M42 66C42 63 54 63 54 66C54 69 50 71 48 71C46 71 42 69 42 66Z") + _line("M43 75C46 77 50 77 53 75", 1.8, LIGHT))
_ELEPHANT = (_both(_p(GREY, "M36 24C22 10 2 18 3 38C4 56 17 68 33 62Z") + _p(LIGHT, "M32 28C22 19 9 24 10 38C11 50 20 58 31 54Z")),
             "M48 15C33 15 26 27 27 41C28 54 36 58 38 68C39 76 41 88 48 88C55 88 57 76 58 68C60 58 68 54 69 41C70 27 63 15 48 15Z", GREY,
             _eyes(37, 42, 3) + _line("M41 58C45 60 51 60 55 58M41.5 65C45 67 51 67 54.5 65M42.5 72C46 74 50 74 53.5 72", 1.8, DARK)
             + _p(PAPER, "M37 60C32 68 26 72 20 72C24 78 35 76 39 68Z") + _p(PAPER, "M59 60C64 68 70 72 76 72C72 78 61 76 57 68Z"))
_DEER = (_both(_line("M39 30C31 25 22 20 20 5M23 17C17 17 12 13 11 7M29 24C28 17 30 11 34 7", 4, PAPER) + _p(GREY, "M35 34C25 28 14 29 7 36C14 44 26 46 34 43Z")),
         "M48 26C37 26 31 33 32 44C33 57 38 80 48 80C58 80 63 57 64 44C65 33 59 26 48 26Z", LIGHT,
         _both(_p(PAPER, "M48 62C42 62 39 66 40 71C41 76 44 80 48 80Z")) + _eyes(37.6, 47, 3.8)
         + _p(INK, "M41 67C41 63 55 63 55 67C55 71 51 73 48 73C45 73 41 71 41 67Z") + _both(_dot(44, 35, 1.5, PAPER) + _dot(41, 39, 1.2, PAPER)))
_AXOLOTL = (_both(_line("M26 42C17 38 11 30 9 19M24 51C15 51 7 47 2 39M26 60C18 64 10 64 3 59", 5, INK)
                  + _line("M15 33L8 33M12 27L5 26M17 37L19 28M13 30L15 22M12 50L8 56M7 46L2 50M13 62L11 69", 2.6, INK)),
            "M48 24C30 24 18 36 18 51C18 68 31 79 48 79C65 79 78 68 78 51C78 36 66 24 48 24Z", PAPER,
            _eyes(30, 50, 3.4) + _line("M36 61C42 68 54 68 60 61", 2.6) + _both(_oval(25, 60, 4.6, 3, LIGHT)))
_BADGER = (_both(_dot(24, 27, 9, INK) + _dot(24, 27, 4, PAPER)),
           "M48 18C31 18 19 30 18 47C22 55 30 64 36 73C40 79 44 81 48 81C52 81 56 79 60 73C66 64 74 55 78 47C77 30 65 18 48 18Z", PAPER,
           _both(_p(INK, "M34 21C26 25 20 34 18.6 45C24 52 31 59 36 66C40 60 43 48 42 38C41 31 38 25 34 21Z")) + _eye(33, 47, 3, True) + _eye(63, 47, 3, True)
           + _p(INK, "M41 71C41 67 55 67 55 71C55 76 51 79 48 79C45 79 41 76 41 71Z"))
_HAMMERHEAD = ("", "M48 27C36 27 22 24 11 25C4 26 3 42 10 45C20 48 29 47 32 54C34 63 33 74 28 84H68C63 74 62 63 64 54C67 47 76 48 86 45C93 42 92 26 85 25C74 24 60 27 48 27Z", GREY,
               _both(_p(PAPER, "M48 62C42 62 38 66 37 72C36 77 34 81 32 84H48Z") + _line("M39 57L36 62M36 54L33 58", 0.01, DARK))
               + _eyes(11.5, 35, 3.6, True) + _line("M39 66C44 62 52 62 57 66", 2.4) + _both(_dot(43, 34, 1.4, DARK)) + _line("M30 60L36 62M31 66L36 67.4M66 60L60 62M65 66L60 67.4", 1.8, DARK))

CREW = {"fox": _FOX, "owl": _OWL, "octopus": _OCTOPUS, "penguin": _PENGUIN, "bear": _BEAR, "hare": _HARE, "moth": _MOTH, "walrus": _WALRUS,
        "frog": _FROG, "raven": _RAVEN, "ram": _RAM, "elephant": _ELEPHANT, "deer": _DEER, "axolotl": _AXOLOTL, "badger": _BADGER,
        "hammerhead": _HAMMERHEAD}


def svg(name: str, slot: int) -> str:
    """The picture of this crew member on this colour slot's backdrop."""
    behind, outline, fur, face = CREW[name]
    back = BACKDROPS[slot % len(BACKDROPS)]
    sweater = ('<path d="M2 98C4 84 18 76 34 74H62C78 76 92 84 94 98Z" fill="{0}"/><path d="M2 98C4 84 18 76 34 74H62C78 76 92 84 94 98Z" fill="#17161c" opacity=".62"/>'
               '<path d="M31 72C36 80 60 80 65 72L67 80C60 89 36 89 29 80Z" fill="#17161c" opacity=".5"/>').format(back)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 96"><rect width="96" height="96" fill="{back}"/>'
            f'<path d="M48 0H96V96H48C66 72 66 26 48 0Z" fill="#17161c" opacity=".1"/>{sweater}{behind}'
            f'<path d="{outline}" fill="{fur}"/>{face}'
            f'<clipPath id="r"><path d="M55 0H96V96H52C62 70 64 30 55 0Z"/></clipPath><path d="{outline}" fill="#17161c" opacity=".17" clip-path="url(#r)"/></svg>')
