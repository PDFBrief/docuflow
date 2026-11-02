import asyncio
import html
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import PurePosixPath
from urllib.parse import unquote, urljoin, urlsplit
import httpx
from fastapi import HTTPException
from app.schemas.notices import Notice, NoticeFile

KST = timezone(timedelta(hours=9))
API_URL = "https://www.bizinfo.go.kr/uss/rss/bizinfoApi.do"
REGIONS = [
    "서울",
    "부산",
    "대구",
    "인천",
    "전남광주",
    "대전",
    "울산",
    "세종",
    "경기",
    "강원",
    "충북",
    "충남",
    "전북",
    "경북",
    "경남",
    "제주",
]
ALIASES = {
    "전남광주": ["전남", "광주", "전라남도", "광주광역시"],
    "충북": ["충청북도"],
    "충남": ["충청남도"],
    "전북": ["전라북도", "전북특별자치도"],
    "경북": ["경상북도"],
    "경남": ["경상남도"],
}
_cache: dict = {}
_lock = asyncio.Lock()


def plain(value):
    return re.sub(
        r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", str(value or "")))
    ).strip()


def multiline_plain(value):
    # Keep paragraph/line boundaries without rendering provider HTML in the browser.
    source = re.sub(
        r"<(script|style)\b[^>]*>.*?</\1\s*>", "", str(value or ""), flags=re.I | re.S
    )
    source = re.sub(
        r"<\s*br\s*/?\s*>|</\s*(?:p|div|li|tr|h[1-6])\s*>", "\n", source, flags=re.I
    )
    lines = [plain(line) for line in source.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def safe_url(value):
    if not value:
        return ""
    url = urljoin("https://www.bizinfo.go.kr", str(value).strip())
    return url if urlsplit(url).scheme in ("http", "https") else ""


def parse_date(value):
    match = re.fullmatch(r"\s*(\d{4})[-./]?(\d{2})[-./]?(\d{2})\s*", value)
    if match:
        try:
            return date(*map(int, match.groups()))
        except ValueError:
            pass
    return None


def parse_period(value):
    parts = re.split(r"\s*[~～]\s*", value)
    if len(parts) != 2:
        return None, None
    start, end = parse_date(parts[0]), parse_date(parts[1])
    return (start, end) if start and end and start <= end else (None, None)


def status_for(start, end, today):
    if not start or not end:
        return "unknown", None
    days = (end - today).days
    if days < 0:
        return "closed", days
    if start > today:
        return "upcoming", days
    return ("closing" if days <= 7 else "open"), days


def normalize_files(raw):
    files, names, urls = [], set(), set()
    for nk, uk in (("fileNm", "flpthNm"), ("printFileNm", "printFlpthNm")):
        # Bizinfo concatenates multiple attachment names and URLs with @.
        raw_url = str(raw.get(uk) or "").strip()
        links = re.split(r"@(?=https?://|/)", raw_url) if raw_url else [""]
        raw_name = plain(raw.get(nk))
        file_names = raw_name.split("@") if len(links) > 1 else [raw_name]
        for index, link in enumerate(links):
            name = (
                file_names[index].strip()
                if index < len(file_names)
                else "첨부파일 " + str(index + 1)
            )
            url = safe_url(link)
            if not name:
                continue
            normalized_name, normalized_url = unquote(name).casefold(), unquote(url)
            if (url and normalized_url in urls) or (
                not url and normalized_name in names
            ):
                continue
            names.add(normalized_name)
            if url:
                urls.add(normalized_url)
            files.append(
                NoticeFile(
                    name=name,
                    ext=PurePosixPath(name).suffix.lstrip(".").lower() or "file",
                    downloadUrl=url,
                )
            )
    return files


def normalize_notice(raw, today=None):
    today = today or datetime.now(KST).date()
    period = plain(raw.get("reqstBeginEndDe") or raw.get("reqstDt"))
    start, end = parse_period(period)
    status, days = status_for(start, end, today)
    tags = plain(raw.get("hashTags") or raw.get("hashtags"))
    regions = [r for r in REGIONS if any(a in tags for a in [r, *ALIASES.get(r, [])])]
    if "전국" in tags:
        regions = ["전국"]
    try:
        views = max(0, int(str(raw.get("inqireCo") or 0).replace(",", "")))
    except ValueError:
        views = 0
    notice = Notice(
        id=plain(raw.get("pblancId") or raw.get("seq")),
        title=plain(raw.get("pblancNm") or raw.get("title")),
        agency=plain(raw.get("jrsdInsttNm") or raw.get("author")),
        executingAgency=plain(raw.get("excInsttNm")),
        applicationMethod=multiline_plain(raw.get("reqstMthPapersCn")),
        contact=multiline_plain(raw.get("refrncNm")),
        applicationUrl=safe_url(raw.get("rceptEngnHmpgUrl")),
        overview=multiline_plain(raw.get("bsnsSumryCn") or raw.get("description")),
        updatedAt=plain(raw.get("updtPnttm")),
        category=plain(raw.get("pldirSportRealmLclasCodeNm") or raw.get("lcategory"))
        or "기타",
        regions=regions or ["지역 미정"],
        target=plain(raw.get("trgetNm")),
        applyStart=start.isoformat() if start else None,
        applyEnd=end.isoformat() if end else None,
        applicationPeriod=period or "상시/미정",
        status=status,
        dDay=days,
        views=views,
        createdAt=plain(raw.get("creatPnttm")),
        url=safe_url(raw.get("pblancUrl") or raw.get("link")),
        description=plain(raw.get("bsnsSumryCn") or raw.get("description")),
        keywords=tags,
        files=normalize_files(raw),
    )
    if "_storedFiles" in raw:
        notice.files = [NoticeFile.model_validate(f) for f in raw["_storedFiles"]]
    return notice


async def load_notices():
    from starlette.concurrency import run_in_threadpool
    from app.services.notice_store import read_notice_snapshot

    return await run_in_threadpool(read_notice_snapshot)


def unpack(data):
    payload = data.get("jsonArray", data) if isinstance(data, dict) else data
    if isinstance(payload, dict):
        if "item" not in payload and "items" not in payload:
            raise ValueError("invalid payload")
        payload = payload.get("item", payload.get("items"))
    if payload is None:
        return []
    if not isinstance(payload, list):
        payload = [payload]
    if any(
        not isinstance(row, dict) or not (row.get("pblancId") or row.get("seq"))
        for row in payload
    ):
        raise ValueError("invalid item")
    return payload


async def fetch_notice_snapshot(*, force=False, limit=None):
    key = os.getenv("BIZINFO_API_KEY", "").strip()
    if not key or key == "your_api_key":
        raise HTTPException(
            503,
            "기업마당 인증키가 설정되지 않았습니다. 백엔드의 BIZINFO_API_KEY를 설정해 주세요.",
        )
    async with _lock:
        if (
            not force
            and limit is None
            and _cache
            and time.monotonic() - _cache["time"] < 300
        ):
            return _cache
        # Bounded upstream collection; the UI explicitly shows this search scope.
        limit = max(
            1,
            min(
                (
                    limit
                    if limit is not None
                    else int(os.getenv("BIZINFO_NOTICE_LIMIT", "500"))
                ),
                10000,
            ),
        )
        async with httpx.AsyncClient(timeout=25, follow_redirects=True) as client:

            async def fetch(page):
                response = await client.get(
                    API_URL,
                    params={
                        "crtfcKey": key,
                        "dataType": "json",
                        "searchCnt": 0,
                        "pageUnit": 100,
                        "pageIndex": page,
                    },
                )
                response.raise_for_status()
                return unpack(response.json())

            try:
                first = await fetch(1)
                total = int(first[0].get("totCnt", len(first))) if first else 0
                count = min(total, limit)
                pages = await asyncio.gather(
                    *(fetch(p) for p in range(2, (count + 99) // 100 + 1))
                )
                rows = {
                    str(r.get("pblancId") or r.get("seq")): r
                    for group in [first, *pages]
                    for r in group
                }
            except (httpx.HTTPError, ValueError, TypeError, KeyError):
                # Never leak exception URLs, which contain the credential.
                raise HTTPException(
                    502,
                    "기업마당 공고를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요.",
                ) from None
        _cache.update(
            time=time.monotonic(),
            rows=list(rows.values())[:limit],
            total=total,
            fetchedAt=datetime.now(KST).isoformat(),
        )
        return _cache


def matches_notice_text(notice, query):
    return (
        query.casefold()
        in " ".join(
            [
                notice.title,
                notice.agency,
                notice.executingAgency,
                notice.keywords,
                notice.description,
                notice.target,
                *notice.regions,
            ]
        ).casefold()
    )


def filter_notices(
    items,
    *,
    q="",
    explorer="",
    region="",
    categories=(),
    statuses=(),
    targets=(),
    file_types=(),
    ocr_done=False,
    sort="deadline"
):
    result = []
    for n in items:
        if q and not matches_notice_text(n, q):
            continue
        if (
            explorer
            and explorer.casefold()
            not in " ".join([n.title, *[f.name for f in n.files]]).casefold()
        ):
            continue
        if region and region not in n.regions:
            continue
        if categories and n.category not in categories:
            continue
        if statuses:
            if n.status not in statuses and not (
                n.status == "closing" and "open" in statuses
            ):
                continue
        elif n.status == "closed":
            continue
        if targets and not any(t in n.target for t in targets):
            continue
        if file_types or ocr_done:
            if not any(
                (
                    not file_types
                    or any(
                        f.ext in (["hwp", "hwpx"] if t == "hwp" else [t])
                        for t in file_types
                    )
                )
                and (not ocr_done or f.ocrStatus == "done")
                for f in n.files
            ):
                continue
        result.append(n)
    if sort == "views":
        result.sort(key=lambda n: n.views, reverse=True)
    elif sort == "latest":
        result.sort(key=lambda n: n.createdAt, reverse=True)
    else:
        result.sort(
            key=lambda n: (
                {"closing": 0, "open": 0, "upcoming": 1, "unknown": 2, "closed": 3}[
                    n.status
                ],
                abs(n.dDay) if n.dDay is not None else 10**9,
                n.id,
            )
        )
    return result
