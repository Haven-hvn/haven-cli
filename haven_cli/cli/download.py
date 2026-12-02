"""Haven download command - Download and decrypt FEE (FRC-0120) files from Filecoin."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Optional

import typer
from rich.console import Console
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn
from rich.table import Table

from haven_cli.config import HavenConfig, load_config
from haven_cli.crypto import (
    ALG_A256GCM,
    ALG_STREAM,
    EncryptionMetadata,
    FileRangeSource,
    decrypt_cid_fee,
    decrypt_file_fee,
    decrypt_range,
    extract_car_file,
    is_car_v1_prefix,
    load_encryption_metadata,
    load_encryption_metadata_by_cid,
    load_encryption_metadata_from_arkiv_entity,
    load_encryption_metadata_from_arkiv_piece,
    load_encryption_metadata_from_arkiv_query,
    parse_envelope,
    verify_cid_format,
)
from haven_cli.crypto.gate_metadata import (
    GATE_METADATA_VERSION,
    GATE_METADATA_VERSION_V3,
    GATE_METADATA_VERSION_V4,
    parse_gate_metadata,
)
from haven_cli.crypto.metadata import arkiv_get_entity, arkiv_row_payload
from haven_cli.js_runtime.manager import JSBridgeManager, js_call
from haven_cli.js_runtime.protocol import JSRuntimeMethods
from haven_cli.services.evm_utils import normalize_haven_aol_chain

app = typer.Typer(
    help="Download and decrypt FEE (FRC-0120) files from Filecoin network.",
    no_args_is_help=True,
)
console = Console()


def _resolve_arkiv_rpc_url(config: Optional[HavenConfig] = None) -> str:
    """Resolve Arkiv RPC URL from env var, loaded HavenConfig, or testnet default."""
    env_rpc = os.environ.get("ARKIV_RPC_URL", "").strip()
    if env_rpc:
        return env_rpc
    if config is not None and getattr(config, "blockchain", None) is not None:
        try:
            rpc = config.blockchain.get_arkiv_rpc_url()
            if isinstance(rpc, str) and rpc.strip():
                return rpc.strip()
        except Exception:
            pass
    return "https://rpc.rabdi.db-chain.testnet.arkiv.network"


def _resolve_piece_cid_from_local_db(cid: str) -> Optional[str]:
    """Best-effort lookup of a stored ``piece_cid`` for *cid* in the local DB."""
    if not cid or cid.startswith("bafkzcib"):
        return cid if cid.startswith("bafkzcib") else None
    try:
        from haven_cli.database.connection import get_db_session
        from haven_cli.database.models import Video
        from haven_cli.database.repositories import VideoRepository

        with get_db_session() as session:
            video = VideoRepository(session).get_by_cid(cid)
            if video is None:
                video = (
                    session.query(Video)
                    .filter(Video.arkiv_entity_key == cid)
                    .order_by(Video.created_at.desc())
                    .first()
                )
            if video and video.piece_cid and video.piece_cid.startswith("bafkzcib"):
                return str(video.piece_cid)
    except Exception:
        pass
    return None


def _resolve_piece_cid_from_arkiv_entity(
    entity_key: str,
    rpc_url: str,
) -> tuple[Optional[str], Optional[str], bool]:
    """Inspect an Arkiv entity's payload for ``(piece_cid, fcid, is_gated)``."""
    try:
        row = arkiv_get_entity(rpc_url, entity_key)
        if row is None:
            return None, None, False
        payload = arkiv_row_payload(row)
        if not payload:
            return None, None, False
        piece = str(payload.get("piece") or "").strip() or None
        fcid = str(payload.get("fcid") or "").strip() or None
        is_gated = bool(payload.get("gate"))
        return piece, fcid, is_gated
    except Exception:
        return None, None, False


def _normalize_gate_for_fee(
    metadata: EncryptionMetadata,
    *,
    fallback_cid: str = "",
) -> dict[str, Any]:
    """Validate and normalize a v1, v3, or v4 gate dictionary for :mod:`haven_cli.crypto.fee`."""
    gate_dict = metadata.gate
    version = gate_dict.get("version")
    if isinstance(version, bool) or version not in (
        GATE_METADATA_VERSION,
        GATE_METADATA_VERSION_V3,
        GATE_METADATA_VERSION_V4,
    ):
        raise ValueError(f"Unsupported gate metadata version: {version!r}")

    token_address = str(gate_dict.get("tokenAddress", "")).strip()
    if not token_address:
        raise ValueError(f"Encryption metadata missing tokenAddress (gate v{version})")

    chain_raw = str(gate_dict.get("chain", "")).strip()
    if not chain_raw:
        raise ValueError(f"Encryption metadata is missing chain (gate v{version})")

    raw_threshold = gate_dict.get("threshold")
    if raw_threshold is None or isinstance(raw_threshold, bool):
        raise ValueError("Invalid gate threshold in encryption metadata")
    try:
        threshold = int(str(raw_threshold))
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid gate threshold in encryption metadata") from exc
    if threshold < 0:
        raise ValueError("Invalid gate threshold in encryption metadata")

    encrypted_aes_key = metadata.encrypted_aes_key.strip()
    if not encrypted_aes_key:
        raise ValueError(
            f"Encryption metadata missing encryptedAesKey (gate v{version})"
        )

    normalized_chain = normalize_haven_aol_chain(chain_raw)

    if version == GATE_METADATA_VERSION:
        cid_value = str(gate_dict.get("cid") or fallback_cid or "").strip()
        if not cid_value:
            raise ValueError("Encryption metadata missing cid (gate v1)")
        if "epoch" in gate_dict and gate_dict.get("epoch") is not None:
            raise ValueError("Gate v1 must not carry epoch")
        return {
            **gate_dict,
            "version": GATE_METADATA_VERSION,
            "chain": normalized_chain,
            "tokenAddress": token_address,
            "threshold": str(threshold),
            "cid": cid_value,
            "encryptedAesKey": encrypted_aes_key,
        }

    raw_epoch = gate_dict.get("epoch")
    if raw_epoch is None or isinstance(raw_epoch, bool):
        raise ValueError(f"Encryption metadata is missing epoch (gate v{version})")
    try:
        epoch = int(str(raw_epoch))
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid gate epoch in encryption metadata") from exc
    if epoch < 0:
        raise ValueError("Invalid gate epoch in encryption metadata")

    if version == GATE_METADATA_VERSION_V4:
        raw_target = gate_dict.get("marketCapTarget")
        if raw_target is None or isinstance(raw_target, bool):
            raise ValueError(
                "Encryption metadata is missing marketCapTarget (gate v4)"
            )
        try:
            market_cap_target = int(str(raw_target))
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "Invalid gate marketCapTarget in encryption metadata"
            ) from exc
        if market_cap_target <= 0:
            raise ValueError("Invalid gate marketCapTarget in encryption metadata")

        oracle_address = str(gate_dict.get("oracleAddress", "")).strip()
        if not oracle_address:
            raise ValueError(
                "Encryption metadata is missing oracleAddress (gate v4)"
            )

        return {
            **gate_dict,
            "version": GATE_METADATA_VERSION_V4,
            "chain": normalized_chain,
            "tokenAddress": token_address,
            "threshold": threshold,
            "epoch": epoch,
            "marketCapTarget": market_cap_target,
            "oracleAddress": oracle_address,
            "encryptedAesKey": encrypted_aes_key,
        }

    return {
        **gate_dict,
        "version": GATE_METADATA_VERSION_V3,
        "chain": normalized_chain,
        "tokenAddress": token_address,
        "threshold": threshold,
        "epoch": epoch,
        "encryptedAesKey": encrypted_aes_key,
    }


async def _resolve_encryption_metadata(
    *,
    input_path: Path,
    cid: str,
    entity_key: Optional[str] = None,
    metadata_file: Optional[Path] = None,
    arkiv_rpc_url: Optional[str] = None,
) -> Optional[EncryptionMetadata]:
    """Resolve gate metadata in priority order:
    1. Explicit ``--metadata-file`` (if supplied)
    2. Local DB by CID / PieceCID / Arkiv entity key
    3. Sidecar ``.encmeta`` next to *input_path*
    4. Arkiv entity lookup when ``--entity-key`` is provided (read-only RPC)
    5. Arkiv query fallback by ``sha256_ct`` (root CID hash) or ``piece`` (PieceCID)
    """
    if metadata_file is not None:
        raw_text = metadata_file.read_text(encoding="utf-8")
        gate = parse_gate_metadata(raw_text)
        if not gate:
            raise ValueError(f"Invalid gate metadata in {metadata_file}")
        return EncryptionMetadata(gate=gate)

    metadata: Optional[EncryptionMetadata] = None
    if cid:
        metadata = await load_encryption_metadata_by_cid(cid)
    if not metadata and entity_key:
        metadata = await load_encryption_metadata_by_cid(entity_key)

    if not metadata:
        metadata = await load_encryption_metadata(input_path)

    rpc_url = arkiv_rpc_url or _resolve_arkiv_rpc_url()

    if not metadata and entity_key:
        console.print(
            f"[dim]Fetching encryption metadata from Arkiv entity {entity_key}...[/dim]"
        )
        metadata = await load_encryption_metadata_from_arkiv_entity(
            entity_key=entity_key,
            rpc_url=rpc_url,
            private_key=os.environ.get("HAVEN_PRIVATE_KEY", ""),
        )

    if not metadata and cid:
        sha256_ct = hashlib.sha256(cid.encode("utf-8")).hexdigest()
        metadata = await load_encryption_metadata_from_arkiv_query(
            sha256_ct=sha256_ct,
            rpc_url=rpc_url,
            private_key=os.environ.get("HAVEN_PRIVATE_KEY", ""),
        )
        if not metadata and cid.startswith("bafkzcib"):
            metadata = await load_encryption_metadata_from_arkiv_piece(
                piece_cid=cid,
                rpc_url=rpc_url,
            )

    return metadata


@app.command(name="cid")
def download(
    cid: str = typer.Argument(
        ...,
        help="Content ID (CID) or Filecoin PieceCID (bafkzcib...) to download.",
    ),
    output: Path = typer.Option(
        ...,
        "--output",
        "-o",
        help="Output path for downloaded file.",
        file_okay=True,
        dir_okay=False,
        resolve_path=True,
    ),
    decrypt: bool = typer.Option(
        False,
        "--decrypt",
        "-d",
        help="Decrypt FEE (FRC-0120) file after download using Haven-AOL.",
    ),
    config_file: Optional[Path] = typer.Option(
        None,
        "--config",
        "-c",
        help="Path to configuration file.",
    ),
    entity_key: Optional[str] = typer.Option(
        None,
        "--entity-key",
        help="Arkiv entity key for encryption metadata & piece locator lookup.",
    ),
    metadata_file: Optional[Path] = typer.Option(
        None,
        "--metadata-file",
        help="Path to a local gate metadata JSON / .encmeta file.",
        exists=True,
        file_okay=True,
        dir_okay=False,
        resolve_path=True,
    ),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Overwrite existing file if it exists.",
    ),
    offset: Optional[int] = typer.Option(
        None,
        "--offset",
        help="Decrypt only a plaintext byte range starting at this offset (requires --length).",
    ),
    length: Optional[int] = typer.Option(
        None,
        "--length",
        help="Length of the plaintext byte range to decrypt (requires --offset).",
    ),
    timeout: float = typer.Option(
        3600.0,
        "--timeout",
        help="Download timeout in seconds (default 3600).",
    ),
) -> None:
    """Download a file from Filecoin network and optionally FEE-decrypt it.

    Encryption metadata is looked up in the following order:
    1. Explicit --metadata-file (if provided)
    2. Local database (by CID, PieceCID, or Arkiv entity key)
    3. Sidecar file (.encmeta extension)
    4. Arkiv entity (if --entity-key is provided)
    5. Arkiv query by CID hash / PieceCID (automatic fallback)
    """
    config = load_config(config_file)
    arkiv_rpc_url = _resolve_arkiv_rpc_url(config)

    cid = cid.strip()
    if not verify_cid_format(cid):
        console.print(f"[red]✗[/red] Invalid CID format: {repr(cid)}")
        console.print(
            "[yellow]CIDs should start with 'Qm' (CIDv0) or 'baf' (CIDv1 / PieceCIDv2)[/yellow]"
        )
        raise typer.Exit(code=1)

    if (offset is None) != (length is None):
        console.print("[red]✗[/red] --offset and --length must be supplied together")
        raise typer.Exit(code=1)
    if offset is not None and not decrypt:
        console.print("[red]✗[/red] --offset/--length require --decrypt")
        raise typer.Exit(code=1)

    if output.exists() and not force:
        console.print(f"[red]✗[/red] Output file already exists: {output}")
        console.print("[yellow]Use --force to overwrite[/yellow]")
        raise typer.Exit(code=1)

    output.parent.mkdir(parents=True, exist_ok=True)

    console.print(f"[bold]Downloading:[/bold] {cid}")
    console.print(f"[bold]Output:[/bold] {output}")
    if decrypt:
        console.print("[bold]Decryption:[/bold] Enabled (FEE / FRC-0120)")

    async def run_download() -> None:
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            console=console,
        ) as progress:
            task = progress.add_task("Downloading...", total=100)

            try:
                manager = JSBridgeManager.get_instance()

                async with manager:
                    progress.update(task, description="Connecting to Synapse...")

                    await js_call(
                        JSRuntimeMethods.SYNAPSE_CONNECT,
                        {},
                        max_retries=3,
                    )

                    progress.update(
                        task, description="Fetching from Filecoin...", advance=10
                    )

                    piece_cid: Optional[str] = (
                        cid if cid.startswith("bafkzcib") else _resolve_piece_cid_from_local_db(cid)
                    )
                    if not piece_cid and entity_key:
                        ent_piece, _ent_fcid, _ = _resolve_piece_cid_from_arkiv_entity(
                            entity_key, arkiv_rpc_url
                        )
                        if ent_piece:
                            piece_cid = ent_piece

                    download_params: dict[str, object] = {
                        "cid": cid,
                        "outputPath": str(output),
                        "timeoutMs": int(timeout * 1000),
                    }
                    if piece_cid:
                        download_params["pieceCid"] = piece_cid

                    await js_call(
                        JSRuntimeMethods.SYNAPSE_DOWNLOAD,
                        download_params,
                        max_retries=3,
                        timeout=timeout + 60.0,
                    )

                    progress.update(task, advance=50)

                    if decrypt:
                        progress.update(
                            task, description="Decrypting FEE envelope with Haven-AOL..."
                        )
                        await _decrypt_file(
                            output,
                            output,
                            cid,
                            entity_key=entity_key,
                            metadata_file=metadata_file,
                            range_offset=offset,
                            range_length=length,
                            arkiv_rpc_url=arkiv_rpc_url,
                        )
                        progress.update(task, description="Decryption complete")
                    elif output.exists():
                        # For unencrypted piece downloads, unwrap CARv1 to raw file bytes
                        with output.open("rb") as fh:
                            head = fh.read(4096)
                        if is_car_v1_prefix(head):
                            extract_car_file(output, output)

                    progress.update(task, advance=40)
                    console.print(f"[green]✓[/green] Download complete: {output}")

                    file_size = output.stat().st_size if output.exists() else 0
                    if file_size > 0:
                        size_str = _format_file_size(file_size)
                        console.print(f"[dim]File size: {size_str}[/dim]")

            except Exception as e:
                console.print(f"[red]✗[/red] Download failed: {e}")

                if output.exists():
                    try:
                        output.unlink()
                        console.print("[yellow]Cleaned up partial download[/yellow]")
                    except OSError:
                        pass

                raise typer.Exit(code=1)

    asyncio.run(run_download())


@app.command(name="entity")
def download_entity(
    entity_key: str = typer.Argument(
        ...,
        help="Arkiv entity key (0x...) of the record to download.",
    ),
    output: Path = typer.Option(
        ...,
        "--output",
        "-o",
        help="Output path for downloaded file.",
        file_okay=True,
        dir_okay=False,
        resolve_path=True,
    ),
    decrypt: bool = typer.Option(
        True,
        "--decrypt/--no-decrypt",
        help="Automatically decrypt gated records using Haven-AOL (default: enabled).",
    ),
    config_file: Optional[Path] = typer.Option(
        None,
        "--config",
        "-c",
        help="Path to configuration file.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Overwrite existing file if it exists.",
    ),
    offset: Optional[int] = typer.Option(
        None,
        "--offset",
        help="Decrypt only a plaintext byte range starting at this offset (requires --length).",
    ),
    length: Optional[int] = typer.Option(
        None,
        "--length",
        help="Length of the plaintext byte range to decrypt (requires --offset).",
    ),
    timeout: float = typer.Option(
        3600.0,
        "--timeout",
        help="Download timeout in seconds (default 3600).",
    ),
) -> None:
    """Download and FEE-decrypt a Filecoin file directly from its Arkiv entity key."""
    config = load_config(config_file)
    arkiv_rpc_url = _resolve_arkiv_rpc_url(config)
    entity_key = entity_key.strip()

    if (offset is None) != (length is None):
        console.print("[red]✗[/red] --offset and --length must be supplied together")
        raise typer.Exit(code=1)

    if output.exists() and not force:
        console.print(f"[red]✗[/red] Output file already exists: {output}")
        console.print("[yellow]Use --force to overwrite[/yellow]")
        raise typer.Exit(code=1)

    piece_cid, fcid, is_gated = _resolve_piece_cid_from_arkiv_entity(
        entity_key, arkiv_rpc_url
    )
    locator = piece_cid or fcid
    if not locator:
        console.print(
            f"[red]✗[/red] Could not resolve Filecoin locator (piece/fcid) from Arkiv entity {entity_key}"
        )
        raise typer.Exit(code=1)

    download(
        cid=locator,
        output=output,
        decrypt=decrypt and is_gated,
        config_file=config_file,
        entity_key=entity_key,
        metadata_file=None,
        force=force,
        offset=offset,
        length=length,
        timeout=timeout,
    )


async def _decrypt_file(
    input_path: Path,
    output_path: Path,
    cid: str,
    entity_key: Optional[str] = None,
    metadata_file: Optional[Path] = None,
    range_offset: Optional[int] = None,
    range_length: Optional[int] = None,
    arkiv_rpc_url: Optional[str] = None,
) -> None:
    """Decrypt a local FEE file (or CARv1-wrapped FEE piece) using Haven-AOL.

    Supports Haven-AOL gate modes ``1`` (per-CID), ``3`` (per-epoch), and
    ``4`` (market-cap drip), full streaming decryption, and O(chunk_size)
    byte-range decryption.
    """
    if (range_offset is None) != (range_length is None):
        raise ValueError("--offset and --length must be supplied together")

    metadata = await _resolve_encryption_metadata(
        input_path=input_path,
        cid=cid,
        entity_key=entity_key,
        metadata_file=metadata_file,
        arkiv_rpc_url=arkiv_rpc_url,
    )

    if not metadata:
        raise ValueError(
            f"No encryption metadata found for CID {cid or '(local file)'}. "
            "Ensure the file was encrypted during upload, provide a sidecar .encmeta file, "
            "pass --metadata-file, or pass --entity-key to fetch metadata from Arkiv."
        )

    icp_identity_path = os.environ.get("HAVEN_ICP_IDENTITY_PEM_PATH", "").strip()
    if not icp_identity_path:
        raise ValueError(
            "HAVEN_ICP_IDENTITY_PEM_PATH is required for Haven-AOL ICP decryption"
        )

    gate = _normalize_gate_for_fee(metadata, fallback_cid=cid)

    def _run_decrypt(target_output: Path) -> None:
        if range_offset is not None:
            assert range_length is not None
            car_tmp: Optional[Path] = None
            src_for_range = input_path
            try:
                with input_path.open("rb") as fh:
                    head = fh.read(4096)
                if is_car_v1_prefix(head):
                    target_output.parent.mkdir(parents=True, exist_ok=True)
                    fd, tmp_name = tempfile.mkstemp(
                        dir=str(target_output.parent),
                        prefix=target_output.name + ".car-range.",
                        suffix=".tmp",
                    )
                    os.close(fd)
                    car_tmp = Path(tmp_name)
                    extract_car_file(input_path, car_tmp)
                    src_for_range = car_tmp

                data = decrypt_range(
                    FileRangeSource(src_for_range),
                    range_offset,
                    range_length,
                    metadata=gate,
                )
                target_output.write_bytes(data)
            finally:
                if car_tmp is not None and car_tmp.exists():
                    try:
                        car_tmp.unlink()
                    except OSError:
                        pass
        else:
            decrypt_file_fee(
                input_path=input_path,
                output_path=target_output,
                metadata=gate,
            )

    if input_path.resolve() == output_path.resolve():
        with tempfile.NamedTemporaryFile(
            suffix=output_path.suffix or ".tmp",
            dir=str(output_path.parent),
            delete=False,
        ) as tmp_file:
            temp_output_path = Path(tmp_file.name)
        try:
            _run_decrypt(temp_output_path)
            temp_output_path.replace(output_path)
        finally:
            if temp_output_path.exists():
                temp_output_path.unlink()
    else:
        _run_decrypt(output_path)


def _format_file_size(size_bytes: int) -> str:
    """Format file size in human-readable format."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.2f} KB"
    elif size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.2f} MB"
    else:
        return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


@app.command()
def info(
    cid: str = typer.Argument(
        ...,
        help="Content ID (CID) to get information about.",
    ),
    config_file: Optional[Path] = typer.Option(
        None,
        "--config",
        "-c",
        help="Path to configuration file.",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Output in JSON format.",
    ),
) -> None:
    """Get information about a file stored on Filecoin."""
    _ = load_config(config_file)

    cid = cid.strip()

    if not verify_cid_format(cid):
        console.print(f"[red]✗[/red] Invalid CID format: {cid}")
        console.print(
            "[yellow]CIDs should start with 'Qm' (CIDv0) or 'baf' (CIDv1)[/yellow]"
        )
        raise typer.Exit(code=1)

    async def get_info() -> None:
        try:
            manager = JSBridgeManager.get_instance()

            async with manager:
                await js_call(
                    JSRuntimeMethods.SYNAPSE_CONNECT,
                    {},
                    max_retries=3,
                )

                status = await js_call(
                    JSRuntimeMethods.SYNAPSE_GET_STATUS,
                    {"cid": cid},
                    max_retries=3,
                )

                if json_output:
                    console.print(json.dumps(status, indent=2))
                else:
                    _print_status_table(cid, status)

        except Exception as e:
            console.print(f"[red]✗[/red] Failed to get info: {e}")
            raise typer.Exit(code=1)

    asyncio.run(get_info())


def _print_status_table(cid: str, status: dict) -> None:
    """Print status information in a formatted table."""
    console.print()
    console.print(f"[bold]CID:[/bold] {cid}")

    status_text = status.get("status", "unknown")
    if status_text.lower() in ("active", "completed", "success"):
        status_color = "green"
    elif status_text.lower() in ("pending", "processing"):
        status_color = "yellow"
    else:
        status_color = "red"

    console.print(
        f"[bold]Status:[/bold] [{status_color}]{status_text}[/{status_color}]"
    )

    if "size" in status:
        console.print(f"[bold]Size:[/bold] {_format_file_size(status['size'])}")

    if "mimeType" in status:
        console.print(f"[bold]MIME Type:[/bold] {status['mimeType']}")

    if "createdAt" in status:
        console.print(f"[bold]Created:[/bold] {status['createdAt']}")

    deals = status.get("deals", [])
    if deals:
        console.print()
        table = Table(title="Storage Deals")
        table.add_column("Deal ID", style="cyan")
        table.add_column("Provider", style="magenta")
        table.add_column("Status", style="green")
        table.add_column("Start Epoch", justify="right")
        table.add_column("End Epoch", justify="right")

        for deal in deals:
            deal_status = deal.get("status", "unknown")
            if deal_status.lower() in ("active", "slashed"):
                status_style = "green"
            elif deal_status.lower() in ("pending", "published"):
                status_style = "yellow"
            else:
                status_style = "red"

            table.add_row(
                str(deal.get("dealId", "N/A")),
                deal.get("provider", "N/A"),
                f"[{status_style}]{deal_status}[/{status_style}]",
                str(deal.get("startEpoch", "N/A")),
                str(deal.get("endEpoch", "N/A")),
            )

        console.print(table)
    else:
        console.print("[dim]No storage deals found[/dim]")

    if "replicas" in status:
        console.print(f"\n[bold]Replicas:[/bold] {status['replicas']}")

    try:
        from haven_cli.database.connection import get_db_session
        from haven_cli.database.repositories import VideoRepository

        with get_db_session() as session:
            video_repo = VideoRepository(session)
            video = video_repo.get_by_cid(cid)

            if video:
                console.print()
                console.print("[bold]Local Metadata:[/bold]")
                console.print(f"  Title: {video.title}")
                console.print(
                    f"  Duration: {video.duration:.2f}s"
                    if video.duration
                    else "  Duration: N/A"
                )
                console.print(f"  Encrypted: {'Yes' if video.encrypted else 'No'}")

                if video.arkiv_entity_key:
                    console.print(f"  Arkiv Entity Key: {video.arkiv_entity_key}")
    except Exception:
        pass


@app.command()
def decrypt_file(
    input_path: Path = typer.Argument(
        ...,
        help="Path to the FEE-encrypted file (or CARv1 piece).",
        exists=True,
        file_okay=True,
        dir_okay=False,
        resolve_path=True,
    ),
    output: Optional[Path] = typer.Option(
        None,
        "--output",
        "-o",
        help="Output path for decrypted file (default: input file without .enc/.encrypted extension).",
        file_okay=True,
        dir_okay=False,
    ),
    cid: Optional[str] = typer.Option(
        None,
        "--cid",
        help="CID or PieceCID for metadata lookup.",
    ),
    config_file: Optional[Path] = typer.Option(
        None,
        "--config",
        "-c",
        help="Path to configuration file.",
    ),
    entity_key: Optional[str] = typer.Option(
        None,
        "--entity-key",
        help="Arkiv entity key for encryption metadata lookup (if not in local DB).",
    ),
    metadata_file: Optional[Path] = typer.Option(
        None,
        "--metadata-file",
        help="Path to a local gate metadata JSON / .encmeta file.",
        exists=True,
        file_okay=True,
        dir_okay=False,
        resolve_path=True,
    ),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Overwrite existing file if it exists.",
    ),
    offset: Optional[int] = typer.Option(
        None,
        "--offset",
        help="Decrypt only a plaintext byte range starting at this offset (requires --length).",
    ),
    length: Optional[int] = typer.Option(
        None,
        "--length",
        help="Length of the plaintext byte range to decrypt (requires --offset).",
    ),
) -> None:
    """Decrypt a local FEE (FRC-0120) file using Haven-AOL."""
    config = load_config(config_file)
    arkiv_rpc_url = _resolve_arkiv_rpc_url(config)

    if output is None:
        if input_path.suffix in (".enc", ".encrypted"):
            output = input_path.with_suffix("")
        else:
            output = input_path.parent / f"{input_path.stem}_decrypted{input_path.suffix}"

    if output.exists() and not force:
        console.print(f"[red]✗[/red] Output file already exists: {output}")
        console.print("[yellow]Use --force to overwrite[/yellow]")
        raise typer.Exit(code=1)

    console.print(f"[bold]Decrypting:[/bold] {input_path}")
    console.print(f"[bold]Output:[/bold] {output}")

    if cid:
        console.print(f"[bold]CID:[/bold] {cid}")

    async def run_decrypt() -> None:
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            console=console,
        ) as progress:
            task = progress.add_task("Decrypting...")

            try:
                await _decrypt_file(
                    input_path,
                    output,
                    cid or "",
                    entity_key=entity_key,
                    metadata_file=metadata_file,
                    range_offset=offset,
                    range_length=length,
                    arkiv_rpc_url=arkiv_rpc_url,
                )

                progress.update(task, completed=True)
                console.print(f"[green]✓[/green] Decryption complete: {output}")

                file_size = output.stat().st_size if output.exists() else 0
                if file_size > 0:
                    size_str = _format_file_size(file_size)
                    console.print(f"[dim]File size: {size_str}[/dim]")

            except ValueError as e:
                console.print(f"[red]✗[/red] {e}")
                raise typer.Exit(code=1)
            except Exception as e:
                console.print(f"[red]✗[/red] Decryption failed: {e}")

                if output.exists() and output.resolve() != input_path.resolve():
                    try:
                        output.unlink()
                    except OSError:
                        pass

                raise typer.Exit(code=1)

    asyncio.run(run_decrypt())


@app.command(name="decrypt-cid")
def decrypt_cid_command(
    encrypted_cid: str = typer.Argument(
        ...,
        help="Base64-encoded FEE-encrypted CID string.",
    ),
    metadata_file: Optional[Path] = typer.Option(
        None,
        "--metadata-file",
        help="Path to a JSON file containing cid_gate metadata.",
        exists=True,
        file_okay=True,
        dir_okay=False,
        resolve_path=True,
    ),
    entity_key: Optional[str] = typer.Option(
        None,
        "--entity-key",
        help="Arkiv entity key containing cid_gate in its payload.",
    ),
    config_file: Optional[Path] = typer.Option(
        None,
        "--config",
        "-c",
        help="Path to configuration file.",
    ),
) -> None:
    """Decrypt a base64-encoded FEE-encrypted CID using Haven-AOL."""
    config = load_config(config_file)
    arkiv_rpc_url = _resolve_arkiv_rpc_url(config)

    icp_identity_path = os.environ.get("HAVEN_ICP_IDENTITY_PEM_PATH", "").strip()
    if not icp_identity_path:
        console.print(
            "[red]✗[/red] HAVEN_ICP_IDENTITY_PEM_PATH is required for Haven-AOL ICP decryption"
        )
        raise typer.Exit(code=1)

    cid_gate_raw: Any = None
    if metadata_file is not None:
        cid_gate_raw = metadata_file.read_text(encoding="utf-8")
    elif entity_key:
        row = arkiv_get_entity(arkiv_rpc_url, entity_key.strip())
        payload = arkiv_row_payload(row) if row else None
        if payload:
            cid_gate_raw = payload.get("cid_gate") or payload.get("gate")

    parsed_gate = parse_gate_metadata(cid_gate_raw)
    if not parsed_gate:
        console.print(
            "[red]✗[/red] Valid cid_gate metadata is required (supply --metadata-file or --entity-key)"
        )
        raise typer.Exit(code=1)

    try:
        normalized_gate = _normalize_gate_for_fee(EncryptionMetadata(gate=parsed_gate))
        plaintext_cid = decrypt_cid_fee(encrypted_cid, cid_gate=normalized_gate)
        console.print(plaintext_cid)
    except Exception as e:
        console.print(f"[red]✗[/red] CID decryption failed: {e}")
        raise typer.Exit(code=1)


@app.command(name="inspect")
def inspect_envelope(
    input_path: Path = typer.Argument(
        ...,
        help="Path to a FEE (FRC-0120) file or CARv1 piece to inspect keylessly.",
        exists=True,
        file_okay=True,
        dir_okay=False,
        resolve_path=True,
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Output envelope header details as JSON.",
    ),
) -> None:
    """Keylessly parse and validate a FEE (FRC-0120) envelope header."""
    car_tmp: Optional[Path] = None
    target = input_path
    try:
        with input_path.open("rb") as fh:
            head = fh.read(4096)
        is_car = is_car_v1_prefix(head)
        if is_car:
            fd, tmp_name = tempfile.mkstemp(prefix="haven-inspect-", suffix=".fee")
            os.close(fd)
            car_tmp = Path(tmp_name)
            extract_car_file(input_path, car_tmp)
            target = car_tmp

        with target.open("rb") as fh:
            prefix = fh.read(65536)
        env = parse_envelope(prefix)
        total_size = target.stat().st_size
        ciphertext_size = total_size - env.envelope_length

        scheme_name = (
            "Scheme 2 (STREAM / AES-256-GCM)"
            if env.alg == ALG_STREAM
            else "Scheme 1 (AES-256-GCM)"
            if env.alg == ALG_A256GCM
            else str(env.alg)
        )
        summary = {
            "car_wrapped": is_car,
            "cose_tag": env.tag,
            "alg": env.alg,
            "scheme": scheme_name,
            "envelope_bytes": env.envelope_length,
            "ciphertext_bytes": ciphertext_size,
            "chunk_size": env.chunk_size if env.alg == ALG_STREAM else None,
            "plaintext_length": env.plaintext_length,
            "content_type": env.content_type,
            "a256kw_recipients": [
                {"kid_hex": kid.hex() if kid else None, "wrapped_bytes": len(w)}
                for kid, w in env.recipients
            ],
            "ecdh_x25519_recipients": [
                {
                    "kid_hex": r.kid.hex() if r.kid else None,
                    "epk_hex": r.ephemeral_public_key.hex(),
                }
                for r in env.ecdh_recipients
            ],
        }
        if json_output:
            console.print(json.dumps(summary, indent=2))
        else:
            console.print(f"[bold]File:[/bold] {input_path}")
            console.print(f"[bold]CARv1 Wrapped:[/bold] {'Yes' if is_car else 'No'}")
            console.print(f"[bold]COSE Tag:[/bold] {env.tag}")
            console.print(f"[bold]Scheme:[/bold] {scheme_name} (alg={env.alg})")
            console.print(f"[bold]Envelope Length:[/bold] {env.envelope_length} B")
            console.print(f"[bold]Ciphertext Length:[/bold] {ciphertext_size} B")
            if env.alg == ALG_STREAM:
                console.print(f"[bold]Chunk Size:[/bold] {env.chunk_size} B")
            if env.plaintext_length is not None:
                console.print(f"[bold]Plaintext Length:[/bold] {env.plaintext_length} B")
            console.print(
                f"[bold]Recipients:[/bold] {len(env.recipients)} A256KW, "
                f"{len(env.ecdh_recipients)} ECDH-ES+A256KW"
            )
    except Exception as e:
        console.print(f"[red]✗[/red] Invalid FEE envelope: {e}")
        raise typer.Exit(code=1)
    finally:
        if car_tmp is not None and car_tmp.exists():
            try:
                car_tmp.unlink()
            except OSError:
                pass
