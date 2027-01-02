"""Translate the owner's weekly recording rules into MiBee's camera schedule."""

import re
import secrets

from shared.plugin_runtime.security import SecurityBoundaryError


_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def _invalid(message):
    return SecurityBoundaryError("NVR_INVALID_INPUT", message, 400)


def changed_rules(current, payload, delete=False):
    key = payload.get("id")
    index = next((i for i, rule in enumerate(current) if rule["id"] == key), None)
    if delete or "id" in payload:
        if not isinstance(key, str) or not key:
            raise _invalid("请选择录像规则")
        if index is None:
            raise SecurityBoundaryError("NVR_RULE_NOT_FOUND", "录像规则已不存在，请刷新列表", 404)
    rules = list(current)
    if delete:
        del rules[index]
        return rules
    name = payload.get("name")
    name = name.strip(" ") if isinstance(name, str) else ""
    if not 1 <= len(name) <= 32 or not all(c.isalnum() or c in " _-" for c in name):
        raise _invalid("规则名称须为 1–32 个字母、数字、空格、下划线或连字符")
    days = payload.get("weekdays")
    if not isinstance(days, list) or not days or any(type(d) is not int or not 1 <= d <= 7 for d in days):
        raise _invalid("请至少选择一个有效星期")
    start, end = payload.get("start"), payload.get("end")
    if (not isinstance(start, str) or not _CLOCK.fullmatch(start)
            or not isinstance(end, str) or (end != "24:00" and not _CLOCK.fullmatch(end))):
        raise _invalid("请选择有效的起止时间，结束时间可选 24:00")
    if start >= end:
        raise _invalid("开始时间须早于结束时间，跨午夜请拆成两条规则")
    rule = {"id": key or secrets.token_hex(12), "name": name, "weekdays": sorted(set(days)), "start": start, "end": end}
    if index is None:
        rules.append(rule)
    else:
        rules[index] = rule
    return rules


def native_schedule(rules):
    # MiBee uses Sunday=0. Its inclusive-start/exclusive-end windows accept
    # midnight as an overnight end; 00:00–00:00 covers the entire start day.
    return {"time_ranges": [{"days_of_week": [d % 7 for d in r["weekdays"]], "start": r["start"],
                             "end": "00:00" if r["end"] == "24:00" else r["end"]} for r in rules]}
