import * as SecureStore from "expo-secure-store";

import type { SessionStorage, StoredSession } from "./session";

const KEY = "gunina.session.v1";

/** Refresh token + tenant slug in the OS keychain / keystore (never AsyncStorage). */
export const secureSessionStorage: SessionStorage = {
  async load(): Promise<StoredSession | null> {
    const raw = await SecureStore.getItemAsync(KEY);
    if (!raw) return null;
    try {
      const parsed = JSON.parse(raw) as Partial<StoredSession>;
      if (typeof parsed.tenantSlug === "string" && typeof parsed.refreshToken === "string") {
        return { tenantSlug: parsed.tenantSlug, refreshToken: parsed.refreshToken };
      }
    } catch {
      // fall through: corrupt entry is discarded
    }
    await SecureStore.deleteItemAsync(KEY);
    return null;
  },
  async save(session: StoredSession): Promise<void> {
    await SecureStore.setItemAsync(KEY, JSON.stringify(session));
  },
  async clear(): Promise<void> {
    await SecureStore.deleteItemAsync(KEY);
  },
};
