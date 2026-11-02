import asyncio
import os
import time
import unittest
from datetime import date
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from app.main import app
from app.services import notices as service

TODAY = date(2026, 10, 27)


def row(id="one", period="20261001 ~ 20261030", **kwargs):
    return {
        "pblancId": id,
        "pblancNm": "테스트 공고",
        "reqstBeginEndDe": period,
        "pldirSportRealmLclasCodeNm": "수출",
        "hashtags": "대구,중소기업",
        "trgetNm": "중소기업 및 소상공인",
        **kwargs,
    }


class NormalizationTests(unittest.TestCase):
    def test_periods_and_boundaries(self):
        for period, expected, days in [
            ("20261001 ~ 20261027", "closing", 0),
            ("2026-10-01 ~ 2026-11-03", "closing", 7),
            ("2026.10.01 ~ 2026.11.04", "open", 8),
            ("20261028 ~ 20261130", "upcoming", 34),
            ("20261001 ~ 20261026", "closed", -1),
            ("예산 소진시까지", "unknown", None),
            ("", "unknown", None),
            ("20260230 ~ 20261201", "unknown", None),
            ("20261201 ~ 20261001", "unknown", None),
        ]:
            with self.subTest(period=period):
                notice = service.normalize_notice(row(period=period), TODAY)
                self.assertEqual((notice.status, notice.dDay), (expected, days))

    def test_files_deduplicate_by_url_preserving_distinct_same_named_files(self):
        self.assertEqual(
            len(
                service.normalize_files(
                    {
                        "fileNm": "공고.pdf",
                        "printFileNm": "공고.pdf",
                        "flpthNm": "/a",
                        "printFlpthNm": "/b",
                    }
                )
            ),
            2,
        )
        self.assertEqual(
            len(
                service.normalize_files(
                    {
                        "fileNm": "공고.pdf",
                        "printFileNm": "본문.pdf",
                        "flpthNm": "/a",
                        "printFlpthNm": "/a",
                    }
                )
            ),
            1,
        )
        files = service.normalize_files(
            {
                "fileNm": "양식.HWPX",
                "flpthNm": "/download?id=1",
                "printFileNm": "공고.pdf",
                "printFlpthNm": "/download?id=2",
            }
        )
        self.assertEqual([f.ext for f in files], ["hwpx", "pdf"])
        self.assertTrue(all(f.ocrStatus == "pending" for f in files))
        self.assertEqual(service.normalize_files({}), [])

    def test_plain_text_and_unsafe_links(self):
        n = service.normalize_notice(
            row(pblancNm="<b>공고</b> &amp; 안내", pblancUrl="javascript:alert(1)"),
            TODAY,
        )
        self.assertEqual(n.title, "공고 & 안내")
        self.assertEqual(n.url, "")

    def test_detail_fields_and_paragraphs_are_preserved(self):
        notice = service.normalize_notice(
            row(
                excInsttNm="수행기관",
                refrncNm="문의 041-123-4567",
                reqstMthPapersCn="이메일 접수\r\n※ 서명 후 제출",
                rceptEngnHmpgUrl="https://example.org/apply",
                bsnsSumryCn="<p>사업 목적</p><p>지원 내용<br>두 번째 줄</p><script>unsafe()</script>",
            ),
            TODAY,
        )
        self.assertEqual(notice.executingAgency, "수행기관")
        self.assertEqual(notice.contact, "문의 041-123-4567")
        self.assertEqual(notice.applicationMethod, "이메일 접수\n※ 서명 후 제출")
        self.assertEqual(notice.applicationUrl, "https://example.org/apply")
        self.assertEqual(notice.overview, "사업 목적\n지원 내용\n두 번째 줄")
        self.assertNotIn("<", notice.overview)

    def test_status_or_and_default_closed_exclusion(self):
        items = [
            service.normalize_notice(row(str(i), p), TODAY)
            for i, p in enumerate(
                [
                    "20261001 ~ 20261030",
                    "20261001 ~ 20261130",
                    "20261001 ~ 20261020",
                    "상시 접수",
                ]
            )
        ]
        self.assertEqual(len(service.filter_notices(items)), 3)
        self.assertEqual(len(service.filter_notices(items, statuses=["open"])), 2)
        self.assertEqual(len(service.filter_notices(items, statuses=["closing"])), 1)
        self.assertEqual(len(service.filter_notices(items, statuses=["closed"])), 1)

    def test_combined_filter_semantics(self):
        n = service.normalize_notice(row(fileNm="첨부.hwpx", flpthNm="/a"), TODAY)
        self.assertEqual(
            service.filter_notices(
                [n],
                region="대구",
                categories=["수출"],
                targets=["중소기업"],
                file_types=["hwp"],
            ),
            [n],
        )
        self.assertEqual(service.filter_notices([n], explorer="첨부"), [n])
        self.assertEqual(service.filter_notices([n], ocr_done=True), [])
        self.assertEqual(service.filter_notices([n], region="서울"), [])
        self.assertEqual(service.filter_notices([n], file_types=["pdf"]), [])

    def test_routes_pagination_and_validation(self):
        snapshot = {
            "rows": [row(str(i), period="상시 접수") for i in range(23)],
            "total": 23,
            "fetchedAt": "2026-10-27T10:00:00+09:00",
        }
        with patch(
            "app.routers.notices.load_notices", new=AsyncMock(return_value=snapshot)
        ):
            client = TestClient(app)
            result = client.get("/api/notices?page=2&pageSize=20").json()
            self.assertEqual((result["total"], len(result["items"])), (23, 3))
            self.assertEqual(client.get("/api/notices?page=0").status_code, 422)
            self.assertEqual(client.get("/api/notices?sort=invalid").status_code, 422)


class CacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_cached_requests_do_not_refetch(self):
        cached = {
            "time": time.monotonic(),
            "rows": [row()],
            "total": 1,
            "fetchedAt": "now",
        }
        with patch.dict(os.environ, {"BIZINFO_API_KEY": "test-key"}), patch.dict(
            service._cache, cached, clear=True
        ), patch.object(service.httpx, "AsyncClient") as network:
            first, second = await asyncio.gather(
                service.fetch_notice_snapshot(), service.fetch_notice_snapshot()
            )
            self.assertEqual(first["rows"], second["rows"])
            network.assert_not_called()

    async def test_missing_key_is_sanitized(self):
        with patch.dict(os.environ, {"BIZINFO_API_KEY": ""}):
            with self.assertRaises(Exception) as context:
                await service.fetch_notice_snapshot()
            self.assertEqual(context.exception.status_code, 503)


if __name__ == "__main__":
    unittest.main()
