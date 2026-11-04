"""Stable Bizinfo file identity, independent of temporary download credentials."""

from urllib.parse import parse_qs, urlsplit


def attachment_identity(url):
    parts = urlsplit(url or "")
    query = parse_qs(parts.query, keep_blank_values=True)
    if (
        parts.hostname in {"bizinfo.go.kr", "www.bizinfo.go.kr"}
        and parts.path == "/cmm/fms/getImageFile.do"
        and len(query.get("atchFileId", [])) == 1
        and len(query.get("fileSn", [])) == 1
        and query["atchFileId"][0]
        and query["fileSn"][0]
    ):
        return ("bizinfo", query["atchFileId"][0], query["fileSn"][0], parts.fragment)
    # Unknown sources retain their complete URL: their parameters may identify files.
    return ("url", url or "")
