"""Additional counterexamples for frozen tune contracts. Used only by the evaluation CLI."""
from . import pool
from .pool_witness import fixture_facts
from oms_rag.sales import EPOCH


CASES = {"P00002","P00006","P00014","P00016","P00041","P00043","P00052","P00054","P00055","P00067",
         "P00105","P00113","P00128","P00152","P00173","P00175","P90005","P90007",
         "P00003","P00017","P00033","P00076","P00121","P00143"}


def business_facts(case,today,variant):
    if variant != "contract":
        return fixture_facts(case,today,variant)
    cid=case["id"]
    if cid not in CASES:
        raise ValueError("No supplemental scenario for this case.")
    data=fixture_facts(case,today,"edges")
    args=pool.bind(case["params"],today)
    day_keys=sorted(v for v in args if isinstance(v,int) and 60000 < v < 150000)
    now=(today-EPOCH).days
    lo,hi=(day_keys[0],day_keys[-1]) if day_keys else (now-30,now)
    sku=next((v.rstrip("%") for v in args if isinstance(v,str) and any(c.isdigit() for c in v)),"QF")
    mid=(lo+hi)//2

    def head(number,day,buyer="Q"):
        return dict(INVS_NUM=number,CUS_ID=buyer,INVS_CD=1,INVS_DT=day)

    def line(number,position,item,day,unit="CS",qty=4,buyer="Q"):
        return dict(INVS_NUM=number,INVS_CD=1,COMM_LN=position,CUS_ID=buyer,PROD_CD=item,
                    LOG_DT=day,DEF_UT=unit,PROD_QTY=qty,PC_UNIT=3)

    if cid == "P00003":
        data["orders"] = [dict(ORD_NUM=n, ORD_DT=d, CUS_ID="Q", ORD_AMT=value, CURRENCY=cur, STATUS=status)
                          for n,d,value,cur,status in [(81,lo,9,"","VOID"),(82,lo,9,"USD","OPEN"),
                                                     (83,hi,7,"USD",""),(84,hi,99,"CAD","OPEN")]]
    elif cid == "P00121":
        data["orders"] = [dict(ORD_NUM=88, ORD_DT=lo-1, CUS_ID="Q", STATUS="OPEN")]
    elif cid == "P00033":
        data["plog"] = [dict(PUR_NUM="Q", PUR_CD=2, COMM_LN=i, LOG_DATE=d, LOG_QTY=q, BATCH_NUM=b)
                        for i,(d,q,b) in enumerate([(lo,1,12),(hi,2,12),(hi,1,13),(hi,0,14),(hi+1,1,15)],1)]
    elif cid == "P00143":
        data["inv_data"] = [dict(PROD_CD="DEMO"+str(i), WHS_NUM=wh, IN_STOCK=qty, ORDER_QTY=0)
                            for i in range(15) for wh,qty in [("1",2),("2",2+i)]]
        data["inv_data"].append(dict(PROD_CD="DEMO99", WHS_NUM="2", IN_STOCK=1000, ORDER_QTY=0))
    elif cid in {"P00017","P00076"}:
        data["invoice"] = [head(n,mid) for n in range(31,36)]
        data["ins_data"] = [dict(INVS_NUM=n, CUS_ID=buyer, INVS_DT=mid, INVS_TTL=total, CURRENCY=cur)
                            for n,buyer,total,cur in [(31,"Q",20,"USD"),(32,"Q",20,""),(33,"Q",3,"usd"),
                                                     (34,"Q",5,"eUr"),(35," Q",999,"USD")]]
    elif cid in {"P00041","P00043","P00105"}:
        data["bnk_pmt"][0].update(BANK_NUM=None,TRS_TYPE=0,CHK_DT=lo,PAID_AMT=11)
    elif cid=="P00002":
        data["orders"]=[dict(ORD_NUM=9001,CUS_ID="Q",ORD_DT=hi+1)]
    elif cid=="P00006":
        data["ord_log"]=[dict(OLG_DT=now+1,ORD_NUM=4000,PROD_CD="FX-12",DEF_UT="CS",CAN_QTY=2,INVS_QTY=1)]
    elif cid=="P00014":
        data["invoice"]=[head(401,lo),head(402,lo),head(403,hi),head(404,hi+1)]
        data["invt_log"]=[line(n,1,"QA",mid) for n in (401,402,403,404)]
    elif cid=="P00016":
        data["invoice"]=[head(801,mid,"A"),head(802,mid,""),head(803,mid,"B")]
        data["ins_data"]=[dict(INVS_NUM=n,CUS_ID=c,INVS_DT=mid,INVS_TTL=7,CURRENCY=curr,ORDER_NO=n)
                          for n,c,curr in [(801," A","GBP"),(802,"","CHF"),(803,"B"," SEK")]]
    elif cid=="P00152":
        data["plog"]=[dict(PUR_NUM="",PUR_CD=2,COMM_LN=n+1,BATCH_NUM=80+n,LOG_DATE=day,LOG_QTY=qty)
                      for n,(day,qty) in enumerate([(lo,1),(hi,2),(lo-1,9),(hi+1,10),(mid,-1)])]
    elif cid=="P90005":
        data["invoice"]=[head(711,mid)]
        data["invt_log"]=[line(711,1,"QA",mid,unit="P"),line(711,2,"QC",mid,unit=" P")]
    elif cid=="P90007":
        data["inv_data"]=[dict(PROD_CD="QA",WHS_NUM="1",IN_STOCK=0,ORDER_QTY=3,ON_ORDER_QTY=4),
                          dict(PROD_CD=" QA",WHS_NUM="1",IN_STOCK=20,ORDER_QTY=0,ON_ORDER_QTY=0)]
    elif cid=="P00128":
        data["orders"]=[dict(ORD_NUM=4000,CUS_ID="",ORD_DT=lo)]
        data["ord_log"]=[dict(ORD_NUM=4000,CUS_ID="",PROD_CD="QF09",OLG_DT=mid,
                              DEF_UT="CS",PROD_COMP="",ORDER_QTY=9,CAN_QTY=1,INVS_QTY=3)]
    elif cid=="P00067":
        data["ord_log"]=[dict(OLG_DT=mid,PROD_CD="  ",ORD_NUM=9901)]
    elif cid=="P00113":
        data["invoice"]=[head(712,mid)]
        data["invt_log"]=[line(712,1,sku+"FX",mid,qty=7)]
        data["inv_data"]=[]
    elif cid=="P00052":
        data["iadj_log"]=[dict(PROD_CD=c,LOG_DT=day,PROD_QTY=q,REAL_QTY=4,BAT_NUM=i+1,NT_NUM=1)
                          for i,(c,day,q) in enumerate([(sku,now-4,-1),(" "+sku,now-1,3),(sku,now,0)])]
    elif cid=="P00055":
        data["invoice"]=[head(740,lo+2),head(741,lo+8),head(742,lo+45)]
        data["invt_log"]=[line(740,1,sku,lo+2),line(741,1," "+sku,lo+8),line(742,1,"OTHER",lo+45)]
    elif cid in {"P00054","P00173","P00175"}:
        a,b,c=[sku+suffix for suffix in ("A","B","C")]
        stock=0 if cid=="P00054" else 7
        data["inv_data"]=[dict(PROD_CD=p,WHS_NUM="2",IN_STOCK=stock,ORDER_QTY=0) for p in (a,b,c)]
        data["invoice"]=[head(761,mid),head(762,hi+1)]
        data["invt_log"]=[line(761,1,a,hi+1),line(762,1,b,mid)]
        data["ord_log"]=[dict(PROD_CD=c,CUS_ID="Q",ORD_NUM=4002,OLG_DT=mid,ORDER_QTY=5,CAN_QTY=None,INVS_QTY=0),
                         dict(PROD_CD=b,CUS_ID="Q",ORD_NUM=4003,OLG_DT=lo-1,ORDER_QTY=3,CAN_QTY=0,INVS_QTY=0)]
        data["plog"]=[dict(PROD_CD=p,WHS_NUM="2",LOG_QTY=1,LOG_DATE=hi-n,PUR_CD=2,PUR_NUM=f"00{n}",
                           COMM_LN=1,BATCH_NUM=100+n) for n,p in enumerate((a,b,c))]
        if cid == "P00054":
            unmatched_item = sku + "D"
            data["inv_data"].append(dict(PROD_CD=unmatched_item, WHS_NUM="2", IN_STOCK=0, ORDER_QTY=0))
            data["invoice"].append(head(763, mid, buyer="BUYER"))
            data["invt_log"].append(line(763, 1, unmatched_item, mid, buyer=" BUYER"))
    return data
