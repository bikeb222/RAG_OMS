"""Trace check feedback to the outbound request boundary, using only demo rows.

The model interface is replaced in memory. No request leaves this process.
Run from the repository with python docs/paper/feedback_check.py.
"""
from datetime import date, timedelta
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from oms_rag import agent, explore, export
from oms_rag.answer import answer
from oms_rag.crosscheck import crosscheck
from oms_rag.knowledge import DEFAULT_INDEX, read_index
from tests.test_crosscheck import order_list, sales_result


def check():
    today = date(2026, 11, 28)
    stub = ({'status': 'unsupported', 'message': 'offline stop'}, 'stub')
    with (patch.dict(os.environ, {'OMS_RAG_PROBES': 'off', 'OMS_RAG_EXAMPLES': 'off'}),
          patch.object(explore, 'business_today', return_value=today),
          patch.object(explore, 'request_plan', return_value=stub) as request,
          patch.object(explore, 'request_with_tools', side_effect=AssertionError),
          read_index(DEFAULT_INDEX) as db):
        for question, days in [('今天卖得最多的是什么？', 1), ('What sold the most today?', 1),
                               ('What sold the most?', 90)]:
            request.reset_mock()
            explore.analyze(question, 'demo', None)
            first = json.loads(request.call_args_list[0].args[0]['input'])
            periods = {k: first[k] for k in ('requested_period_inclusive',
                                             'default_product_ranking_period') if k in first}
            key = 'requested_period_inclusive' if days == 1 else 'default_product_ranking_period'
            assert periods == {key: [(today - timedelta(days=days-1)).isoformat(), today.isoformat()]}

        # Supply a single erroneous amount on the first attempt, then follow the normal retry.
        def first_or_retry(db, question, target, **options):
            if 'feedback' in options:
                return answer(db, question, target, **options)
            result = sales_result()
            for row in result['rows']:
                if row['currency'] == 'EUR':
                    row['sum_order_amount'] = 41
            return result

        request.reset_mock()
        result = agent.run(db, '2025-01-10 各币种订单销售额', 'demo', mode='checks',
                           answer_fn=first_or_retry, today=today)
        feedback = json.loads(request.call_args_list[0].args[0]['input'])['feedback']
        assert 'EUR 查询 41，看板 41.010001' in feedback['reason']
        assert feedback['previous_plan'] == sales_result()['query_plan']
        assert result['verification']['rounds'] == 2

        # The same incomplete list has different paths at answer time and at download time.
        request.reset_mock()
        orders = order_list()
        orders['rows'] = orders['rows'][:-1]
        assert not crosscheck(orders, 'demo', question='q')
        spec = SimpleNamespace(intent=orders['intent'], question='q', plan=orders['query_plan'])
        with patch.object(export, 'collect_rows', return_value=(orders['rows'], False)):
            try:
                export.build_export(spec, 'demo', 'xlsx')
            except export.ExportCheckFailed as error:
                assert 'Exported 6 distinct order_no' in str(error) and 'found 7' in str(error)
            else:
                raise AssertionError('Incomplete demo export was not blocked')
        request.assert_not_called()
    print('Verified named dates, the 90-day default, sales retry feedback and local export blocking.')


if __name__ == '__main__':
    check()
