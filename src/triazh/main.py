import argparse
import asyncio
import logging
from pathlib import Path
from typing import get_args

from dotenv import load_dotenv
from fastapi import FastAPI

from triazh.manifest import RunMode
from triazh.pipeline import INPUT_PATH, run_pipeline

app = FastAPI()
logger = logging.getLogger(__name__)


def parse_args():
    parser = argparse.ArgumentParser(description="triazh")
    parser.add_argument(
        "--mode",
        choices=get_args(RunMode),
        required=True,
        help="Run mode: production or eval.",
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=INPUT_PATH,
        help="CSV file, or directory of CSV files, to process (default: data/input).",
    )
    args = parser.parse_args()
    if not args.input.exists():
        parser.error(f"input path does not exist: {args.input}")
    return args


async def main(mode: RunMode, input_path: Path):
    load_dotenv()
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s - %(pathname)s - %(asctime)s - %(message)s",
    )
    input_files = sorted(input_path.glob("*.csv")) if input_path.is_dir() else [input_path]
    if not input_files:
        logger.warning("No CSV files found in %s.", input_path)
        return

    for number, input_file in enumerate(input_files, start=1):
        logger.info("Processing %s (%d/%d).", input_file.name, number, len(input_files))
        status = await run_pipeline(mode, input_file)

        if status == "aborted":
            logger.warning(
                "Run aborted; skipping the remaining %d file(s).",
                len(input_files) - number,
            )
            break


if __name__ == "__main__":
    args = parse_args()
    asyncio.run(main(args.mode, args.input))
