import unittest
from app.services.company_information.builder import merge_duplicate_notices

BODY = ['□ 모집대상 : 푸드테크 기반 제품 및 서비스 개발 분야 유망 청년 창업자',
        '신청조건 (공통) 1) 공고일 기준 19~39세 대표자 2) 제품·서비스를 보유한 창업기업',
        '□ 제출서류 : 지원신청서, 공간활용계획서, 개인정보이용동의서, 발표자료, 사업자등록증']


def rows(document, texts):
    return [dict(id=f'{document}{i}', document_id=document, document=document, text=t) for i, t in enumerate(texts)]


class NoticeDedupTests(unittest.TestCase):
    def test_same_notice_in_two_formats_is_read_once_keeping_unique_paragraphs(self):
        pdf = rows('pdf', BODY + ['지원신청서 양식: 대표자 경력사항, 팀 구성'])
        # The .hwpx copy: same text with different spacing and table bars, plus one paragraph of its own.
        hwpx = rows('hwpx', [t.replace(' ', '  ').replace(':', ' | ') for t in BODY] + ['공간활용계획서: 조리공간 사용 계획'])
        kept = merge_duplicate_notices(pdf + hwpx)
        self.assertEqual([r['id'] for r in kept], ['pdf0', 'pdf1', 'pdf2', 'pdf3', 'hwpx3'])

    def test_unrelated_attachments_sharing_a_sentence_stay_whole(self):
        notice = rows('notice', BODY)
        manual = rows('manual', [BODY[2], '로그인 후 회원가입 화면에서 기업정보를 입력합니다.',
                                 '상품 이미지는 600x600 픽셀 이상으로 등록합니다.', '비밀번호는 10자리 이상으로 설정합니다.'])
        self.assertEqual(len(merge_duplicate_notices(notice + manual)), 7)


if __name__ == '__main__':
    unittest.main()
