"""在固定的制度语料上比较 RRF 及 RRF 加本地重排。"""
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from math import ceil
from pathlib import Path
from statistics import mean, median
from time import perf_counter

from langchain_core.documents import Document
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from app.config import ROOT
from app.core.llm import get_embeddings, get_llm, get_reranker
from app.db import open_db
from app.graph.prompts import KNOWLEDGE_RULES, SYSTEM_PROMPT
from app.repositories.documents import DocumentRepository
from app.services.documents import DocumentService, split_handbook, validate_text
from app.services.evidence import EvidenceModel, present
from app.services.retrieval import (
    CANDIDATE_LIMIT, RECALL_K, RRF_K, TOP_K, ApiRetriever, RankedRetriever,
    retrieval_payload,
)

HERE = Path(__file__).resolve().parent
ARMS = ("rrf", "rrf_rerank")


def load_suite(suite_name="standard"):
    fixture = (HERE / "rag_cases.json").read_bytes()
    cases = json.loads(fixture)
    paths = [ROOT / "data" / "员工手册.txt", *sorted((HERE / "rag_corpus").glob("*.txt"))]
    if suite_name == "stress":
        paths.append(HERE / "rag_stress_corpus.txt")
    docs = {path.name: path.read_bytes() for path in paths}
    chunks = {
        name: split_handbook(Document(page_content=validate_text(name, raw)))
        for name, raw in docs.items()
    }
    if not cases or len(cases) != len({case["id"] for case in cases}):
        raise ValueError("评测题为空或题号重复。")
    for case in cases:
        if not case["question"].strip():
            raise ValueError(f"{case['id']} 的问题为空。")
        for gold in case["gold"]:
            gold["chunks"] = [
                chunk.metadata["chunk_id"] for chunk in chunks[gold["file"]]
                if gold["quote"].strip() and gold["quote"] in chunk.page_content
            ]
            if not gold["chunks"]:
                raise ValueError(f"{case['id']} 标注的原句未出现在实际分块中：{gold['file']}")
    return cases, docs, {
        "name": suite_name,
        "cases_sha256": hashlib.sha256(fixture).hexdigest(),
        "documents": {
            name: {"sha256": hashlib.sha256(raw).hexdigest(), "chunks": len(chunks[name])}
            for name, raw in docs.items()
        },
    }


def same_source(candidate, gold):
    return candidate["filename"] == gold["file"] and candidate["chunk_id"] in gold["chunks"]


def scores(candidates, gold):
    if not gold:
        return None
    ranks = [
        next((rank for rank, candidate in enumerate(candidates, 1) if same_source(candidate, ref)), None)
        for ref in gold
    ]
    found = [rank for rank in ranks if rank is not None]
    first = min(found, default=None)
    return {
        "hit": bool(found), "top1": first == 1,
        "all_evidence": len(found) == len(gold),
        "recall": len(found) / len(gold), "reciprocal_rank": 1 / first if first else 0,
        "gold_ranks": ranks,
    }


def evaluate_case(case, base, rankers):
    question = case["question"]
    start = perf_counter()
    shared = base.search(question, top_k=CANDIDATE_LIMIT)
    shared_ms = (perf_counter() - start) * 1000
    if any(note.startswith("bm25_failed") for note in shared.notes):
        raise RuntimeError(f"{case['id']} 的 BM25 失败：{shared.notes}")
    pool = retrieval_payload(shared)["candidates"]
    row = {
        **case, "recall_ms": shared_ms, "recall_mode": shared.actual_mode, "recall_notes": shared.notes,
        "pool": pool, "pool_scores": scores(pool, case["gold"]),
    }
    for name, ranker in zip(ARMS, rankers, strict=True):
        start = perf_counter()
        result = ranker.search(question, TOP_K, candidates=shared)
        rank_ms = (perf_counter() - start) * 1000
        if name == "rrf_rerank" and result.rerank_status != "applied":
            raise RuntimeError(f"{case['id']} 的本地重排未应用：{result.notes}")
        if len(result.hits) != min(TOP_K, len(pool)):
            raise RuntimeError(f"{case['id']} 的 {name} 返回数量与共同候选量不一致。")
        payload = retrieval_payload(result)
        row[name] = {
            **payload, "rank_ms": rank_ms, "total_ms": shared_ms + rank_ms,
            "scores": scores(payload["candidates"], case["gold"]),
        }
    return row


def average_scores(results):
    if not results:
        return None
    return {"n": len(results)} | {
        key: mean(result[key] for result in results)
        for key in ("hit", "top1", "all_evidence", "recall", "reciprocal_rank")
    }


def comparison(rows):
    answerable = [row for row in rows if row["gold"]]
    return {"answerable": len(answerable), "unanswerable": len(rows) - len(answerable)} | {
        name: average_scores([row[name]["scores"] for row in answerable])
        for name in ARMS
    } | {"candidate_pool": average_scores([row["pool_scores"] for row in answerable])}


def latency(values):
    ordered = sorted(values)
    return {
        "median": round(median(ordered), 3),
        "p95": round(ordered[ceil(len(ordered) * 0.95) - 1], 3),
    }


def summarize(rows):
    positives = [row for row in rows if row["gold"]]
    rescued, regressed, recall_misses = [], [], []
    for row in positives:
        before = row["rrf"]["scores"]["hit"]
        after = row["rrf_rerank"]["scores"]["hit"]
        if after and not before:
            rescued.append(row["id"])
        if before and not after:
            regressed.append(row["id"])
        if not row["pool_scores"]["hit"]:
            recall_misses.append(row["id"])
    return {
        **comparison(rows),
        "by_category": {
            category: comparison([row for row in rows if row["category"] == category])
            for category in dict.fromkeys(row["category"] for row in rows)
        },
        "recall_modes": dict(Counter(row["recall_mode"] for row in rows)),
        "hybrid_only": comparison([row for row in rows if row["recall_mode"] == "hybrid"]),
        "hit_gained": rescued,
        "hit_lost": regressed,
        "no_gold_in_pool": recall_misses,
        "latency_ms": {
            "shared_recall": latency([row["recall_ms"] for row in rows]),
            **{name: latency([row[name]["total_ms"] for row in rows]) for name in ARMS},
            "paired_added": latency([
                row["rrf_rerank"]["rank_ms"] - row["rrf"]["rank_ms"] for row in rows
            ]),
        },
    }


def evaluate_citation(model, row, arm):
    question = row["question"]
    payload = {key: row[arm][key] for key in ("candidates", "retrieval")}
    messages = [
        SystemMessage(content=SYSTEM_PROMPT + "\n" + KNOWLEDGE_RULES),
        HumanMessage(content=question),
        AIMessage(content="", tool_calls=[{
            "name": "search_handbook", "id": "eval-handbook", "args": {"question": question},
        }]),
        ToolMessage(
            content=json.dumps(payload, ensure_ascii=False),
            name="search_handbook", tool_call_id="eval-handbook", status="success",
        ),
    ]
    reply = model.invoke(messages)
    view = present([*messages, reply])
    citations = view["evidence"]
    if row["gold"]:
        def supports(citation, gold):
            return same_source(citation, gold) and gold["quote"] in citation["quote"]

        correct = (
            view["answer_status"] == "evidence_checked"
            and all(any(supports(cite, gold) for cite in citations) for gold in row["gold"])
            and all(any(supports(cite, gold) for gold in row["gold"]) for cite in citations)
        )
    else:
        correct = view["answer_status"] == "insufficient"
    return {
        "status": view["answer_status"], "correct": correct, "citations": citations,
        "text": view["text"], "raw_reply": reply.content,
    }


def sample_citations(rows):
    base_model = get_llm(1024).model_copy(update={"temperature": 0.0})
    model = EvidenceModel(base_model)
    examples = []
    for row in rows:
        if not row.get("citation_sample"):
            continue
        print(f"引用抽测 {row['id']}", flush=True)
        checks = {name: evaluate_citation(model, row, name) for name in ARMS}
        examples.append({"id": row["id"], "answerable": bool(row["gold"]), **checks})
    return {"model": base_model.model, "temperature": 0.0, "cases": examples}


def print_summary(summary):
    for name in ARMS:
        metrics = summary[name]
        if metrics:
            hits = round(metrics["hit"] * metrics["n"])
            timing = summary["latency_ms"][name]
            print(f"{name:12} Hit@{TOP_K} {hits}/{metrics['n']} = {metrics['hit']:.1%} "
                  f"MRR@{TOP_K} {metrics['reciprocal_rank']:.3f} "
                  f"P50 {timing['median']:.1f} ms / P95 {timing['p95']:.1f} ms")
    added = summary["latency_ms"]["paired_added"]
    print(f"单题配对额外耗时 P50 {added['median']:.1f} ms / P95 {added['p95']:.1f} ms")


def save_report(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("standard", "stress"), default="standard",
                        help="stress 在相同标注题下加入专项例外条款")
    parser.add_argument("--validate", action="store_true", help="只核对文档分块与人工标注")
    parser.add_argument("--citations", action="store_true", help="另调用聊天模型抽测证据选择和资料不足")
    args = parser.parse_args()

    cases, docs, suite = load_suite(args.suite)
    n_chunks = sum(data["chunks"] for data in suite["documents"].values())
    print(f"固定语料 {len(docs)} 份文档、{n_chunks} 个文本块、{len(cases)} 道题", flush=True)
    if args.validate:
        return
    when = datetime.now(timezone.utc)
    path = ROOT / "artifacts" / "rag_eval" / when.strftime("%Y%m%dT%H%M%S_%fZ") / "result.json"

    embeddings = get_embeddings()
    reranker = get_reranker()
    with open_db(autocommit=True) as connection:
        extension = connection.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'").fetchone()
        if extension is None:
            raise RuntimeError("当前数据库尚未安装 pgvector，请先运行 app.manage setup。")
        store = DocumentRepository(temporary_connection=connection)
        store.setup()
        service = DocumentService(store)
        for name, raw in docs.items():
            service.upload(name, raw)

        document_rows = store.chunks()
        if len(document_rows) != n_chunks:
            raise RuntimeError("实际入库块数和标注使用的块数不一致。")
        base = ApiRetriever(store, document_rows, embeddings, "hybrid")
        rankers = RankedRetriever(base), RankedRetriever(base, reranker, enabled=True)
        # 模型初始化、文档入库及预热都在计时之外。
        evaluate_case({"id": "warmup", "question": "企业工作日的出勤和费用报销有哪些规定？", "gold": []},
                      base, rankers)
        rows = []
        for number, case in enumerate(cases, 1):
            rows.append(evaluate_case(case, base, rankers))
            if number % 10 == 0 or number == len(cases):
                print(f"已评估 {number}/{len(cases)}", flush=True)

    summary = summarize(rows)
    report = {
        "started_at_utc": when.isoformat(),
        "suite": suite,
        "config": {
            "recall_k_each": RECALL_K, "candidate_limit": CANDIDATE_LIMIT, "rrf_k": RRF_K, "top_k": TOP_K,
            "embedding": embeddings.model, "pgvector": extension["extversion"],
            "reranker": {key: value for key, value in reranker.info.items() if key != "cache_dir"},
        },
        "timing_scope": "预热后单线程检索，共用同一次向量与 BM25 召回及融合。两组各加本组排序时间。",
        "summary": summary,
        "cases": rows,
    }
    save_report(path, report)
    print_summary(summary)
    print(f"逐题报告 {path}", flush=True)
    if args.citations:
        report["citation_sample"] = sample_citations(rows)
        save_report(path, report)


if __name__ == "__main__":
    main()
