from .calendar_slots import Span, clean_labels, minutes, partitions, source


def evaluate(query, records, policy, context):
    request = Span.parse(query.get("start"), query.get("end"))
    holder = query.get("holder")
    if not isinstance(holder, str):
        raise ValueError("请选择样品台")
    raw_tags = query.get("training", [])
    training = clean_labels(raw_tags)
    duration = minutes(query.get("duration"), "测量时间", 360)
    allow = query.get("team", "public")
    if not isinstance(allow, str) or not allow or len(allow) > 40:
        raise ValueError("研究组无效")
    startup = policy["cleaning_minutes"].get(holder, policy["default_cleaning"])
    ready, excluded = [], 0
    windows = {}
    for row in records:
        if not row.get("released") or row.get("team") not in (allow, "public"):
            continue
        try:
            slot, blocked, holders = source(row)
            if holder not in holders or row.get("training") not in training:
                continue
        except (ValueError, KeyError, TypeError):
            excluded += 1
            continue
        inside = slot.intersect(request)
        if inside is None:
            continue
        for free in partitions(inside, blocked):
            begin = free.begin + startup
            if begin + duration > free.end:
                continue
            key = row["id"]
            item = {"id": key, "instrument": row["instrument"], "sample_start": begin,
                    "sample_end": begin + duration, "clear_window": [free.begin, free.end],
                    "source_sequence": row["sequence"], "setup_minutes": startup}
            ready.append((begin, free.end - begin, key))
            windows[key] = item
            break
    ready.sort()
    return {"items": [windows[key] for _, _, key in ready[:policy["max_results"]]], "malformed_rows": excluded}
