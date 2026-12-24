// Run with: npm test  (Node >= 23.6 runs TypeScript directly via type stripping)
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  AuthSession,
  SessionExpiredError,
  type SessionStorage,
  type StoredSession,
  type Tokens,
} from "../src/api/session.ts";

class HttpError extends Error {
  status: number;
  constructor(status: number) {
    super(`HTTP ${status}`);
    this.status = status;
  }
}

class MemoryStorage implements SessionStorage {
  value: StoredSession | null = null;
  async load() {
    return this.value;
  }
  async save(session: StoredSession) {
    this.value = session;
  }
  async clear() {
    this.value = null;
  }
}

function makeSession(refresh: (rt: string) => Promise<Tokens>) {
  const storage = new MemoryStorage();
  let expired = 0;
  const session = new AuthSession({ storage, refresh, onExpired: () => expired++ });
  return { session, storage, expiredCount: () => expired };
}

/** Fake API that only accepts the current access token. */
function fakeApi(validToken: () => string) {
  const calls: string[] = [];
  return {
    calls,
    get: async (token: string) => {
      calls.push(token);
      if (token !== validToken()) throw new HttpError(401);
      return "ok";
    },
  };
}

test("expired access token is refreshed once and the call retried", async () => {
  let refreshCount = 0;
  const { session, storage } = makeSession(async (rt) => {
    assert.equal(rt, "refresh-1");
    refreshCount++;
    return { accessToken: "access-2", refreshToken: "refresh-2" };
  });
  await session.start("acme", { accessToken: "access-1", refreshToken: "refresh-1" });
  const api = fakeApi(() => "access-2");

  assert.equal(await session.withAuth(api.get), "ok");
  assert.deepEqual(api.calls, ["access-1", "access-2"]);
  assert.equal(refreshCount, 1);
  // The rotated refresh token is persisted for the next launch.
  assert.deepEqual(storage.value, { tenantSlug: "acme", refreshToken: "refresh-2" });
});

test("concurrent 401s share a single refresh request", async () => {
  let refreshCount = 0;
  const { session } = makeSession(async () => {
    refreshCount++;
    await new Promise((r) => setTimeout(r, 20));
    return { accessToken: "access-2", refreshToken: "refresh-2" };
  });
  await session.start("acme", { accessToken: "access-1", refreshToken: "refresh-1" });
  const api = fakeApi(() => "access-2");

  const results = await Promise.all([1, 2, 3, 4].map(() => session.withAuth(api.get)));
  assert.deepEqual(results, ["ok", "ok", "ok", "ok"]);
  assert.equal(refreshCount, 1);
});

test("rejected refresh token signs the user out and clears storage", async () => {
  const { session, storage, expiredCount } = makeSession(async () => {
    throw new HttpError(401);
  });
  await session.start("acme", { accessToken: "access-1", refreshToken: "refresh-1" });
  const api = fakeApi(() => "never-valid");

  await assert.rejects(session.withAuth(api.get), SessionExpiredError);
  assert.equal(expiredCount(), 1);
  assert.equal(storage.value, null);
  assert.equal(session.accessToken, null);
});

test("non-401 errors are not treated as expiry and do not trigger refresh", async () => {
  let refreshCount = 0;
  const { session, storage } = makeSession(async () => {
    refreshCount++;
    return { accessToken: "x", refreshToken: "y" };
  });
  await session.start("acme", { accessToken: "access-1", refreshToken: "refresh-1" });

  await assert.rejects(
    session.withAuth(async () => {
      throw new HttpError(500);
    }),
    (err: unknown) => (err as HttpError).status === 500
  );
  assert.equal(refreshCount, 0);
  assert.notEqual(storage.value, null);
});

test("saved session is restored at launch", async () => {
  const { session, storage } = makeSession(async (rt) => {
    assert.equal(rt, "saved-refresh");
    return { accessToken: "access-9", refreshToken: "refresh-9" };
  });
  storage.value = { tenantSlug: "acme", refreshToken: "saved-refresh" };

  assert.equal(await session.restore(), "acme");
  assert.equal(session.accessToken, "access-9");
  assert.deepEqual(storage.value, { tenantSlug: "acme", refreshToken: "refresh-9" });
});

test("offline launch keeps the saved session; revoked one is cleared", async () => {
  const offline = makeSession(async () => {
    throw new TypeError("Network request failed");
  });
  offline.storage.value = { tenantSlug: "acme", refreshToken: "saved" };
  assert.equal(await offline.session.restore(), null);
  assert.notEqual(offline.storage.value, null);

  const revoked = makeSession(async () => {
    throw new HttpError(401);
  });
  revoked.storage.value = { tenantSlug: "acme", refreshToken: "saved" };
  assert.equal(await revoked.session.restore(), null);
  assert.equal(revoked.storage.value, null);
});

test("sign-out clears locally first and revokes the refresh token on the server", async () => {
  const storage = new MemoryStorage();
  const revoked: string[] = [];
  const session = new AuthSession({
    storage,
    refresh: async () => ({ accessToken: "a", refreshToken: "r" }),
    onExpired: () => undefined,
    revoke: async (rt) => {
      // Local session is already gone by the time the network call runs.
      assert.equal(storage.value, null);
      revoked.push(rt);
    },
  });
  await session.start("acme", { accessToken: "access-1", refreshToken: "refresh-1" });
  await session.signOut();
  assert.deepEqual(revoked, ["refresh-1"]);
  assert.equal(session.accessToken, null);
});

test("sign-out still succeeds when the server cannot be reached", async () => {
  const storage = new MemoryStorage();
  const session = new AuthSession({
    storage,
    refresh: async () => ({ accessToken: "a", refreshToken: "r" }),
    onExpired: () => undefined,
    revoke: async () => {
      throw new Error("network down");
    },
  });
  await session.start("acme", { accessToken: "access-1", refreshToken: "refresh-1" });
  await session.signOut();
  assert.equal(storage.value, null);
  await assert.rejects(session.withAuth(async () => "x"), SessionExpiredError);
});
