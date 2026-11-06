"""MLflow sink: Logger mirrors to MLflow when enabled; file contract unchanged."""
from __future__ import annotations

import json

import pytest

mlflow = pytest.importorskip("mlflow")
from mlflow.tracking import MlflowClient  # noqa: E402

from mini_networks.core.logging.logger import Logger  # noqa: E402


def _enable(monkeypatch, tmp_path):
    monkeypatch.setenv("MN_MLFLOW_TRACKING_URI", f"sqlite:///{tmp_path}/mlflow.db")
    monkeypatch.setenv("MN_MLFLOW_ARTIFACT_ROOT", str(tmp_path / "artifacts"))
    monkeypatch.setenv("MN_MLFLOW_EXPERIMENT", "test-exp")


def _client(tmp_path):
    return MlflowClient(tracking_uri=f"sqlite:///{tmp_path}/mlflow.db")


def test_logger_dual_writes_to_mlflow(monkeypatch, tmp_path):
    _enable(monkeypatch, tmp_path)
    logger = Logger(output_dir=str(tmp_path / "runs" / "vae"), run_name="vae-001")
    logger.log_config({"lr": 0.001, "batch_size": 64, "nested": {"a": 1}})
    logger.log_metrics(0, {"loss": 1.5, "accuracy": 0.2})
    logger.log_metrics(1, {"loss": 0.9, "accuracy": 0.5})
    logger.artifact_path("model.pt").write_bytes(b"weights")
    logger.log_summary({"status": "completed", "epochs": 2})
    logger.close()

    # File contract unchanged.
    rows = [json.loads(x) for x in (logger.run_dir / "metrics.jsonl").read_text().splitlines() if x.strip()]
    assert {"step": 0, "key": "loss", "value": 1.5} in rows
    assert (logger.run_dir / "config.yaml").exists()

    # MLflow mirror.
    client = _client(tmp_path)
    exp = client.get_experiment_by_name("test-exp")
    assert exp is not None
    found = client.search_runs([exp.experiment_id])
    assert len(found) == 1
    run = found[0]
    assert run.info.status == "FINISHED"
    assert run.data.params["lr"] == "0.001"
    assert run.data.params["nested.a"] == "1"
    hist = sorted(client.get_metric_history(run.info.run_id, "loss"), key=lambda h: h.step)
    assert [(h.step, h.value) for h in hist] == [(0, 1.5), (1, 0.9)]
    assert "model.pt" in [a.path for a in client.list_artifacts(run.info.run_id)]


def test_logger_no_mlflow_when_disabled(monkeypatch, tmp_path):
    monkeypatch.delenv("MN_MLFLOW_TRACKING_URI", raising=False)
    logger = Logger(output_dir=str(tmp_path / "runs" / "vae"), run_name="vae-x")
    assert logger._mlflow is None
    logger.log_metrics(0, {"loss": 1.0})
    logger.close()  # idempotent no-op, must not raise
    assert (logger.run_dir / "metrics.jsonl").exists()


def test_logger_failed_status(monkeypatch, tmp_path):
    _enable(monkeypatch, tmp_path)
    logger = Logger(output_dir=str(tmp_path / "runs" / "gan"), run_name="gan-001")
    logger.log_metrics(0, {"loss": 2.0})
    logger.close(status="FAILED")
    client = _client(tmp_path)
    exp = client.get_experiment_by_name("test-exp")
    assert client.search_runs([exp.experiment_id])[0].info.status == "FAILED"


def test_mirror_false_stays_out_of_mlflow(monkeypatch, tmp_path):
    _enable(monkeypatch, tmp_path)
    logger = Logger(output_dir=str(tmp_path / "runs" / "vae"), run_name="vae", mirror=False)
    logger.log_metric(0, "loss", 1.0)
    logger.set_tags({"model": "vae"})  # no-op, no crash
    logger.close()
    assert logger.mlflow_run_id is None
    assert _client(tmp_path).get_experiment_by_name("test-exp") is None


def test_results_attach_to_the_run_that_already_ended(monkeypatch, tmp_path):
    from mini_networks.core.logging.mlflow_sink import attach_results

    _enable(monkeypatch, tmp_path)
    logger = Logger(output_dir=str(tmp_path / "runs" / "vae"), run_name="vae")
    logger.log_metric(0, "loss", 1.0)
    logger.close()
    pictures = tmp_path / "inference"
    pictures.mkdir()
    (pictures / "samples.png").write_bytes(b"png")
    attach_results(logger.mlflow_run_id, {"eval_loss": 0.5, "note": "not a number"}, pictures, "inference")
    client = _client(tmp_path)
    run = client.get_run(logger.mlflow_run_id)
    assert run.info.status == "FINISHED"
    assert run.data.metrics["final_eval_loss"] == 0.5
    assert "final_note" not in run.data.metrics
    assert [a.path for a in client.list_artifacts(run.info.run_id, "inference")] == ["inference/samples.png"]


def test_a_crashed_session_does_not_leave_runs_running(monkeypatch, tmp_path):
    from mini_networks.core.logging.mlflow_sink import close_abandoned_runs

    _enable(monkeypatch, tmp_path)
    crashed = Logger(output_dir=str(tmp_path / "runs" / "gan"), run_name="gan")  # never closed: the process died
    crashed.set_tags({"session": "s1"})
    other = Logger(output_dir=str(tmp_path / "runs" / "vae"), run_name="vae")
    other.set_tags({"session": "s2"})
    close_abandoned_runs("s1")
    client = _client(tmp_path)
    assert client.get_run(crashed.mlflow_run_id).info.status == "FAILED"
    assert client.get_run(other.mlflow_run_id).info.status == "RUNNING"
    other.close()
    crashed._closed = True


def test_history_copy_keeps_curves_names_models_and_runs_only_once(monkeypatch, tmp_path):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("mlflow_pull", Path(__file__).resolve().parent.parent / "scripts" / "mlflow_pull.py")
    pull_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pull_module)

    source = f"sqlite:///{tmp_path}/source.db"
    client = MlflowClient(tracking_uri=source)
    exp = client.create_experiment("mini-networks", artifact_location=str(tmp_path / "a"))
    run = client.create_run(exp, start_time=1000, run_name="20260710-1", tags={"run_dir": "/tmp/runs/vae/20260710-1"})
    client.log_param(run.info.run_id, "lr", "0.001")
    for step, value in enumerate((1.0, 0.5, 0.25)):
        client.log_metric(run.info.run_id, "loss", value, step=step)
    client.set_terminated(run.info.run_id, "FINISHED", end_time=2000)

    target = f"sqlite:///{tmp_path}/target.db"
    assert pull_module.pull(source, target, str(tmp_path / "b")) == (1, 0)
    assert pull_module.pull(source, target, str(tmp_path / "b")) == (0, 1)
    copied = MlflowClient(tracking_uri=target)
    home = copied.get_experiment_by_name(pull_module.INTO)
    only = copied.search_runs([home.experiment_id])
    assert len(only) == 1
    got = only[0]
    assert got.info.run_name == "vae" and got.data.tags["model"] == "vae"
    assert got.info.start_time == 1000 and got.info.end_time == 2000 and got.info.status == "FINISHED"
    assert got.data.params["lr"] == "0.001"
    assert [m.value for m in sorted(copied.get_metric_history(got.info.run_id, "loss"), key=lambda m: m.step)] == [1.0, 0.5, 0.25]


def test_a_dead_tracker_stops_being_called(monkeypatch, tmp_path):
    _enable(monkeypatch, tmp_path)
    monkeypatch.setattr("mini_networks.core.logging.mlflow_sink._tracker_down", False)
    logger = Logger(output_dir=str(tmp_path / "runs" / "vae"), run_name="vae")
    calls = []

    def dead(*args, **kwargs):
        calls.append(args)
        raise ConnectionError("tracker gone")

    monkeypatch.setattr(logger._mlflow._client, "log_metric", dead)
    for step in range(10):
        logger.log_metric(step, "loss", 1.0)  # never raises
    assert len(calls) == 3
    assert (logger.run_dir / "metrics.jsonl").read_text().count("loss") == 10  # the file keeps everything
    logger._closed = True
    assert Logger(output_dir=str(tmp_path / "runs" / "gan"), run_name="gan").mlflow_run_id is None  # the next model doesn't retry


def test_the_tracker_check_says_no_when_nothing_listens():
    from mini_networks.core.logging.mlflow_sink import tracker_is_up

    assert tracker_is_up("http://127.0.0.1:9", timeout=0.2) is False
