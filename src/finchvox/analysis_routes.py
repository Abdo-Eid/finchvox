"""HTTP entry points for local analysis."""

from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, FastAPI, HTTPException, Path, Query, Request

from finchvox.analysis_types import (
    API_PREFIX,
    CURSOR_PATTERN,
    MAX_PAGE_SIZE,
    AnalysisReader,
    AnalysisUnavailable,
    Catalog,
    IndexChanged,
    QueryRequest,
    QueryResult,
    QueryTooSlow,
    SpanDetail,
    SpanPage,
)
from finchvox.session import SAFE_SESSION_ID

SessionId = Annotated[str, Path(pattern=f"^{SAFE_SESSION_ID.pattern}$")]
_INDEX_RESPONSES = {
    400: {"description": "Unsupported query field, operator, metric, value, or mismatched cursor."},
    409: {"description": "Analysis evidence changed; restart from the first page."},
    422: {"description": "Invalid request, or a question that ran past the time limit."},
    503: {"description": "Analysis storage is temporarily unavailable."},
}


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
    except QueryTooSlow as error:
        raise HTTPException(422, (
            "This question took longer than the time limit and was stopped. "
            "Use a shorter time window, add filters, or group by fewer fields."
        )) from error


def register_analysis_routes(app: FastAPI, reader: AnalysisReader) -> None:
    router = APIRouter(prefix=API_PREFIX, tags=["Local analysis"])

    @router.get("/catalog")
    def analysis_catalog() -> Catalog:
        """Discover analysis datasets, counting units, supported fields, their calculations and examples."""
        with _analysis_errors():
            return reader.catalog()

    @router.post("/query", responses=_INDEX_RESPONSES, max_body_size=32 * 1024)
    def analysis_query(request: QueryRequest, http: Request) -> QueryResult:
        """Ask a question over calls, turns, spans or agent measurements whose call started in a UTC window.

        Without metrics the answer is rows; with metrics it is one group per
        group_by value, each with every metric, its row count and the calls its
        rows came from, plus the calls active in the window. Discover fields,
        operators and the functions each field allows in the catalog. Bounds are
        inclusive at the start and exclusive at the end. Pass a returned cursor
        with the same request for the next page; one answer reads one revision.
        """
        with _analysis_errors():
            if scope := getattr(http.state, "analysis_scope", ""):
                return reader.query(request, scope=scope)
            return reader.query(request)

    @router.get("/sessions/{session_id}/spans", responses={
        **_INDEX_RESPONSES, 404: {"description": "No indexed LiveKit session with this ID."},
    })
    def analysis_spans(
        http: Request,
        session_id: SessionId,
        limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 50,
        cursor: Annotated[str | None, Query(pattern=CURSOR_PATTERN)] = None,
    ) -> SpanPage:
        """Read a page of timing-only spans, including hidden wrappers and untimed spans."""
        with _analysis_errors():
            scope = getattr(http.state, "analysis_scope", "")
            page = reader.list_spans(session_id, limit, cursor, scope=scope) if scope else reader.list_spans(
                session_id, limit, cursor,
            )
        if page is None:
            raise HTTPException(404, "Indexed LiveKit session not found.")
        return page

    @router.get("/sessions/{session_id}/spans/{span_id}", responses={
        **_INDEX_RESPONSES, 404: {"description": "No indexed LiveKit span with this ID."},
    })
    def analysis_span(session_id: SessionId, span_id: Annotated[str, Path(max_length=256)]) -> SpanDetail:
        """Read exact span timing and up to 50 model, speech, or tool steps for an agent turn.

        Turn timings are recorded on the span. A reply measurement from a report
        may link to this span even when the span's own reply latency is null.
        """
        with _analysis_errors():
            result = reader.get_span(session_id, span_id)
        if result is None:
            raise HTTPException(404, "Indexed LiveKit span not found.")
        return result

    app.include_router(router)
