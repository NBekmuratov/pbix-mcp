"""In-place model edits: calculated tables, calculated columns and relationships.

Each edit is checked through what Power BI and pbix-mcp actually read back:
the archive (existing files byte-identical), the metadata, the stored data
(decoder), DAX over the new object, and the relationship index.
"""

from __future__ import annotations

import json
import struct
import uuid
import zipfile

import pytest

from pbix_mcp import incremental as inc
from pbix_mcp import server
from pbix_mcp.formats.abf_append import append_files_to_abf
from pbix_mcp.formats.abf_rebuild import list_abf_files, read_abf_file, read_metadata_sqlite
from pbix_mcp.formats.datamodel_roundtrip import decompress_datamodel


@pytest.fixture
def alias(tmp_path):
    from pbix_mcp.builder import PBIXBuilder

    b = PBIXBuilder("Inc")
    b.add_table("Region", [{"name": "RegionID", "data_type": "Int64"}, {"name": "Name", "data_type": "String"},
                           {"name": "Country", "data_type": "String"}],
                rows=[{"RegionID": 1, "Name": "North", "Country": "KG"}, {"RegionID": 2, "Name": "South", "Country": "KZ"},
                      {"RegionID": 3, "Name": "East", "Country": "KG"}])
    b.add_table("Sales", [{"name": "RegionID", "data_type": "Int64"}, {"name": "Code", "data_type": "String"},
                          {"name": "Amount", "data_type": "Double"}],
                rows=[{"RegionID": 1, "Code": "1", "Amount": 10.0}, {"RegionID": 1, "Code": "2", "Amount": 5.0},
                      {"RegionID": 2, "Code": "1", "Amount": 7.0}, {"RegionID": 3, "Code": "9", "Amount": 1.0}])
    b.add_table("Codes", [{"name": "Key", "data_type": "Int64"}, {"name": "Label", "data_type": "String"}],
                rows=[{"Key": 2, "Label": "two"}, {"Key": 1, "Label": "one"}])
    b.add_relationship("Sales", "RegionID", "Region", "RegionID")
    b.add_measure("Sales", "Total", "SUM(Sales[Amount])")
    path = str(tmp_path / "inc.pbix")
    b.save(path)
    name = f"inc_{uuid.uuid4().hex[:8]}"
    assert json.loads(server.pbix_open(path, name))["success"]
    yield name
    server.pbix_close(name, force=True)


def _abf(alias):
    info = server._ensure_open(alias)
    with open(info["work_dir"] + "/DataModel", "rb") as fh:
        return decompress_datamodel(fh.read())


def _value(alias, measure):
    return json.loads(server.pbix_evaluate_dax(alias, measure))["results"][0]["value"]


def _no_errors(alias):
    doctor = json.loads(server.pbix_doctor(alias))["message"]
    assert "❌" not in doctor, doctor


def _nosplit(idf: bytes, idfmeta: bytes) -> list[int]:
    tag = b"\x3C\x31\x3A\x43\x53\x00"
    i = idfmeta.find(tag) + len(tag)
    rec, _, u32a = struct.unpack_from("<QQI", idfmeta, i)
    bw = u32a - 0xABA36
    wc = struct.unpack_from("<Q", idf, 0)[0]
    out = []
    for w in range(wc):
        word = struct.unpack_from("<Q", idf, 8 + 8 * w)[0]
        out += [(word >> (j * bw)) & ((1 << bw) - 1) for j in range(64 // bw)]
    return out[:rec]


def test_append_keeps_existing_files_byte_identical(alias):
    abf = _abf(alias)
    before = {f["StoragePath"]: read_abf_file(abf, f) for f in list_abf_files(abf)}
    new = append_files_to_abf(abf, [("X (999999).tbl\\a.idf", b"abc" * 100)])
    after = list_abf_files(new)
    assert len(after) == len(before) + 1
    assert all(read_abf_file(new, f) == before[f["StoragePath"]] for f in after if f["StoragePath"] in before)
    added = next(f for f in after if f["StoragePath"] not in before)
    assert read_abf_file(new, added) == b"abc" * 100 and added["SizeFromLog"] == 300
    assert read_metadata_sqlite(new) == read_metadata_sqlite(abf)


def test_calculated_table(alias):
    files_before = {f["Path"] for f in list_abf_files(_abf(alias))}
    r = inc.add_calculated_table(alias, "By Country", 'SUMMARIZECOLUMNS(Region[Country], "Amount", SUM(Sales[Amount]))')
    assert r["rows"] == 2 and set(r["read_tables"]) == {"Region", "Sales"}
    assert files_before < {f["Path"] for f in list_abf_files(_abf(alias))}
    meta = json.loads(server.pbix_datamodel_query_metadata(
        alias, "SELECT t.SystemFlags, p.Type FROM [Table] t JOIN Partition p ON p.TableID = t.ID "
               "WHERE t.Name = 'By Country'"))["message"]
    assert meta.splitlines()[-1].replace(" ", "") == "2|2"  # calculated table + calculated partition
    server.pbix_datamodel_add_measure(alias, "By Country", "BC", "SUM('By Country'[Amount])")
    assert _value(alias, "BC") == _value(alias, "Total") == 23.0
    _no_errors(alias)
    with pytest.raises(inc.IncrementalError, match="already exists"):
        inc.add_calculated_table(alias, "by country", "Region")


def test_calculated_column_including_related(alias):
    inc.add_calculated_column(alias, "Sales", "Double", "Sales[Amount] * 2")
    inc.add_calculated_column(alias, "Sales", "Region name", "RELATED(Region[Name])")
    rows = json.loads(server.pbix_get_table_data(alias, "Sales"))["message"]
    assert "North" in rows and "South" in rows and "20" in rows
    server.pbix_datamodel_add_measure(alias, "Sales", "D", "SUM(Sales[Double])")
    assert _value(alias, "D") == 46.0
    groups = json.loads(server.pbix_evaluate_dax_grouped(alias, "Total", "Sales.Region name"))["data"]["groups"]
    assert {g["key"]["Region name"]: g["values"]["Total"] for g in groups} == {"North": 15.0, "South": 7.0, "East": 1.0}
    kinds = json.loads(server.pbix_datamodel_query_metadata(
        alias, "SELECT ExplicitName, Type, ExplicitDataType FROM [Column] WHERE Type = 2"))["message"]
    assert "Double | 2 | 1" in kinds and "Region name | 2 | 1" in kinds
    from pbix_mcp.model_audit import _model

    pos = sorted(r["p"] for r in _model(server._ensure_open(alias))._query_metadata(
        "SELECT cs.StoragePosition p FROM [Column] c JOIN ColumnStorage cs ON cs.ID = c.ColumnStorageID "
        "JOIN [Table] t ON t.ID = c.TableID WHERE t.Name = 'Sales'"))
    assert pos == list(range(len(pos)))  # each new column at the end, no position shared
    _no_errors(alias)
    with pytest.raises(inc.IncrementalError, match="already has a column"):
        inc.add_calculated_column(alias, "Sales", "amount", "1")


def test_relationship_index_and_cross_type_keys(alias):
    # Sales[Code] is text, Codes[Key] an integer: Power BI matches "1" to 1.
    r = inc.add_relationship(alias, "Sales", "Code", "Codes", "Key")
    assert r["active"] and r["unmatched"] == 1  # "9" has no code
    abf = _abf(alias)
    files = [f for f in list_abf_files(abf) if f["Path"].startswith("R$Sales") and "Code" not in f["Path"][:3]]
    idx_files = [f for f in list_abf_files(abf) if f["Path"].startswith("R$") and f["Path"].endswith(".idf")]
    newest = max(idx_files, key=lambda f: f["m_cbOffsetHeader"])
    meta = next(f for f in list_abf_files(abf) if f["Path"] == newest["Path"] + "meta")
    stored = _nosplit(read_abf_file(abf, newest), read_abf_file(abf, meta))
    expected = inc.relationship_index(inc.Model(alias), "Sales", "Code", "Codes", "Key")["index"]
    assert stored == expected
    # dictionary order "1", "2", "9" -> Codes storage rows 2, 1, none
    assert stored[3:] == [2, 1, 0]
    assert files is not None
    server.pbix_datamodel_add_measure(alias, "Sales", "Coded", "CALCULATE(SUM(Sales[Amount]), Codes[Label] = \"one\")")
    assert _value(alias, "Coded") == 17.0
    _no_errors(alias)
    with pytest.raises(inc.IncrementalError, match="already related"):
        inc.add_relationship(alias, "Sales", "Code", "Codes", "Key")


def test_relationship_refuses_non_unique_one_side_and_goes_inactive_on_ambiguity(alias):
    with pytest.raises(inc.IncrementalError, match="must be unique"):
        inc.add_relationship(alias, "Region", "Country", "Sales", "Code")
    inc.add_calculated_table(alias, "Countries", 'DISTINCT(Region[Country])')
    first = inc.add_relationship(alias, "Region", "Country", "Countries", "Country")
    assert first["active"]
    inc.add_calculated_table(alias, "Regions2", 'SELECTCOLUMNS(Region, "RegionID", Region[RegionID])')
    inc.add_relationship(alias, "Sales", "RegionID", "Regions2", "RegionID")  # Sales->Regions2 fine
    second = inc.add_relationship(alias, "Regions2", "RegionID", "Region", "RegionID")
    assert not second["active"] and "INACTIVE" in second["message"]  # Sales->Region already active


def test_edits_survive_save_and_reopen(alias, tmp_path):
    inc.add_calculated_table(alias, "Two", 'SUMMARIZECOLUMNS(Region[Name], "N", COUNTROWS(Sales))')
    inc.add_calculated_column(alias, "Region", "Upper", "UPPER(Region[Name])")
    out = str(tmp_path / "saved.pbix")
    assert json.loads(server.pbix_save(alias, out))["success"]
    name = f"re_{uuid.uuid4().hex[:6]}"
    server.pbix_open(out, name)
    try:
        assert "NORTH" in json.loads(server.pbix_get_table_data(name, "Region"))["message"]
        assert "Two" in json.loads(server.pbix_list_tables(name))["message"]
        with zipfile.ZipFile(out) as z:
            assert "DataModel" in z.namelist()
    finally:
        server.pbix_close(name, force=True)


def test_loaded_dax_context_is_patched_not_reloaded(alias):
    """A large model's context takes minutes to load; edits patch it, with results equal to a reload."""
    _value(alias, "Total")  # load the context
    inc.add_calculated_table(alias, "ByCountry", 'SUMMARIZECOLUMNS(Region[Country], "Amt", SUM(Sales[Amount]))')
    inc.add_calculated_column(alias, "Sales", "Size", 'IF(Sales[Amount] > 6, "Big", "Small")')
    assert alias in server._dax_cache
    measures = {"A": "SUM(ByCountry[Amt])", "B": 'CALCULATE(COUNTROWS(Sales), Sales[Size] = "Big")',
                "C": 'CALCULATE([Total], Region[Country] = "KG")'}
    for m, e in measures.items():
        server.pbix_datamodel_add_measure(alias, "Sales", m, e)
    warm = {m: _value(alias, m) for m in measures}
    grouped_warm = json.loads(server.pbix_evaluate_dax_grouped(alias, "Total", "Sales.Size"))["data"]["groups"]
    server._dax_cache.pop(alias)
    assert warm == {m: _value(alias, m) for m in measures} == {"A": 23.0, "B": 2, "C": 16.0}
    assert grouped_warm == json.loads(server.pbix_evaluate_dax_grouped(alias, "Total", "Sales.Size"))["data"]["groups"]
