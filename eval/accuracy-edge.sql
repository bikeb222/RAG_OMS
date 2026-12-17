-- Additional synthetic rows for C2/C3 and R1–R4 only.
INSERT INTO dbo.orders (CUS_ID, ORD_NUM, ORD_DT, ORD_AMT, CURRENCY)
VALUES ('A',201,81850,2,'USD'), ('B',202,81850,3,'USD'), ('NO-MASTER',203,81850,4,'USD');
INSERT INTO dbo.inv_data (PROD_CD,WHS_NUM,IN_STOCK,ORDER_QTY) VALUES
    ('TIED-1 ','1 ',15,NULL), ('TIED-2','2',9,NULL),
    ('NULL-ONLY','7',NULL,1), ('NEGATIVE','7',-2,0), ('OTHER-NEG','7',-2,0);
