# SPDX-License-Identifier: MIT
# Copyright (c) 2026 ENERGYCODE
"""Tests for the Dash callbacks and page builders.

Called directly with fakes.
"""

from io import BytesIO

import numpy as np
import pytest
import requests
from dash import Patch, no_update
from PIL import Image

from orbiter import app as app_module
from orbiter.app import (
    TEXTURE_SIZE,
    describe_error,
    export_csv,
    export_geojson,
    globe_image,
    language_from_search,
    list_mission_frames,
    metadata_rows,
    poll_mosaic,
    remember_camera,
    render_globe,
    render_page,
    select_clicked_image,
    select_frame,
    select_random_frame,
    serve_layout,
    update_frame,
)
from orbiter.catalog import MissionProgress
from orbiter.globe import GlobeImage, selenographic_to_cartesian
from orbiter.lpi import LpiError, OrbiterFrame

UPDATE_FRAME_OUTPUTS = 5
STATUS_INDEX = 4


def _jpeg_bytes(size: tuple[int, int] = (48, 32)) -> bytes:
    """Return a grey JPEG of ``size`` as bytes."""
    image = Image.new("L", size, color=160)
    image_bytes = BytesIO()
    image.save(image_bytes, format="JPEG")
    return image_bytes.getvalue()


def _frame(latitude=3.3, image_size=(48, 32), frame_id="1041", **extra):
    """Build an OrbiterFrame with a grey JPEG preview."""
    return OrbiterFrame(
        frame_id=frame_id,
        mission="Lunar Orbiter 1",
        latitude=latitude,
        longitude=39.15,
        image_url=f"https://example.test/{frame_id}.jpg",
        image_bytes=_jpeg_bytes(image_size),
        **extra,
    )


def _tile(frame_id, latitude, longitude):
    """Build a small GlobeImage at the given position.

    With a black texture.
    """
    return GlobeImage(
        frame_id=frame_id,
        latitude=latitude,
        longitude=longitude,
        altitude_km=100.0,
        texture=np.zeros((20, 16), dtype=np.uint8),
    )


class FakeLoader:
    """Stand-in for MissionLoader.

    Fixed progress, records the started missions.
    """

    def __init__(self, progress=None):
        self.started = []
        self._progress = progress or MissionProgress()

    def start(self, mission):
        """Record the mission start without loading anything."""
        self.started.append(mission)

    def progress(self, mission):
        """Return the fixed progress, whatever the mission."""
        return self._progress


@pytest.fixture
def loader(monkeypatch):
    """Replace the app's LOADER with a FakeLoader."""
    fake = FakeLoader()
    monkeypatch.setattr(app_module, "LOADER", fake)
    return fake


def _row_values(rows) -> dict[str, str]:
    """Map the label of each metadata row to its value."""
    return {
        row.children[0].children: row.children[1].children
        for row in rows
        if row.className == "meta-row"
    }


def test_globe_image_limits_texture_size():
    image = globe_image(_frame(image_size=(1200, 900)))

    assert image.texture.shape == (192, 256)
    assert max(image.texture.shape) <= max(TEXTURE_SIZE)


def test_update_frame_returns_all_outputs_on_success(monkeypatch):
    monkeypatch.setattr(app_module, "fetch_frame", lambda frame_id: _frame())

    result = update_frame(1, 0, "1041")

    assert len(result) == UPDATE_FRAME_OUTPUTS
    selected, preview, rows, link, status = result
    assert selected == "1041"
    assert preview.startswith("data:image/jpeg;base64,")
    values = _row_values(rows)
    assert values["MISIÓN"] == "Lunar Orbiter 1"
    assert values["PUNTO PRINCIPAL"] == "3.30° N  /  39.15° E"
    assert link.endswith("/frame/?1041")
    assert "1041" in status


@pytest.mark.parametrize(
    ("error", "prefix"),
    [
        (ValueError("ID inválido"), "NO SE PUDO CARGAR"),
        (requests.ConnectionError("sin red"), "ERROR DE CONEXIÓN"),
    ],
)
def test_update_frame_reports_errors_without_changing_view(
    monkeypatch, error, prefix
):
    def fail(frame_id):
        """Raise the stored error."""
        raise error

    monkeypatch.setattr(app_module, "fetch_frame", fail)

    result = update_frame(1, 0, "x")

    assert len(result) == UPDATE_FRAME_OUTPUTS
    assert result[STATUS_INDEX].startswith(prefix)
    assert all(
        value is no_update
        for index, value in enumerate(result)
        if index != STATUS_INDEX
    )


def test_render_globe_combines_selection_and_mission_tiles(monkeypatch):
    monkeypatch.setattr(app_module, "fetch_frame", lambda frame_id: _frame())
    tiles = {"1005": _tile("1005", 0, 0), "1006": _tile("1006", 10, 10)}
    monkeypatch.setattr(
        app_module, "LOADER", FakeLoader(MissionProgress(tiles=tiles))
    )

    figure, *_ = render_globe("1041", 2, 1)

    mosaic, selected = figure.data[1:3]
    assert set(np.asarray(mosaic.customdata)) == {1005, 1006}
    assert selected.name == "1041"


def test_metadata_rows_show_spacecraft_and_illumination():
    frame = _frame(
        spacecraft_altitude_km=256.43,
        spacecraft_latitude=4.29,
        spacecraft_longitude=41.17,
        sun_azimuth=88.76,
        incidence_angle=85.53,
        emission_angle=16.95,
        phase_angle=70.22,
    )

    values = _row_values(metadata_rows(frame))

    assert values["ALTITUD DE LA NAVE"] == "256.43 km"
    assert values["POSICIÓN DE LA NAVE"] == "4.29° N  /  41.17° E"
    assert values["ACIMUT SOLAR"] == "88.76°"
    assert values["INCIDENCIA / EMISIÓN"] == "85.53°  /  16.95°"
    assert values["ÁNGULO DE FASE"] == "70.22°"


def test_metadata_rows_mark_missing_fields():
    values = _row_values(metadata_rows(_frame()))

    assert values["ALTITUD DE LA NAVE"] == "—"
    assert values["POSICIÓN DE LA NAVE"] == "—"
    assert values["INCIDENCIA / EMISIÓN"] == "—"


def test_list_mission_frames_starts_mosaic(monkeypatch, loader):
    monkeypatch.setattr(
        app_module, "fetch_mission_frames", lambda m: ["1005", "1006"]
    )

    options, value, disabled, no_random, status, poll_off, count = (
        list_mission_frames(1)
    )

    assert (options, value, disabled, no_random) == (
        ["1005", "1006"],
        None,
        False,
        False,
    )
    assert status == "MISIÓN 1 · 2 FOTOGRAMAS"
    assert (poll_off, count) == (False, 0)
    assert loader.started == [1]


def test_list_mission_frames_reports_connection_error(monkeypatch, loader):
    def fail(mission):
        """Raise a timeout, as a slow LPI would."""
        raise requests.Timeout("lento")

    monkeypatch.setattr(app_module, "fetch_mission_frames", fail)

    options, value, disabled, no_random, status, poll_off, *_ = (
        list_mission_frames(2)
    )

    assert (options, value, disabled, no_random, poll_off) == (
        [],
        None,
        True,
        True,
        True,
    )
    assert status.startswith("ERROR DE CONEXIÓN")
    assert loader.started == []


def test_poll_mosaic_rerenders_in_steps_and_stops_when_finished(monkeypatch):
    tiles = {str(index): _tile(str(index), 0, 0) for index in range(30)}
    fake = FakeLoader(MissionProgress(total=200, tiles=tiles))
    monkeypatch.setattr(app_module, "LOADER", fake)

    status, count, poll_off = poll_mosaic(1, 1, 0)
    assert (status, count, poll_off) == (
        "DESCARGANDO MOSAICO · 30/200",
        30,
        False,
    )
    assert poll_mosaic(2, 1, 30)[1] is no_update

    fake._progress = MissionProgress(
        total=31, failed=1, finished=True, tiles=tiles
    )
    status, count, poll_off = poll_mosaic(3, 1, 30)
    assert status == "MOSAICO · 30 FOTOS EN LA ESFERA · 1 SIN DATOS"
    assert (count, poll_off) == (no_update, True)


def test_click_selects_the_photo_without_hiding_it(monkeypatch):
    monkeypatch.setattr(app_module, "fetch_frame", lambda frame_id: _frame())
    tiles = {"1100": _tile("1100", -40, -120)}
    monkeypatch.setattr(
        app_module, "LOADER", FakeLoader(MissionProgress(tiles=tiles))
    )
    x, y, z = selenographic_to_cartesian(-40.2, -120.1, 1.003)
    click = {
        "points": [
            {"x": x, "y": y, "z": z, "curveNumber": 1, "customdata": 1100}
        ]
    }

    assert select_clicked_image(click, "1041") == ("1100", "1100")
    figure, *_ = render_globe("1041", 1, 1)
    mesh = next(trace for trace in figure.data if trace.type == "mesh3d")
    assert 1100 in set(np.asarray(mesh.customdata))


def test_click_selects_the_photo_named_in_the_hover_label():
    # Overlapping photos: the point may lie nearer another photo's
    # centre, but the one under the cursor is the one whose ID the
    # vertex carries.
    x, y, z = selenographic_to_cartesian(3.3, 39.15, 1.003)
    click = {"points": [{"x": x, "y": y, "z": z, "customdata": 1042}]}

    assert select_clicked_image(click, "1041") == ("1042", "1042")
    listed = {"points": [{"customdata": [1043]}]}
    assert select_clicked_image(listed, "1041") == ("1043", "1043")


def test_click_ignores_the_selection_and_points_without_a_frame():
    unchanged = (no_update, no_update)
    x, y, z = selenographic_to_cartesian(3.3, 39.15, 1.006)
    # The selected photo is drawn apart and carries no customdata.
    assert select_clicked_image(
        {"points": [{"x": x, "y": y, "z": z}]}, "1041"
    ) == (unchanged)
    assert select_clicked_image(
        {"points": [{"customdata": 1041}]}, "1041"
    ) == (unchanged)
    assert select_clicked_image({"points": []}, "1041") == unchanged
    assert select_clicked_image(None, "1041") == unchanged


def test_select_frame_loads_the_chosen_frame():
    assert select_frame("1006") == "1006"
    assert select_frame(None) is no_update


def test_describe_error_translates_lpi_errors():
    error = LpiError("no_frames", mission=4)

    assert describe_error("en", error) == "No frames found for mission 4."
    assert describe_error("es", error) == (
        "No se encontraron fotogramas para la misión 4."
    )
    assert describe_error("en", requests.Timeout("slow")) == "slow"


def test_update_frame_reports_status_in_english(monkeypatch):
    monkeypatch.setattr(app_module, "fetch_frame", lambda frame_id: _frame())

    _, _, rows, _, status = update_frame(1, 0, "1041", "en")

    assert status == "LPI ONLINE · 1041 · PREVIEW RECEIVED"
    assert _row_values(rows)["PRINCIPAL POINT"] == "3.30° N  /  39.15° E"


def test_update_frame_translates_invalid_id(monkeypatch):
    def fail(frame_id):
        """Raise the LPI error for a non-numeric ID."""
        raise LpiError("invalid_frame_id")

    monkeypatch.setattr(app_module, "fetch_frame", fail)

    status = update_frame(1, 0, "x", "en")[STATUS_INDEX]

    assert status == "COULD NOT LOAD · The frame ID must contain digits only."


@pytest.mark.parametrize(
    ("lang", "title", "tab"),
    [
        ("es", "Atlas orbital lunar", "La Luna"),
        ("en", "Lunar orbital atlas", "The Moon"),
    ],
)
def test_serve_layout_renders_requested_language(lang, title, tab):
    layout = str(serve_layout(lang))

    assert title in layout
    assert tab in layout
    assert f"Store(id='lang', data='{lang}')" in layout


@pytest.mark.parametrize(
    ("search", "lang"),
    [
        ("?lang=en", "en"),
        ("?lang=es", "es"),
        ("?lang=xx", "es"),
        ("", "es"),
        (None, "es"),
    ],
)
def test_language_from_search_falls_back_to_config(search, lang):
    assert language_from_search(search) == lang


def test_render_page_uses_query_string_language():
    assert "Lunar orbital atlas" in str(render_page("?lang=en"))
    assert "Atlas orbital lunar" in str(render_page("?foo=1"))


def test_metadata_rows_flag_high_altitude_frames():
    high = _row_values(
        metadata_rows(_frame(spacecraft_altitude_km=2900.0), "en")
    )
    rows = metadata_rows(_frame(spacecraft_altitude_km=2900.0), "en")
    low = metadata_rows(_frame(spacecraft_altitude_km=46.0), "en")

    assert high["SPACECRAFT ALTITUDE"] == "2900.00 km"
    assert "High-altitude frame" in str(rows[-1])
    assert all("High-altitude" not in str(row) for row in low)


def test_metadata_rows_show_camera_footprint_and_emission_check():
    frame = _frame(
        image_size=(55, 65),
        spacecraft_altitude_km=46.0,
        spacecraft_latitude=3.3,
        spacecraft_longitude=39.15,
        emission_angle=0.2,
    )

    values = _row_values(metadata_rows(frame, "en"))

    assert values["CAMERA"] == "610 MM · HIGH RESOLUTION (MIDDLE)"
    assert values["GROUND FOOTPRINT"].endswith(" km")
    assert values["EMISSION LPI / COMPUTED"] == "0.20°  /  0.00°  (Δ 0.20°)"


def test_metadata_rows_flag_inconsistent_emission():
    frame = _frame(
        spacecraft_altitude_km=46.0,
        spacecraft_latitude=3.3,
        spacecraft_longitude=39.15,
        emission_angle=30.0,
    )

    rows = metadata_rows(frame, "en")
    values = _row_values(rows)

    assert "> 5.00°" in values["EMISSION LPI / COMPUTED"]
    assert values["GROUND FOOTPRINT"].startswith("≈ ")
    assert any("does not match" in str(row) for row in rows)


def test_random_frame_picks_one_of_the_mission_frames(monkeypatch):
    monkeypatch.setattr(app_module.random, "choice", lambda items: items[-1])

    assert select_random_frame(1, ["1005", "1006"]) == "1006"
    assert select_random_frame(1, []) is no_update
    assert select_random_frame(1, None) is no_update


def test_exports_cover_the_mission_tiles(monkeypatch):
    tiles = {"1005": _tile("1005", 0, 10), "1006": _tile("1006", 1, 11)}
    fake = FakeLoader(MissionProgress(tiles=tiles, finished=True))
    fake.store = type("Store", (), {"metadata": lambda self, frame_id: None})()
    monkeypatch.setattr(app_module, "LOADER", fake)

    table = export_csv(1, 1)
    shapes = export_geojson(1, 1)

    assert table["filename"] == "lunar-orbiter-1-frames.csv"
    assert table["content"].count("\n") == 3
    assert shapes["filename"] == "lunar-orbiter-1-footprints.geojson"
    assert shapes["content"].count('"Feature"') == 2


def test_exports_skip_missions_without_tiles(loader):
    assert export_csv(1, 1) is no_update
    assert export_geojson(1, None) is no_update


def test_render_globe_follows_the_labels_switch(monkeypatch):
    monkeypatch.setattr(app_module, "fetch_frame", lambda frame_id: _frame())

    def names(value):
        """Return the trace names drawn for a labels checklist value."""
        figure, *_ = render_globe("1041", 0, None, value)
        return {trace.name for trace in figure.data}

    assert "labels" in names(["on"])
    assert "labels" not in names([])
    assert "labels" not in names(None)


FAR_SIDE = {
    "eye": {"x": -0.8, "y": 0.0, "z": 0.0},
    "center": {"x": 0, "y": 0, "z": 0},
    "up": {"x": 0, "y": 0, "z": 1},
}


def _eye(figure):
    """Return the camera eye of a figure as a NumPy vector."""
    eye = figure.layout.scene.camera.eye
    return np.array([eye.x, eye.y, eye.z])


def test_render_globe_keeps_the_view_for_a_clicked_photo(monkeypatch, loader):
    monkeypatch.setattr(app_module, "fetch_frame", lambda frame_id: _frame())

    figure, focused, camera, clicked = render_globe(
        "1041", 0, 1, ["on"], FAR_SIDE, "1041", "1005"
    )

    assert np.allclose(_eye(figure), [-0.8, 0, 0])
    assert (focused, clicked) == ("1041", None)
    assert camera["eye"]["x"] == pytest.approx(-0.8)


def test_render_globe_turns_to_a_new_selection_keeping_the_zoom(
    monkeypatch, loader
):
    monkeypatch.setattr(app_module, "fetch_frame", lambda frame_id: _frame())

    figure, focused, _, _ = render_globe(
        "1041", 0, 1, ["on"], FAR_SIDE, None, "1005"
    )

    eye = _eye(figure)
    assert np.linalg.norm(eye) == pytest.approx(0.8)
    assert np.allclose(eye / 0.8, selenographic_to_cartesian(3.3, 39.15))
    assert focused == "1041"


def test_render_globe_keeps_the_view_while_tiles_arrive(monkeypatch, loader):
    monkeypatch.setattr(app_module, "fetch_frame", lambda frame_id: _frame())

    figure, *_ = render_globe("1041", 25, 1, ["on"], FAR_SIDE, None, "1041")

    assert np.allclose(_eye(figure), [-0.8, 0, 0])


def test_remember_camera_keeps_only_whole_camera_updates():
    camera, figure = remember_camera({"scene.camera": FAR_SIDE})

    assert camera == FAR_SIDE
    # The figure keeps the view too, for when the graph is mounted
    # again.
    assert isinstance(figure, Patch)
    assert "camera" in str(figure.to_plotly_json())
    unchanged = (no_update, no_update)
    assert remember_camera({"autosize": True}) == unchanged
    assert remember_camera(None) == unchanged


def test_header_links_to_the_project_page_and_the_repository():
    page = str(serve_layout("en"))

    assert "https://enriqueph.github.io/LUNAR-ORBITER-ATLAS/" in page
    assert "https://github.com/EnriquePH/LUNAR-ORBITER-ATLAS" in page
