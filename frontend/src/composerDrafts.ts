import { useEffect, useRef, useState, type SetStateAction } from "react";
import { sanitizeComposerValues } from "./composerOptions";

export interface ComposerDraft {
  revision: number;
  dirty: boolean;
  updatedAt: string;
  routingModel: string;
  values: Record<string, string>;
  files: Record<string, File[]>;
  reusedFileIds: Record<string, string[]>;
  imageSourceFiles: File[];
  imageSourceReusedFileIds: string[];
  selectedSubjectIds: string[];
  versionEditBasePrompt: string | null;
  modificationInstruction: string;
  generationId: string | null;
  parentVersionId: string | null;
}

interface StoredDraftV2 {
  __v: 2;
  draft: Omit<ComposerDraft, "files" | "imageSourceFiles">;
  fileBlobIds: Record<string, string[]>;
  imageSourceBlobIds: string[];
}

export function emptyComposerDraft(revision = 0): ComposerDraft {
  return {
    revision, dirty: false, updatedAt: new Date().toISOString(), routingModel: "", values: {}, files: {},
    reusedFileIds: {}, imageSourceFiles: [], imageSourceReusedFileIds: [], selectedSubjectIds: [],
    versionEditBasePrompt: null, modificationInstruction: "", generationId: null, parentVersionId: null,
  };
}

export function reviseComposerDraft(current: ComposerDraft, patch: Partial<ComposerDraft>): ComposerDraft {
  const next = { ...current, ...patch, revision: current.revision + 1, updatedAt: new Date().toISOString() };
  next.values = sanitizeComposerValues(next.values);
  next.dirty = Boolean(next.values["request:prompt"]?.trim() || next.modificationInstruction.trim()
    || next.versionEditBasePrompt !== null || next.imageSourceFiles.length || next.imageSourceReusedFileIds.length
    || next.selectedSubjectIds.length || Object.values(next.files).some((f) => f.length)
    || Object.values(next.reusedFileIds).some((ids) => ids.length));
  return next;
}

const DB_NAME = "scenewords_composer_drafts_v1";
const DB_VERSION = 2;
const DRAFTS_STORE = "drafts";
const BLOBS_STORE = "blobs";
const TEXT_DEBOUNCE_MS = 300;

const drafts = new Map<string, ComposerDraft>();
const writes = new Map<string, Promise<void>>();
const listeners = new Map<string, Set<(draft: ComposerDraft) => void>>();
const diskKeyCache = new Map<string, string>();
const fileToBlobId = new WeakMap<File, string>();
const persistedBlobIds = new Set<string>();
const scopeBlobIds = new Map<string, Set<string>>();
const pendingDebounces = new Map<string, { timer: ReturnType<typeof setTimeout>; draft: ComposerDraft; onError?: () => void }>();

let blobSeq = 0;
let dbInstance: IDBDatabase | null = null;
let dbPromise: Promise<IDBDatabase> | null = null;
let flushListenersInstalled = false;

function resetDb(): void {
  dbInstance = null;
  dbPromise = null;
}

function openDraftDb(): Promise<IDBDatabase> {
  if (dbInstance) return Promise.resolve(dbInstance);
  if (dbPromise) return dbPromise;
  dbPromise = new Promise<IDBDatabase>((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, DB_VERSION);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(DRAFTS_STORE)) db.createObjectStore(DRAFTS_STORE);
      if (!db.objectStoreNames.contains(BLOBS_STORE)) db.createObjectStore(BLOBS_STORE);
    };
    req.onsuccess = () => {
      const db = req.result;
      dbInstance = db;
      db.onclose = () => { if (dbInstance === db) resetDb(); };
      db.onversionchange = () => { db.close(); if (dbInstance === db) resetDb(); };
      db.onerror = () => { if (dbInstance === db) resetDb(); };
      resolve(db);
    };
    req.onerror = () => {
      resetDb();
      reject(req.error);
    };
  });
  return dbPromise;
}

async function diskKey(scope: string): Promise<string> {
  const cached = diskKeyCache.get(scope);
  if (cached) return cached;
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(scope));
  const hex = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
  diskKeyCache.set(scope, hex);
  return hex;
}

function blobIdForFile(file: File): string {
  let id = fileToBlobId.get(file);
  if (!id) {
    blobSeq += 1;
    id = `${Date.now().toString(36)}_${blobSeq.toString(36)}_${file.size}_${file.lastModified}`;
    fileToBlobId.set(file, id);
  }
  return id;
}

function isStoredDraftV2(value: unknown): value is StoredDraftV2 {
  return Boolean(value && typeof value === "object" && (value as StoredDraftV2).__v === 2 && (value as StoredDraftV2).draft);
}

function isBlobReferencedElsewhere(excludedScope: string, blobId: string): boolean {
  for (const [scope, ids] of scopeBlobIds.entries()) {
    if (scope !== excludedScope && ids.has(blobId)) return true;
  }
  return false;
}

function prepareStoredDraft(scope: string, draft: ComposerDraft) {
  const prevIds = scopeBlobIds.get(scope) ?? new Set<string>();
  const nextIds = new Set<string>();
  const newFiles: Array<[string, File]> = [];
  const fileBlobIds: Record<string, string[]> = {};
  for (const [field, list] of Object.entries(draft.files)) {
    if (!list.length) continue;
    fileBlobIds[field] = list.map((file) => {
      const id = blobIdForFile(file);
      nextIds.add(id);
      if (!persistedBlobIds.has(id)) newFiles.push([id, file]);
      return id;
    });
  }
  const imageSourceBlobIds = draft.imageSourceFiles.map((file) => {
    const id = blobIdForFile(file);
    nextIds.add(id);
    if (!persistedBlobIds.has(id)) newFiles.push([id, file]);
    return id;
  });
  const orphanIds = Array.from(prevIds).filter((id) => !nextIds.has(id) && !isBlobReferencedElsewhere(scope, id));
  const { files: _files, imageSourceFiles: _imageSourceFiles, ...rest } = draft;
  const stored: StoredDraftV2 = { __v: 2, draft: rest, fileBlobIds, imageSourceBlobIds };
  return { stored, newFiles, orphanIds, nextIds };
}

function startDraftPutSync(db: IDBDatabase, key: string, scope: string, draft: ComposerDraft): Promise<void> {
  const { stored, newFiles, orphanIds, nextIds } = prepareStoredDraft(scope, draft);
  const storeNames = newFiles.length || orphanIds.length ? [DRAFTS_STORE, BLOBS_STORE] : [DRAFTS_STORE];
  return new Promise<void>((resolve, reject) => {
    const tx = db.transaction(storeNames, "readwrite");
    tx.objectStore(DRAFTS_STORE).put(stored, key);
    if (newFiles.length || orphanIds.length) {
      const blobs = tx.objectStore(BLOBS_STORE);
      for (const [id, file] of newFiles) blobs.put(file, id);
      for (const id of orphanIds) blobs.delete(id);
    }
    tx.oncomplete = () => {
      for (const [id] of newFiles) persistedBlobIds.add(id);
      for (const id of orphanIds) persistedBlobIds.delete(id);
      scopeBlobIds.set(scope, nextIds);
      resolve();
    };
    tx.onerror = () => reject(tx.error);
    tx.onabort = () => reject(tx.error);
  });
}

async function readDraft(scope: string): Promise<ComposerDraft | undefined> {
  if (drafts.has(scope)) return drafts.get(scope);
  const [db, key] = await Promise.all([openDraftDb(), diskKey(scope)]);
  const saved = await new Promise<ComposerDraft | StoredDraftV2 | undefined>((resolve, reject) => {
    const tx = db.transaction(DRAFTS_STORE, "readonly");
    const req = tx.objectStore(DRAFTS_STORE).get(key);
    let value: ComposerDraft | StoredDraftV2 | undefined;
    req.onsuccess = () => { value = req.result; };
    tx.oncomplete = () => resolve(value);
    tx.onerror = () => reject(tx.error ?? req.error);
    tx.onabort = () => reject(tx.error ?? req.error);
  });
  if (!saved) return drafts.get(scope);
  if (!isStoredDraftV2(saved)) {
    if (!drafts.has(scope)) drafts.set(scope, saved);
    return drafts.get(scope);
  }

  const allBlobIds = Array.from(new Set([
    ...saved.imageSourceBlobIds,
    ...Object.values(saved.fileBlobIds).flat(),
  ]));
  const blobMap = new Map<string, File>();
  if (allBlobIds.length) {
    await new Promise<void>((resolve, reject) => {
      const tx = db.transaction(BLOBS_STORE, "readonly");
      const store = tx.objectStore(BLOBS_STORE);
      for (const id of allBlobIds) {
        const req = store.get(id);
        req.onsuccess = () => {
          const loaded = req.result;
          if (loaded instanceof File) {
            fileToBlobId.set(loaded, id);
            persistedBlobIds.add(id);
            blobMap.set(id, loaded);
          }
        };
      }
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
      tx.onabort = () => reject(tx.error);
    });
  }
  scopeBlobIds.set(scope, new Set(blobMap.keys()));
  const files: Record<string, File[]> = {};
  for (const [field, ids] of Object.entries(saved.fileBlobIds)) {
    const resolved = ids.map((id) => blobMap.get(id)).filter((file): file is File => Boolean(file));
    if (resolved.length) files[field] = resolved;
  }
  const imageSourceFiles = saved.imageSourceBlobIds.map((id) => blobMap.get(id)).filter((file): file is File => Boolean(file));
  const hydrated: ComposerDraft = { ...saved.draft, files, imageSourceFiles };
  if (!drafts.has(scope)) drafts.set(scope, hydrated);
  return drafts.get(scope);
}

function flushScopeWrite(scope: string, draft: ComposerDraft, onError?: () => void): Promise<void> {
  const pending = pendingDebounces.get(scope);
  if (pending) {
    clearTimeout(pending.timer);
    pendingDebounces.delete(scope);
  }
  const existingWrite = writes.get(scope);
  const cachedKey = diskKeyCache.get(scope);
  let write: Promise<void>;
  if (!existingWrite && dbInstance && cachedKey) {
    // Initiate IDB transaction synchronously when warm so unload/reload commits cleanly.
    write = startDraftPutSync(dbInstance, cachedKey, scope, draft);
  } else {
    write = (existingWrite ?? Promise.resolve()).catch(() => {}).then(async () => {
      const [db, key] = await Promise.all([openDraftDb(), diskKey(scope)]);
      await startDraftPutSync(db, key, scope, draft);
    });
  }
  const tracked = write.finally(() => {
    if (writes.get(scope) === tracked) writes.delete(scope);
  });
  writes.set(scope, tracked);
  return tracked.catch((error) => {
    onError?.();
    throw error;
  });
}

function flushPendingScope(scope: string): void {
  const pending = pendingDebounces.get(scope);
  if (!pending) return;
  clearTimeout(pending.timer);
  pendingDebounces.delete(scope);
  void flushScopeWrite(scope, pending.draft, pending.onError).catch(() => {});
}

function flushAllPendingDrafts(): void {
  for (const scope of Array.from(pendingDebounces.keys())) flushPendingScope(scope);
}

function ensureFlushListeners(): void {
  if (flushListenersInstalled || typeof window === "undefined") return;
  flushListenersInstalled = true;
  window.addEventListener("pagehide", flushAllPendingDrafts);
  window.addEventListener("beforeunload", flushAllPendingDrafts);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") flushAllPendingDrafts();
  });
}

function scheduleDraftWrite(scope: string, draft: ComposerDraft, options: { immediate: boolean; onError?: () => void }): void {
  drafts.set(scope, draft);
  listeners.get(scope)?.forEach((listener) => listener(draft));
  if (options.immediate) {
    void flushScopeWrite(scope, draft, options.onError).catch(() => {});
    return;
  }
  ensureFlushListeners();
  const prev = pendingDebounces.get(scope);
  if (prev) clearTimeout(prev.timer);
  const timer = setTimeout(() => flushPendingScope(scope), TEXT_DEBOUNCE_MS);
  pendingDebounces.set(scope, { timer, draft, onError: options.onError });
}

export async function clearComposerDrafts(): Promise<void> {
  for (const { timer } of pendingDebounces.values()) clearTimeout(timer);
  pendingDebounces.clear();
  drafts.clear();
  await Promise.allSettled(writes.values());
  writes.clear();
  persistedBlobIds.clear();
  scopeBlobIds.clear();
  const db = await openDraftDb();
  await new Promise<void>((resolve, reject) => {
    const tx = db.transaction([DRAFTS_STORE, BLOBS_STORE], "readwrite");
    tx.objectStore(DRAFTS_STORE).clear();
    tx.objectStore(BLOBS_STORE).clear();
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
    tx.onabort = () => reject(tx.error);
  });
}

export function useComposerDraft(gateway: string, sceneId: string, kind: "image" | "video", restore: boolean) {
  const scope = JSON.stringify([location.origin, gateway, sceneId || "$new", kind]);
  const [entry, setEntry] = useState({ scope: "", ready: false, draft: emptyComposerDraft() });
  const active = useRef(entry);
  const mounted = useRef(false);
  const [storageError, setStorageError] = useState(false);

  useEffect(() => {
    mounted.current = true;
    ensureFlushListeners();
    return () => {
      flushAllPendingDrafts();
      mounted.current = false;
    };
  }, []);
  const publish = (next: typeof entry) => { active.current = next; setEntry(next); };
  const handleWriteError = () => { if (mounted.current) setStorageError(true); };

  useEffect(() => {
    let cancelled = false;
    publish({ scope, ready: false, draft: emptyComposerDraft() });
    // Warm DB connection & SHA-256 diskKey ahead of any user input or unload flush.
    void openDraftDb().catch(() => {});
    void diskKey(scope).catch(() => {});
    const subscribers = listeners.get(scope) ?? new Set<(draft: ComposerDraft) => void>();
    const listener = (draft: ComposerDraft) => {
      if (active.current.scope === scope && active.current.ready && active.current.draft !== draft) {
        publish({ scope, ready: true, draft });
      }
    };
    subscribers.add(listener);
    listeners.set(scope, subscribers);
    void (drafts.has(scope) ? Promise.resolve(drafts.get(scope)) : restore ? readDraft(scope) : Promise.resolve(undefined)).then((saved) => {
      if (cancelled) return;
      const draft = drafts.get(scope) ?? saved ?? emptyComposerDraft();
      drafts.set(scope, draft);
      publish({ scope, ready: true, draft });
    }, () => {
      if (cancelled) return;
      setStorageError(true);
      publish({ scope, ready: true, draft: drafts.get(scope) ?? emptyComposerDraft() });
    });
    return () => {
      cancelled = true;
      subscribers.delete(listener);
      if (!subscribers.size) listeners.delete(scope);
    };
  }, [scope, restore]);

  const setField = <K extends keyof ComposerDraft>(key: K) => (value: SetStateAction<ComposerDraft[K]>) => {
    const cur = active.current;
    if (!mounted.current || !cur.ready || cur.scope !== scope) return;
    const nextValue = typeof value === "function" ? (value as (prev: ComposerDraft[K]) => ComposerDraft[K])(cur.draft[key]) : value;
    if (nextValue === cur.draft[key] || (key === "values" && JSON.stringify(nextValue) === JSON.stringify(cur.draft.values))) return;
    const draft = reviseComposerDraft(cur.draft, { [key]: nextValue });
    publish({ ...cur, draft });
    const immediate = key === "files" || key === "imageSourceFiles";
    scheduleDraftWrite(scope, draft, { immediate, onError: handleWriteError });
  };

  const acknowledge = (key: string, revision: number) => {
    const saved = drafts.get(key);
    if (!saved || saved.revision !== revision) return;
    const { "request:prompt": _sentPrompt, ...preferences } = saved.values;
    const cleared = { ...emptyComposerDraft(revision + 1), routingModel: saved.routingModel, values: preferences };
    scheduleDraftWrite(key, cleared, { immediate: true, onError: handleWriteError });
    if (mounted.current && active.current.scope === key && active.current.draft.revision === revision) {
      publish({ scope: key, ready: true, draft: cleared });
    }
  };

  return {
    draft: entry.scope === scope ? entry.draft : emptyComposerDraft(),
    ready: entry.scope === scope && entry.ready, scope, setField, acknowledge, storageError,
    isCurrent: (key: string, revision: number) => mounted.current && scope === key && active.current.scope === key && active.current.draft.revision === revision,
  };
}
