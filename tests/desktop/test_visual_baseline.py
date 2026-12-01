from pathlib import Path

import pytest

from literature_screen.desktop_server import UI


@pytest.mark.parametrize("name", ["tokens.css", "layout.css", "components.css", "screen.css", "pages.css"])
def test_styles_match_approved_prototype(name):
    project = Path(__file__).resolve().parents[2]
    original = project / "docs" / "desktop_redesign" / "prototype" / name
    assert (UI / name).read_bytes() == original.read_bytes()


def test_overlay_geometry_is_owned_by_shared_styles():
    screen = (UI / "screen.css").read_text("utf-8")
    components = (UI / "components.css").read_text("utf-8")
    assert ".exclude-popover .tag-grid" in screen and "max-height: 210px; overflow-y: auto" in screen
    assert "left: 50%" in components.split(".toast-stack {", 1)[1].split("}", 1)[0]
    overrides = (UI / "adjudication.css").read_text("utf-8") + (UI / "desktop.css").read_text("utf-8")
    assert ".exclude-popover {" not in overrides and ".toast-stack {" not in overrides
