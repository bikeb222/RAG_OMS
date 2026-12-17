// Each turn has its own record so completing an older request cannot overwrite another turn.
export function newId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, value => value.toString(16).padStart(2, "0")).join("");
}

function openDatabase() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open("oms-query-history", 1);
    request.onupgradeneeded = () => {
      const db = request.result;
      db.createObjectStore("threads", {keyPath: "id"});
      db.createObjectStore("turns", {keyPath: "id"}).createIndex("byThread", "threadId");
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
    request.onblocked = () => reject(new Error("History is unavailable"));
  });
}

function read(request) {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

export async function openHistory(onStorageError) {
  let db;
  try {
    db = await openDatabase();
    db.onversionchange = () => { db.close(); db = null; onStorageError(); };
  } catch {
    onStorageError();
  }
  // Keep outstanding and failed writes available in the current tab, including during navigation.
  const unsavedThreads = new Map();
  const unsavedTurns = new Map();

  async function list(name, threadId) {
    let saved = [];
    if (db) {
      try {
        const store = db.transaction(name).objectStore(name);
        saved = await read(threadId ? store.index("byThread").getAll(threadId) : store.getAll());
      } catch {
        onStorageError();
      }
    }
    const merged = new Map(saved.map(item => [item.id, item]));
    const unsaved = name === "threads" ? unsavedThreads : unsavedTurns;
    for (const item of unsaved.values()) {
      if (!threadId || item.threadId === threadId) merged.set(item.id, item);
    }
    return [...merged.values()];
  }

  function notify(id, action) {
    try {
      localStorage.setItem("oms-chat-change", [id, action, newId()].join("/"));
    } catch { /* History still works without cross-tab notifications. */ }
  }

  function forget(id) {
    unsavedThreads.delete(id);
    for (const turn of unsavedTurns.values()) {
      if (turn.threadId === id) unsavedTurns.delete(turn.id);
    }
  }

  async function remove(id) {
    if (db) {
      try {
        await new Promise((resolve, reject) => {
          const tx = db.transaction(["threads", "turns"], "readwrite");
          tx.oncomplete = resolve;
          tx.onabort = () => reject(tx.error);
          tx.objectStore("threads").delete(id);
          const turns = tx.objectStore("turns");
          const request = turns.index("byThread").openKeyCursor(id);
          request.onsuccess = () => {
            const cursor = request.result;
            if (cursor) {
              turns.delete(cursor.primaryKey);
              cursor.continue();
            }
          };
        });
      } catch {
        onStorageError();
        return false;
      }
      notify(id, "remove");
    }
    forget(id);
    return true;
  }

  async function save(turn, thread, createThread = false) {
    thread ??= unsavedThreads.get(turn.threadId);
    unsavedTurns.set(turn.id, turn);
    if (thread) unsavedThreads.set(thread.id, thread);
    if (!db) return turn;
    let committed = turn;
    try {
      await new Promise((resolve, reject) => {
        const tx = db.transaction(["threads", "turns"], "readwrite");
        tx.oncomplete = resolve;
        tx.onabort = () => reject(tx.error);
        const threads = tx.objectStore("threads");
        const parent = threads.get(turn.threadId);
        parent.onsuccess = () => {
          if (!parent.result && !createThread) return;
          if (thread && (!parent.result || parent.result.updatedAt <= thread.updatedAt)) threads.put(thread);
          const turns = tx.objectStore("turns");
          const previous = turns.get(turn.id);
          previous.onsuccess = () => {
            const stored = previous.result;
            const savedRows = stored?.data?.rows?.length || 0;
            const newRows = turn.data?.rows?.length || 0;
            if (stored && (savedRows > newRows || (savedRows === newRows && stored.revision >= turn.revision))) {
              committed = stored;
            } else {
              if (stored && stored.revision >= turn.revision) committed = {...turn, revision: stored.revision + 1};
              turns.put(committed);
            }
          };
        };
      });
      if (unsavedTurns.get(turn.id) === turn) unsavedTurns.delete(turn.id);
      if (thread && unsavedThreads.get(thread.id) === thread) unsavedThreads.delete(thread.id);
    } catch {
      onStorageError();
      return turn;
    }
    notify(turn.threadId, "save");
    return committed;
  }

  return {listThreads: () => list("threads"), listTurns: id => list("turns", id), forget, remove, save};
}
