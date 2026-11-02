import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from app.main import app
from app.services import announcement_search as search


def snapshot():
    return dict(
        rows=[
            dict(
                pblancId=id,
                pblancNm=title,
                reqstBeginEndDe="상시 접수",
                hashtags="서울,중소기업",
            )
            for id, title in [
                ("a", "공장 자동화"),
                ("b", "스마트 제조"),
                ("c", "수출 지원"),
            ]
        ],
        total=3,
        fetchedAt="",
    )


class AnnouncementSearchTests(unittest.TestCase):
    def test_partial_place_name_is_found_without_embedding(self):
        data = snapshot()
        data["rows"][0]["pblancNm"] = "강진군 신중년 희망 일자리 지원사업"
        with patch(
            "app.routers.notices.load_notices", new=AsyncMock(return_value=data)
        ), patch("app.routers.notices.search_announcements", return_value=[]):
            response = TestClient(app).get("/api/notices?q=강진")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["id"] for item in response.json()["items"]], ["a"])

    def test_literal_matches_precede_semantic_matches_and_duplicates_are_removed(self):
        with patch(
            "app.routers.notices.load_notices", new=AsyncMock(return_value=snapshot())
        ), patch("app.routers.notices.search_announcements", return_value=["b", "a"]):
            response = TestClient(app).get("/api/notices?q=자동화&pageSize=1")
            second = TestClient(app).get("/api/notices?q=자동화&pageSize=1&page=2")
        self.assertEqual(response.json()["total"], 2)
        self.assertEqual(response.json()["items"][0]["id"], "a")
        self.assertEqual(second.json()["items"][0]["id"], "b")

    def test_literal_search_survives_unavailable_model(self):
        with patch(
            "app.routers.notices.load_notices", new=AsyncMock(return_value=snapshot())
        ), patch(
            "app.routers.notices.search_announcements",
            side_effect=HTTPException(503, "모델 없음"),
        ):
            response = TestClient(app).get("/api/notices?q=자동화")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["id"] for item in response.json()["items"]], ["a"])

    def test_no_similar_announcements_returns_empty_success(self):
        with patch(
            "app.routers.notices.load_notices", new=AsyncMock(return_value=snapshot())
        ), patch("app.routers.notices.search_announcements", return_value=[]):
            response = TestClient(app).get("/api/notices?q=무관한검색어")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total"], 0)
        self.assertEqual(response.json()["items"], [])

    def test_semantic_results_do_not_require_literal_match_and_paginate_after_ranking(
        self,
    ):
        with patch(
            "app.routers.notices.load_notices", new=AsyncMock(return_value=snapshot())
        ), patch(
            "app.routers.notices.search_announcements", return_value=["b", "a"]
        ) as rank:
            response = TestClient(app).get(
                "/api/notices", params={"q": "생산 효율화", "pageSize": 1}
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total"], 2)
        self.assertEqual(response.json()["items"][0]["id"], "b")
        rank.assert_called_once_with("생산 효율화")

    def test_filters_still_apply_and_blank_query_does_not_run_model(self):
        with patch(
            "app.routers.notices.load_notices", new=AsyncMock(return_value=snapshot())
        ), patch(
            "app.routers.notices.search_announcements", return_value=["b", "a"]
        ) as rank:
            client = TestClient(app)
            self.assertEqual(
                client.get(
                    "/api/notices", params={"q": "자동화", "region": "부산"}
                ).json()["total"],
                0,
            )
            rank.reset_mock()
            self.assertEqual(
                client.get("/api/notices", params={"q": "  "}).json()["total"], 3
            )
            rank.assert_not_called()

    def test_missing_vectors_returns_visible_text_only_state(self):
        with patch(
            "app.routers.notices.load_notices", new=AsyncMock(return_value=snapshot())
        ), patch(
            "app.routers.notices.search_announcements",
            side_effect=HTTPException(503, "검색용 공고 벡터가 없습니다."),
        ):
            response = TestClient(app).get("/api/notices?q=생산효율화")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["searchMode"], "text_only")
            self.assertEqual(response.json()["items"], [])

    def test_cpu_search_waits_before_returning_busy_error(self):
        with patch.object(search, "_inference_lock") as lock:
            lock.acquire.return_value = False
            with self.assertRaises(HTTPException) as error:
                search.search_announcements("자동화")
            self.assertEqual(error.exception.status_code, 503)
            lock.acquire.assert_called_once_with(timeout=30)
            lock.release.assert_not_called()
