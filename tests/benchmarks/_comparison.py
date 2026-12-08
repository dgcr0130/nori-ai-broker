import argparse
import json
from hashlib import sha256
from pathlib import Path
from time import perf_counter

import httpx

from nori_ai_broker.knowledge.documents import DocumentError, validate_document
from nori_ai_broker.knowledge.search import normalize, validate_vector


def safe_json(path):
    return json.loads(Path(path).read_text("utf-8"))


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n", "utf-8", newline="\n")


def build_input(corpus_path, query_path, root):
    documents, rejected = [], []
    for record in safe_json(corpus_path):
        bucket, key = record["bucket"], record["objectKey"]
        raw = (Path(root) / bucket / key).read_bytes()
        assert sha256(raw).hexdigest() == record["revision"], key
        prefix = key.rsplit("/", 1)[0] + "/"
        try:
            parsed = validate_document(raw, prefix=prefix)
        except DocumentError as failure:
            rejected.append({"objectKey": key, "reason": failure.reason, "line": failure.line})
            continue
        parents = [{
            "section": parent.section, "lineFrom": parent.line_from, "lineTo": parent.line_to,
            "body": parent.body, "children": [
                {"lineFrom": child.line_from, "lineTo": child.line_to, "body": child.body}
                for child in parent.children
            ],
        } for parent in parsed.parents]
        documents.append({**record, "title": parsed.title, "parents": parents})
    return {
        "documents": documents, "queries": safe_json(query_path), "rejected": rejected,
        "warmup": 5, "repeats": 12, "topK": 20, "parents": 6, "rrf": 60, "minCosine": 0.35,
    }


def _percentile(values):
    return sorted(values)[(95 * len(values) + 99) // 100 - 1] if values else None


def embed(fixture, url, model, space, batch_size):
    docs = [(child, f"{doc['title']} > {parent['section']}\n{child['body']}")
            for doc in fixture["documents"] for parent in doc["parents"] for child in parent["children"]]
    queries = [(query, normalize(query["text"])) for query in fixture["queries"]]
    sent, tokens = {}, {}
    with httpx.Client(base_url=url.rstrip("/") + "/", timeout=180.0, trust_env=False) as client:
        def run(rows, batch):
            timings = []
            usage = 0
            for start in range(0, len(rows), batch):
                subset = rows[start:start + batch]
                started = perf_counter()
                result = client.post("embeddings", json={"model": model, "input": [text for _, text in subset],
                                                         "encoding_format": "float"})
                result.raise_for_status()
                response = result.json()
                data = sorted(response["data"], key=lambda item: item["index"])
                assert len(data) == len(subset)
                for index, ((row, _), embedded) in enumerate(zip(subset, data, strict=True)):
                    assert index == embedded["index"]
                    validate_vector(embedded["embedding"], 1024)
                    row["vector"] = embedded["embedding"]
                timings.append((perf_counter() - started) * 1_000)
                usage += response.get("usage", {}).get("prompt_tokens", 0)
            return timings, usage

        run(queries[:fixture["warmup"]], 1)
        sent["ingest"], tokens["ingest"] = run(docs, batch_size)
        # 한 문서의 갱신 배치를 두 CPU 배포본에서 같은 순서로 재현합니다.
        first_doc = fixture["documents"][0]
        changed = [(dict(child), text + " 확인") for child, text in
                   docs[:sum(len(parent["children"]) for parent in first_doc["parents"])]]
        sent["update"], tokens["update"] = run(changed, batch_size)
        sent["query"], tokens["query"] = run(queries, 1)
        for _ in range(fixture["repeats"] - 1):
            values, used = run(queries, 1)
            sent["query"].extend(values)
            tokens["query"] += used
    fixture["space"] = space
    fixture["embedding"] = {
        "model": model, "batchSize": batch_size, "documents": len(docs), "queries": len(queries),
        "metrics": {name: {"calls": len(values), "p95Ms": _percentile(values), "elapsedMs": sum(values),
                           "tokens": tokens[name]} for name, values in sent.items()},
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("prepare", "embed"))
    parser.add_argument("--output", required=True)
    parser.add_argument("--corpus")
    parser.add_argument("--queries")
    parser.add_argument("--root")
    parser.add_argument("--input")
    parser.add_argument("--url")
    parser.add_argument("--model")
    parser.add_argument("--space")
    parser.add_argument("--batch-size", type=int, default=8)
    args = parser.parse_args()
    if args.action == "prepare":
        fixture = build_input(args.corpus, args.queries, args.root)
    else:
        fixture = safe_json(args.input)
        embed(fixture, args.url, args.model, args.space, args.batch_size)
    write_json(args.output, fixture)
