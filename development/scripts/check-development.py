"""Offline checks for the development tree. No live mode."""
import asyncio
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
from urllib.request import url2pathname

REPO = Path(__file__).resolve().parents[1]
PACKAGE = REPO / "app" / "zhuniao2"
SUITE = ['test_vector_coverage', 'test_side_vector_status', 'test_periodic_routines', 'test_routine_material', 'test_routine_bundle', 'test_recurrence', 'test_commitments', 'test_commitment_evidence', 'test_commitment_preflight', 'test_continuity', 'test_observation_continuity', 'test_observation_feed', 'test_long_term_story', 'test_intentions', 'test_intentions_api', 'test_intention_events', 'test_intention_recall', 'test_intention_choices', 'test_intention_followup', 'test_intention_wake', 'test_intention_wire', 'test_observations', 'test_observation_jobs', 'test_observation_skills', 'test_observation_story', 'test_attention_handbook', 'test_observation_extract', 'test_observation_preview', 'test_observation_usage', 'test_observation_api', 'test_method_guides', 'test_context_settings_metrics', 'test_token_ram_context', 'test_token_ram_integration', 'test_activity_history', 'test_file_context', 'test_skill_wire', 'test_spaces', 'test_space_revisions', 'test_activity_budget', 'test_context_reclaim', 'test_goal_wire', 'test_turn_ownership_anchor', 'test_video_continuity', 'test_window_continuity', 'test_video_async', 'test_video_projection', 'test_video_wire', 'test_active_history', 'test_autonomous_inbox', 'test_context_workset', 'test_unified_catalog', 'test_window_groups', 'test_chat_sources', 'test_shared_capacity', 'test_send_message', 'test_send_image_destination', 'test_chat_windows', 'test_associations', 'test_context_associations_api', 'test_memory_keywords', 'test_tool_contracts', 'test_app_context', 'test_context_clear', 'test_principal_continuity', 'test_explicit_group_targets', 'test_subagent_principal', 'test_material_references', 'test_catalog_groups', 'test_phone_actions', 'test_platform_inputs', 'test_task_principal', 'test_video_principal', 'test_optional_adapter']


class MainLoops:
    """Two legacy host suites need a fresh explicit loop, including on Windows."""
    def pytest_runtest_setup(self, item):
        if item.module.__name__ in ("test_main_integration", "test_main_autonomy"):
            item.module.LOOP = asyncio.new_event_loop()
            asyncio.set_event_loop(item.module.LOOP)

    def pytest_runtest_teardown(self, item):
        if item.module.__name__ not in ("test_main_integration", "test_main_autonomy"):
            return
        loop = item.module.LOOP
        pending = asyncio.all_tasks(loop)
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()
        asyncio.set_event_loop(None)


def isolate(root):
    for name in list(os.environ):
        if name.startswith("ZB_"):
            del os.environ[name]
    os.environ.update(ZB_ROOT=str(root), ZB_WEBAPI_TOKEN="offline", TEMP=str(root), TMP=str(root),
                      TMPDIR=str(root), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTEST_ADDOPTS="")
    tempfile.tempdir = str(root)
    (root / "config").mkdir()
    (root / "config/zhuniao.toml").write_text(
        "workspace_dir=" + json.dumps(str(root / "workspace")) +
        "\nqq_enabled=false\nembedding_enabled=false\n", encoding="utf8")
    private = tuple(REPO / p for p in ("config", "data", "logs", "_backup", "backups", "zb-profile"))

    def audit(event, args):
        # asyncio's Windows loop uses a socketpair to wake itself.
        if (event == "socket.connect" and sys._getframe(1).f_code.co_name == "_fallback_socketpair"
                and args[1][0] == "127.0.0.1"):
            return
        if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto", "subprocess.Popen", "os.system"):
            raise PermissionError("offline check")
        if event not in ("open", "sqlite3.connect", "os.remove", "os.rmdir", "os.mkdir", "os.rename"):
            return
        for value in args[:2] if event == "os.rename" else args[:1]:
            if not isinstance(value, (str, bytes, os.PathLike)):
                continue
            name = os.fsdecode(value)
            if name in (":memory:", "nul", "NUL", os.devnull):
                continue
            if name.startswith("file:"):
                name = url2pathname(name[5:].split("?", 1)[0])
            path = Path(name).resolve()
            if path.is_relative_to(root):
                continue
            if (event != "open" or args[2] & (os.O_CREAT | os.O_RDWR | os.O_WRONLY | os.O_TRUNC)
                    or any(path.is_relative_to(p) for p in private)):
                raise PermissionError("not in temporary workspace")
    sys.addaudithook(audit)


def main():
    if not (sys.flags.isolated and sys.dont_write_bytecode):
        raise SystemExit("Use python -I -B -X utf8 scripts/check-development.py")
    with tempfile.TemporaryDirectory(prefix="zb-delivery-") as tmp:
        root = Path(tmp).resolve()
        isolate(root)
        sys.path.insert(0, str(PACKAGE))
        try:
            import pytest
            return pytest.main([
                "-c", str(PACKAGE / "pytest.ini"), "--basetemp", str(root / "cases"),
                "-p", "no:cacheprovider", "-p", "no:logging", "-o", "addopts=", "-q", "--tb=short",
                *(str(PACKAGE / "tests" / f"{name}.py") for name in SUITE)
            ], plugins=[MainLoops()])
        finally:
            logging.shutdown()


if __name__ == "__main__":
    sys.exit(main())
