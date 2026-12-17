"""Offline tests of candidate truncation. All inputs are public synthetic cases."""
import json
from dataclasses import replace
from pathlib import Path

from oms_rag.answer import answer
from oms_rag.evaluation import compare, DEFAULT_CASES
from oms_rag.knowledge import search
from oms_rag.planner import decide
from oms_rag.hybrid import rrf

ROOT = Path(__file__).resolve().parents[2]


class FixedCards:
    """Supply exactly the specified candidate prefix to the normal rule pipeline."""

    def __init__(self, cards):
        self.cards = cards

    def hybrid_search(self, db, text):
        return self.cards


def gate_conditions(card_ids: list[str], ranking: list[str]) -> dict[str, list[str]]:
    ordered = sorted(card_ids)
    ranked = set(ranking)
    if ranked.difference(ordered) or len(ranked) != len(ranking):
        raise ValueError('Ranking must contain unique known cards.')
    return {'all-id': ordered, 'all-rrf': ranking + [c for c in ordered if c not in ranked]}


def gate_row(suite: str, case: dict, condition: str, result: dict) -> dict:
    expected = case['expect']
    return dict(suite=suite, case=case['id'], condition=condition, expected=expected['status'],
                observed=result['status'], intent=result.get('intent', ''),
                match=int(not compare(result, expected)))


def replay(db, vectors, benchmark, inventory, save):
    cards = vectors.cards
    statuses = [dict(question=q['id'], target=q['topic'],
                     status=decide(q['question'], list(cards.values())).status)
                for q in benchmark]
    assert len(statuses) == 40 and all(s['status'] == 'unsupported' for s in statuses)
    save('benchmark_rules', statuses)
    examples = []
    for rec in inventory:
        if rec['example'] not in ('ZH-W1', 'EN-W1', 'EN-long', 'EN-alt2'):
            continue
        target = 'inventory.warehouse'
        ranking = rec['ranking'].split()
        control = answer(db, rec['prompt'], 'demo', 'rules',
                         topic_vectors=FixedCards([cards[target]]))
        if control['status'] == 'answered':
            assert list(control['parameters']) == ['DEMO-01', '1']
        else:
            assert not {'tsql', 'parameters', 'rows'} & control.keys()
        examples.append(dict(example=rec['example'], method=rec['method'],
                             control_sku=control.get('parameters', ['', ''])[0],
                             control_warehouse=control.get('parameters', ['', ''])[1],
                             rank=ranking.index(target)+1 if target in ranking else '',
                             observed=rec['status'], units=rec['units'],
                             control=control['status'],
                             control_units=control.get('rows', [{}])[0].get('available_qty')))
    save('w1_control', examples)

    rows = []
    controls = []
    gate_cases = []
    suite = []
    for name in ('barcode', 'deposit', 'grouped-inventory', 'payment', 'sales', 'warehouse', 'website'):
        source = ROOT / 'eval' / f'step09-{name}.json'
        suite.extend((name, case) for case in json.loads(source.read_text(encoding='utf-8-sig')))
    previous = {c['question'] for c in json.loads(DEFAULT_CASES.read_text(encoding='utf-8-sig'))}
    seen = {}
    for name, case in suite:
        q = case['question']
        if q in seen:
            assert seen[q]['id'] == 'DEP-01' and case['id'] == 'PAY-17'
            assert seen[q]['expect'] == case['expect']
            continue
        seen[q] = case
        label = case.get('topic', '')
        lexical = [doc.id for doc in search(db, q, kind='topic', limit=5)]
        dense = vectors.search(q)
        fused = rrf(lexical, dense)
        gate_cases.append((name, case, fused))
        for method, ranking in [('bm25', lexical), ('e5', dense), ('rrf', fused)]:
            rank = ranking.index(label)+1 if label in ranking else ''
            for k in range(1, 6):
                prefix = ranking[:k]
                result = answer(db, q, 'demo', 'rules',
                                topic_vectors=FixedCards([cards[c] for c in prefix]))
                assert result['retrieved'] == prefix
                expected = case['expect']
                if method == 'rrf' and k == 5 and expected['status'] == 'answered':
                    # Intervene after retrieval. Changing the indexed text would change the ranks.
                    masked = [replace(cards[c], body='[withheld]') for c in prefix]
                    replayed = answer(db, q, 'demo', 'rules', topic_vectors=FixedCards(masked))
                    assert replayed['definition'] == '[withheld]' != result['definition']
                    assert replayed['retrieved'] == result['retrieved'] == prefix
                    keys = ('intent', 'tsql', 'parameters', 'rows')
                    identical = {field: int(replayed[field] == result[field]) for field in keys}
                    assert all(identical.values()) and not compare(replayed, expected)
                    controls.append(dict(suite=name, case=case['id'], target=label, **identical))
                rows.append(dict(suite=name, case=case['id'], method=method, k=k,
                                 expected=expected['status'], target=label, rank=rank,
                                 observed=result['status'], intent=result.get('intent', ''),
                                 match=int(not compare(result, expected))))
    assert len(suite) == 113 and len(rows) == 112 * 3 * 5
    print('Step09', len(suite), len(seen), 'shared prompts with acceptance', len(set(seen) & previous))
    save('rule_prefixes', rows)
    assert len(controls) == 50
    save('body_control', controls)

    assert len(cards) == 18 and len(gate_cases) == 112
    gates = []
    for name, case, ranking in gate_cases:
        for condition, ids in gate_conditions(list(cards), ranking).items():
            result = answer(db, case['question'], 'demo', 'rules',
                            topic_vectors=FixedCards([cards[c] for c in ids]))
            assert result['retrieved'] == ids
            gates.append(gate_row(name, case, condition, result))
    assert len(gates) == 224
    save('gate_control', gates)
