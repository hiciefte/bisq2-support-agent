"""Refresh the public documentation cache with scheduled-job metrics."""

import argparse
import asyncio
import json
from pathlib import Path

from app.core.config import get_settings
from app.metrics.task_metrics import instrument_wiki_update


@instrument_wiki_update
async def main() -> dict[str, int]:
    """Publish the complete documentation corpus to the configured wiki directory."""
    from app.services.published_wiki import refresh_published_wiki

    count = await asyncio.to_thread(
        refresh_published_wiki, Path(get_settings().WIKI_DIR_PATH)
    )
    return {"pages_processed": count}


if __name__ == "__main__":
    # Set up command line argument parsing
    parser = argparse.ArgumentParser(
        description="Import the published Bisq documentation",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--json-output",
        action="store_true",
        help="Output metrics as JSON for easier parsing by bash scripts",
    )
    args = parser.parse_args()

    # Run the wiki update process
    result = asyncio.run(main())

    # Output metrics in JSON format if requested
    if args.json_output and result:
        print(json.dumps(result))
    elif result:
        # Default human-readable output for backward compatibility
        print(f"pages_processed: {result['pages_processed']}")
