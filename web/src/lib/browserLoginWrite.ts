const DATABASE = "octopus-login";
const STORE = "writes";

function openLoginDatabase(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const opening = indexedDB.open(DATABASE, 1);
    opening.onupgradeneeded = () => opening.result.createObjectStore(STORE);
    opening.onsuccess = () => resolve(opening.result);
    opening.onerror = () => reject(opening.error);
  });
}

/** Serialize cookie and localStorage changes across this origin's documents. */
export async function withBrowserLoginWrite<T>(write: () => T): Promise<T> {
  const database = await openLoginDatabase();
  try {
    return await new Promise<T>((resolve, reject) => {
      // A readwrite transaction excludes other writers even when the store is
      // empty. The login commit runs synchronously while that transaction owns
      // the store. Browser credentials never enter the database.
      const transaction = database.transaction(STORE, "readwrite");
      transaction.onabort = () => reject(transaction.error ?? new Error("Browser login write was interrupted"));
      const admitted = transaction.objectStore(STORE).get(STORE);
      admitted.onsuccess = () => {
        try { resolve(write()); }
        catch (error) { reject(error); }
      };
    });
  } finally {
    database.close();
  }
}
