"""Run synthetic Linux suites; record Linux-specific gates and exact source hash."""
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = {
    "bot": {
        "test_media_limits.ASRGroupTests.test_close_during_processing_stops_whole_group_and_frees_temp_space",
        "test_media_limits.ASRGroupTests.test_timeout_stops_asr_grandchild_and_removes_decoded_audio",
        "test_media_limits.ProbeCleanupTests.test_real_hung_probe_is_gone_after_timeout",
        "test_telegram_receipts.ReceiptTests.test_killed_polling_process_recovers_committed_input",
    },
    "backup": set(),
}


def source_hash():
    digest = hashlib.sha256()
    files = sorted(path for folder in ("tgbot", "backup", "scripts", "telegram-api/egress") for path in (ROOT/folder).rglob("*")
                   if path.is_file() and (path.suffix in {".py", ".sh", ".txt", ".md"} or path.name.startswith("Dockerfile")))
    for path in files:
        digest.update(path.relative_to(ROOT).as_posix().encode()+b"\0"+path.read_bytes()+b"\0")
    digest.update((ROOT/"compose.linux-tests.yml").read_bytes())
    return digest.hexdigest()


class Result(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.executed = set()

    def startTest(self, test):
        super().startTest(test)
        self.executed.add(test.id())


def run_suite(name, output):
    source = ROOT/("tgbot" if name == "bot" else "backup")
    os.chdir(source)
    sys.path.insert(0, str(source))
    suite = unittest.defaultTestLoader.discover(str(source), pattern="test_*.py")
    result = unittest.TextTestRunner(verbosity=2, resultclass=Result).run(suite)
    skipped = {test.id(): reason for test, reason in result.skipped}
    missing = sorted(REQUIRED[name]-result.executed)
    skipped_required = sorted(REQUIRED[name] & skipped.keys())
    summary = {
        "suite": name, "platform": platform.platform(), "python": platform.python_version(),
        "source_sha256": source_hash(), "tests_run": result.testsRun,
        "errors": len(result.errors), "failures": len(result.failures),
        "skipped": [{"test": test, "reason": reason} for test, reason in skipped.items()],
        "required_linux_missing": missing, "required_linux_skipped": skipped_required,
        "successful": result.wasSuccessful() and result.testsRun > 0 and not missing and not skipped_required,
        "scope": "Synthetic unit/process tests only; no live backup/restore or external integrations",
    }
    (output/(name+".json")).write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return 0 if summary["successful"] else 1


def main():
    if sys.platform != "linux":
        raise SystemExit("This verification must run on Linux with container init.")
    output = Path(os.environ.get("LINUX_TEST_RESULTS", "/results")).resolve()
    if len(sys.argv) == 2 and sys.argv[1] in REQUIRED:
        return run_suite(sys.argv[1], output)
    if len(sys.argv) != 1:
        raise SystemExit("No arguments are required.")
    output.mkdir(parents=True, exist_ok=True)
    results = []
    for name in REQUIRED:
        with (output/(name+".log")).open("x", encoding="utf-8") as log:
            child = subprocess.run([sys.executable, "-X", "utf8", str(Path(__file__).resolve()), name],
                                   stdout=log, stderr=subprocess.STDOUT, check=False)
        results.append(child.returncode == 0)
        print(name+": "+("passed" if results[-1] else "failed; see its log"), flush=True)
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
