"""Timezone-aware, bounded historical queries for Dash and other callers."""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

LOCAL_ZONE = ZoneInfo("Asia/Jakarta")


def to_utc(value: datetime | str, *, naive_timezone: str = "Asia/Jakarta") -> datetime:
    """Parse an instant. Naive datetimes/ISO strings are explicitly local Jakarta time by default."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"invalid date/time: {value!r}") from exc
    if not isinstance(value, datetime):
        raise TypeError("date/time must be a datetime or ISO-8601 string")
    if value.tzinfo is None:
        try:
            value = value.replace(tzinfo=ZoneInfo(naive_timezone))
        except Exception as exc:
            raise ValueError(f"unknown timezone: {naive_timezone}") from exc
    return value.astimezone(timezone.utc)


def _stamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def explicit_utc(value: datetime | str) -> datetime:
    """Require an explicitly timezone-aware UTC value for UTC-named parameters."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    if not isinstance(parsed, datetime) or parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise ValueError("value must be an explicitly timezone-aware UTC datetime")
    return parsed.astimezone(timezone.utc)


def validate_range(start_local, end_local, *, naive_timezone="Asia/Jakarta"):
    start, end = to_utc(start_local, naive_timezone=naive_timezone), to_utc(end_local, naive_timezone=naive_timezone)
    if end <= start:
        raise ValueError("end must be later than start; ranges are [start, end)")
    return start, end


def _selection(channels, corrected_mode):
    modes = {"original", "corrected", "both"}
    if corrected_mode not in modes:
        raise ValueError("corrected_mode must be 'original', 'corrected', or 'both'")
    if isinstance(channels, str):
        channels = [channels]
    selected = tuple(sorted(set(str(c).strip() for c in channels))) if channels is not None else ()
    if any(not channel for channel in selected) or channels is not None and not selected:
        raise ValueError("channels must be non-empty strings")
    return selected


def _history_sql(selected):
    clause = " AND r.channel IN (" + ",".join("?" for _ in selected) + ")" if selected else ""
    return f"""SELECT r.timestamp_utc,r.channel,r.sample_id,r.cycle_id,
        r.temperature_raw_c,r.temperature_corrected_c,r.resistance_ohm,r.fault,
        r.calibration_profile_id,r.calibration_extrapolated,c.boot_id,
        (SELECT e.experiment_id FROM experiments e WHERE COALESCE(e.start_boundary_sample_id,e.start_sample_id) < r.sample_id
         AND ((e.status='active' AND (COALESCE(e.end_boundary_sample_id,e.end_sample_id) IS NULL OR COALESCE(e.end_boundary_sample_id,e.end_sample_id) >= r.sample_id))
              OR (e.status!='active' AND COALESCE(e.end_boundary_sample_id,e.end_sample_id) IS NOT NULL AND COALESCE(e.end_boundary_sample_id,e.end_sample_id) >= r.sample_id))
         ORDER BY COALESCE(e.start_boundary_sample_id,e.start_sample_id) DESC LIMIT 1) AS experiment_id
        FROM readings r JOIN sampling_cycles c USING(cycle_id)
        WHERE r.timestamp_utc >= ? AND r.timestamp_utc < ? AND r.sample_id<=? {clause}
        ORDER BY r.timestamp_utc,r.sample_id,r.channel"""


def _stream_rows(db, sql, start, end, selected, cutoff_id):
    with db._connection() as conn:
        for row in conn.execute(sql, (_stamp(start),_stamp(end),cutoff_id,*selected)):
            yield dict(row)


def _segmented(rows, gap_seconds=2.5):
    last, segment_by_channel, prior_fault, prior_boot = {}, {}, {}, {}
    for row in rows:
        channel = row["channel"]
        instant = to_utc(row["timestamp_utc"])
        prior = last.get(channel)
        gap = prior is not None and (instant-prior).total_seconds() > gap_seconds
        boot_id = row.get("boot_id")
        boot_change = channel in prior_boot and prior_boot[channel] != boot_id
        broken = bool(row["fault"]) or prior_fault.get(channel, False) or gap or boot_change or prior is None
        if broken:
            segment_by_channel[channel] = segment_by_channel.get(channel, -1) + 1
        row["segment_id"] = segment_by_channel[channel]
        row["gap_before"] = bool(gap)
        row["boot_change"] = bool(boot_change)
        row["graph_break"] = bool(broken)
        if row["fault"]:
            row["temperature_raw_c"] = None
            row["temperature_corrected_c"] = None
        last[channel], prior_fault[channel], prior_boot[channel] = instant, bool(row["fault"]), boot_id
        yield row


def _fields_for_mode(corrected_mode):
    return ("temperature_raw_c",) if corrected_mode == "original" else ("temperature_corrected_c",) if corrected_mode == "corrected" else ("temperature_raw_c","temperature_corrected_c")


def _aggregate(rows, *, start, end, limit, value_fields, group_count, break_count):
    budget = limit - break_count
    bin_count = budget // max(1, 2*len(value_fields)*group_count)
    if bin_count < 1:
        raise ValueError(f"point budget {limit} cannot preserve {break_count} graph breaks and extrema for {group_count} channel segments; raise limit or narrow channel selection")
    span = max(1.0,(end-start).total_seconds())
    bins = {}
    breaks = {}
    count = 0
    for input_index,row in enumerate(rows):
        count += 1
        idx = min(bin_count-1,max(0,int((to_utc(row["timestamp_utc"])-start).total_seconds()/span*bin_count)))
        key = (row["channel"],row["segment_id"],idx)
        row_key=("sample",row["sample_id"]) if row.get("sample_id") is not None else ("input",input_index)
        if row.get("graph_break") or row.get("fault"):
            breaks[row_key] = (input_index,row)
        for field in value_fields:
            value = row.get(field)
            if value is None:
                continue
            extrema = bins.setdefault(key,{}).setdefault(field,[None,None])
            if extrema[0] is None or value < extrema[0][0]: extrema[0] = (value,row_key,input_index,row)
            if extrema[1] is None or value > extrema[1][0]: extrema[1] = (value,row_key,input_index,row)
    candidates = dict(breaks)
    for fields in bins.values():
        for extrema in fields.values():
            for item in extrema:
                if item is not None: candidates[item[1]] = (item[2],item[3])
    if len(candidates) > limit:
        raise ValueError(f"point budget {limit} is too small to preserve all extrema and graph breaks ({len(candidates)} required)")
    result = [item[1] for item in sorted(candidates.values(),key=lambda item:(item[1]["timestamp_utc"],item[1].get("sample_id") if item[1].get("sample_id") is not None else item[0],item[1]["channel"]))]
    return result,count


def query_history(db, start_local, end_local, channels=None, corrected_mode="both", limit=10000, *, naive_timezone="Asia/Jakarta"):
    """Return a bounded time-bucket summary of the entire [start,end) interval.

    Rows are streamed twice from SQLite; only extrema and every fault/line-break
    marker are retained. If the requested budget cannot represent them all, the
    query rejects it rather than silently thinning important channel extrema.
    """
    start, end = validate_range(start_local,end_local,naive_timezone=naive_timezone)
    selected = _selection(channels,corrected_mode)
    if not isinstance(limit,int) or isinstance(limit,bool) or limit < 1:
        raise ValueError("limit must be a positive integer")
    sql = _history_sql(selected)
    with db._connection() as conn:
        cutoff_id=conn.execute("SELECT COALESCE(MAX(sample_id),0) FROM readings").fetchone()[0]
    groups, breaks, sample_count = set(), 0, 0
    for row in _segmented(_stream_rows(db,sql,start,end,selected,cutoff_id)):
        sample_count += 1
        groups.add((row["channel"],row["segment_id"]))
        breaks += int(bool(row["graph_break"] or row["fault"]))
        if breaks>limit or len(groups)>limit:
            raise ValueError(f"point budget {limit} cannot preserve all graph breaks or segments; raise limit or narrow channel selection")
    if not sample_count:
        result = []
    else:
        result,_ = _aggregate(_segmented(_stream_rows(db,sql,start,end,selected,cutoff_id)),start=start,end=end,
                              limit=limit,value_fields=_fields_for_mode(corrected_mode),
                              group_count=len(groups),break_count=breaks)
    for row in result:
        row["values"] = ({"original":row["temperature_raw_c"]} if corrected_mode=="original" else
                         {"corrected":row["temperature_corrected_c"]} if corrected_mode=="corrected" else
                         {"original":row["temperature_raw_c"],"corrected":row["temperature_corrected_c"]})
    return {"rows":result,"truncated":False,"downsampled":len(result)<sample_count,
            "sample_count":sample_count,"start_utc":_stamp(start),"end_utc":_stamp(end),"mode":corrected_mode}


def _mark_segments(rows, gap_seconds=2.5):
    for row in _segmented(rows,gap_seconds=gap_seconds):
        pass


def downsample(rows, max_points=1000, *, value_fields=("temperature_raw_c", "temperature_corrected_c")):
    """Bound graph rows without dropping selected extrema or fault/gap markers.

    If the point budget is smaller than the required markers plus extrema, raise
    ``ValueError``. The caller should raise its budget or choose fewer channels.
    """
    if not isinstance(max_points, int) or isinstance(max_points, bool) or max_points < 4:
        raise ValueError("max_points must be an integer >= 4")
    rows = [dict(r) for r in rows]
    _mark_segments(rows)
    if len(rows) <= max_points:
        return rows
    if not rows:return []
    start=min(to_utc(r["timestamp_utc"]) for r in rows)
    end=max(to_utc(r["timestamp_utc"]) for r in rows)
    groups={(r["channel"],r.get("segment_id",0)) for r in rows}
    breaks=sum(bool(r.get("graph_break") or r.get("fault")) for r in rows)
    selected,_=_aggregate(iter(rows),start=start,end=end,limit=max_points,value_fields=value_fields,
                          group_count=len(groups),break_count=breaks)
    return selected
