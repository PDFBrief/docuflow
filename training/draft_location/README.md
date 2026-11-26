# 신청서 초안 작성 모델 학습

운영 코드의 `location_generation` 요청과 `LocationDraft` 응답으로 Qwen3 4B Instruct를 QLoRA 학습합니다. 입력에는 이미 판정한 작성 위치와 회사 자료에서 선별한 인용문이 들어갑니다. 모델은 해당 위치에 넣을 값과 근거를 반환합니다. 학습 결과는 LoRA 어댑터입니다.

## JSONL 준비

한 줄이 작성 위치 하나입니다. 아래는 가상 예시입니다.

```json
{"id":"sample-001","template_group":"form-family-a","split":"train","input":{"target":{"target_id":"table-1-cell-4","location_kind":"table_cell","original_text":"Tel: "},"field_meaning":"대표자 전화번호","rules":[],"evidence":[{"evidence_id":"e1:0","source_quote":"대표자 Tel: 010-0000-2601"},{"evidence_id":"e2:0","source_quote":"실무담당자 Tel: 010-0000-3910"}]},"answer":{"target_id":"table-1-cell-4","content":"Tel: 010-0000-2601","evidence":[{"evidence_id":"e1:0","source_quote":"대표자 Tel: 010-0000-2601"}],"missing_information":[]}}
```

실제 데이터는 운영 요청의 `target`, `rules`, 인용문을 그대로 저장하고 정답을 대조해 교정합니다. 근거가 부족한 사례에는 `content: ""`, `evidence: []`와 확인이 필요한 정보 목록을 둡니다. 같은 양식과 개정본은 같은 `template_group`으로 묶으세요. 처음 보는 양식 평가를 위해 양식군 단위로 `train`, `validation`, `test`를 지정합니다. 학습 중에는 validation 손실을 기록하며 test는 독립 평가용으로 보관합니다.

## Colab GPU에서 실행

저장소 루트에서 실행하세요. 데이터 경로는 실제 JSONL 위치로 바꾸세요.

```bash
pip install -r training/company_requirements/requirements-colab.txt
python training/draft_location/train.py check --data draft_annotations.jsonl
```

Hugging Face에서 사용할 모델 리비전을 한 번 조회해 고정합니다.

```bash
draft_revision=$(python -c "from huggingface_hub import HfApi; print(HfApi().model_info('Qwen/Qwen3-4B-Instruct-2507').sha)")
python training/draft_location/train.py train --data draft_annotations.jsonl \
  --revision "$draft_revision" --output draft-location-run-001
```

완료하면 `draft-location-run-001/adapter/`에 가중치와 토크나이저, `training.json`에 모델 리비전과 학습 기록이 저장됩니다. 신청서에 실제로 삽입되는지는 별도의 원본 문서 반영 테스트에서 확인해야 합니다.
