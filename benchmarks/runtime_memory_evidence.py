"""One fresh-process retained-heap sample; run separately from time benchmarks.

Example: uv run python -m benchmarks.runtime_memory_evidence --routes 4
Tracing starts after imports and includes declarations and compilation. Retained
bytes are sampled after GC with the runtime (and optional verification report)
alive. This measures Python allocations, not process RSS.
"""

import argparse
import gc
import hashlib
import inspect
import json
import platform
import tracemalloc
from pathlib import Path

from benchmarks.graph_memory_fixture import build
from clean_ioc import container


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--routes", type=int, default=4)
    parser.add_argument("--operation", choices=("build", "verify"), default="build")
    arguments = parser.parse_args()
    gc.collect()
    tracemalloc.start()
    fixture = build(arguments.routes, operation=arguments.operation)
    try:
        gc.collect()
        retained, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        records = fixture.runtime._plan.graph._records
        if records is None:
            raise AssertionError("Runtime graph was not frozen")
        container_path = Path(container.__file__)
        source_hashes = {"container_sha256": hashlib.sha256(container_path.read_bytes()).hexdigest()}
        for key, definition in (
            ("compiler_sha256", container._Compiler),
            ("preparation_sha256", container._prepare_compilation),
            ("verification_sha256", container._compile_with_report),
        ):
            path = Path(inspect.getfile(definition))
            if path != container_path:
                source_hashes[key] = hashlib.sha256(path.read_bytes()).hexdigest()
        evidence_path = container_path.with_name("_compiler_evidence.py")
        if evidence_path.is_file():
            source_hashes["compiler_evidence_sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
        print(
            json.dumps(
                {
                    "python": platform.python_version(),
                    "platform": platform.platform(),
                    **source_hashes,
                    "routes": arguments.routes,
                    "operation": arguments.operation,
                    "traced_retained_bytes": retained,
                    "traced_peak_bytes": peak,
                    "runtime_records": len(records),
                    "selected_registrations": len(fixture.runtime.selected_registrations),
                }
            )
        )
    finally:
        tracemalloc.stop()
        fixture.runtime.__exit__()
        if fixture.analysis is not None:
            fixture.analysis.close()


if __name__ == "__main__":
    main()
