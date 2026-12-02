"""B2T tools: read-only views of the brain-to-text harness viewer (nejm-brain-to-text/harness/server.py).

Every tool calls the viewer's local JSON API (STUDY_HUB_B2T_URL, default http://127.0.0.1:8765) and
rebuilds its answer from a whitelist of fields: run ids, configs, aggregate metrics, states, paths and
timestamps. Participant sentence text must never leave these tools, so nothing is passed through
wholesale: per-trial rows, traces, compare "differing" rows (reference and hypothesis text) and
transcripts are never requested or are dropped, numeric-only sections keep numbers only, and any free
text that survives (descriptions, research questions, log lines) goes through looks_like_sentence().
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

from study_hub.api_tokens import B2T_READ
from study_hub.mcp_tools import McpTool, ToolContext

VIEWER_URL = os.environ.get("STUDY_HUB_B2T_URL", "http://127.0.0.1:8765").rstrip("/")
TIMEOUT_S = 15
MAX_LOG_TAIL = 200
MAX_TEXT = 400
HIDDEN = "[hidden: may contain sentence text]"
JOBS_MISSING = (
    "The b2t jobs API is not available yet (the viewer has no /api/jobs or /api/gpu). "
    "It arrives with the viewer's Jobs page; until then use train_status and list_runs."
)


class ViewerDown(Exception):
    pass


class ViewerNotFound(Exception):
    pass


class ViewerRejected(Exception):
    pass


# ----------------------------------------------------------------- privacy filter

# A stricter second pass over harness/jobs.py looks_like_sentence (the viewer already hides such log
# lines; this pass means a viewer regression cannot leak text through the MCP). B2T sentences can be two or
# three words long, so length thresholds alone miss them:
# - a labelled field (ref:, hyp=, sentence: ...) followed by any plain word is hidden;
# - quoted text with 2+ plain words is hidden;
# - strict mode (log lines and other machine text) also hides any run of 2+ consecutive plain words unless
#   every word in it is in LOG_VOCABULARY (a log and traceback vocabulary; review it before adding words).
# A plain word is letters, optionally joined by ' or - (don't, time-mask). Tokens with digits, _, ., /, = or :
# are identifiers (paths, run ids, key=value, "Error:"); identifiers and bare punctuation end a run.
_QUOTED = re.compile(r"""(?<![A-Za-z0-9])(["'])((?:(?!\1).){0,400}?)\1(?![A-Za-z0-9])""")
_FIELDS = re.compile(
    r"""\b(sentence|sentences|transcript|transcription|transcripts|reference_text|ref_text|hyp_text|"""
    r"""reference|hypothesis|ref|refs|hyp|hyps|hyp_a|hyp_b|text|true_sentence|pred_sentence|prediction|"""
    r"""predicted|pred|decoded|target|truth|gt|nbest|candidate|output|best|said|cue|prompt)\b["']?\s*[:=|>]\s*(.*)""",
    re.IGNORECASE,
)
_PLAIN = re.compile(r"[A-Za-z]+(?:['-][A-Za-z]+)*")
_EDGE = "\"'`()[]{}<>,;!?*|#"  # stripped from token ends before classifying

# Words that may stand next to each other in a log line. Review before adding: every word here can pass
# in a run, so no pronouns or conversational words (a B2T sentence made only of these words would show).
LOG_VOCABULARY = frozenset((
    # Words in the log, print, report and exception strings of nejm-brain-to-text harness/*.py.
    """
    a accuracy acoustic add after alias all allow already ambiguous an and another answers are as at
    attribution b batch batches be bench benchmark beside best bin blank both busy by cache cached
    candidates cannot check checkpoint ci class command commitment compare comparison complete computed
    config contended count counts cpu create data day decode default definitions deleted delta detached dev
    device differ different digits dir directory disagrees edits errors evaluation exact exist existing exit
    expected explicitly exposed failed fallback file final finish first fixed flagged flags folder follow
    for fork forked former found frame fresh from full gb git give got gpu grid harness has hashes held
    holds id identical idle ignored in include incomplete influenced inspect integer introduce invalid is it
    item items homebox job jobs keep key keys labels lag last launched launching layer length letters limit
    limited live lm load lock log logit logits malformed mapping margin match max meant measured
    memavailable method minutes mismatch missing model ms must n-best name near need needs neural new no not
    note nothing nvidia object of offset on one only op optional or oracle ordered other outputs outside
    override overrides own paced page paired pass passed past payload per percent permit perturb phase
    phonemes pid pipeline pipelines play playback point points port positive preprocess preset python
    question real reason references refusing registered registry replay replayed required rescored rescorer
    rescoring results reused root rows run running runs s sample saved sbp scheduled schema scope scopes
    scoring see selection session set settings shapes smi smoke smoothing speed split ssh stage standard
    start starts state status steps stop stream streaming supervisor sweep symmetric tail test the this tier
    time timing to trace train training trial trials tx unknown unload unused use used uses utc val
    validation validations viewer vs wait waiting wer with within without words would yet
    """
    # Training log lines the harness parses (harness/train.py) and their usual neighbours.
    """
    avg coverage ctc decay epoch epochs far grad gradient infeasible learning loss lr mask mean norm rate so
    step targets valid warmup
    """
    # Python tracebacks, exceptions and warnings, including PyTorch and CUDA errors.
    """
    abort aborted above access address allocate allocated api argument arguments assertion assertionerror
    assertions asynchronously attribute attributeerror available backward blocking bool brokenpipeerror but
    call can't capacity cause code compile connectionerror connectionrefusederror consider convert core
    could cublas cudnn dataloader debugging defined denied deprecated deprecationwarning device-side dict
    dimension dimensions direct documentation driver dumped during enable encountered environment eoferror
    error exception exceptions exited fault fileexistserror filenotfounderror find float following forward
    fragmentation free futurewarning given handling if illegal impl import importerror index indexerror inf
    initialization instead int interrupt kernel kernels keyboardinterrupt keyerror kib list loader loop main
    management may memory memoryerror mib might module modulenotfounderror most multiple named nan nccl none
    nonetype notimplementederror occurred operand oserror out overflowerror permission permissionerror
    positional process processes pytorch raise raised raising range received recent recursionerror release
    removed reported reserved runtimeerror runtimewarning segmentation shape signal size some stacktrace str
    such syntax syntaxerror systemexit takes tensor tensors terminated timeouterror total traceback tried
    try tuple type typeerror types unavailable unexpected unhandled unicodedecodeerror unsupported
    userwarning value valueerror values variables version warning warnings was were will worker workers
    wrapper
    """
    # Machine and service words: GPU names, units and job states.
    """
    active cuda done enabled failed finished geforce inactive killed queue queued restarting rtx seconds
    service skipped started stopped ti timer torch unit units
    """
).split())


def _words(text: str) -> list[str | None]:
    """Each whitespace token of TEXT as a lowercase plain word, or None for an identifier or punctuation."""
    out = []
    for raw in text.split():
        token = raw.strip(_EDGE)
        out.append(token.lower() if _PLAIN.fullmatch(token) else None)
    return out


def _known(word: str) -> bool:
    word = word.removesuffix("'s")  # the run's, the viewer's
    return word in LOG_VOCABULARY or all(part in LOG_VOCABULARY for part in word.split("-"))


def _unknown_run(text: str) -> bool:
    """True if TEXT has 2+ consecutive plain words and any of them is not in LOG_VOCABULARY."""
    run: list[str] = []
    for word in [*_words(text), None]:
        if word is not None:
            run.append(word)
            continue
        if len(run) >= 2 and not all(_known(w) for w in run):
            return True
        run = []
    return False


def looks_like_sentence(text: str, strict: bool = True) -> bool:
    """True if TEXT may carry sentence text: a labelled field with any words, or quoted text of 2+ words.
    strict (log lines, machine text) also flags a run of 2+ plain words not all in LOG_VOCABULARY."""
    for m in _FIELDS.finditer(text):
        if any(_words(m.group(2))):
            return True
    for _, inner in _QUOTED.findall(text):
        if sum(w is not None for w in _words(inner)) >= 2:
            return True
    return strict and _unknown_run(text)


def safe_text(value, limit: int = MAX_TEXT, strict: bool = True):
    """Free text from the viewer: truncated, or hidden if it may hold a sentence.

    strict=False is for prose Jak or an agent wrote (model descriptions, research questions): those are
    hidden only for a labelled or quoted sentence, not merely for being written in lowercase words.
    """
    if value is None:
        return None
    text = str(value)
    if looks_like_sentence(text, strict):
        return HIDDEN
    return text if len(text) <= limit else text[:limit] + "..."


def numbers_only(obj, depth: int = 0):
    """Keep numbers, booleans and None (and dicts/lists of them); drop every string."""
    if depth > 6:
        return None
    if isinstance(obj, bool) or obj is None or isinstance(obj, (int, float)):
        return obj
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            kept = numbers_only(v, depth + 1)
            if kept is not None and kept != {} and kept != []:
                out[str(k)] = kept
        return out
    if isinstance(obj, list):
        kept = [numbers_only(v, depth + 1) for v in obj[:50]]
        return [v for v in kept if v is not None and v != {} and v != []]
    return None


def pick(obj, keys):
    if not isinstance(obj, dict):
        return {}
    return {k: obj[k] for k in keys if k in obj}


def ids(values):
    """A list of short identifier strings (flags, aliases, overrides); anything sentence-like is dropped."""
    if not isinstance(values, list):
        return []
    return [str(v)[:120] for v in values[:40] if isinstance(v, (str, int, float)) and not looks_like_sentence(str(v))]


# ----------------------------------------------------------------- HTTP


def _get(path: str, params: dict | None = None):
    url = VIEWER_URL + path
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT_S) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read(300).decode(errors="replace").strip()
        except Exception:
            pass
        body = safe_text(body, 200) or ""
        if exc.code == 404:
            raise ViewerNotFound(body) from None
        raise ViewerRejected(f"viewer returned HTTP {exc.code}: {body}") from None
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        raise ViewerDown(type(exc).__name__) from None
    except ValueError:
        raise ViewerRejected("viewer returned a non-JSON response") from None


def _call(fn):
    """Run a tool body, turning viewer failures into readable tool errors."""
    try:
        return fn()
    except ViewerDown:
        return (
            f"The b2t viewer is not reachable at {VIEWER_URL} (service b2t-viewer may be stopped or "
            "restarting). Try again in a minute, or check homebox_status.",
            True,
        )
    except ViewerRejected as exc:
        return str(exc), True


def _seg(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def _dump(obj) -> str:
    return json.dumps(obj, indent=1, ensure_ascii=False, default=str)


def _int(args: dict, key: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(args.get(key, default))))
    except (TypeError, ValueError):
        return default


def _run_id(args: dict) -> str | None:
    rid = str(args.get("run_id") or "").strip()
    return rid if rid and len(rid) <= 300 and "/" not in rid else None


# ----------------------------------------------------------------- runs

RUN_ROW_KEYS = (
    "run_id", "created", "tier", "status", "acoustic_id", "acoustic", "lm", "pipeline", "wer", "ci95",
    "seen_wer", "unseen_wer", "per", "revisions_per_100", "lm_fixed_pct", "exact_phoneme_error_pct",
    "first_output_ms", "step_p99_ms", "lag_p95_ms", "lag_kind",
)


def run_row(row: dict) -> dict:
    out = pick(row, RUN_ROW_KEYS)
    scope = row.get("scope") or {}
    out["scope"] = pick(scope, ("name", "partition", "n_trials"))
    out["flags"] = ids(row.get("flags"))
    if isinstance(row.get("decode"), dict):
        out["decode"] = numbers_only(row["decode"])
    return out


def tool_list_runs(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    needle = str(args.get("filter") or "").strip().lower()
    limit = _int(args, "limit", 20, 1, 100)
    offset = _int(args, "offset", 0, 0, 100_000)
    sort = str(args.get("sort") or "newest")
    tier = str(args.get("tier") or "").strip() or None

    def body():
        rows = _get("/api/runs")
        if not isinstance(rows, list):
            return "Unexpected /api/runs response.", True
        hits = []
        for row in rows:
            if tier and row.get("tier") != tier:
                continue
            hay = " ".join(str(row.get(k) or "") for k in ("run_id", "pipeline", "acoustic", "acoustic_id", "lm"))
            if needle and needle not in hay.lower():
                continue
            hits.append(row)
        if sort == "wer":
            hits.sort(key=lambda r: (r.get("wer") is None, r.get("wer") or 0.0))
        else:
            hits.sort(key=lambda r: r.get("created") or "", reverse=True)
        page = [run_row(r) for r in hits[offset:offset + limit]]
        ctx.meta["results"] = len(page)
        return _dump({"total_runs": len(rows), "matched": len(hits), "offset": offset, "returned": len(page),
                      "sort": "wer" if sort == "wer" else "newest", "runs": page}), False

    return _call(body)


def summarize_run(data: dict, per_session: bool = False) -> dict:
    manifest = data.get("manifest") or {}
    summary = data.get("summary") or {}
    pipeline = manifest.get("pipeline") or {}
    acoustic = pipeline.get("acoustic") or {}
    training = acoustic.get("training") or {}
    model = pipeline.get("model") or {}
    scope = manifest.get("scope") or {}
    out = pick(manifest, ("run_id", "tier", "status", "created", "finished"))
    out["acoustic_id"] = data.get("acoustic_id")
    out["pipeline"] = {
        "name": pipeline.get("name"),
        "preset": pipeline.get("preset"),
        "acoustic": {
            "name": acoustic.get("name"),
            "checkpoint_dir": acoustic.get("checkpoint_dir"),
            "forked_from": training.get("forked_from"),
            "training_config": training.get("config"),
            "overrides": ids(training.get("overrides")),
        },
        "lm": pick(pipeline.get("lm") or {}, ("name", "graph_dir")),
        "decode": numbers_only(pipeline.get("decode") or {}),
        "decode_tuned_on": pipeline.get("decode_tuned_on") if isinstance(pipeline.get("decode_tuned_on"), str) else None,
        "streaming_capable": pipeline.get("streaming_capable"),
        "model": {**numbers_only(pick(model, ("n_input_features", "n_classes", "patch_size", "patch_stride",
                                                "lookahead_frames"))),
                  "n_sessions": len(model.get("sessions") or [])},
        "preprocess": numbers_only((pipeline.get("preprocess") or {}).get("effective") or {}),
    }
    out["scope"] = pick(scope, ("name", "split", "partition", "n_trials", "n_sessions", "n_participants", "hash"))
    out["flags"] = ids(manifest.get("flags"))
    out["code"] = pick(manifest.get("code") or {}, ("head", "dirty"))
    out["env"] = {k: safe_text(v, 80) for k, v in pick(manifest.get("env") or {}, ("python", "torch", "gpu")).items()}
    acc = summary.get("accuracy") or {}
    if acc:
        accuracy = {
            "wer": numbers_only(pick(acc.get("wer") or {}, ("percent", "edits", "ref_words", "n_trials", "n_sessions",
                                                            "ci95", "n_boot"))),
            "seen": numbers_only((acc.get("seen_unseen") or {}).get("seen") or {}),
            "unseen": numbers_only((acc.get("seen_unseen") or {}).get("unseen") or {}),
            "per_diagnostic": numbers_only(acc.get("per_diagnostic") or {}),
            "revisions": numbers_only(acc.get("revisions") or {}),
            "error_attribution": numbers_only(acc.get("error_attribution") or {}),
            "lm_compute": numbers_only(acc.get("lm_compute") or {}),
        }
        if per_session:
            accuracy["per_session"] = [
                {"session": str(s.get("session"))[:40], **numbers_only(pick(s, ("percent", "edits", "ref_words", "n_trials")))}
                for s in (acc.get("per_session") or [])[:100] if isinstance(s, dict)
            ]
        out["accuracy"] = accuracy
    timing = summary.get("timing_check") or {}
    if timing.get("skipped"):
        out["timing"] = {"skipped": safe_text(timing["skipped"], 120)}
    elif timing:
        out["timing"] = numbers_only(timing)
    if summary.get("paced"):
        out["paced"] = numbers_only(summary["paced"])
    return out


def tool_get_run_summary(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    rid = _run_id(args)
    if not rid:
        return "run_id is required (a full run id from list_runs).", True
    per_session = bool(args.get("per_session"))

    def body():
        try:
            data = _get(f"/api/runs/{_seg(rid)}")
        except ViewerNotFound:
            return "No run with that id. Use list_runs (with a filter) to find run ids.", True
        ctx.meta["results"] = 1
        return _dump(summarize_run(data, per_session)), False

    return _call(body)


def tool_compare_runs(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    run_ids = args.get("run_ids")
    if not isinstance(run_ids, list) or not 2 <= len(run_ids) <= 6:
        return "run_ids must be a list of 2 to 6 run ids; the first is the baseline.", True
    run_ids = [str(r).strip() for r in run_ids]
    if any(not r or len(r) > 300 or "/" in r for r in run_ids):
        return "Each run id must be a full run id from list_runs.", True
    per_session = bool(args.get("per_session"))

    def body():
        rows = {r.get("run_id"): r for r in _get("/api/runs") if isinstance(r, dict)}
        missing = [r for r in run_ids if r not in rows]
        if missing:
            return f"{len(missing)} run id(s) not found (first: {missing[0][:120]}). Use list_runs to find ids.", True
        base = run_ids[0]
        out = {"baseline": base, "runs": [run_row(rows[r]) for r in run_ids], "paired_vs_baseline": []}
        for other in run_ids[1:]:
            try:
                cmp = _get("/api/compare", {"a": base, "b": other})
            except ViewerNotFound:
                out["paired_vs_baseline"].append({"b": other, "error": "run not found"})
                continue
            except ViewerRejected as exc:
                # 409: different scopes or incomplete runs; the viewer refuses a paired test.
                out["paired_vs_baseline"].append({"b": other, "error": safe_text(str(exc), 200)})
                continue
            # Whitelist only. "differing" holds per-trial reference/hypothesis text and is never returned.
            entry = {"b": other, "scope": cmp.get("scope"), **numbers_only(pick(
                cmp, ("delta_wer_points", "delta_edits", "ref_words", "ci95", "n_boot", "trials")))}
            entry["n_trials_differing"] = len(cmp.get("differing") or [])
            if per_session:
                entry["per_session"] = [
                    {"session": str(s.get("session"))[:40], **numbers_only(pick(s, ("delta_wer_points", "delta_edits", "ref_words")))}
                    for s in (cmp.get("per_session") or [])[:100] if isinstance(s, dict)
                ]
            out["paired_vs_baseline"].append(entry)
        out["note"] = "delta = run b minus the baseline, in WER points (negative is better); paired bootstrap CI."
        ctx.meta["results"] = len(run_ids)
        return _dump(out), False

    return _call(body)


def tool_get_registry(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    kind = str(args.get("kind") or "pipelines")
    if kind not in ("acoustic", "lm", "pipelines", "rescorer"):
        return "kind must be one of: acoustic, lm, pipelines, rescorer.", True
    needle = str(args.get("filter") or "").strip().lower()
    limit = _int(args, "limit", 30, 1, 200)
    verbose = bool(args.get("descriptions"))

    def body():
        reg = _get("/api/registry")
        info = reg.get("acoustic_info") or {}
        entries = reg.get(kind) or {}
        items = []
        for key, entry in entries.items():
            if not isinstance(entry, dict):
                continue
            aliases = ids(entry.get("aliases"))
            ident = (info.get(key) or {}).get("id") if kind == "acoustic" else None
            hay = " ".join([key, *aliases, str(ident or "")]).lower()
            if needle and needle not in hay:
                continue
            item = {"name": key, "aliases": aliases}
            if kind == "acoustic":
                tr = entry.get("training") or {}
                item.update(id=ident, live=(info.get(key) or {}).get("live"), checkpoint_dir=entry.get("checkpoint_dir"),
                            forked_from=tr.get("forked_from"), overrides=ids(tr.get("overrides")),
                            git_head=tr.get("git_head"))
            elif kind == "lm":
                item.update(graph_dir=entry.get("graph_dir"), expected_rss_gb=entry.get("expected_rss_gb"),
                            default_decode=numbers_only(entry.get("default_decode") or {}))
            elif kind == "pipelines":
                item.update(acoustic=entry.get("acoustic"), lm=entry.get("lm"),
                            decode=numbers_only(entry.get("decode") or {}))
            else:
                item.update(model=safe_text(entry.get("model"), 120), nbest=numbers_only(entry.get("nbest")),
                            weights=numbers_only(entry.get("weights")))
            if verbose:
                item["description"] = safe_text(entry.get("description"), 700, strict=False)
            items.append(item)
        page = items[:limit]
        ctx.meta["results"] = len(page)
        counts = {k: len(v) for k, v in reg.items() if k in ("acoustic", "lm", "pipelines", "rescorer") and isinstance(v, dict)}
        return _dump({"kind": kind, "counts": counts, "matched": len(items), "returned": len(page), "entries": page}), False

    return _call(body)


def tool_train_status(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    limit = _int(args, "limit", 10, 1, 50)
    state = str(args.get("state") or "").strip() or None

    def body():
        rows = _get("/api/train")
        if not isinstance(rows, list):
            return "Unexpected /api/train response.", True
        rows = [r for r in rows if isinstance(r, dict) and (not state or r.get("state") == state)]
        rows.sort(key=lambda r: r.get("updated") or r.get("created") or "", reverse=True)
        out = []
        for r in rows[:limit]:
            smoke = r.get("smoke") or {}
            out.append({
                **pick(r, ("id", "name", "state", "created", "updated", "forked_from", "benchmark_run",
                           "registry_entry", "not_before", "trainer_pid", "supervisor_pid")),
                "overrides": ids(r.get("overrides")),
                "question": safe_text(r.get("question"), strict=False),
                "log": numbers_only(r.get("log") or {}),
                "smoke": {"exit_code": smoke.get("exit_code"), "checkpoint": smoke.get("checkpoint"),
                          "log": numbers_only(smoke.get("log") or {})} if smoke else None,
            })
        states: dict[str, int] = {}
        for r in rows if not state else []:
            states[str(r.get("state"))] = states.get(str(r.get("state")), 0) + 1
        ctx.meta["results"] = len(out)
        result = {"matched": len(rows), "returned": len(out), "runs": out}
        if states:
            result["states"] = states
        return _dump(result), False

    return _call(body)


# ----------------------------------------------------------------- jobs

JOB_KEYS = ("id", "kind", "name", "state", "stage", "started", "ended", "updated", "elapsed_s", "pid",
            "exit", "failed_stages", "waiting_on", "source", "script")


def job_row(job: dict, stages: bool) -> dict:
    out = pick(job, JOB_KEYS)
    for key in ("name", "stage", "waiting_on", "script", "source"):
        if isinstance(out.get(key), str):
            out[key] = safe_text(out[key], 200)
    if isinstance(out.get("waiting_on"), dict):
        w = out["waiting_on"]
        out["waiting_on"] = {"pid": w.get("pid") if isinstance(w.get("pid"), int) else None,
                             "job": safe_text(w.get("job"), 120), "label": safe_text(w.get("label"), 120)}
    if job.get("detail") is not None:
        out["detail"] = safe_text(job.get("detail"), 300)
    out["logs"] = ids(job.get("logs"))
    links = job.get("links") or {}
    out["links"] = {"runs": ids(links.get("runs")), "jobs": ids(links.get("jobs")),
                    "train": links.get("train") if isinstance(links.get("train"), str) else None}
    if stages:
        out["stages"] = [
            {k: safe_text(s.get(k), 200) for k in ("name", "state", "started", "ended", "error", "detail")
             if s.get(k) is not None}
            for s in (job.get("stages") or [])[:40] if isinstance(s, dict)
        ]
    return out


def tool_list_jobs(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    limit = _int(args, "limit", 15, 1, 100)
    state = str(args.get("state") or "").strip() or None
    stages = bool(args.get("stages"))

    def body():
        try:
            data = _get("/api/jobs", {"limit": 200 if state else limit})
        except ViewerNotFound:
            return JOBS_MISSING, True
        jobs = [j for j in data.get("jobs") or [] if isinstance(j, dict) and (not state or j.get("state") == state)]
        page = [job_row(j, stages or j.get("state") in ("running", "waiting")) for j in jobs[:limit]]
        ctx.meta["results"] = len(page)
        return _dump({"checked": data.get("checked"), "counts": numbers_only(data.get("counts") or {}),
                      "returned": len(page), "jobs": page}), False

    return _call(body)


def tool_get_job(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    job_id = str(args.get("job_id") or "").strip()
    if not job_id or len(job_id) > 200 or "/" in job_id:
        return "job_id is required (an id from list_jobs).", True

    def body():
        try:
            job = _get(f"/api/jobs/{_seg(job_id)}")
        except ViewerNotFound:
            try:
                _get("/api/jobs", {"limit": 1})
            except ViewerNotFound:
                return JOBS_MISSING, True
            return "No job with that id. Use list_jobs for ids.", True
        ctx.meta["results"] = 1
        return _dump(job_row(job, True)), False

    return _call(body)


def filter_log_lines(lines) -> tuple[list[str], int]:
    out, hidden = [], 0
    for line in lines:
        line = str(line)
        if line.startswith("[line hidden"):
            out.append(line)
        elif looks_like_sentence(line):
            hidden += 1
            out.append("[line hidden: may contain sentence text]")
        else:
            out.append(line[:500])
    return out, hidden


def tool_job_log(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    job_id = str(args.get("job_id") or "").strip()
    if not job_id or len(job_id) > 200 or "/" in job_id:
        return "job_id is required (an id from list_jobs).", True
    tail = _int(args, "tail", 60, 1, MAX_LOG_TAIL)
    which = str(args.get("log") or "").strip() or None
    if which and not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", which):
        return "log must be a log name from the job's logs list (e.g. queue, train, stdout).", True

    def body():
        try:
            data = _get(f"/api/jobs/{_seg(job_id)}/log", {"tail": tail, "log": which})
        except ViewerNotFound as exc:
            try:
                _get("/api/jobs", {"limit": 1})
            except ViewerNotFound:
                return JOBS_MISSING, True
            return f"Not found: {exc or 'no such job or log'}. Use list_jobs for ids and log names.", True
        lines, extra = filter_log_lines(data.get("lines") or [])
        ctx.meta["results"] = len(lines)
        out = {**pick(data, ("id", "log", "file", "size", "truncated")),
               "available": ids(data.get("available")),
               "hidden_lines": int(data.get("hidden_lines") or 0) + extra,
               "lines": lines}
        return _dump(out), False

    return _call(body)


def proc(entry: dict) -> dict:
    """A GPU process or lock holder: pid, job id, short command, memory."""
    out = numbers_only(pick(entry, ("pid", "mem_mib")))
    for key in ("job", "command", "process"):
        if entry.get(key):
            out[key] = safe_text(entry.get(key), 160)
    return out


def tool_gpu_status(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    def body():
        try:
            data = _get("/api/gpu")
        except ViewerNotFound:
            return JOBS_MISSING, True
        gpus = [{**numbers_only(pick(g, ("index", "util_pct", "mem_used_mib", "mem_total_mib", "temp_c"))),
                 "name": safe_text(g.get("name"), 60)} for g in data.get("gpus") or [] if isinstance(g, dict)]
        apps = [proc(a) for a in data.get("apps") or [] if isinstance(a, dict)]
        locks = {}
        for name, lock in (data.get("locks") or {}).items():
            if isinstance(lock, dict):
                locks[str(name)] = {"held": lock.get("held"), "file": safe_text(lock.get("file"), 120),
                                    "holders": [proc(h) for h in lock.get("holders") or [] if isinstance(h, dict)],
                                    "waiters": [proc(w) for w in lock.get("waiters") or [] if isinstance(w, dict)]}
        ctx.meta["results"] = len(gpus)
        return _dump({"checked": data.get("checked"), "available": data.get("available"),
                      "error": safe_text(data.get("error"), 200), "gpus": gpus, "apps": apps,
                      "apps_visible": data.get("apps_visible"), "locks": locks}), False

    return _call(body)


# ----------------------------------------------------------------- registry

_NOTE = (" Returns aggregate numbers, configs, ids, paths and timestamps only; sentence text, transcripts and "
         "per-trial predictions are never returned.")

TOOLS = [
    McpTool(
        name="list_runs",
        title="List B2T benchmark runs",
        description="List brain-to-text benchmark runs from the b2t harness viewer, newest first (or best WER first "
        "with sort='wer'). Each row: run id, acoustic model and its registry ID, LM, scope, WER with 95% CI, seen/unseen "
        "WER, PER, timing headline. Use it to find run ids or answer 'what is the best/latest result for X'. Paginate "
        "with offset." + _NOTE,
        input_schema={"type": "object", "properties": {
            "filter": {"type": "string", "description": "Case-insensitive substring of run id, pipeline, acoustic model, its ID (e.g. 'G2_1') or LM."},
            "tier": {"type": "string", "enum": ["standard", "sweep", "paced"], "description": "Only runs of this tier."},
            "sort": {"type": "string", "enum": ["newest", "wer"], "default": "newest"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            "offset": {"type": "integer", "minimum": 0, "default": 0}},
            "additionalProperties": False},
        func=tool_list_runs,
        scope=B2T_READ,
    ),
    McpTool(
        name="get_run_summary",
        title="B2T run summary",
        description="One benchmark run's configuration and aggregate results: pipeline (acoustic checkpoint, LM, decode "
        "settings), scope and trial counts, git head, WER/CI, seen/unseen, PER, revisions, LM error attribution, LM compute "
        "and timing. Use after list_runs when you need the details of a run." + _NOTE,
        input_schema={"type": "object", "properties": {
            "run_id": {"type": "string", "description": "Full run id from list_runs."},
            "per_session": {"type": "boolean", "default": False, "description": "Also return WER per recording session."}},
            "required": ["run_id"], "additionalProperties": False},
        func=tool_get_run_summary,
        scope=B2T_READ,
    ),
    McpTool(
        name="compare_runs",
        title="Compare B2T runs",
        description="Compare 2-6 runs: headline metrics side by side, plus a paired bootstrap test of each run against "
        "the first (baseline): delta WER points with 95% CI and counts of trials improved/worsened. Runs must share a "
        "scope for the paired test. Use it to judge whether a change actually helped." + _NOTE,
        input_schema={"type": "object", "properties": {
            "run_ids": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 6,
                        "description": "Full run ids; the first is the baseline."},
            "per_session": {"type": "boolean", "default": False}},
            "required": ["run_ids"], "additionalProperties": False},
        func=tool_compare_runs,
        scope=B2T_READ,
    ),
    McpTool(
        name="get_registry",
        title="B2T model registry",
        description="The b2t model registry: registered acoustic models (with their MODELS.md IDs such as 'Y6_1' and "
        "whether the live player can stream them), language models, pipeline presets and the rescorer. Use it to resolve "
        "a model ID or name to its checkpoint and lineage before reading runs." + _NOTE,
        input_schema={"type": "object", "properties": {
            "kind": {"type": "string", "enum": ["pipelines", "acoustic", "lm", "rescorer"], "default": "pipelines"},
            "filter": {"type": "string", "description": "Substring of the name, an alias or the model ID."},
            "descriptions": {"type": "boolean", "default": False, "description": "Include each entry's description text."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 30}},
            "additionalProperties": False},
        func=tool_get_registry,
        scope=B2T_READ,
    ),
    McpTool(
        name="train_status",
        title="B2T training runs",
        description="Recent acoustic-model training runs started with `harness train`, most recently updated first: "
        "state (smoke_running, smoke_passed, registered, failed...), parent model, overrides, the research question, "
        "last loss / validation PER and the registered model. Use it to see what is training or how a training run ended."
        + _NOTE,
        input_schema={"type": "object", "properties": {
            "state": {"type": "string", "description": "Only runs in this state, e.g. 'registered' or 'smoke_running'."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10}},
            "additionalProperties": False},
        func=tool_train_status,
        scope=B2T_READ,
    ),
    McpTool(
        name="list_jobs",
        title="B2T jobs",
        description="Jobs on homebox's b2t queue (training runs and queue scripts), newest first: state, current stage, "
        "start/end times, PID, what it waits on, its log names, linked runs. Use it to answer 'what is running / did the "
        "overnight queue finish', then job_log for details." + _NOTE,
        input_schema={"type": "object", "properties": {
            "state": {"type": "string", "description": "Only jobs in this state, e.g. running, waiting, done, failed."},
            "stages": {"type": "boolean", "default": False, "description": "Include every job's stage list (always on for running jobs)."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 15}},
            "additionalProperties": False},
        func=tool_list_jobs,
        scope=B2T_READ,
    ),
    McpTool(
        name="get_job",
        title="B2T job details",
        description="One job from list_jobs in full: every stage with its state, start/end times and any error, what it "
        "waits on, exit code, linked runs and its log names. Use it to see where a queue is or which stage failed, then "
        "job_log for the log lines." + _NOTE,
        input_schema={"type": "object", "properties": {
            "job_id": {"type": "string", "description": "Job id from list_jobs."}},
            "required": ["job_id"], "additionalProperties": False},
        func=tool_get_job,
        scope=B2T_READ,
    ),
    McpTool(
        name="job_log",
        title="B2T job log tail",
        description="The last lines (max 200) of one job's log. Lines that may contain sentence text are replaced with "
        "a placeholder and counted in hidden_lines. Use it to see why a job failed or how far it got.",
        input_schema={"type": "object", "properties": {
            "job_id": {"type": "string", "description": "Job id from list_jobs."},
            "log": {"type": "string", "description": "Log name from the job's logs list: queue, commands, stdout, train, supervise or smoke (default: the main one)."},
            "tail": {"type": "integer", "minimum": 1, "maximum": MAX_LOG_TAIL, "default": 60}},
            "required": ["job_id"], "additionalProperties": False},
        func=tool_job_log,
        scope=B2T_READ,
    ),
    McpTool(
        name="gpu_status",
        title="B2T GPU and locks",
        description="homebox's GPU right now (utilization, memory, temperature, visible compute processes) and the b2t GPU "
        "locks (who holds job.lock / paced.lock, who waits). Check it before suggesting any GPU work: only one GPU job may "
        "run at a time.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        func=tool_gpu_status,
        scope=B2T_READ,
    ),
]
