"""Generate the pre-baked monochrome HiDPI splash asset for Minerva."""

from pathlib import Path
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'static/lunvri-logo.png'
TARGET = ROOT / 'static/minerva-splash-mono.webp'


def bake_monochrome(img: Image.Image, size: tuple[int, int] = (208, 208), brightness: float = 0.74) -> Image.Image:
    """Resize to HiDPI target and bake Rec.709 grayscale + brightness into every pixel."""
    rgba = img.convert('RGBA').resize(size, Image.Resampling.LANCZOS)
    pixels = rgba.get_flattened_data() if hasattr(rgba, 'get_flattened_data') else rgba.getdata()
    out = []
    for r, g, b, a in pixels:
        if a == 0:
            out.append((0, 0, 0, 0))
        else:
            lum = min(255, max(0, round((0.2126 * r + 0.7152 * g + 0.0722 * b) * brightness)))
            out.append((lum, lum, lum, a))
    mono = Image.new('RGBA', size)
    mono.putdata(out)
    return mono


def main() -> None:
    if not SOURCE.exists():
        raise FileNotFoundError(f'Source logo not found: {SOURCE}')
    with Image.open(SOURCE) as img:
        mono = bake_monochrome(img)
        mono.save(TARGET, format='WEBP', lossless=True, quality=100, method=6)
    print(f'Generated {TARGET} ({TARGET.stat().st_size} bytes)')


if __name__ == '__main__':
    main()
