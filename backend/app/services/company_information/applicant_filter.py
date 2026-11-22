"""Exclude notice passages that are not about the applicant before any search or verification.

Two narrow questions instead of one wide one (measured with scripts/eval_screening.py, "v3"):
1. Who provides this information: the notice, the applicant, or a procedure?
2. Only for what (1) would exclude: is this passage about the applicant itself?
An item is excluded only when both say no. A failed judgment keeps the item, because
dropping a real requirement costs more than verifying an extra one.
"""
import os

BATCH = 4  # the batch size the prompts were measured with
PROVIDERS = ['notice', 'applicant', 'procedure']


def enabled():
    return os.getenv('COMPANY_INFORMATION_APPLICANT_FILTER', 'true').strip().lower() not in ('0', 'false', 'no', 'off')


def _object(fields):
    return {'type': 'object', 'required': list(fields), 'additionalProperties': False, 'properties': fields}


def provider_schema(ids):
    return _object({'judgments': {'type': 'array', 'minItems': len(ids), 'maxItems': len(ids), 'items': _object({
        'id': {'type': 'string', 'enum': ids},
        'provider': {'type': 'string', 'enum': PROVIDERS},
        'question': {'type': 'string', 'maxLength': 300},
        'answerable_from_notice': {'type': 'boolean'},
        'reason': {'type': 'string', 'maxLength': 200}})}})


def check_schema(ids):
    return _object({'judgments': {'type': 'array', 'minItems': len(ids), 'maxItems': len(ids), 'items': _object({
        'id': {'type': 'string', 'enum': ids},
        'about_applicant': {'type': 'boolean'},
        'reason': {'type': 'string', 'maxLength': 150}})}})


def _judgments(answer, ids):
    found = {}
    for judgment in answer['judgments']:
        if judgment['id'] in found:
            raise ValueError('Duplicate applicant-filter judgment')
        found[judgment['id']] = judgment
    if set(found) != set(ids):
        raise ValueError('Applicant filter must judge every item exactly once')
    return found


def judge(batch, generate):
    """batch: [(id, quote)] -> {id: {'keep', 'provider', 'reason', 'checked'}}."""
    ids = [i for i, _ in batch]
    items = {'items': [{'id': i, 'source_quote': q} for i, q in batch]}
    first = _judgments(generate('applicant_filter', items, provider_schema(ids)), ids)
    result = {}
    excluded = [(i, q) for i, q in batch if first[i]['provider'] != 'applicant']
    second = {}
    if excluded:
        excluded_ids = [i for i, _ in excluded]
        second = _judgments(generate('applicant_check', {'items': [{'id': i, 'source_quote': q} for i, q in excluded]},
                                     check_schema(excluded_ids)), excluded_ids)
    for i in ids:
        judgment = first[i]
        if judgment['provider'] == 'applicant':
            result[i] = {'keep': True, 'provider': 'applicant', 'reason': judgment['reason'], 'checked': False}
        else:
            check = second[i]
            result[i] = {'keep': bool(check['about_applicant']), 'provider': judgment['provider'],
                         'reason': check['reason'] or judgment['reason'], 'checked': True}
    return result


def filter_requirements(requirements, generate, reviews=None):
    """Annotate each requirement with 'applicant_filter'; nothing is removed here."""
    annotated = [dict(item) for item in requirements]
    for start in range(0, len(annotated), BATCH):
        indexes = list(range(start, min(start + BATCH, len(annotated))))
        batch = [(f'R{i}', annotated[i].get('requirement_quote') or annotated[i].get('title', '')) for i in indexes]
        try:
            verdicts = judge(batch, generate)
        except ValueError as error:
            # Malformed model answers keep the items; transport errors propagate like other stages.
            if reviews is not None:
                reviews.append({'reason': 'applicant_filter_failed', 'error': str(error)[:300],
                                'titles': [annotated[i].get('title', '') for i in indexes]})
            for i in indexes:
                annotated[i]['applicant_filter'] = {'keep': True, 'provider': 'unjudged', 'reason': '', 'checked': False}
            continue
        for i in indexes:
            annotated[i]['applicant_filter'] = verdicts[f'R{i}']
    return annotated


def excluded(requirement):
    verdict = requirement.get('applicant_filter')
    return bool(verdict) and verdict.get('keep') is False
