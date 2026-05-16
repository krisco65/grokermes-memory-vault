from pathlib import Path
import importlib.util
import sys


def load_provider():
    repo_root = Path(__file__).resolve().parents[1]
    init_file = repo_root / "grokermes-memory-vault" / "__init__.py"
    spec = importlib.util.spec_from_file_location("grokermes_memory_vault_under_test", init_file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.GrokermesMemoryVaultProvider
