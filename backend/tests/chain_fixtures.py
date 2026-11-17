"""Model answers for the chain (statement writing) and critic agent stages in tests."""
CHAIN_STAGES = ('draft_statements', 'repair_statements', 'critique_statements')


def chain_answer(stage, payload, accept=True, faithful=True, text='회사 원문에 따른 요약 문장'):
    if stage in ('draft_statements', 'repair_statements'):
        written = text if stage == 'draft_statements' else text + ' (수정)'
        return {'statements': [{'requirement_id': r['id'],
                                'sentences': [{'text': written, 'evidence_ids': [r['evidence'][0]['id']]}] if r['evidence'] else []}
                               for r in payload['requirements']]}
    return {'reviews': [{'requirement_id': r['id'], 'evidence': [{'evidence_id': e['id'], 'answers': accept} for e in r['evidence']],
                         'faithful': faithful, 'reason': 'fixture', 'correction': '' if faithful else '수치를 원문대로'}
                        for r in payload['requirements']]}
