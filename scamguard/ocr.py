"""Optional Tesseract OCR through pytesseract. Observational only (weight 0 by default)."""

import importlib.util

from PIL import Image, ImageOps

MAX_TEXT = 2000
TIMEOUT_S = 8
MIN_CHARS = 8
BINARY_CUTOFF = 128
UPSCALE_BELOW = 1000


def available() -> bool:
    """Whether pytesseract is importable (the tesseract binary is checked on first use)."""
    return importlib.util.find_spec("pytesseract") is not None


def read_text(img: Image.Image) -> str:
    """Run a gentle pass, then a binarised one if the first found too little. Blocking."""
    import pytesseract  # type: ignore[import-not-found]  # noqa: PLC0415 - optional dependency

    gray = ImageOps.autocontrast(img.convert("L"))
    if gray.width < UPSCALE_BELOW:
        gray = gray.resize((gray.width * 2, gray.height * 2), Image.Resampling.LANCZOS)
    text = ""
    for prepared, psm in (
        (gray, 11),
        (gray.point(lambda v: 255 if v > BINARY_CUTOFF else 0), 6),
    ):
        try:
            text = pytesseract.image_to_string(
                prepared, config=f"--psm {psm}", timeout=TIMEOUT_S
            ).strip()
        except (RuntimeError, OSError, pytesseract.TesseractError):
            return ""
        if len(text) >= MIN_CHARS:
            break
    return text[:MAX_TEXT]
