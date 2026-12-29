"""Matched offline controls. No hosted models, existing server or production data."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
from collections import Counter

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from benchmark.config import Config, SCORED_CATEGORIES
from benchmark.ingest import load_conversations
from benchmark.ironmem_client import IronMemClient
from benchmark.judge import normalize_ground_truth
from benchmark.query import build_context, deterministic_hint_queries, rrf_fuse
from scripts.legacy_normalizer import normalize_answer_for_question as legacy


def extract(question, memories):
    """Fixed extractive control. Pick a sentence without consulting the reference."""

    def terms(s):
        return set(re.findall(r"\w{3,}", s.casefold()))

    query = terms(question)
    sentences = [
        s
        for m in memories
        for s in re.split(r"(?<=[.?!])\s+", m["summary"].partition(": ")[2])
        if s
    ]
    return max(sentences, key=lambda s: len(query & terms(s)), default="")


def exact(a, b):
    def clean(text):
        return " ".join(text.casefold().split()).rstrip(".!?")

    return int(bool(clean(b)) and clean(a) == clean(b))


def token_f1(answer, gold):
    """Multiset overlap gives partial credit when extracted sentences include extra words."""
    a = Counter(re.findall(r"\w+", answer.casefold()))
    b = Counter(re.findall(r"\w+", gold.casefold()))
    total = a.total() + b.total()
    return 2 * (a & b).total() / total if total else 0.0


def measure(counts, evidence, hits, raw, rewritten, gold):
    counts["questions"] += 1
    if evidence:
        counts["labeled_questions"] += 1
        counts["evidence"] += len(evidence)
        counts["found"] += len(evidence & hits)
    a, b = exact(raw, gold), exact(rewritten, gold)
    counts["raw_overlap"] += token_f1(raw, gold)
    counts["normalized_overlap"] += token_f1(rewritten, gold)
    counts["raw_correct"] += a
    counts["normalized_correct"] += b
    counts["changes"] += int(raw != rewritten)
    counts["corrections"] += int(b > a)
    counts["regressions"] += int(b < a)


def summarize(c):
    return dict(
        {key: v for key, v in c.items() if not key.endswith("_overlap")},
        raw_token_f1=c["raw_overlap"] / c["questions"],
        normalized_token_f1=c["normalized_overlap"] / c["questions"],
        recall=c["found"] / c["evidence"] if c["evidence"] else None,
        raw_accuracy=c["raw_correct"] / c["questions"],
        normalized_accuracy=c["normalized_correct"] / c["questions"],
    )


async def evaluate(client, data):
    counts = {
        key: Counter() for key in ("baseline", "hints", "legacy_rewrites", "both")
    }
    seen = set()
    for conv in load_conversations(str(data)):
        project = "/benchmark/locomo/" + conv.sample_id + "__turns"
        dialogue = {}
        for session in conv.sessions:
            for turn in session.turns:
                response = await client.remember(project, turn.as_line(), tags="locomo")
                dialogue[response["memory_id"]] = turn.dia_id
        for i, qa in enumerate(conv.qa):
            cat = int(qa["category"])
            if cat not in SCORED_CATEGORIES:
                continue
            key = (conv.sample_id, qa.get("question_id") or i)
            if key in seen:
                raise ValueError("duplicate question")
            seen.add(key)
            question = qa["question"]
            evidence = set(qa.get("evidence") or [])
            gold = normalize_ground_truth(qa["answer"], cat)
            queries = list(
                dict.fromkeys([question, *deterministic_hint_queries(question)])
            )
            lists = [await client.get_context(project, q, limit=25) for q in queries]
            by_id = {m["id"]: m for group in lists for m in group}
            fused = rrf_fuse([[m["id"] for m in group] for group in lists])[:25]
            for plain, changed, items in (
                ("baseline", "legacy_rewrites", lists[0]),
                ("hints", "both", [by_id[mid] for mid in fused]),
            ):
                raw = extract(question, items)
                rewritten, _ = legacy(question, raw, build_context(items))
                hits = {dialogue[m["id"]] for m in items}
                measure(counts[plain], evidence, hits, raw, raw, gold)
                measure(counts[changed], evidence, hits, raw, rewritten, gold)
        print(conv.sample_id, len(seen), file=sys.stderr, flush=True)
    if not seen:
        raise ValueError("no scored questions")
    return {k: summarize(v) for k, v in counts.items()}


def replay(path):
    """Re-score paired answers from saved traces without inventing missing retrieval evidence."""
    counts = Counter()
    artifact = json.loads(path.read_text())
    for row in artifact["per_question"]:
        if row["category_int"] not in SCORED_CATEGORIES:
            continue
        if row["error"] or row["score"] is None:
            raise ValueError("incomplete historical result")
        trace = (row["answer_trace"] or {}).get("answer_normalization")
        after = row["generated_answer"]
        if trace and trace["after"] != after:
            raise ValueError("normalization trace mismatch")
        before = trace["before"] if trace else row.get("raw_answer", after)
        gold = normalize_ground_truth(row["ground_truth"], row["category_int"])
        measure(counts, set(), set(), before, after, gold)
    return {
        "artifact_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "judge": "exact",
        "paired_answers": summarize(counts),
    }


async def run(binary, data):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        db = root / "control.db"
        token = secrets.token_hex(32)
        cfg = root / "settings.json"
        cfg.write_text(
            json.dumps(
                {
                    "port": port,
                    "db_path": str(db),
                    "embedding": {"provider": "none"},
                    "scheduler": {"enabled": False},
                    "agent_keys": [
                        {"token": token, "agent_id": "control", "namespaces": ["local"]}
                    ],
                }
            )
        )
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(root),
            "TMPDIR": str(root),
            "IRONMEM_INCLUDE_BENCHMARKS": "1",
        }
        config = Config(ironmem_url=f"http://127.0.0.1:{port}", max_retries=1)
        version = subprocess.check_output(
            [binary, "--version"], env=env, text=True
        ).strip()
        proc = subprocess.Popen(
            [binary, "--config", cfg, "server"],
            env=env,
            cwd=root,
            stdout=subprocess.DEVNULL,
        )
        try:
            async with httpx.AsyncClient(
                trust_env=False, headers={"Authorization": "Bearer " + token}
            ) as http:
                client = IronMemClient(config, http)
                for _ in range(150):
                    if proc.poll() is not None:
                        raise RuntimeError("isolated server exited")
                    try:
                        r = await http.get(config.ironmem_url + "/status")
                    except httpx.ConnectError:
                        await asyncio.sleep(0.1)
                        continue
                    status = r.raise_for_status().json()
                    if (
                        status["db_path"] != str(db)
                        or status["memories"]
                        or not db.is_file()
                    ):
                        raise RuntimeError("refusing non-fixture database")
                    break
                else:
                    raise TimeoutError("isolated server unavailable")
                return {
                    "version": version,
                    "dataset_sha256": hashlib.sha256(data.read_bytes()).hexdigest(),
                    "k": 25,
                    "answerer": "sentence-overlap",
                    "judge": "exact",
                    "arms": await evaluate(client, data),
                }
        finally:
            proc.terminate()
            proc.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--data", type=Path)
    parser.add_argument("--historical", type=Path)
    args = parser.parse_args()
    if args.historical and not (args.binary or args.data):
        report = replay(args.historical)
    elif args.binary and args.data and not args.historical:
        report = asyncio.run(run(args.binary.resolve(), args.data))
    else:
        parser.error("use --binary and --data together, or --historical alone")
    print(json.dumps(report, indent=2))
