"""Готовит иконки Smart Life и навыков Алисы из утверждённого рисунка assets/icon-800.png."""
from pathlib import Path

from PIL import Image

ASSETS = Path(__file__).resolve().parent.parent / "assets"


def main():
    with Image.open(ASSETS / "icon-800.png") as icon:
        if icon.size != (800, 800):
            raise ValueError("Для карточки Tuya нужен PNG 800 × 800")
        for size, name in [(512, "icon.png"), (256, "icon-256.png"), (224, "alice-icon-224.png")]:
            icon.resize((size, size), Image.Resampling.LANCZOS).save(ASSETS / name)
        icon.convert("RGB").save(ASSETS / "icon-800.jpg", quality=95)


if __name__ == "__main__":
    main()
