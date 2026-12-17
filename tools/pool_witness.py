"""Compare a captured tune response with both independent keys on read-only synthetic SQL Server rows."""
import argparse
from datetime import date, timedelta
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from oms_rag.catalog import load_catalog, quote
from oms_rag.explore import compile_analysis
from oms_rag.relational import compile_relational, display_value
from oms_rag.sales import EPOCH
from oms_rag.sqlserver import OperationalReadError, run_read_query
from tools import pool, pool_run
from tools.pool_scoring import grade


TABLE = re.compile(r"(?<![\w.])(?:\[dbo\]|dbo)\s*\.\s*(?:\[([a-z_]\w*)\]|([a-z_]\w*))", re.I)
TABLES = {"orders","ord_log","invoice","invt_log","ins_data","customer","inv_data","inv","inv_upc",
          "plog","pur_ord","venfile","product_sync","iadj_log","bnk_dpst","bnk_chks","bnk_pmt"}
TEXT_TYPES = {"char","varchar","nchar","nvarchar","text","ntext"}


@lru_cache(maxsize=None)
def column_types(table):
    sql = """SELECT TOP (150) c.name AS col,c.column_id AS ordinal,TYPE_NAME(c.system_type_id) AS kind,
        c.max_length AS width,c.precision AS prec,c.scale AS scale,c.is_nullable AS nullable,
        c.collation_name AS collation_name FROM sys.columns c WHERE c.object_id=OBJECT_ID(?)
        AND c.column_id>? AND HAS_PERMS_BY_NAME(?, 'OBJECT','SELECT',c.name,'COLUMN')=1 ORDER BY c.column_id"""
    rows, last = [], 0
    while True:
        part,_ = run_read_query(sql,("dbo."+table,last,"dbo."+table),row_limit=150,require_oms_reader=True)
        rows.extend(part)
        if len(part)<150:
            break
        last = part[-1]["ordinal"]
    return rows


def sql_type(col):
    kind = col["kind"]
    if kind in {"text","ntext"}:
        return "nvarchar(max)"
    if kind in TEXT_TYPES:
        n = col["width"]
        return f"{kind}({('max' if n<0 else n//2 if kind.startswith('n') else n)})"
    if kind in {"numeric","decimal"}:
        return f"{kind}({col['prec']},{col['scale']})"
    if kind in {"int","bigint","smallint","tinyint","datetime","smalldatetime","date","datetime2",
                "datetimeoffset","float","real","bit","money","smallmoney"}:
        return kind
    raise ValueError("Unmodeled fixture column type: "+kind)


def literal(value):
    if value is None:
        return "NULL"
    return "N'" + str(value).replace("'","''") + "'"


def fixture_facts(case, today, variant):
    """Include orphan lines, whitespace variants, mixed signs, case ties, NULLs and scope boundaries."""
    data = {t:[] for t in TABLES}
    if variant == "empty":
        return data
    params = pool.bind(case["params"],today)
    dates = sorted({v for v in params if type(v) is int and 60000<v<150000})
    now = (today-EPOCH).days
    lo,hi = (dates[0],dates[-1]) if dates else (now-7,now)
    mid = (lo+hi)//2
    days = [lo,mid,hi,lo-1,hi+1,mid,mid,mid,lo,hi,0,mid]
    prefix = next((v[:-1] for v in params if isinstance(v,str) and v.endswith("%")),"QF")
    sku = next((v for v in params if isinstance(v,str) and re.fullmatch(r"[A-Za-z]{1,5}\d{2,15}",v)),prefix+"01")
    products=[sku," "+sku,prefix+"02",prefix+"03",prefix+"04",prefix+"05",prefix+"06",prefix+"07",
              prefix+"08",prefix+"09","OUT-X",prefix+"11"]
    buyers=["W00"," W00","W02","W03","W04","W05","W06","W07","W08","W09","W10","W11"]
    states=["NY","CA"," NY","CA","NY","ny","CA","NY"," CA","NY","ZZ",""]
    cities=["Bay","bay"," Lake ","Hill","Bay","BAY","hill","Lake","Hill","Lake","Else",""]
    for i,p in enumerate(products):
        b,day,wh=buyers[i], days[i], ["1","2","6","9","1","2","1","6","1","2","5","1"][i]
        order,inv,po,bank,dep=200+i,600+i,f"{400+i:06}",1+i%3,950+i
        order_buyer = " "+b if i in {2,8} else b
        line_buyer = ("missing" if i==3 else " "+order_buyer if i==0 else order_buyer)
        currency=["USD"," usd","",None,"CAD","EUR"," USD","USD","cad","USD","JPY","USD"][i]
        qty=[2,9,5,-4,0,6,3,1,12,8,None,2][i]
        unit=["CS","EA","CS","CS","EA",None,"EA","CS","EA","CS","BX","CS"][i]
        value=["10.005","10.004","-1.005",None,"0","8.115","3","2","12.251","9","0.004","9"][i]
        data["customer"].append(dict(CUS_ID=b,STATE=states[i],SHP_STATE=states[(i+1)%12],CITY=cities[i],
            CRD_LMT=[10,55,600,0][i%4],FIRST_DT=day,TERMS_DAY=None if i%4==0 else i,
            CUS_TYPE=[1,2,0,None][i%4],CUS_NM="Fixture"))
        data["orders"].append(dict(ORD_NUM=order,CUS_ID=order_buyer,ORD_DT=day,INVS_NUM=inv,SHIP_DT=day-1,
            CURRENCY=currency,ORD_AMT=[12,12,8,0,None,10,1500][i%7],PAID_AMT=value,PO_NUM=" ref" if i%4 else "",
            STATUS=[None,"OPEN"," VOID ","", "CLOSED"][i%5],CLOSE_CD=0,CAN_DT=0,
            WHS_NUM=wh,SHIP_CD=[0,1,2][i%3]))
        data["ord_log"].append(dict(ORD_NUM=order if i!=7 else 9999,CUS_ID=line_buyer,COMM_LN=10,
            OLG_DT=day if i!=6 else hi+1,PROD_CD=p,DEF_UT=unit,WHS_NUM=wh,ORDER_QTY=qty,
            CAN_QTY=[0,None,1,2][i%4],INVS_QTY=[None,0,1,3][i%4],PROD_COMP="C" if i%5==0 else "",UNIT_PRS=3))
        ib = "" if i==7 else b
        typ = 2 if i==9 else 1
        data["invoice"].append(dict(INVS_NUM=inv,CUS_ID=ib,INVS_DT=day,INVS_CD=typ,INVS_TYPE="S" if i%2 else ""))
        data["ins_data"].append(dict(INVS_NUM=inv,CUS_ID=(" "+ib if i==2 else ib),INVS_DT=day,ORDER_NO=order,
            ORDER_DT=day,CURRENCY=currency,INVS_TTL=[1500,2000,0,-1][i%4],INVS_BAL=[5,0,-2,None][i%4],
            INVS_TAX=2 if i%3 else 0))
        for j in (0,1):
            data["invt_log"].append(dict(INVS_NUM=inv,CUS_ID=ib if i!=8 else " "+ib,COMM_LN=j+1,INVS_CD=typ,
                LOG_DT=day if not j else hi+1,PROD_CD=p if not j else products[(i+1)%12],
                DEF_UT=unit if not j else "EA",PROD_QTY=qty if not j else 2,PC_UNIT=[12,0,None,3][i%4],
                WHS_NUM=wh,UNIT_PRS=10 if i!=4 else 1))
        data["product_sync"].append(dict(PROD_CD=p,CATEGORY_NAME=["Apps","apps"," Tools ","TOOLS","",None][i%6],
            CATEGORY_COUNT=[1,2,0][i%3],DATE_AVAILABLE=day if day>0 else None,LAST_SYNC=None))
        if i!=8:
            data["inv"].append(dict(PROD_CD=p,BRAND_CD="FX" if i%3 else "",MADEIN="" if i%2 else "US",
                UNIT_NM=unit,DEF_UNIT=unit,PC_CASE=12,UPC_CD=f"7000{i:02}",DESCRIP="Fixture"))
        if i!=9:
            data["inv_data"].append(dict(PROD_CD=p,WHS_NUM=wh,IN_STOCK=[0,12,None,8,0,-7][i%6],
                ORDER_QTY=[3,0,6,None][i%4],ON_ORDER_QTY=3 if i%2 else 0,INV_LOC="A"))
        code = "000991" if i==0 else " 000991" if i==1 else f"00099{i+2}"
        data["inv_upc"].append(dict(PROD_CD=p,UPC_TYPE="B" if i%3 else "C",UPC_CD=code))
        data["pur_ord"].append(dict(PUR_NUM=po,PUR_DT=day,VEN_ID=["V01"," V01","V02","V03"][i%4]))
        for j in (1,2):
            data["plog"].append(dict(PUR_NUM=(" "+po if i%4==0 and j==2 else po),PUR_CD=j,
                BATCH_NUM=900+i,COMM_LN=i+1,PROD_CD=p,WHS_NUM=wh,DEF_UT=unit,
                LOG_DATE=day if j==1 or i%3 else hi+1,EST_DT=day,LOG_QTY=qty if j==2 else 20,
                HDL_CHG=[1,None,2][i%3],CAN_QTY=[1,0,None][i%3]))
        data["iadj_log"].append(dict(PROD_CD=p,LOG_DT=day,PROD_QTY=qty,REAL_QTY=0 if qty else 7,
            WHS_NUM=wh,DEF_UT=unit,BAT_NUM=i+1,NT_NUM=1))
        data["bnk_pmt"].append(dict(BANK_NUM=bank,TRS_NUM=1000+i,TRS_TYPE=0 if i!=7 else 1,
            CHK_DT=day,TRS_DT=day if i!=4 else 0,PAID_AMT=value,PAYEE="Fixture" if i%3 else " Fixture"))
        data["bnk_dpst"].append(dict(BANK_NUM=bank,DEP_NUM=dep,DEP_DT=day,NUM_CHK=i%3,
            NUM_CASH=[0,None,2][i%3],NUM_OTHER=i%2,CHK_AMT=value,CASH_AMT=0,OTHER_AMT=0))
        if i%3:
            data["bnk_chks"].append(dict(BANK_NUM=bank,DEP_NUM=dep,DEP_DT=day,CUS_ID=b if i%2 else "",
                INVS_NUM=inv,INVS_CD=0,INVS_TYPE=2,CHK_AMT=value))
    data["venfile"] = [dict(VEN_ID=x,VEN_NM=y) for x,y in (("V01","First"),(" V01","Second"),("V02","Other"))]
    if variant == "edges":
        # Distinct raw keys remain unique in OMS while their normalized business keys can coincide.
        data["inv_data"].append(dict(PROD_CD=" "+sku,WHS_NUM="1",IN_STOCK=30,ORDER_QTY=None,ON_ORDER_QTY=2))
        data["inv_data"].append(dict(PROD_CD=products[2],WHS_NUM="2",IN_STOCK=45,ORDER_QTY=0,ON_ORDER_QTY=0))
        data["inv_data"].append(dict(PROD_CD=products[2],WHS_NUM="1",IN_STOCK=2,ORDER_QTY=1,ON_ORDER_QTY=4))
        for table in ("orders","ins_data"):
            data[table][5]["CURRENCY"]="eUr"
        data["orders"][5]["PAID_AMT"]=None
        data["orders"][5]["PO_NUM"]="external"
        data["orders"][8].update(ORD_DT=hi,STATUS=None,CURRENCY=" USD ",ORD_AMT=9999)
        data["orders"].append(dict(data["orders"][0],ORD_NUM=22500,CUS_ID="",ORD_DT=mid))
        data["ord_log"].append(dict(data["ord_log"][0],ORD_NUM=22500,CUS_ID="",OLG_DT=mid,PROD_COMP="",
                                    PROD_CD=sku,DEF_UT="CS",ORDER_QTY=9,CAN_QTY=1,INVS_QTY=3))
        data["ins_data"][2].update(CUS_ID=" "+buyers[2],INVS_TTL=2500,INVS_BAL=11,CURRENCY="CHF")
        data["ins_data"][8].update(CUS_ID=" "+buyers[8],INVS_TTL=2400,INVS_BAL=7,CURRENCY="USD")
        data["inv_upc"][0].update(UPC_TYPE=" B",UPC_CD="000010")
        data["plog"].append(dict(data["plog"][0],PUR_NUM=" "+data["plog"][0]["PUR_NUM"],
                                 PROD_CD=products[4],COMM_LN=19,LOG_QTY=22))
        data["plog"].append(dict(data["plog"][1],PROD_CD=products[3],COMM_LN=21,LOG_QTY=4,LOG_DATE=lo))
        data["plog"][1]["LOG_DATE"]=lo
        data["invt_log"][0].update(CUS_ID=" "+buyers[0],LOG_DT=lo,DEF_UT="EA",PROD_QTY=1,PC_UNIT=3)
        data["invt_log"][4].update(PROD_QTY=-1,DEF_UT="EA",UNIT_PRS="0.05",LOG_DT=mid)
        data["bnk_pmt"][1].update(PAID_AMT="10.005",BANK_NUM=1,CHK_DT=lo)
        data["bnk_pmt"][2].update(PAID_AMT="10.004",BANK_NUM=1,CHK_DT=lo)
        data["bnk_pmt"][6].update(PAID_AMT=7,BANK_NUM=None,CHK_DT=lo)
    return data


def fixture_sql(sql, facts):
    tables = {next(s for s in match.groups() if s).lower() for match in TABLE.finditer(sql)}
    if not tables or not tables <= TABLES:
        raise ValueError("Query has no modeled business source or requests an unmodeled source.")
    if re.search(r"\b(?:INFORMATION_SCHEMA|sys)\s*\.|\bOPENQUERY\b|\bwitness_\w+",sql,re.I):
        raise ValueError("Catalog or external query requires a separate contract check.")
    named_schemas = re.findall(r"\b(?:FROM|JOIN|APPLY)\s+\[?([a-z_]\w*)\]?\s*\.",sql,re.I)
    if any(schema.lower()!="dbo" for schema in named_schemas):
        raise ValueError("A physical source is outside the modeled schema.")
    words = {s.casefold() for s in re.findall(r"[a-zA-Z_]\w*",sql)}
    ctes = []
    for table in sorted(tables):
        schema = [c for c in column_types(table) if c["col"].casefold() in words]
        if not schema:  # A count(*) needs a relation even when it names no source column.
            schema = column_types(table)[:1]
        if not schema:
            raise ValueError("No visible columns in fixture source.")
        casts = []
        for i,col in enumerate(schema):
            expr = f"CAST(v.v{i} AS {sql_type(col)})"
            collation = col["collation_name"]
            if collation and col["kind"] in TEXT_TYPES:
                if not re.fullmatch(r"[A-Za-z0-9_]+",collation):
                    raise ValueError("Unexpected column collation.")
                expr += " COLLATE "+collation
            casts.append(expr+" AS "+quote(col["col"]))
        encoded=[]
        for ordinal,row in enumerate(facts[table],1):
            values=[]
            for col in schema:
                name,kind=col["col"].upper(),col["kind"]
                default = ordinal if name=="ID" else "" if kind in TEXT_TYPES else 0
                if kind in {"date","datetime","smalldatetime","datetime2","datetimeoffset"}:
                    default = "2025-01-01"
                val = row.get(name,default)
                if val is None and not col["nullable"]:
                    val = default
                if type(val) is int and kind in {"date","datetime","smalldatetime","datetime2","datetimeoffset"}:
                    val = (EPOCH+timedelta(days=val)).isoformat()
                values.append(literal(val))
            encoded.append("("+",".join(values)+")")
        empty = not encoded
        if empty:
            encoded.append("("+",".join("NULL" for _ in schema)+")")
        cols=",".join(f"v{i}" for i in range(len(schema)))
        ctes.append("witness_"+table+" AS (SELECT "+",".join(casts)+" FROM (VALUES "+",".join(encoded)
                    +") AS v("+cols+")"+(" WHERE 1=0" if empty else "")+")")
    body=TABLE.sub(lambda m:"witness_"+next(s for s in m.groups() if s).lower(),sql.strip())
    if re.match(r"WITH\b",body,re.I):
        return "WITH "+",".join(ctes)+", "+re.sub(r"^WITH\s+","",body,count=1,flags=re.I)
    return "WITH "+",".join(ctes)+" "+body


def query_fixture(sql,params,facts):
    rows,more=run_read_query(fixture_sql(sql,facts),params,row_limit=200,require_oms_reader=True)
    if more:
        raise ValueError("Fixture exceeded the evaluation row limit.")
    return rows


def signature(rows,case):
    keys=case["fields"]
    return pool._result_digest(pool.tuples(rows,keys,{k:k for k in keys}),case["ordered"])


def evaluate(case,row,*,variants=("empty","mixed","edges"),facts_source=fixture_facts):
    if case["expect"]!="answer" or row["status"]!="answered":
        return {"scope":"reply"}
    if case["domain"]=="schema":
        return {"scope":"live_catalog"}
    plan, intent = row.get("query_plan"), row.get("intent")
    if not pool_run._executable(intent,plan):
        return {"scope":"no_saved_plan"}
    today=date.fromisoformat(row["business_date"])
    outputs=None
    if intent=="database.query":
        catalog=load_catalog("sqlserver",row["sources"])
        sql,params,outputs,_=compile_relational(plan,catalog,True)
    else:
        sql,params=compile_analysis(plan,True,today=today)
    if sql!=row["tsql"] or [str(v) for v in params]!=[str(v) for v in row["parameters"]]:
        return {"scope":"different_compilation"}
    ref_params=pool.bind(case["params"],today)
    result={}
    for variant in variants:
        facts=facts_source(case,today,variant)
        expected=query_fixture(case["sql_a"],ref_params,facts)
        other=query_fixture(case["sql_b"],ref_params,facts)
        if signature(expected,case)!=signature(other,case):
            result[variant]={"outcome":"references_differ"}
            continue
        actual=query_fixture(sql,params,facts)
        if outputs is not None:
            actual=[{k:display_value(rec[col],day) for k,(col,_,day) in outputs.items()} for rec in actual]
        else:
            for rec in actual:
                for k in plan["groups"]:
                    if k.endswith("_day"):
                        rec[k]=display_value(rec[k],True)
        outcome,_=grade(case,dict(status="answered",rows=actual),expected,None)
        result[variant]=dict(outcome=outcome,expected_count=len(expected),actual_count=len(actual))
        if outcome!="match":
            result[variant].update(expected=expected[:3],actual=actual[:3])
    return dict(scope="captured_sql",**result)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run",type=Path)
    parser.add_argument("--out",type=Path,required=True)
    parser.add_argument("--business-edges",action="store_true",help="Also check the targeted business-boundary scenarios")
    args=parser.parse_args()
    if pool.is_sealed(args.run) or pool.is_sealed(args.out):
        raise SystemExit("Witness diagnostics accept only unsealed tune runs and outputs.")
    pool_run._check_output(args.out,args.run,pool_run.DEFAULT_TUNE,pool_run.EXAMPLES)
    if not args.out.resolve().is_relative_to(pool.holdout_path().resolve().parent) or args.out.resolve().is_relative_to(ROOT):
        raise SystemExit("Save the tune diagnostic in the private evaluation directory.")
    run=pool_run._read_tune_run(args.run)
    cases={c["id"]:c for c in pool_run._cases(pool_run.DEFAULT_TUNE)}
    pool.prepare_reader()
    version=Path(__file__).read_text(encoding="utf8")
    if args.business_edges:
        from tools import pool_business_edges
        version += Path(pool_business_edges.__file__).read_text(encoding="utf8")
    fingerprint=sha256(version.encode()).hexdigest()
    report=json.loads(args.out.read_text(encoding="utf8")) if args.out.exists() else {}
    if report and (report["run_id"]!=run["summary"]["run_id"] or report["fixture_sha256"]!=fingerprint):
        raise SystemExit("Run or fixture changed. Select a new output.")
    report.update(run_id=run["summary"]["run_id"],fixture_sha256=fingerprint)
    answers=report.setdefault("results",{})
    for row in run["results"]:
        cid=row["id"]
        capture_hash=sha256(json.dumps(row,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        if cid in answers:
            if answers[cid].get("capture_sha256")!=capture_hash:
                raise SystemExit("A saved response changed: "+cid)
            continue
        if not pool_run._same_key(cases[cid],row["case_sha256"]):
            raise SystemExit("Frozen key differs from captured run: "+cid)
        try:
            if args.business_edges and cid in pool_business_edges.CASES:
                result=evaluate(cases[cid],row,variants=("empty","mixed","edges","contract"),facts_source=pool_business_edges.business_facts)
            else:
                result=evaluate(cases[cid],row)
        except OperationalReadError:
            raise
        except (KeyError,ValueError,RuntimeError,ArithmeticError) as exc:
            result=dict(scope="unavailable",reason=str(exc)[:200])
        answers[cid]=dict(result,capture_sha256=capture_hash)
        pool_run._save(args.out,report)
    print(f"{len(answers)} tune responses inspected")


if __name__=="__main__":
    main()
