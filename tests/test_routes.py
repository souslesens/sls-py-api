from pathlib import Path
from unittest.mock import Mock

import requests
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from rdflib import Graph, URIRef, Literal
from rdflib.namespace import DC

import sls_api
from sls_api.app import DB_DRIVER_MAP
from sls_api.users import User

client = TestClient(sls_api.app)

AUTH = {"Authorization": "Bearer token"}

SOURCE = "test_rw"


def make_user(readwrite: bool = True):
    user = User(groups=[], id="1", login="alice")
    access = "readwrite" if readwrite else "read"
    user.set_sources({SOURCE: {"accessControl": access}})
    return user


@pytest.fixture(autouse=True)
def mock_sls(monkeypatch):
    user = make_user()
    monkeypatch.setattr(sls_api.app, "get_user_from_token", Mock(return_value=user))
    monkeypatch.setattr(
        sls_api.app, "add_sources_for_user", Mock(side_effect=lambda u: u)
    )
    return user


def test_health():
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    assert resp.json() == {"health": "ok"}


def test_verify_token_invalid_format():
    resp = client.get(
        "/api/v1/rdf/graph",
        params={"source": SOURCE},
        headers={"Authorization": "not-a-header"},
    )
    assert resp.status_code == 400


def test_verify_token_wrong_scheme():
    resp = client.get(
        "/api/v1/rdf/graph",
        params={"source": SOURCE},
        headers={"Authorization": "Basic token"},
    )
    assert resp.status_code == 405


def test_verify_token_unauthorized(monkeypatch):
    monkeypatch.setattr(sls_api.app, "get_user_from_token", Mock(return_value=None))
    resp = client.get("/api/v1/rdf/graph", params={"source": SOURCE}, headers=AUTH)
    assert resp.status_code == 401


def test_convert_rdf_format(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "convert_rdf_format", Mock(return_value="<a> <b> <c> .")
    )
    resp = client.post(
        "/api/v1/rdf/convert",
        headers=AUTH,
        files={"data": ("graph.nt", b"<a> <b> <c> .", "application/n-triples")},
    )
    assert resp.status_code == 200
    assert resp.json() == {"data": "<a> <b> <c> ."}


def test_post_rdf_graph(monkeypatch):
    monkeypatch.setattr(
        sls_api.app,
        "upload_rdf_graph",
        Mock(return_value=(True, True)),
    )
    resp = client.post(
        "/api/v1/rdf/graph",
        headers=AUTH,
        data={"last": "true", "clean": "false", "source": SOURCE},
        files={"data": ("graph.nt", b"<a> <b> <c> .", "application/n-triples")},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["has_blank_nodes"] is True
    assert body["blank_nodes_converted"] is True


def test_post_rdf_graph_forbidden(monkeypatch):
    forbidden_user = make_user(readwrite=False)
    monkeypatch.setattr(
        sls_api.app, "add_sources_for_user", Mock(side_effect=lambda u: forbidden_user)
    )
    resp = client.post(
        "/api/v1/rdf/graph",
        headers=AUTH,
        data={"last": "true", "clean": "false", "source": SOURCE},
        files={"data": ("graph.nt", b"<a> <b> <c> .", "application/n-triples")},
    )
    assert resp.status_code == 401


def test_delete_rdf_graph(monkeypatch):
    monkeypatch.setattr(sls_api.app, "delete_graph", Mock())
    resp = client.delete("/api/v1/rdf/graph", headers=AUTH, params={"source": SOURCE})
    assert resp.status_code == 200
    assert resp.json() == {"message": f"{SOURCE} deleted"}


def test_get_rdf_graph_v1(monkeypatch):
    def fake_get_rdf_graph(user, tmpfile, source, **kwargs):
        tmpfile.write_text("hello world")

    monkeypatch.setattr(sls_api.app, "get_rdf_graph", fake_get_rdf_graph)
    resp = client.get("/api/v1/rdf/graph", headers=AUTH, params={"source": SOURCE})
    assert resp.status_code == 200
    body = resp.json()
    assert body["data"] == "hello world"
    assert body["next_offset"] is None


def test_get_rdf_graph_v1_invalid_identifier():
    resp = client.get(
        "/api/v1/rdf/graph",
        headers=AUTH,
        params={"source": SOURCE, "identifier": "../../etc/passwd"},
    )
    assert resp.status_code == 400


def test_get_rdf_graph_v2(monkeypatch):
    graph = Graph()
    graph.add(
        (URIRef("http://example.org/s1"), URIRef("http://example.org/p"), Literal("a"))
    )
    graph.add(
        (URIRef("http://example.org/s2"), URIRef("http://example.org/p"), Literal("b"))
    )
    monkeypatch.setattr(
        sls_api.app, "get_sls_config", Mock(return_value={"sparqlDownloadLimit": 100})
    )
    monkeypatch.setattr(sls_api.app, "_get_graph_size", Mock(return_value=2))
    monkeypatch.setattr(
        sls_api.app, "get_subgraph_from_endpoint", Mock(return_value=graph)
    )
    monkeypatch.setattr(sls_api.app, "get_source_owner", Mock(return_value="owner"))
    monkeypatch.setattr(
        sls_api.app,
        "gen_contributor_triple",
        Mock(
            return_value=(
                URIRef("http://example.org/graph"),
                DC.contributor,
                Literal("owner"),
            )
        ),
    )
    monkeypatch.setattr(sls_api.app, "ask", Mock(return_value=False))
    resp = client.get("/api/v2/rdf/graph", headers=AUTH, params={"source": SOURCE})
    assert resp.status_code == 200
    body = resp.json()
    assert body["graph_size"] == 2
    assert body["next_offset"] is None
    assert "http://example.org/s1" in body["data"]


def make_admin():
    user = User(groups=["admin"], id="2", login="root")
    user.set_sources({SOURCE: {"accessControl": "readwrite"}})
    return user


def _csv_request():
    return dict(
        headers=AUTH,
        data={"database": "pg_assets", "table": "assets"},
        files={"data": ("assets.csv", b"a,b\n1,2\n", "text/csv")},
    )


def test_db_driver_map():
    assert DB_DRIVER_MAP["pg"] == "postgres"
    assert DB_DRIVER_MAP["postgres"] == "postgres"
    assert DB_DRIVER_MAP["sqlserver"] == "mssql"
    assert DB_DRIVER_MAP["mysql"] == "mysql"
    assert DB_DRIVER_MAP["oracle"] == "oracle"


def test_csv_to_db_forbidden_for_non_admin():
    resp = client.post("/api/v1/csv-to-db", **_csv_request())
    assert resp.status_code == 403


def test_csv_to_db_success(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock(return_value=["assets"])
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["data"] = {"database": "pg_assets", "table": "assets", "delimiter": ";"}
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 200
    assert resp.json() == {
        "database": "pg_assets",
        "table": "assets",
        "tables": ["assets"],
        "status": "loaded",
    }
    load.assert_called_once()
    args = load.call_args.args
    assert args[1] == "pg_assets"
    assert args[2] == "assets"
    assert args[4] == ";"
    assert load.call_args.kwargs["sheet"] is None
    assert load.call_args.kwargs["sheets"] == []
    assert load.call_args.kwargs["all_sheets"] is False
    assert Path(args[3]).suffix == ".csv"


def test_csv_to_db_passes_sheet_name(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock(return_value=["assets"])
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["files"] = {"data": ("assets.xlsx", b"a,b\n1,2\n", "application/vnd.ms-excel")}
    req["data"] = {"database": "pg_assets", "table": "assets", "sheet": "2"}
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 200
    assert load.call_args.kwargs["sheet"] == "2"
    assert load.call_args.kwargs["sheets"] == []


def test_csv_to_db_passes_sheet_index(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock(return_value=["assets"])
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["files"] = {"data": ("assets.xlsx", b"a,b\n1,2\n", "application/vnd.ms-excel")}
    req["data"] = {"database": "pg_assets", "table": "assets", "sheet_index": "2"}
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 200
    assert load.call_args.kwargs["sheet"] == 2
    assert load.call_args.kwargs["sheets"] == []


def test_csv_to_db_passes_sheets_list(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock(return_value=["ventes_2024", "bilan"])
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["files"] = {"data": ("assets.xlsx", b"a,b\n1,2\n", "application/vnd.ms-excel")}
    req["data"] = {
        "database": "pg_assets",
        "table": "assets",
        "sheets": ["2024", "2025"],
    }
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 200
    assert resp.json()["tables"] == ["ventes_2024", "bilan"]
    assert resp.json()["table"] is None
    assert load.call_args.kwargs["sheet"] is None
    assert load.call_args.kwargs["sheets"] == ["2024", "2025"]
    assert load.call_args.kwargs["all_sheets"] is False


def test_csv_to_db_multi_sheets_without_table(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock(return_value=["a", "b"])
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["files"] = {"data": ("assets.xlsx", b"a,b\n1,2\n", "application/vnd.ms-excel")}
    req["data"] = {"database": "pg_assets", "sheets": ["2024"]}
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 200
    assert load.call_args.kwargs["sheets"] == ["2024"]
    assert load.call_args.args[2] is None
    assert resp.json()["table"] is None


def test_csv_to_db_passes_sheet_indices(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock(return_value=["2024", "2025"])
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["files"] = {"data": ("assets.xlsx", b"a,b\n1,2\n", "application/vnd.ms-excel")}
    req["data"] = {"database": "pg_assets", "table": "assets", "sheet_indices": [1, 2]}
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 200
    assert load.call_args.kwargs["sheets"] == [1, 2]


def test_csv_to_db_mixes_sheet_names_and_indices(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock(return_value=["2024", "2"])
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["files"] = {"data": ("assets.xlsx", b"a,b\n1,2\n", "application/vnd.ms-excel")}
    req["data"] = {
        "database": "pg_assets",
        "table": "assets",
        "sheets": ["2024"],
        "sheet_indices": ["2"],
    }
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 200
    assert load.call_args.kwargs["sheets"] == ["2024", 2]


def test_csv_to_db_passes_sheet_tables(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock(return_value=["ventes_2024", "bilan"])
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["files"] = {"data": ("assets.xlsx", b"a,b\n1,2\n", "application/vnd.ms-excel")}
    req["data"] = {
        "database": "pg_assets",
        "table": "assets",
        "sheets": ["2024", "2025"],
        "sheet_tables": '{"2025": "bilan"}',
    }
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 200
    assert load.call_args.kwargs["sheet_tables"] == {"2025": "bilan"}


def test_csv_to_db_sheet_tables_empty_when_absent(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock(return_value=["ventes_2024"])
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["files"] = {"data": ("assets.xlsx", b"a,b\n1,2\n", "application/vnd.ms-excel")}
    req["data"] = {"database": "pg_assets", "sheets": ["2024"]}
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 200
    assert load.call_args.kwargs["sheet_tables"] == {}


def test_csv_to_db_sheet_tables_invalid_json(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock()
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["files"] = {"data": ("assets.xlsx", b"a,b\n1,2\n", "application/vnd.ms-excel")}
    req["data"] = {"database": "pg_assets", "sheets": ["2024"], "sheet_tables": "nope"}
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 400
    load.assert_not_called()


def test_csv_to_db_sheet_tables_requires_multi(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock()
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["data"] = {
        "database": "pg_assets",
        "table": "assets",
        "sheet_tables": '{"2025": "bilan"}',
    }
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 400
    load.assert_not_called()


def test_csv_to_db_all_sheets(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock(return_value=["a", "b"])
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["files"] = {"data": ("assets.xlsx", b"a,b\n1,2\n", "application/vnd.ms-excel")}
    req["data"] = {"database": "pg_assets", "table": "assets", "all_sheets": "true"}
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 200
    assert resp.json()["tables"] == ["a", "b"]
    assert load.call_args.kwargs["all_sheets"] is True
    assert load.call_args.kwargs["sheets"] == []


def test_csv_to_db_rejects_sheet_and_sheet_index(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock()
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["data"] = {
        "database": "pg_assets",
        "table": "assets",
        "sheet": "Feuil1",
        "sheet_index": "2",
    }
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 400
    load.assert_not_called()


def test_csv_to_db_rejects_single_with_multi(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock()
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["files"] = {"data": ("assets.xlsx", b"a,b\n1,2\n", "application/vnd.ms-excel")}
    req["data"] = {
        "database": "pg_assets",
        "table": "assets",
        "sheet": "Feuil1",
        "sheets": ["2024"],
    }
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 400
    load.assert_not_called()


def test_csv_to_db_rejects_sheets_with_all_sheets(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock()
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["files"] = {"data": ("assets.xlsx", b"a,b\n1,2\n", "application/vnd.ms-excel")}
    req["data"] = {
        "database": "pg_assets",
        "table": "assets",
        "sheets": ["2024"],
        "all_sheets": "true",
    }
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 400
    load.assert_not_called()


def test_csv_to_db_requires_table_for_single_sheet(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock()
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["data"] = {"database": "pg_assets"}
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 400
    load.assert_not_called()


def test_csv_to_db_sheet_selection_requires_xlsx(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock()
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["data"] = {"database": "pg_assets", "table": "assets", "sheets": ["2024"]}
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 400
    load.assert_not_called()


def test_csv_to_db_single_sheet_entry_requires_xlsx(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock()
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["data"] = {"database": "pg_assets", "table": "assets", "sheet": "Feuil1"}
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 400
    load.assert_not_called()


def test_csv_to_db_empty_sheet_ignored(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock(return_value=["assets"])
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["data"] = {"database": "pg_assets", "table": "assets", "sheet": ""}
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 200
    assert load.call_args.kwargs["sheet"] is None


def test_load_csv_to_database_returns_planned_tables(monkeypatch, tmp_path):
    monkeypatch.setattr(
        sls_api.app,
        "get_database",
        Mock(
            return_value={
                "driver": "pg",
                "host": "h",
                "port": 1,
                "user": "u",
                "password": "p",
                "database": "d",
            }
        ),
    )
    monkeypatch.setattr("csv_to_db_py.load_csv_to_db", Mock())
    monkeypatch.setattr(
        "csv_to_db_py.core.build_load_plan",
        Mock(
            return_value=[
                ("f.xlsx", "2024", "ventes_2024"),
                ("f.xlsx", "2025", "bilan"),
            ]
        ),
    )
    tables = sls_api.app.load_csv_to_database(
        make_admin(), "pg_assets", None, tmp_path / "f.xlsx", sheets=["2024", "2025"]
    )
    assert tables == ["ventes_2024", "bilan"]


def test_load_csv_to_database_passes_sheet_tables(monkeypatch, tmp_path):
    monkeypatch.setattr(
        sls_api.app,
        "get_database",
        Mock(
            return_value={
                "driver": "pg",
                "host": "h",
                "port": 1,
                "user": "u",
                "password": "p",
                "database": "d",
            }
        ),
    )
    load = Mock()
    monkeypatch.setattr("csv_to_db_py.load_csv_to_db", load)
    monkeypatch.setattr("csv_to_db_py.core.build_load_plan", Mock(return_value=[]))
    sls_api.app.load_csv_to_database(
        make_admin(),
        "pg_assets",
        None,
        tmp_path / "f.xlsx",
        sheets=["2024", "2025"],
        sheet_tables={"2025": "bilan"},
    )
    assert load.call_args.args[0]["sheet_tables"] == {"2025": "bilan"}


def test_load_csv_to_database_omits_sheet_tables_when_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(
        sls_api.app,
        "get_database",
        Mock(
            return_value={
                "driver": "pg",
                "host": "h",
                "port": 1,
                "user": "u",
                "password": "p",
                "database": "d",
            }
        ),
    )
    load = Mock()
    monkeypatch.setattr("csv_to_db_py.load_csv_to_db", load)
    monkeypatch.setattr("csv_to_db_py.core.build_load_plan", Mock(return_value=[]))
    sls_api.app.load_csv_to_database(
        make_admin(), "pg_assets", None, tmp_path / "f.xlsx", sheets=["2024"]
    )
    assert "sheet_tables" not in load.call_args.args[0]


def test_load_csv_to_database_surfaces_plan_value_error(monkeypatch, tmp_path):
    monkeypatch.setattr(
        sls_api.app,
        "get_database",
        Mock(
            return_value={
                "driver": "pg",
                "host": "h",
                "port": 1,
                "user": "u",
                "password": "p",
                "database": "d",
            }
        ),
    )
    monkeypatch.setattr("csv_to_db_py.load_csv_to_db", Mock())
    monkeypatch.setattr(
        "csv_to_db_py.core.build_load_plan",
        Mock(
            side_effect=ValueError(
                "Plusieurs chargements ciblent la table 'ventes_2024'"
            )
        ),
    )
    with pytest.raises(HTTPException) as exc:
        sls_api.app.load_csv_to_database(
            make_admin(), "pg_assets", None, tmp_path / "f.xlsx", sheets=["2024"]
        )
    assert exc.value.status_code == 400


def test_load_csv_to_database_surfaces_load_value_error(monkeypatch, tmp_path):
    monkeypatch.setattr(
        sls_api.app,
        "get_database",
        Mock(
            return_value={
                "driver": "pg",
                "host": "h",
                "port": 1,
                "user": "u",
                "password": "p",
                "database": "d",
            }
        ),
    )
    monkeypatch.setattr(
        "csv_to_db_py.load_csv_to_db",
        Mock(side_effect=ValueError("Feuille '2024' introuvable")),
    )
    monkeypatch.setattr(
        "csv_to_db_py.core.build_load_plan",
        Mock(return_value=[("f.xlsx", "2024", "ventes_2024")]),
    )
    with pytest.raises(HTTPException) as exc:
        sls_api.app.load_csv_to_database(
            make_admin(), "pg_assets", None, tmp_path / "f.xlsx", sheets=["2024"]
        )
    assert exc.value.status_code == 400


def test_csv_to_db_preserves_xlsx_suffix(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock(return_value=["assets"])
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["files"] = {"data": ("assets.xlsx", b"a,b\n1,2\n", "application/vnd.ms-excel")}
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 200
    assert Path(load.call_args.args[3]).suffix == ".xlsx"


def test_csv_to_db_falls_back_to_csv_without_suffix(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock(return_value=["assets"])
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["files"] = {"data": ("assets", b"a,b\n1,2\n", "text/csv")}
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 200
    assert Path(load.call_args.args[3]).suffix == ".csv"


def test_csv_to_db_unsupported_extension_rejected(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    load = Mock(return_value=["assets"])
    monkeypatch.setattr(sls_api.app, "load_csv_to_database", load)
    req = _csv_request()
    req["files"] = {"data": ("assets.xls", b"a,b\n1,2\n", "application/vnd.ms-excel")}
    resp = client.post("/api/v1/csv-to-db", **req)
    assert resp.status_code == 400
    load.assert_not_called()


def test_csv_to_db_unknown_database(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    monkeypatch.setattr(
        sls_api.app,
        "get_database",
        Mock(side_effect=HTTPException(status_code=404, detail="not found")),
    )
    resp = client.post("/api/v1/csv-to-db", **_csv_request())
    assert resp.status_code == 404


def test_csv_to_db_surfaces_load_error(monkeypatch):
    monkeypatch.setattr(
        sls_api.app, "get_user_from_token", Mock(return_value=make_admin())
    )
    monkeypatch.setattr(
        sls_api.app,
        "load_csv_to_database",
        Mock(side_effect=RuntimeError("connection refused")),
    )
    resp = client.post("/api/v1/csv-to-db", **_csv_request())
    assert resp.status_code == 500
    assert resp.json()["detail"] == "connection refused"


def test_get_database_not_found(monkeypatch):
    monkeypatch.setattr(
        requests, "get", Mock(return_value=Mock(status_code=404, ok=False))
    )
    with pytest.raises(HTTPException) as exc:
        sls_api.app.get_database(make_admin(), "missing")
    assert exc.value.status_code == 404


def test_get_database_upstream_error(monkeypatch):
    monkeypatch.setattr(
        requests, "get", Mock(return_value=Mock(status_code=500, ok=False))
    )
    with pytest.raises(HTTPException) as exc:
        sls_api.app.get_database(make_admin(), "pg_assets")
    assert exc.value.status_code == 502
