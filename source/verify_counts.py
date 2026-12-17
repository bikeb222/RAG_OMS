"""Check the portable evidence with the Python standard library. No OMS access."""
import csv
import json
import random
import re
from collections import Counter
from datetime import date
from fractions import Fraction
from math import comb, isclose, sqrt
from pathlib import Path

base = Path(__file__).resolve().parent
data = base / 'data' if (base / 'data').is_dir() else base.parent / 'data'


def rows(name):
    with (data / (name + '.csv')).open(encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def check_retrieval_extras(ranks, local):
    extras = rows('retrieval_extras')
    assert len(extras) == 6
    def interval(hits, n, z=1.96):
        center = hits + z*z / 2
        margin = z * sqrt(hits * (n - hits) / n + z*z / 4)
        return [(center + sign * margin) / (n + z*z) for sign in (-1, 1)]

    for index, cards, mrrs in [('local', 18, (0.6508, 0.6975, 0.7425)),
                               ('archive', 11, (0.5958, 0.8187, 0.8292))]:
        for method, mrr in zip(('bm25', 'vector', 'rrf'), mrrs):
            r, = [s for s in extras if (s['index'], s['method']) == (index, method)]
            sample = [int(s['rank'] or 6) for s in ranks if (s['index'], s['method']) == (index, method)]
            n = len(sample)
            assert n == int(r['n']) == 40 and int(r['cards']) == cards
            for k in (1, 5):
                hits = sum(rank <= k for rank in sample)
                assert int(r[f'top{k}']) == hits and isclose(float(r[f'chance_top{k}']), k / cards)
                lo, hi = interval(hits, n)
                assert isclose(float(r[f'top{k}_lo']), lo)
                if k == 1:
                    assert isclose(float(r['top1_hi']), hi)
            assert isclose(float(r['mrr5']), sum(1 / rank for rank in sample if rank <= 5) / n)
            assert round(float(r['mrr5']), 4) == mrr
            if (index, method) == ('local', 'rrf'):
                assert [round(float(r[k]), 4) for k in ('top1_lo', 'top1_hi', 'top5_lo')] == [
                    0.3983, 0.6929, 0.9124]
    assert [sum(m == 'rrf' and rank <= k for (m, q), rank in local.items())
            for k in range(1, 6)] == [22, 34, 37, 39, 40]
    sensitivity = rows('fusion_sensitivity')
    assert len(sensitivity) == 15
    for k, top2 in [('0.5', 36), ('1', 35), ('2', 35), ('5', 34), ('10', 34), ('20', 34), ('60', 34)]:
        for tie in ('id', 'best_rank'):
            r, = [s for s in sensitivity if (s['k'], s['tiebreak']) == (k, tie)]
            top1 = 23 if (k, tie) == ('2', 'id') else 22
            assert [int(r[f'top{i}']) for i in (1, 2, 5)] == [top1, top2, 40]
    union, = [r for r in sensitivity if r['k'] == 'union']
    assert int(union['top1']) == len({q for (m, q), k in local.items() if m != 'rrf' and k == 1}) == 32
    assert not any(union[k] for k in ('tiebreak', 'top2', 'top5'))


def check_ablation():
    observations = rows('ablation')
    summary = rows('ablation_summary')
    fields = 'case condition rep target_in_default target_rank_default planner outcome strict witness_scope model_calls'
    assert len(observations) == 42 * 8 and len(summary) == 19
    assert all(list(r) == fields.split() and re.fullmatch('[a-f0-9]{8}', r['case']) for r in observations)
    columns = 'metric condition reference planner n count value lo hi wins losses p'.split()
    assert all(list(r) == columns for r in summary)
    conditions = ('default', 'top1', 'drop', 'only')
    keys = {(r['case'], r['condition'], r['rep']) for r in observations}
    cases = {r['case'] for r in observations}
    assert len(cases) == 42 and keys == {(i, c, k) for i in cases for c in conditions for k in ('1', '2')}
    ranks = {}
    scores = {}
    for r in observations:
        i, rank = r['case'], r['target_rank_default']
        assert rank in ('', '1', '2', '3', '4', '5')
        ranks.setdefault(i, rank)
        assert ranks[i] == rank
        assert r['target_in_default'] == str(int(bool(rank)))
        assert r['planner'] in ('rules', 'catalog', 'natural', 'chatgpt', 'model', '')
        assert r['outcome'] in ('match', 'no_answer', 'wrong_rows', 'wrong_order', 'wrong_fields',
                                'wrong_values', 'wrong_status')
        assert r['witness_scope'] in ('captured_sql', 'reply', 'live_catalog', 'no_saved_plan',
                                      'different_compilation', 'timeout')
        assert r['model_calls'].isdigit() and r['strict'] in ('0', '1')
        assert r['strict'] == '0' or r['outcome'] == 'match'
        scores[i, r['condition'], r['rep']] = (int(r['outcome'] == 'match'), int(r['strict']))
    assert Counter(ranks.values()) == {'1': 25, '2': 3, '3': 7, '4': 1, '5': 2, '': 4}
    eligible = sorted(i for i in cases if ranks[i])
    assert len(eligible) == 38
    assert sum(int(r['model_calls']) for r in observations) == 735
    assert Counter(r['witness_scope'] for r in observations) == {'captured_sql': 328, 'reply': 8}
    assert Counter(r['planner'] for r in observations) == {'catalog': 308, 'natural': 28}
    assert all(int(r['model_calls']) > 0 for r in observations if r['case'] in eligible)

    def item(metric, condition, reference='', planner=''):
        row, = [r for r in summary if (r['metric'], r['condition'], r['reference'], r['planner']) ==
                (metric, condition, reference, planner)]
        return row

    contrasts = [('default', 'drop'), ('top1', 'default'), ('only', 'default')]
    # Observed difference and percentile endpoints in units of 1/76, then exact sign p.
    observed = {
        'ordinary': [(6, 0, 13, 0.1796875), (-1, -5, 3, 1), (0, -4, 4, 1)],
        'strict': [(7, 1, 13, 0.0703125), (0, -5, 5, 1), (0, -4, 4, 1)]}
    for column, endpoint in enumerate(('ordinary', 'strict')):
        for (left, right), (difference, lo, hi, p) in zip(contrasts, observed[endpoint], strict=True):
            result = item(endpoint, left, right)
            for field, value in [('value', difference/76), ('lo', lo/76), ('hi', hi/76), ('p', p)]:
                assert isclose(float(result[field]), value)
            assert not result['count']
            # Keep both rounds together. The integer difference is in half-points.
            delta = [sum(scores[i, left, k][column] - scores[i, right, k][column] for k in ('1', '2'))
                     for i in eligible]
            wins, losses = sum(d > 0 for d in delta), sum(d < 0 for d in delta)
            assert [int(result[k]) for k in ('n', 'wins', 'losses')] == [38, wins, losses]
            assert isclose(float(result['value']), sum(delta) / 76)
            n = wins + losses
            tail = sum(comb(n, k) for k in range(n + 1) if abs(2*k - n) >= abs(wins - losses))
            assert isclose(float(result['p']), tail / 2**n)
            rng = random.Random(2026)
            samples = sorted(sum(rng.choices(delta, k=38)) / 76 for _ in range(10_000))
            for key, percentile in [('lo', 0.025), ('hi', 0.975)]:
                position = (len(samples) - 1) * percentile
                j = int(position)
                interpolated = samples[j] + (samples[j+1] - samples[j]) * (position-j)
                assert isclose(float(result[key]), interpolated, abs_tol=1e-12)

    def proportion(r, count, n):
        assert (int(r['count']), int(r['n'])) == (count, n)
        assert isclose(float(r['value']), count / n)
        assert not any(r[k] for k in ('lo', 'hi', 'wins', 'losses', 'p'))

    # Ordinary and strict matches in the paired subset, then in the full cohort, and repeat flips.
    counts = [(72, 66, 80, 72, 4), (71, 66, 79, 70, 3), (66, 59, 74, 65, 6), (72, 66, 80, 70, 4)]
    for c, expected in zip(conditions, counts, strict=True):
        arm = [r for r in observations if r['condition'] == c]
        totals = [sum(scores[i, c, k][col] for i in group for k in ('1', '2'))
                  for group in (eligible, cases) for col in (0, 1)]
        discordant = sum(scores[i, c, '1'][0] != scores[i, c, '2'][0] for i in cases)
        assert (*totals, discordant) == expected
        proportion(item('repeat_disagreement', c), discordant, 42)
        # Both fixed table plans and model-selected tables can report planner=catalog.
        fixed = sum(r['planner'] == 'catalog' and r['model_calls'] == '0' for r in arm)
        assert fixed == 2 and sum(int(r['model_calls']) > 0 for r in arm) == 82
        proportion(item('planner', c, planner='rules'), fixed, 84)
        proportion(item('planner', c, planner='model'), 84 - fixed, 84)
    matches = [r for r in observations if r['condition'] == 'default' and r['outcome'] == 'match']
    covered = sum(r['witness_scope'] == 'captured_sql' for r in matches)
    assert covered == len(matches) == 80
    proportion(item('witness', 'default'), covered, len(matches))

    # Values as printed in Section 5.3, its table, the abstract, Sections 5.4, 6.1 and 6.2 and the conclusion.
    # The summary stores default minus drop; the text reports removing the target, so the sign flips.
    def points(value):
        return round(100 * float(value), 1)

    removed = [item(metric, 'default', 'drop') for metric in ('ordinary', 'strict')]
    assert [[-points(r[k]) for k in ('value', 'hi', 'lo')] for r in removed] == [[-7.9, -17.1, 0.0], [-9.2, -17.1, -1.3]]
    assert round(50 * (float(removed[0]['hi']) - float(removed[0]['lo']))) == 9
    assert [(r['losses'], r['wins'], f"{float(r['p']):.3f}") for r in removed] == [('2', '7', '0.180'), ('1', '7', '0.070')]
    printed = {('ordinary', 'top1'): [-1.3, -6.6, 3.9, '2', '3'], ('strict', 'top1'): [0.0, -6.6, 6.6, '3', '3'],
               ('ordinary', 'only'): [0.0, -5.3, 5.3, '2', '2'], ('strict', 'only'): [0.0, -5.3, 5.3, '2', '2']}
    for (metric, condition), expected in printed.items():
        r = item(metric, condition, 'default')
        assert [points(r[k]) for k in ('value', 'lo', 'hi')] + [r['wins'], r['losses']] == expected
        assert f"{float(r['p']):.3f}" == '1.000'
    assert sum(ranks[i] == '1' for i in eligible) == 25 and sum(ranks[i] not in ('', '1') for i in cases) == 13
    fixed_cases = {r['case'] for r in observations if r['model_calls'] == '0'}
    assert len(fixed_cases) == 1 and not fixed_cases & set(eligible)
    assert sum(r['model_calls'] == '0' for r in observations) == 8
    assert sum(r['strict'] == '0' for r in matches) == 8
    assert points(item('repeat_disagreement', 'default')['value']) == 9.5
    # Section 6.2: strict verdicts that differed between the two default rounds.
    assert sum(scores[i, 'default', '1'][1] != scores[i, 'default', '2'][1] for i in cases) == 4


def check_examples(local):
    # These traces are additional diagnostics, outside the frozen question set.
    def fusion(bm, dense):
        totals = Counter()
        for ordering in (bm, dense):
            for rank, name in enumerate(ordering, 1):
                totals[name] += Fraction(1, 60 + rank)
        return sorted(totals, key=lambda name: (-totals[name], name))[:5], totals

    trace = rows('w1_ranking')
    bm, dense = [[r['card'] for r in sorted(trace, key=lambda row: int(row[field]))]
                 for field in ('bm25', 'e5')]
    order, scores = fusion(bm, dense)
    assert len(set(order)) == len(trace) == 5
    assert order[3] == bm[2] == dense[4] == 'inventory.warehouse'
    for i, r in enumerate(trace, 1):
        assert int(r['fused']) == i and order[i-1] == r['card']
        assert scores[r['card']] == Fraction(r['exact_score'])
        assert r['score'] == f"{float(scores[r['card']]):.6f}"
    for method, expected in [('bm25',bm),('rrf',order)]:
        assert expected == [r['added_card'] for r in rows('w1_replay') if r['method']==method]
    demo = {(r['example'], r['method']): r for r in rows('inventory_prompts')}
    expected = {'ZH-ask': 'clarify','ZH-W1':12,'ZH-detail':16,'ZH-all':25,
                'EN-ask':'unsupported','EN-W1':12,'EN-long':12,'EN-detail':16,'EN-all':25,
                **{f'EN-alt{i}':'unsupported' for i in range(1,7)}}
    assert len(demo) == 2 * len(expected)
    assert demo['ZH-W1','bm25']['ranking'].split() == bm
    assert demo['ZH-W1','rrf']['ranking'].split() == order
    assert [r['score'] for r in trace] == ['0.032266','0.032258','0.032018','0.031258','0.031010']
    for label,value in expected.items():
        for method in ('bm25','rrf'):
            r = demo[label,method]
            result = float(r['units']) if r['status']=='answered' else r['status']
            assert result == ('unsupported' if (label,method)==('EN-W1','rrf') else value)
    short, long = rows('english_w1')
    assert long['prompt'] == 'Available stock for SKU DEMO-01 in warehouse W1'
    assert short['prompt'] == long['prompt'].replace('warehouse ', '')
    for label, en in [('EN-W1', short), ('EN-long', long)]:
        en_bm, en_dense = en['bm25'].split(), en['e5'].split()
        en_order, _ = fusion(en_bm, en_dense)
        assert en['prompt'] == demo[label,'bm25']['prompt'] == demo[label,'rrf']['prompt']
        assert en_order == en['fused'].split() == demo[label,'rrf']['ranking'].split()
        assert en_bm == demo[label,'bm25']['ranking'].split()
        assert en_bm[2] == 'inventory.warehouse' and en_bm[2] not in en_dense
        if label == 'EN-long':
            assert en_order[3] == en_bm[2]
        else:
            assert en_bm[2] not in en_order
    sale, = rows('sales_illustration')
    first,second = sale['bm25'].split(),sale['vector'].split()
    ranking,scores = fusion(first,second)
    assert sale['target']==first[0]==second[0]==ranking[0]
    assert ranking==sale['fused'].split() and Fraction(sale['target_score'])==scores[ranking[0]]==Fraction(2,61)
    p,q = rows('followup_plans')
    assert all(p[key]==q[key] for key in ('product','invoice_date','unit','groups','metric'))
    assert p['groups']=='customer product unit' and p['metric']=='sum invoiced_qty'
    assert not p['customers'] and q['customers']=='C1 C2'

    audit = {r['question']:r for r in rows('fusion_audit')}
    contrast = rows('opposite_scopes')
    assert len(contrast)==4 and {r['question'] for r in contrast}=={'ALL-09','DET-09'}
    for r in contrast:
        src=audit[r['question']]
        bm,dense=src['bm25'].split(),src['vector'].split()
        order,scores=fusion(bm,dense)
        card=r['card']
        assert (card==src['target'])==(r['role']=='target')
        assert (int(r['bm25']),int(r['e5']),int(r['fused'])) == ((3,1,2) if r['role']=='target' else (1,2,1))
        assert int(r['fused'])==order.index(card)+1
        assert (int(r['bm25']),int(r['e5']))==(bm.index(card)+1,dense.index(card)+1)
        assert Fraction(r['exact_score'])==scores[card] and r['score']==f"{float(scores[card]):.6f}"
        assert r['score']==('0.032266' if r['role']=='target' else '0.032522')
    seen=set()
    for r in rows('question_styles'):
        ids=set(r['questions'].split())
        assert len(ids)==int(r['n']) and not seen & ids
        band={'direct':(1,2),'paraphrase':(3,4,5,6),'field':(7,8),'distractor':(9,10)}[r['style']]
        assert ids == {f'{t}-{i:02}' for t in ('ALL','DET','PO','RC') for i in band}
        seen.update(ids)
        for method in ('bm25','vector','rrf'):
            assert sum(local[method,i]==1 for i in ids)==int(r[method+'_first'])
        assert sum(local['rrf',i]==2 for i in ids)==int(r['rrf_second'])
        assert sum(local['rrf',i]<=5 for i in ids)==int(r['rrf_top5'])
        if r['style']=='distractor':
            assert (len(ids), int(r['rrf_first']), int(r['rrf_second']))==(8,2,6)
    assert seen==set(audit)


def check_figures(local):
    figures = json.loads((data / 'figure_data.json').read_text(encoding='utf8'))
    columns = {r['type']: r['count'] for r in figures['column_types']}
    assert figures['catalog_date'] == '2026-11-29' and sum(columns.values()) == 16520
    assert columns['char'] + columns['decimal'] == 10916
    matrix = figures['tuning_matrix']
    cells = [n for row in matrix.values() for n in row.values()]
    assert (len(cells), cells.count(0), sum(cells)) == (141, 16, 130)
    domains = {d: sum(row.values()) for d, row in matrix.items()}
    kinds = Counter()
    for row in matrix.values():
        kinds.update(row)
    for axis, totals, size in [('domain', domains, 12), ('kind', kinds, 13)]:
        reported = {r['category']: int(r['questions']) for r in rows('tuning_coverage') if r['axis']==axis}
        assert len(reported) == size and reported == totals
    sale, = rows('sales_illustration')
    for field, method in [('bm25','bm25'), ('cosine','vector')]:
        scores = {card: r[field] for card, r in figures['sales_scores'].items() if r[field] is not None}
        assert sorted(scores, key=scores.get, reverse=True) == sale[method].split()
    for method, hits in [('bm25',[21,28,32,32,33]), ('vector',[22,28,34,36,38]), ('rrf',[22,34,37,39,40])]:
        assert [sum(rank <= k for (m, q), rank in local.items() if m == method) for k in range(1,6)] == hits
    tune, = [r for r in rows('scores') if r['pool']=='tune100' and r['phase']=='after']
    assert tuple(int(tune[k]) for k in ('total','correct','strict_correct')) == (100,95,84)
    assert [(r['arm'],float(r['p50']),float(r['p95'])) for r in rows('web') if r['group']=='review'] == [
        ('off',5.14,18.06), ('checks',6.67,21.95), ('full',14.13,38.94)]


def check_rule_suite():
    trace = rows('rule_prefixes')
    assert len(trace) == len({(r['suite'], r['case'], r['method'], r['k']) for r in trace}) == 1680
    assert len({(r['suite'], r['case']) for r in trace}) == 112
    gates = rows('gate_control')
    assert len(gates) == 224
    cases = {(r['suite'], r['case'], r['expected']) for r in trace}
    for condition in ('all-id', 'all-rrf'):
        arm = [r for r in gates if r['condition'] == condition]
        assert len(arm) == 112 and {(r['suite'], r['case'], r['expected']) for r in arm} == cases
        assert Counter(r['expected'] for r in arm if r['match'] == '1') == {
            'answered': 50, 'clarify': 29, 'unsupported': 33}
    for method, expected_counts in [('bm25', [42,45,50,50,50]), ('e5', [42,45,45,47,48]),
                                    ('rrf', [44,45,45,48,50])]:
        for k, count in enumerate(expected_counts, 1):
            arm = [r for r in trace if r['method'] == method and int(r['k']) == k]
            assert Counter(r['expected'] for r in arm) == {'answered':50,'clarify':29,'unsupported':33}
            assert sum(int(r['match']) for r in arm) == count + 62
            for r in arm:
                if r['expected'] == 'answered':
                    present = int(r['rank'] or 6) <= k
                    assert present == (r['match'] == '1') == (r['observed'] == 'answered')
                    assert present or r['observed'] == 'unsupported'
                else:
                    assert r['observed'] == r['expected'] and r['match'] == '1'
            if (method, k) == ('rrf', 1):
                assert sum(r['match']=='0' and r['suite']=='warehouse' for r in arm) == 5
    status = rows('benchmark_rules')
    assert len(status)==40 and all(r['status']=='unsupported' for r in status)
    assert sum(r['expected']=='answered' and r['match']=='1' for r in trace)==696
    assert {r['question'] for r in status} == {r['question'] for r in rows('fusion_audit')}
    controls = rows('body_control')
    assert len(controls) == 50
    assert {(r['suite'],r['case'],r['target']) for r in controls} == {
        (r['suite'],r['case'],r['target']) for r in trace
        if r['expected']=='answered' and r['method']=='rrf' and r['k']=='5'}
    assert all(r[k]=='1' for r in controls for k in ('intent','tsql','parameters','rows'))
    labels = Counter(r['target'] for r in controls)
    assert labels == {'inventory.warehouse':15,'catalog.barcode':11,'finance.deposit':8,
                      'finance.payment':6,'sales.orders':5,'website.identity':5}
    assert len({r['target'] for r in status})==4 and labels.keys().isdisjoint(r['target'] for r in status)
    demo = {(r['example'],r['method']): r for r in rows('inventory_prompts')}
    control = rows('w1_control')
    expected_ranks = {'ZH-W1':('3','4'), 'EN-long':('3','4'), 'EN-W1':('3',''), 'EN-alt2':('2','4')}
    assert len(control) == 8
    assert {(r['example'],r['method']) for r in control} == {(e,m) for e in expected_ranks for m in ('bm25','rrf')}
    for r in control:
        example = r['example']
        sample = demo[example, r['method']]
        ranking = sample['ranking'].split()
        target = 'inventory.warehouse'
        assert r['rank'] == (str(ranking.index(target)+1) if target in ranking else '')
        assert r['rank'] == expected_ranks[example][r['method']=='rrf']
        assert (r['observed'], r['units']) == (sample['status'], sample['units'])
        if example == 'EN-alt2':
            assert r['control']=='unsupported' and not r['control_units']
            assert not r['control_sku'] and not r['control_warehouse']
        else:
            assert r['control']=='answered' and float(r['control_units'])==12
            assert (r['control_sku'],r['control_warehouse']) == ('DEMO-01','1')


def check_scoring(summaries):
    scope = rows('witness_scope')
    assert len(scope) == 4
    assert [(int(r['matches']),int(r['status_label_matches']),int(r['schema_matches']),
             int(r['all_failures']),int(r['excluded'])) for r in scope] == [
             (43,6,2,7,3), (45,6,4,7,5), (45,4,3,12,8), (51,4,4,11,7)]
    for r in scope:
        s = summaries[r['pool'],r['phase']]
        assert r['unverified']=='0' and r['compared']==r['skipped']=='NR'
        assert r['matches']==s['correct'] and r['all_failures']==s['witness_fail']
        assert int(r['excluded']) == int(s['correct']) - int(s['strict_correct'])
    for phase, values in [('before',(114,88,77,250)),('after',(114,96,84,256))]:
        s = [summaries[p,phase] for p in ('holdout','paraphrases')]
        assert tuple(sum(int(r[k]) for r in s) for k in
                     ('total','correct','strict_correct','model_calls')) == values
    from fixture_replay import isolate_date, load_replay, load_spec
    assert [{k:str(v) for k,v in r.items()} for r in isolate_date(load_spec())] == rows('date_control')
    observed = load_replay()
    assert [{k:str(v) for k,v in r.items()} for r in observed] == rows('fixture_counts')
    assert [list(r.values()) for r in observed] == [
        ['empty',0,0,0,0,0,0,0], ['mixed',2,2,0,2,1,1,1], ['edges',2,2,0,2,1,1,1]]
    for row, field in zip(rows('diagnostic'), ['ref_a','lines']):
        assert row['live']=='0'
        for result in observed[1:]:
            assert int(row[result['fixture']]) == result[field]


def check_paired_tests():
    tests = rows('paired_tests')
    changes = rows('changes')
    assert len(tests)==6 and len(changes)==4
    for endpoint, key, expected in [('strict','strict_case_outcomes',[(4,4),(9,2),(13,6)]),
                                    ('ordinary','case_outcomes',[(5,3),(7,1),(12,4)])]:
        for pool, counts in zip(('holdout','paraphrases','combined'),expected):
            t, = [r for r in tests if (r['pool'],r['criterion'])==(pool,endpoint)]
            selected = [r for r in changes if r['criterion']==key and pool in (r['pool'],'combined')]
            both,g,l,neither = [sum(int(r[k]) for r in selected)
                                for k in ('both_pass','gained','lost','both_fail')]
            n,d = both+g+l+neither, g+l
            assert (g,l) == counts
            assert [int(t[k]) for k in ('n','before','after','gained','lost','discordant')] == [
                n,both+l,both+g,g,l,d]
            assert (t['discordant_pct'],t['delta_pp']) == (f'{100*d/n:.1f}',f'{100*(g-l)/n:.1f}')
            # Independently enumerate both tails, including the observed imbalance.
            tail = sum(comb(d,i) for i in range(d+1) if abs(2*i-d) >= abs(g-l))
            assert Fraction(t['p_two_sided']) == Fraction(tail,2**d)
    flags = rows('flag_audit')
    assert len(flags)==len({r['label'] for r in flags})==12
    assert all(r['after']=='match_only' and r['cause']=='unresolved'
               and r['candidate_sql']==r['fixture_trace']=='unavailable' for r in flags)
    assert Counter((r['pool'],r['before']) for r in flags)==Counter({
        (r['pool'],r['before']):int(r['match_only']) for r in rows('transitions')})


def check_browser(evidence):
    observations = rows('browser_verdicts')
    runs = {}
    for r in observations:
        arm = runs.setdefault((r['group'],r['arm']),{})
        assert r['case'] not in arm
        arm[r['case']] = r
    def correct(arm):
        return {i for i,r in arm.items() if r['verdict']=='correct'}
    def compare(first,second):
        assert first.keys()==second.keys()
        return correct(second)-correct(first), correct(first)-correct(second)
    assert set(runs) == {(r['group'],r['arm']) for r in rows('web')}
    for summary in rows('web'):
        arm = runs[summary['group'],summary['arm']]
        assert len(arm)==int(summary['total']) and len(correct(arm))==int(summary['correct'])
        assert sum(int(r['probes'] or 0) for r in arm.values())==int(summary['probes'])
    off,checks,full = [runs['review',mode] for mode in ('off','checks','full')]
    assert all(r['rounds']=='1' for arm in (off,checks) for r in arm.values())
    assert Counter(r['verification'] for r in checks.values())=={'passed':24,'skipped':6}
    assert compare(off,checks) == ({'D08','D12','D14','D21','D29'},{'D01','D06','D15','D30'})
    gains,losses = compare(off,full)
    assert (len(gains),len(losses)) == (7,6)
    single = {i for i,r in full.items() if r['rounds']=='1'}
    assert gains & single == {'D12'} and losses & single == {'D09','D15','D17'}
    assert (len(gains-single),len(losses-single)) == (6,3)
    details = rows('review_trace')
    assert len(details)==14 and {r['case'] for r in details}==set(full)-single
    assert {r['case'] for r in details if r['first_equals_off']=='1'}=={'D03','D14','D16'}
    assert {r['case'] for r in details if r['first_equals_checks']=='1'}=={'D03','D13','D28'}
    assert {r['case'] for r in details if r['stopped_on_repeat']=='1'}=={'D13','D21','D28','D30'}
    assert {r['case'] for r in details if r['final_vs_first']=='same'}=={'D21','D28'}
    assert {r['case'] for r in details if r['final_vs_first']=='no_answer'}=={'D01'}
    changed = {r['case'] for r in details if r['final_vs_first']=='different'}
    assert len(changed)==11 and gains & changed=={'D07','D08','D13','D14','D16'}
    assert losses & changed=={'D03','D18'} and 'D21' in gains and 'D01' in losses
    assert tuple(map(len,compare(checks,full))) == (5,5)
    doubtful = {i for i,r in full.items() if r['verification']=='doubtful'}
    assert doubtful=={'D01','D02','D06','D13','D21','D28','D30'}
    assert len(doubtful)==7 and doubtful-correct(full)=={'D01'} and full['D01']['verdict']=='no_answer'
    assert [(arm['D30']['rounds'],arm['D30']['verification'],arm['D30']['verdict'])
            for arm in (off,checks,full)] == [('1','off','correct'),('1','passed','wrong_rows'),
                                             ('3','doubtful','correct')]
    d = evidence['d30']
    assert (date.fromisoformat(d['requested'])-date.fromisoformat(d['epoch'])).days==d['required']==82498
    assert d['planned']==739936
    # Section 5.6 and Figure 10: the bound value under the OMS epoch, and the ordinal of the requested day.
    assert date.fromordinal(date.fromisoformat(d['epoch']).toordinal() + d['planned']).year == 3826
    assert date.fromisoformat(d['requested']).toordinal() == 739931
    for mode, expected in [('off',({'E13','E16'},{'E05','E12'})),('on',({'E04','E08','E11','E15'},{'E01'}))]:
        repeats = [runs['probe5',f'probes-{mode}-{i}'] for i in (1,2)]
        assert compare(*repeats)==expected and len(repeats[0])==20
    for group, cases in [('probe4',{'D13','D19','D23'}),('probe5',{'E18'}),('spot',set())]:
        arms = [arm for (g,label),arm in runs.items() if group==g and 'off' in label]
        enabled = [arm for (g,label),arm in runs.items() if group==g and 'on' in label]
        assert all(arm.keys()==arms[0].keys() for arm in arms+enabled)
        assert set.intersection(*map(correct,arms))-set.union(*map(correct,enabled))==cases
        assert all(arm[i]['probes']=='0' for arm in enabled for i in cases)
    assert 'E18' in correct(runs['spot','sol-on'])


def verify():
    if not __debug__:
        raise RuntimeError('Run the checks without -O.')
    evidence = json.loads((data / 'evidence.json').read_text(encoding='utf8'))
    assert evidence['demo']['passed'] == evidence['demo']['total'] == 24
    assert {k:v[:7] for k,v in evidence['source_commits'].items()} == {
        'behavior_before':'e9b879f','registry_before':'e684e6a','answer_after':'ff55113',
        'execution_head':'55211a8'}
    assert evidence['registry_rule_counts']['behavior_before']==16
    assert evidence['registry_rule_counts']['registry_before']==sum(evidence['rules'].values())==48
    assert [evidence['fixed_routes'][k] for k in ('tune','holdout','paraphrases')]==[[30,1],[0,0],[1,0]]
    assert evidence['overlap'] == {'snapshot_only': 23, 'both': 36, 'application_only': 16}
    w1 = rows('w1_replay')
    for method, threshold in [('bm25', 3), ('rrf', 4)]:
        trace = [r for r in w1 if r['method'] == method]
        assert [int(r['k']) for r in trace] == [1, 2, 3, 4, 5]
        assert trace[0]['added_card'] == 'inventory.all'
        assert trace[threshold-1]['added_card'] == 'inventory.warehouse'
        for r in trace:
            if int(r['k']) < threshold:
                assert r['decision'] == 'unsupported' and not r['available']
            else:
                assert (r['decision'], r['sku'], r['warehouse_code']) == ('ready', 'DEMO-01', '1')
                assert float(r['available']) == 12
    ranks = rows('ranks')
    assert len(ranks) == 240
    for summary in rows('retrieval'):
        subset = [r for r in ranks if (r['index'], r['method']) == (summary['index'], summary['method'])]
        assert len({r['question'] for r in subset}) == len(subset) == 40
        assert sum(bool(r['rank']) for r in subset) == int(summary['hits'])
        assert sum(r['rank'] == '1' for r in subset) == int(summary['top1'])
        assert sum(bool(r['rival']) and int(r['rival']) < int(r['rank'] or 6)
                   for r in subset) == int(summary['rival_ahead'])
    local = {(r['method'], r['question']): int(r['rank'] or 6)
             for r in ranks if r['index'] == 'local'}
    check_retrieval_extras(ranks, local)
    check_ablation()
    top = {m: {q for (method, q), k in local.items() if method == m and k == 1}
           for m in ('vector', 'rrf')}
    a, b = top['vector'], top['rrf']
    assert (len(a & b), len(a - b), len(b - a)) == (12, 10, 10)
    assert len([q for q in b if q.startswith('DET-')]) == 3
    check_figures(local)
    ties = shared = won = 0
    audit = rows('fusion_audit')
    assert len(audit) == len({r['question'] for r in audit}) == 40
    for r in audit:
        scores = Counter()
        for name in ('bm25', 'vector'):
            for k, card in enumerate(r[name].split(), 1):
                scores[card] += Fraction(1, 60 + k)
        order = sorted(scores, key=lambda card: (-scores[card], card))
        leaders = [card for card in order if scores[card] == scores[order[0]]]
        assert leaders == r['leaders'].split() and scores[leaders[0]] == Fraction(r['top_score'])
        assert order.index(r['target']) + 1 == local['rrf', r['question']]
        if len(leaders) > 1:
            ties += 1
            shared += r['target'] in leaders
            won += leaders[0] == r['target']
    assert (ties, shared, won) == (6, 4, 2)
    check_examples(local)
    check_rule_suite()
    states = ['strict', 'match_only', 'mismatch']
    joint = Counter()
    summaries = {(r['pool'], r['phase']): r for r in rows('scores')}
    check_scoring(summaries)
    for pool, repeated in [('holdout', 3), ('paraphrases', 6)]:
        cells = {(r['before'], col): int(r[col]) for r in rows('transitions')
                 for col in states if r['pool'] == pool}
        assert len(cells) == 9 and cells['match_only', 'match_only'] == repeated
        joint.update(cells)
        for index, phase in enumerate(['before', 'after']):
            ref = summaries[pool, phase]
            assert sum(cells.values()) == int(ref['total'])
            assert sum(n for pair, n in cells.items() if pair[index] == 'strict') == int(ref['strict_correct'])
            assert sum(n for pair, n in cells.items() if pair[index] != 'mismatch') == int(ref['correct'])
        for change in (r for r in rows('changes') if r['pool'] == pool):
            accept = {'strict'} if change['criterion'].startswith('strict') else {'strict', 'match_only'}
            for label, flags in [('gained', (False, True)), ('lost', (True, False)),
                                 ('both_pass', (True, True)), ('both_fail', (False, False))]:
                assert sum(n for (x, y), n in cells.items() if (x in accept, y in accept) == flags) == int(change[label])
    assert [[joint[i, j] for j in states] for i in states] == [[71, 2, 4], [2, 9, 0], [11, 1, 14]]
    check_paired_tests()
    check_browser(evidence)
    totals = rows('by_kind')
    for source, values in [('holdout',[40,5,9]),('paraphrases',[44,7,9])]:
        assert [sum(int(r[k]) for r in totals if r['pool']==source)
                for k in ('strict','match_only','miss')]==values
    assert [sum(int(r[k]) for r in totals) for k in states[:2]+['miss']] == [84, 12, 18]
    assert [sum(int(r[k]) for r in totals if r['kind']=='sum') for k in ('total','strict','match_only')] == [13,6,6]
    assert sum(int(r['count']) for r in rows('outcomes') if r['outcome'] != 'match') == 18
    web = rows('web')
    assert sum(int(r['total']) for r in web if r['group']!='review' and 'off' in r['arm']) == 78
    assert [(int(r['correct']),int(r['calls'])) for r in web if r['group']=='review'] == [(17,64),(18,77),(18,156)]
    print('Verified 1,680 rule observations, 224 gate and 50 body controls, retrieval, synthetic SQL and the date intervention.')
    print('Verified six exact McNemar tests, 12 flag histories, browser repeats, review rounds, D30 and rule versions.')
    print('Verified 336 ablation observations, 38 paired questions, six contrasts and witness coverage.')
    print('This check does not rerun the application or reconstruct latency from aggregate data.')


if __name__ == '__main__':
    verify()
