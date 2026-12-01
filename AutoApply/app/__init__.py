"""AutoApply application package."""
from pathlib import Path

_config = Path(__file__).resolve().parents[1] / ".env"
if _config.is_file():
    from dotenv import load_dotenv
    load_dotenv(_config, override=False)
