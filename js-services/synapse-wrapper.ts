/**
 * Synapse SDK Wrapper
 *
 * Provides a simplified interface to the Synapse SDK for
 * Filecoin storage operations using the filecoin-pin package.
 */

import type {
  SynapseConnectParams,
  SynapseConnectResult,
  SynapseUploadParams,
  SynapseUploadResult,
  SynapseFailedAttempt,
  SynapseUploadProgress,
  SynapseStatusParams,
  SynapseStatusResult,
  SynapseDownloadParams,
  SynapseDownloadResult,
  SynapseDownloadProgress,
  SynapseCreateCarParams,
  SynapseCreateCarResult,
} from './types.ts';

// Import filecoin-pin modules
import {
  createUnixfsCarBuilder,
  type CarBuildResult,
  type CreateCarOptions,
} from 'filecoin-pin/core/unixfs';
import { initializeSynapse as initSynapse } from 'filecoin-pin/core/synapse';
import {
  executeUpload,
  checkUploadReadiness,
  type UploadExecutionResult,
} from 'filecoin-pin/core/upload';
import {
  executeFilecoinPayFunding,
  planFilecoinPayFunding,
} from 'filecoin-pin/core/payments';
import type { Synapse } from '@filoz/synapse-sdk';
import {
  tryFrom,
  chainResolver,
  filbeamResolver,
  resolvePieceUrl,
  downloadStream,
  type resolvePieceUrl as ResolvePieceUrlTypes,
} from '@filoz/synapse-core/piece';
import { CID } from 'multiformats/cid';
import { paginate, spRegistry } from '@filoz/synapse-core';
import { calibration, mainnet } from '@filoz/synapse-core/chains';
import * as SP from '@filoz/synapse-core/sp';
import { createPublicClient, http } from 'viem';

import {
  carFileByteLength,
  openCarReadableStream,
  streamHttpResponseToFile,
  streamReadableToFile,
} from './car_stream.ts';
import {
  buildSingleBlockCar,
  buildSingleBlockCarPrefix,
  hashFileSha256,
  openSingleBlockCarStream,
  removeSingleBlockCar,
  shouldPackSingleBlock,
} from './single-block-car.ts';

import { copyFile, mkdir, stat, unlink } from 'node:fs/promises';
import process from 'node:process';
import { ethers } from 'ethers';

/** Minimal pino-compatible Logger shape expected by filecoin-pin. */
export interface Logger {
  level: string;
  info: (msg: unknown, ...args: unknown[]) => void;
  warn: (msg: unknown, ...args: unknown[]) => void;
  error: (msg: unknown, ...args: unknown[]) => void;
  debug: (msg: unknown, ...args: unknown[]) => void;
  fatal: (msg: unknown, ...args: unknown[]) => void;
  trace: (msg: unknown, ...args: unknown[]) => void;
  silent: (msg: unknown, ...args: unknown[]) => void;
  child?: (bindings: Record<string, unknown>) => Logger;
  msgPrefix?: string;
}

// ============================================================================
// Custom Error Types
// ============================================================================

/**
 * Error thrown when the actor/wallet has insufficient balance for the transaction.
 * This is a non-retryable error that should be immediately propagated to the user.
 */
export class InsufficientBalanceError extends Error {
  readonly available: bigint;
  readonly required: bigint;
  readonly address: string;
  readonly token: string;

  constructor(
    message: string,
    available: bigint,
    required: bigint,
    address: string,
    token: string = 'FIL'
  ) {
    super(message);
    this.name = 'InsufficientBalanceError';
    this.available = available;
    this.required = required;
    this.address = address;
    this.token = token;
  }

  /**
   * Get a human-readable formatted version of the error details.
   */
  getDetails(): string {
    const availableFormatted = ethers.formatEther(this.available);
    const requiredFormatted = ethers.formatEther(this.required);
    const shortfallFormatted = ethers.formatEther(this.required - this.available);
    return (
      `Insufficient funds for transaction. ` +
      `Required: ${requiredFormatted} ${this.token}, ` +
      `Available: ${availableFormatted} ${this.token}. ` +
      `Shortfall: ${shortfallFormatted} ${this.token}. ` +
      `Wallet: ${this.address}. ` +
      `Please fund your wallet to proceed.`
    );
  }
}

/**
 * Check if an error indicates insufficient balance/funds.
 * This checks for various error patterns from Filecoin SDK and RPC.
 */
function isInsufficientBalanceError(error: unknown): boolean {
  if (!error) return false;
  
  const errorMessage = error instanceof Error ? error.message : String(error);
  const lowerMessage = errorMessage.toLowerCase();
  
  // Check for InsufficientBalanceError type
  if (error instanceof InsufficientBalanceError) return true;
  
  // Filecoin-specific patterns
  const patterns = [
    'actor balance less than needed',
    'insufficient balance',
    'insufficient funds',
    'syserrsenderstateinvalid',
    'retcode=2',
    'retcode=\u0002',
    'sender has insufficient funds',
    'not enough funds',
    'balance too low',
  ];
  
  return patterns.some(pattern => lowerMessage.includes(pattern));
}

/**
 * Extract balance information from Filecoin error messages.
 * Returns null if unable to parse.
 */
function extractBalanceFromError(error: unknown): { available: bigint; required: bigint } | null {
  if (!error) return null;
  
  const errorMessage = error instanceof Error ? error.message : String(error);
  
  // Pattern: "Actor balance less than needed 0.002286105823689615 < 0.069999999883052615 RetCode=2"
  // or similar variations
  const balanceMatch = errorMessage.match(/(?:balance|needed)[\s:=]*([\d.]+)\s*[<:+-]?\s*(?:need|required|than)?[\s:=]*([\d.]+)/i);
  if (balanceMatch) {
    try {
      // Try to parse as FIL amounts (may need conversion from attoFIL)
      const val1 = balanceMatch[1].trim();
      const val2 = balanceMatch[2].trim();
      
      // Convert to BigInt (attoFIL = 10^-18 FIL)
      const parseFil = (val: string): bigint => {
        if (val.includes('.')) {
          // It's a decimal FIL amount
          return ethers.parseEther(val);
        }
        // It might already be in attoFIL or wei
        return BigInt(val.split('.')[0]);
      };
      
      const available = parseFil(val1);
      const required = parseFil(val2);
      
      return { available, required };
    } catch {
      // Parsing failed, return null
    }
  }
  
  return null;
}

// Filecoin upload size limits
const MAX_UPLOAD_SIZE = 1_065_353_216; // ~1 GiB (hard limit from Synapse SDK)
const MIN_UPLOAD_SIZE = 127; // Minimum size for PieceCIDv2 calculation
const ENCRYPTION_OVERHEAD_FACTOR = 1.001; // FEE binary STREAM: ~16B/260KB chunk + envelope (was 1.35 base64)
const CAR_OVERHEAD_FACTOR = 1.01; // CAR file overhead (~1%)
const SAFETY_MARGIN = 1.05; // Additional 5% safety margin

// Progress percentage bands for upload phases. Keep in sync with the stage
// thresholds in haven_cli/pipeline/steps/upload_step.py (NETWORK_UPLOAD_START_PERCENT etc.).
//   0-35%  -> connecting / CAR build / payment readiness (handled in upload())
//   80-95% -> network upload of CAR bytes to FOC (per-chunk uploadProgress events)
//   95%    -> stored (CAR fully transferred)
//   97%    -> pieces added on chain
//   99%    -> pieces confirmed
//   100%   -> upload returns success
const NETWORK_UPLOAD_START_PERCENT = 80;
const STORED_PERCENT_END = 95;
const PIECES_ADDED_PERCENT = 97;
const PIECES_CONFIRMED_PERCENT = 99;

/**
 * Progress callback type for upload operations.
 */
export type ProgressCallback = (progress: SynapseUploadProgress) => void;
export type DownloadProgressCallback = (progress: SynapseDownloadProgress) => void;

/**
 * Size validation result type
 */
export type SizeValidationReason = 'TOO_SMALL' | 'TOO_LARGE' | 'ENCRYPTION_WOULD_EXCEED' | 'CAR_WOULD_EXCEED' | null;

export interface FilecoinSizeValidationResult {
  valid: boolean;
  reason: SizeValidationReason;
  originalSize: number;
  projectedSize: number;
  maxAllowed: number;
  encryptionEnabled: boolean;
  errorMessage?: string;
  userMessage?: string;
}

/**
 * Synapse SDK wrapper interface.
 */
export interface SynapseWrapper {
  readonly isConnected: boolean;
  connect(params: Record<string, unknown>): Promise<SynapseConnectResult>;
  disconnect(): Promise<void>;
  upload(
    params: Record<string, unknown>,
    onProgress?: ProgressCallback
  ): Promise<SynapseUploadResult>;
  getStatus(params: Record<string, unknown>): Promise<SynapseStatusResult>;
  listDataSets(params: Record<string, unknown>): Promise<Record<string, unknown>[]>;
  listProviders(params: Record<string, unknown>): Promise<Record<string, unknown>>;
  terminateDataSet(params: Record<string, unknown>): Promise<Record<string, unknown>>;
  getCid(params: Record<string, unknown>): Promise<{ cid: string }>;
  download(
    params: Record<string, unknown>,
    onProgress?: DownloadProgressCallback
  ): Promise<SynapseDownloadResult>;
  verifyPieceRetrieval(params: Record<string, unknown>): Promise<{
    pieceCid: string;
    retrievable: boolean;
    retrievalUrl: string;
    catalogOwner: string;
  }>;
  createCar(params: Record<string, unknown>): Promise<SynapseCreateCarResult>;
  validateFileSize(
    fileSize: number,
    encryptionEnabled?: boolean
  ): FilecoinSizeValidationResult;
}

/**
 * Create a new Synapse SDK wrapper instance.
 */
export function createSynapseWrapper(): SynapseWrapper {
  return new SynapseWrapperImpl();
}

// Logger factory for filecoin-pin
function createLogger(): Logger {
  // Check for debug mode via environment variables
  const isDebug = process.env.DEBUG === '1' ||
                  process.env.LOG_LEVEL?.toLowerCase() === 'debug';
  
  const logger: Logger = {
    level: isDebug ? 'debug' : 'info',
    info: (msg: unknown, ...args: unknown[]) => {
      console.error('[Synapse]', msg, ...args);
    },
    warn: (msg: unknown, ...args: unknown[]) => {
      console.warn('[Synapse]', msg, ...args);
    },
    error: (msg: unknown, ...args: unknown[]) => {
      console.error('[Synapse]', msg, ...args);
    },
    debug: (msg: unknown, ...args: unknown[]) => {
      if (isDebug) {
        // NOTE: Node's console.debug/console.info write to *stdout*, which is
        // the JSON-RPC channel to the Python bridge. Emitting logs there
        // corrupts the stream (the bridge sees non-JSON lines) and, at high
        // volume, can stall the upload. All logs must go to stderr.
        console.error('[Synapse]', msg, ...args);
      }
    },
    fatal: (msg: unknown, ...args: unknown[]) => {
      console.error('[Synapse] FATAL:', msg, ...args);
    },
    trace: (msg: unknown, ...args: unknown[]) => {
      if (isDebug) {
        console.error('[Synapse]', msg, ...args);
      }
    },
    silent: (_msg: unknown, ..._args: unknown[]) => {
      // Silent - no output
    },
    child: () => logger,
    msgPrefix: '[Synapse]',
  };
  return logger;
}

/**
 * Synapse SDK wrapper implementation using filecoin-pin.
 */
const PIECE_CID_PREFIX = 'bafkzcib';
const DEFAULT_DOWNLOAD_TIMEOUT_MS = 3_600_000;

/** New Haven uploads use Filecoin Beam (CDN). Set HAVEN_FILECOIN_WITH_CDN=false to disable. */
export function filecoinWithCdnEnabled(): boolean {
  const raw = (process.env.HAVEN_FILECOIN_WITH_CDN ?? 'true').trim().toLowerCase();
  return raw !== 'false' && raw !== '0' && raw !== 'no';
}

/**
 * Target storage runway (days) maintained in the Filecoin Pay account.
 * Without a top-up, uploads fail readiness with
 * "Deposit at least X USDFC" even when the wallet holds USDFC.
 */
export const DEFAULT_STORAGE_RUNWAY_DAYS = 30;

/** Funding options for keeping the Filecoin Pay balance at runway for one upload. */
export function buildStorageFundingOptions(
  pieceSizeBytes: number,
  withCDN: boolean,
  newDataSetCount: number = 1
): {
  targetRunwayDays: number;
  pieceSizeBytes: number;
  withCDN: boolean;
  ensureAllowances: boolean;
  newDataSetCount: number;
} {
  return {
    targetRunwayDays: DEFAULT_STORAGE_RUNWAY_DAYS,
    pieceSizeBytes,
    withCDN,
    ensureAllowances: true,
    // A new data set needs its one-time lockup funded, otherwise the commit
    // fails with InsufficientLockupFunds. 0 when reusing an existing set.
    newDataSetCount,
  };
}

/**
 * Default is 1 copy (reputation-driven high replication): the top-up
 * loop does nothing at 1. Operators raise HAVEN_SYNAPSE_COPIES (sourced
 * from config.toml) to 15+ for fast retrieval; providers are then picked
 * by reputation from all registered providers and 206-verified.
 */
export const DEFAULT_SYNAPSE_COPIES = 1;

export function synapseCopies(): number {
  const raw = (process.env.HAVEN_SYNAPSE_COPIES ?? '').trim();
  const parsed = Number(raw);
  return raw !== '' && Number.isFinite(parsed) && parsed > 0
    ? Math.floor(parsed)
    : DEFAULT_SYNAPSE_COPIES;
}

export function synapseMinCopies(): number {
  const raw = (process.env.HAVEN_SYNAPSE_MIN_COPIES ?? '').trim();
  const parsed = Number(raw);
  return raw !== '' && Number.isFinite(parsed) && parsed > 0
    ? Math.floor(parsed)
    : 1;
}

/** Parse a comma list or array of provider IDs into bigints. */
export function parseProviderIds(
  raw: string | readonly (string | number | bigint)[] | undefined
): bigint[] {
  const parts = typeof raw === 'string' ? raw.split(',') : raw ?? [];
  return parts
    .map((s) => String(s).trim())
    .filter((s) => /^\d+$/.test(s))
    .map((s) => BigInt(s));
}

/** Pinned provider IDs from HAVEN_SYNAPSE_PROVIDER_IDS; empty = reputation pick. */
export function synapseProviderIds(): bigint[] {
  return parseProviderIds(process.env.HAVEN_SYNAPSE_PROVIDER_IDS ?? '');
}

/** Excluded provider IDs from HAVEN_SYNAPSE_EXCLUDE_PROVIDER_IDS. */
export function synapseExcludeProviderIds(): bigint[] {
  return parseProviderIds(process.env.HAVEN_SYNAPSE_EXCLUDE_PROVIDER_IDS ?? '');
}

/** Dedicated temp-CAR dir from HAVEN_CAR_TEMP_DIR; undefined = OS tmpdir. */
export function carTempDir(): string | undefined {
  const raw = (process.env.HAVEN_CAR_TEMP_DIR ?? '').trim();
  return raw !== '' ? raw : undefined;
}

async function carCreateOptions(logger: Logger): Promise<CreateCarOptions> {
  const tempDir = carTempDir();
  if (tempDir) {
    try {
      await mkdir(tempDir, { recursive: true });
    } catch {
      // Builder will surface a real error if the dir is unusable.
    }
  }
  return { logger: logger as never, ...(tempDir ? { tempDir } : {}) };
}

export interface ExistingDataSetInfo {
  dataSetId: bigint;
  providerId: bigint;
  isLive: boolean;
}

/**
 * Pick a live data set to reuse for the next upload, oldest first.
 * With pinned providers, only a set on one of them qualifies; without a
 * pin, the oldest live set wins (all Haven sets share the same metadata,
 * so the SDK would reuse one anyway). Returns undefined when none exists.
 *
 * Dataset-per-epoch (plan item 12): ``preferredDataSetId`` (the data set
 * recorded for this video's AOL epoch) wins over the oldest-first rule
 * when it is live and provider-compatible.  Pass ``fresh`` for the
 * first upload of a new epoch to force a new data set.
 */
export function resolveReuseDataSetId(
  dataSets: readonly ExistingDataSetInfo[],
  pinnedProviderIds: readonly bigint[],
  preferredDataSetId?: bigint,
  fresh: boolean = false
): bigint | undefined {
  if (fresh) {
    return undefined;
  }
  const eligible = dataSets
    .filter((ds) => ds.isLive)
    .filter((ds) => pinnedProviderIds.length === 0 || pinnedProviderIds.includes(ds.providerId));
  if (preferredDataSetId != null) {
    const preferred = eligible.find((ds) => ds.dataSetId === preferredDataSetId);
    if (preferred) {
      return preferred.dataSetId;
    }
  }
  const live = [...eligible]
    .sort((a, b) => (a.dataSetId < b.dataSetId ? -1 : a.dataSetId > b.dataSetId ? 1 : 0));
  return live.length > 0 ? live[0].dataSetId : undefined;
}

/**
 * Multi-source reuse: pick one live data set per *distinct* provider so a
 * multi-copy upload lands on ``copies`` independent SPs while still sharing
 * each provider's existing fixed lockup. Consumers (foc-cache's adaptive
 * multi-provider engine) stripe Range requests across every SP holding the
 * piece, so distinct providers are what buys retrieval bandwidth.
 *
 * Order: the recorded epoch set (``preferredDataSetId``) first, then the
 * oldest live set per remaining provider. Returns ``undefined`` when fewer
 * than ``copies`` distinct providers qualify (or ``fresh``) so the caller
 * falls back to SDK provider selection, which creates the missing sets.
 */
export function resolveReuseDataSetIds(
  dataSets: readonly ExistingDataSetInfo[],
  pinnedProviderIds: readonly bigint[],
  copies: number,
  preferredDataSetId?: bigint,
  fresh: boolean = false
): bigint[] | undefined {
  if (fresh || copies < 1) {
    return undefined;
  }
  const eligible = dataSets
    .filter((ds) => ds.isLive)
    .filter((ds) => pinnedProviderIds.length === 0 || pinnedProviderIds.includes(ds.providerId))
    .sort((a, b) => (a.dataSetId < b.dataSetId ? -1 : a.dataSetId > b.dataSetId ? 1 : 0));
  const preferred = preferredDataSetId != null
    ? eligible.find((ds) => ds.dataSetId === preferredDataSetId)
    : undefined;
  const ordered = preferred ? [preferred, ...eligible.filter((ds) => ds !== preferred)] : eligible;
  const chosen: bigint[] = [];
  const seenProviders = new Set<bigint>();
  for (const ds of ordered) {
    if (seenProviders.has(ds.providerId)) continue;
    seenProviders.add(ds.providerId);
    chosen.push(ds.dataSetId);
    if (chosen.length === copies) return chosen;
  }
  return undefined;
}

/** Outcome of probing one stored copy for HTTP Range (206) support. */
export interface RangeProbeResult {
  retrievalUrl: string;
  rangeCapable: boolean;
  status?: number;
  error?: string;
}

/**
 * Verify a committed copy serves byte ranges (``Range: bytes=0-0`` → 206).
 * foc-cache only stripes across 206-capable ``/piece/{cid}`` origins; a copy
 * that answers 200 (or not at all) still counts for durability but adds no
 * multi-source bandwidth. Never throws.
 */
export async function probeRangeCapability(
  retrievalUrl: string,
  fetchImpl: typeof fetch = fetch,
  timeoutMs: number = 15_000
): Promise<RangeProbeResult> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetchImpl(retrievalUrl, {
      method: 'GET',
      headers: { Range: 'bytes=0-0', 'Accept-Encoding': 'identity' },
      signal: controller.signal,
    });
    await res.body?.cancel().catch(() => {});
    const contentRange = res.headers.get('content-range') ?? '';
    const rangeCapable = res.status === 206 && /^bytes 0-0\/\d+$/i.test(contentRange.trim());
    return { retrievalUrl, rangeCapable, status: res.status };
  } catch (error) {
    return { retrievalUrl, rangeCapable: false, error: String(error) };
  } finally {
    clearTimeout(timer);
  }
}

/**
 * Auto-fund the Filecoin Pay account to the target runway before an upload.
 * No-op when the runway is already satisfied. Throws a clear error when the
 * wallet cannot cover the deposit.
 */
export async function ensureStorageRunway(
  synapse: Synapse,
  pieceSizeBytes: number,
  withCDN: boolean,
  logger: Logger,
  newDataSetCount: number = 1
): Promise<void> {
  const planned = await planFilecoinPayFunding({
    synapse,
    ...buildStorageFundingOptions(pieceSizeBytes, withCDN, newDataSetCount),
  });
  const execution = await executeFilecoinPayFunding(synapse, planned.plan);
  if (execution.adjusted) {
    logger.info(
      `Filecoin Pay runway funded: delta=${execution.delta.toString()} USDFC wei, ` +
        `tx=${execution.transactionHash ?? 'n/a'}, runway=${execution.newRunwayDays} days`
    );
  } else {
    logger.info(
      `Filecoin Pay runway sufficient: ${execution.newRunwayDays} days`
    );
  }
}

function pieceUrlResolvers(_synapse: Synapse): ResolvePieceUrlTypes.ResolverFnType[] {
  return [filbeamResolver, chainResolver];
}

function isPieceCid(cid: string): boolean {
  return cid.startsWith(PIECE_CID_PREFIX);
}

/** Split provider ids into disjoint contiguous groups for parallel batches. */
export function partitionProviders<T>(ids: T[], batchCount: number): T[][] {
  if (batchCount <= 1 || ids.length <= 1) return ids.length ? [ [...ids] ] : [];
  const size = Math.ceil(ids.length / batchCount);
  const groups: T[][] = [];
  for (let i = 0; i < ids.length; i += size) groups.push(ids.slice(i, i + size));
  return groups;
}

/** Serialize `failedAttempts` (incl. SDK-preserved `cause`) to JSON-safe rows. */
export function serializeFailedAttempts(failedAttempts: unknown): SynapseFailedAttempt[] {
  if (!Array.isArray(failedAttempts)) return [];
  return failedAttempts.map((raw) => {
    const row = (raw ?? {}) as Record<string, unknown>;
    const cause = row.cause;
    const causeText = cause instanceof Error ? `${cause.name}: ${cause.message}`
      : typeof cause === 'string' ? cause
      : cause != null && typeof cause === 'object' && typeof (cause as { message?: unknown }).message === 'string'
        ? String((cause as { message: string }).message)
        : undefined;
    return {
      ...(row.providerId != null ? { providerId: String(row.providerId) } : {}),
      ...(row.role != null ? { role: String(row.role) } : {}),
      ...(row.error != null ? { error: String(row.error) } : {}),
      ...(causeText ? { cause: causeText } : {}),
      ...(typeof row.explicit === 'boolean' ? { explicit: row.explicit } : {}),
    };
  });
}

/** Merge per-batch upload results over one shared CAR into one result. */
export function mergeUploadResults(
  results: UploadExecutionResult[],
  copyTarget: number,
): UploadExecutionResult {
  const copies = results.flatMap((r) => r.copies ?? []);
  const failedAttempts = results.flatMap((r) => r.failedAttempts ?? []);
  const first = results[0];
  return {
    ...first,
    copies,
    failedAttempts,
    complete: copies.length >= copyTarget,
  } as UploadExecutionResult;
}

function assertFocUploadCommitted(uploadResult: UploadExecutionResult): void {
  // `complete` is SDK arithmetic (copies == requested target), not a
  // verdict on the copies that did commit. A partial round still yields
  // a retrievable, content-addressed piece, so only zero committed
  // copies is a hard failure; Python decides degraded success and
  // re-probes the non-committing providers by PieceCID.
  const copies = uploadResult.copies ?? [];
  if (copies.length === 0) {
    const failedCount = uploadResult.failedAttempts?.length ?? 0;
    throw new Error(
      `FOC upload returned zero copies (complete=false, failedAttempts=${failedCount}) — ` +
        'piece was not committed to warm storage on FVM. ' +
        'Wallet may lack tFIL/USDFC or PDP commit did not finish.'
    );
  }
  if (!uploadResult.complete) {
    console.error(
      `[synapse-wrapper] FOC upload degraded: ${copies.length} copy(ies) committed, ` +
        `${uploadResult.failedAttempts?.length ?? 0} attempt(s) did not; ` +
        'accepting partial commit for PieceCID re-probe downstream.'
    );
  }
}

class SynapseWrapperImpl implements SynapseWrapper {
  private _isConnected = false;
  private _endpoint = '';
  private _privateKey = '';
  private _rpcUrl = '';
  private _synapse: Synapse | null = null;
  private _networkMode = 'testnet';
  private _providerCache: { at: number; providers: Record<string, unknown>[] } | null = null;
  private _logger = createLogger();

  get isConnected(): boolean {
    return this._isConnected;
  }

  async connect(params: Record<string, unknown>): Promise<SynapseConnectResult> {
    const connectParams = params as unknown as SynapseConnectParams;
    
    // Support network mode for unified mainnet/testnet configuration
    const networkMode = (params.networkMode as string) ?? 'testnet';
    
    // Default RPC URLs based on network mode (WebSocket endpoints for Synapse SDK)
    // These are fallback defaults - HAVEN_FILECOIN_RPC_URL env var takes precedence
    const defaultRpcUrl = networkMode === 'mainnet'
      ? 'wss://node.glif.io/apiw/gw/lotus/rpc/v1'  // Filecoin mainnet WebSocket
      : 'wss://api.calibration.node.glif.io/rpc/v1';  // Filecoin calibration testnet WebSocket
    
    // params.endpoint and params.rpcUrl take precedence over networkMode defaults
    const endpoint = connectParams.endpoint ?? defaultRpcUrl;
    
    // Authentication: HAVEN_PRIVATE_KEY required for blockchain-based auth
    const privateKey = (params.privateKey as string) ?? process.env.HAVEN_PRIVATE_KEY ?? '';
    // HAVEN_FILECOIN_RPC_URL is set by the Python bridge based on network configuration
    const rpcUrl = (params.rpcUrl as string) ?? process.env.HAVEN_FILECOIN_RPC_URL ?? process.env.FILECOIN_RPC_URL ?? defaultRpcUrl;
    
    if (params.debug) {
      console.error(`[synapse-wrapper] Network mode: ${networkMode}, using RPC: ${rpcUrl}`);
    }

    // Validate that we have private key
    if (!privateKey) {
      throw new Error('HAVEN_PRIVATE_KEY environment variable is required. Set it with: export HAVEN_PRIVATE_KEY=0x...');
    }

    this._endpoint = endpoint;
    this._privateKey = privateKey;
    this._rpcUrl = rpcUrl;
    this._networkMode = networkMode;

    // Test connection by pinging the endpoint
    try {
      const response = await fetch(`${endpoint}/health`, {
        method: 'GET',
      });
      
      if (!response.ok && response.status !== 404) {
        throw new Error(`Synapse endpoint health check failed: ${response.status} ${response.statusText}`);
      }
    } catch (error) {
      // If health endpoint doesn't exist (404), that's okay
      // If it's a network error, we should warn but not fail (allows offline testing)
      if (error instanceof Error && !error.message.includes('404')) {
        this._logger.warn(`Could not reach Synapse endpoint, continuing anyway: ${error.message}`);
      }
    }

    this._isConnected = true;

    return {
      connected: true,
      endpoint,
    };
  }

  async disconnect(): Promise<void> {
    this._isConnected = false;
    this._endpoint = '';
    
    // Synapse SDK has no explicit teardown in current versions; drop our reference.
    this._synapse = null;
  }

  /**
   * Calculate the effective maximum file size based on encryption setting
   */
  private getMaxFileSize(encryptionEnabled: boolean = false): number {
    const totalOverhead = encryptionEnabled
      ? ENCRYPTION_OVERHEAD_FACTOR * CAR_OVERHEAD_FACTOR * SAFETY_MARGIN
      : CAR_OVERHEAD_FACTOR * SAFETY_MARGIN;
    
    return Math.floor(MAX_UPLOAD_SIZE / totalOverhead);
  }

  /**
   * Calculate projected upload size after encryption and CAR creation
   */
  private calculateProjectedSize(
    fileSize: number,
    encryptionEnabled: boolean = false
  ): number {
    let projectedSize = fileSize;
    
    // Account for encryption overhead
    if (encryptionEnabled) {
      projectedSize = Math.ceil(fileSize * ENCRYPTION_OVERHEAD_FACTOR);
    }
    
    // Account for CAR overhead
    projectedSize = Math.ceil(projectedSize * CAR_OVERHEAD_FACTOR);
    
    // Account for safety margin
    projectedSize = Math.ceil(projectedSize * SAFETY_MARGIN);
    
    return projectedSize;
  }

  /**
   * Validate file size for Filecoin upload
   */
  validateFileSize(
    fileSize: number,
    encryptionEnabled: boolean = false
  ): FilecoinSizeValidationResult {
    // Check minimum size (for PieceCIDv2 calculation)
    if (fileSize < MIN_UPLOAD_SIZE) {
      const errorMessage = `File size (${fileSize} bytes) is below minimum required size (${MIN_UPLOAD_SIZE} bytes) for Filecoin upload`;
      return {
        valid: false,
        reason: 'TOO_SMALL',
        originalSize: fileSize,
        projectedSize: fileSize,
        maxAllowed: MIN_UPLOAD_SIZE,
        encryptionEnabled,
        errorMessage,
        userMessage: `File is too small. Minimum size is ${MIN_UPLOAD_SIZE} bytes.`,
      };
    }

    // Calculate projected size after encryption and CAR creation
    const projectedSize = this.calculateProjectedSize(fileSize, encryptionEnabled);
    
    // Check against maximum upload size
    if (projectedSize > MAX_UPLOAD_SIZE) {
      const maxOriginalSize = this.getMaxFileSize(encryptionEnabled);
      
      let errorMessage: string;
      let userMessage: string;
      let reason: SizeValidationReason;
      
      if (encryptionEnabled) {
        errorMessage = `File size (${fileSize} bytes) would exceed ${MAX_UPLOAD_SIZE} bytes limit after encryption. ` +
          `Projected size: ${projectedSize} bytes. ` +
          `Maximum allowed with encryption: ${maxOriginalSize} bytes.`;
        userMessage = `File would exceed upload limit after encryption. Try disabling encryption or compressing the file.`;
        reason = 'ENCRYPTION_WOULD_EXCEED';
      } else {
        errorMessage = `File size (${fileSize} bytes) exceeds maximum upload size of ${maxOriginalSize} bytes. ` +
          `Projected CAR size: ${projectedSize} bytes.`;
        userMessage = `File exceeds maximum upload size. Please compress or split the file.`;
        reason = 'TOO_LARGE';
      }
      
      return {
        valid: false,
        reason,
        originalSize: fileSize,
        projectedSize,
        maxAllowed: maxOriginalSize,
        encryptionEnabled,
        errorMessage,
        userMessage,
      };
    }

    // Validation passed
    return {
      valid: true,
      reason: null,
      originalSize: fileSize,
      projectedSize,
      maxAllowed: this.getMaxFileSize(encryptionEnabled),
      encryptionEnabled,
    };
  }

  private async _ensureSynapseInitialized(
    privateKey?: string,
    rpcUrl?: string
  ): Promise<Synapse> {
    if (this._synapse) {
      return this._synapse;
    }

    const key = privateKey ?? this._privateKey ?? process.env.HAVEN_PRIVATE_KEY ?? '';
    if (!key) {
      throw new Error('HAVEN_PRIVATE_KEY is required for Synapse retrieval');
    }

    const normalizedPrivateKey = key.startsWith('0x') ? key : `0x${key}`;
    const resolvedRpcUrl =
      rpcUrl ??
      this._rpcUrl ??
      process.env.HAVEN_FILECOIN_RPC_URL ??
      process.env.FILECOIN_RPC_URL ??
      'wss://api.calibration.node.glif.io/rpc/v1';

    const synapse = await initSynapse(
      {
        privateKey: normalizedPrivateKey as `0x${string}`,
        rpcUrl: resolvedRpcUrl,
        withCDN: filecoinWithCdnEnabled(),
      },
      this._logger as never
    );
    this._synapse = synapse;
    return synapse;
  }

  private _catalogOwnerAddress(synapse: Synapse, catalogOwner?: string): `0x${string}` {
    const address = (catalogOwner ?? synapse.client.account.address).trim().toLowerCase();
    if (!/^0x[0-9a-f]{40}$/.test(address)) {
      throw new Error(`Invalid catalog owner address: ${catalogOwner ?? '(empty)'}`);
    }
    return address as `0x${string}`;
  }

  private async _resolvePieceRetrievalUrl(
    synapse: Synapse,
    pieceCid: string,
    catalogOwner?: string
  ): Promise<string> {
    const parsed = tryFrom(pieceCid);
    if (parsed == null) {
      throw new Error(`Invalid piece CID: ${pieceCid}`);
    }

    const owner = this._catalogOwnerAddress(synapse, catalogOwner);
    return resolvePieceUrl({
      address: owner,
      // synapse-sdk 2.x/filecoin-pin still resolve a nested synapse-core
      // 0.10.3, so `synapse.client` is typed against a different (but
      // runtime-identical) viem copy than core 0.11.0. Cast only the
      // client at this boundary; the object is a viem Client either way.
      client: synapse.client as unknown as Parameters<typeof resolvePieceUrl>[0]['client'],
      pieceCid: parsed,
      resolvers: pieceUrlResolvers(synapse),
    });
  }

  /**
   * Build a CAR for *filePath*, choosing the packing by size.
   *
   * Files at or under the single-block threshold pack as one raw block (no
   * UnixFS chunking, so the CAR is always a single block); larger files use
   * the standard chunked UnixFS builder. The result's `dispose` deletes the
   * temp CAR (or runs the builder cleanup) — callers must always call it.
   */
  /**
   * Prepare a CAR stream source for upload without materializing a temp CAR
   * file for single-block inputs. Single-block files stream their ~100 B CARv1
   * prefix + raw file chunks straight from disk; larger files fall back to the
   * chunked UnixFS builder.
   */
  private async prepareCarForUpload(
    filePath: string,
    createCarOptions: CreateCarOptions
  ): Promise<{
    rootCid: string;
    carByteLength: number;
    sourceLabel: string;
    openStream: () => Promise<{ stream: ReadableStream<Uint8Array>; close: () => void }>;
    dispose: () => Promise<void>;
  }> {
    if (await shouldPackSingleBlock(filePath)) {
      console.error(`[synapse-wrapper] single-block CAR stream (no temp file): ${filePath}`);
      const { digest, size } = await hashFileSha256(filePath);
      const { prefix, rootCid, carByteLength } = buildSingleBlockCarPrefix(digest, size);
      return {
        rootCid,
        carByteLength,
        sourceLabel: `stream:${filePath}`,
        openStream: async () =>
          openSingleBlockCarStream(filePath, prefix, { expectedDataLength: size }),
        dispose: async () => {},
      };
    }
    const unixfsCarBuilder = createUnixfsCarBuilder();
    const carBuildResult: CarBuildResult = await unixfsCarBuilder.buildCar(
      filePath,
      createCarOptions
    );
    const carByteLength = await carFileByteLength(carBuildResult.carPath);
    return {
      rootCid: carBuildResult.rootCid.toString(),
      carByteLength,
      sourceLabel: carBuildResult.carPath,
      openStream: async () => {
        const { handle, stream } = await openCarReadableStream(carBuildResult.carPath);
        return {
          stream,
          close: () => {
            try {
              handle.close();
            } catch {
              // Ignore close errors (e.g. already closed)
            }
          },
        };
      },
      dispose: async () => {
        try {
          await unixfsCarBuilder.cleanup(carBuildResult.carPath, this._logger as never);
        } catch (e) {
          console.error(`[synapse-wrapper] temp CAR disposal failed for ${carBuildResult.carPath}: ${String(e)}`);
        }
      },
    };
  }

  private async buildCarSmart(
    filePath: string,
    createCarOptions: CreateCarOptions
  ): Promise<{ carPath: string; rootCid: string; dispose: () => Promise<void> }> {
    if (await shouldPackSingleBlock(filePath)) {
      console.error(`[synapse-wrapper] single-block CAR (raw, no chunking): ${filePath}`);
      const built = await buildSingleBlockCar(filePath);
      return {
        carPath: built.carPath,
        rootCid: built.rootCid,
        dispose: () => removeSingleBlockCar(built.carPath),
      };
    }
    const unixfsCarBuilder = createUnixfsCarBuilder();
    const carBuildResult: CarBuildResult = await unixfsCarBuilder.buildCar(
      filePath,
      createCarOptions
    );
    return {
      carPath: carBuildResult.carPath,
      rootCid: carBuildResult.rootCid.toString(),
      dispose: async () => {
        try {
          await unixfsCarBuilder.cleanup(carBuildResult.carPath, this._logger as never);
        } catch (e) {
          console.error(`[synapse-wrapper] temp CAR disposal failed for ${carBuildResult.carPath}: ${String(e)}`);
        }
      },
    };
  }

  async upload(
    params: Record<string, unknown>,
    onProgress?: ProgressCallback
  ): Promise<SynapseUploadResult> {
    if (!this._isConnected) {
      throw new Error('Synapse not connected');
    }

    const uploadParams = params as unknown as SynapseUploadParams & { 
      privateKey?: string;
      rpcUrl?: string;
      encryptionEnabled?: boolean;
    };
    const { filePath, metadata } = uploadParams;

    if (!filePath) {
      throw new Error('Missing required parameter: filePath');
    }

    // Check file exists and get size
    let fileStat;
    try {
      fileStat = await stat(filePath);
    } catch (error) {
      throw new Error(`Cannot read file: ${filePath} - ${error instanceof Error ? error.message : String(error)}`);
    }

    const fileSize = fileStat.size;

    // Validate file size
    const sizeValidation = this.validateFileSize(fileSize, uploadParams.encryptionEnabled ?? false);
    if (!sizeValidation.valid) {
      throw new Error(sizeValidation.errorMessage || 'File size validation failed');
    }

    // Report initial progress
    onProgress?.({
      bytesUploaded: 0,
      totalBytes: fileSize,
      percentage: 0,
    });

    // Initialize Synapse SDK
    const privateKey = uploadParams.privateKey ?? this._privateKey ?? process.env.HAVEN_PRIVATE_KEY;
    // HAVEN_FILECOIN_RPC_URL is set by the Python bridge based on network configuration
    const rpcUrl = uploadParams.rpcUrl ?? this._rpcUrl ?? process.env.HAVEN_FILECOIN_RPC_URL ?? process.env.FILECOIN_RPC_URL ?? 'wss://api.calibration.node.glif.io/rpc/v1';

    if (!privateKey) {
      throw new Error('Private key is required for Filecoin upload. Set HAVEN_PRIVATE_KEY environment variable or provide in params.');
    }

    // Normalize private key (add 0x prefix if missing)
    const normalizedPrivateKey = privateKey.startsWith('0x') ? privateKey : `0x${privateKey}`;

    try {
      // Initialize Synapse
      onProgress?.({
        bytesUploaded: 0,
        totalBytes: fileSize,
        percentage: 5,
      });

      const synapse = await initSynapse(
        {
          privateKey: normalizedPrivateKey as `0x${string}`,
          rpcUrl,
          withCDN: filecoinWithCdnEnabled(),
        },
        this._logger as never,
      );
      this._synapse = synapse;

      onProgress?.({
        bytesUploaded: 0,
        totalBytes: fileSize,
        percentage: 10,
      });

      // Prepare CAR stream (zero-temp-file single-block stream for small files, chunked UnixFS above)
      const createCarOptions: CreateCarOptions = await carCreateOptions(this._logger);

      const carBuild = await this.prepareCarForUpload(filePath, createCarOptions);

      onProgress?.({
        bytesUploaded: 0,
        totalBytes: fileSize,
        percentage: 20,
      });

      // CAR byte length for readiness / payment (exact length before streaming — no full-file buffer)
      console.error('[synapse-wrapper] CAR source for upload stream:', carBuild.sourceLabel);
      const carFileSize = carBuild.carByteLength;
      console.error('[synapse-wrapper] CAR byte length:', carFileSize);

      onProgress?.({
        bytesUploaded: 0,
        totalBytes: carFileSize,
        percentage: 25,
      });

      // Reuse an existing live data set when one qualifies, so uploads
      // share one fixed lockup instead of paying it per video. Fail open:
      // if the lookup errors, fall back to creating a new data set.
      const uploadArgs = uploadParams as unknown as Record<string, unknown>;
      const pinnedProviders = uploadArgs.providerIds != null
        ? parseProviderIds(uploadArgs.providerIds as (string | number)[])
        : synapseProviderIds();
      const excludeProviders = uploadArgs.excludeProviderIds != null
        ? parseProviderIds(uploadArgs.excludeProviderIds as (string | number)[])
        : synapseExcludeProviderIds();
      const copyTarget = typeof uploadArgs.copies === 'number' && uploadArgs.copies > 0
        ? Math.floor(uploadArgs.copies)
        : synapseCopies();
      let reuseDataSetIds: bigint[] | undefined;
      try {
        const existing = await (synapse.storage as unknown as {
          findDataSets?: () => Promise<Array<Record<string, unknown>>>;
        }).findDataSets?.() ?? [];
        // Dataset-per-epoch (plan item 12): Python passes the epoch's
        // recorded set as metadata.dataSetId and "1" as
        // metadata.freshDataSet for the first upload of a new epoch.
        const uploadMetadata = (uploadParams.metadata ?? {}) as Record<string, unknown>;
        const preferredRaw = String(uploadMetadata.dataSetId ?? '').trim();
        const preferredDataSetId = /^\d+$/.test(preferredRaw) ? BigInt(preferredRaw) : undefined;
        const freshDataSet = uploadMetadata.freshDataSet === '1' ||
          uploadMetadata.freshDataSet === true ||
          uploadMetadata.freshDataSet === 1;
        const infos = existing.map((ds) => ({
          dataSetId: BigInt(ds.dataSetId as bigint | string),
          providerId: BigInt(ds.providerId as bigint | string),
          isLive: ds.isLive === true,
        }));
        if (copyTarget <= 1) {
          const single = resolveReuseDataSetId(infos, pinnedProviders, preferredDataSetId, freshDataSet);
          reuseDataSetIds = single != null ? [single] : undefined;
        } else {
          reuseDataSetIds = resolveReuseDataSetIds(
            infos,
            pinnedProviders,
            copyTarget,
            preferredDataSetId,
            freshDataSet
          );
        }
      } catch (error) {
        console.error('[synapse-wrapper] data set reuse lookup failed, creating new:', String(error));
      }
      console.error(
        `[synapse-wrapper] copies=${copyTarget}, data set reuse: ` +
          (reuseDataSetIds != null ? reuseDataSetIds.map(String).join(',') : 'SDK provider selection')
      );
      // Fund lockups for every data set the SDK may need to create. Without
      // full reuse the SDK reuses matching sets where it can; budgeting for
      // all copies is a safe upper bound (excess stays in Filecoin Pay).
      const newDataSetCount = reuseDataSetIds != null ? 0 : copyTarget;

      // Top up Filecoin Pay runway before readiness check (auto-deposit USDFC)
      console.error('[synapse-wrapper] Ensuring storage runway...');
      await this._withTimeout(
        'ensureStorageRunway',
        ensureStorageRunway(synapse, carFileSize, filecoinWithCdnEnabled(), this._logger, newDataSetCount),
        600000
      );
      console.error('[synapse-wrapper] Storage runway ensured.');

      // Check upload readiness (payment validation)
      console.error('[synapse-wrapper] Starting checkUploadReadiness...');
      console.error('[synapse-wrapper] RPC URL:', rpcUrl);
      console.error('[synapse-wrapper] File size:', carFileSize);
      
      // Wrap checkUploadReadiness with timeout to prevent indefinite hanging on RPC calls
      const readiness = await this._withTimeout(
        'checkUploadReadiness',
        checkUploadReadiness({
          synapse,
          fileSize: carFileSize,
          autoConfigureAllowances: true,
        }),
        600000 // 600 second (10 minute) timeout for readiness check
      );

      console.error('[synapse-wrapper] Readiness check complete, status:', readiness.status);
      
      if (readiness.status === 'blocked') {
        const errorMessage =
          readiness.validation?.errorMessage ||
          (readiness.suggestions && readiness.suggestions.length > 0 
            ? readiness.suggestions.join('. ') 
            : 'Upload blocked: Payment setup incomplete');
        throw new Error(errorMessage);
      }

      // filecoin-pin 0.21+: executeUpload takes Synapse directly (uploadToSynapse → synapse.storage.upload).
      onProgress?.({
        bytesUploaded: 0,
        totalBytes: carFileSize,
        percentage: 35,
      });

      const rootCidString = carBuild.rootCid.toString();
      const rootCid = CID.parse(rootCidString);

      let uploadResult: UploadExecutionResult;
      const nonPublicFromBatches: string[] = [];
      try {
        const parallelBatches = typeof uploadArgs.parallelBatches === 'number'
          ? Math.floor(uploadArgs.parallelBatches)
          : 1;
        const groups = parallelBatches > 1 && copyTarget > 1
          ? partitionProviders(pinnedProviders, parallelBatches)
          : [];
        if (groups.length > 1) {
          // Concurrent disjoint batches over ONE in-run CAR: each batch
          // gets a fresh stream from carBuild.openStream, the temp CAR
          // is disposed exactly once below, and one batch's primary
          // failing rejects only that batch.
          const settled = await Promise.allSettled(groups.map((group) =>
            this._executeUploadWithTimeout(
              synapse as never,
              carBuild.openStream,
              carFileSize,
              rootCid,
              filePath,
              onProgress,
              3,
              18000000,
              undefined,
              group.length,
              group,
              excludeProviders
            )
          ));
          const fulfilled = settled
            .filter((s): s is PromiseFulfilledResult<UploadExecutionResult> =>
              s.status === 'fulfilled')
            .map((s) => s.value);
          for (const s of settled) {
            if (s.status !== 'rejected') continue;
            const m = /\[non-public provider (\d+)\]/.exec(
              s.reason instanceof Error ? s.reason.message : String(s.reason));
            if (m) nonPublicFromBatches.push(m[1]);
          }
          if (fulfilled.length === 0) {
            const first = settled.find((s) => s.status === 'rejected') as
              PromiseRejectedResult | undefined;
            throw first?.reason ?? new Error('All upload batches failed');
          }
          uploadResult = mergeUploadResults(fulfilled, copyTarget);
        } else {
          uploadResult = await this._executeUploadWithTimeout(
            synapse,
            carBuild.openStream,
            carFileSize,
            rootCid,
            filePath,
            onProgress,
            3,
            18000000,
            reuseDataSetIds,
            copyTarget,
            pinnedProviders,
            excludeProviders
          );
        }
      } finally {
        // Clean up temp CAR file if one was created (no-op for streaming single-block)
        await carBuild.dispose();
      }

      onProgress?.({
        bytesUploaded: carFileSize,
        totalBytes: carFileSize,
        percentage: 100,
      });

      assertFocUploadCommitted(uploadResult);

      const pieceCid = uploadResult.pieceCid?.toString?.() ?? String(uploadResult.pieceCid ?? '');
      if (!pieceCid || !isPieceCid(pieceCid)) {
        throw new Error(
          `Filecoin Pin upload did not return a valid pieceCid (bafkzcib…); got: ${pieceCid || '(empty)'}`
        );
      }

      const copies = uploadResult.copies ?? [];
      // CopyResult has no index signature; go through `unknown` so TypeScript
      // accepts the Record cast (B9).
      const primaryCopy = copies[0] as unknown as Record<string, unknown> | undefined;
      const dataSetId = String(primaryCopy?.dataSetId ?? '');
      const serviceProvider = String(
        primaryCopy?.serviceProvider ?? primaryCopy?.providerId ?? ''
      );
      const catalogOwner = synapse.client.account.address;

      // Multi-source readiness: probe every committed copy for Range/206 so
      // operators see how many SPs consumers can actually stripe across.
      const rangeProbes = await Promise.all(
        copies.map((copy) => {
          const url = (copy as unknown as Record<string, unknown>).retrievalUrl;
          return url != null ? probeRangeCapability(String(url)) : Promise.resolve(undefined);
        })
      );
      const rangeCapableCopyCount = rangeProbes.filter((p) => p?.rangeCapable === true).length;
      const distinctProviderCount = new Set(
        copies.map((copy) => String((copy as unknown as Record<string, unknown>).providerId ?? ''))
      ).size;
      if (rangeCapableCopyCount < Math.min(2, copyTarget)) {
        console.error(
          `[synapse-wrapper] WARNING: only ${rangeCapableCopyCount}/${copies.length} copies serve ` +
            'HTTP 206 ranges; consumer multi-provider retrieval will be limited.',
          JSON.stringify(rangeProbes)
        );
      }

      console.error(
        '[synapse-wrapper] FOC upload committed:',
        JSON.stringify({
          pieceCid,
          complete: uploadResult.complete,
          copyCount: copies.length,
          distinctProviderCount,
          rangeCapableCopyCount,
          dataSetId,
          serviceProvider,
          catalogOwner,
        })
      );

      return {
        cid: rootCidString,
        pieceCid,
        size: carFileSize,
        uploadedAt: new Date().toISOString(),
        dealId: pieceCid,
        complete: uploadResult.complete,
        copyCount: copies.length,
        targetCopies: copyTarget,
        committedCopies: distinctProviderCount,
        failedProviders: pinnedProviders
          .map(String)
          .filter((id) => !copies.some((c) =>
            String((c as unknown as Record<string, unknown>).providerId ?? '') === id)),
        nonPublicProviders: nonPublicFromBatches,
        failedAttempts: serializeFailedAttempts(uploadResult.failedAttempts),
        distinctProviderCount,
        rangeCapableCopyCount,
        copies: copies.map((copy, index) => {
          const row = copy as unknown as Record<string, unknown>;
          return {
            providerId: row.providerId != null ? String(row.providerId) : undefined,
            dataSetId: row.dataSetId != null ? String(row.dataSetId) : undefined,
            pieceId: row.pieceId != null ? String(row.pieceId) : undefined,
            role: row.role != null ? String(row.role) : undefined,
            retrievalUrl: row.retrievalUrl != null ? String(row.retrievalUrl) : undefined,
            serviceProvider:
              row.serviceProvider != null ? String(row.serviceProvider) : undefined,
            rangeCapable: rangeProbes[index]?.rangeCapable,
          };
        }),
        dataSetId,
        serviceProvider,
        catalogOwner,
      };
    } catch (error) {
      const errorMessage = error instanceof Error ? error.message : String(error);
      throw new Error(`Upload failed: ${errorMessage}`);
    }
  }

  /**
   * Wrap a promise with a timeout to prevent indefinite hanging on network calls.
   * 
   * This is critical for RPC calls that may hang if the Filecoin RPC endpoint
   * is unreachable, rate-limited, or down.
   * 
   * @param operationName - Name of the operation for error messages
   * @param promise - The promise to wrap
   * @param timeoutMs - Timeout in milliseconds
   * @returns The result of the promise
   * @throws Error if the timeout is exceeded
   */
  private async _withTimeout<T>(
    operationName: string,
    promise: Promise<T>,
    timeoutMs: number
  ): Promise<T> {
    let timeoutId: ReturnType<typeof setTimeout>;
    
    const timeoutPromise = new Promise<never>((_, reject) => {
      timeoutId = setTimeout(() => {
        reject(new Error(
          `${operationName} timed out after ${timeoutMs}ms. ` +
          `This may be due to Filecoin RPC connectivity issues. ` +
          `Check your network connection and RPC endpoint status.`
        ));
      }, timeoutMs);
    });
    
    try {
      const result = await Promise.race([promise, timeoutPromise]);
      clearTimeout(timeoutId!);
      return result;
    } catch (error) {
      clearTimeout(timeoutId!);
      throw error;
    }
  }

  /**
   * Execute upload with timeout and retry logic.
   * 
   * The filecoin-pin SDK can timeout during upload (especially during addPieces)
   * due to network congestion or RPC issues. This wrapper adds:
   * - Configurable timeout per attempt (default 180s)
   * - Automatic retry on timeout errors (max 3 attempts)
   * - Better error messages for debugging
   * - Fail-fast on insufficient balance errors (non-retryable)
   */
  private async _executeUploadWithTimeout(
    synapse: Synapse,
    openStream: () => Promise<{ stream: ReadableStream<Uint8Array>; close: () => void }>,
    carByteLength: number,
    rootCid: CID,
    filePath: string,
    onProgress?: ProgressCallback,
    maxRetries: number = 3,
    timeoutMs: number = 18000000, // 30 minutes per attempt
    reuseDataSetIds?: bigint[],
    copyTarget: number = synapseCopies(),
    providerIdsOverride?: bigint[],
    excludeProviderIds: bigint[] = []
  ): Promise<UploadExecutionResult> {
    let lastError: Error | null = null;
    
    for (let attempt = 1; attempt <= maxRetries; attempt++) {
      const { stream, close } = await openStream();
      let timeoutId: ReturnType<typeof setTimeout> | undefined;
      try {
        this._logger.info(`Upload attempt ${attempt}/${maxRetries} for ${filePath}`);

        // Reset network-upload progress on every retry attempt so the Python
        // pipeline can clear its bytes/speed tally and start a fresh window.
        // The `uploading_retry` stage is the signal consumed by upload_step.py.
        if (attempt > 1) {
          onProgress?.({
            bytesUploaded: 0,
            totalBytes: carByteLength,
            percentage: NETWORK_UPLOAD_START_PERCENT,
            stage: 'uploading_retry',
          });
        }

        // Create a promise that rejects after the timeout
        const timeoutPromise = new Promise<never>((_, reject) => {
          timeoutId = setTimeout(() => {
            reject(new Error(`Upload timeout after ${timeoutMs}ms (attempt ${attempt})`));
          }, timeoutMs);
        });
        // Clean up timeout if timeoutPromise is rejected (but not by the timer)
        timeoutPromise.catch(() => {
          if (timeoutId !== undefined) clearTimeout(timeoutId);
        });
        
        // Upload shape comes from config.toml (HAVEN_SYNAPSE_* env, set by
        // load_config): single copy by default, optional provider pin.
        // Reusing a data set implies its provider, so dataSetIds replaces
        // providerIds/copies for that upload (they are mutually exclusive
        // in filecoin-pin). Some calibration SPs accept commits but never
        // advertise on IPNI, which fails post-upload verification.
        const pinnedProviders = providerIdsOverride ?? synapseProviderIds();
        const uploadPromise = executeUpload(synapse, stream, rootCid, {
          logger: this._logger as never,
          contextId: filePath.split('/').pop() || 'upload',
          ...(reuseDataSetIds != null && reuseDataSetIds.length > 0
            ? { dataSetIds: reuseDataSetIds }
            : {
                copies: copyTarget,
                ...(pinnedProviders.length > 0 ? { providerIds: pinnedProviders } : {}),
                ...(excludeProviderIds.length > 0
                  ? { excludeProviderIds }
                  : {}),
              }),
          onProgress: (event: { type: string; data?: Record<string, unknown> }) => {
            // filecoin-pin 0.21+ UploadProgressEvents (legacy on* names kept for safety)
            //
            // The `uploadProgress` event is fired per chunk by the synapse-sdk
            // TransformStream byte counter (see synapse-core/src/sp/upload-streaming.ts).
            // We surface it as a real byte-level progress signal so the TUI can
            // render an accurate upload-speed graph via UploadJob.bytes_uploaded.
            if (event.type === 'uploadProgress') {
              const rawBytes = Number(event.data?.bytesUploaded ?? 0);
              const bytesUploaded = Number.isFinite(rawBytes)
                ? Math.max(0, Math.min(rawBytes, carByteLength))
                : 0;
              // Map byte progress into the 80-95% band reserved for network
              // upload activity. Reaching 95% indicates the stream has been
              // fully drained but pieces are not yet stored/confirmed.
              const networkBand = STORED_PERCENT_END - NETWORK_UPLOAD_START_PERCENT;
              const fraction = carByteLength > 0 ? bytesUploaded / carByteLength : 0;
              const percentage = Math.min(
                STORED_PERCENT_END,
                NETWORK_UPLOAD_START_PERCENT + Math.floor(fraction * networkBand)
              );
              onProgress?.({
                bytesUploaded,
                totalBytes: carByteLength,
                percentage,
                stage: 'uploading',
              });
            } else if (event.type === 'stored' || event.type === 'copyComplete' || event.type === 'onUploadComplete') {
              onProgress?.({
                bytesUploaded: carByteLength,
                totalBytes: carByteLength,
                percentage: STORED_PERCENT_END,
                stage: 'stored',
              });
            } else if (event.type === 'piecesAdded' || event.type === 'onPieceAdded') {
              onProgress?.({
                bytesUploaded: carByteLength,
                totalBytes: carByteLength,
                percentage: PIECES_ADDED_PERCENT,
                stage: 'pieces_added',
              });
            } else if (event.type === 'piecesConfirmed' || event.type === 'onPieceConfirmed') {
              onProgress?.({
                bytesUploaded: carByteLength,
                totalBytes: carByteLength,
                percentage: PIECES_CONFIRMED_PERCENT,
                stage: 'pieces_confirmed',
              });
            }
          },
          // IPNI is eventual and only a single best-effort boolean in
          // filecoin-pin (not per-provider); haven verifies retrievability
          // asynchronously (retrievability sink + 206 re-probes), so do not
          // let indexer lag fail an otherwise committed upload.
          ipniValidation: {
            enabled: false,
          },
        });
        
        // Race between upload and timeout
        const result = await Promise.race([uploadPromise, timeoutPromise]);
        if (timeoutId !== undefined) clearTimeout(timeoutId);
        timeoutId = undefined;
        this._logger.info(`Upload succeeded on attempt ${attempt}`);
        return result;
        
      } catch (error) {
        const errorMessage = error instanceof Error ? error.message : String(error);
        lastError = error instanceof Error ? error : new Error(errorMessage);
        
        // CRITICAL: Check for insufficient balance error - DO NOT RETRY
        // These errors indicate the wallet lacks funds and retrying wastes time
        if (isInsufficientBalanceError(error)) {
          this._logger.error(`Upload failed with insufficient balance: ${errorMessage}`);
          // Extract and log balance details if available
          const balanceInfo = extractBalanceFromError(error);
          if (balanceInfo) {
            this._logger.error(
              `Balance details - Available: ${ethers.formatEther(balanceInfo.available)} FIL, ` +
              `Required: ${ethers.formatEther(balanceInfo.required)} FIL`
            );
          }
          // Re-throw immediately without retry
          throw error;
        }
        
        // Check if it's a timeout error
        const isTimeoutError = 
          errorMessage.includes('timeout') ||
          errorMessage.includes('TIMEOUT') ||
          errorMessage.includes('StorageContext addPieces failed');
        
        if (isTimeoutError) {
          this._logger.warn(`Upload attempt ${attempt} timed out: ${errorMessage}`);
          
          if (attempt < maxRetries) {
            const delayMs = attempt * 5000; // 5s, 10s, 15s backoff
            this._logger.info(`Retrying upload in ${delayMs}ms...`);
            await new Promise(resolve => setTimeout(resolve, delayMs));
            continue;
          }
        } else {
          // Non-timeout error, don't retry. An auth rejection from the
          // batch primary means that SP is not public (e.g. an auth-
          // gated staging box): tag it so Python classifies it as
          // non-public instead of an ordinary provider failure.
          this._logger.error(`Upload failed with non-retryable error: ${errorMessage}`);
          if (/jwt/i.test(errorMessage)) {
            const primary = (providerIdsOverride ?? [])[0];
            if (primary != null) {
              throw new Error(`${errorMessage} [non-public provider ${primary}]`);
            }
          }
          throw error;
        }
      } finally {
        close();
        if (timeoutId !== undefined) clearTimeout(timeoutId);
      }
    }
    
    // All retries exhausted
    throw new Error(
      `Upload failed after ${maxRetries} attempts. ` +
      `Last error: ${lastError?.message}. ` +
      `This may be due to network congestion or RPC issues. ` +
      `Consider increasing timeout or checking Filecoin network status.`
    );
  }

  /**
   * List all registered active PDP providers (cached ~1h), each with a
   * parallel preflight: ``/pdp/ping`` reachability and, when a pieceCid
   * is given, a ``/piece/{cid}`` range probe. Reputation selection in
   * Python consumes this; dead registry entries are filtered there by
   * ``reachable``.
   */
  async listProviders(params: Record<string, unknown>): Promise<Record<string, unknown>> {
    const now = Date.now();
    const pieceCid = typeof params.pieceCid === 'string' ? params.pieceCid : '';
    if (!pieceCid && this._providerCache && now - this._providerCache.at < 3_600_000) {
      return { providers: this._providerCache.providers, cached: true };
    }
    const networkMode = typeof params.networkMode === 'string'
      ? params.networkMode
      : this._networkMode;
    const chain = networkMode === 'mainnet' ? mainnet : calibration;
    const client = createPublicClient({ chain: chain as never, transport: http() });
    const registered = await Array.fromAsync(
      paginate(({ cursor }) => spRegistry.getPDPProviders(client as never, { cursor })),
    );
    const providers = await Promise.all(registered.map(async (p) => {
      const url = p.pdp.serviceURL;
      let reachable = false;
      try {
        reachable = await SP.isReachable(url, { timeout: 12000 });
      } catch { /* unreachable */ }
      let rangeCapable: boolean | undefined;
      if (pieceCid && url) {
        const probe = await probeRangeCapability(`${url.replace(/\/$/, '')}/piece/${pieceCid}`);
        rangeCapable = probe.rangeCapable;
      }
      return {
        providerId: String(p.id),
        serviceUrl: url,
        reachable,
        ...(rangeCapable !== undefined ? { rangeCapable } : {}),
      } as Record<string, unknown>;
    }));
    if (!pieceCid) this._providerCache = { at: now, providers };
    return { providers, cached: false };
  }

  /**
   * List this wallet's Filecoin data sets (``haven dataset list``).
   * Returns JSON-safe rows: BigInt fields are stringified so they
   * survive the JSON-RPC bridge unchanged.
   */
  async listDataSets(_params: Record<string, unknown>): Promise<Record<string, unknown>[]> {
    if (!this._isConnected) {
      throw new Error('Synapse not connected');
    }
    const synapse = await this._ensureSynapseInitialized();
    const rows = await (synapse.storage as unknown as {
      findDataSets?: () => Promise<Array<Record<string, unknown>>>;
    }).findDataSets?.() ?? [];
    return rows.map((row) => {
      const out: Record<string, unknown> = {};
      for (const [key, value] of Object.entries(row)) {
        out[key] = typeof value === 'bigint' ? value.toString() : value;
      }
      return out;
    });
  }

  /**
   * Terminate one data set's storage service
   * (``haven dataset terminate``).  Explicit operator action only —
   * this ends the seed for anything still hosted solely there.
   */
  async terminateDataSet(
    params: Record<string, unknown>
  ): Promise<Record<string, unknown>> {
    if (!this._isConnected) {
      throw new Error('Synapse not connected');
    }
    const rawId = String(params.dataSetId ?? '').trim();
    if (!/^\d+$/.test(rawId)) {
      throw new Error(`terminateDataSet requires a numeric dataSetId, got: ${rawId}`);
    }
    const synapse = await this._ensureSynapseInitialized();
    const result = await (synapse.storage as unknown as {
      terminateService?: (opts: Record<string, unknown>) => Promise<Record<string, unknown>>;
    }).terminateService?.({ dataSetId: BigInt(rawId) });
    if (result == null) {
      throw new Error('Synapse storage.terminateService is unavailable in this SDK version');
    }
    const out: Record<string, unknown> = {};
    for (const [key, value] of Object.entries(result)) {
      out[key] = typeof value === 'bigint' ? value.toString() : value;
    }
    out.dataSetId = rawId;
    return out;
  }

  async getStatus(params: Record<string, unknown>): Promise<SynapseStatusResult> {
    if (!this._isConnected) {
      throw new Error('Synapse not connected');
    }

    const statusParams = params as unknown as SynapseStatusParams;
    const cid = String(statusParams.cid ?? '').trim();
    const pieceCidParam = String(statusParams.pieceCid ?? '').trim();
    const pieceCid = pieceCidParam || (isPieceCid(cid) ? cid : '');

    if (!cid && !pieceCid) {
      throw new Error('Missing required parameter: cid or pieceCid');
    }

    if (!pieceCid) {
      return {
        cid,
        status: 'unknown',
        retrievable: false,
        deals: [],
      };
    }

    const synapse = await this._ensureSynapseInitialized();
    try {
      const retrievalUrl = await this._resolvePieceRetrievalUrl(
        synapse,
        pieceCid,
        statusParams.catalogOwner
      );
      return {
        cid: cid || pieceCid,
        pieceCid,
        status: 'active',
        retrievable: true,
        retrievalUrl,
        deals: [],
      };
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      this._logger.warn(`Piece not retrievable on FOC: ${message}`);
      return {
        cid: cid || pieceCid,
        pieceCid,
        status: 'pending',
        retrievable: false,
        deals: [],
      };
    }
  }

  async verifyPieceRetrieval(
    params: Record<string, unknown>
  ): Promise<{
    pieceCid: string;
    retrievable: boolean;
    retrievalUrl: string;
    catalogOwner: string;
  }> {
    if (!this._isConnected) {
      throw new Error('Synapse not connected');
    }

    const pieceCid = String(params.pieceCid ?? '').trim();
    if (!isPieceCid(pieceCid)) {
      throw new Error(`verifyPieceRetrieval requires a piece CID (bafkzcib…), got: ${pieceCid}`);
    }

    const synapse = await this._ensureSynapseInitialized(
      params.privateKey as string | undefined,
      params.rpcUrl as string | undefined
    );
    const catalogOwner = this._catalogOwnerAddress(
      synapse,
      params.catalogOwner as string | undefined
    );
    const retrievalUrl = await this._resolvePieceRetrievalUrl(synapse, pieceCid, catalogOwner);

    const timeoutMs = Number(params.timeoutMs ?? 120_000);
    const headResponse = await fetch(retrievalUrl, {
      method: 'HEAD',
      signal: AbortSignal.timeout(timeoutMs),
    });
    if (!headResponse.ok && headResponse.status !== 405) {
      throw new Error(
        `FOC retrieval probe failed: HTTP ${headResponse.status} for ${retrievalUrl}`
      );
    }

    return {
      pieceCid,
      retrievable: true,
      retrievalUrl,
      catalogOwner,
    };
  }

  async getCid(params: Record<string, unknown>): Promise<{ cid: string }> {
    if (!this._isConnected) {
      throw new Error('Synapse not connected');
    }

    const { filePath } = params as { filePath?: string };

    if (!filePath) {
      throw new Error('Missing required parameter: filePath');
    }

    // Check file exists
    try {
      await stat(filePath);
    } catch (error) {
      throw new Error(`Cannot read file: ${filePath} - ${error instanceof Error ? error.message : String(error)}`);
    }

    // Create CAR file to get the CID
    const createCarOptions: CreateCarOptions = await carCreateOptions(this._logger);

    try {
      if (await shouldPackSingleBlock(filePath)) {
        const { digest, size } = await hashFileSha256(filePath);
        const { rootCid } = buildSingleBlockCarPrefix(digest, size);
        return { cid: rootCid };
      }

      const carBuild = await this.buildCarSmart(filePath, createCarOptions);

      // Clean up the CAR file immediately (we just wanted the CID)
      await carBuild.dispose();

      return { cid: carBuild.rootCid };
    } catch (error) {
      const errorMessage = error instanceof Error ? error.message : String(error);
      throw new Error(`Failed to calculate CID: ${errorMessage}`);
    }
  }

  async download(
    params: Record<string, unknown>,
    onProgress?: DownloadProgressCallback
  ): Promise<SynapseDownloadResult> {
    if (!this._isConnected) {
      throw new Error('Synapse not connected');
    }

    const downloadParams = params as unknown as SynapseDownloadParams;
    let { cid, outputPath, pieceCid, catalogOwner } = downloadParams;
    const timeoutMs = Number(downloadParams.timeoutMs ?? DEFAULT_DOWNLOAD_TIMEOUT_MS);

    if (!cid) {
      throw new Error('Missing required parameter: cid');
    }
    if (!outputPath) {
      throw new Error('Missing required parameter: outputPath');
    }

    cid = cid.trim();
    const effectivePieceCid = (pieceCid ?? (isPieceCid(cid) ? cid : '')).trim();

    if (effectivePieceCid) {
      return this._downloadPieceFromFoc(
        effectivePieceCid,
        outputPath,
        timeoutMs,
        catalogOwner,
        onProgress
      );
    }

    if (!isValidCid(cid)) {
      throw new Error(`Invalid CID format: ${cid}`);
    }

    return this._downloadFromIpfsGateways(cid, outputPath, timeoutMs, onProgress);
  }

  private async _downloadPieceFromFoc(
    pieceCid: string,
    outputPath: string,
    timeoutMs: number,
    catalogOwner: string | undefined,
    onProgress?: DownloadProgressCallback
  ): Promise<SynapseDownloadResult> {
    const parsed = tryFrom(pieceCid);
    if (parsed == null) {
      throw new Error(`Invalid piece CID: ${pieceCid}`);
    }
    const expectedSize = Number(parsed.size);
    const synapse = await this._ensureSynapseInitialized();
    const retrievalUrl = await this._resolvePieceRetrievalUrl(synapse, pieceCid, catalogOwner);

    onProgress?.({ bytesDownloaded: 0, totalBytes: expectedSize, percentage: 0 });

    // synapse-core 0.11.0's downloadStream hashes every chunk against the
    // PieceCID and aborts as soon as the body exceeds the encoded size. The
    // stream only closes cleanly after the final chunk validates, so the file
    // is untrusted until streamReadableToFile returns.
    let stream: ReadableStream<Uint8Array>;
    try {
      stream = await downloadStream({
        url: retrievalUrl,
        expectedPieceCid: pieceCid,
        signal: AbortSignal.timeout(timeoutMs),
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      throw new Error(`FOC retrieval failed: ${message}`);
    }

    try {
      const bytesDownloaded = await streamReadableToFile(stream, outputPath, {
        timeoutMs,
        totalBytes: expectedSize,
        onProgress: ({ bytesDownloaded, totalBytes }) => {
          const percentage =
            totalBytes > 0 ? Math.round((bytesDownloaded / totalBytes) * 100) : 0;
          onProgress?.({ bytesDownloaded, totalBytes, percentage });
        },
      });

      onProgress?.({
        bytesDownloaded,
        totalBytes: bytesDownloaded,
        percentage: 100,
      });

      return {
        success: true,
        size: bytesDownloaded,
        cid: pieceCid,
        outputPath,
      };
    } catch (error) {
      // PieceCID validation errors surface when the stream ends, after some
      // or all bytes were written. Discard the untrusted file and rethrow.
      try {
        await unlink(outputPath);
      } catch {
        // Best effort: the validation error is the useful one.
      }
      throw error;
    }
  }

  private async _downloadFromIpfsGateways(
    cid: string,
    outputPath: string,
    timeoutMs: number,
    onProgress?: DownloadProgressCallback
  ): Promise<SynapseDownloadResult> {
    const gateways = [
      `https://ipfs.io/ipfs/${cid}`,
      `https://gateway.ipfs.io/ipfs/${cid}`,
      `https://dweb.link/ipfs/${cid}`,
    ];

    let lastError: Error | null = null;

    for (const gateway of gateways) {
      try {
        onProgress?.({ bytesDownloaded: 0, totalBytes: 0, percentage: 0 });

        const response = await fetch(gateway, {
          signal: AbortSignal.timeout(timeoutMs),
        });

        if (!response.ok) {
          throw new Error(`Gateway returned ${response.status}: ${response.statusText}`);
        }

        const bytesDownloaded = await streamHttpResponseToFile(response, outputPath, {
          timeoutMs,
          onProgress: ({ bytesDownloaded, totalBytes }) => {
            const percentage =
              totalBytes > 0 ? Math.round((bytesDownloaded / totalBytes) * 100) : 0;
            onProgress?.({ bytesDownloaded, totalBytes, percentage });
          },
        });

        onProgress?.({
          bytesDownloaded,
          totalBytes: bytesDownloaded,
          percentage: 100,
        });

        return {
          success: true,
          size: bytesDownloaded,
          cid,
          outputPath,
        };
      } catch (error) {
        lastError = error instanceof Error ? error : new Error(String(error));
        this._logger.warn(`Gateway failed: ${gateway}, error: ${lastError.message}`);
      }
    }

    throw new Error(`Failed to download from all gateways. Last error: ${lastError?.message}`);
  }

  async createCar(params: Record<string, unknown>): Promise<SynapseCreateCarResult> {
    const carParams = params as unknown as SynapseCreateCarParams;
    const { filePath, outputPath } = carParams;

    if (!filePath) {
      throw new Error('Missing required parameter: filePath');
    }

    // Check file exists
    let fileStat;
    try {
      fileStat = await stat(filePath);
    } catch (error) {
      throw new Error(`Cannot read file: ${filePath} - ${error instanceof Error ? error.message : String(error)}`);
    }

    // Create CAR file
    const createCarOptions: CreateCarOptions = await carCreateOptions(this._logger);

    try {
      const carBuild = await this.buildCarSmart(filePath, createCarOptions);
      const carBuildResult = { carPath: carBuild.carPath, rootCid: carBuild.rootCid };

      // If outputPath is specified, copy the CAR file there
      if (outputPath && outputPath !== carBuildResult.carPath) {
        await copyFile(carBuildResult.carPath, outputPath);
        const carSize = await carFileByteLength(outputPath);

        // Clean up the original CAR file
        await carBuild.dispose();

        return {
          carPath: outputPath,
          rootCid: carBuildResult.rootCid.toString(),
          size: carSize,
        };
      }

      return {
        carPath: carBuildResult.carPath,
        rootCid: carBuildResult.rootCid.toString(),
        size: fileStat.size,
      };
    } catch (error) {
      const errorMessage = error instanceof Error ? error.message : String(error);
      throw new Error(`Failed to create CAR file: ${errorMessage}`);
    }
  }
}

/**
 * Calculate the estimated cost for storing a file on Filecoin.
 */
export function estimateStorageCost(
  fileSizeBytes: number,
  durationDays: number = 365
): { estimatedCost: string; currency: string } {
  // This is a placeholder calculation
  // Real implementation would query current Filecoin storage prices
  const gbSize = fileSizeBytes / (1024 * 1024 * 1024);
  const costPerGbPerYear = 0.0001; // Placeholder price in FIL
  const cost = gbSize * costPerGbPerYear * (durationDays / 365);

  return {
    estimatedCost: cost.toFixed(8),
    currency: 'FIL',
  };
}

/**
 * Validate a CID format.
 */
export function isValidCid(cid: string): boolean {
  // Basic CID validation
  // CIDv0 starts with Qm (base58-encoded, 46 chars total)
  // CIDv1 starts with 'baf' (base32-encoded, typically 59+ chars)
  // - bafy = dag-pb codec (most common for files/directories)
  // - bafk = raw codec (for raw binary data)
  // - bafq = eth-account-snapshot
  // - etc.
  return /^(Qm[1-9A-HJ-NP-Za-km-z]{44}|baf[a-z2-7]{55,})$/.test(cid);
}

/**
 * Format bytes to human-readable string
 */
export function formatBytes(bytes: number): string {
  if (bytes === 0) return '0 B';
  const k = 1024;
  const sizes = ['B', 'KB', 'MB', 'GB', 'TB'];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  return parseFloat((bytes / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i];
}
