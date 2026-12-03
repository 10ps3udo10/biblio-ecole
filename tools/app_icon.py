"""Icône de la bibliothèque : un livre ouvert blanc sur fond bleu.

Dessinée avec Pillow pour ne pas versionner de fichier binaire. Sert à l'icône
près de l'horloge (lanceur) et au fichier biblio.ico (raccourcis, installateur).
"""
from PIL import Image, ImageDraw

BACKGROUND = (31, 95, 139, 255)
PAGE = (255, 255, 255, 255)
ICO_SIZES = [16, 24, 32, 48, 64, 128, 256]


def draw_icon(size=256):
    # Draw four times larger, then shrink: smooth edges without anti-aliasing support.
    big = size * 4
    unit = big / 16
    image = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, big - 1, big - 1), radius=3 * unit, fill=BACKGROUND)
    draw.polygon([(2 * unit, 4 * unit), (7.5 * unit, 5 * unit), (7.5 * unit, 13 * unit), (2 * unit, 12 * unit)], fill=PAGE)
    draw.polygon([(14 * unit, 4 * unit), (8.5 * unit, 5 * unit), (8.5 * unit, 13 * unit), (14 * unit, 12 * unit)], fill=PAGE)
    return image.resize((size, size), Image.Resampling.LANCZOS)


def save_ico(path):
    draw_icon(256).save(path, format="ICO", sizes=[(size, size) for size in ICO_SIZES])
    return path
