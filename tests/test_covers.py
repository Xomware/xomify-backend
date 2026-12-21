import base64

from lambdas.common.constants import LOGO_BASE_64
from lambdas.common.covers import COVER_DIR, cover


def test_named_cover_is_the_file_base64():
    assert base64.b64decode(cover("full_year_2026")) == (COVER_DIR / "full_year_2026.jpg").read_bytes()


def test_falls_through_to_next_name_then_logo():
    assert cover("xomfit_workouts_1999", "xomfit_workouts") == cover("xomfit_workouts")
    assert cover("first_half_1999") == LOGO_BASE_64


def test_every_wrapped_cover_through_2027_exists_and_fits_spotify():
    names = [f"wrapped_{y}_{m:02d}" for y in (2026, 2027) for m in range(1, 13)]
    names += ["full_year_2026", "first_half_2027", "xomfit_workouts", "xomfit_workouts_2027"]
    for name in names:
        encoded = cover(name)
        assert encoded != LOGO_BASE_64, name
        assert len(encoded) < 256 * 1024, name  # Spotify's cover upload limit
