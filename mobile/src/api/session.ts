/**
 * Auth session: keeps tokens, refreshes the access token when the API says 401, and persists
 * the refresh token so users stay signed in across app launches.
 *
 * Deliberately free of React Native imports so it can be unit tested with plain Node.
 */

export interface StoredSession {
  tenantSlug: string;
  refreshToken: string;
}

export interface SessionStorage {
  load(): Promise<StoredSession | null>;
  save(session: StoredSession): Promise<void>;
  clear(): Promise<void>;
}

export interface Tokens {
  accessToken: string;
  refreshToken: string;
}

export type RefreshFn = (refreshToken: string) => Promise<Tokens>;
export type RevokeFn = (refreshToken: string) => Promise<void>;

export class SessionExpiredError extends Error {
  constructor() {
    super("Your session has expired. Please sign in again.");
    this.name = "SessionExpiredError";
  }
}

function isUnauthorized(err: unknown): boolean {
  return (
    typeof err === "object" && err !== null && (err as { status?: unknown }).status === 401
  );
}

export class AuthSession {
  private tokens: Tokens | null = null;
  private tenantSlug: string | null = null;
  private refreshing: Promise<Tokens> | null = null;
  private readonly storage: SessionStorage;
  private readonly refreshFn: RefreshFn;
  private readonly onExpired: () => void;
  private readonly onTokens: (tokens: Tokens | null) => void;
  private readonly revokeFn: RevokeFn | null;

  constructor(options: {
    storage: SessionStorage;
    refresh: RefreshFn;
    onExpired: () => void;
    onTokens?: (tokens: Tokens | null) => void;
    /** Server-side logout; called best-effort with the refresh token on signOut(). */
    revoke?: RevokeFn;
  }) {
    this.storage = options.storage;
    this.refreshFn = options.refresh;
    this.revokeFn = options.revoke ?? null;
    this.onExpired = options.onExpired;
    this.onTokens = options.onTokens ?? (() => undefined);
  }

  get accessToken(): string | null {
    return this.tokens?.accessToken ?? null;
  }

  async start(tenantSlug: string, tokens: Tokens): Promise<void> {
    this.tenantSlug = tenantSlug;
    await this.setTokens(tokens);
  }

  /** Restore a saved session at app launch. Returns the tenant slug, or null if none. */
  async restore(): Promise<string | null> {
    const saved = await this.storage.load();
    if (!saved) return null;
    this.tenantSlug = saved.tenantSlug;
    try {
      await this.setTokens(await this.refreshFn(saved.refreshToken));
      return saved.tenantSlug;
    } catch (err) {
      if (isUnauthorized(err)) {
        await this.end();
      }
      // On network errors keep the saved session so the next launch can try again.
      return null;
    }
  }

  /**
   * User-initiated sign-out. Local state is always cleared, even offline; the server is then
   * asked to revoke the refresh token so a copy of it (backup, stolen device) stops working.
   */
  async signOut(): Promise<void> {
    const refreshToken = this.tokens?.refreshToken ?? (await this.storage.load())?.refreshToken;
    await this.end();
    if (refreshToken && this.revokeFn) {
      try {
        await this.revokeFn(refreshToken);
      } catch {
        // Unreachable server: the token still expires on its own.
      }
    }
  }

  async end(): Promise<void> {
    this.tokens = null;
    this.tenantSlug = null;
    this.refreshing = null;
    this.onTokens(null);
    await this.storage.clear();
  }

  /**
   * Run an authenticated API call. On a 401 the access token is refreshed once and the call
   * retried; concurrent callers share a single refresh request.
   */
  async withAuth<T>(call: (accessToken: string) => Promise<T>): Promise<T> {
    const current = this.tokens;
    if (!current) throw new SessionExpiredError();
    try {
      return await call(current.accessToken);
    } catch (err) {
      if (!isUnauthorized(err)) throw err;
    }
    const fresh = await this.refreshOnce(current.accessToken);
    return call(fresh.accessToken);
  }

  private async refreshOnce(staleAccessToken: string): Promise<Tokens> {
    // Another caller may already have refreshed while this request was in flight.
    if (this.tokens && this.tokens.accessToken !== staleAccessToken) {
      return this.tokens;
    }
    if (!this.refreshing) {
      const refreshToken = this.tokens?.refreshToken;
      if (!refreshToken) throw new SessionExpiredError();
      this.refreshing = this.refreshFn(refreshToken)
        .then(async (tokens) => {
          await this.setTokens(tokens);
          return tokens;
        })
        .catch(async (err: unknown) => {
          if (isUnauthorized(err)) {
            await this.end();
            this.onExpired();
            throw new SessionExpiredError();
          }
          throw err;
        })
        .finally(() => {
          this.refreshing = null;
        });
    }
    return this.refreshing;
  }

  private async setTokens(tokens: Tokens): Promise<void> {
    this.tokens = tokens;
    this.onTokens(tokens);
    if (this.tenantSlug) {
      await this.storage.save({ tenantSlug: this.tenantSlug, refreshToken: tokens.refreshToken });
    }
  }
}
