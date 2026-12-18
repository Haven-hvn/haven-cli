/**
 * Shared types for the Haven JS runtime services.
 */

// ============================================================================
// JSON-RPC Types
// ============================================================================

export interface JSONRPCRequest {
  jsonrpc: '2.0';
  method: string;
  params?: unknown[] | Record<string, unknown>;
  id?: string | number | null;
}

export interface JSONRPCResponse {
  jsonrpc: '2.0';
  result?: unknown;
  error?: JSONRPCError;
  id: string | number | null;
}

export interface JSONRPCError {
  code: number;
  message: string;
  data?: unknown;
}

// Standard JSON-RPC error codes
export const ErrorCodes = {
  PARSE_ERROR: -32700,
  INVALID_REQUEST: -32600,
  METHOD_NOT_FOUND: -32601,
  INVALID_PARAMS: -32602,
  INTERNAL_ERROR: -32603,
  // Custom error codes
  SERVER_ERROR: -32000,
  TIMEOUT_ERROR: -32001,
  RUNTIME_NOT_READY: -32002,
  SDK_ERROR: -32003,
  ENCRYPTION_ERROR: -32004,
  UPLOAD_ERROR: -32005,
  INSUFFICIENT_BALANCE: -32006, // Actor/wallet has insufficient funds for transaction
} as const;

// ============================================================================
// Synapse SDK Types
// ============================================================================

export interface SynapseConnectParams {
  apiKey?: string;
  endpoint?: string;
}

export interface SynapseConnectResult {
  connected: boolean;
  endpoint: string;
}

export interface SynapseUploadParams {
  filePath: string;
  metadata?: Record<string, string>;
  onProgress?: boolean; // If true, emit progress notifications
  /** Per-call explicit providers (reputation pick); overrides env pin. */
  providerIds?: Array<string | number>;
  /** Per-call target copies; overrides HAVEN_SYNAPSE_COPIES. */
  copies?: number;
  excludeProviderIds?: Array<string | number>;
}

export interface SynapseUploadCopy {
  providerId?: string;
  dataSetId?: string | number;
  pieceId?: string | number;
  role?: string;
  retrievalUrl?: string;
  serviceProvider?: string;
  /** True when the copy answered `Range: bytes=0-0` with a valid 206. */
  rangeCapable?: boolean;
}

export interface SynapseFailedAttempt {
  providerId?: string;
  role?: string;
  error?: string;
  /** Underlying commit error (synapse-sdk `failedAttempts[].cause`), serialized to text. Absent on SDKs that do not preserve it. */
  cause?: string;
  explicit?: boolean;
}

export interface SynapseUploadResult {
  cid: string;
  pieceCid: string;
  size: number;
  uploadedAt: string;
  dealId?: string;
  complete: boolean;
  copyCount: number;
  copies: SynapseUploadCopy[];
  /** Number of distinct storage providers holding the piece. */
  distinctProviderCount?: number;
  /** Copies verified to serve HTTP 206 ranges (multi-source capable). */
  rangeCapableCopyCount?: number;
  targetCopies?: number;
  committedCopies?: number;
  failedProviders?: string[];
  failedAttempts?: SynapseFailedAttempt[];
  /** Providers classified non-public (auth-gated) during this upload. */
  nonPublicProviders?: string[];
  dataSetId?: string;
  serviceProvider?: string;
  catalogOwner?: string;
}

export interface SynapseUploadProgress {
  bytesUploaded: number;
  totalBytes: number;
  percentage: number;
  /**
   * Optional stage marker for the current progress event. Forwarded to
   * Python so the UploadJob row can record which phase of the upload
   * pipeline produced the byte count (e.g. "uploading", "stored",
   * "pieces_added", "pieces_confirmed").
   */
  stage?: string;
}

export interface SynapseStatusParams {
  cid: string;
  pieceCid?: string;
  catalogOwner?: string;
}

export interface SynapseStatusResult {
  cid: string;
  status: 'pending' | 'active' | 'terminated' | 'unknown';
  retrievable?: boolean;
  retrievalUrl?: string;
  pieceCid?: string;
  dataSetId?: string;
  serviceProvider?: string;
  copyCount?: number;
  deals: SynapseDeal[];
}

export interface SynapseDeal {
  dealId: string;
  provider: string;
  status: string;
  startEpoch?: number;
  endEpoch?: number;
}

export interface SynapseDownloadParams {
  cid: string;
  outputPath: string;
  pieceCid?: string;
  catalogOwner?: string;
  timeoutMs?: number;
  onProgress?: boolean; // If true, emit progress notifications
}

export interface SynapseDownloadResult {
  success: boolean;
  size: number;
  cid: string;
  outputPath: string;
}

export interface SynapseDownloadProgress {
  bytesDownloaded: number;
  totalBytes: number;
  percentage: number;
}

export interface SynapseCreateCarParams {
  filePath: string;
  outputPath?: string;
}

export interface SynapseCreateCarResult {
  carPath: string;
  rootCid: string;
  size: number;
}

// ============================================================================
// Arkiv Types
// ============================================================================

export interface ArkivSyncParams {
  videoId: string;
  cid: string;
  metadata: ArkivMetadata;
}

export interface ArkivMetadata {
  title?: string;
  description?: string;
  duration?: number;
  phash?: string;
  encryptionKeyHash?: string;
  uploadTimestamp: string;
  sourcePlugin?: string;
  sourceId?: string;
}

export interface ArkivSyncResult {
  txHash: string;
  blockNumber?: number;
  recordId: string;
}

export interface ArkivVerifyParams {
  recordId: string;
}

export interface ArkivVerifyResult {
  verified: boolean;
  record?: ArkivRecord;
  error?: string;
}

export interface ArkivRecord {
  recordId: string;
  videoId: string;
  cid: string;
  metadata: ArkivMetadata;
  txHash: string;
  blockNumber: number;
  timestamp: string;
}

// ============================================================================
// Runtime Status Types
// ============================================================================

export interface RuntimeStatus {
  version: string;
  uptimeSeconds: number;
  synapseConnected: boolean;
  pendingRequests: number;
}

// ============================================================================
// Method Handler Type
// ============================================================================

export type MethodHandler<TParams = unknown, TResult = unknown> = (
  params: TParams
) => Promise<TResult>;

export interface MethodRegistry {
  [method: string]: MethodHandler;
}
