"""B2T MCP tools: fields are whitelisted, sentence text never comes back, viewer failures read well."""

from __future__ import annotations

import io
import json
import re
import urllib.error

import pytest

from study_hub.mcp_tools import ToolContext, b2t, load_tools

SECRET = "the quick brown fox jumps over the lazy dog"  # stands in for a participant sentence
RUN_A = "20261122T045913Z_model_a+gen4g-acoustic_scale-0.5_sweep"
RUN_B = "20261122T045757Z_model_b+gen4g-acoustic_scale-0.3_sweep"


def run_row(rid, wer, created):
    return {
        "run_id": rid, "tier": "sweep", "status": "complete", "created": created, "pipeline": "p",
        "acoustic": "tfm512_avg", "lm": "gen4g", "acoustic_id": "T1 avg", "wer": wer, "ci95": [wer - 1, wer + 1],
        "seen_wer": wer, "unseen_wer": wer + 2, "per": 9.1, "flags": ["decode_tuning_unrecorded"],
        "decode": {"acoustic_scale": 0.5, "beam": 17.0},
        "scope": {"name": "val-dev", "hash": "h" * 64, "n_trials": 1253, "partition": "val-dev"},
        "git": {"head": "a" * 40, "dirty": False},
    }


RUNS = [run_row(RUN_A, 6.1, "2026-11-22T04:59:13Z"), run_row(RUN_B, 5.9, "2026-11-22T04:57:57Z")]

RUN_DETAIL = {
    "acoustic_id": "T1 avg",
    "manifest": {
        "run_id": RUN_A, "tier": "sweep", "status": "complete", "created": "c", "finished": "f",
        "pipeline": {"name": "p", "preset": "T1_gen4g",
                     "acoustic": {"name": "tfm512_avg", "checkpoint_dir": "/ckpt",
                                  "training": {"config": "cfg", "forked_from": "parent", "overrides": ["lr=1"]}},
                     "lm": {"name": "gen4g", "graph_dir": "/lm"}, "decode": {"beam": 17.0},
                     "model": {"n_classes": 41, "sessions": ["s1", "s2"]},
                     "preprocess": {"effective": {"smooth_data": True}}},
        "scope": {"name": "val-dev", "partition": "val-dev", "n_trials": 1253, "hash": "h",
                  "trials": [["t15.2023.08.13", "1", "2"]], "files_sha256": {"x": "y"}},
        "flags": [], "code": {"head": "a" * 40, "dirty": True, "porcelain": [" M secret.py"]},
        "env": {"python": "3.10", "gpu": "RTX"},
        "transcript": SECRET,
    },
    "summary": {
        "accuracy": {
            "wer": {"percent": 6.1, "edits": 100, "ref_words": 1640, "n_trials": 1253, "method": "boot", "ci95": [5, 7]},
            "seen_unseen": {"definition": "d", "seen": {"percent": 5.0, "n_trials": 9}, "unseen": {"percent": 7.0}},
            "per_diagnostic": {"percent": 9.1, "label": SECRET},
            "revisions": {"revision_edits": 3},
            "per_session": [{"session": "t15.2023.08.13", "percent": 4.0, "edits": 2, "ref_words": 50, "n_trials": 5}],
            "error_attribution": {"counts": {"lm_fixed": 4}, "label": SECRET, "lexicon": "/lex"},
            "examples": [{"ref": SECRET, "hyp": SECRET}],
        },
        "timing_check": {"skipped": "accuracy-only sweep"},
    },
}

COMPARE = {
    "delta_wer_points": -0.2, "delta_edits": -3, "ref_words": 1640, "ci95": [-0.5, 0.1], "n_boot": 1000,
    "per_session": [{"session": "t15.2023.08.13", "delta_edits": -1, "ref_words": 50, "delta_wer_points": -2.0}],
    "trials": {"improved": 5, "worsened": 2, "unchanged_edits": 1, "different_text": 8},
    "differing": [{"i": 1, "session": "s", "trial_key": "k", "ref": SECRET, "hyp_a": SECRET, "hyp_b": SECRET}],
    "note": SECRET, "a": RUN_A, "b": RUN_B, "scope": "val-dev",
}

JOBS = {
    "checked": "now", "counts": {"running": 1, "done": 1}, "total_finished": 1,
    "jobs": [
        {"id": "20261124T010000Z_queue_y8", "kind": "queue", "name": "y8", "state": "running", "stage": "train",
         "stages": [{"name": "train", "state": "start", "started": "t"}], "pid": 123, "logs": ["queue", "stdout"],
         "waiting_on": {"pid": 99, "job": "j", "label": "PID 99"}, "links": {"runs": [RUN_A], "jobs": [], "train": None},
         "detail": f'ref: "{SECRET}"', "_logs": {"queue": "/secret/path"}},
        {"id": "20261123T010000Z_train_x", "kind": "train", "name": "x", "state": "done", "stage": None,
         "stages": [], "logs": ["train"], "links": {}},
    ],
}

LOG = {
    "id": "20261124T010000Z_queue_y8", "log": "queue", "file": "harness/queue/y8/queue.log", "size": 10,
    "truncated": True, "available": ["queue", "stdout"], "hidden_lines": 1,
    "lines": [
        "[2026-11-24T01:00:00] stage train: start",
        "[line hidden: may contain sentence text]",
        f"   ref  : {SECRET}",
        f"hyp_a={SECRET}",
        f"decoded '{SECRET}'",
        SECRET,
        "waiting for PID 4242",
        "UserWarning: the epoch loop finished; consider raising max-steps.",
    ],
}

GPU = {
    "checked": "now", "available": True, "error": None,
    "gpus": [{"index": 0, "name": "RTX", "util_pct": 97.0, "mem_used_mib": 14000.0, "mem_total_mib": 16303.0, "temp_c": 70.0}],
    "apps": [{"pid": 1, "job": "j", "command": "python -m harness", "mem_mib": 13000.0, "process": "python"}],
    "apps_visible": True,
    "locks": {"job": {"file": "locks/job.lock", "held": True, "holders": [{"pid": 1, "job": "j", "command": "python"}], "waiters": []}},
}


class FakeViewer:
    def __init__(self, routes=None, down=False):
        self.routes = routes if routes is not None else {}
        self.down = down
        self.calls = []

    def __call__(self, url, timeout=None):
        self.calls.append(url)
        if self.down:
            raise urllib.error.URLError("refused")
        path, _, query = url.partition("?")
        path = path[len(b2t.VIEWER_URL):]
        for key, value in self.routes.items():
            if path == key or (key.endswith("*") and path.startswith(key[:-1])):
                if isinstance(value, int):
                    raise urllib.error.HTTPError(url, value, "err", {}, io.BytesIO(b"404: Not Found"))
                return io.BytesIO(json.dumps(value).encode())
        raise urllib.error.HTTPError(url, 404, "nf", {}, io.BytesIO(b"404: Not Found"))


@pytest.fixture
def viewer(monkeypatch):
    def install(routes=None, down=False):
        fake = FakeViewer(routes, down)
        monkeypatch.setattr(b2t.urllib.request, "urlopen", fake)
        return fake
    return install


def call(name, args=None):
    tool = load_tools()[name]
    ctx = ToolContext(notes=None)
    text, is_error = tool.func(ctx, args or {})
    return text, is_error, ctx


def assert_clean(text):
    assert "quick brown fox" not in text
    assert "lazy dog" not in text
    assert "/secret/path" not in text


def test_all_b2t_tools_registered_read_only():
    tools = load_tools()
    for name in ("list_runs", "get_run_summary", "compare_runs", "get_registry", "train_status",
                 "list_jobs", "get_job", "job_log", "gpu_status", "homebox_status"):
        assert tools[name].read_only, name
        assert len(tools[name].description) > 60
        assert tools[name].scope == ("ops:read" if name == "homebox_status" else "b2t:read")


def test_list_runs_filters_sorts_paginates(viewer):
    viewer({"/api/runs": RUNS})
    text, err, ctx = call("list_runs", {"sort": "wer", "limit": 1})
    data = json.loads(text)
    assert not err and data["matched"] == 2 and data["returned"] == 1
    assert data["runs"][0]["run_id"] == RUN_B
    assert "git" not in data["runs"][0]
    data = json.loads(call("list_runs", {"filter": "MODEL_A"})[0])
    assert [r["run_id"] for r in data["runs"]] == [RUN_A]
    assert json.loads(call("list_runs", {"offset": 5})[0])["returned"] == 0


def test_run_summary_whitelists_and_quotes_plus(viewer):
    fake = viewer({"/api/runs/*": RUN_DETAIL})
    text, err, _ = call("get_run_summary", {"run_id": RUN_A, "per_session": True})
    assert not err
    assert_clean(text)
    assert "%2B" in fake.calls[0]  # '+' in run ids must be escaped or the viewer reads a space
    data = json.loads(text)
    assert data["accuracy"]["wer"]["percent"] == 6.1
    assert data["accuracy"]["per_session"][0]["session"] == "t15.2023.08.13"
    assert "examples" not in data["accuracy"]
    assert "trials" not in data["scope"] and "porcelain" not in data["code"]
    assert data["pipeline"]["model"]["n_sessions"] == 2


def test_run_summary_errors(viewer):
    viewer({})
    text, err, _ = call("get_run_summary", {"run_id": "nope"})
    assert err and "list_runs" in text
    assert call("get_run_summary", {})[1]
    assert call("get_run_summary", {"run_id": "../etc"})[1]


def test_compare_drops_differing_rows(viewer):
    viewer({"/api/runs": RUNS, "/api/compare": COMPARE})
    text, err, _ = call("compare_runs", {"run_ids": [RUN_A, RUN_B], "per_session": True})
    assert not err
    assert_clean(text)
    data = json.loads(text)
    pair = data["paired_vs_baseline"][0]
    assert pair["delta_wer_points"] == -0.2 and pair["n_trials_differing"] == 1
    assert pair["trials"]["improved"] == 5
    assert "differing" not in pair


def test_compare_validates(viewer):
    viewer({"/api/runs": RUNS})
    assert call("compare_runs", {"run_ids": [RUN_A]})[1]
    text, err, _ = call("compare_runs", {"run_ids": [RUN_A, "missing"]})
    assert err and "not found" in text


def test_registry_and_train(viewer):
    reg = {"acoustic": {"m1": {"name": "m1", "aliases": ["M1"], "checkpoint_dir": "/c", "description": f'said "{SECRET}"',
                               "training": {"overrides": [], "forked_from": "p"}}},
           "lm": {}, "pipelines": {"T1_gen4g": {"acoustic": "m1", "lm": "gen4g", "decode": {"beam": 17.0}}},
           "rescorer": {}, "acoustic_info": {"m1": {"id": "Y6_1", "live": True}}}
    train = [{"id": "t1", "name": "n", "state": "registered", "updated": "2", "question": "does a wider model help with unseen sentences at all",
              "log": {"last_loss": 0.3}, "smoke": {"exit_code": 0, "log": {"last_val_per": 0.1}}, "overrides": ["a=1"]},
             {"id": "t0", "name": "o", "state": "failed", "updated": "1", "question": f'ref: "{SECRET}"'}]
    viewer({"/api/registry": reg, "/api/train": train})
    text, err, _ = call("get_registry", {"kind": "acoustic", "filter": "y6_1", "descriptions": True})
    assert not err
    assert_clean(text)
    assert json.loads(text)["entries"][0]["id"] == "Y6_1"
    text, err, _ = call("train_status", {})
    assert not err
    assert_clean(text)
    data = json.loads(text)
    assert data["runs"][0]["question"].startswith("does a wider model")  # plain prose survives
    assert data["runs"][1]["question"] == b2t.HIDDEN
    assert data["states"] == {"registered": 1, "failed": 1}
    assert call("get_registry", {"kind": "bogus"})[1]


def test_jobs_log_and_gpu(viewer):
    viewer({"/api/jobs": JOBS, "/api/jobs/20261124T010000Z_queue_y8": JOBS["jobs"][0], "/api/jobs/*": LOG, "/api/gpu": GPU})
    text, err, _ = call("list_jobs", {})
    assert not err
    assert_clean(text)
    data = json.loads(text)
    assert data["jobs"][0]["stages"] and "stages" not in data["jobs"][1]
    assert data["jobs"][0]["waiting_on"]["pid"] == 99
    text, err, _ = call("job_log", {"job_id": "20261124T010000Z_queue_y8", "tail": 500})
    assert not err
    assert_clean(text)
    data = json.loads(text)
    assert data["lines"][0].endswith("stage train: start")
    assert "waiting for PID 4242" in data["lines"]
    assert data["lines"][-1].startswith("UserWarning")  # ordinary log prose is kept
    assert data["hidden_lines"] == 5
    text, err, _ = call("get_job", {"job_id": "20261124T010000Z_queue_y8"})
    assert not err
    assert_clean(text)
    text, err, _ = call("gpu_status")
    assert not err and json.loads(text)["locks"]["job"]["holders"][0]["pid"] == 1


def test_job_log_limits_tail(viewer):
    fake = viewer({"/api/jobs": JOBS, "/api/jobs/*": LOG})
    call("job_log", {"job_id": "j1", "tail": 10_000})
    assert "tail=200" in fake.calls[0]
    assert call("job_log", {"job_id": "j1", "log": "../x"})[1]
    assert call("job_log", {})[1]


def test_jobs_api_missing(viewer):
    viewer({"/api/runs": RUNS})
    for name, args in (("list_jobs", {}), ("gpu_status", {}), ("job_log", {"job_id": "j"}), ("get_job", {"job_id": "j"})):
        text, err, _ = call(name, args)
        assert err and "not available yet" in text, name


def test_viewer_down(viewer):
    viewer(down=True)
    for name, args in (("list_runs", {}), ("get_run_summary", {"run_id": RUN_A}), ("list_jobs", {})):
        text, err, _ = call(name, args)
        assert err and "not reachable" in text


# Every sentence here is made up; none is B2T participant text.
HIDDEN_LINES = [
    # Short unlabelled sentences next to log noise (these all passed the old length thresholds).
    "[trial 0412] WER 0.25 | the cat sat down",
    "session t15.2023.08.11 block 3: purple monkey dishwasher",
    "decode -> blue river stone",
    "row 12: green door",
    "the cat is on the mat",
    "i think we should go to the store today",
    # Labelled fields, whatever their length.
    "ref: the cat sat on the mat",
    "   hyp  : the cat sat",
    "hyp: hello",
    "sentence = yes",
    'pred_sentence="we will go home now"',
    # Quoted text of two or more words.
    "'we will go home now' scored",
    "trial 7 'green door'",
    'note "blue sky"',
]
SHOWN_LINES = [
    "stage rescore: done",
    "stage train: start",
    "[2026-11-24T01:00:00Z] stage bench: FAILED exit 1",
    "Sweep point {'acoustic_scale': 0.5}",
    "Epoch 3: loss 0.41, val PER 0.12",
    "Train batch 1200: loss: 0.532",
    "Val batch 1200: PER (avg): 0.1873",
    "Time-mask coverage of valid time steps (512 trials): mean 0.118",
    "waiting for PID 4242",
    "waiting for job.lock held by pid 1234",
    "got the GPU job lock",
    "Another GPU job (a harness benchmark or training run) holds the job lock; wait for it to finish",
    "Could not create a fresh run directory near results/harness/runs/x",
    "Traceback (most recent call last):",
    'File "x.py", line 12, in main',
    'File "/x/torch/nn/modules/module.py", line 1511, in _wrapped_call_impl',
    "RuntimeError: CUDA out of memory",
    "RuntimeError: CUDA unknown error; this may be asynchronously reported",
    "KeyError: 'acoustic_scale'",
    "FileNotFoundError: [Errno 2] No such file or directory: 'results/x.json'",
    "The above exception was the direct cause of the following exception:",
    "UserWarning: the epoch loop finished; consider raising max-steps.",
    "NVIDIA GeForce RTX 5070 Ti",
]


@pytest.mark.parametrize("line", HIDDEN_LINES)
def test_sentence_filter_hides(line):
    assert b2t.looks_like_sentence(line)
    assert b2t.filter_log_lines([line]) == (["[line hidden: may contain sentence text]"], 1)


@pytest.mark.parametrize("line", SHOWN_LINES)
def test_sentence_filter_keeps_log_lines(line):
    assert not b2t.looks_like_sentence(line)
    assert b2t.filter_log_lines([line]) == ([line], 0)


def test_prose_mode_hides_only_labelled_or_quoted_text():
    assert not b2t.looks_like_sentence("does a wider model help with unseen sentences at all", strict=False)
    assert b2t.looks_like_sentence('said "go home"', strict=False)
    assert b2t.looks_like_sentence("ref: yes", strict=False)
    assert not b2t.looks_like_sentence("label smoothing 0.1 on G2", strict=False)


def test_vocabulary_is_plain_lowercase_words():
    assert all(re.fullmatch(r"[a-z]+(?:['-][a-z]+)*", w) for w in b2t.LOG_VOCABULARY)
    assert not {"i", "you", "we", "he", "she", "they", "me", "my", "your"} & b2t.LOG_VOCABULARY
