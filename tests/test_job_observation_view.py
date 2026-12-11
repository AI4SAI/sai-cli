from sai_cli.job_observation_view import (
    render_job_execution_nodes, render_job_executions, render_job_metrics,
)


EXECUTION = dict(site_id='site', cluster_id='cluster', job_id='42_0', evidence_kind='event',
                 evidence_id='example-event', execution_start=10, execution_until=200, received_at=201)
DEVICE = 'GPU-00000000-0000-4000-8000-000000000001'


def test_history_can_select_the_exact_array_execution_and_next_page():
    row = dict(job_id='42', array_task_id='0', state='RUNNING', node_list='worker-a',
               start_time='1970-01-01T00:00:09.750000Z', end_time=None, observed_at='1970-01-01T00:03:20Z',
               node_membership_changed=True, db_index='18446744073709551614', sluid='s0000000000001',
               evidence={'kind': 'event', 'id': 'example-event'})
    history = dict(site_id='site', cluster_id='cluster', scope_type='self', coverage='recorded_executions',
                   items=[row], next_cursor='cGFnZS0y')
    text = render_job_executions(history)
    for fact in ('42_0', 'RUNNING', '18446744073709551614', 's0000000000001', 'event example-event',
                 'Execution start (epoch s): 10', 'membership changed', 'Next cursor: cGFnZS0y'):
        assert fact in text
    assert 'No recorded executions' in render_job_executions(dict(history, items=[], next_cursor=None))


def test_nodes_expose_allocated_names_without_claiming_metric_availability():
    text = render_job_execution_nodes(dict(EXECUTION, node_list='worker-[a,b]',
                                           nodes=['worker-a', 'worker-b'], gpu_devices=[]))
    assert '42_0' in text and 'event example-event' in text and '[10, 200)' in text
    assert 'worker-a\nworker-b\n' in text and 'available' not in text and 'GPU' not in text


def test_bucket_summary_preserves_each_source_window_and_expands_returned_points():
    first = dict(resource=DEVICE, unit='W', after=10, before=100, sample_interval_seconds=5,
                 bucket_seconds=10, virtual_points=True, points=[[30, 0], [40, 6], [50, None]])
    second = dict(first, after=100, before=200, points=[[120, None], [130, None]])
    metrics = dict(EXECUTION, scope='allocated_device', node_name='worker-a', metric='gpu.power',
                   device_ref=None, after=10, before=200, status='partial', reason='coverage_unknown',
                   series=[first, second])
    text = render_job_metrics(metrics)
    assert text.count(DEVICE) == 2
    assert '(W)  [10, 100)' in text and '(W)  [100, 200)' in text
    assert 'sample=5s  bucket=10s  virtual=true' in text
    assert 'Status: partial (coverage_unknown)' in text
    assert 'values=2  nulls=1  zeros=1  min=0  mean=3  max=6  last=6 at 40' in text
    assert 'values=0  nulls=2  zeros=0\n' in text and 'Bucket end' not in text
    detailed = render_job_metrics(metrics, points=True)
    assert '  30  0\n  40  6\n  50  null\n' in detailed and '  120  null\n  130  null\n' in detailed


def test_unavailable_selected_device_keeps_its_reason_and_has_no_bucket_summary():
    metrics = dict(EXECUTION, scope='allocated_device', node_name='worker-a', metric='gpu.power',
                   device_ref=DEVICE, after=80, before=100, status='unavailable',
                   reason='device_binding_missing', series=[])
    text = render_job_metrics(metrics)
    assert DEVICE in text and '[80, 100)' in text and 'unavailable (device_binding_missing)' in text
    assert 'Returned buckets' not in text
