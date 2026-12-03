"""Render the JARVIS orb icon (same design as the in-app icon) to packaging/jarvis.ico."""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

OUT = Path(__file__).with_name("jarvis.ico")


def orb(size: int) -> Image.Image:
    s = size * 4  # supersample for smooth edges
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    glow = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse([s * 0.06, s * 0.06, s * 0.94, s * 0.94], fill=(47, 155, 255, 150))
    img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(s * 0.05)))
    d = ImageDraw.Draw(img)
    d.ellipse([s * 0.1, s * 0.1, s * 0.9, s * 0.9], fill=(14, 40, 78, 255), outline=(47, 155, 255, 255), width=max(2, s // 22))
    d.ellipse([s * 0.3, s * 0.3, s * 0.7, s * 0.7], outline=(90, 180, 255, 255), width=max(2, s // 32))
    d.ellipse([s * 0.38, s * 0.38, s * 0.62, s * 0.62], fill=(191, 227, 255, 255))
    return img.resize((size, size), Image.LANCZOS)


if __name__ == "__main__":
    sizes = [16, 24, 32, 48, 64, 128, 256]
    orb(256).save(OUT, sizes=[(n, n) for n in sizes])
    print(OUT)
