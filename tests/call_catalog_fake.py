"""In-memory reference for the call identity contract, without storage I/O."""

from uuid import uuid4

from finchvox.call_catalog import CallMatchConflict, TraceKey, TraceLink


class InMemoryCallCatalog:
    def __init__(self) -> None:
        self._calls: dict[str, str] = {}
        self._links: dict[TraceKey, TraceLink] = {}
        self._sessions: dict[str, TraceKey] = {}
        self._job_anchors: dict[tuple[str, str], TraceKey] = {}
        self._ambiguous_jobs: set[tuple[str, str]] = set()

    def register_conversation(
        self,
        trace: TraceKey,
        *,
        job_id: str | None = None,
        continues_call_id: str | None = None,
        session_id: str | None = None,
    ) -> TraceLink:
        """Publish a known conversation trace, optionally with a confirmed continuation."""
        if continues_call_id is not None and self._calls.get(continues_call_id) != trace.deployment_key:
            raise CallMatchConflict("Continuation must identify a call in the same deployment")

        existing = self._links.get(trace)
        if existing is not None:
            if existing.job_id is not None and job_id not in (None, existing.job_id):
                raise CallMatchConflict("Trace has a different job")
            if continues_call_id not in (None, existing.call_id):
                raise CallMatchConflict("Trace already belongs to a different call")
            if session_id not in (None, existing.session_id):
                raise CallMatchConflict("Trace already has a replay session ID")

        job_key = (trace.deployment_key, job_id) if job_id is not None else None
        if job_key is not None:
            anchor = self._job_anchors.get(job_key)
            if anchor is not None and anchor != trace:
                self._ambiguous_jobs.add(job_key)
                raise CallMatchConflict("More than one conversation trace claims this job")

        if existing is not None:
            link = TraceLink(existing.call_id, existing.session_id, existing.job_id or job_id)
        else:
            alias = session_id if session_id is not None else trace.trace_id
            if alias in self._sessions:
                if session_id is not None:
                    raise CallMatchConflict("Replay session ID already resolves to another trace")
                alias = uuid4().hex
            call_id = continues_call_id if continues_call_id is not None else uuid4().hex
            link = TraceLink(call_id, alias, job_id)

        self._links[trace] = link
        self._calls[link.call_id] = trace.deployment_key
        self._sessions[link.session_id] = trace
        if job_key is not None:
            self._job_anchors[job_key] = trace
        return link

    def link_related_trace(self, trace: TraceKey, *, job_id: str | None = None) -> TraceLink | None:
        """Resolve an existing trace or use an unambiguous, deployment-scoped job anchor."""
        job_key = (trace.deployment_key, job_id) if job_id is not None else None
        anchor = None
        if job_key is not None and job_key not in self._ambiguous_jobs:
            anchor = self._job_anchors.get(job_key)

        existing = self._links.get(trace)
        if existing is not None:
            if existing.job_id is not None and job_id not in (None, existing.job_id):
                raise CallMatchConflict("Trace has a different job")
            if (
                job_id != existing.job_id
                and anchor is not None
                and self._links[anchor].call_id != existing.call_id
            ):
                raise CallMatchConflict("Trace and job identify different calls")
            return existing
        if anchor is None:
            return None

        alias = trace.trace_id if trace.trace_id not in self._sessions else uuid4().hex
        link = TraceLink(self._links[anchor].call_id, alias, job_id)
        self._links[trace] = link
        self._sessions[alias] = trace
        return link

    def replay_trace(self, deployment_key: str, session_id: str) -> TraceKey | None:
        trace = self._sessions.get(session_id)
        if trace is not None and trace in self._links and trace.deployment_key == deployment_key:
            return trace
        return None

    def call_traces(self, deployment_key: str, call_id: str) -> set[TraceKey]:
        return {
            trace for trace, link in self._links.items()
            if link.call_id == call_id and trace.deployment_key == deployment_key
        }

    def move_related_trace(self, trace: TraceKey, call_id: str) -> None:
        """Apply a correction for a related trace; neither call's job anchor moves."""
        link = self._links[trace]
        if (
            self._calls.get(call_id) != trace.deployment_key
            or link.job_id is None
            or trace in self._job_anchors.values()
        ):
            raise CallMatchConflict("Expected a related trace and a call in the same deployment")
        self._links[trace] = TraceLink(call_id, link.session_id, link.job_id)

    def retire_call(self, deployment_key: str, call_id: str) -> tuple[set[TraceKey], set[str]]:
        """Remove visible membership, keeping replay aliases reserved."""
        traces = self.call_traces(deployment_key, call_id)
        jobs = set()
        for job, anchor in list(self._job_anchors.items()):
            if anchor in traces:
                if job not in self._ambiguous_jobs:
                    jobs.add(job[1])
                del self._job_anchors[job]
        for trace in traces:
            del self._links[trace]
        if traces:
            del self._calls[call_id]
        return traces, jobs
