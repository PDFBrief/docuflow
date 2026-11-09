import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
from app.main import app


class NoticeRefreshTests(unittest.TestCase):
    def test_refresh_defers_downloads_until_after_response(self):
        from fastapi import BackgroundTasks, Response
        from app.routers.notices import refresh_notices

        tasks = BackgroundTasks()
        response = Response()
        with patch("app.services.notice_collection.collect_notices_async") as collector:
            result = refresh_notices(response, tasks)
            self.assertEqual(result, {"status": "accepted"})
            collector.assert_not_called()
            self.assertEqual(len(tasks.tasks), 1)
            self.assertEqual(tasks.tasks[0].kwargs, {"download_files": True})
            import asyncio

            asyncio.run(tasks())
            collector.assert_awaited_once_with(download_files=True)

    def test_refresh_returns_accepted_and_disables_caching(self):
        with patch(
            "app.services.notice_collection.collect_notices_async",
            return_value={"status": "completed"},
        ) as collector:
            response = TestClient(app).post("/api/notices/refresh")
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.json()["status"], "accepted")
            self.assertEqual(response.headers["cache-control"], "no-store")
            collector.assert_awaited_once_with(download_files=True)

    def test_already_running_collection_is_accepted(self):
        with patch(
            "app.services.notice_collection.collect_notices_async",
            return_value={"status": "skipped", "reason": "already_running"},
        ):
            self.assertEqual(
                TestClient(app).post("/api/notices/refresh").status_code, 202
            )

    def test_cross_origin_is_rejected(self):
        with patch("app.services.notice_collection.collect_notices_async") as collector:
            self.assertEqual(
                TestClient(app)
                .post(
                    "/api/notices/refresh",
                    headers={"Origin": "https://untrusted.example"},
                )
                .status_code,
                403,
            )
            collector.assert_not_called()


class ForceRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_bypasses_recent_upstream_cache(self):
        import os, time, httpx
        from unittest.mock import AsyncMock
        from app.services import notices

        response = httpx.Response(
            200,
            request=httpx.Request("GET", "https://www.bizinfo.go.kr/test"),
            json={"jsonArray": [{"pblancId": "fresh", "totCnt": 1}]},
        )
        client = AsyncMock()
        client.get.return_value = response
        with patch.dict(os.environ, {"BIZINFO_API_KEY": "test-key"}), patch.dict(
            notices._cache,
            {
                "time": time.monotonic(),
                "rows": [{"pblancId": "stale"}],
                "total": 1,
                "fetchedAt": "old",
            },
            clear=True,
        ), patch.object(notices.httpx, "AsyncClient") as factory:
            factory.return_value.__aenter__.return_value = client
            result = await notices.fetch_notice_snapshot(force=True)
            self.assertEqual(result["rows"][0]["pblancId"], "fresh")
            client.get.assert_awaited_once()
