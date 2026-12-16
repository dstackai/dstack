from dstack._internal.server.services.prometheus.client_metrics import run_metrics


class TestRunMetrics:
    def test_multiple_calls_to_log_submit_to_provision_duration(self):
        run_metrics.log_submit_to_provision_duration(60.0, "project1", "dev")
        run_metrics.log_submit_to_provision_duration(120.0, "project1", "prod")
        run_metrics.log_submit_to_provision_duration(30.0, "project2", "dev")

    def test_multiple_calls_to_increment_pending_runs(self):
        run_metrics.increment_pending_runs("project1", "dev")
        run_metrics.increment_pending_runs("project1", "prod")
        run_metrics.increment_pending_runs("project2", "dev")
        run_metrics.increment_pending_runs("project1", "dev")
