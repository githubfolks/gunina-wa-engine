import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";

import { apiClient } from "../api/client";
import { secureSessionStorage } from "../api/secureSessionStorage";
import { AuthSession } from "../api/session";
import { APP_CONFIG } from "../config/env";
import { getExpoPushToken } from "../notifications/push";
import type { TenantBranding, UserProfile } from "../types/api";

interface AuthState {
  /** True while a saved session is being restored at launch. */
  restoring: boolean;
  user: UserProfile | null;
  branding: TenantBranding | null;
  primaryColor: string;
  /** Run an authenticated API call; refreshes the access token on 401 and retries once. */
  withAuth: <T>(call: (accessToken: string) => Promise<T>) => Promise<T>;
  login: (tenantSlug: string, email: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthState | null>(null);

async function loadBranding(tenantSlug: string): Promise<TenantBranding | null> {
  try {
    return await apiClient.getBranding(tenantSlug);
  } catch {
    return null;
  }
}

export const AuthProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [restoring, setRestoring] = useState(true);
  const [user, setUser] = useState<UserProfile | null>(null);
  const [branding, setBranding] = useState<TenantBranding | null>(null);
  const pushToken = useRef<string | null>(null);

  const session = useMemo(
    () =>
      new AuthSession({
        storage: secureSessionStorage,
        refresh: async (refreshToken) => {
          const pair = await apiClient.refresh(refreshToken);
          return { accessToken: pair.access_token, refreshToken: pair.refresh_token };
        },
        onExpired: () => setUser(null),
        revoke: (refreshToken) => apiClient.logout(refreshToken),
      }),
    []
  );

  /** Best-effort: notifications are a convenience, never a reason to block sign-in. */
  const registerForPush = useCallback(async () => {
    const token = await getExpoPushToken();
    if (!token) return;
    try {
      await session.withAuth((access) => apiClient.registerDeviceToken(access, token));
      pushToken.current = token;
    } catch {
      // Retried on next launch.
    }
  }, [session]);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const tenantSlug = await session.restore();
        if (!tenantSlug || cancelled) return;
        const profile = await session.withAuth((token) => apiClient.me(token));
        const tenantBrand = await loadBranding(tenantSlug);
        if (!cancelled) {
          setUser(profile);
          setBranding(tenantBrand);
          void registerForPush();
        }
      } catch {
        // Stay on the login screen; a saved session is kept unless the server rejected it.
      } finally {
        if (!cancelled) setRestoring(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [session, registerForPush]);

  const login = useCallback(
    async (tenantSlug: string, email: string, password: string) => {
      const cleanSlug = tenantSlug.trim();
      const tokens = await apiClient.login(cleanSlug, email.trim(), password);
      const profile = await apiClient.me(tokens.access_token);
      await session.start(cleanSlug, {
        accessToken: tokens.access_token,
        refreshToken: tokens.refresh_token,
      });
      setBranding(await loadBranding(cleanSlug));
      setUser(profile);
      void registerForPush();
    },
    [session, registerForPush]
  );

  const logout = useCallback(async () => {
    const token = pushToken.current;
    pushToken.current = null;
    if (token) {
      // While still signed in: stop this phone receiving the user's notifications.
      try {
        await session.withAuth((access) => apiClient.unregisterDeviceToken(access, token));
      } catch {
        // Offline: the next user to sign in on this phone takes the token over anyway.
      }
    }
    await session.signOut();
    setUser(null);
    setBranding(null);
  }, [session]);

  const withAuth = useCallback(
    <T,>(call: (accessToken: string) => Promise<T>) => session.withAuth(call),
    [session]
  );

  const primaryColor = branding?.branding?.primary_color || APP_CONFIG.primaryColor;

  return (
    <AuthContext.Provider
      value={{ restoring, user, branding, primaryColor, withAuth, login, logout }}
    >
      {children}
    </AuthContext.Provider>
  );
};

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth must be used inside AuthProvider");
  }
  return ctx;
}
