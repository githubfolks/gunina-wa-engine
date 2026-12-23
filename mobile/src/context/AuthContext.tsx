import React, { createContext, useContext, useState } from "react";

import { apiClient } from "../api/client";
import { APP_CONFIG } from "../config/env";
import type { TenantBranding, UserProfile } from "../types/api";

interface AuthState {
  accessToken: string | null;
  user: UserProfile | null;
  branding: TenantBranding | null;
  primaryColor: string;
  login: (tenantSlug: string, email: string, password: string) => Promise<void>;
  logout: () => void;
}

const AuthContext = createContext<AuthState | null>(null);

export const AuthProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [accessToken, setAccessToken] = useState<string | null>(null);
  const [user, setUser] = useState<UserProfile | null>(null);
  const [branding, setBranding] = useState<TenantBranding | null>(null);

  const login = async (tenantSlug: string, email: string, password: string) => {
    const cleanSlug = tenantSlug.trim();
    const tokens = await apiClient.login(cleanSlug, email.trim(), password);
    const profile = await apiClient.me(tokens.access_token);
    let tenantBrand: TenantBranding | null = null;
    try {
      tenantBrand = await apiClient.getBranding(cleanSlug);
    } catch {
      tenantBrand = null;
    }
    setAccessToken(tokens.access_token);
    setUser(profile);
    setBranding(tenantBrand);
  };

  const logout = () => {
    setAccessToken(null);
    setUser(null);
  };

  const primaryColor = branding?.branding?.primary_color || APP_CONFIG.primaryColor;

  return (
    <AuthContext.Provider value={{ accessToken, user, branding, primaryColor, login, logout }}>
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
