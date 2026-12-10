from dataclasses import dataclass
import re


@dataclass(frozen=True, order=True)
class Span:
    begin: int
    end: int

    @classmethod
    def parse(cls, begin, end):
        if type(begin) is not int or type(end) is not int or not 0 <= begin < end <= 10080:
            raise ValueError("共享机时区间无效")
        return cls(begin, end)

    def intersect(self, other):
        lo, hi = max(self.begin, other.begin), min(self.end, other.end)
        return Span(lo, hi) if lo < hi else None


def minutes(value, label, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"{label}超出范围")
    return value


def clean_labels(raw):
    if not isinstance(raw, list) or any(not isinstance(value, str) or not re.fullmatch(r"[a-z0-9-]{2,40}", value) for value in raw):
        raise ValueError("样品制具或技能标记无效")
    return set(raw)


def partitions(window, exclusions):
    cursor = window.begin
    for closed in sorted(exclusions):
        overlap = window.intersect(closed)
        if not overlap:
            continue
        if overlap.begin > cursor:
            yield Span(cursor, overlap.begin)
        cursor = max(cursor, overlap.end)
    if cursor < window.end:
        yield Span(cursor, window.end)


def source(row):
    slot = Span.parse(row["start"], row["end"])
    blocked = [Span.parse(*pair) for pair in row.get("blocked", [])]
    if type(row.get("released")) is not bool or type(row.get("sequence")) is not int:
        raise ValueError("发布序列缺失")
    if not isinstance(row.get("instrument"), str) or not row["instrument"]:
        raise ValueError("共享设备缺失")
    return slot, blocked, clean_labels(row["holders"])
