"""Run the relevant offline suite in a disposable configuration and working directory."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from config_store import ConfigStore, read_document
from test_config_store import LLM_TEST_ENV

ROOT = Path(__file__).resolve().parent
TESTS = [
    "test_deepseek_search.py",
    "test_scoring_quality.py",
    "test_bing_source_recovery.py",
    "test_pr28_quality.py",
    "test_platform_automation.py",
    "test_search_date_fallback.py",
    "test_jfdaily_content.py",
    "test_content_fallback.py",
    "test_msn_content.py",
    "test_tencent_content.py",
    "test_news_freshness.py",
    "test_pr27_comprehensive.py",
    "test_government_affairs_evaluation.py",
    "test_news_summary_view.py",
    "test_government_affairs_feature.py",
    "test_government_affairs_fetch_recovery.py",
    "test_government_affairs_scoring.py",
    "test_government_affairs_log_failure.py",
    "test_government_affairs_config.py",
    "test_wechat_collector.py",
    "test_wechat_notifications.py",
    "test_wechat_pipeline.py",
    "test_wechat_source_context.py",
    "test_wechat_process_lifetime.py",
    "test_pipeline_failures.py",
    "test_home_performance.py", "test_llm_settings.py",
    "test_config_store.py", "test_config_integration.py", "test_config_system.py", "test_config_review.py", "test_config_followup.py", "test_bank_news_feature.py",
    "test_historical_date_filter.py", "test_write_to_mysql_dedup.py",
    "test_business_type_feature.py", "test_feishu_sender.py",
]

# Applied in the runner process and, via sitecustomize.py on PYTHONPATH, in
# every Python child process the suite spawns.
GUARDS = """
# Block accidental network access even if a test forgets to mock an SDK.
import socket
import sys
def _blocked(*args, **kwargs):
    raise AssertionError('Offline test attempted network access; mock the service')
socket.socket.connect = _blocked
socket.create_connection = _blocked

# load_dotenv(override=False) would otherwise refill LLM_* (and other)
# variables from the developer's real .env; tests must stay hermetic.
import dotenv
dotenv.dotenv_values = lambda *a, **k: {}
dotenv.load_dotenv = lambda *a, **k: False
"""


def main():
    args = sys.argv[1:]
    private = "--private-scoring" in args
    tests = TESTS
    if private:
        args.remove("--private-scoring")
        tests = ["test_scoring_quality.py", "tests/private_scoring_checks.py"]
        if not (ROOT / "scoring_quality/calibration.py").is_file():
            raise SystemExit("--private-scoring 需要本地私有校准模块和候选文件，常规回归请使用 python run_config_tests.py")
    with tempfile.TemporaryDirectory(prefix="serp-offline-tests-") as directory:
        path = Path(directory)
        store = ConfigStore(path / "runtime.sqlite3")
        store.initialize(read_document(ROOT / "config_defaults.json"), {"kind": "test-suite"})
        # sitecustomize.py is found via PYTHONPATH (cwd is NOT searched at
        # interpreter startup), so the temp dir must be on PYTHONPATH for the
        # guards to reach every Python process the suite spawns.
        sitecustomize = path / "sitecustomize.py"
        sitecustomize.write_text(GUARDS, encoding="utf-8")
        env = {**os.environ, "SERP_CONFIG_STORE": str(store.path), "SERP_CONFIG_REVISION": "",
               "PYTHONPATH": str(path) + os.pathsep + str(ROOT), "PYTHONDONTWRITEBYTECODE": "1",
               "MYSQL_HOST": "127.0.0.1", "MYSQL_PORT": "1", "MYSQL_USER": "offline_test",
               "MYSQL_PASSWORD": "offline_test", "MYSQL_DB": "offline_test", "MYSQL_TABLE": "scored_news_test",
               "SERPAPI_KEY": "offline-test-key", "GNEWS_API_KEY": "offline-test-key",
               "ENABLE_DEEPSEEK_SEARCH": "0", "DEEPSEEK_SEARCH_API_KEY": "",
               "SERP_SCORING_PREVIEW": "", "SERP_TEST_PRIVATE_SCORING": "1" if private else "0",
               "WECHAT_API_KEY": "", "WECHAT_API_VERIFYCODE": "", "WECHAT_API_BASE_URL": "",
               "ENABLE_GOVERNMENT_WECHAT": "", "SERP_WECHAT_STAGE_RUN_ID": "", "SERP_WECHAT_STAGE_DATE": "",
               "BAILIAN_API_KEY": "offline-test-key", "FEISHU_USER_ID": "", "FEISHU_APP_ID": "", "FEISHU_APP_SECRET": "",
               "LARK_CLI_PATH": sys.executable, "ADMIN_USERNAME": "test-admin", "ADMIN_PASSWORD": "test-password",
               "FLASK_SECRET_KEY": "isolated-test-session-key", "RUN_LOG_PATH": str(path / "run.log"),
               **LLM_TEST_ENV}
        # Stray developer-shell LLM_* variables must not leak into the suite.
        for name in [key for key in list(env) if key.startswith("LLM_") and key not in LLM_TEST_ENV]:
            env.pop(name, None)
        program = GUARDS + "\nimport pytest\nraise SystemExit(pytest.main(sys.argv[1:]))\n"
        result = subprocess.run([sys.executable, "-B", "-c", program, "-q", "-p", "no:cacheprovider", *[str(ROOT / name) for name in tests], *args], cwd=path, env=env)
        if result.returncode:
            return result.returncode
        # This older regression exits at module scope, so run it in its own process.
        legacy = GUARDS + "\nimport runpy\nrunpy.run_path(sys.argv[1], run_name='__main__')\n"
        return subprocess.run([sys.executable, "-B", "-c", legacy, str(ROOT / "test_log_system.py")], cwd=path, env=env).returncode


if __name__ == "__main__":
    raise SystemExit(main())
