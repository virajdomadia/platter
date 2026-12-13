"""Ship compiled bytecode with a prebuilt Vercel Python function.

Why: Vercel's Python builder leaves every `__pycache__` out of the bundle, and the function's disk
is read-only, so Python recompiles every module it imports on every cold start. That compile is
about two thirds of a cold start's CPU, and Active CPU is the Hobby limit that paused the account
on 2026-12-09.

Run after `vercel build` and before `vercel deploy --prebuilt`, from the directory `vercel build`
ran in, with the same Python minor version as the function's runtime:

    python scripts/vercel_pyc.py

For every `.py` file in each Python function's `filePathMap`, it writes an unchecked-hash `.pyc`
(valid whatever the file times are after upload) under `.vercel/output/pyc/` and maps it to
`<dir>/__pycache__/<name>.cpython-3XX.pyc` beside its source, where the interpreter looks first.
"""

from __future__ import annotations

import json
import py_compile
import sys
from pathlib import Path

OUTPUT = Path(".vercel/output")
STORE = OUTPUT / "pyc"
TASK_ROOT = "/var/task"


def main() -> int:
    tag = sys.implementation.cache_tag  # e.g. cpython-312
    functions = [p for p in (OUTPUT / "functions").rglob(".vc-config.json")]
    if not functions:
        print("vercel_pyc: no functions in .vercel/output; run `vercel build` first", file=sys.stderr)
        return 1
    done = 0
    for config_path in functions:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        runtime = config.get("runtime", "")
        if not runtime.startswith("python"):
            continue
        want = "cpython-" + runtime.removeprefix("python").replace(".", "")
        if want != tag:
            print(f"vercel_pyc: runtime is {runtime} but this is {tag}; use the same Python", file=sys.stderr)
            return 1
        file_map: dict[str, str] = config["filePathMap"]
        added: dict[str, str] = {}
        skipped = 0
        for key, source in file_map.items():
            if not key.endswith(".py"):
                continue
            target_key = f"{Path(key).parent.as_posix()}/__pycache__/{Path(key).stem}.{tag}.pyc".lstrip("./")
            stored = STORE / config_path.parent.name / target_key
            try:
                py_compile.compile(
                    source,
                    cfile=str(stored),
                    dfile=f"{TASK_ROOT}/{key}",
                    doraise=True,
                    invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
                )
            except (py_compile.PyCompileError, SyntaxError, UnicodeDecodeError):
                skipped += 1  # e.g. a template that only looks like Python
                continue
            added[target_key] = stored.as_posix()
        file_map.update(added)
        config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        print(f"vercel_pyc: {config_path.parent.name}: {len(added)} .pyc added, {skipped} skipped")
        done += 1
    if not done:
        print("vercel_pyc: no Python functions found", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
