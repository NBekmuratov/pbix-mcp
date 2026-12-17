"""Removing unused columns from the Power Query step and the model in one edit."""

from __future__ import annotations

import json

import pytest

from pbix_mcp import authoring as a
from pbix_mcp import column_removal as cr
from pbix_mcp import server


@pytest.mark.parametrize("m, last", [
    ('let\n    Source = X,\n    #"Changed Type" = T(Source) // note\nin\n    #"Changed Type"', '#"Changed Type"'),
    ('let Source = Value.NativeQuery(D, "select 1 as ""in"" -- let", null, [EnableFolding=true]),\n'
     '  x = let a = 1 in a\nin Source', "Source"),
    ('let\n  S = 1 /* in */\nin\n  S // end', "S // end"),
])
def test_remove_step_is_appended_after_the_last_step(m, last):
    out = cr.add_remove_step(m, ["a", 'q"b'])
    assert out.endswith('in\n    #"Removed Unused Columns"')
    assert '#"Removed Unused Columns" = Table.RemoveColumns(' in out
    assert '{"a", "q""b"})' in out
    assert last.split(" //")[0] in out.split("Table.RemoveColumns(")[1]
    assert cr._scan(out) is not None


def test_remove_step_wraps_a_bare_expression_and_picks_a_free_name():
    out = cr.add_remove_step('Csv.Document(File.Contents("x"))', ["a"])
    assert out.startswith("let\n") and cr._scan(out) is not None
    again = cr.add_remove_step(out, ["b"])
    assert again.endswith('#"Removed Unused Columns 2"')


def test_folding_note():
    assert "folds into the SQL" in cr.folding_note(
        'Value.NativeQuery(PostgreSQL.Database("h", "d"), "select *", null, [EnableFolding = true])')
    assert "after the database sends" in cr.folding_note('Value.NativeQuery(S, "select *")')


def test_abf_file_removal_keeps_every_other_file(tmp_path):
    import zipfile

    from pbix_mcp.builder import PBIXBuilder
    from pbix_mcp.formats.abf_append import remove_files_from_abf
    from pbix_mcp.formats.abf_rebuild import list_abf_files, read_abf_file
    from pbix_mcp.formats.datamodel_roundtrip import decompress_datamodel

    b = PBIXBuilder("F")
    b.add_table("T", [{"name": "a", "data_type": "Int64"}, {"name": "b", "data_type": "String"}],
                rows=[{"a": 1, "b": "x"}, {"a": 2, "b": "y"}])
    b.save(str(tmp_path / "f.pbix"))
    abf = decompress_datamodel(zipfile.ZipFile(tmp_path / "f.pbix").read("DataModel"))
    files = list_abf_files(abf)
    drop = {f["Path"] for f in files if ".dictionary" in f["Path"]}
    assert drop
    out = remove_files_from_abf(abf, drop)
    kept = {f["Path"]: read_abf_file(out, f) for f in list_abf_files(out)}
    assert set(kept) == {f["Path"] for f in files} - drop
    assert all(kept[f["Path"]] == read_abf_file(abf, f) for f in files if f["Path"] in kept)
    assert len(out) < len(abf)
    with pytest.raises(ValueError):
        remove_files_from_abf(abf, {"no such file"})


@pytest.fixture
def model(tmp_path):
    from pbix_mcp.builder import PBIXBuilder

    b = PBIXBuilder("Rm")
    b.add_table("Branches", [{"name": "BranchID", "data_type": "Int64"}, {"name": "Region", "data_type": "String"},
                             {"name": "Manager", "data_type": "String"}],
                rows=[{"BranchID": i, "Region": f"R{i % 3}", "Manager": f"M{i}"} for i in range(1, 8)])
    b.add_table("Loans", [{"name": "BranchID", "data_type": "Int64"}, {"name": "Amount", "data_type": "Double"},
                          {"name": "Comment", "data_type": "String"}, {"name": "Officer", "data_type": "String"}],
                rows=[{"BranchID": i % 7 + 1, "Amount": float(i), "Comment": f"c{i}", "Officer": f"o{i % 4}"}
                      for i in range(40)])
    b.add_relationship("Loans", "BranchID", "Branches", "BranchID")
    b.add_measure("Loans", "Total Loans", "SUM(Loans[Amount])")
    b.add_page("Page 1")
    path = tmp_path / "rm.pbix"
    b.save(str(path))
    server.pbix_open(str(path), "rm")
    assert json.loads(a.pbix_add_chart("rm", 0, "bar", values="[Total Loans]", category="Branches[Region]"))["success"]
    yield tmp_path
    server.pbix_close("rm", force=True)


def test_preview_changes_nothing(model):
    out = json.loads(a.pbix_remove_unused_columns("rm"))
    assert out["success"] and out["data"]["applied"] is False and out["data"]["columns"] == 3
    assert "Loans: Comment" in out["message"] and "Table.RemoveColumns" in out["message"]
    assert json.loads(a.pbix_remove_unused_columns("rm"))["data"]["columns"] == 3


def test_used_columns_are_refused(model):
    out = json.loads(a.pbix_remove_unused_columns("rm", columns="Branches[Region], Loans[Comment]"))
    assert out["data"]["columns"] == 1
    assert "Branches[Region]: not an unused column" in out["message"]


def test_remove_round_trip(model):
    before = json.loads(server.pbix_evaluate_dax("rm", "Total Loans"))["results"][0]["value"]
    out = json.loads(a.pbix_remove_unused_columns("rm", apply=True))
    assert out["success"] and out["data"]["applied"], out
    saved = model / "rm_out.pbix"
    assert json.loads(server.pbix_save("rm", str(saved), overwrite=True, backup=False))["success"]
    server.pbix_open(str(saved), "rm2")
    try:
        assert json.loads(server.pbix_evaluate_dax("rm2", "Total Loans"))["results"][0]["value"] == before
        doctor = server.pbix_doctor("rm2")
        assert "❌" not in doctor and "No orphaned references" in doctor
        from pbix_mcp.model_audit import _model
        r = _model(server._ensure_open("rm2"))
        cols = {(x["t"], x["c"]) for x in r._query_metadata(
            "SELECT t.Name t, COALESCE(c.ExplicitName, c.InferredName) c FROM [Column] c JOIN [Table] t "
            "ON t.ID = c.TableID WHERE c.Type <> 3 AND t.SystemFlags = 0")}
        assert {("Loans", "Comment"), ("Loans", "Officer"), ("Branches", "Manager")}.isdisjoint(cols)
        assert {("Loans", "Amount"), ("Branches", "Region"), ("Loans", "BranchID")} <= cols
        q = r._query_metadata("SELECT p.QueryDefinition q FROM Partition p JOIN [Table] t ON t.ID = p.TableID "
                              "WHERE t.Name = 'Loans'")[0]["q"]
        assert 'Table.RemoveColumns(' in q and '"Comment"' in q and '"Officer"' in q
        for tid in {x["TableID"] for x in r._query_metadata("SELECT TableID FROM [Column]")}:
            pos = sorted(x["p"] for x in r._query_metadata(
                "SELECT cs.StoragePosition p FROM [Column] c JOIN ColumnStorage cs ON cs.ID = c.ColumnStorageID "
                f"WHERE c.TableID = {tid}"))
            assert pos == list(range(len(pos)))
        rows = json.loads(server.pbix_query_table("rm2", "Loans", max_rows=100))
        assert rows["success"] and "Comment" not in json.dumps(rows)
        assert json.loads(a.pbix_remove_unused_columns("rm2"))["data"]["columns"] == 0
    finally:
        server.pbix_close("rm2", force=True)
