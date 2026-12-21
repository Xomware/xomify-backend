import base64
from pathlib import Path

from lambdas.common.constants import LOGO_BASE_64

COVER_DIR = Path(__file__).parent / "cover_art"


def cover(*names: str) -> str:
    """Base64 JPEG for the first of `names` with a file in cover_art/, else the Xomify logo."""
    for name in names:
        path = COVER_DIR / f"{name}.jpg"
        if path.exists():
            return base64.b64encode(path.read_bytes()).decode()
    return LOGO_BASE_64
