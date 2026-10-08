import csv
import io
import pytest

from rtd_logger.exports import CSV_COLUMNS, export_csv, neutralize_spreadsheet_text


def test_csv_is_complete_deterministic_and_converts_local_time(db_with_samples):
    text = "".join(export_csv(db_with_samples, "2026-09-30T08:00:00", "2026-09-30T08:01:00",
                               channels=["CH2", "CH1"], chunk_size=1))
    rows = list(csv.DictReader(io.StringIO(text)))
    assert tuple(rows[0]) == CSV_COLUMNS
    assert "cycle_id" in rows[0]
    assert len(rows) == 6
    assert rows[0]["cycle_id"]
    assert [(r["timestamp_utc"], r["sample_id"]) for r in rows] == sorted(
        [(r["timestamp_utc"], r["sample_id"]) for r in rows], key=lambda k: (k[0], int(k[1])))
    assert rows[0]["timestamp_local"].startswith("2026-09-30T08:00:00")
    assert rows[0]["experiment_id"] == ""
    assert "fault" in [r["fault"] for r in rows]
    assert {(r["timestamp_utc"], r["channel"]) for r in rows} == {
        (f"2026-09-30T01:00:{second:02d}.000000Z", channel)
        for second in (0, 1, 5) for channel in ("CH1", "CH2")
    }
    # Both channel rows from a sequentially sampled cycle share its cycle ID,
    # while their timestamps remain available at per-channel resolution.
    by_cycle = {}
    for row in rows:
        by_cycle.setdefault(row["cycle_id"], []).append(row)
    assert any({row["channel"] for row in cycle_rows} == {"CH1", "CH2"}
               for cycle_rows in by_cycle.values())


def test_export_cutoff_and_formula_neutralization(db_with_samples):
    text = "".join(export_csv(db_with_samples, "2026-09-30T08:00:00", "2026-09-30T08:01:00",
                               cutoff_utc="2026-09-30T01:00:02Z", chunk_size=1))
    assert len(list(csv.DictReader(io.StringIO(text)))) == 4
    assert neutralize_spreadsheet_text("=2+2") == "'=2+2"
    assert neutralize_spreadsheet_text("  @SUM(A1)") == "'  @SUM(A1)"
    assert neutralize_spreadsheet_text("normal") == "normal"
    with pytest.raises(ValueError, match="explicitly timezone-aware UTC"):
        export_csv(db_with_samples, "2026-09-30T08:00:00", "2026-09-30T08:01:00",
                   cutoff_utc="2026-09-30T08:00:01")
