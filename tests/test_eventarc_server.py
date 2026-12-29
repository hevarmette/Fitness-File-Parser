from cloud.eventarc_server import normalize_watch_filename, parse_upload_path


def test_parse_upload_path_accepts_valid_fit_upload():
    assert parse_upload_path("uploads/act/2026-12-29_run.fit") == ("act", "2026-12-29_run.fit")
    assert parse_upload_path("/uploads/ado/WATCH_01.FIT") == ("ado", "WATCH_01.FIT")


def test_parse_upload_path_ignores_non_uploads_and_non_fit():
    assert parse_upload_path("processed/act/2026-12-29_run.fit") is None
    assert parse_upload_path("backups/garmin_data.dump") is None
    assert parse_upload_path("uploads/act/notes.txt") is None
    assert parse_upload_path("uploads/act/") is None
    assert parse_upload_path("uploads/Bad-Schema/run.fit") is None


def test_normalize_watch_filename_converts_gadgetbridge_names():
    assert (
        normalize_watch_filename("2026-12-29T14_15_26-06_00-running.fit")
        == "2026-12-29-14-15-26.fit"
    )
    assert (
        normalize_watch_filename("2026-12-29T07_05_00+05_30-pool_swimming.FIT")
        == "2026-12-29-07-05-00.fit"
    )
    assert normalize_watch_filename("2026-12-29-14-15-26.FIT") == "2026-12-29-14-15-26.fit"
    assert normalize_watch_filename("custom_name.fit") == "custom_name.fit"
