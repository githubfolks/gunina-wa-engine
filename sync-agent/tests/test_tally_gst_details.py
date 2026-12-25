"""GST details for bill copies: item HSN codes, ledger GSTIN and address, the voucher's
party GSTIN and line HSN, in both the older and the TallyPrime 3 XML layouts."""

from datetime import date

from agent.tally_xml import parse_debtors_xml, parse_sales_invoices_xml, parse_stock_items_xml

TODAY = date(2026, 12, 26)


def test_stock_item_hsn_from_the_details_in_force_today() -> None:
    xml = """<ENVELOPE>
      <STOCKITEM NAME="Desi Ghee 1L"><BASEUNITS>TIN</BASEUNITS>
        <HSNDETAILS.LIST><APPLICABLEFROM>20250401</APPLICABLEFROM><HSNCODE>0405</HSNCODE>
        </HSNDETAILS.LIST>
        <HSNDETAILS.LIST><APPLICABLEFROM>20260401</APPLICABLEFROM><HSNCODE>04059020</HSNCODE>
        </HSNDETAILS.LIST>
        <HSNDETAILS.LIST><APPLICABLEFROM>20270401</APPLICABLEFROM><HSNCODE>9999</HSNCODE>
        </HSNDETAILS.LIST>
      </STOCKITEM>
      <STOCKITEM NAME="Toor Dal"><GSTDETAILS.LIST><HSNCODE>0713</HSNCODE></GSTDETAILS.LIST>
      </STOCKITEM>
      <STOCKITEM NAME="Loose Item"/>
    </ENVELOPE>"""
    items = {i["tally_item_name"]: i for i in parse_stock_items_xml(xml, today=TODAY)}
    assert items["Desi Ghee 1L"]["hsn_code"] == "04059020"
    assert items["Toor Dal"]["hsn_code"] == "0713"
    assert "hsn_code" not in items["Loose Item"]  # an older cloud never sees the key


def test_ledger_gstin_and_address_old_and_new_layouts() -> None:
    xml = """<ENVELOPE>
      <LEDGER NAME="Sharma Kirana"><LEDGERMOBILE>9811000050</LEDGERMOBILE>
        <PARTYGSTIN>08ABCDE1234F1Z5</PARTYGSTIN>
        <ADDRESS.LIST><ADDRESS>Shop 4, Station Road</ADDRESS><ADDRESS>Jaipur</ADDRESS>
        </ADDRESS.LIST>
        <LEDSTATENAME>Rajasthan</LEDSTATENAME><PINCODE>302001</PINCODE>
      </LEDGER>
      <LEDGER NAME="Gupta Traders"><LEDGERMOBILE>9811000051</LEDGERMOBILE>
        <LEDGSTREGDETAILS.LIST><APPLICABLEFROM>20250401</APPLICABLEFROM>
          <GSTIN>08PQRSX9876K1Z2</GSTIN></LEDGSTREGDETAILS.LIST>
        <LEDMAILINGDETAILS.LIST><APPLICABLEFROM>20250401</APPLICABLEFROM>
          <ADDRESS.LIST><ADDRESS>12 Main Bazar</ADDRESS></ADDRESS.LIST>
          <STATE>Rajasthan</STATE><PINCODE>302002</PINCODE></LEDMAILINGDETAILS.LIST>
      </LEDGER>
      <LEDGER NAME="Walk-in"><LEDGERMOBILE>9811000052</LEDGERMOBILE></LEDGER>
    </ENVELOPE>"""
    ledgers = {c["name"]: c for c in parse_debtors_xml(xml)}
    assert ledgers["Sharma Kirana"]["gstin"] == "08ABCDE1234F1Z5"
    assert ledgers["Sharma Kirana"]["address"] == (
        "Shop 4, Station Road\nJaipur\nRajasthan 302001"
    )
    assert ledgers["Gupta Traders"]["gstin"] == "08PQRSX9876K1Z2"
    assert ledgers["Gupta Traders"]["address"] == "12 Main Bazar\nRajasthan 302002"
    assert ledgers["Walk-in"]["gstin"] is None and ledgers["Walk-in"]["address"] is None


def test_invoice_carries_party_gstin_and_line_hsn() -> None:
    xml = """<ENVELOPE><VOUCHER>
      <GUID>g1</GUID><DATE>20261207</DATE><VOUCHERNUMBER>S/107</VOUCHERNUMBER>
      <VOUCHERTYPENAME>Sales</VOUCHERTYPENAME><PARTYLEDGERNAME>Sharma Kirana</PARTYLEDGERNAME>
      <PARTYGSTIN>08ABCDE1234F1Z5</PARTYGSTIN>
      <ALLINVENTORYENTRIES.LIST><STOCKITEMNAME>Desi Ghee 1L</STOCKITEMNAME>
        <GSTHSNNAME>0405</GSTHSNNAME><BILLEDQTY>2 TIN</BILLEDQTY><AMOUNT>1200</AMOUNT>
      </ALLINVENTORYENTRIES.LIST>
      <LEDGERENTRIES.LIST><LEDGERNAME>Sharma Kirana</LEDGERNAME>
        <ISPARTYLEDGER>Yes</ISPARTYLEDGER><AMOUNT>-1200</AMOUNT></LEDGERENTRIES.LIST>
    </VOUCHER></ENVELOPE>"""
    (inv,) = parse_sales_invoices_xml(xml)
    assert inv["party_gstin"] == "08ABCDE1234F1Z5"
    assert inv["lines"][0]["hsn"] == "0405"
