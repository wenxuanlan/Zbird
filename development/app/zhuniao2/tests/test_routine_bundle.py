"""仅在 zb_db 临时根内离线打包、检查并还原，不启动应用。"""
import sqlite3
import tomllib
from contextlib import closing

import pytest

from zhuniao import migration_bundle as bundle


def _export(root, database, settings=""):
    config = root / "input.toml"
    config.write_text(settings, encoding="utf-8")
    doc = root / "sample.md"
    doc.write_text("sample", encoding="utf-8")
    archive = root / "bundle.zip"
    manifest = bundle.export_bundle(
        archive, database=database, faces_dir=root / "data/faces", gallery_dir=root / "data/gallery",
        config_file=config, persona_file=doc, rules_file=doc, offline_confirmed=True)
    return archive, manifest


def test_schema4_roundtrip_preserves_routine_hour_and_tables(zb_db):
    archive, manifest = _export(zb_db, zb_db / "data/zhuniao.db",
                                'impression_study_hour = 8\nllm_api_key = "synthetic"\n')
    assert bundle.inspect_bundle(archive) == manifest
    assert manifest["databases"]["data/zhuniao.db"]["user_version"] == 4
    assert manifest["omitted_config"] == ["llm_api_key"]
    target = zb_db / "restored"
    result = bundle.restore_new_root(archive, target)
    assert result["manifest"] == manifest and result["requires_reconfiguration"] is True
    assert tomllib.loads((target / "config/zhuniao.toml").read_text(encoding="utf-8")) == {
        "impression_study_hour": 8}
    with closing(sqlite3.connect((target / "data/zhuniao.db").as_uri() + "?mode=ro", uri=True)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (4,)
        assert {"kind", "recall_query"} <= {r[1] for r in conn.execute("PRAGMA table_info(association_words)")}
        assert conn.execute("SELECT count(*) FROM routine_runs").fetchone() == (0,)
    with pytest.raises(FileExistsError):
        bundle.restore_new_root(archive, target)


@pytest.mark.parametrize("version", [2, 3, 5])
def test_bundle_accepts_legacy_media_layout_but_not_future_schema(zb_db, version):
    database = zb_db / "other.db"
    with closing(sqlite3.connect(database)) as conn:
        conn.executescript(f"""
            CREATE TABLE faces(id INTEGER PRIMARY KEY, local_file TEXT);
            CREATE TABLE gallery(id INTEGER PRIMARY KEY, file TEXT);
            PRAGMA user_version={version};
        """)
    if version == 5:
        with pytest.raises(ValueError, match="schema version"):
            _export(zb_db, database)
        assert not (zb_db / "bundle.zip").exists()
        return
    archive, _ = _export(zb_db, database)
    assert bundle.inspect_bundle(archive)["databases"]["data/zhuniao.db"]["user_version"] == version


@pytest.mark.parametrize("hour", ["true", "8.0", '"8"', "-1", "24"])
def test_bundle_rejects_invalid_routine_hour(zb_db, hour):
    with pytest.raises(ValueError, match="impression_study_hour"):
        _export(zb_db, zb_db / "data/zhuniao.db", f"impression_study_hour = {hour}\n")
    assert not (zb_db / "bundle.zip").exists()
