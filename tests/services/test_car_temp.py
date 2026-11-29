"""Dedicated CAR temp dir + stale-CAR startup sweep."""
from haven_cli.services.car_temp import car_temp_dir, sweep_stale_car_temps


def test_car_temp_dir_uses_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HAVEN_CAR_TEMP_DIR", str(tmp_path / "cars"))
    assert car_temp_dir() == tmp_path / "cars"
    assert (tmp_path / "cars").is_dir()


def test_sweep_removes_only_known_temp_cars(tmp_path):
    stale = tmp_path / "filecoin-pin-add-1-abc.car"
    stale.write_bytes(b"x")
    single = tmp_path / "haven-single-block-xyz.car"
    single.write_bytes(b"x")
    keep = tmp_path / "important.car"
    keep.write_bytes(b"x")
    (tmp_path / "notes.txt").write_text("hi")

    assert sweep_stale_car_temps(tmp_path) == 2
    assert not stale.exists() and not single.exists()
    assert keep.exists() and (tmp_path / "notes.txt").exists()


def test_sweep_missing_dir_is_noop(tmp_path):
    assert sweep_stale_car_temps(tmp_path / "nope") == 0
