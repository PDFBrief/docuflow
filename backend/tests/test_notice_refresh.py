import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
from app.main import app

class NoticeRefreshTests(unittest.TestCase):
    def test_refresh_calls_collector_and_returns_committed_result(self):
        with patch('app.services.notice_collection.collect_notices', return_value={'status':'completed','notices':25,'downloaded':0,'failed':0}) as collector:
            response=TestClient(app).post('/api/notices/refresh')
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.json()['notices'],25)
            self.assertEqual(response.headers['cache-control'],'no-store')
            collector.assert_called_once_with(download_files=False)
    def test_upstream_failure_is_an_error(self):
        with patch('app.services.notice_collection.collect_notices', return_value={'status':'failed','error':'공고 수집 실패'}):
            response=TestClient(app).post('/api/notices/refresh')
            self.assertEqual(response.status_code,502)
    def test_concurrent_collection_is_not_started_twice(self):
        with patch('app.services.notice_collection.collect_notices', return_value={'status':'skipped','reason':'already_running'}):
            self.assertEqual(TestClient(app).post('/api/notices/refresh').status_code,409)
    def test_cross_origin_is_rejected(self):
        with patch('app.services.notice_collection.collect_notices') as collector:
            self.assertEqual(TestClient(app).post('/api/notices/refresh',headers={'Origin':'https://untrusted.example'}).status_code,403)
            collector.assert_not_called()


class ForceRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_bypasses_recent_upstream_cache(self):
        import os, time, httpx
        from unittest.mock import AsyncMock
        from app.services import notices
        response=httpx.Response(200,request=httpx.Request('GET','https://www.bizinfo.go.kr/test'),
            json={'jsonArray':[{'pblancId':'fresh','totCnt':1}]})
        client=AsyncMock()
        client.get.return_value=response
        with patch.dict(os.environ,{'BIZINFO_API_KEY':'test-key'}), patch.dict(notices._cache,
            {'time':time.monotonic(),'rows':[{'pblancId':'stale'}],'total':1,'fetchedAt':'old'},clear=True), \
            patch.object(notices.httpx,'AsyncClient') as factory:
            factory.return_value.__aenter__.return_value=client
            result=await notices.fetch_notice_snapshot(force=True)
            self.assertEqual(result['rows'][0]['pblancId'],'fresh')
            client.get.assert_awaited_once()
