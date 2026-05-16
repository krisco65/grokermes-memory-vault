from pathlib import Path
import json
import tempfile

from grokermes_memory_test_loader import load_provider


def test_ingest_search_read_doctor():
    provider_cls = load_provider()
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        sample = home / "sample.md"
        sample.write_text(
            "# Project Brief\n\nThe launch codename is Aurora. The owner is Kris.\n",
            encoding="utf-8",
        )

        provider = provider_cls()
        provider.initialize("test-session", hermes_home=str(home), platform="cli")

        ingest = json.loads(provider.handle_tool_call("memory_vault", {
            "action": "ingest",
            "source_path": str(sample),
            "tags": "test",
        }))
        assert ingest["status"] == "ingested"
        assert ingest["chunks"] >= 1

        search = json.loads(provider.handle_tool_call("memory_vault", {
            "action": "search",
            "query": "Aurora owner",
        }))
        assert search["results"]

        read = json.loads(provider.handle_tool_call("memory_vault", {
            "action": "read",
            "source_id": ingest["source_id"],
        }))
        assert "Aurora" in read["content"]

        doctor = json.loads(provider.handle_tool_call("memory_vault", {
            "action": "doctor",
        }))
        assert doctor["status"] == "ok"
        assert doctor["counts"]["sources"] == 1

        provider.shutdown()
