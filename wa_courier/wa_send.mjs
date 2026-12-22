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
  downloadMediaMessage,
  extractMessageContent,
  fetchLatestBaileysVersion,
  jidNormalizedUser,
  makeWASocket,
  useMultiFileAuthState,
} from '@whiskeysockets/baileys';

const MAX_DOCUMENT_BYTES = 100 * 1024 * 1024; // 100 MB WhatsApp document ceiling
const DEFAULT_SEND_TIMEOUT_SEC = 35;
const DEFAULT_LOGIN_TIMEOUT_SEC = 120;
const DEFAULT_VERIFY_TIMEOUT_SEC = 15;
const DEFAULT_INBOX_SYNC_MS = 2500;
const DEFAULT_INBOX_TIMEOUT_SEC = 25;
const DEFAULT_PULL_TIMEOUT_SEC = 45;
const MAX_CACHED_MESSAGES = 200;
const MAX_CACHED_DOCS = 100;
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

function defaultCachePath(sessionDir, flags = {}) {
  if (flags['cache-path']) return path.resolve(String(flags['cache-path']));
  const envPath = (process.env.GIDEON_WA_CACHE_PATH || '').trim();
  if (envPath) return path.resolve(envPath);
  return path.join(path.dirname(sessionDir), 'whatsapp_cache.json');
}

function parseArgs(argv) {
  const args = argv.slice(2);
  const command = args.length > 0 && !args[0].startsWith('-') ? args.shift() : '';
  const flags = { files: [], ids: [] };
  const boolFlags = new Set(['dry-run', 'verify', 'help', 'no-sync', 'docs-only', 'latest', 'include-groups']);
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
    if (boolFlags.has(key)) {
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
  const hasPlus = raw.startsWith('+');
  const has00 = raw.startsWith('00');
  let digits = (has00 && !hasPlus ? raw.slice(2) : raw).replace(/\D/g, '');
  if (!hasPlus && !has00) {
    if (digits.length === 10 && /^[6-9]/.test(digits)) {
      digits = `91${digits}`;
    } else if (digits.length === 11 && /^0[6-9]/.test(digits)) {
      digits = `91${digits.slice(1)}`;
    }
  }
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

function toLongNum(val) {
  if (val === null || val === undefined) return 0;
  if (typeof val === 'number') return Number.isFinite(val) ? val : 0;
  if (typeof val === 'string') {
    const n = Number(val);
    return Number.isFinite(n) ? n : 0;
  }
  if (typeof val === 'object') {
    if (typeof val.toNumber === 'function') {
      try {
        const n = val.toNumber();
        return Number.isFinite(n) ? n : 0;
      } catch {
        // ignore
      }
    }
    if ('low' in val) {
      const low = Number(val.low) >>> 0;
      const high = Number(val.high) || 0;
      return high * 4294967296 + low;
    }
  }
  return 0;
}

function toEpochSec(rawTs) {
  let val = toLongNum(rawTs);
  if (val <= 0) return 0;
  if (val > 1e14) val = Math.floor(val / 1e6);
  else if (val > 1e11) val = Math.floor(val / 1e3);
  return Math.floor(val);
}

function normalizeAnyJid(rawJid) {
  const s = String(rawJid || '').trim();
  if (!s) return '';
  try {
    return jidNormalizedUser(s);
  } catch {
    const atIdx = s.indexOf('@');
    if (atIdx === -1) return s;
    const user = s.slice(0, atIdx).split(':')[0];
    const domain = s.slice(atIdx + 1).toLowerCase();
    return `${user}@${domain}`;
  }
}

function isGroupJid(jid) {
  return String(jid || '').trim().toLowerCase().endsWith('@g.us');
}

function isDirectChatJid(jid) {
  const lower = String(jid || '').trim().toLowerCase();
  return lower.endsWith('@s.whatsapp.net') || lower.endsWith('@lid') || lower.endsWith('@c.us');
}

function extFromImageMime(mimetype) {
  const mt = String(mimetype || '').split(';')[0].trim().toLowerCase();
  if (mt === 'image/png') return '.png';
  if (mt === 'image/webp') return '.webp';
  if (mt === 'image/gif') return '.gif';
  if (mt === 'image/bmp') return '.bmp';
  return '.jpg';
}

function formatIstStamp(epochSec) {
  const baseSec = epochSec > 0 ? epochSec : Math.floor(Date.now() / 1000);
  const istMs = (baseSec + 19800) * 1000;
  const d = new Date(istMs);
  const pad = (n) => String(n).padStart(2, '0');
  const y = d.getUTCFullYear();
  const m = pad(d.getUTCMonth() + 1);
  const day = pad(d.getUTCDate());
  const hh = pad(d.getUTCHours());
  const mm = pad(d.getUTCMinutes());
  const ss = pad(d.getUTCSeconds());
  return `${y}${m}${day}_${hh}${mm}${ss}`;
}

function computeCacheStats(messages, cache = {}) {
  const valid = Array.isArray(messages) ? messages : [];
  const timestamps = valid.map((m) => Number(m?.timestamp || 0)).filter((t) => t > 0);
  const oldestMsgTs = timestamps.length > 0 ? Math.min(...timestamps) : 0;
  const newestMsgTs = timestamps.length > 0 ? Math.max(...timestamps) : 0;
  const totalMessages = valid.length;
  const totalDocs = valid.filter((m) => Boolean(m?.hasDocument)).length;
  return {
    last_sync_ts: Number(cache.last_sync_ts || 0),
    history_sync_received: Boolean(cache.history_sync_received),
    oldest_msg_ts: oldestMsgTs,
    newest_msg_ts: newestMsgTs,
    total_messages: totalMessages,
    total_docs: totalDocs,
  };
}

function loadWaCache(cachePath) {
  const empty = {
    version: 1,
    updated_at: 0,
    last_sync_ts: 0,
    history_sync_received: false,
    oldest_msg_ts: 0,
    newest_msg_ts: 0,
    total_messages: 0,
    total_docs: 0,
    contacts: {},
    messages: [],
  };
  if (!cachePath || !fs.existsSync(cachePath)) return empty;
  try {
    const raw = fs.readFileSync(cachePath, 'utf8');
    if (!raw.trim()) return empty;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return empty;
    const messages = Array.isArray(parsed.messages)
      ? parsed.messages.filter((m) => m && typeof m === 'object')
      : [];
    const stats = computeCacheStats(messages, parsed);
    return {
      version: 1,
      updated_at: Number(parsed.updated_at || 0),
      last_sync_ts: stats.last_sync_ts,
      history_sync_received: stats.history_sync_received,
      oldest_msg_ts: Number(parsed.oldest_msg_ts || stats.oldest_msg_ts || 0),
      newest_msg_ts: Number(parsed.newest_msg_ts || stats.newest_msg_ts || 0),
      total_messages: parsed.total_messages !== undefined ? Number(parsed.total_messages) : stats.total_messages,
      total_docs: parsed.total_docs !== undefined ? Number(parsed.total_docs) : stats.total_docs,
      contacts: parsed.contacts && typeof parsed.contacts === 'object' ? { ...parsed.contacts } : {},
      messages,
    };
  } catch {
    return empty;
  }
}

function saveWaCache(cachePath, cache) {
  if (!cachePath) return;
  fs.mkdirSync(path.dirname(cachePath), { recursive: true });
  const docs = [];
  const others = [];
  const dedup = new Map();
  for (const m of cache.messages || []) {
    if (!m || !m.id || !m.remoteJid) continue;
    const key = `${m.remoteJid}::${m.id}`;
    const prev = dedup.get(key);
    if (!prev || Number(m.timestamp || 0) >= Number(prev.timestamp || 0)) {
      dedup.set(key, {
        ...prev,
        ...m,
        rawMessage: m.rawMessage || prev?.rawMessage || null,
      });
    }
  }
  const sorted = Array.from(dedup.values()).sort((a, b) => Number(b.timestamp || 0) - Number(a.timestamp || 0));
  for (const item of sorted) {
    if (item.hasDocument) {
      if (docs.length < MAX_CACHED_DOCS) docs.push(item);
    } else if (others.length < MAX_CACHED_MESSAGES) {
      others.push(item);
    }
  }
  const merged = [...docs, ...others].sort((a, b) => Number(b.timestamp || 0) - Number(a.timestamp || 0));
  const stats = computeCacheStats(merged, cache);
  const payload = {
    version: 1,
    updated_at: Math.floor(Date.now() / 1000),
    last_sync_ts: stats.last_sync_ts,
    history_sync_received: stats.history_sync_received,
    oldest_msg_ts: stats.oldest_msg_ts,
    newest_msg_ts: stats.newest_msg_ts,
    total_messages: stats.total_messages,
    total_docs: stats.total_docs,
    contacts: cache.contacts || {},
    messages: merged,
  };
  cache.oldest_msg_ts = stats.oldest_msg_ts;
  cache.newest_msg_ts = stats.newest_msg_ts;
  cache.total_messages = stats.total_messages;
  cache.total_docs = stats.total_docs;
  const tmpPath = path.join(
    path.dirname(cachePath),
    `.${path.basename(cachePath)}.${process.pid}.${Date.now()}.tmp`
  );
  try {
    fs.writeFileSync(tmpPath, JSON.stringify(payload), 'utf8');
    fs.renameSync(tmpPath, cachePath);
  } finally {
    if (fs.existsSync(tmpPath)) {
      try {
        fs.unlinkSync(tmpPath);
      } catch {
        // ignore
      }
    }
  }
}

function buildCoverage(cache, { synced = false } = {}) {
  const nowSec = Math.floor(Date.now() / 1000);
  const messages = Array.isArray(cache?.messages) ? cache.messages : [];
  const stats = computeCacheStats(messages, cache);
  const refTs = stats.last_sync_ts > 0 ? stats.last_sync_ts : Number(cache?.updated_at || 0);
  const cacheAgeS = refTs > 0 ? Math.max(0, nowSec - refTs) : null;
  return {
    synced: Boolean(synced),
    last_sync_ts: stats.last_sync_ts,
    cache_age_s: cacheAgeS,
    history_received: stats.history_sync_received,
    total_cached: stats.total_messages,
    total_docs: stats.total_docs,
    oldest_msg_ts: stats.oldest_msg_ts,
    newest_msg_ts: stats.newest_msg_ts,
    coverage_complete: false,
  };
}

function buildSummaryHint(coverage, { matchedCount = 0, isPull = false } = {}) {
  if (matchedCount > 0) return null;
  if (Number(coverage?.total_cached || 0) === 0) {
    return 'No WhatsApp messages are cached locally yet — newly arriving messages will appear here.';
  }
  if (isPull) {
    return 'No matching attachment was found in the WhatsApp history cached locally here (older messages may not be synced yet).';
  }
  return 'No matching WhatsApp messages were found in the local cache (which holds bounded recent messages and may not include older history).';
}

function recordContactToCache(cache, contact) {
  if (!contact || typeof contact !== 'object') return;
  const rawId = contact.id || contact.jid || '';
  const jid = normalizeAnyJid(rawId);
  const altJid = contact.lid ? normalizeAnyJid(contact.lid) : (contact.pn ? normalizeAnyJid(contact.pn) : '');
  const displayName = String(contact.notify || contact.name || contact.verifiedName || contact.subject || '').trim();
  if (!displayName) return;
  if (jid) cache.contacts[jid] = displayName;
  if (altJid) cache.contacts[altJid] = displayName;
}

function extractMessageRecord(waMsg, contactsMap = {}) {
  if (!waMsg || typeof waMsg !== 'object' || !waMsg.key) return null;
  const rawRemote = String(waMsg.key.remoteJid || '').trim();
  if (!rawRemote || rawRemote === 'status@broadcast') return null;
  const remoteJid = normalizeAnyJid(waMsg.key.remoteJidAlt || rawRemote);
  const remoteJidAlt = waMsg.key.remoteJidAlt ? normalizeAnyJid(rawRemote) : null;
  const participant = waMsg.key.participantAlt || waMsg.key.participant
    ? normalizeAnyJid(waMsg.key.participantAlt || waMsg.key.participant)
    : null;
  const id = String(waMsg.key.id || '').trim();
  if (!id || !remoteJid) return null;

  const rawContent = waMsg.message;
  if (!rawContent || typeof rawContent !== 'object') return null;
  const content = extractMessageContent(rawContent) || rawContent;

  const docMsg =
    content?.documentMessage ||
    rawContent?.documentWithCaptionMessage?.message?.documentMessage ||
    rawContent?.documentMessage ||
    null;

  const hasDocument = Boolean(docMsg);
  const imgMsg = content?.imageMessage || rawContent?.imageMessage || null;
  const vidMsg = content?.videoMessage || null;
  const audMsg = content?.audioMessage || null;

  let mediaType = null;
  if (hasDocument) mediaType = 'document';
  else if (imgMsg) mediaType = 'image';
  else if (vidMsg) mediaType = 'video';
  else if (audMsg) mediaType = 'audio';

  const text = String(
    content?.conversation ||
      content?.extendedTextMessage?.text ||
      docMsg?.caption ||
      imgMsg?.caption ||
      vidMsg?.caption ||
      ''
  ).trim();

  if (!hasDocument && !text && !mediaType) {
    // Ignore protocol / reaction / key-sync stubs with no user-facing content
    return null;
  }

  const fromMe = Boolean(waMsg.key.fromMe);
  const pushName = String(waMsg.pushName || '').trim();
  const lookupName =
    contactsMap[remoteJid] ||
    (remoteJidAlt ? contactsMap[remoteJidAlt] : '') ||
    (participant ? contactsMap[participant] : '') ||
    '';
  const senderName = fromMe
    ? 'Me'
    : (lookupName || pushName || maskJid(remoteJid) || remoteJid);

  const timestamp = toEpochSec(waMsg.messageTimestamp);
  let fileName = null;
  let mimetype = null;
  let fileLength = 0;
  if (docMsg) {
    fileName = sanitizeFileName(docMsg.fileName || docMsg.title || 'document.bin');
    mimetype = String(docMsg.mimetype || 'application/octet-stream');
    fileLength = toLongNum(docMsg.fileLength);
  } else if (imgMsg) {
    mimetype = String(imgMsg.mimetype || 'image/jpeg');
    fileLength = toLongNum(imgMsg.fileLength);
    const rawImgName = imgMsg.fileName || imgMsg.title || '';
    fileName = rawImgName
      ? sanitizeFileName(rawImgName)
      : `wa_photo_${formatIstStamp(timestamp)}${extFromImageMime(mimetype)}`;
  }

  const groupChat = isGroupJid(rawRemote) || isGroupJid(remoteJid);
  return {
    id,
    remoteJid,
    remoteJidAlt,
    participant,
    isGroup: groupChat,
    chatType: groupChat ? 'group' : 'direct',
    fromMe,
    senderName,
    pushName,
    timestamp,
    text,
    hasDocument,
    mediaType,
    fileName,
    mimetype,
    fileLength,
    rawMessage: (hasDocument || Boolean(imgMsg)) ? waMsg : null,
  };
}

function attachCacheSyncListeners(sock, cache) {
  let dirty = false;
  const ingestMessages = (msgList) => {
    if (!Array.isArray(msgList)) return;
    for (const msg of msgList) {
      const rec = extractMessageRecord(msg, cache.contacts);
      if (rec) {
        cache.messages.push(rec);
        dirty = true;
      }
    }
  };

  sock.ev.on('contacts.upsert', (contacts) => {
    if (!Array.isArray(contacts)) return;
    for (const c of contacts) {
      recordContactToCache(cache, c);
      dirty = true;
    }
  });
  sock.ev.on('contacts.set', ({ contacts }) => {
    if (!Array.isArray(contacts)) return;
    for (const c of contacts) {
      recordContactToCache(cache, c);
      dirty = true;
    }
  });
  sock.ev.on('chats.upsert', (chats) => {
    if (!Array.isArray(chats)) return;
    for (const ch of chats) {
      recordContactToCache(cache, ch);
      dirty = true;
    }
  });
  sock.ev.on('chats.set', ({ chats }) => {
    if (!Array.isArray(chats)) return;
    for (const ch of chats) {
      recordContactToCache(cache, ch);
      dirty = true;
    }
  });
  sock.ev.on('messaging-history.set', (payload) => {
    if (!payload || typeof payload !== 'object') return;
    cache.history_sync_received = true;
    if (Array.isArray(payload.contacts)) {
      for (const c of payload.contacts) recordContactToCache(cache, c);
    }
    if (Array.isArray(payload.chats)) {
      for (const ch of payload.chats) recordContactToCache(cache, ch);
    }
    ingestMessages(payload.messages);
    dirty = true;
  });
  sock.ev.on('messages.upsert', (payload) => {
    if (!payload || typeof payload !== 'object') return;
    ingestMessages(payload.messages);
  });

  return () => dirty;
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

async function executeOnOpenSocket(sessionDir, timeoutMs, actionLabel, onOpen, cacheContext = null) {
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

      if (cacheContext && cacheContext.cache) {
        cacheContext.isDirty = attachCacheSyncListeners(sock, cacheContext.cache);
      }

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
            const result = await onOpen(sock, logger);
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
    if (cacheContext && cacheContext.cache && cacheContext.cachePath && cacheContext.isDirty?.()) {
      try {
        saveWaCache(cacheContext.cachePath, cacheContext.cache);
      } catch {
        // ignore cache flush errors on exit
      }
    }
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

  const cachePath = defaultCachePath(sessionDir, flags);
  const cacheContext = { cachePath, cache: loadWaCache(cachePath), isDirty: null };
  const sentResults = [];
  const failedResults = [];

  try {
    await executeOnOpenSocket(sessionDir, timeoutMs, 'send', async (sock) => {
      await sleep(PRE_SEND_SETTLE_MS);
      for (let i = 0; i < items.length; i += 1) {
        if (i > 0) {
          await sleep(BATCH_ITEM_SPACING_MS);
        }
        const item = items[i];
        try {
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
          if (ack) {
            const rec = extractMessageRecord(ack, cacheContext.cache.contacts);
            if (rec) {
              cacheContext.cache.messages.push(rec);
              try {
                saveWaCache(cachePath, cacheContext.cache);
              } catch {
                // ignore
              }
            }
          }
          sentResults.push({
            file: item.file,
            filename: item.filename,
            mimetype: item.mimetype,
            size_bytes: item.size_bytes,
            message_id: ack?.key?.id || null,
          });
        } catch (itemErr) {
          const errMsg = String(itemErr?.message || itemErr || 'Send failed');
          failedResults.push({
            file: item.file,
            filename: item.filename,
            mimetype: item.mimetype,
            size_bytes: item.size_bytes,
            error: errMsg,
          });
          for (let j = i + 1; j < items.length; j += 1) {
            const rem = items[j];
            failedResults.push({
              file: rem.file,
              filename: rem.filename,
              mimetype: rem.mimetype,
              size_bytes: rem.size_bytes,
              error: `Skipped after earlier failure: ${errMsg}`,
            });
          }
          break;
        }
      }
      await sleep(POST_ACTION_FLUSH_MS);
    }, cacheContext);

    if (failedResults.length > 0 && sentResults.length > 0) {
      emitJson({
        ok: false,
        status: 'partial',
        count: sentResults.length,
        total_requested: items.length,
        message_id: sentResults[0]?.message_id || null,
        message_ids: sentResults.map((r) => r.message_id).filter(Boolean),
        to: jid,
        filename: sentResults[0]?.filename || null,
        mimetype: sentResults[0]?.mimetype || null,
        size_bytes: sentResults.reduce((acc, r) => acc + Number(r.size_bytes || 0), 0),
        sent: sentResults,
        failed: failedResults,
        results: sentResults,
        error: failedResults.map((f) => `${f.filename}: ${f.error}`).join('; '),
      });
      process.exit(1);
    }

    if (failedResults.length > 0) {
      fail('send_failed', failedResults.map((f) => `${f.filename}: ${f.error}`).join('; '), {
        to: jid,
        filename: items[0]?.filename,
        count: items.length,
        sent: [],
        failed: failedResults,
      });
    }

    emitJson({
      ok: true,
      status: 'sent',
      count: sentResults.length,
      message_id: sentResults[0]?.message_id || null,
      message_ids: sentResults.map((r) => r.message_id).filter(Boolean),
      to: jid,
      filename: sentResults[0]?.filename || null,
      mimetype: sentResults[0]?.mimetype || null,
      size_bytes: totalSizeBytes,
      sent: sentResults,
      failed: [],
      results: sentResults,
    });
    process.exit(0);
  } catch (err) {
    if (sentResults.length > 0) {
      const errMsg = String(err?.message || err || 'Batch interrupted');
      const sentFileSet = new Set(sentResults.map((s) => s.file));
      const failedFileSet = new Set(failedResults.map((f) => f.file));
      for (const item of items) {
        if (!sentFileSet.has(item.file) && !failedFileSet.has(item.file)) {
          failedResults.push({
            file: item.file,
            filename: item.filename,
            mimetype: item.mimetype,
            size_bytes: item.size_bytes,
            error: errMsg,
          });
        }
      }
      emitJson({
        ok: false,
        status: 'partial',
        count: sentResults.length,
        total_requested: items.length,
        message_id: sentResults[0]?.message_id || null,
        message_ids: sentResults.map((r) => r.message_id).filter(Boolean),
        to: jid,
        filename: sentResults[0]?.filename || null,
        mimetype: sentResults[0]?.mimetype || null,
        size_bytes: sentResults.reduce((acc, r) => acc + Number(r.size_bytes || 0), 0),
        sent: sentResults,
        failed: failedResults,
        results: sentResults,
        error: failedResults.map((f) => `${f.filename}: ${f.error}`).join('; '),
      });
      process.exit(1);
    }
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

  const cachePath = defaultCachePath(sessionDir, flags);
  const cacheContext = { cachePath, cache: loadWaCache(cachePath), isDirty: null };
  const deletedIds = [];
  const failedIds = [];
  const deleteErrors = [];

  try {
    await executeOnOpenSocket(sessionDir, timeoutMs, 'delete', async (sock) => {
      await sleep(PRE_SEND_SETTLE_MS);
      for (let i = 0; i < ids.length; i += 1) {
        if (i > 0) {
          await sleep(BATCH_ITEM_SPACING_MS);
        }
        try {
          await sock.sendMessage(jid, {
            delete: {
              remoteJid: jid,
              fromMe: true,
              id: ids[i],
            },
          });
          deletedIds.push(ids[i]);
        } catch (itemErr) {
          failedIds.push(ids[i]);
          deleteErrors.push(`${ids[i]}: ${itemErr?.message || String(itemErr)}`);
        }
      }
      await sleep(POST_ACTION_FLUSH_MS);
    }, cacheContext);

    if (failedIds.length === 0) {
      emitJson({
        ok: true,
        status: 'deleted',
        count: deletedIds.length,
        to: jid,
        message_id: deletedIds[0],
        message_ids: deletedIds,
        deleted_ids: deletedIds,
        failed_ids: [],
      });
      process.exit(0);
    }

    if (deletedIds.length > 0) {
      emitJson({
        ok: false,
        status: 'partial',
        count: deletedIds.length,
        total_requested: ids.length,
        to: jid,
        message_id: deletedIds[0],
        message_ids: deletedIds,
        deleted_ids: deletedIds,
        failed_ids: failedIds,
        error: deleteErrors.join('; ') || 'Partial delete failure.',
      });
      process.exit(1);
    }

    fail('delete_failed', deleteErrors.join('; ') || 'WhatsApp delete failed.', {
      to: jid,
      message_id: ids[0],
      message_ids: ids,
      deleted_ids: [],
      failed_ids: failedIds,
    });
  } catch (err) {
    const remainingFailed = ids.filter((id) => !deletedIds.includes(id));
    if (deletedIds.length > 0) {
      emitJson({
        ok: false,
        status: 'partial',
        count: deletedIds.length,
        total_requested: ids.length,
        to: jid,
        message_id: deletedIds[0],
        message_ids: deletedIds,
        deleted_ids: deletedIds,
        failed_ids: remainingFailed,
        error: err?.message || String(err),
      });
      process.exit(1);
    }
    fail('delete_failed', err?.message || String(err), {
      to: jid,
      message_id: ids[0],
      message_ids: ids,
      deleted_ids: deletedIds,
      failed_ids: remainingFailed,
    });
  }
}

const MIME_TO_EXT_MAP = new Map([
  ['application/pdf', 'pdf'],
  ['image/png', 'png'],
  ['image/jpeg', 'jpg'],
  ['image/webp', 'webp'],
  ['image/gif', 'gif'],
  ['image/bmp', 'bmp'],
  ['text/plain', 'txt'],
  ['text/csv', 'csv'],
  ['application/msword', 'doc'],
  ['application/vnd.openxmlformats-officedocument.wordprocessingml.document', 'docx'],
  ['application/vnd.ms-excel', 'xls'],
  ['application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'xlsx'],
  ['application/vnd.ms-powerpoint', 'ppt'],
  ['application/vnd.openxmlformats-officedocument.presentationml.presentation', 'pptx'],
  ['application/zip', 'zip'],
]);

function matchesExtFilter(msg, extFilter) {
  if (!extFilter) return true;
  const want = extFilter.toLowerCase().replace(/^\./, '');
  const wantSet = (want === 'jpg' || want === 'jpeg') ? ['jpg', 'jpeg'] : [want];
  const fileExt = path.extname(String(msg.fileName || '')).toLowerCase().replace(/^\./, '');
  if (fileExt && wantSet.includes(fileExt)) return true;
  const mime = String(msg.mimetype || '').split(';')[0].trim().toLowerCase();
  const mimeExt = MIME_TO_EXT_MAP.get(mime) || '';
  return Boolean(mimeExt && wantSet.includes(mimeExt));
}

function matchesFromFilter(msg, rawFrom, { chatScope = '' } = {}) {
  const fromStr = String(rawFrom || '').trim();
  const msgIsGroup = Boolean(msg.isGroup || isGroupJid(msg.remoteJid));
  if (chatScope === 'direct' && msgIsGroup) return false;
  if (chatScope === 'group' && !msgIsGroup) return false;
  if (!fromStr) return true;

  const fromLower = fromStr.toLowerCase();
  const fromIsGroup = isGroupJid(fromStr);
  const fromIsDirectJid = isDirectChatJid(fromStr);

  // Direct contact JID or phone number should not match @g.us group messages via participant
  // unless chatScope explicitly asks for 'group' or 'all'.
  if (!fromIsGroup && (fromIsDirectJid || !fromStr.includes('@')) && chatScope !== 'group' && chatScope !== 'all') {
    if (msgIsGroup) return false;
  }

  const directTargets = [msg.remoteJid, msg.remoteJidAlt].filter(Boolean);
  const allTargets = msgIsGroup && (fromIsGroup || chatScope === 'group' || chatScope === 'all')
    ? [...directTargets, msg.participant].filter(Boolean)
    : directTargets;

  if (fromStr.includes('@')) {
    const normFrom = normalizeAnyJid(fromStr);
    if (allTargets.some((j) => normalizeAnyJid(j) === normFrom)) return true;
  }

  const fromDigits = fromStr.split('@')[0].split(':')[0].replace(/\D/g, '');
  if (!fromIsGroup && !fromLower.endsWith('@lid') && fromDigits.length >= 7) {
    const phoneTargets = allTargets.filter((j) => {
      const jl = String(j).toLowerCase();
      return !isGroupJid(jl) && !jl.endsWith('@lid');
    });
    if (
      phoneTargets.some((j) => {
        const jDigits = String(j).split('@')[0].split(':')[0].replace(/\D/g, '');
        return jDigits === fromDigits || jDigits.endsWith(fromDigits) || fromDigits.endsWith(jDigits);
      })
    ) {
      return true;
    }
  }

  const qLower = fromLower;
  const hay = `${msg.senderName || ''} ${msg.pushName || ''} ${msg.remoteJid || ''}`.toLowerCase();
  return hay.includes(qLower);
}

function publicMessageSummary(m) {
  const groupChat = Boolean(m.isGroup || isGroupJid(m.remoteJid));
  const fallbackName = m.mediaType === 'image'
    ? `wa_photo_${formatIstStamp(Number(m.timestamp || 0))}${extFromImageMime(m.mimetype)}`
    : null;
  return {
    id: m.id,
    remoteJid: m.remoteJid,
    remoteJidAlt: m.remoteJidAlt || null,
    participant: m.participant || null,
    isGroup: groupChat,
    chatType: m.chatType || (groupChat ? 'group' : 'direct'),
    fromMe: Boolean(m.fromMe),
    direction: m.fromMe ? 'sent' : 'received',
    senderName: m.senderName || maskJid(m.remoteJid) || '',
    pushName: m.pushName || '',
    timestamp: Number(m.timestamp || 0),
    text: m.text || '',
    hasDocument: Boolean(m.hasDocument),
    mediaType: m.mediaType || null,
    fileName: m.fileName || fallbackName,
    mimetype: m.mimetype || null,
    fileLength: Number(m.fileLength || 0),
  };
}

const WA_SEARCH_ALIASES = new Map([
  ['number', 'no'],
  ['num', 'no'],
  ['no', 'no'],
  ['drawing', 'drg'],
  ['dwg', 'drg'],
  ['drg', 'drg'],
  ['quotation', 'quote'],
  ['quot', 'quote'],
  ['quote', 'quote'],
  ['invoice', 'inv'],
  ['inv', 'inv'],
  ['revision', 'rev'],
  ['rev', 'rev'],
  ['letterhead', 'lh'],
  ['lh', 'lh'],
  ['updated', 'updated'],
  ['upd', 'updated'],
]);

function tokenizeAndCanonicalize(text) {
  const raw = String(text || '').toLowerCase().split(/[^a-z0-9]+/).filter(Boolean);
  const out = [];
  for (let i = 0; i < raw.length; i += 1) {
    if (raw[i] === 'purchase' && (raw[i + 1] === 'order' || raw[i + 1] === 'orders')) {
      out.push('po');
      i += 1;
      continue;
    }
    out.push(WA_SEARCH_ALIASES.get(raw[i]) || raw[i]);
  }
  return out;
}

function matchesQueryTokens(msg, queryRaw) {
  const qTokens = tokenizeAndCanonicalize(queryRaw);
  if (qTokens.length === 0) return true;
  const hayRaw = `${msg.fileName || ''} ${msg.text || ''} ${msg.senderName || ''} ${msg.pushName || ''}`;
  const hayTokens = new Set(tokenizeAndCanonicalize(hayRaw));
  const hayLow = hayRaw.toLowerCase();
  return qTokens.every((qt) => {
    if (/^\d+$/.test(qt)) {
      return hayTokens.has(qt);
    }
    if (hayTokens.has(qt)) return true;
    if (qt.length >= 3 && hayLow.includes(qt)) return true;
    return false;
  });
}

function filterCachedMessages(cache, flags, { docsOnly = false } = {}) {
  const rawFromFlag = flags.from !== undefined && flags.from !== true
    ? String(flags.from)
    : (flags.to !== undefined && flags.to !== true ? String(flags.to) : '');
  const direction = String(flags.direction || 'all').trim().toLowerCase();
  const chatScope = String(flags['chat-scope'] || '').trim().toLowerCase();
  const mediaType = String(flags['media-type'] || '').trim().toLowerCase();
  const extFilter = flags.ext !== undefined && flags.ext !== true ? String(flags.ext).trim() : '';
  const afterTs = Number(flags.after || 0);
  const beforeTs = Number(flags.before || 0);
  const order = String(flags.order || 'newest').trim().toLowerCase();
  const queryRaw = flags.query !== undefined && flags.query !== true ? String(flags.query).trim() : '';
  const hasSubjectQuery = Boolean(
    queryRaw && !['latest', 'newest', 'most recent', 'oldest'].includes(queryRaw.toLowerCase())
  );

  const sorted = [...(cache.messages || [])].sort((a, b) => {
    const diff = Number(b.timestamp || 0) - Number(a.timestamp || 0);
    return order === 'oldest' ? -diff : diff;
  });
  return sorted.filter((m) => {
    if (!m || !m.id || !m.remoteJid) return false;
    const isImage = m.mediaType === 'image';
    if (mediaType === 'document' && !m.hasDocument) return false;
    else if (mediaType === 'image' && !isImage) return false;
    else if (mediaType === 'any' && docsOnly && !m.hasDocument && !isImage) return false;
    else if (!mediaType && docsOnly && !m.hasDocument) return false;

    if (extFilter && !matchesExtFilter(m, extFilter)) return false;
    if (Number.isFinite(afterTs) && afterTs > 0 && Number(m.timestamp || 0) < afterTs) return false;
    if (Number.isFinite(beforeTs) && beforeTs > 0) {
      const msgTs = Number(m.timestamp || 0);
      if (msgTs <= 0 || msgTs > beforeTs) return false;
    }
    if (direction === 'received' && m.fromMe) return false;
    if (direction === 'sent' && !m.fromMe) return false;
    if (!matchesFromFilter(m, rawFromFlag, { chatScope })) return false;
    if (hasSubjectQuery && !matchesQueryTokens(m, queryRaw)) return false;
    return true;
  });
}

function uniqueDestPath(destDir, fileName) {
  const safeName = sanitizeFileName(fileName);
  const parsed = path.parse(safeName);
  let candidate = path.join(destDir, safeName);
  if (!fs.existsSync(candidate)) return candidate;
  for (let i = 1; i < 1000; i += 1) {
    candidate = path.join(destDir, `${parsed.name} (${i})${parsed.ext}`);
    if (!fs.existsSync(candidate)) return candidate;
  }
  return path.join(destDir, `${parsed.name}_${Date.now()}${parsed.ext}`);
}

async function handleInbox(sessionDir, flags) {
  const local = readLocalSessionStatus(sessionDir);
  const noSync = Boolean(flags['no-sync']);
  const docsOnly = Boolean(flags['docs-only']);
  const limitRaw = Number(flags.limit || 10);
  const limitN = Math.max(1, Math.min(50, Number.isFinite(limitRaw) ? Math.floor(limitRaw) : 10));
  const syncMsRaw = Number(flags['sync-ms'] ?? DEFAULT_INBOX_SYNC_MS);
  const syncMs = noSync ? 0 : Math.max(200, Math.min(15000, Number.isFinite(syncMsRaw) ? syncMsRaw : DEFAULT_INBOX_SYNC_MS));

  const cachePath = defaultCachePath(sessionDir, flags);
  const cache = loadWaCache(cachePath);

  if (!noSync) {
    if (!local.linked) {
      fail('not_linked', 'WhatsApp session is not linked. Run login first.', {
        session_dir: sessionDir,
      });
    }
    const timeoutSec = Number(flags.timeout || DEFAULT_INBOX_TIMEOUT_SEC);
    const timeoutMs = (Number.isFinite(timeoutSec) && timeoutSec > 0 ? timeoutSec : DEFAULT_INBOX_TIMEOUT_SEC) * 1000;
    const cacheContext = { cachePath, cache, isDirty: null };
    try {
      await executeOnOpenSocket(
        sessionDir,
        timeoutMs,
        'inbox',
        async () => {
          await sleep(syncMs);
          cache.last_sync_ts = Math.floor(Date.now() / 1000);
          saveWaCache(cachePath, cache);
        },
        cacheContext
      );
    } catch (err) {
      fail('inbox_failed', err?.message || String(err), { session_dir: sessionDir });
    }
  }

  const refreshed = loadWaCache(cachePath);
  const filtered = filterCachedMessages(refreshed, flags, { docsOnly });
  const sliced = filtered.slice(0, limitN).map(publicMessageSummary);
  const coverage = buildCoverage(refreshed, { synced: !noSync });
  const summaryHint = buildSummaryHint(coverage, { matchedCount: sliced.length, isPull: false });
  const out = {
    ok: true,
    status: 'ok',
    synced: !noSync,
    docs_only: docsOnly,
    count: sliced.length,
    total_matched: filtered.length,
    total_cached: (refreshed.messages || []).length,
    cache_path: cachePath,
    coverage,
    messages: sliced,
  };
  if (summaryHint) out.summary_hint = summaryHint;
  emitJson(out);
  process.exit(0);
}

function selectDocCandidate(cache, flags) {
  const rawMessageId = flags['message-id'] !== undefined && flags['message-id'] !== true
    ? String(flags['message-id']).trim()
    : '';
  if (rawMessageId) {
    const allMsgs = Array.isArray(cache?.messages) ? cache.messages : [];
    const byId = allMsgs.filter((m) => m && String(m.id || '').trim() === rawMessageId);
    if (byId.length === 0) {
      return { status: 'not_found', selected: null, candidates: [] };
    }
    const rawFromFlag = flags.from !== undefined && flags.from !== true
      ? String(flags.from)
      : (flags.to !== undefined && flags.to !== true ? String(flags.to) : '');
    const preferred = rawFromFlag
      ? (byId.find((m) => matchesFromFilter(m, rawFromFlag, { chatScope: 'all' })) || byId[0])
      : byId[0];
    if (!preferred.rawMessage) {
      return { status: 'not_found', selected: null, candidates: [preferred], reason: 'media_unavailable' };
    }
    return { status: 'selected', selected: preferred, candidates: [preferred] };
  }

  const effectiveMediaType = String(flags['media-type'] || '').trim().toLowerCase()
    || (flags['docs-only'] ? 'document' : 'any');
  const baseDocs = filterCachedMessages(
    cache,
    { ...flags, 'media-type': effectiveMediaType, query: '' },
    { docsOnly: true }
  ).filter((m) => m.rawMessage);

  if (baseDocs.length === 0) {
    return { status: 'not_found', selected: null, candidates: [] };
  }

  const queryRaw = flags.query !== undefined && flags.query !== true ? String(flags.query).trim() : '';
  const qLower = queryRaw.toLowerCase();
  const isLatestToken = ['latest', 'newest', 'most recent', 'oldest'].includes(qLower);
  const explicitLatest = Boolean(flags.latest) || isLatestToken;

  if (!queryRaw || isLatestToken) {
    if (explicitLatest || String(flags.order || '').trim().toLowerCase() === 'oldest') {
      return { status: 'selected', selected: baseDocs[0], candidates: baseDocs.slice(0, 5) };
    }
    if (baseDocs.length === 1) {
      return { status: 'selected', selected: baseDocs[0], candidates: baseDocs };
    }
    return { status: 'ambiguous', selected: null, candidates: baseDocs.slice(0, 5) };
  }

  const exactHits = baseDocs.filter((m) => String(m.fileName || '').toLowerCase() === qLower);
  if (exactHits.length === 1) {
    return { status: 'selected', selected: exactHits[0], candidates: exactHits };
  }
  if (exactHits.length > 1) {
    if (explicitLatest) {
      return { status: 'selected', selected: exactHits[0], candidates: exactHits.slice(0, 5) };
    }
    return { status: 'ambiguous', selected: null, candidates: exactHits.slice(0, 5) };
  }

  const matched = baseDocs.filter((m) => matchesQueryTokens(m, queryRaw));

  if (matched.length === 1) {
    return { status: 'selected', selected: matched[0], candidates: matched };
  }
  if (matched.length > 1) {
    if (explicitLatest) {
      return { status: 'selected', selected: matched[0], candidates: matched.slice(0, 5) };
    }
    return { status: 'ambiguous', selected: null, candidates: matched.slice(0, 5) };
  }
  return {
    status: 'ambiguous',
    selected: null,
    candidates: baseDocs.slice(0, 5),
    no_exact_match: true,
    possible_matches: true,
  };
}

function saveDownloadedMedia(buf, destDir, selected) {
  if (!Buffer.isBuffer(buf) || buf.length === 0) {
    throw new Error('Downloaded WhatsApp attachment was empty (0 bytes).');
  }
  const defaultName = selected.mediaType === 'image'
    ? `wa_photo_${formatIstStamp(Number(selected.timestamp || 0))}${extFromImageMime(selected.mimetype)}`
    : 'document.bin';
  const finalPath = uniqueDestPath(destDir, selected.fileName || defaultName);
  const tmpPath = path.join(destDir, `.${path.basename(finalPath)}.${process.pid}.${Date.now()}.tmp`);
  try {
    fs.writeFileSync(tmpPath, buf);
    fs.renameSync(tmpPath, finalPath);
  } finally {
    try {
      if (fs.existsSync(tmpPath)) {
        fs.unlinkSync(tmpPath);
      }
    } catch {
      // ignore cleanup errors
    }
  }
  const stat = fs.statSync(finalPath);
  if (stat.size <= 0) {
    throw new Error('Saved WhatsApp attachment failed non-zero verification.');
  }
  return {
    ok: true,
    status: 'pulled',
    path: finalPath,
    filename: path.basename(finalPath),
    size_bytes: stat.size,
    mimetype: selected.mimetype,
    mediaType: selected.mediaType || (selected.hasDocument ? 'document' : null),
    remoteJid: selected.remoteJid,
    fromMe: Boolean(selected.fromMe),
    direction: selected.fromMe ? 'sent' : 'received',
    senderName: selected.senderName,
    timestamp: Number(selected.timestamp || 0),
    message_id: selected.id,
  };
}

function buildPullNotFoundResponse(cache, { synced = false, dryRun = false, cachePath = '', reason = '' } = {}) {
  const coverage = buildCoverage(cache, { synced });
  const summaryHint = buildSummaryHint(coverage, { matchedCount: 0, isPull: true });
  let errorMsg;
  if (reason === 'media_unavailable') {
    errorMsg = 'That WhatsApp message was found in cache, but its media payload is missing or expired.';
  } else if (coverage.total_cached === 0) {
    errorMsg = 'No WhatsApp messages are cached locally yet — newly arriving messages will appear here.';
  } else {
    errorMsg = 'No matching attachment was found in the WhatsApp history cached locally here.';
  }
  const payload = {
    ok: false,
    status: 'not_found',
    error: errorMsg,
    coverage,
    summary_hint: summaryHint,
  };
  if (dryRun) payload.dry_run = true;
  if (cachePath) payload.cache_path = cachePath;
  return payload;
}

async function handlePullDoc(sessionDir, flags) {
  const local = readLocalSessionStatus(sessionDir);
  const noSync = Boolean(flags['no-sync']);
  const dryRun = Boolean(flags['dry-run']);
  const destDir = flags.dest
    ? path.resolve(String(flags.dest))
    : path.join(os.homedir(), 'Downloads');
  const cachePath = defaultCachePath(sessionDir, flags);
  const syncMsRaw = Number(flags['sync-ms'] ?? DEFAULT_INBOX_SYNC_MS);
  const syncMs = noSync ? 0 : Math.max(200, Math.min(15000, Number.isFinite(syncMsRaw) ? syncMsRaw : DEFAULT_INBOX_SYNC_MS));

  if (dryRun) {
    const cache = loadWaCache(cachePath);
    const pick = selectDocCandidate(cache, flags);
    const coverage = buildCoverage(cache, { synced: false });
    if (pick.status === 'not_found') {
      emitJson(buildPullNotFoundResponse(cache, { synced: false, dryRun: true, cachePath, reason: pick.reason || '' }));
      process.exit(0);
    }
    if (pick.status === 'ambiguous') {
      const noExact = Boolean(pick.no_exact_match);
      emitJson({
        ok: false,
        dry_run: true,
        status: 'ambiguous',
        count: pick.candidates.length,
        candidates: pick.candidates.map(publicMessageSummary),
        no_exact_match: noExact,
        possible_matches: Boolean(pick.possible_matches || noExact),
        coverage,
        error: noExact
          ? 'No exact attachment matched; returning recent attachments matching your filters.'
          : 'Multiple matching WhatsApp attachments found; please specify which one.',
      });
      process.exit(0);
    }
    emitJson({
      ok: true,
      dry_run: true,
      status: 'ready',
      dest: destDir,
      coverage,
      candidate: publicMessageSummary(pick.selected),
    });
    process.exit(0);
  }

  if (!local.linked) {
    fail('not_linked', 'WhatsApp session is not linked. Run login first.', {
      session_dir: sessionDir,
    });
  }

  fs.mkdirSync(destDir, { recursive: true });
  const timeoutSec = Number(flags.timeout || DEFAULT_PULL_TIMEOUT_SEC);
  const timeoutMs = (Number.isFinite(timeoutSec) && timeoutSec > 0 ? timeoutSec : DEFAULT_PULL_TIMEOUT_SEC) * 1000;

  if (noSync) {
    const cache = loadWaCache(cachePath);
    const pick = selectDocCandidate(cache, flags);
    const coverage = buildCoverage(cache, { synced: false });
    if (pick.status === 'not_found') {
      emitJson(buildPullNotFoundResponse(cache, { synced: false, cachePath, reason: pick.reason || '' }));
      process.exit(0);
    }
    if (pick.status === 'ambiguous') {
      const noExact = Boolean(pick.no_exact_match);
      emitJson({
        ok: false,
        status: 'ambiguous',
        count: pick.candidates.length,
        candidates: pick.candidates.map(publicMessageSummary),
        no_exact_match: noExact,
        possible_matches: Boolean(pick.possible_matches || noExact),
        coverage,
        error: noExact
          ? 'No exact attachment matched; returning recent attachments matching your filters.'
          : 'Multiple matching WhatsApp attachments found; please specify which one.',
      });
      process.exit(0);
    }
    try {
      const logger = createSilentLogger();
      const buf = await downloadMediaMessage(pick.selected.rawMessage, 'buffer', {}, { logger });
      const pulled = saveDownloadedMedia(buf, destDir, pick.selected);
      emitJson({ ...pulled, coverage });
      process.exit(0);
    } catch (err) {
      fail('pull_failed', err?.message || String(err));
    }
  }

  const cache = loadWaCache(cachePath);
  const cacheContext = { cachePath, cache, isDirty: null };
  try {
    const outcome = await executeOnOpenSocket(
      sessionDir,
      timeoutMs,
      'pull-doc',
      async (sock, logger) => {
        await sleep(syncMs);
        cache.last_sync_ts = Math.floor(Date.now() / 1000);
        saveWaCache(cachePath, cache);
        const refreshed = loadWaCache(cachePath);
        const coverage = buildCoverage(refreshed, { synced: true });
        const pick = selectDocCandidate(refreshed, flags);
        if (pick.status === 'not_found') {
          return buildPullNotFoundResponse(refreshed, { synced: true, cachePath, reason: pick.reason || '' });
        }
        if (pick.status === 'ambiguous') {
          const noExact = Boolean(pick.no_exact_match);
          return {
            ok: false,
            status: 'ambiguous',
            count: pick.candidates.length,
            candidates: pick.candidates.map(publicMessageSummary),
            no_exact_match: noExact,
            possible_matches: Boolean(pick.possible_matches || noExact),
            coverage,
            error: noExact
              ? 'No exact attachment matched; returning recent attachments matching your filters.'
              : 'Multiple matching WhatsApp attachments found; please specify which one.',
          };
        }
        const selected = pick.selected;
        const buf = await downloadMediaMessage(
          selected.rawMessage,
          'buffer',
          {},
          { logger, reuploadRequest: sock.updateMediaMessage }
        );
        const pulled = saveDownloadedMedia(buf, destDir, selected);
        return { ...pulled, coverage };
      },
      cacheContext
    );

    emitJson(outcome);
    process.exit(0);
  } catch (err) {
    fail('pull_failed', err?.message || String(err));
  }
}

async function main() {
  const { command, flags } = parseArgs(process.argv);
  if (!command || flags.help || command === 'help') {
    emitJson({
      ok: false,
      status: 'usage',
      error: 'Usage: node wa_send.mjs <login|status|send|delete|inbox|pull-doc> [--session-dir <dir>] [--to <phone_or_jid>] [--from <jid_or_phone>] [--message-id <id>] [--query <text>] [--ext <ext>] [--media-type <document|image|any>] [--after <epoch_s>] [--before <epoch_s>] [--order <newest|oldest>] [--chat-scope <direct|group|all>] [--dest <dir>] [--limit <N>] [--sync-ms <ms>] [--no-sync] [--docs-only] [--direction <all|received|sent>] [--dry-run] [--verify]',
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
  } else if (command === 'inbox') {
    await handleInbox(sessionDir, flags);
  } else if (command === 'pull-doc') {
    await handlePullDoc(sessionDir, flags);
  } else {
    fail('unknown_command', `Unknown command '${command}'. Expected login, status, send, delete, inbox, or pull-doc.`);
  }
}

main().catch((err) => {
  fail('fatal', err?.message || String(err));
});
