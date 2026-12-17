"""Execute two public reference queries and diagnostic SQL on synthetic data.

SQLite adaptations are confined to the constructs in P00123 and P00089.
The candidate queries reproduce the relevant operations, not the text of
private model outputs. No server, network or private query files are used.
"""
import json
import sqlite3
from pathlib import Path


def reference(sql):
    sql = sql.replace('dbo.', '').replace('COUNT_BIG(', 'COUNT(')
    if 'TOP (5)' in sql:
        sql = sql.replace('TOP (5) ', '') + ' LIMIT 5'
    return sql


LINE_QUERY = """
WITH pairs AS (
  SELECT DISTINCT TRIM(l.CUS_ID) AS buyer, l.INVS_NUM AS invoice_no
  FROM ord_log AS l
  WHERE l.OLG_DT > 0 AND l.OLG_DT BETWEEN ? AND ?
    AND NULLIF(TRIM(l.CUS_ID), '') IS NOT NULL AND l.INVS_NUM > 0
)
SELECT COUNT(*) FROM pairs AS p WHERE NOT EXISTS (
  SELECT 1 FROM invoice AS i WHERE i.INVS_CD = 1 AND i.INVS_NUM = p.invoice_no
    AND NULLIF(TRIM(i.CUS_ID), '') = p.buyer
)
"""
ALIAS_QUERY = """
SELECT TRIM(PROD_CD), COUNT(DISTINCT NULLIF(TRIM(UPC_CD), '')) AS n
FROM inv_upc WHERE NULLIF(TRIM(PROD_CD), '') IS NOT NULL
GROUP BY TRIM(PROD_CD) ORDER BY n DESC, TRIM(PROD_CD) LIMIT 5
"""


def isolate_date(spec):
    """One matched header and line, with the invoice table deliberately empty.

    Start from mixed order 206. Remove the invoice so this pair can count.
    First vary the line key at equal dates, then the date at equal keys.
    These controls are new diagnostics, outside the archived score.
    """
    mixed = spec['fixtures']['mixed']
    header, = [r for r in mixed['orders'] if r[0] == 206]
    line, = [r for r in mixed['ord_log'] if r[0] == 206]
    assert header[:2] == line[:2] and header[3] > 0 and line[3] == 0
    assert spec['days'][0] <= header[2] <= spec['days'][1] == line[2] - 1
    db = sqlite3.connect(':memory:')
    try:
        db.execute('CREATE TABLE orders(ORD_NUM INT, CUS_ID TEXT, ORD_DT INT, INVS_NUM INT)')
        db.execute('CREATE TABLE ord_log(ORD_NUM INT, CUS_ID TEXT, OLG_DT INT, INVS_NUM INT)')
        db.execute('CREATE TABLE invoice(INVS_NUM INT, CUS_ID TEXT, INVS_CD INT)')
        db.execute('INSERT INTO orders VALUES (?,?,?,?)', header)
        db.execute('INSERT INTO ord_log VALUES (?,?,?,?)', (*line[:2], header[2], line[3]))
        results = []
        for label, day, key in [('default_key', header[2], line[3]),
                                ('complete_key', header[2], header[3]),
                                ('late_registration', line[2], header[3])]:
            db.execute('UPDATE ord_log SET OLG_DT=?, INVS_NUM=?', (day, key))
            a, b = [db.execute(reference(s), spec['days']).fetchone()[0] for s in spec['P00123']]
            count = db.execute(LINE_QUERY, spec['days']).fetchone()[0]
            assert a == b == 1
            results.append(dict(control=label, order_day=header[2], line_day=day,
                                line_invoice=key, ref_a=a, ref_b=b, lines=count))
        assert [r['lines'] for r in results] == [0, 1, 0]
        return results
    finally:
        db.close()


def replay(spec):
    results = []
    for name, tables in spec['fixtures'].items():
        db = sqlite3.connect(':memory:')
        with db:
            db.execute('CREATE TABLE orders(ORD_NUM INT, CUS_ID TEXT, ORD_DT INT, INVS_NUM INT)')
            db.execute('CREATE TABLE ord_log(ORD_NUM INT, CUS_ID TEXT, OLG_DT INT, INVS_NUM INT)')
            db.execute('CREATE TABLE invoice(INVS_NUM INT, CUS_ID TEXT, INVS_CD INT)')
            for table in ('orders', 'ord_log', 'invoice'):
                placeholders = '?,?,?' if table == 'invoice' else '?,?,?,?'
                db.executemany(f'INSERT INTO {table} VALUES ({placeholders})', tables[table])
            def count(sql):
                return db.execute(sql, spec['days']).fetchone()[0]
            a, b = [count(reference(s)) for s in spec['P00123']]
            line = count(LINE_QUERY)
            corrected = count(LINE_QUERY.replace('ord_log', 'orders').replace('OLG_DT', 'ORD_DT'))
            assert a == b == corrected
            assert all(row[3] == 0 for row in tables['ord_log'])
            # A sensitivity analysis changes only the missing line invoice key.
            db.execute('''UPDATE ord_log SET INVS_NUM = COALESCE(
                (SELECT INVS_NUM FROM orders WHERE orders.ORD_NUM=ord_log.ORD_NUM),0)''')
            keyed = count(LINE_QUERY)
            # Restrict the date substitution to lines with a matching header.
            # Keep the previous line keys and leave unmatched lines untouched.
            db.execute('''UPDATE ord_log SET OLG_DT = COALESCE(
                (SELECT ORD_DT FROM orders WHERE orders.ORD_NUM=ord_log.ORD_NUM),OLG_DT)''')
            dated = count(LINE_QUERY)
            missing = db.execute("""SELECT o.ORD_NUM FROM orders o
                WHERE o.ORD_DT BETWEEN ? AND ? AND o.INVS_NUM > 0
                AND NULLIF(TRIM(o.CUS_ID),'') IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM invoice i WHERE i.INVS_CD=1
                    AND i.INVS_NUM=o.INVS_NUM AND TRIM(i.CUS_ID)=TRIM(o.CUS_ID))
                AND NOT EXISTS (SELECT 1 FROM ord_log l WHERE o.ORD_NUM=l.ORD_NUM)""",
                spec['days']).fetchall()
            assert missing == ([] if name == 'empty' else [(207,)])
            results.append(dict(fixture=name, ref_a=a, ref_b=b, lines=line,
                                headers=corrected, keyed_lines=keyed,
                                keyed_header_dates=dated, unmatched_orders=len(missing)))
        db.close()

    db = sqlite3.connect(':memory:')
    with db:
        db.execute('CREATE TABLE inv_upc(PROD_CD TEXT, UPC_CD TEXT)')
        db.execute("INSERT INTO inv_upc VALUES ('ITEM', '  ')")
        assert all(db.execute(reference(s)).fetchall() == [] for s in spec['P00089'])
        assert db.execute(ALIAS_QUERY).fetchall() == [('ITEM', 0)]
    db.close()
    return results


def load_spec():
    here = Path(__file__).resolve().parent
    folder = here / 'data' if (here / 'data').is_dir() else here.parent / 'data'
    return json.loads((folder / 'synthetic_cases.json').read_text(encoding='utf-8'))


def load_replay():
    return replay(load_spec())


if __name__ == '__main__':
    for row in load_replay():
        print(row)
    for row in isolate_date(load_spec()):
        print(row)
    print('P00089: zero reference rows, one row for the reconstructed aggregation.')
