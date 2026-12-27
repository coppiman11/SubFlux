import pytest

from subflux.fsops import FileOps, SafetyError


def make_unit(config, name="Movie 2025 1080p BluRay x264-GRP"):
    unit = config.media_dir / name
    unit.mkdir()
    (unit / f"{name}.mkv").write_bytes(b"video")
    return unit


# -- real mode --------------------------------------------------------------

def test_move_whole_folder(config):
    ops = FileOps(config)
    unit = make_unit(config)
    ready = config.media_dir / config.ready_dir
    ops.mkdir(ready)
    ops.move(unit, ready / unit.name)
    assert not unit.exists()
    assert (ready / unit.name / f"{unit.name}.mkv").read_bytes() == b"video"


def test_move_never_onto_existing(config):
    ops = FileOps(config)
    unit = make_unit(config)
    ready = config.media_dir / config.ready_dir
    (ready / unit.name).mkdir(parents=True)
    with pytest.raises(SafetyError):
        ops.move(unit, ready / unit.name)
    assert unit.exists()


def test_write_never_overwrites(config):
    ops = FileOps(config)
    target = make_unit(config) / "a.el.srt"
    ops.write_text(target, "one")
    with pytest.raises(FileExistsError):
        ops.write_text(target, "two")
    assert target.read_text() == "one"


def test_copy_never_overwrites(config):
    ops = FileOps(config)
    unit = make_unit(config)
    src = config.config_dir / "x.srt"
    src.write_text("sub")
    (unit / "x.srt").write_text("existing")
    with pytest.raises(SafetyError):
        ops.copy_file(src, unit / "x.srt")
    assert (unit / "x.srt").read_text() == "existing"


def test_never_writes_to_collection(config):
    ops = FileOps(config)
    with pytest.raises(SafetyError):
        ops.write_text(config.subs_dir / "new.srt", "x")
    with pytest.raises(SafetyError):
        ops.mkdir(config.subs_dir / "SubFlux")


def test_can_write_to_subs_out(config):
    ops = FileOps(config)
    ops.mkdir(config.subs_out_dir / "2026")
    ops.write_text(config.subs_out_dir / "2026" / "a.el.srt", "x")
    assert (config.subs_out_dir / "2026" / "a.el.srt").exists()


def test_never_writes_outside_allowed_folders(config, tmp_path):
    ops = FileOps(config)
    with pytest.raises(SafetyError):
        ops.write_text(tmp_path / "elsewhere.srt", "x")
    with pytest.raises(SafetyError):
        ops.write_text(config.media_dir / ".." / "escape.srt", "x")


def test_never_deletes_media(config):
    ops = FileOps(config)
    unit = make_unit(config)
    mkv = next(unit.glob("*.mkv"))
    with pytest.raises(SafetyError):
        ops.delete_file(mkv)
    with pytest.raises(SafetyError):
        ops.delete_file(unit / "movie.nfo")
    assert mkv.exists()


def test_deletes_subtitle(config):
    ops = FileOps(config)
    sub = make_unit(config) / "a.el.srt"
    sub.write_text("x")
    ops.delete_file(sub)
    assert not sub.exists()


def test_clear_work_dir(config):
    ops = FileOps(config)
    (config.work_dir / "extract").mkdir(parents=True)
    (config.work_dir / "extract" / "ref.srt").write_text("x")
    (config.work_dir / "audio.wav").write_text("x")
    ops.clear_work_dir()
    assert list(config.work_dir.iterdir()) == []


# -- dry run ------------------------------------------------------------------

def test_dry_run_changes_nothing_in_media(config):
    ops = FileOps(config, dry_run=True)
    unit = make_unit(config)
    before = sorted(p.relative_to(config.media_dir) for p in config.media_dir.rglob("*"))
    sub = unit / "old.srt"
    sub.write_text("x")
    before.append(sub.relative_to(config.media_dir))

    ready = config.media_dir / config.ready_dir
    ops.mkdir(ready)
    ops.write_text(unit / "new.el.srt", "x")
    ops.copy_file(sub, unit / "copy.srt")
    ops.move(sub, unit / "WINNER_old.srt")
    ops.delete_file(sub)
    ops.move(unit, ready / unit.name)

    after = sorted(p.relative_to(config.media_dir) for p in config.media_dir.rglob("*"))
    assert after == sorted(before)
    assert [c.action for c in ops.planned] == [
        "create folder", "write", "copy", "move", "delete", "move"]


def test_dry_run_still_writes_work_files(config):
    ops = FileOps(config, dry_run=True)
    ops.mkdir(config.work_dir)
    ops.write_text(config.work_dir / "ref.srt", "x")
    assert (config.work_dir / "ref.srt").exists()
    assert ops.planned == []


def test_dry_run_still_enforces_safety(config):
    ops = FileOps(config, dry_run=True)
    with pytest.raises(SafetyError):
        ops.write_text(config.subs_dir / "x.srt", "x")
    mkv_unit = make_unit(config)
    with pytest.raises(SafetyError):
        ops.delete_file(next(mkv_unit.glob("*.mkv")))
