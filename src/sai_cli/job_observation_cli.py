"""Command arguments and presentation for historical job observations."""
from __future__ import annotations


def observation_parsers(commands):
    from .job_observations import JOB_METRICS

    executions = commands.add_parser("executions", help="list the recorded executions of one scheduler job")
    executions.add_argument("--limit", type=int, default=100, help="maximum executions on this page (1-500)")
    executions.add_argument("--cursor", help="next_cursor from the previous executions page")
    nodes = commands.add_parser("execution-nodes", help="list nodes recorded for a selected execution")
    metrics = commands.add_parser("metrics", help="read one metric for a selected execution and node")
    for parser in (executions, nodes, metrics):
        parser.add_argument("job_id", help="scheduler job ID, including the array task suffix when present")
        parser.set_defaults(_portal_job_read=read_observation_command, _preserve_resource_error=True)
    for parser in (nodes, metrics):
        parser.add_argument("--evidence-kind", choices=("snapshot", "event"), required=True)
        parser.add_argument("--evidence-id", required=True, help="evidence ID from jobs executions")
        parser.add_argument("--execution-start", type=int, required=True,
                            help="first whole Unix second of the selected execution (see executions --format table)")
    metrics.add_argument("--node-name", required=True, help="exact node name from jobs execution-nodes")
    metrics.add_argument("--metric", choices=sorted(JOB_METRICS), required=True)
    metrics.add_argument("--after", type=int, help="inclusive observation start in Unix seconds")
    metrics.add_argument("--before", type=int, help="exclusive observation end in Unix seconds")
    metrics.add_argument("--device-ref", help="full physical GPU UUID for a single-device observation")
    metrics.add_argument("--points", action="store_true", help="include individual points in table output")
    return executions, nodes, metrics


def read_observation_command(args, *, client, settings, site_label):
    from .cli import _job_query
    from .job_observation_view import render_job_execution_nodes, render_job_executions, render_job_metrics
    from .render import render_json

    command = args.jobs_command
    if command == "executions":
        selectors = {"cursor": args.cursor}
    else:
        selectors = dict(evidence_kind=args.evidence_kind, evidence_id=args.evidence_id,
                         execution_start=args.execution_start)
        if command == "metrics":
            selectors.update(node_name=args.node_name, metric=args.metric, device_ref=args.device_ref,
                             after=args.after, before=args.before)
    result = client.job_observation(command, args.job_id, _job_query(args, settings=settings), **selectors)
    if args.format == "json":
        return render_json(result)
    if command == "executions":
        return render_job_executions(result)
    if command == "execution-nodes":
        return render_job_execution_nodes(result)
    return render_job_metrics(result, points=args.points)
