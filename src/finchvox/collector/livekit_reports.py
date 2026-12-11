"""Read LiveKit job identifiers from reports and OpenTelemetry records."""


def livekit_report_job_id(report: dict) -> str | None:
    job = report.get("job_id")
    return job if isinstance(job, str) and job else None


def livekit_job_id(record: object) -> str | None:
    if not isinstance(record, dict):
        return None
    attributes = record.get("attributes")
    if not isinstance(attributes, list):
        return None
    jobs = {}
    for attribute in attributes:
        if not isinstance(attribute, dict) or attribute.get("key") not in ("job_id", "lk.job_id"):
            continue
        value = attribute.get("value")
        if isinstance(value, dict) and isinstance(value.get("string_value"), str):
            jobs[attribute["key"]] = value["string_value"]
    return jobs.get("job_id") or jobs.get("lk.job_id")
