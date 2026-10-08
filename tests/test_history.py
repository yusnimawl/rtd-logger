from datetime import datetime, timezone
import pytest

from rtd_logger.history import to_utc, validate_range, query_history, downsample


def test_local_timezone_and_half_open_range():
    start, end = validate_range("2026-09-30T08:00:00", "2026-09-30T09:00:00")
    assert start == datetime(2026, 9, 30, 1, tzinfo=timezone.utc)
    assert end == datetime(2026, 9, 30, 2, tzinfo=timezone.utc)
    assert to_utc("2026-09-30T01:00:00Z") == start
    with pytest.raises(ValueError):
        validate_range(end, start)
    with pytest.raises(ValueError):
        validate_range("not-a-date", end)


def test_query_boundary_channels_modes_faults_and_gaps(db_with_samples):
    result = query_history(db_with_samples, "2026-09-30T08:00:00", "2026-09-30T08:00:03",
                           ["CH1"], "original", 20)
    assert [r["timestamp_utc"] for r in result["rows"]] == [
        "2026-09-30T01:00:00.000000Z", "2026-09-30T01:00:01.000000Z"]
    assert result["rows"][1]["graph_break"]
    assert result["rows"][1]["temperature_raw_c"] is None
    assert set(result["rows"][0]["values"]) == {"original"}


def test_downsample_is_bounded_and_keeps_extrema():
    rows = [dict(timestamp_utc=f"2026-09-30T00:00:{i:02d}Z", channel="CH1", segment_id=0,
                 temperature_raw_c=float((i % 10)-5), temperature_corrected_c=None, fault="",
                 graph_break=False, gap_before=False) for i in range(60)]
    result = downsample(rows, 20)
    assert len(result) <= 20
    assert min(r["temperature_raw_c"] for r in result) == -5
    assert max(r["temperature_raw_c"] for r in result) == 4


def test_multichannel_multisegment_extrema_are_never_globally_thinned():
    rows=[]
    for i in range(12):
        rows.append(dict(timestamp_utc=f"2026-09-30T00:00:{i:02d}Z",sample_id=i+1,
            channel="CH1",boot_id="b1",segment_id=0,temperature_raw_c=float(i),
            temperature_corrected_c=float(20-i),fault="",graph_break=(i==0),gap_before=False))
        rows.append(dict(timestamp_utc=f"2026-09-30T00:00:{i:02d}Z",sample_id=i+101,
            channel="CH2",boot_id="b1",segment_id=0,temperature_raw_c=float(100+i),
            temperature_corrected_c=float(200-i),fault="",graph_break=(i==0),gap_before=False))
    result=downsample(rows,16)
    for channel,lo,hi in (("CH1",0,11),("CH2",100,111)):
        values=[r["temperature_raw_c"] for r in result if r["channel"]==channel]
        assert min(values)==lo and max(values)==hi


def test_downsample_rejects_budget_too_small_for_segments():
    rows=[]
    for channel in ("CH1","CH2"):
        for boot_index,boot in enumerate(("b1","b2")):
            for i in range(3):
                sec=boot_index*10+i
                rows.append(dict(timestamp_utc=f"2026-09-30T00:00:{sec:02d}Z",sample_id=len(rows)+1,
                    channel=channel,boot_id=boot,temperature_raw_c=float(i),temperature_corrected_c=float(i+1),
                    fault="",graph_break=(i==0),gap_before=False))
    with pytest.raises(ValueError,match="cannot preserve"):
        downsample(rows,8)


def test_query_streams_full_range_and_breaks_on_boot_change(db_with_samples):
    from datetime import timedelta
    from datetime import datetime, timezone
    from rtd_logger.sensor import SensorReading
    # Two timestamps only one second apart still break when their boot changes.
    db_with_samples.save_cycle("boot-2",[SensorReading("CH1","2026-09-30T01:00:06Z",500.0,120.0,""),
                                         SensorReading("CH2","2026-09-30T01:00:06Z",600.0,130.0,"")])
    result=query_history(db_with_samples,"2026-09-30T08:00:00","2026-09-30T08:00:07",None,"both",40)
    ch1=[r for r in result["rows"] if r["channel"]=="CH1"]
    assert result["sample_count"]==8 and not result["truncated"]
    assert ch1[-1]["boot_change"] and ch1[-1]["graph_break"]
    assert ch1[-1]["temperature_raw_c"]==500.0
    origin=datetime(2026,9,30,1,tzinfo=timezone.utc)
    for i in range(100):
        stamp=(origin+timedelta(seconds=10+i)).isoformat().replace("+00:00","Z")
        db_with_samples.save_cycle("boot-3",[SensorReading("CH3",stamp,float(i),float(i),"")])
    broad=query_history(db_with_samples,"2026-09-30T08:00:10","2026-09-30T08:01:50",["CH3"],"original",20)
    assert broad["sample_count"]==100 and broad["downsampled"] and len(broad["rows"])<=20
    assert broad["rows"][0]["temperature_raw_c"]==0.0
    assert broad["rows"][-1]["temperature_raw_c"]==99.0


def test_completed_experiment_ends_at_latest_sample_and_maps_history_csv(db_with_samples):
    from rtd_logger.sensor import SensorReading
    from rtd_logger.exports import export_csv
    import csv,io
    experiment_id=db_with_samples.start_experiment("run","start")
    db_with_samples.save_cycle("boot-1",[SensorReading("CH1","2026-09-30T01:01:00Z",40.0,115.0,""),
                                         SensorReading("CH2","2026-09-30T01:01:00Z",41.0,116.0,"")])
    db_with_samples.stop_experiment("stop")
    with db_with_samples._connection() as conn:
        exp=conn.execute("SELECT start_boundary_sample_id,end_sample_id,end_boundary_sample_id FROM experiments WHERE experiment_id=?",(experiment_id,)).fetchone()
        assert exp[1] is not None and exp[1]==exp[2]
    result=query_history(db_with_samples,"2026-09-30T08:01:00","2026-09-30T08:01:01",["CH1"],"original",10)
    assert result["rows"][0]["experiment_id"]==experiment_id
    rows=list(csv.DictReader(io.StringIO("".join(export_csv(db_with_samples,"2026-09-30T08:01:00","2026-09-30T08:01:01",["CH1"])))) )
    assert rows[0]["experiment_id"]==experiment_id
