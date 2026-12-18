"""HTTP entry points for local analysis."""

from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, FastAPI, HTTPException, Path, Query, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse

from finchvox.analysis_types import (
    API_PREFIX,
    CURSOR_PATTERN,
    MAX_PAGE_SIZE,
    AnalysisReader,
    AnalysisUnavailable,
    Catalog,
    DatasetName,
    IndexChanged,
    QueryRequest,
    QueryResult,
    QueryTooSlow,
    SpanDetail,
    SpanPage,
)
from finchvox.query_capacity import QueryBusy, QueryCapacity
from finchvox.session import SAFE_SESSION_ID

SessionId = Annotated[str, Path(pattern=f"^{SAFE_SESSION_ID.pattern}$")]
_INDEX_RESPONSES = {
    400: {"description": "Unsupported query field, operator, metric, value, or mismatched cursor."},
    409: {"description": "Analysis evidence changed; restart from the first page."},
    422: {"description": "Invalid request (code invalid_request), or a question that ran past the time limit "
                         "(code query_too_slow)."},
    503: {"description": "Analysis storage is temporarily unavailable."},
}
# The code each /api/v1 error carries next to its message, so a program can tell
# a malformed request from a question that ran too long without reading the text.
_ERROR_CODES = {
    400: "invalid_question", 404: "not_found", 409: "evidence_changed", 422: "invalid_request", 429: "busy",
    503: "analysis_unavailable",
}


class CodedError(HTTPException):
    """An /api/v1 error whose code differs from the usual one for its status."""

    def __init__(self, status_code: int, code: str, detail: str):
        super().__init__(status_code, detail)
        self.code = code


@contextmanager
def _analysis_errors():
    try:
        yield
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    except IndexChanged as error:
        raise HTTPException(409, "Analysis evidence changed. Retry from the first page.") from error
    except AnalysisUnavailable as error:
        raise HTTPException(503, "Analysis storage is temporarily unavailable. Retry shortly.") from error
    except QueryBusy as error:
        raise HTTPException(429, error.message, headers={"Retry-After": "3"}) from error
    except QueryTooSlow as error:
        raise CodedError(422, "query_too_slow", (
            "This question took longer than the time limit and was stopped. "
            "Use a shorter time window, add filters, or group by fewer fields."
        )) from error


def register_analysis_routes(app: FastAPI, reader: AnalysisReader, capacity: QueryCapacity) -> None:
    router = APIRouter(prefix=API_PREFIX, tags=["Local analysis"])

    @app.exception_handler(HTTPException)
    async def coded_error(request: Request, error: HTTPException):
        code = getattr(error, "code", None) or _ERROR_CODES.get(error.status_code)
        if not request.url.path.startswith(f"{API_PREFIX}/") or code is None:
            return await http_exception_handler(request, error)
        return JSONResponse({"detail": error.detail, "code": code}, error.status_code, headers=error.headers)

    @router.get("/catalog")
    def analysis_catalog(
        dataset: Annotated[DatasetName | None, Query(description="Show fields and examples for one dataset.")] = None,
    ) -> Catalog:
        """Discover analysis datasets, counting units, supported fields, their calculations and examples."""
        with _analysis_errors():
            return reader.catalog(dataset)

    @router.post("/query", responses={
        **_INDEX_RESPONSES, 429: {"description": QueryBusy.message},
    }, max_body_size=32 * 1024)
    def analysis_query(request: QueryRequest, http: Request) -> QueryResult:
        """Ask a question over calls, turns, spans or agent measurements whose call started in a UTC window.

        Without metrics the answer is rows; with metrics it is one group per
        group_by value, each with every metric, its row count and the calls its
        rows came from, plus the calls active in the window. Discover fields,
        operators and the functions each field allows in the catalog. Bounds are
        inclusive at the start and exclusive at the end. Pass a returned cursor
        with the same request for the next page; one answer reads one revision.
        """
        with _analysis_errors(), capacity.slot(http.state.identity.name):
            if scope := getattr(http.state, "analysis_scope", ""):
                return reader.query(request, scope=scope)
            return reader.query(request)

    @router.get("/sessions/{session_id}/spans", responses={
        **_INDEX_RESPONSES, 404: {"description": "No indexed LiveKit session with this ID."},
        429: {"description": QueryBusy.message},
    })
    def analysis_spans(
        http: Request,
        session_id: SessionId,
        limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 50,
        cursor: Annotated[str | None, Query(pattern=CURSOR_PATTERN)] = None,
    ) -> SpanPage:
        """Read a page of timing-only spans, including hidden wrappers and untimed spans."""
        with _analysis_errors(), capacity.slot(http.state.identity.name):
            scope = getattr(http.state, "analysis_scope", "")
            page = reader.list_spans(session_id, limit, cursor, scope=scope) if scope else reader.list_spans(
                session_id, limit, cursor,
            )
        if page is None:
            raise HTTPException(404, "Indexed LiveKit session not found.")
        return page

    @router.get("/sessions/{session_id}/spans/{span_id}", responses={
        **_INDEX_RESPONSES, 404: {"description": "No indexed LiveKit span with this ID."},
        429: {"description": QueryBusy.message},
    })
    def analysis_span(
        http: Request, session_id: SessionId, span_id: Annotated[str, Path(max_length=256)],
    ) -> SpanDetail:
        """Read exact span timing and up to 50 model, speech, or tool steps for an agent turn.

        Turn timings are recorded on the span. A reply measurement from a report
        may link to this span even when the span's own reply latency is null.
        """
        with _analysis_errors(), capacity.slot(http.state.identity.name):
            result = reader.get_span(session_id, span_id)
        if result is None:
            raise HTTPException(404, "Indexed LiveKit span not found.")
        return result

    app.include_router(router)
