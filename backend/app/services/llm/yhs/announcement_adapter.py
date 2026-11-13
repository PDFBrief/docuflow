"""
지원사업 공고 조회 어댑터

역할:
1. 기존 공고 검색 서비스와 Tool 연결
2. 공고 검색 함수 호출
3. 공고 상세조회 함수 호출
4. 결과 형식 검증

기존 공고 검색 로직을 중복 구현하지 않기 위한 모듈.

주의:
    실제 공고 DB 조회 및 권한 검사는
    주입받은 기존 서비스 함수가 담당한다.
"""

from typing import Any, Awaitable, Callable


# 공고 검색 함수 타입.
#
# 인자:
#   owner_id: 사용자 ID
#   query: 공고 검색어
#   limit: 반환할 결과 수
#
# 반환:
#   공고 정보 목록
SearchAnnouncementCallback = Callable[
    [str, str, int],
    Awaitable[list[dict[str, Any]]],
]


# 공고 상세조회 함수 타입.
#
# 인자:
#   owner_id: 사용자 ID
#   announcement_id: 공고 ID
#
# 반환:
#   공고 상세정보 또는 None
GetAnnouncementCallback = Callable[
    [str, str],
    Awaitable[dict[str, Any] | None],
]


class CallbackAnnouncementGateway:
    """
    기존 공고 서비스와 Tool을 연결하는 클래스.

    Args:
        search_callback:
            기존 공고 검색 서비스 함수

        get_callback:
            기존 공고 상세조회 서비스 함수

    사용 목적:
        기존 공고 검색 로직을 변경하지 않고
        에이전트 Tool에서도 재사용할 수 있게 한다.
    """

    def __init__(
        self,
        search_callback: SearchAnnouncementCallback,
        get_callback: GetAnnouncementCallback,
    ):
        self.search_callback = search_callback
        self.get_callback = get_callback

    async def search(
        self,
        owner_id: str,
        query: str,
        limit: int,
    ) -> list[dict]:
        """
        지원사업 공고 검색.

        기존 공고 검색 함수를 실행하고
        결과가 목록인지 검증한다.
        """

        # 1. 기존 검색 서비스 실행.
        results = await self.search_callback(
            owner_id,
            query,
            limit,
        )

        # 2. 반환값 형식 검증.
        if not isinstance(results, list):
            raise ValueError(
                "공고 검색 결과는 list 형식이어야 합니다."
            )

        if not all(
            isinstance(item, dict)
            for item in results
        ):
            raise ValueError(
                "공고 검색 결과의 각 항목은 dict여야 합니다."
            )

        # 3. 최대 limit개만 반환.
        return results[:limit]

    async def get(
        self,
        owner_id: str,
        announcement_id: str,
    ) -> dict | None:
        """
        지원사업 공고 상세조회.

        기존 공고 상세조회 서비스를 실행한다.
        """

        # 1. 기존 서비스 호출.
        announcement = await self.get_callback(
            owner_id,
            announcement_id,
        )

        # 2. 공고가 없거나 접근 불가능한 경우.
        if announcement is None:
            return None

        # 3. 반환값 형식 검증.
        if not isinstance(announcement, dict):
            raise ValueError(
                "공고 상세정보는 dict 형식이어야 합니다."
            )

        # 4. 조회 결과 반환.
        return announcement
