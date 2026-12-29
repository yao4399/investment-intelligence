"""Versioned NYSE & SSE completed sessions; never infer a session from China date alone."""
from __future__ import annotations

import datetime as dt
from typing import Optional
from zoneinfo import ZoneInfo

VERSION = "nyse-completed-session-v2"
SOURCE = "https://www.nyse.com/trade/hours-calendars"
HOLIDAYS = {
    2026: "01-01 01-19 02-16 04-03 05-25 06-19 07-03 09-07 11-26 12-25",
    2027: "01-01 01-18 02-15 03-26 05-31 06-18 07-05 09-06 11-25 12-24",
    2028: "01-17 02-21 04-14 05-29 06-19 07-04 09-04 11-23 12-25",
}
EARLY_CLOSE = {"2026-11-27", "2026-12-24", "2027-11-26", "2028-07-03", "2028-11-24"}


def _is_us_holiday(day: dt.date) -> bool:
    if day.year not in HOLIDAYS:
        raise ValueError("US holiday evidence unavailable for year %s" % day.year)
    return day.strftime("%m-%d") in HOLIDAYS[day.year].split()


def latest_completed_us_session(at):
    if at.tzinfo is None:
        raise ValueError("session timestamp requires timezone")
    local = at.astimezone(ZoneInfo("America/New_York"))
    day = local.date()
    for _ in range(15):
        holiday = _is_us_holiday(day)
        close_hour = 13 if day.isoformat() in EARLY_CLOSE else 16
        ready = dt.datetime.combine(day, dt.time(close_hour, 15), local.tzinfo)
        if day.weekday() < 5 and not holiday and local >= ready:
            return day.isoformat()
        day -= dt.timedelta(days=1)
    raise ValueError("no verified completed US session")


CN_VERSION = "sse-completed-session-v2"
CN_SOURCE = (
    "2026: https://www.sse.com.cn/disclosure/dealinstruc/closed/c/c_20251222_10802510.shtml; "
    "2027: State Council 2027 holiday schedule notice (2026-11-05), weekends remain closed on SSE"
)
CN_HOLIDAY_RANGES = {
    2026: [
        ("01-01", "01-03"),
        ("02-15", "02-23"),
        ("04-04", "04-06"),
        ("05-01", "05-05"),
        ("06-19", "06-21"),
        ("09-25", "09-27"),
        ("10-01", "10-07"),
    ],
    2027: [
        ("01-01", "01-03"),
        ("02-05", "02-13"),
        ("04-03", "04-05"),
        ("05-01", "05-05"),
        ("06-09", "06-09"),
        ("09-15", "09-15"),
        ("10-01", "10-07"),
    ],
}


def _is_cn_holiday(day: dt.date) -> bool:
    if day.year not in CN_HOLIDAY_RANGES:
        raise ValueError("CN holiday evidence unavailable for year %s" % day.year)
    mmdd = day.strftime("%m-%d")
    return any(start <= mmdd <= end for start, end in CN_HOLIDAY_RANGES[day.year])


def latest_completed_cn_session(at):
    if at.tzinfo is None:
        raise ValueError("session timestamp requires timezone")
    local = at.astimezone(ZoneInfo("Asia/Shanghai"))
    day = local.date()
    for _ in range(20):
        holiday = _is_cn_holiday(day)
        ready = dt.datetime.combine(day, dt.time(15, 15), local.tzinfo)
        if day.weekday() < 5 and not holiday and local >= ready:
            return day.isoformat()
        day -= dt.timedelta(days=1)
    raise ValueError("no verified completed CN session")


def calendar_coverage_status(at: dt.datetime, market: str, warn_days: int = 45) -> dict:
    """Report how close the static holiday calendar is to expiring."""
    if at.tzinfo is None:
        raise ValueError("session timestamp requires timezone")
    us = market == "US"
    zone = "America/New_York" if us else "Asia/Shanghai"
    today = at.astimezone(ZoneInfo(zone)).date()
    table = HOLIDAYS if us else CN_HOLIDAY_RANGES
    max_year = max(table)
    expires_on = dt.date(max_year, 12, 31)
    days_remaining = (expires_on - today).days
    warning = None
    if days_remaining <= warn_days:
        warning = (
            "%s交易日历覆盖至%s（剩余%d天），请及时更新下年度交易所休市安排"
            % (market, expires_on.isoformat(), days_remaining)
        )
    return {
        "market": market,
        "calendar_version": VERSION if us else CN_VERSION,
        "max_covered_year": max_year,
        "expires_on": expires_on.isoformat(),
        "days_remaining": days_remaining,
        "warning": warning,
    }


def trading_days_behind(
    trade_date: dt.date, reference_at: dt.datetime, market: str
) -> Optional[int]:
    """Count completed trading sessions strictly after trade_date up to reference_at.

    Returns None when the calendar lacks holiday evidence for the span (e.g.
    historical research backtests in earlier years).
    """
    if reference_at.tzinfo is None:
        raise ValueError("session timestamp requires timezone")
    us = market == "US"
    try:
        latest_iso = (
            latest_completed_us_session(reference_at)
            if us
            else latest_completed_cn_session(reference_at)
        )
    except ValueError:
        return None
    latest_day = dt.date.fromisoformat(latest_iso)
    if trade_date >= latest_day:
        return 0
    # Bound iteration to avoid huge scans on ancient stale data.
    if (latest_day - trade_date).days > 400:
        return 250
    is_holiday = _is_us_holiday if us else _is_cn_holiday
    count = 0
    cursor = trade_date + dt.timedelta(days=1)
    while cursor <= latest_day:
        try:
            holiday = is_holiday(cursor)
        except ValueError:
            return None
        if cursor.weekday() < 5 and not holiday:
            count += 1
        cursor += dt.timedelta(days=1)
    return count


def session_context(at, market):
    """Explain holidays/unfinished sessions separately from missing provider data."""
    if at.tzinfo is None:
        raise ValueError("session timestamp requires timezone")
    us = market == "US"
    zone = "America/New_York" if us else "Asia/Shanghai"
    local = at.astimezone(ZoneInfo(zone))
    latest = latest_completed_us_session(at) if us else latest_completed_cn_session(at)
    day = local.date()
    holiday = _is_us_holiday(day) if us else _is_cn_holiday(day)
    close_hour = (13 if day.isoformat() in EARLY_CLOSE else 16) if us else 15
    close = dt.datetime.combine(day, dt.time(close_hour), local.tzinfo)
    state = (
        "non_trading_day"
        if day.weekday() >= 5 or holiday
        else "session_not_closed"
        if local < close
        else "publication_buffer"
        if local < close + dt.timedelta(minutes=15)
        else "session_completed"
    )
    label = {
        "non_trading_day": "当地休市，使用最近已完成收盘",
        "session_not_closed": "当地交易尚未收盘，使用前收盘",
        "publication_buffer": "收盘后数据发布缓冲期，使用前收盘",
        "session_completed": "当地交易已收盘",
    }[state]
    return {
        "state": state,
        "label": label,
        "timezone": zone,
        "local_time": local.isoformat(),
        "required_trade_date": latest,
        "calendar_version": VERSION if us else CN_VERSION,
    }
