/**
 * CAR file streaming helpers for upload: stat before opening a ReadableStream
 * so readiness / payment checks use a definitive byte length.
 */

import { createReadStream } from 'node:fs';
import { open, stat, type FileHandle } from 'node:fs/promises';
import { Readable } from 'node:stream';

export async function carFileByteLength(carPath: string): Promise<number> {
  const st = await stat(carPath);
  return st.size;
}

export interface CarStreamHandle {
  close(): void;
}

export async function openCarReadableStream(carPath: string): Promise<{
  handle: CarStreamHandle;
  stream: ReadableStream<Uint8Array>;
}> {
  // Verify the file exists up front so missing paths reject immediately
  // (matching the previous Deno.open() behavior rather than deferring ENOENT
  // to the first stream read).
  await stat(carPath);
  const nodeStream = createReadStream(carPath);
  const stream = Readable.toWeb(nodeStream) as ReadableStream<Uint8Array>;
  return {
    handle: {
      close: () => {
        nodeStream.destroy();
      },
    },
    stream,
  };
}

export interface StreamToFileProgress {
  bytesDownloaded: number;
  totalBytes: number;
}

async function writeAllToHandle(file: FileHandle, bytes: Uint8Array): Promise<void> {
  let offset = 0;
  while (offset < bytes.byteLength) {
    const { bytesWritten } = await file.write(bytes, offset, bytes.byteLength - offset);
    if (bytesWritten <= 0) {
      throw new Error('Failed to write bytes to output file');
    }
    offset += bytesWritten;
  }
}

/**
 * Stream a byte stream to a file without buffering the full payload in RAM.
 *
 * `totalBytes` is optional: callers that know the exact payload size (for
 * example from a PieceCID) can pass it so progress percentages are accurate
 * even when the response has no Content-Length header.
 */
export async function streamReadableToFile(
  stream: ReadableStream<Uint8Array>,
  outputPath: string,
  options: {
    timeoutMs: number;
    totalBytes?: number;
    onProgress?: (progress: StreamToFileProgress) => void;
  }
): Promise<number> {
  const deadline = Date.now() + options.timeoutMs;

  const file = await open(outputPath, 'w');
  const reader = stream.getReader();
  let bytesDownloaded = 0;

  try {
    while (true) {
      if (Date.now() > deadline) {
        throw new Error(`Download timed out after ${options.timeoutMs}ms`);
      }

      const { done, value } = await readWithDeadline(reader, deadline, options.timeoutMs);
      if (done) {
        break;
      }

      await writeAllToHandle(file, value);
      bytesDownloaded += value.length;
      options.onProgress?.({ bytesDownloaded, totalBytes: options.totalBytes ?? 0 });
    }
  } catch (error) {
    // Unblock a stalled producer (and release the pending read) before the
    // caller sees the timeout/stream error.
    try {
      await reader.cancel();
    } catch {
      /* ignore */
    }
    throw error;
  } finally {
    try {
      reader.releaseLock();
    } catch {
      /* ignore */
    }
    await file.close().catch(() => {});
  }

  return bytesDownloaded;
}

/**
 * Read one chunk, rejecting if the absolute deadline passes while the read is
 * still pending. The per-read timer is cleared as soon as the chunk arrives.
 */
async function readWithDeadline(
  reader: ReadableStreamDefaultReader<Uint8Array>,
  deadline: number,
  timeoutMs: number
): Promise<ReadableStreamReadResult<Uint8Array>> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      reader.read(),
      new Promise<never>((_, reject) => {
        const remaining = deadline - Date.now();
        timer = setTimeout(
          () => reject(new Error(`Download timed out after ${timeoutMs}ms`)),
          Math.max(0, remaining)
        );
      }),
    ]);
  } finally {
    if (timer !== undefined) {
      clearTimeout(timer);
    }
  }
}

/**
 * Stream an HTTP response body to a file without buffering the full payload in RAM.
 */
export async function streamHttpResponseToFile(
  response: Response,
  outputPath: string,
  options: {
    timeoutMs: number;
    onProgress?: (progress: StreamToFileProgress) => void;
  }
): Promise<number> {
  if (!response.body) {
    throw new Error('Response has no body');
  }

  const contentLength = response.headers.get('content-length');
  const totalBytes = contentLength ? parseInt(contentLength, 10) : 0;

  return streamReadableToFile(response.body, outputPath, {
    ...options,
    totalBytes,
  });
}
