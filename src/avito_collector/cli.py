from __future__ import annotations

import json
from pathlib import Path

import typer

from . import BUILD_ID, DB_SCHEMA_VERSION, EXPORT_SCHEMA_VERSION, EXTRACTION_SEMANTIC_VERSION, __version__
from .config import load_config
from .exporter import validate_research_pack_zip
from .orchestrator import Collector

app = typer.Typer(
    no_args_is_help=True,
    help=f"Avito Competitor Intelligence Collector v{__version__}",
)


@app.command()
def version():
    import avito_collector
    typer.echo(
        json.dumps(
            {
                "collector_version": __version__,
                "build_id": BUILD_ID,
                "db_schema_version": DB_SCHEMA_VERSION,
                "export_schema_version": EXPORT_SCHEMA_VERSION,
                "extraction_semantic_version": EXTRACTION_SEMANTIC_VERSION,
                "module_path": str(Path(avito_collector.__file__).resolve()),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


@app.command()
def collect(
    url: str,
    config: str = "config.toml",
    details: str | None = typer.Option(None, "--details", help="0, N, all"),
    n: int | None = typer.Option(None, "--n"),
):
    cfg = load_config(config)
    collector = Collector(cfg)
    try:
        result = collector.collect(url, details, n)
        typer.echo(
            json.dumps(
                {
                    "run_id": result["run_id"],
                    "output": result["zip_path"],
                    "research_ready": result["manifest"]["research_ready"],
                    "pack_valid": result["manifest"]["pack_valid"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    finally:
        collector.close()


@app.command()
def resume(run_id: str, config: str = "config.toml"):
    cfg = load_config(config)
    collector = Collector(cfg)
    try:
        result = collector.resume(run_id)
        typer.echo(
            json.dumps(
                {
                    "run_id": result["run_id"],
                    "output": result["zip_path"],
                    "research_ready": result["manifest"]["research_ready"],
                    "pack_valid": result["manifest"]["pack_valid"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    finally:
        collector.close()


@app.command()
def batch(
    sellers_file: str = typer.Argument("sellers.txt"),
    config: str = "config.toml",
    details: str | None = typer.Option(None, "--details", help="0, N, all"),
    n: int | None = typer.Option(None, "--n"),
):
    cfg = load_config(config)
    collector = Collector(cfg)
    try:
        def progress(event: dict) -> None:
            typer.echo("BATCH_EVENT " + json.dumps(event, ensure_ascii=False, separators=(",", ":")))

        results, output = collector.batch(sellers_file, details, n, progress_cb=progress)
        typer.echo(f"Batch summary: {output}")
        bundle = getattr(collector, "last_batch_bundle_path", None)
        if bundle:
            typer.echo(f"Batch archive: {bundle}")
        typer.echo(json.dumps(results, ensure_ascii=False, indent=2))
    finally:
        collector.close()


@app.command("db-check")
def db_check(config: str = "config.toml"):
    cfg = load_config(config)
    collector = Collector(cfg)
    try:
        collector.db.integrity_check()
        typer.echo(f"OK schema={collector.db.schema_version()} db={cfg.database_path}")
    finally:
        collector.close()


@app.command("pack-check")
def pack_check(zip_path: str):
    result = validate_research_pack_zip(Path(zip_path))
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    if not result["valid"]:
        raise typer.Exit(code=2)


if __name__ == "__main__":
    app()
