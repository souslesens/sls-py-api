import re
import tempfile
from pathlib import Path
from typing import Annotated, Literal
from tempfile import gettempdir

from fastapi import Depends, Form, Header, HTTPException, UploadFile
from fastapi.staticfiles import StaticFiles
from pydantic import TypeAdapter, ValidationError
from ulid import ULID

from sls_api.typing import ResponseConvert, RdfFormat, SlsRdfFormat
from sls_api.app import App
import mimetypes

tags_metadata = [
    {"name": "misc", "description": ""},
    {"name": "rdf", "description": "RDF related routes"},
    {"name": "convert", "description": "Convert RDF serialization formats"},
    {"name": "databases", "description": "Load CSV files into SousLeSens databases"},
]


app = App(openapi_tags=tags_metadata)

SheetTablesAdapter = TypeAdapter(dict[str, str])


async def verify_token(authorization: Annotated[str, Header()]):
    output = app.regexp["authorization_pattern"].match(authorization)
    if output is None:
        raise HTTPException(
            status_code=400, detail="The specified Authorization is not valid"
        )

    if not output.group("scheme") == "Bearer":
        raise HTTPException(
            status_code=405, detail="The only authorized auth scheme is Bearer"
        )
    token = output.group("token")
    user = app.get_user_from_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="You are not authorized")
    user.token = token
    return user


@app.get("/api/v1/health", tags=["misc"])
def health():
    return {"health": "ok"}


tmp_dir = Path(tempfile.gettempdir())
tmp_graph_dir = tmp_dir / Path("sls_api")
tmp_graph_dir.mkdir(parents=True, exist_ok=True)
app.mount("/files", StaticFiles(directory=tmp_graph_dir))


@app.post("/api/v1/rdf/convert", tags=["convert"])
def convert_rdf_format(
    _: Annotated[dict, Depends(verify_token)],
    data: UploadFile,
    input_format: Literal[RdfFormat, SlsRdfFormat] = "sls",
    output_format: Literal[RdfFormat] = "turtle",
) -> ResponseConvert:
    raw_data = data.file.read()
    result = app.convert_rdf_format(raw_data, input_format, output_format)

    return {"data": result}


@app.post("/api/v1/csv-to-db", tags=["databases"])
def csv_to_db(
    user: Annotated[dict, Depends(verify_token)],
    data: UploadFile,
    database: Annotated[str, Form()],
    table: Annotated[str | None, Form()] = None,
    delimiter: Annotated[str, Form()] = ",",
    sheet: Annotated[str | None, Form()] = None,
    sheet_index: Annotated[int | None, Form(ge=1)] = None,
    sheets: Annotated[list[str], Form()] = [],
    sheet_indices: Annotated[list[int], Form()] = [],
    all_sheets: Annotated[bool, Form()] = False,
    sheet_tables: Annotated[str, Form()] = "",
):
    try:
        if not user.is_admin():
            raise HTTPException(status_code=403, detail="Admin privileges required")

        single = (sheet or None) is not None or sheet_index is not None
        multi = bool(sheets) or bool(sheet_indices) or all_sheets
        sheet = sheet or None
        if sheet is not None and sheet_index is not None:
            raise HTTPException(
                status_code=400,
                detail="Provide either sheet or sheet_index, not both",
            )
        if single and multi:
            raise HTTPException(
                status_code=400,
                detail="Provide either sheet/sheet_index or sheets/sheet_indices/all_sheets, not both",
            )
        if all_sheets and (sheets or sheet_indices):
            raise HTTPException(
                status_code=400,
                detail="all_sheets cannot be combined with sheets or sheet_indices",
            )
        try:
            sheet_tables = (
                SheetTablesAdapter.validate_json(sheet_tables) if sheet_tables else {}
            )
        except ValidationError:
            raise HTTPException(
                status_code=400,
                detail="sheet_tables must be a JSON object of sheet names to table names",
            )
        if sheet_tables and not multi:
            raise HTTPException(
                status_code=400,
                detail="sheet_tables only applies when importing several sheets",
            )
        if not multi and not table:
            raise HTTPException(
                status_code=400,
                detail="table is required unless importing several sheets",
            )
        if multi:
            # The lib ignores 'table' in multi-sheet mode (one table per sheet).
            table = None

        suffix = Path(data.filename or "").suffix.lower()
        if not suffix:
            suffix = ".csv"
        if suffix not in (".csv", ".xlsx"):
            raise HTTPException(
                status_code=400,
                detail="Unsupported file format, use .csv or .xlsx",
            )
        if (single or multi) and suffix != ".xlsx":
            raise HTTPException(
                status_code=400,
                detail="Sheet selection requires an XLSX file",
            )

        tmpfile = Path(gettempdir()) / f"{ULID()}{suffix}"
        with tmpfile.open("wb") as fp:
            fp.write(data.file.read())
        try:
            tables = app.load_csv_to_database(
                user,
                database,
                table,
                tmpfile,
                delimiter,
                sheet=sheet_index if sheet_index is not None else sheet,
                sheets=sheets + sheet_indices,
                all_sheets=all_sheets,
                sheet_tables=sheet_tables,
            )
        finally:
            tmpfile.unlink(missing_ok=True)

        return {
            "database": database,
            "table": table,
            "tables": tables,
            "status": "loaded",
        }
    except Exception as e:
        app.log.exception(e)
        if isinstance(e, HTTPException):
            raise
        # Admin-only route: the upstream loading error is surfaced to the client.
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/v2/rdf/graph", tags=["rdf"])
def get_rdf_graph_2(
    user: Annotated[dict, Depends(verify_token)],
    source: str,
    offset: int = 0,
    skipNamedIndividuals: bool = False,
    withImports: bool = False,
    format: Literal[RdfFormat] = "nt",
):
    try:
        if offset == 0:
            app.cache_clear()

        limit = app.get_sls_config(user.token)["sparqlDownloadLimit"]
        user = app.add_sources_for_user(user)
        if not user.can_read(source):
            raise HTTPException(
                status_code=401, detail=f"Not authorized to read {source}"
            )

        graph_size = app._get_graph_size(user, source, withImports)
        graph = app.get_subgraph_from_endpoint(user, source, limit, offset, withImports)
        if skipNamedIndividuals:
            graph = app.remove_named_individuals_from_graph(graph)

        # get percent and number of triples for logging
        percent = min(int(((offset + limit) * 100 / graph_size)), 100)
        ntriples = limit if offset + limit < graph_size else graph_size - offset
        app.log.info(f"Downloading {source} ({ntriples} triples) ({percent}%)")

        # add contributor and import triples on first offset
        if offset == 0:
            owner = app.get_source_owner(user, source)
            contributor_rdf = app.gen_contributor_triple(user, source, owner)
            if not app.ask(user, source, contributor_rdf):
                graph.add(contributor_rdf)
            if withImports:
                imports = app.get_imports(user, source)
                import_uris = [app.get_source_uri(user, i) for i in imports]
                import_triples = app.gen_import_triples(user, source, import_uris)
                for triple in import_triples:
                    if not app.ask(user, source, triple):
                        graph.add(triple)

        if offset + limit >= graph_size:
            next_offset = None
        else:
            next_offset = offset + limit

        return {
            "graph_size": graph_size,
            "next_offset": next_offset,
            "data": graph.serialize(format=format, encoding="utf-8").decode(),
        }

    except Exception as e:
        app.log.exception(e)
        if isinstance(e, HTTPException):
            raise
        raise HTTPException(status_code=500, detail="Internal server error")


@app.get("/api/v1/rdf/graph", tags=["rdf"])
def get_rdf_graph(
    user: Annotated[dict, Depends(verify_token)],
    source: str,
    identifier: str = "",
    offset: int = 0,
    format: str = "nt",
    skipNamedIndividuals: bool = False,
):
    try:
        app.cache_clear()
        if identifier and not re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", identifier):
            raise HTTPException(status_code=400, detail="Invalid identifier")
        if "/" in format or "\\" in format:
            raise HTTPException(status_code=400, detail="Invalid format")
        limit = app.config.getint("main", "chunk_size") or 1_000_000  # 1MB
        user = app.add_sources_for_user(user)
        if not user.can_read(source):
            raise HTTPException(
                status_code=401, detail=f"Not authorized to read {source}"
            )

        tmpdir = Path(gettempdir())

        # first call, write graph to file
        if not identifier:
            identifier = str(ULID())
            tmpfile = tmpdir.joinpath(f"{identifier}.{format}")
            app.get_rdf_graph(
                user,
                tmpfile,
                source,
                format=format,
                skip_named_individuals=skipNamedIndividuals,
                method=app.config.get("main", "get_rdf_graph_method") or "sparql",
            )
        else:
            tmpfile = tmpdir.joinpath(f"{identifier}.{format}")

        # Get a slice of the file
        data = tmpfile.read_text()
        chunk = data[offset : offset + limit]

        filesize = tmpfile.stat().st_size
        if offset + limit >= filesize:
            next_offset = None
        else:
            next_offset = offset + limit

        return {
            "identifier": identifier,
            "filesize": filesize,
            "next_offset": next_offset,
            "data": chunk,
        }
    except Exception as e:
        app.log.exception(e)
        if isinstance(e, HTTPException):
            raise
        raise HTTPException(status_code=500, detail="Internal server error")


@app.delete("/api/v1/rdf/graph", tags=["rdf"])
def delete_rdf_graph(
    source: str,
    user: Annotated[dict, Depends(verify_token)],
):
    try:
        app.cache_clear()
        user = app.add_sources_for_user(user)
        if not user.can_readwrite(source):
            raise HTTPException(
                status_code=401, detail=f"Not authorized to delete {source}"
            )

        app.delete_graph(
            user,
            source,
            method=app.config.get("main", "delete_rdf_graph_method") or "api",
        )
        return {"message": f"{source} deleted"}
    except Exception as e:
        app.log.exception(e)
        if isinstance(e, HTTPException):
            raise
        raise HTTPException(status_code=500, detail="Internal server error")


@app.post("/api/v1/rdf/graph", tags=["rdf"])
def post_rdf_graph(
    last: Annotated[bool, Form()],
    clean: Annotated[bool, Form()],
    data: UploadFile,
    source: Annotated[str, Form()],
    user: Annotated[dict, Depends(verify_token)],
    identifier: Annotated[str, Form()] = "",
):
    try:
        app.cache_clear()
        user = app.add_sources_for_user(user)
        if not user.can_readwrite(source):
            raise HTTPException(
                status_code=401, detail=f"Not authorized to write {source}"
            )

        if not identifier:
            identifier = str(ULID())
        tmpdir = Path(gettempdir())
        ext = Path(data.filename).suffix
        tmpfile = tmpdir.joinpath(f"{identifier}{ext}")

        if clean:
            tmpfile.unlink()
            return {"identifier": identifier}

        with tmpfile.open("ab") as fp:
            fp.write(data.file.read())
            # detect MIME type of uploaded file
            mimetype = mimetypes.guess_type(tmpfile)[0]
            app.log.info(
                f"Uploaded file '{data.filename}' stored as '{tmpfile.name}' detected MIME type: {mimetype}"
            )

        # ntriples can be uploaded directly
        # last chunk, load data into triplestore
        if mimetype == "application/n-triples" or last:
            had_blank_nodes, blank_nodes_converted = app.upload_rdf_graph(
                user,
                tmpfile,
                source,
                remove_graph=False,
                upload_method=app.config.get("main", "post_rdf_graph_method") or "api",
                delete_method=app.config.get("main", "delete_rdf_graph_method")
                or "api",
            )

            # remove tmpfile
            tmpfile.unlink()

            return {
                "identifier": identifier,
                "has_blank_nodes": had_blank_nodes,
                "blank_nodes_converted": blank_nodes_converted,
            }

        return {"identifier": identifier}
    except Exception as e:
        app.log.exception(e)
        if isinstance(e, HTTPException):
            raise
        raise HTTPException(status_code=500, detail="Internal server error")
