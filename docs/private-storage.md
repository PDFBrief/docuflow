# 개인 준비 목록과 업로드 저장

준비 목록과 사용자 업로드는 로그인 계정에 저장되며 새로고침·재로그인 시 복원됩니다. 기존 preparations, folders, documents, document_versions, processing_jobs 테이블을 사용하므로 추가 마이그레이션은 필요하지 않습니다.

## 저장 관계

- preparations: owner_id + announcement_id로 사용자가 담은 공고를 식별합니다. 같은 공고를 여러 번 담아도 한 행만 유지합니다.
- folders: 사용자 루트 아래 공고 폴더를 만들고, 폴더 업로드의 상대 경로에 따라 하위 폴더를 만듭니다.
- documents: source_type=user_upload, owner_id, preparation_id, folder_id, 상대 경로와 파일명. 개인 업로드의 announcement_id는 NULL이며 preparations를 통해 공고에 연결됩니다.
- document_versions: 원본 파일의 해시·크기·MIME·저장 경로와 버전. 동일 경로·동일 내용 재전송은 중복 저장하지 않으며, 내용이 바뀌면 새 버전을 만듭니다.
- backend/storage/users/<owner UUID>/<document UUID>/<version UUID>: 원본 바이너리 저장. PostgreSQL에는 파일 정보·원본 경로를 저장합니다.

다른 공고나 다른 사용자가 같은 파일을 올려도 별도 소유 문서로 관리합니다. 준비 공간별 PostgreSQL 트랜잭션 잠금으로 동시 담기·업로드·삭제의 순서를 보장합니다. 파일 저장 후 DB 커밋이 실패하면 새로 만든 원본을 제거합니다.

## API

모든 API는 서버 세션으로 로그인 사용자를 확인하며 캐시하지 않습니다. 변경 요청에는 Origin 검사를 적용합니다.

| API | 동작 |
|---|---|
| GET /api/preparations | 현재 사용자의 준비 공고와 업로드 파일 조회 |
| PUT /api/preparations/{announcement_id} | 공고 담기, 이미 있으면 같은 준비 공간 반환 |
| POST /api/preparations/{announcement_id}/documents | multipart file, relative_path로 실제 원본 업로드 |
| GET /api/preparations/{preparation_id}/files/{document_id} | 소유 사용자만 원본 다운로드 |
| DELETE /api/preparations/{preparation_id}/files/{document_id} | 소유 사용자만 삭제 표시, 이후 조회·다운로드에서 제외 |

업로드는 파일 선택, 드래그, 폴더 선택 및 사이드바의 공고별 업로드 버튼에 연결되어 있습니다. 업로드만 요청해도 해당 사용자·공고의 준비 공간을 보장합니다. 개인 문서는 공개 공고 다운로드 API에서 반환하지 않습니다.

## 파일 처리

기본 파일당 최대 크기는 50MB이며 backend/.env의 USER_UPLOAD_MAX_MB로 조정합니다. ZIP/PDF/PNG/JPG/JPEG/HWP/HWPX/DOCX/XLSX/PPTX를 지원합니다. 빈 파일·지원하지 않는 확장자·잘못된 상대 경로를 거부합니다. 파일명은 실제 저장 경로로 사용하지 않습니다.

ZIP은 현재 원본 파일로 보관합니다. ZIP 해제는 아직 연결 전입니다. 폴더 업로드는 폴더의 상대 경로를 보존합니다.

업로드 커밋과 함께 processing_jobs에 extract/document-v1 작업을 중복 없이 등록합니다. 실제 추출·OCR·분류·임베딩 워커는 아직 연결 전이며 자동 분류 완료로 표시하지 않습니다. 삭제 시 대기 중인 작업을 취소하고 실행 중 작업에는 취소 요청을 남깁니다. 수동 분류 시작 버튼은 없습니다.

삭제는 DB의 deleted_at을 기록하는 방식입니다. 기존 원본과 이전 버전은 보관하며 별도의 물리 삭제/보관 정책은 아직 구현하지 않았습니다. AWS 배포 시 DB와 함께 원본 저장소도 영속적으로 보관해야 합니다.

## 프론트 동기화

useWorkspace가 로그인 직후 준비 목록·파일을 조회합니다. 성공한 서버 응답만 화면에 반영하고 사용자 변경 시 요청과 화면 상태를 정리합니다. 조회 도중 저장·업로드·삭제가 끝나 이전 스냅샷이 낡아졌다면 다시 조회합니다. 공고별 업로드 대상은 요청 시작 시 고정되므로 화면을 전환해도 다른 공고에 파일이 들어가지 않습니다. 파일 원본은 파일 목록에서 이름을 눌러 내려받습니다.

## 검증

PostgreSQL 통합 검사는 담기 중복 방지·소유권 격리·실제 파일 바이트·폴더 경로·중복 업로드·버전·삭제·잘못된 파일·크기 제한·실패 시 원본 정리를 포함합니다. 전체 42개 검사가 통과했습니다. 실제 로그인한 브라우저로도 파일·폴더 업로드, 새로고침과 재로그인 복원, 원본 다운로드, 버전 갱신, 삭제 유지, 다른 계정 접근 차단을 확인했습니다. 검증용 계정과 원본은 해당 ID로만 정리했습니다.
