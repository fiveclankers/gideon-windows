#!/usr/bin/env node
/**
 * One-shot "Wake -> Send -> Die" WhatsApp Multi-Device document courier.
 *
 * Uses @whiskeysockets/baileys (pure JS/ESM, zero C/Go compiler required)
 * and exits immediately after completion so 0 MB RAM remains at rest.
 *
 * Stdout is strictly reserved for a single-line JSON result object.
 * Diagnostic/QR output goes to stderr.
 */
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import process from 'node:process';
import pino from 'pino';
import qrcodeTerminal from 'qrcode-terminal';
import {
  Browsers,
  DisconnectReason,
  fetchLatestBaileysVersion,
  makeWASocket,
  useMultiFileAuthState,
} from '@whiskeysockets/baileys';

const MAX_DOCUMENT_BYTES = 100 * 1024 * 1024; // 100 MB WhatsApp document ceiling
const DEFAULT_SEND_TIMEOUT_SEC = 35;
const DEFAULT_LOGIN_TIMEOUT_SEC = 120;
const DEFAULT_VERIFY_TIMEOUT_SEC = 15;
const PRE_SEND_SETTLE_MS = 200;
const BATCH_ITEM_SPACING_MS = 300;
const POST_ACTION_FLUSH_MS = 900;

const MIME_MAP = new Map([
  ['.pdf', 'application/pdf'],
  ['.png', 'image/png'],
  ['.jpg', 'image/jpeg'],
  ['.jpeg', 'image/jpeg'],
  ['.webp', 'image/webp'],
  ['.gif', 'image/gif'],
  ['.bmp', 'image/bmp'],
  ['.txt', 'text/plain'],
  ['.md', 'text/markdown'],
  ['.csv', 'text/csv'],
  ['.json', 'application/json'],
  ['.doc', 'application/msword'],
  ['.docx', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'],
  ['.xls', 'application/vnd.ms-excel'],
  ['.xlsx', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'],
  ['.ppt', 'application/vnd.ms-powerpoint'],
  ['.pptx', 'application/vnd.openxmlformats-officedocument.presentationml.presentation'],
  ['.zip', 'application/zip'],
  ['.mp3', 'audio/mpeg'],
  ['.mp4', 'video/mp4'],
]);

function emitJson(payload) {
  process.stdout.write(JSON.stringify(payload) + '\n');
}

function fail(code, message, extra = {}) {
  emitJson({
    ok: false,
    status: code,
    error: String(message || 'Unknown error'),
    ...extra,
  });
  process.exit(1);
}

function defaultSessionDir() {
  const envDir = (process.env.GIDEON_WA_SESSION_DIR || '').trim();
  if (envDir) return path.resolve(envDir);
  const localAppData =
    (process.env.LOCALAPPDATA || '').trim() ||
    path.join(os.homedir(), 'AppData', 'Local');
  return path.join(localAppData, 'gideon-win', 'whatsapp_session');
}

function parseArgs(argv) {
  const args = argv.slice(2);
  const command = args.length > 0 && !args[0].startsWith('-') ? args.shift() : '';
  const flags = { files: [], ids: [] };
  const pushFlag = (key, val) => {
    if (key === 'file') {
      flags.files.push(val);
      flags.file = flags.files[0];
    } else if (key === 'id') {
      flags.ids.push(val);
      flags.id = flags.ids[0];
    } else {
      flags[key] = val;
    }
  };
  for (let i = 0; i < args.length; i += 1) {
    const token = args[i];
    if (!token.startsWith('--')) {
      continue;
    }
    const eqIdx = token.indexOf('=');
    if (eqIdx !== -1) {
      const key = token.slice(2, eqIdx);
      const val = token.slice(eqIdx + 1);
      pushFlag(key, val);
      continue;
    }
    const key = token.slice(2);
    if (key === 'dry-run' || key === 'verify' || key === 'help') {
      flags[key] = true;
    } else if (i + 1 < args.length) {
      pushFlag(key, args[i + 1]);
      i += 1;
    } else {
      flags[key] = true;
    }
  }
  return { command, flags };
}

function maskJid(jid) {
  if (!jid || typeof jid !== 'string') return null;
  const local = jid.split('@')[0].split(':')[0];
  const digits = local.replace(/\D/g, '');
  if (digits.length <= 4) return '***';
  return `${'*'.repeat(Math.max(2, digits.length - 4))}${digits.slice(-4)}`;
}

function normalizeRecipientJid(rawTo) {
  const raw = String(rawTo || '').trim();
  if (!raw) {
    throw new Error('Missing --to phone number or JID.');
  }
  if (raw.includes('@')) {
    const [userPart, domainPart] = raw.split('@', 2);
    const domain = String(domainPart || '').toLowerCase();
    if (domain !== 's.whatsapp.net' && domain !== 'c.us') {
      throw new Error(`Unsupported JID domain '@${domain}'. Only 1:1 user JIDs are permitted.`);
    }
    const baseUser = userPart.split(':')[0];
    const digits = baseUser.replace(/\D/g, '');
    if (digits.length < 7 || digits.length > 15) {
      throw new Error('Recipient JID must contain 7 to 15 phone digits.');
    }
    return `${digits}@s.whatsapp.net`;
  }
  const digits = raw.replace(/\D/g, '');
  if (digits.length < 7 || digits.length > 15) {
    throw new Error('Recipient phone number must contain 7 to 15 digits (include country code).');
  }
  return `${digits}@s.whatsapp.net`;
}

function detectMimeType(filePath) {
  const ext = path.extname(filePath).toLowerCase();
  return MIME_MAP.get(ext) || 'application/octet-stream';
}

function sanitizeFileName(rawName) {
  const base = path.basename(String(rawName || '')).replace(/[\x00-\x1f\x7f]/g, '').trim();
  return base || 'document.bin';
}

function readLocalSessionStatus(sessionDir) {
  const credsPath = path.join(sessionDir, 'creds.json');
  if (!fs.existsSync(credsPath)) {
    return {
      linked: false,
      me: null,
      session_dir: sessionDir,
      reason: 'no_creds_file',
    };
  }
  try {
    const raw = fs.readFileSync(credsPath, 'utf8');
    const creds = JSON.parse(raw);
    const meId = creds?.me?.id || null;
    const registered = creds?.registered === true;
    const linked = Boolean(meId && (registered || Object.keys(creds).length > 3));
    return {
      linked,
      me: maskJid(meId),
      session_dir: sessionDir,
      reason: linked ? 'creds_present' : 'creds_unregistered',
    };
  } catch (err) {
    return {
      linked: false,
      me: null,
      session_dir: sessionDir,
      reason: `invalid_creds:${err?.message || 'parse_error'}`,
    };
  }
}

function createSilentLogger() {
  const level = (process.env.GIDEON_WA_LOG_LEVEL || 'silent').trim() || 'silent';
  return pino({ level }, pino.destination(2));
}

async function resolveWaVersion() {
  try {
    const res = await fetchLatestBaileysVersion();
    if (Array.isArray(res?.version) && res.version.length === 3) {
      return res.version;
    }
  } catch {
    // Fall back to Baileys bundled WA Web version if version fetch is offline/throttled
  }
  return undefined;
}

function closeSocketSafely(sock) {
  if (!sock) return;
  try {
    sock.ws?.close?.();
  } catch {
    // ignore
  }
  try {
    sock.end(undefined);
  } catch {
    // ignore
  }
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function handleStatus(sessionDir, flags) {
  const local = readLocalSessionStatus(sessionDir);
  if (!flags.verify) {
    emitJson({
      ok: true,
      linked: local.linked,
      session_dir: local.session_dir,
      me: local.me,
    });
    process.exit(0);
  }

  if (!local.linked) {
    emitJson({
      ok: true,
      linked: false,
      verified: false,
      session_dir: local.session_dir,
      me: null,
    });
    process.exit(0);
  }

  const timeoutSec = Number(flags.timeout || DEFAULT_VERIFY_TIMEOUT_SEC);
  const timeoutMs = (Number.isFinite(timeoutSec) && timeoutSec > 0 ? timeoutSec : DEFAULT_VERIFY_TIMEOUT_SEC) * 1000;
  const logger = createSilentLogger();
  const version = await resolveWaVersion();
  const { state, saveCreds } = await useMultiFileAuthState(sessionDir);

  let sock = null;
  try {
    const result = await new Promise((resolve, reject) => {
      let settled = false;
      const timer = setTimeout(() => {
        if (!settled) {
          settled = true;
          reject(new Error(`Verification timed out after ${Math.round(timeoutMs / 1000)}s.`));
        }
      }, timeoutMs);

      sock = makeWASocket({
        auth: state,
        version,
        logger,
        browser: Browsers.windows('Desktop'),
        syncFullHistory: false,
        markOnlineOnConnect: false,
        generateHighQualityLinkPreview: false,
      });

      sock.ev.on('creds.update', saveCreds);
      sock.ev.on('connection.update', (update) => {
        if (settled) return;
        const { connection, lastDisconnect } = update;
        if (connection === 'open') {
          settled = true;
          clearTimeout(timer);
          resolve({
            verified: true,
            me: maskJid(sock.user?.id || state.creds?.me?.id),
          });
        } else if (connection === 'close') {
          const statusCode = lastDisconnect?.error?.output?.statusCode;
          settled = true;
          clearTimeout(timer);
          if (statusCode === DisconnectReason.loggedOut) {
            resolve({ verified: false, loggedOut: true, me: null });
          } else {
            reject(new Error(lastDisconnect?.error?.message || `Connection closed (${statusCode || 'unknown'})`));
          }
        }
      });
    });

    await sleep(300);
    closeSocketSafely(sock);
    emitJson({
      ok: true,
      linked: !result.loggedOut,
      verified: Boolean(result.verified),
      session_dir: sessionDir,
      me: result.me ?? local.me,
    });
    process.exit(0);
  } catch (err) {
    closeSocketSafely(sock);
    fail('verify_failed', err?.message || String(err), {
      linked: local.linked,
      verified: false,
      session_dir: sessionDir,
    });
  }
}

async function handleLogin(sessionDir, flags) {
  fs.mkdirSync(sessionDir, { recursive: true });
  const timeoutSec = Number(flags.timeout || DEFAULT_LOGIN_TIMEOUT_SEC);
  const timeoutMs = (Number.isFinite(timeoutSec) && timeoutSec > 0 ? timeoutSec : DEFAULT_LOGIN_TIMEOUT_SEC) * 1000;
  const logger = createSilentLogger();
  const version = await resolveWaVersion();

  const startedAt = Date.now();
  let activeSock = null;
  let credsUpdatedAt = 0;

  const deadlineTimer = setTimeout(() => {
    closeSocketSafely(activeSock);
    fail('login_timeout', `QR login timed out after ${Math.round(timeoutMs / 1000)}s.`, {
      session_dir: sessionDir,
    });
  }, timeoutMs);

  async function connectAttempt(attempt = 1) {
    const { state, saveCreds } = await useMultiFileAuthState(sessionDir);

    return new Promise((resolve, reject) => {
      let settled = false;
      const sock = makeWASocket({
        auth: state,
        version,
        logger,
        browser: Browsers.windows('Desktop'),
        syncFullHistory: false,
        markOnlineOnConnect: false,
        generateHighQualityLinkPreview: false,
      });
      activeSock = sock;

      sock.ev.on('creds.update', async () => {
        credsUpdatedAt = Date.now();
        try {
          await saveCreds();
        } catch {
          // ignore
        }
      });

      sock.ev.on('connection.update', async (update) => {
        if (settled) return;
        const { connection, lastDisconnect, qr } = update;
        if (qr) {
          process.stderr.write('\n=== GIDEON WhatsApp Link QR Code ===\n');
          process.stderr.write('Open WhatsApp on your phone -> Settings -> Linked Devices -> Link a Device\n\n');
          qrcodeTerminal.generate(qr, { small: true }, (asciiQr) => {
            process.stderr.write(asciiQr + '\n');
          });
        }

        if (connection === 'open') {
          settled = true;
          // Allow initial creds.update & device keys to flush cleanly to disk
          await sleep(POST_ACTION_FLUSH_MS);
          if (Date.now() - credsUpdatedAt < 300) {
            await sleep(500);
          }
          const meJid = sock.user?.id || state.creds?.me?.id || null;
          closeSocketSafely(sock);
          resolve({ me: maskJid(meJid) });
          return;
        }

        if (connection === 'close') {
          settled = true;
          const statusCode = lastDisconnect?.error?.output?.statusCode;
          closeSocketSafely(sock);

          if (statusCode === DisconnectReason.loggedOut) {
            reject(new Error('WhatsApp rejected login (loggedOut / 401). Clear session dir and retry.'));
            return;
          }
          // WhatsApp Multi-Device routinely closes with 515 (restartRequired) right after QR scan
          const canRetry =
            (statusCode === DisconnectReason.restartRequired || statusCode === 515) &&
            attempt < 4 &&
            Date.now() - startedAt < timeoutMs - 2000;
          if (canRetry) {
            process.stderr.write('[wa_courier] QR paired; completing Multi-Device handshake...\n');
            resolve({ retry: true, nextAttempt: attempt + 1 });
            return;
          }
          reject(
            new Error(
              lastDisconnect?.error?.message ||
                `Connection closed before pairing completed (code=${statusCode ?? 'unknown'}).`
            )
          );
        }
      });
    });
  }

  try {
    let attempt = 1;
    while (true) {
      const outcome = await connectAttempt(attempt);
      if (outcome.retry) {
        attempt = outcome.nextAttempt;
        continue;
      }
      clearTimeout(deadlineTimer);
      emitJson({
        ok: true,
        status: 'linked',
        me: outcome.me,
        session_dir: sessionDir,
      });
      process.exit(0);
    }
  } catch (err) {
    clearTimeout(deadlineTimer);
    closeSocketSafely(activeSock);
    fail('login_failed', err?.message || String(err), { session_dir: sessionDir });
  }
}

async function executeOnOpenSocket(sessionDir, timeoutMs, actionLabel, onOpen) {
  const logger = createSilentLogger();
  const version = await resolveWaVersion();
  const { state, saveCreds } = await useMultiFileAuthState(sessionDir);

  let sock = null;
  let timer = null;

  try {
    return await new Promise((resolve, reject) => {
      let settled = false;
      let actionStarted = false;

      timer = setTimeout(() => {
        if (!settled) {
          settled = true;
          reject(new Error(`WhatsApp ${actionLabel} timed out after ${Math.round(timeoutMs / 1000)}s.`));
        }
      }, timeoutMs);

      sock = makeWASocket({
        auth: state,
        version,
        logger,
        browser: Browsers.windows('Desktop'),
        syncFullHistory: false,
        markOnlineOnConnect: false,
        generateHighQualityLinkPreview: false,
      });

      sock.ev.on('creds.update', async () => {
        try {
          await saveCreds();
        } catch {
          // ignore
        }
      });

      sock.ev.on('connection.update', async (update) => {
        if (settled) return;
        const { connection, lastDisconnect } = update;

        if (connection === 'open' && !actionStarted) {
          actionStarted = true;
          try {
            const result = await onOpen(sock);
            if (!settled) {
              settled = true;
              clearTimeout(timer);
              resolve(result);
            }
          } catch (err) {
            if (!settled) {
              settled = true;
              clearTimeout(timer);
              reject(err);
            }
          }
          return;
        }

        if (connection === 'close') {
          if (!settled) {
            settled = true;
            clearTimeout(timer);
            const statusCode = lastDisconnect?.error?.output?.statusCode;
            if (statusCode === DisconnectReason.loggedOut) {
              reject(new Error('WhatsApp session logged out (401). Please re-link via login.'));
            } else {
              reject(
                new Error(
                  lastDisconnect?.error?.message ||
                    `WhatsApp connection closed before ${actionLabel} completed (code=${statusCode ?? 'unknown'}).`
                )
              );
            }
          }
        }
      });
    });
  } finally {
    if (timer) clearTimeout(timer);
    closeSocketSafely(sock);
  }
}

async function handleSend(sessionDir, flags) {
  let jid;
  try {
    jid = normalizeRecipientJid(flags.to);
  } catch (err) {
    fail('invalid_recipient', err.message);
  }

  const rawFiles = Array.isArray(flags.files) && flags.files.length > 0
    ? flags.files
    : (flags.file && flags.file !== true ? [flags.file] : []);

  if (rawFiles.length === 0) {
    fail('invalid_file', 'Missing --file path.');
  }

  const items = [];
  let totalSizeBytes = 0;
  for (let i = 0; i < rawFiles.length; i += 1) {
    const rawFile = String(rawFiles[i] || '').trim();
    if (!rawFile) {
      fail('invalid_file', 'Empty --file path.');
    }
    const resolvedFile = path.resolve(rawFile);
    if (!fs.existsSync(resolvedFile)) {
      fail('file_not_found', `File does not exist: ${resolvedFile}`);
    }
    let stat;
    try {
      stat = fs.statSync(resolvedFile);
    } catch (err) {
      fail('invalid_file', `Cannot stat file: ${err?.message || err}`);
    }
    if (!stat.isFile()) {
      fail('invalid_file', `Path is not a regular file: ${resolvedFile}`);
    }
    if (stat.size <= 0) {
      fail('invalid_file', `File is empty (0 bytes): ${resolvedFile}`);
    }
    if (stat.size > MAX_DOCUMENT_BYTES) {
      fail('file_too_large', `File exceeds 100 MB WhatsApp document limit (${stat.size} bytes).`);
    }
    const mimetype = detectMimeType(resolvedFile);
    const customName = rawFiles.length === 1 ? flags.filename : undefined;
    const filename = sanitizeFileName(customName || path.basename(resolvedFile));
    totalSizeBytes += stat.size;
    items.push({
      file: resolvedFile,
      filename,
      mimetype,
      size_bytes: stat.size,
    });
  }

  const caption = flags.caption !== undefined && flags.caption !== true ? String(flags.caption) : '';
  const local = readLocalSessionStatus(sessionDir);

  if (flags['dry-run']) {
    emitJson({
      ok: true,
      dry_run: true,
      linked: local.linked,
      to: jid,
      count: items.length,
      file: items[0].file,
      filename: items[0].filename,
      mimetype: items[0].mimetype,
      size_bytes: totalSizeBytes,
      files: items,
      caption,
      session_dir: sessionDir,
    });
    process.exit(0);
  }

  if (!local.linked) {
    fail('not_linked', 'WhatsApp session is not linked. Run login first.', {
      session_dir: sessionDir,
    });
  }

  const defaultTimeout = DEFAULT_SEND_TIMEOUT_SEC + Math.max(0, items.length - 1) * 15;
  const timeoutSec = Number(flags.timeout || defaultTimeout);
  const timeoutMs = (Number.isFinite(timeoutSec) && timeoutSec > 0 ? timeoutSec : defaultTimeout) * 1000;

  try {
    const results = await executeOnOpenSocket(sessionDir, timeoutMs, 'send', async (sock) => {
      await sleep(PRE_SEND_SETTLE_MS);
      const sentResults = [];
      for (let i = 0; i < items.length; i += 1) {
        if (i > 0) {
          await sleep(BATCH_ITEM_SPACING_MS);
        }
        const item = items[i];
        const fileBuffer = fs.readFileSync(item.file);
        const content = {
          document: fileBuffer,
          mimetype: item.mimetype,
          fileName: item.filename,
        };
        if (i === 0 && caption.trim()) {
          content.caption = caption.trim();
        }
        const ack = await sock.sendMessage(jid, content);
        sentResults.push({
          file: item.file,
          filename: item.filename,
          mimetype: item.mimetype,
          size_bytes: item.size_bytes,
          message_id: ack?.key?.id || null,
        });
      }
      await sleep(POST_ACTION_FLUSH_MS);
      return sentResults;
    });

    emitJson({
      ok: true,
      status: 'sent',
      count: results.length,
      message_id: results[0]?.message_id || null,
      message_ids: results.map((r) => r.message_id).filter(Boolean),
      to: jid,
      filename: results[0]?.filename || null,
      mimetype: results[0]?.mimetype || null,
      size_bytes: totalSizeBytes,
      results,
    });
    process.exit(0);
  } catch (err) {
    fail('send_failed', err?.message || String(err), {
      to: jid,
      filename: items[0]?.filename,
      count: items.length,
    });
  }
}

async function handleDelete(sessionDir, flags) {
  let jid;
  try {
    jid = normalizeRecipientJid(flags.to);
  } catch (err) {
    fail('invalid_recipient', err.message);
  }

  const rawIds = Array.isArray(flags.ids) && flags.ids.length > 0
    ? flags.ids
    : (flags.id && flags.id !== true ? [flags.id] : []);
  const ids = rawIds.map((v) => String(v || '').trim()).filter(Boolean);
  if (ids.length === 0) {
    fail('invalid_message_id', 'Missing --id message ID.');
  }

  const local = readLocalSessionStatus(sessionDir);
  if (flags['dry-run']) {
    emitJson({
      ok: true,
      dry_run: true,
      linked: local.linked,
      to: jid,
      count: ids.length,
      message_id: ids[0],
      message_ids: ids,
      session_dir: sessionDir,
    });
    process.exit(0);
  }

  if (!local.linked) {
    fail('not_linked', 'WhatsApp session is not linked. Run login first.', {
      session_dir: sessionDir,
    });
  }

  const defaultTimeout = DEFAULT_SEND_TIMEOUT_SEC + Math.max(0, ids.length - 1) * 10;
  const timeoutSec = Number(flags.timeout || defaultTimeout);
  const timeoutMs = (Number.isFinite(timeoutSec) && timeoutSec > 0 ? timeoutSec : defaultTimeout) * 1000;

  try {
    await executeOnOpenSocket(sessionDir, timeoutMs, 'delete', async (sock) => {
      await sleep(PRE_SEND_SETTLE_MS);
      for (let i = 0; i < ids.length; i += 1) {
        if (i > 0) {
          await sleep(BATCH_ITEM_SPACING_MS);
        }
        await sock.sendMessage(jid, {
          delete: {
            remoteJid: jid,
            fromMe: true,
            id: ids[i],
          },
        });
      }
      await sleep(POST_ACTION_FLUSH_MS);
    });

    emitJson({
      ok: true,
      status: 'deleted',
      count: ids.length,
      to: jid,
      message_id: ids[0],
      message_ids: ids,
    });
    process.exit(0);
  } catch (err) {
    fail('delete_failed', err?.message || String(err), {
      to: jid,
      message_id: ids[0],
      message_ids: ids,
    });
  }
}

async function main() {
  const { command, flags } = parseArgs(process.argv);
  if (!command || flags.help || command === 'help') {
    emitJson({
      ok: false,
      status: 'usage',
      error: 'Usage: node wa_send.mjs <login|status|send|delete> [--session-dir <dir>] [--to <phone_or_jid> (--file <path> ... | --id <message_id> ...) [--caption <text>] [--dry-run]] [--verify]',
    });
    process.exit(command === 'help' || flags.help ? 0 : 1);
  }

  const sessionDir = flags['session-dir']
    ? path.resolve(String(flags['session-dir']))
    : defaultSessionDir();

  if (command === 'status') {
    await handleStatus(sessionDir, flags);
  } else if (command === 'login') {
    await handleLogin(sessionDir, flags);
  } else if (command === 'send') {
    await handleSend(sessionDir, flags);
  } else if (command === 'delete') {
    await handleDelete(sessionDir, flags);
  } else {
    fail('unknown_command', `Unknown command '${command}'. Expected login, status, send, or delete.`);
  }
}

main().catch((err) => {
  fail('fatal', err?.message || String(err));
});
